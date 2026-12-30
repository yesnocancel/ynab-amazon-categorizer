#!/usr/bin/env python3
"""
amazon-ynab: Categorize Amazon transactions in YNAB using an LLM of your choice.

Flow:
  1. Fetch uncategorized Amazon transactions from YNAB
  2. Load recent Amazon orders (via amazon-orders library or a JSON file)
  3. Match transactions to orders by amount and date (much older orders
     only after confirmation in --review)
  4. Ask your LLM (Ollama or OpenAI-compatible API) to map items to YOUR YNAB categories
  5. Single-category order -> update the transaction (stays unapproved)
     Multi-category order  -> create a split transaction (no import_id,
     so YNAB auto-matches it to the bank import within +/-10 days)
  6. Unmatched transactions are listed for manual review

Privacy: the script contacts YNAB, Amazon (unless you use --amazon-json) and
the LLM server from config.toml. Item titles and your category names go to
the LLM, so they stay on your machine only if that server runs there.

Usage:
  python amazon_ynab.py                 # dry run (default, writes nothing)
  python amazon_ynab.py --apply         # actually update YNAB
  python amazon_ynab.py --review        # check/override categories per item
  python amazon_ynab.py --amazon-json orders.json   # skip scraper, use file
"""

import argparse
import json
import re
import sqlite3
import sys
import tomllib
import urllib.request
import urllib.error
from datetime import date, datetime, timedelta
from pathlib import Path

# ---------------------------------------------------------------- config ---

CONFIG_PATH = Path(__file__).parent / "config.toml"


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        sys.exit(f"Missing {CONFIG_PATH} - copy config.example.toml and edit it.")
    with open(CONFIG_PATH, "rb") as f:
        return tomllib.load(f)


# ------------------------------------------------------------- YNAB API ----

YNAB_BASE = "https://api.ynab.com/v1"


class YnabError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Ynab:
    def __init__(self, token: str, budget_id: str):
        self.token = token
        self.budget_id = budget_id

    def _req(self, method: str, path: str, body: dict | None = None) -> dict:
        url = f"{YNAB_BASE}/budgets/{self.budget_id}{path}"
        data = json.dumps(body).encode() if body else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            raise YnabError(
                e.code, f"YNAB API {e.code} on {method} {path}: {detail}"
            )

    def categories(self) -> dict[str, str]:
        """Return {category_name: category_id} for assignable categories."""
        out = {}
        data = self._req("GET", "/categories")
        for group in data["data"]["category_groups"]:
            gname = group["name"]
            if group.get("deleted") or gname in (
                "Internal Master Category",
                "Credit Card Payments",
                "Hidden Categories",
            ):
                continue
            for cat in group["categories"]:
                if not cat.get("deleted") and not cat.get("hidden"):
                    out[cat["name"]] = cat["id"]
        return out

    def uncategorized_amazon(self, since: date, payee_patterns: list[str]) -> list[dict]:
        data = self._req(
            "GET", f"/transactions?type=uncategorized&since_date={since.isoformat()}"
        )
        rx = re.compile("|".join(payee_patterns), re.IGNORECASE)
        txns = []
        for t in data["data"]["transactions"]:
            if t.get("deleted") or t["amount"] >= 0:
                continue
            payee = t.get("payee_name") or ""
            if rx.search(payee):
                txns.append(t)
        return txns

    def set_category(self, txn: dict, category_id: str, memo: str):
        body = {
            "transaction": {
                "category_id": category_id,
                "memo": memo[:200],
                "approved": False,  # you stay the final gate
            }
        }
        self._req("PUT", f"/transactions/{txn['id']}", body)

    def transaction_exists(self, txn_id: str) -> bool:
        try:
            data = self._req("GET", f"/transactions/{txn_id}")
        except YnabError as e:
            if e.status == 404:
                return False
            raise
        return not data["data"]["transaction"].get("deleted")

    def create_split(self, txn: dict, subs: list[dict], memo: str) -> str:
        """Create a user-entered split; YNAB will match it to the bank import.
        Returns the ID of the new transaction."""
        body = {
            "transaction": {
                "account_id": txn["account_id"],
                "date": txn["date"],
                "amount": txn["amount"],
                "payee_name": txn.get("payee_name"),
                "memo": memo[:200],
                "approved": False,
                "subtransactions": subs,
                # deliberately NO import_id -> counts as user-entered,
                # eligible for auto-matching against the imported txn
            }
        }
        return self._req("POST", "/transactions", body)["data"]["transaction"]["id"]


# ------------------------------------------------------- Amazon orders -----


def orders_from_json(path: Path) -> list[dict]:
    """
    Expected format:
    [{"order_id": "...", "date": "2026-07-01", "total": 23.49,
      "items": [{"name": "Paradise Lost - Draconian Times Vinyl", "price": 23.49}]}]
    """
    return json.loads(path.read_text())


def orders_from_scraper(cfg: dict, since: date) -> list[dict]:
    """Pull orders via the amazon-orders library. Session cookies are
    persisted by the library, so the OTP prompt only appears when the
    session has expired."""
    try:
        from amazonorders.session import AmazonSession
        from amazonorders.orders import AmazonOrders
    except ImportError:
        sys.exit(
            "amazon-orders not installed. Either:\n"
            "  pip install amazon-orders\n"
            "or run with --amazon-json <file> to use exported data."
        )

    session = AmazonSession(cfg["amazon"]["username"], cfg["amazon"]["password"])
    session.login()  # prompts for OTP interactively if needed
    ao = AmazonOrders(session)

    orders = []
    for year in range(since.year, date.today().year + 1):
        for o in ao.get_order_history(year=year, full_details=True):
            o_date = o.order_placed_date
            if isinstance(o_date, datetime):
                o_date = o_date.date()
            if o_date < since:
                continue
            items = [
                {"name": it.title, "price": float(it.price or 0)}
                for it in (o.items or [])
            ]
            # grand_total is None for some orders (pending, digital, gift
            # card); fall back to the sum of item prices so matching still works.
            total = o.grand_total
            total = float(total) if total is not None else sum(i["price"] for i in items)
            orders.append(
                {
                    "order_id": o.order_number,
                    "date": o_date.isoformat(),
                    "total": total,
                    "items": items,
                }
            )
    return orders


# ------------------------------------------------------------ matching -----


DAY_WINDOW = 30  # default for automatic matches
MAX_ORDER_AGE = 365  # older orders are never considered


def order_age(txn: dict, order: dict) -> int | None:
    """Days from order to charge, or None if the amounts differ.
    Amounts: YNAB milliunits (negative) vs order total (USD)."""
    if abs(order["total"] + txn["amount"] / 1000.0) > 0.005:
        return None
    return (date.fromisoformat(txn["date"]) - date.fromisoformat(order["date"])).days


def match(
    txns: list[dict],
    orders: list[dict],
    day_window: int = DAY_WINDOW,
    confirmed: dict[str, str] | None = None,
):
    """Match transactions to orders by exact amount. The order must be placed
    at most day_window days before the charge (1 day after is tolerated).
    Closest pairs win. confirmed: {txn_id: order_id} chosen by the user."""
    by_id = {o["order_id"]: o for o in orders}
    found = {}
    for t in txns:
        order = by_id.get((confirmed or {}).get(t["id"]))
        if order:
            found[t["id"]] = order
    used_orders = {o["order_id"] for o in found.values()}

    pairs = []
    for t in txns:
        for o in orders:
            age = order_age(t, o)
            if age is not None and -1 <= age <= day_window:
                pairs.append((abs(age), age < 0, t["id"], o))
    pairs.sort(key=lambda p: p[:2])
    for _, _, txn_id, o in pairs:
        if txn_id not in found and o["order_id"] not in used_orders:
            found[txn_id] = o
            used_orders.add(o["order_id"])

    matched = [(t, found[t["id"]]) for t in txns if t["id"] in found]
    unmatched = [t for t in txns if t["id"] not in found]
    return matched, unmatched


def late_candidates(
    txn: dict, orders: list[dict], used_orders: set[str], day_window: int
) -> list[tuple[int, dict]]:
    """Unused orders with the same amount that are too old to match
    automatically, as (age in days, order), newest first."""
    out = []
    for o in orders:
        age = order_age(txn, o)
        if (
            age is not None
            and day_window < age <= MAX_ORDER_AGE
            and o["order_id"] not in used_orders
        ):
            out.append((age, o))
    return sorted(out, key=lambda c: c[0])


class MatchLog:
    """Remembers late orders the user confirmed, so --apply can use them."""

    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS matches (txn_id TEXT PRIMARY KEY, order_id TEXT)"
        )

    def all(self) -> dict[str, str]:
        return dict(self.db.execute("SELECT txn_id, order_id FROM matches"))

    def add(self, txn_id: str, order_id: str):
        self.db.execute(
            "INSERT OR REPLACE INTO matches VALUES (?, ?)", (txn_id, order_id)
        )
        self.db.commit()


def confirm_late(
    matched: list[tuple[dict, dict]],
    unmatched: list[dict],
    orders: list[dict],
    day_window: int,
    match_log: MatchLog,
) -> list[dict]:
    """Ask about late orders. Confirmed ones move to matched (in place);
    returns the transactions that are still unmatched."""
    used = {o["order_id"] for _, o in matched}
    rest = []
    for t in unmatched:
        for age, o in late_candidates(t, orders, used, day_window):
            names = "; ".join(it["name"] for it in o["items"])
            print(f"  {t['date']}  ${-t['amount']/1000:.2f}  {t.get('payee_name','')}")
            print(f"    Possible order from {o['date']} ({age} days earlier): {names[:100]}")
            if input("    Use this order? [y/N] > ").strip().lower() in ("y", "yes", "j", "ja"):
                match_log.add(t["id"], o["order_id"])
                matched.append((t, o))
                used.add(o["order_id"])
                break
        else:
            rest.append(t)
    return rest


# ----------------------------------------------------------- LLM (Ollama) --


class Categorizer:
    def __init__(self, cfg: dict, category_names: list[str], cache_db: Path):
        llm = cfg.get("llm") or cfg.get("ollama")  # backward compatible
        self.api = llm.get("api", "openai")  # "openai" or "ollama"
        base = llm["url"].rstrip("/")
        if self.api == "openai":
            self.url = base + "/v1/chat/completions"
        else:
            self.url = base + "/api/chat"
        self.api_key = llm.get("api_key", "")
        self.model = llm["model"]
        self.categories = category_names
        # Some YNAB category names carry stray leading/trailing whitespace
        # (e.g. "Hobbies 🎨 "). Models return the visible name without it, so
        # match tolerantly and resolve back to the canonical name.
        self._canon = {c.strip(): c for c in category_names}
        self.db = sqlite3.connect(cache_db)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS cache (item TEXT PRIMARY KEY, category TEXT)"
        )

    def _cached(self, item: str) -> str | None:
        row = self.db.execute(
            "SELECT category FROM cache WHERE item = ?", (item,)
        ).fetchone()
        if not row or not row[0]:
            return None
        # None if the category was renamed or deleted in YNAB -> ask again
        return self._canon.get(row[0].strip())

    def _store(self, item: str, category: str):
        self.db.execute(
            "INSERT OR REPLACE INTO cache VALUES (?, ?)", (item, category)
        )
        self.db.commit()

    def override(self, item: str, category: str):
        """Persist a manual choice; it wins over the LLM on all future runs."""
        self._store(item, category)

    def categorize(self, item_names: list[str]) -> dict[str, str]:
        result = {}
        todo = []
        for name in item_names:
            hit = self._cached(name)
            if hit:
                result[name] = hit
            else:
                todo.append(name)

        # batch uncached items through the LLM, 25 at a time
        for i in range(0, len(todo), 25):
            batch = todo[i : i + 25]
            for name, cat in self._llm_batch(batch).items():
                result[name] = cat
                self._store(name, cat)
        return result

    def _llm_batch(self, items: list[str]) -> dict[str, str]:
        prompt = (
            "You categorize purchases for a personal budget. "
            "Assign each product to EXACTLY one category from this list:\n"
            + "\n".join(f"- {c}" for c in self.categories)
            + "\n\nIgnore marketing fluff in product titles (pack counts, "
            "'premium', dimensions); categorize by what the product IS.\n"
            "Respond ONLY with a JSON object mapping each product title "
            "verbatim to a category name from the list. No other text.\n\n"
            "Products:\n"
            + "\n".join(f"{i+1}. {n}" for i, n in enumerate(items))
        )
        if self.api == "openai":
            payload = {
                "model": self.model,
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
                "temperature": 0,
            }
        else:  # native ollama
            payload = {
                "model": self.model,
                "messages": [{"role": "user", "content": prompt}],
                "format": "json",
                "stream": False,
                "options": {"temperature": 0},
            }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            self.url, data=json.dumps(payload).encode(), headers=headers
        )
        with urllib.request.urlopen(req, timeout=600) as resp:
            data = json.loads(resp.read())
        if self.api == "openai":
            content = data["choices"][0]["message"]["content"]
        else:
            content = data["message"]["content"]
        # strip <think> blocks and code fences some models emit despite json mode
        content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL)
        content = re.sub(r"^```(?:json)?|```$", "", content.strip(), flags=re.MULTILINE)
        mapping = json.loads(content)

        # validate: every item present, every category legal
        out = {}
        for name in items:
            cat = mapping.get(name)
            if cat is not None:
                cat = self._canon.get(cat.strip())  # canonicalize / validate
            out[name] = cat  # None -> reported, left uncategorized
        return out


# ---------------------------------------------------------------- review ---


def find_categories(text: str, categories: list[str]) -> list[str]:
    """Resolve user input (list number, name or part of a name)."""
    if text.isdecimal():
        n = int(text)
        return [categories[n - 1]] if 1 <= n <= len(categories) else []
    needle = text.casefold()
    exact = [c for c in categories if c.strip().casefold() == needle]
    return exact or [c for c in categories if needle in c.casefold()]


def review(
    matched: list[tuple[dict, dict]],
    item_cats: dict[str, str],
    categorizer: Categorizer,
) -> None:
    """Let the user confirm or override each item's category, in place."""
    categories = categorizer.categories

    def show(cats: list[str]):
        for c in cats:
            print(f"      {categories.index(c) + 1:3}. {c}")

    print("Review: Enter = keep, number or (part of) name = override,")
    print("        ? = list categories, q = keep all remaining, Ctrl-C = abort\n")
    show(categories)

    seen = set()
    for txn, order in matched:
        for it in order["items"]:
            name = it["name"]
            if name in seen:
                continue
            seen.add(name)
            print(f"\n  {txn['date']}  ${it['price']:.2f}  {name[:100]}")
            while True:
                answer = input(f"    [{item_cats.get(name) or '??'}] > ").strip()
                if not answer:
                    break
                if answer.lower() == "q":
                    print()
                    return
                if answer == "?":
                    show(categories)
                    continue
                hits = find_categories(answer, categories)
                if len(hits) == 1:
                    item_cats[name] = hits[0]
                    categorizer.override(name, hits[0])
                    print(f"    => {hits[0]}")
                    break
                if hits:
                    print("    Ambiguous, pick a number:")
                    show(hits)
                else:
                    print("    No such category (? = list)")
    print()


# ------------------------------------------------------------- splitting ---


class SplitLog:
    """Remembers which bank transactions already got a split. The original
    stays uncategorized until YNAB matches the pair, so without this another
    run would create the split again. Kept apart from cache.db so that
    clearing the category cache can't cause duplicates."""

    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS splits (txn_id TEXT PRIMARY KEY, split_id TEXT)"
        )

    def get(self, txn_id: str) -> str | None:
        row = self.db.execute(
            "SELECT split_id FROM splits WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        return row[0] if row else None

    def add(self, txn_id: str, split_id: str):
        self.db.execute(
            "INSERT OR REPLACE INTO splits VALUES (?, ?)", (txn_id, split_id)
        )
        self.db.commit()


def build_subtransactions(
    txn: dict, order: dict, item_cats: dict[str, str], cat_ids: dict[str, str]
) -> list[dict] | None:
    """Distribute the charged amount across categories, proportional to item
    prices (absorbs tax/shipping), rounded so milliunits sum exactly."""
    by_cat: dict[str, float] = {}
    for it in order["items"]:
        cat = item_cats.get(it["name"])
        if cat is None:
            return None  # an item failed categorization -> skip split
        by_cat[cat] = by_cat.get(cat, 0.0) + it["price"]

    if len(by_cat) < 2:
        return None  # not actually a split

    item_sum = sum(by_cat.values())
    if item_sum <= 0:
        return None

    total_mu = txn["amount"]  # negative milliunits
    subs, allocated = [], 0
    cats = list(by_cat.items())
    for i, (cat, price) in enumerate(cats):
        if i < len(cats) - 1:
            amt = round(total_mu * (price / item_sum) / 10) * 10
        else:
            amt = total_mu - allocated  # last one absorbs rounding
        allocated += amt
        names = dict.fromkeys(
            it["name"] for it in order["items"] if item_cats[it["name"]] == cat
        )
        subs.append(
            {
                "amount": amt,
                "category_id": cat_ids[cat],
                "memo": "; ".join(names)[:200],
            }
        )
    return subs


# ------------------------------------------------------------------ main ---


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--apply", action="store_true", help="write changes to YNAB")
    ap.add_argument(
        "--review",
        action="store_true",
        help="interactively confirm/override the category of each item",
    )
    ap.add_argument("--amazon-json", type=Path, help="load orders from JSON file")
    ap.add_argument("--days", type=int, default=60, help="lookback window for transactions (default 60)")
    args = ap.parse_args()
    if args.review and not sys.stdin.isatty():
        ap.error("--review needs an interactive terminal")

    cfg = load_config()
    since = date.today() - timedelta(days=args.days)

    ynab = Ynab(cfg["ynab"]["token"], cfg["ynab"]["budget_id"])
    cat_ids = ynab.categories()
    print(f"YNAB: {len(cat_ids)} assignable categories")

    payee_patterns = cfg["ynab"].get("payee_patterns", ["amazon", "amzn"])
    txns = ynab.uncategorized_amazon(since, payee_patterns)
    print(f"YNAB: {len(txns)} uncategorized Amazon transactions since {since}")
    if not txns:
        return

    if args.amazon_json:
        orders = orders_from_json(args.amazon_json)
    else:
        # delayed shipments are charged long after the order was placed
        oldest = min(date.fromisoformat(t["date"]) for t in txns)
        orders = orders_from_scraper(cfg, oldest - timedelta(days=MAX_ORDER_AGE))
    print(f"Amazon: {len(orders)} orders loaded")

    day_window = cfg.get("match", {}).get("day_window", DAY_WINDOW)
    match_log = MatchLog(Path(__file__).parent / "cache.db")
    matched, unmatched = match(txns, orders, day_window, match_log.all())
    print(f"Matched {len(matched)}, unmatched {len(unmatched)}\n")

    aborted = "\nAborted - nothing written to YNAB (choices so far are kept)."
    if args.review:
        try:
            unmatched = confirm_late(matched, unmatched, orders, day_window, match_log)
        except (KeyboardInterrupt, EOFError):
            sys.exit(aborted)

    used = {o["order_id"] for _, o in matched}

    # skip transactions whose split is still waiting to be matched in YNAB;
    # if the split was deleted there, process the transaction again
    split_log = SplitLog(Path(__file__).parent / "splits.db")
    todo = []
    for txn, order in matched:
        split_id = split_log.get(txn["id"])
        if split_id and ynab.transaction_exists(split_id):
            print(
                f"  == ${-txn['amount']/1000:8.2f} {txn['date']}  "
                "split already created - match the pair in YNAB"
            )
        else:
            todo.append((txn, order))
    matched = todo

    all_items = [it["name"] for _, o in matched for it in o["items"]]
    categorizer = Categorizer(cfg, list(cat_ids), Path(__file__).parent / "cache.db")
    item_cats = categorizer.categorize(all_items)
    if args.review:
        try:
            review(matched, item_cats, categorizer)
        except (KeyboardInterrupt, EOFError):
            sys.exit(aborted)

    for txn, order in matched:
        amount = -txn["amount"] / 1000
        cats_here = {item_cats.get(it["name"]) for it in order["items"]}
        names = "; ".join(it["name"] for it in order["items"])

        if None in cats_here:
            print(f"  ?? ${amount:8.2f} {txn['date']}  LLM failed on: {names[:80]}")
            continue

        if len(cats_here) == 1:
            cat = cats_here.pop()
            print(f"  -> ${amount:8.2f} {txn['date']}  [{cat}]  {names[:70]}")
            if args.apply:
                ynab.set_category(txn, cat_ids[cat], names)
        else:
            subs = build_subtransactions(txn, order, item_cats, cat_ids)
            if subs is None:
                print(f"  ?? ${amount:8.2f} {txn['date']}  split failed: {names[:70]}")
                continue
            pretty = ", ".join(
                f"{s['memo'][:25]}=${-s['amount']/1000:.2f}" for s in subs
            )
            print(f"  =S ${amount:8.2f} {txn['date']}  SPLIT: {pretty}")
            if args.apply:
                split_log.add(txn["id"], ynab.create_split(txn, subs, names))
                print("     NOTE: match the duplicate pair in YNAB if not auto-merged")

    if unmatched:
        print("\nUnmatched (manual review, e.g. partial shipments):")
        for t in unmatched:
            print(f"  -- ${-t['amount']/1000:8.2f} {t['date']}  {t.get('payee_name','')}")
            for age, o in late_candidates(t, orders, used, day_window):
                print(
                    f"     possible order from {o['date']} ({age} days earlier)"
                    " - confirm with --review"
                )

    if not args.apply:
        print("\nDry run - nothing written. Re-run with --apply to update YNAB.")


if __name__ == "__main__":
    main()

# amazon-ynab

Pre-categorizes your uncategorized Amazon transactions in YNAB using a local
LLM (Ollama). Transactions stay **unapproved** — your monthly review remains
the final gate; the item names land in the memo so you can see what each
charge actually was.

## Setup

```bash
cp config.example.toml config.toml && chmod 600 config.toml
# edit config.toml: YNAB token, budget id, Amazon creds, Ollama model

pip install amazon-orders   # only needed for the scraper path
```

## Usage

```bash
python amazon_ynab.py                # dry run: shows what it WOULD do
python amazon_ynab.py --apply        # write to YNAB
python amazon_ynab.py --review       # check/override categories (still a dry run)
python amazon_ynab.py --review --apply   # override, then write to YNAB
python amazon_ynab.py --amazon-json orders.json --apply   # no scraper
python amazon_ynab.py --days 90      # longer lookback
```

Run it once before your monthly YNAB session. First scraper run prompts for
an Amazon OTP; the session is persisted afterwards.

## Overriding categories

With `--review` the script asks about every matched item before anything is
written to YNAB:

| Input | Effect |
|---|---|
| Enter | Keep the suggested category |
| Number or (part of) a name | Use that category instead |
| `?` | List all categories |
| `q` | Keep all remaining suggestions and continue |
| Ctrl-C / Ctrl-D | Abort, nothing is written to YNAB |

Overrides are stored in `cache.db`, even in a dry run, and apply to the same
item title on all future runs. Only transactions that are still uncategorized
in YNAB show up.

## What it does per transaction

| Case | Action |
|---|---|
| All items map to one category | Sets category + item names in memo, unapproved |
| Items span multiple categories | Creates a split transaction (no import_id) that YNAB auto-matches to the bank import |
| No matching order (multi-shipment, returns) | Listed for manual review |
| LLM returns an invalid category | Left uncategorized, reported |

## Notes

- Item→category results are cached in `cache.db` (SQLite), so repeat
  purchases never hit the LLM again. Use `--review` to correct
  one; deleting the file also discards your overrides.
- Split amounts are distributed proportionally to item prices (tax/shipping
  absorbed) and rounded so milliunits sum exactly to the charge.
- If a split doesn't auto-merge with the bank import, match the pair
  manually in YNAB once — the script warns when it creates one.
- The `orders.json` fallback format:

```json
[{"order_id": "111-222", "date": "2026-07-01", "total": 23.49,
  "items": [{"name": "Paradise Lost Vinyl", "price": 21.99}]}]
```

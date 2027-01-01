# amazon-ynab

In YNAB, every Amazon purchase looks the same: "Amazon, $23.49". This script
finds out what you actually bought and assigns the matching YNAB category.

1. It fetches your uncategorized Amazon transactions from YNAB.
2. It loads your Amazon orders and matches them to the transactions by amount
   and date.
3. An LLM of your choice, typically running locally, picks one of your YNAB
   categories for each item.
4. You can check and override its choices (`--review`).
5. With `--apply`, it writes the categories to YNAB, with the item names in
   the memo.

**Without `--apply`, nothing is written to YNAB.** Even with it, transactions
stay unapproved, so you have the final say in YNAB.

## Setup

You need [uv](https://docs.astral.sh/uv/getting-started/installation/) and an
LLM server: Ollama, or anything with an OpenAI-compatible API (llama.cpp, vLLM,
LM Studio).

```bash
uv sync
cp config.example.toml config.toml
chmod 600 config.toml
```

`uv sync` installs the dependencies, and Python 3.14 if you don't have it. The
script itself works with Python 3.11 or newer.

Then fill in `config.toml`:

| Setting | Value |
|---|---|
| `[ynab] token` | Personal Access Token from YNAB: Account Settings → Developer Settings |
| `[ynab] budget_id` | `last-used`, or the ID of a specific budget |
| `[ynab] payee_patterns` | Payee names that count as Amazon |
| `[amazon] username`, `password` | Your Amazon login; not needed with `--amazon-json` |
| `[llm] api` | `ollama` for Ollama's native API, `openai` for OpenAI-compatible servers |
| `[llm] url`, `model` | Server address without `/v1` or `/api`, and the model name |
| `[llm] api_key` | Only if your server requires one |
| `[match] day_window` | Maximum days from order to charge for automatic matches (default 30) |

`config.toml` contains passwords and is excluded from Git.

## Usage

```bash
uv run amazon_ynab.py                   # 1. preview
uv run amazon_ynab.py --review          # 2. correct categories
uv run amazon_ynab.py --apply           # 3. write to YNAB
```

Corrections are remembered, so step 3 uses what you chose in step 2. You can
also do both at once with `--review --apply`.

| Option | Effect |
|---|---|
| `--apply` | Write the changes to YNAB |
| `--review` | Confirm late orders, and confirm or override the category of each item |
| `--days 90` | Include transactions from the last 90 days instead of 60 |
| `--amazon-json orders.json` | Read orders from a file instead of logging in to Amazon |

Amazon may ask for a one-time code when you log in. The session is saved, so
this only happens again once it expires.

If the login fails with a JavaScript challenge, let a browser handle it: run
`uv run playwright install chromium` and put this in
`~/.config/amazonorders/config.yml`:

```yaml
auth_forms_classes:
  - amazonauth.contrib.browser.playwright.PlaywrightAcicForm
  - amazonauth.contrib.browser.playwright.PlaywrightJSAuthForm
  - amazonauth.contrib.browser.playwright.PlaywrightManualWafForm
```

If a browser window opens with a puzzle, solve it and the script continues.

## Reading the output

| Marker | Meaning | With `--apply` |
|---|---|---|
| `->` | All items belong to one category | Category and memo are set |
| `=S` | Items belong to several categories | A split transaction is created |
| `==` | A split was already created and is waiting to be matched | Nothing; match the pair in YNAB |
| `??` | An item has no valid category, or the split failed | Nothing; try `--review` |
| `--` | No matching order found | Nothing; confirm the suggested order with `--review`, or categorize it in YNAB |

Refunds are ignored.

## How orders are matched

The order total must equal the charged amount exactly. Orders charged in
several shipments are therefore usually listed as unmatched.

- **Up to 30 days before the charge** (`day_window`): matched automatically.
  If several fit, the closest one wins.
- **Up to a year before the charge**, e.g. a pre-order: only suggested, because
  the amount could be the same by coincidence. `--review` asks you:

```text
  2026-11-17  $153.59  Amazon
    Possible order from 2026-06-04 (166 days earlier): ...
    Use this order? [y/N] >
```

Confirmed orders are remembered, so a later `--apply` uses them. The script
loads older orders automatically; `--days` only controls which transactions
are included.

## Overriding categories

`--review` shows each item with its suggested category in brackets:

```text
  2026-12-29  $10.00  Guitar strings
    [Household] > guitar
    => Guitar
```

| Input | Effect |
|---|---|
| Enter | Keep the suggestion |
| Number or part of a name | Use that category instead |
| `?` | List all categories |
| `q` | Keep all remaining suggestions and continue |
| Ctrl-C | Abort; nothing is written to YNAB |

Only transactions that are still uncategorized appear. Change anything
already categorized directly in YNAB.

### Where choices are stored

LLM results and your overrides are saved in `cache.db`, by exact item title.
Confirmed late orders are stored there too.
The next time you buy the same item, its category is reused without asking
the LLM. If you rename or delete a category in YNAB, affected items are
categorized again. Overrides are saved immediately, even without `--apply` or if you
abort.

Deleting `cache.db` resets everything, including your overrides. It is not in
Git, so back it up if you want to keep them.

## Split transactions

For a split, the script creates a **new** transaction, which YNAB should match
to the bank import. If it doesn't, match the two manually in YNAB.

Until they are matched, the original stays uncategorized. The script remembers
the splits it created in `splits.db` and skips those transactions (`==`), so
running `--apply` again doesn't duplicate them. If you delete a split in YNAB,
the next run handles the transaction again. Don't delete `splits.db` while
splits are still waiting to be matched.

The charge, including tax and shipping, is divided in proportion to the item
prices.

## Orders from a file

`--amazon-json` expects this format:

```json
[
  {
    "order_id": "111-222",
    "date": "2026-07-01",
    "total": 23.49,
    "items": [{"name": "Paradise Lost Vinyl", "price": 21.99}]
  }
]
```

`total` is the amount charged, including tax and shipping.

## Privacy

The script contacts YNAB, Amazon (unless you use `--amazon-json`) and the LLM
server from your config. Item titles and your category names go to the LLM, so
they stay on your machine only if that server runs there.

## Tests

```bash
uv run python -m unittest
```

The tests never contact YNAB, Amazon or an LLM.

## Disclaimer

This is an unofficial project, not affiliated with YNAB or Amazon. Loading
orders logs in to Amazon with your account and reads your order history
automatically, which may violate Amazon's terms of use. Use it at your own
risk, or use `--amazon-json` instead.

## License

[MIT](LICENSE)

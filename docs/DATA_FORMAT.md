# Two Cents (`2cents`) Data Format & Custom Importer Guide

Two Cents stores all analytics, categorizations, alignments, reimbursements, reports, and chat history in a single SQLite database (`TWOCENTS_DB_PATH`, WAL mode).

While Two Cents ships with a built-in read-only **Firefly III** importer (`app/sync.py`), the database schema is intentionally simple and source-agnostic so you can write an importer from **CSV, OFX/QIF, GoCardless, Plaid, Monarch, YNAB, or bank exports** in ~50 lines of Python.

---

## Core Tables Populated by an Importer

An importer only needs to upsert two tables: `accounts` and `transactions`.
Two Cents's intelligence pipeline (`apply_rules()`, `categorize_with_llm()`, `run_fixed_and_month_alignment()`, `detect_reimbursements()`) computes everything else automatically.

### 1. `accounts`

| Column | Type | Required | Notes |
|---|---|---|---|
| `firefly_id` | `INTEGER PRIMARY KEY` | Yes | Unique positive integer ID for the account (any stable ID if not using Firefly) |
| `name` | `TEXT` | Yes | Human-readable account name (e.g. `"Main Checking"`, `"Savings"`) |
| `account_type` | `TEXT` | Yes | `"Asset account"` (checking/savings) or `"Loan"` / `"Debt"` |
| `currency` | `TEXT` | Yes | ISO-4217 code, e.g. `"EUR"`, `"USD"`, `"GBP"` |
| `iban` | `TEXT` | No | Optional masked/account identifier |
| `current_balance` | `REAL` | Yes | Current balance in account currency |
| `active` | `INTEGER` | Yes | `1` for active, `0` for archived |
| `updated_at` | `TEXT` | Yes | ISO-8601 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`) |

> **Savings vs Checking detection**: Accounts whose `name` contains `saving`, `epargne`, `vault`, or `reserve` are grouped into `savings_balance`; other asset accounts appear in `checking_balance`.

---

### 2. `transactions`

| Column | Type | Required | Notes |
|---|---|---|---|
| `firefly_journal_id` | `INTEGER PRIMARY KEY` | Yes | Unique stable integer ID for each transaction (used for idempotent upserts; e.g. hash of date+amount+ref for CSV imports) |
| `firefly_group_id` | `INTEGER` | No | Optional transaction group ID |
| `date` | `TEXT` | Yes | Posting date in `YYYY-MM-DD` |
| `calendar_month` | `TEXT` | Yes | `YYYY-MM` prefix of `date` |
| `tx_type` | `TEXT` | Yes | One of: `'Withdrawal'`, `'Deposit'`, `'Transfer'`, `'Opening balance'` |
| `amount` | `REAL` | Yes | **Always positive** absolute value (`>= 0`) |
| `signed_amount` | `REAL` | Yes | Negative for `Withdrawal`, positive for `Deposit`, `0.0` for `Transfer` |
| `currency` | `TEXT` | Yes | ISO-4217 currency code (e.g. `"EUR"`) |
| `source_account_id` | `INTEGER` | No | Source account ID |
| `source_account_name` | `TEXT` | No | Source account display name |
| `dest_account_id` | `INTEGER` | No | Destination account ID |
| `dest_account_name` | `TEXT` | No | Destination account display name |
| `counterparty` | `TEXT` | Yes | Merchant name (for `Withdrawal`) or payer name (for `Deposit`) |
| `merchant_key` | `TEXT` | Yes | Normalized lowercase merchant key (`app.sync.normalize_merchant(counterparty, description)`) |
| `description` | `TEXT` | Yes | Full bank statement description / transfer memo |
| `notes_raw` | `TEXT` | No | Source notes (default `""`) |
| `firefly_tags` | `TEXT` | No | JSON array of string tags (default `"[]"`) |
| `auto_effective_month` | `TEXT` | Yes | Initially set to `calendar_month`; updated by `run_fixed_and_month_alignment()` |
| `synced_at` | `TEXT` | Yes | ISO-8601 UTC timestamp |

#### User-Owned Override Columns (NEVER Overwrite on Re-Sync!)

When upserting existing transactions (`ON CONFLICT(firefly_journal_id) DO UPDATE`), **only** update raw source columns (`date`, `amount`, `signed_amount`, `counterparty`, `merchant_key`, `description`, `synced_at`, etc.). **Never touch**:

- `user_category_id`
- `user_effective_month`
- `user_is_fixed`
- `user_excluded`
- `user_notes`
- `paperless_doc_id`, `paperless_doc_title`

This guarantees that manual edits made in the UI, Ask AI, or MCP always survive future bank syncs.

---

## Supporting Tables (Managed Automatically by Two Cents)

| Table | Purpose |
|---|---|
| `categories` | Expense/income/transfer categories (`slug`, `name`, `kind`, `color`, `default_fixed`, `sort_order`). |
| `merchant_rules` | Deterministic rules (`pattern`, `match_type`: `exact`/`substr`/`regex`, `category_id`, `is_fixed`, `priority`, `source`: `seed`/`llm`/`user`). User rules use priority `115–120`. |
| `reimbursement_groups` & `reimbursement_links` | Links a `Withdrawal` (`expense_journal_id`) to one or more `Deposit` repayments (`deposit_journal_id`), tracking `status` (`pending`/`confirmed`/`rejected`), `total_reimbursed`, and `net_expense`. |
| `review_items` | Unified queue of pending suggestions (`reimbursement`, `category_check`, `month_shift`). |
| `reports` | Pre-generated Markdown financial reports. |
| `chat_messages` & `ai_actions` | Persistent Ask AI chat history and interactive Apply/Cancel proposal cards. |
| `app_settings` | Runtime flags (`mcp_enabled`, `mcp_allow_writes`). |
| `sync_state` | Key-value metadata such as `last_sync`. |

---

## Minimal Custom Importer Example (CSV → Two Cents)

```python
import csv
import hashlib
from datetime import datetime, timezone
from app.db import init_db, db_session
from app.sync import normalize_merchant
from app.categorizer import apply_rules
from app.intelligence import run_fixed_and_month_alignment, detect_reimbursements
from app.backup import maybe_run_scheduled_backups


def stable_int_id(seed: str) -> int:
    return int(hashlib.sha256(seed.encode()).hexdigest()[:12], 16)


def import_csv(path: str, account_name: str = "Main Checking"):
    init_db()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    acct_id = 1

    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO accounts (firefly_id, name, account_type, currency, current_balance, active, updated_at)
            VALUES (?, ?, 'Asset account', 'EUR', 0.0, 1, ?)
            ON CONFLICT(firefly_id) DO UPDATE SET updated_at=excluded.updated_at
            """,
            (acct_id, account_name, now_iso),
        )

        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                date = row["date"][:10]                # YYYY-MM-DD
                raw_amt = float(row["amount"])         # negative = outflow, positive = inflow
                tx_type = "Withdrawal" if raw_amt < 0 else "Deposit"
                amt = abs(raw_amt)
                cp = row["counterparty"].strip()
                desc = row.get("description", "").strip()
                jid = stable_int_id(f"{date}|{raw_amt:.2f}|{cp}|{desc}")
                mk = normalize_merchant(cp, desc)

                conn.execute(
                    """
                    INSERT INTO transactions (
                        firefly_journal_id, date, calendar_month, tx_type, amount, signed_amount,
                        currency, source_account_id, source_account_name, dest_account_name,
                        counterparty, merchant_key, description, auto_effective_month, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'EUR', ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(firefly_journal_id) DO UPDATE SET
                        amount=excluded.amount,
                        signed_amount=excluded.signed_amount,
                        counterparty=excluded.counterparty,
                        merchant_key=excluded.merchant_key,
                        description=excluded.description,
                        synced_at=excluded.synced_at
                    """,
                    (
                        jid, date, date[:7], tx_type, amt, raw_amt,
                        acct_id, account_name, cp,
                        cp, mk, desc, date[:7], now_iso,
                    ),
                )

        conn.execute(
            "INSERT INTO sync_state (key, value, updated_at) VALUES ('last_sync', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (now_iso, now_iso),
        )

    # Run Two Cents's built-in intelligence pipeline
    apply_rules()
    run_fixed_and_month_alignment()
    detect_reimbursements()
    maybe_run_scheduled_backups()
```

---

## Rolling Backups Layout

Two Cents stores 4 hot SQLite snapshots in `TWOCENTS_BACKUP_DIR`:

- `pre_action.db` — Automatically captured before any UI, AI, or MCP write operation (lets you undo the last batch/edit).
- `hourly.db` — Updated once per hour.
- `daily.db` — Updated once per 24 hours.
- `weekly.db` — Updated once per 7 days.
- `backups.json` — Timestamps, action labels, and file sizes shown in **Settings → Database Backups**.

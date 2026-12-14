import json
import re
from datetime import datetime, timezone
import httpx
import pymysql
from . import config
from .config import (
    FIREFLY_DB_HOST,
    FIREFLY_DB_PORT,
    FIREFLY_DB_NAME,
    FIREFLY_DB_USER,
    FIREFLY_DB_PASSWORD,
    LOCATION_STRIP_PATTERNS,
)
from .db import db_session

ASSET_TYPES = ("Asset account", "Default account", "Loan", "Debt", "Mortgage")

_DEFAULT_LOCATION_WORDS = [
    "luxembourg", "amsterdam", "dublin", "paris", "lyon", "london", "berlin", "madrid",
]
_ALL_LOC = [re.escape(w) for w in dict.fromkeys(_DEFAULT_LOCATION_WORDS + list(LOCATION_STRIP_PATTERNS)) if w]
_CITY_SUFFIX_RE = re.compile(r"\b(" + "|".join(_ALL_LOC) + r")\b", re.I) if _ALL_LOC else None
_GLUED_SUFFIX_RE = (
    re.compile(r"(" + "|".join(re.escape(w[:6]) for w in LOCATION_STRIP_PATTERNS if len(w) >= 5) + r")[a-z]*$", re.I)
    if LOCATION_STRIP_PATTERNS
    else None
)
_NOISE_RE = re.compile(r"[^a-z0-9]+")


def normalize_merchant(counterparty: str, description: str = "") -> str:
    raw = (counterparty or description or "").strip()
    if not raw:
        return "unknown"
    # Clean common payment processor prefixes while keeping the brand
    s = raw.lower()
    s = re.sub(r"^(ccv\*|sumup\s*\*+|mol\*|sq\s*\*+|iz\s*\*+)", "", s).strip()
    if _GLUED_SUFFIX_RE:
        s = _GLUED_SUFFIX_RE.sub("", s)
    if _CITY_SUFFIX_RE:
        s = _CITY_SUFFIX_RE.sub(" ", s)
    s = _NOISE_RE.sub(" ", s).strip()
    s = re.sub(r"\s+", " ", s)
    return s[:64] if s else raw.lower()[:64]


def _connect_firefly_ro():
    return pymysql.connect(
        host=FIREFLY_DB_HOST,
        port=FIREFLY_DB_PORT,
        user=FIREFLY_DB_USER,
        password=FIREFLY_DB_PASSWORD,
        database=FIREFLY_DB_NAME,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=10,
        read_timeout=30,
        autocommit=True,
    )


def _fetch_from_mariadb() -> tuple[list[dict], list[dict], dict[int, list[str]], dict[int, str]]:
    """Fetch accounts, journals, tags, and notes from Firefly III MariaDB (SELECT-only)."""
    ff = _connect_firefly_ro()
    try:
        with ff.cursor() as cur:
            # 1. Fetch asset/savings/loan accounts + live balances
            cur.execute(
                """
                SELECT
                    a.id AS firefly_id,
                    a.name,
                    at.type AS account_type,
                    a.iban,
                    a.active,
                    COALESCE(SUM(CASE WHEN t.deleted_at IS NULL AND tj.deleted_at IS NULL THEN t.amount ELSE 0 END), 0) AS balance
                FROM accounts a
                JOIN account_types at ON at.id = a.account_type_id
                LEFT JOIN transactions t ON t.account_id = a.id
                LEFT JOIN transaction_journals tj ON tj.id = t.transaction_journal_id
                WHERE a.deleted_at IS NULL
                  AND at.type IN ('Asset account','Default account','Loan','Debt','Mortgage')
                GROUP BY a.id, a.name, at.type, a.iban, a.active
                ORDER BY a.id
                """
            )
            accounts = cur.fetchall()

            # 2. Fetch all active journals with source/dest accounts
            cur.execute(
                """
                SELECT
                    tj.id AS journal_id,
                    tj.transaction_group_id AS group_id,
                    DATE_FORMAT(tj.date, '%Y-%m-%d') AS tx_date,
                    tt.type AS tx_type,
                    COALESCE(tc.code, 'EUR') AS currency,
                    tj.description,
                    MAX(CASE WHEN t.amount < 0 THEN t.account_id END) AS src_id,
                    MAX(CASE WHEN t.amount < 0 THEN a.name END) AS src_name,
                    MAX(CASE WHEN t.amount < 0 THEN at.type END) AS src_type,
                    MAX(CASE WHEN t.amount > 0 THEN t.account_id END) AS dst_id,
                    MAX(CASE WHEN t.amount > 0 THEN a.name END) AS dst_name,
                    MAX(CASE WHEN t.amount > 0 THEN at.type END) AS dst_type,
                    ROUND(MAX(ABS(t.amount)), 2) AS amount
                FROM transaction_journals tj
                JOIN transaction_types tt ON tt.id = tj.transaction_type_id
                LEFT JOIN transaction_currencies tc ON tc.id = tj.transaction_currency_id
                JOIN transactions t ON t.transaction_journal_id = tj.id AND t.deleted_at IS NULL
                JOIN accounts a ON a.id = t.account_id
                JOIN account_types at ON at.id = a.account_type_id
                WHERE tj.deleted_at IS NULL
                GROUP BY tj.id, tj.transaction_group_id, tj.date, tt.type, tc.code, tj.description
                ORDER BY tj.date ASC, tj.id ASC
                """
            )
            journals = cur.fetchall()

            # 3. Fetch Firefly tags per journal
            cur.execute(
                """
                SELECT ttj.transaction_journal_id AS jid, tg.tag
                FROM tag_transaction_journal ttj
                JOIN tags tg ON tg.id = ttj.tag_id
                WHERE tg.deleted_at IS NULL
                """
            )
            tags_by_jid: dict[int, list[str]] = {}
            for row in cur.fetchall():
                tags_by_jid.setdefault(int(row["jid"]), []).append(row["tag"])

            # 4. Fetch Firefly notes per journal (polymorphic notes table)
            cur.execute(
                """
                SELECT noteable_id AS jid, text
                FROM notes
                WHERE deleted_at IS NULL
                  AND noteable_type LIKE '%TransactionJournal'
                """
            )
            notes_by_jid: dict[int, str] = {}
            for row in cur.fetchall():
                jid = int(row["jid"])
                txt = (row["text"] or "").strip()
                if txt:
                    notes_by_jid[jid] = (notes_by_jid.get(jid, "") + "\n" + txt).strip()
    finally:
        ff.close()
    return accounts, journals, tags_by_jid, notes_by_jid


_API_TX_TYPES = {
    "withdrawal": "Withdrawal",
    "deposit": "Deposit",
    "transfer": "Transfer",
    "opening balance": "Opening balance",
    "opening-balance": "Opening balance",
}


def _fetch_from_firefly_api(
    base_url: str | None = None,
    token: str | None = None,
    client: httpx.Client | None = None,
) -> tuple[list[dict], list[dict], dict[int, list[str]], dict[int, str]]:
    """Fetch accounts and transactions read-only from the Firefly III REST API v1."""
    url = (base_url if base_url is not None else config.FIREFLY_API_URL).rstrip("/")
    tok = (token if token is not None else config.FIREFLY_API_TOKEN).strip()
    if not url or not tok:
        raise ValueError("FIREFLY_API_URL and FIREFLY_API_TOKEN must be configured for REST API sync")

    headers = {"Authorization": f"Bearer {tok}", "Accept": "application/json"}
    owns_client = client is None
    if client is None:
        client = httpx.Client(timeout=30.0)

    def _get_paginated(path: str, params: dict | None = None) -> list[dict]:
        items: list[dict] = []
        page = 1
        while True:
            q = dict(params or {})
            q["page"] = page
            resp = client.get(f"{url}{path}", params=q, headers=headers)
            resp.raise_for_status()
            payload = resp.json()
            batch = payload.get("data") or []
            if not batch:
                break
            items.extend(batch)
            pg = (payload.get("meta") or {}).get("pagination") or {}
            total_pages = int(pg.get("total_pages") or 1)
            if page >= total_pages:
                break
            page += 1
        return items

    try:
        accounts: list[dict] = []
        for api_type, label_type in (("asset", "Asset account"), ("liabilities", "Loan")):
            for item in _get_paginated("/api/v1/accounts", {"type": api_type}):
                attr = item.get("attributes") or {}
                accounts.append(
                    {
                        "firefly_id": int(item["id"]),
                        "name": attr.get("name") or "",
                        "account_type": label_type,
                        "iban": attr.get("iban"),
                        "active": bool(attr.get("active", True)),
                        "balance": round(float(attr.get("current_balance") or 0.0), 2),
                    }
                )

        journals: list[dict] = []
        tags_by_jid: dict[int, list[str]] = {}
        notes_by_jid: dict[int, str] = {}

        for group in _get_paginated("/api/v1/transactions", {"limit": 100}):
            gid = int(group["id"])
            group_attrs = group.get("attributes") or {}
            group_title = group_attrs.get("group_title") or ""
            for part in group_attrs.get("transactions") or []:
                jid = int(part.get("transaction_journal_id") or gid)
                raw_type = str(part.get("type") or "").strip().lower()
                tx_type = _API_TX_TYPES.get(raw_type, raw_type.capitalize())
                journals.append(
                    {
                        "journal_id": jid,
                        "group_id": gid,
                        "tx_date": str(part.get("date") or "")[:10],
                        "tx_type": tx_type,
                        "currency": part.get("currency_code") or "EUR",
                        "description": part.get("description") or group_title or "",
                        "src_id": int(part["source_id"]) if part.get("source_id") is not None else None,
                        "src_name": part.get("source_name") or "",
                        "src_type": part.get("source_type") or "",
                        "dst_id": int(part["destination_id"]) if part.get("destination_id") is not None else None,
                        "dst_name": part.get("destination_name") or "",
                        "dst_type": part.get("destination_type") or "",
                        "amount": round(abs(float(part.get("amount") or 0.0)), 2),
                    }
                )
                tags = [str(t) for t in (part.get("tags") or []) if t]
                if tags:
                    tags_by_jid[jid] = tags
                note = (part.get("notes") or "").strip()
                if note:
                    notes_by_jid[jid] = note

        journals.sort(key=lambda r: (r["tx_date"], r["journal_id"]))
        return accounts, journals, tags_by_jid, notes_by_jid
    finally:
        if owns_client:
            client.close()


def _apply_firefly_snapshot(
    accounts: list[dict],
    journals: list[dict],
    tags_by_jid: dict[int, list[str]],
    notes_by_jid: dict[int, str],
    now_iso: str,
) -> dict:
    asset_ids = {int(a["firefly_id"]) for a in accounts}
    inserted = 0
    updated = 0
    removed = 0

    with db_session() as conn:
        cat_map = {r["slug"]: r["id"] for r in conn.execute("SELECT id, slug FROM categories")}
        transfer_cat_id = cat_map["transfer"]

        # Upsert accounts
        for a in accounts:
            conn.execute(
                """
                INSERT INTO accounts (firefly_id, name, account_type, currency, iban, current_balance, active, updated_at)
                VALUES (?, ?, ?, 'EUR', ?, ?, ?, ?)
                ON CONFLICT(firefly_id) DO UPDATE SET
                    name = excluded.name,
                    account_type = excluded.account_type,
                    iban = excluded.iban,
                    current_balance = excluded.current_balance,
                    active = excluded.active,
                    updated_at = excluded.updated_at
                """,
                (
                    int(a["firefly_id"]),
                    a["name"],
                    a["account_type"],
                    a["iban"],
                    round(float(a["balance"] or 0.0), 2),
                    1 if a["active"] else 0,
                    now_iso,
                ),
            )

        existing_ids = {r[0] for r in conn.execute("SELECT firefly_journal_id FROM transactions")}
        seen_ids = set()

        for j in journals:
            jid = int(j["journal_id"])
            seen_ids.add(jid)
            tx_date = str(j["tx_date"])
            cal_month = tx_date[:7]
            tx_type = j["tx_type"]
            amt = round(float(j["amount"] or 0.0), 2)
            src_id = int(j["src_id"]) if j["src_id"] is not None else None
            dst_id = int(j["dst_id"]) if j["dst_id"] is not None else None
            src_name = j["src_name"] or ""
            dst_name = j["dst_name"] or ""

            if tx_type == "Withdrawal":
                signed = -amt
                counterparty = dst_name
            elif tx_type == "Deposit":
                signed = amt
                counterparty = src_name
            elif tx_type == "Transfer":
                signed = 0.0
                counterparty = f"{src_name} -> {dst_name}"
            elif tx_type == "Opening balance":
                signed = amt if dst_id in asset_ids else -amt
                counterparty = "Opening Balance"
            else:
                signed = 0.0
                counterparty = dst_name or src_name

            mkey = normalize_merchant(counterparty, j["description"] or "")
            tags_json = json.dumps(tags_by_jid.get(jid, []), ensure_ascii=False)
            raw_notes = notes_by_jid.get(jid, "")

            if jid not in existing_ids:
                default_cat = transfer_cat_id if tx_type in ("Transfer", "Opening balance") else None
                default_src = "rule" if default_cat else "none"
                conn.execute(
                    """
                    INSERT INTO transactions (
                        firefly_journal_id, firefly_group_id, date, calendar_month, tx_type,
                        amount, signed_amount, currency,
                        source_account_id, source_account_name, dest_account_id, dest_account_name,
                        counterparty, merchant_key, description, notes_raw, firefly_tags,
                        auto_category_id, category_source, category_confidence,
                        auto_effective_month, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        jid,
                        int(j["group_id"]) if j["group_id"] is not None else None,
                        tx_date,
                        cal_month,
                        tx_type,
                        amt,
                        signed,
                        j["currency"] or "EUR",
                        src_id,
                        src_name,
                        dst_id,
                        dst_name,
                        counterparty,
                        mkey,
                        j["description"] or "",
                        raw_notes,
                        tags_json,
                        default_cat,
                        default_src,
                        1.0 if default_cat else 0.0,
                        cal_month,
                        now_iso,
                    ),
                )
                inserted += 1
            else:
                # Update raw Firefly fields ONLY — preserve all user overrides & computed categorization
                conn.execute(
                    """
                    UPDATE transactions SET
                        firefly_group_id = ?,
                        date = ?,
                        calendar_month = ?,
                        tx_type = ?,
                        amount = ?,
                        signed_amount = ?,
                        currency = ?,
                        source_account_id = ?,
                        source_account_name = ?,
                        dest_account_id = ?,
                        dest_account_name = ?,
                        counterparty = ?,
                        merchant_key = ?,
                        description = ?,
                        notes_raw = ?,
                        firefly_tags = ?,
                        synced_at = ?
                    WHERE firefly_journal_id = ?
                    """,
                    (
                        int(j["group_id"]) if j["group_id"] is not None else None,
                        tx_date,
                        cal_month,
                        tx_type,
                        amt,
                        signed,
                        j["currency"] or "EUR",
                        src_id,
                        src_name,
                        dst_id,
                        dst_name,
                        counterparty,
                        mkey,
                        j["description"] or "",
                        raw_notes,
                        tags_json,
                        now_iso,
                        jid,
                    ),
                )
                updated += 1

        # Remove journals that were deleted in Firefly
        deleted_ids = existing_ids - seen_ids
        if deleted_ids:
            placeholders = ",".join("?" for _ in deleted_ids)
            conn.execute(f"DELETE FROM transactions WHERE firefly_journal_id IN ({placeholders})", tuple(deleted_ids))
            removed = len(deleted_ids)

        conn.execute(
            """INSERT INTO sync_state (key, value, updated_at) VALUES ('last_sync', ?, ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
            (now_iso, now_iso),
        )

    return {
        "accounts": len(accounts),
        "total_journals": len(journals),
        "inserted": inserted,
        "updated": updated,
        "removed": removed,
        "synced_at": now_iso,
    }


def sync_from_firefly() -> dict:
    """Strictly read-only sync from Firefly III (REST API or SELECT-only MariaDB) into local SQLite."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    mode = (config.FIREFLY_SYNC_MODE or "auto").strip().lower()
    use_api = mode == "api" or (mode == "auto" and bool(config.FIREFLY_API_URL and config.FIREFLY_API_TOKEN))
    if use_api:
        accounts, journals, tags_by_jid, notes_by_jid = _fetch_from_firefly_api()
    else:
        accounts, journals, tags_by_jid, notes_by_jid = _fetch_from_mariadb()
    return _apply_firefly_snapshot(accounts, journals, tags_by_jid, notes_by_jid, now_iso)

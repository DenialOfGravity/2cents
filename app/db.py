import os
import sqlite3
from contextlib import contextmanager
from .config import DB_PATH, CUSTOM_RULES, MCP_ENABLED_DEFAULT, MCP_ALLOW_WRITES_DEFAULT

# Broad personal-finance categories (fully customizable in UI or via API/MCP)
DEFAULT_CATEGORIES = [
    # slug, name, kind (expense|income|transfer), color, icon, default_fixed, sort_order
    ("housing",       "Housing",                "expense",  "#6E78A8", "home",        1,  1),
    ("utilities",     "Utilities & Telecom",    "expense",  "#5B829E", "bolt",        1,  2),
    ("insurance",     "Insurance & Health",     "expense",  "#4E8E85", "heart",       0,  3),
    ("groceries",     "Groceries",              "expense",  "#63936E", "cart",        0,  4),
    ("dining",        "Dining & Delivery",      "expense",  "#C77844", "utensils",    0,  5),
    ("bars",          "Bars & Nightlife",       "expense",  "#AE6A7E", "glass",       0,  6),
    ("transport",     "Transport & Commute",    "expense",  "#5A8C96", "train",       0,  7),
    ("shopping",      "Shopping & Tech",        "expense",  "#8A72A6", "bag",         0,  8),
    ("entertainment", "Entertainment",          "expense",  "#C29B40", "ticket",      0,  9),
    ("subscriptions", "Subscriptions",          "expense",  "#9A6E9E", "repeat",      1, 10),
    ("lifestyle",     "Personal & Lifestyle",   "expense",  "#B86666", "sparkles",    0, 11),
    ("travel",        "Travel & Stays",         "expense",  "#5F84A2", "plane",       0, 12),
    ("gifts_social",  "Gifts & Social",         "expense",  "#C07A74", "gift",        0, 13),
    ("loans_fees",    "Loans & Cash",           "expense",  "#8E8479", "landmark",    0, 14),
    ("taxes_gov",     "Taxes & Government",     "expense",  "#B67300", "building",    0, 15),
    ("other",         "Uncategorized",          "expense",  "#746A60", "tag",         0, 16),
    ("income",        "Income",                 "income",   "#5B9A77", "arrow-down",  0, 17),
    ("transfer",      "Internal Transfer",      "transfer", "#5E544C", "arrows",      0, 18),
]

# Generic baseline merchant/description rules (case-insensitive substring).
# User-specific rules belong in CASH_PROFILE_FILE (config/profile.local.yaml) or UI rules (priority >= 100).
DEFAULT_RULES = [
    # pattern, match_type (substr|regex), category_slug, is_fixed (0|1|None), priority
    # Utilities & Telecom
    ("electric",               "substr", "utilities",     1, 70),
    ("water ",                 "substr", "utilities",     1, 70),
    ("telecom",                "substr", "utilities",     1, 75),
    ("internet",               "substr", "utilities",     1, 70),
    # Insurance & Health
    ("insurance",              "substr", "insurance",     1, 75),
    ("pharmacy",               "substr", "insurance",     0, 80),
    ("pharmacie",              "substr", "insurance",     0, 80),
    ("apotheek",               "substr", "insurance",     0, 80),
    ("hospital",               "substr", "insurance",     0, 75),
    ("clinic",                 "substr", "insurance",     0, 75),
    ("dentist",                "substr", "insurance",     0, 75),
    # Groceries
    ("supermarket",            "substr", "groceries",     0, 80),
    ("lidl",                   "substr", "groceries",     0, 85),
    ("aldi",                   "substr", "groceries",     0, 85),
    ("tesco",                  "substr", "groceries",     0, 85),
    ("sainsbury",              "substr", "groceries",     0, 85),
    ("whole foods",            "substr", "groceries",     0, 85),
    ("trader joe",             "substr", "groceries",     0, 85),
    ("grocery",                "substr", "groceries",     0, 75),
    # Dining & Delivery
    ("mcdonald",               "substr", "dining",        0, 85),
    ("uber *eats",             "substr", "dining",        0, 90),
    ("ubereats",               "substr", "dining",        0, 90),
    ("deliveroo",              "substr", "dining",        0, 90),
    ("doordash",               "substr", "dining",        0, 90),
    ("takeaway.com",           "substr", "dining",        0, 90),
    ("just eat",               "substr", "dining",        0, 90),
    ("burger king",            "substr", "dining",        0, 85),
    ("kfc ",                   "substr", "dining",        0, 85),
    ("starbucks",              "substr", "dining",        0, 85),
    ("bakery",                 "substr", "dining",        0, 75),
    ("boulangerie",            "substr", "dining",        0, 75),
    ("restaurant",             "substr", "dining",        0, 75),
    ("sushi",                  "substr", "dining",        0, 80),
    ("ramen",                  "substr", "dining",        0, 80),
    ("pizza",                  "substr", "dining",        0, 75),
    # Bars & Nightlife
    ("brasserie",              "substr", "bars",          0, 75),
    ("pub ",                   "substr", "bars",          0, 70),
    ("brewery",                "substr", "bars",          0, 80),
    # Transport & Commute
    ("uber *trip",             "substr", "transport",     0, 90),
    ("lyft",                   "substr", "transport",     0, 85),
    ("bolt ",                  "substr", "transport",     0, 80),
    ("eurostar",               "substr", "transport",     0, 85),
    ("flixbus",                "substr", "transport",     0, 85),
    ("lime ",                  "substr", "transport",     0, 75),
    ("parking",                "substr", "transport",     0, 75),
    # Travel & Stays
    ("hotel",                  "substr", "travel",        0, 75),
    ("airbnb",                 "substr", "travel",        0, 85),
    ("booking.com",            "substr", "travel",        0, 85),
    ("ryanair",                "substr", "travel",        0, 85),
    ("easyjet",                "substr", "travel",        0, 85),
    ("lufthansa",              "substr", "travel",        0, 85),
    ("airlines",               "substr", "travel",        0, 75),
    # Entertainment
    ("cinema",                 "substr", "entertainment", 0, 80),
    ("ticketmaster",           "substr", "entertainment", 0, 85),
    ("steam",                  "substr", "entertainment", 0, 80),
    ("playstation",            "substr", "entertainment", 0, 80),
    ("nintendo",               "substr", "entertainment", 0, 80),
    ("eventbrite",             "substr", "entertainment", 0, 80),
    ("bowling",                "substr", "entertainment", 0, 80),
    # Subscriptions
    ("google play",            "substr", "subscriptions", 1, 80),
    ("spotify",                "substr", "subscriptions", 1, 85),
    ("netflix",                "substr", "subscriptions", 1, 85),
    ("anthropic",              "substr", "subscriptions", 1, 85),
    ("openai",                 "substr", "subscriptions", 1, 85),
    ("cloudflare",             "substr", "subscriptions", 1, 85),
    ("apple.com/bill",         "substr", "subscriptions", 1, 85),
    ("youtube",                "substr", "subscriptions", 1, 85),
    ("patreon",                "substr", "subscriptions", 1, 85),
    ("discord",                "substr", "subscriptions", 1, 85),
    ("github",                 "substr", "subscriptions", 1, 85),
    ("proton",                 "substr", "subscriptions", 1, 80),
    # Shopping & Tech
    ("amzn",                   "substr", "shopping",      0, 85),
    ("amazon",                 "substr", "shopping",      0, 85),
    ("uniqlo",                 "substr", "shopping",      0, 85),
    ("ikea",                   "substr", "shopping",      0, 85),
    ("decathlon",              "substr", "shopping",      0, 85),
    ("mediamarkt",             "substr", "shopping",      0, 85),
    ("zara",                   "substr", "shopping",      0, 80),
    ("h&m",                    "substr", "shopping",      0, 80),
    # Personal & Lifestyle
    ("barber",                 "substr", "lifestyle",     0, 80),
    ("hair",                   "substr", "lifestyle",     0, 70),
    # Loans & Cash
    ("student loan",           "substr", "loans_fees",    1, 95),
    ("atm ",                   "substr", "loans_fees",    0, 85),
    ("cash withdrawal",        "substr", "loans_fees",    0, 85),
    ("bank fee",               "substr", "loans_fees",    1, 80),
    # Taxes & Government
    ("tax ",                   "substr", "taxes_gov",     0, 80),
    ("hmrc",                   "substr", "taxes_gov",     0, 85),
    ("irs ",                   "substr", "taxes_gov",     0, 85),
    ("embassy",                "substr", "taxes_gov",     0, 80),
    ("consulat",               "substr", "taxes_gov",     0, 80),
]

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('expense','income','transfer')),
    color TEXT NOT NULL DEFAULT '#746A60',
    icon TEXT NOT NULL DEFAULT 'tag',
    default_fixed INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 50
);

CREATE TABLE IF NOT EXISTS accounts (
    firefly_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    account_type TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'EUR',
    iban TEXT,
    current_balance REAL NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS transactions (
    firefly_journal_id INTEGER PRIMARY KEY,
    firefly_group_id INTEGER,
    date TEXT NOT NULL,                 -- YYYY-MM-DD
    calendar_month TEXT NOT NULL,       -- YYYY-MM
    tx_type TEXT NOT NULL,              -- Withdrawal, Deposit, Transfer, Opening balance
    amount REAL NOT NULL,               -- Always positive EUR amount
    signed_amount REAL NOT NULL,        -- Negative for outflow, positive for inflow (0 for internal transfer)
    currency TEXT NOT NULL DEFAULT 'EUR',
    source_account_id INTEGER,
    source_account_name TEXT,
    dest_account_id INTEGER,
    dest_account_name TEXT,
    counterparty TEXT NOT NULL DEFAULT '',
    merchant_key TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    notes_raw TEXT NOT NULL DEFAULT '',
    firefly_tags TEXT NOT NULL DEFAULT '[]',

    -- Auto-computed intelligence fields
    auto_category_id INTEGER REFERENCES categories(id),
    category_source TEXT NOT NULL DEFAULT 'none',   -- rule | llm | user | none
    category_confidence REAL NOT NULL DEFAULT 0.0,
    auto_effective_month TEXT NOT NULL,             -- Smart budget month (YYYY-MM)
    month_shift_reason TEXT,                        -- Why auto_effective_month != calendar_month
    auto_is_fixed INTEGER NOT NULL DEFAULT 0,
    fixed_series_key TEXT,

    -- User-owned local overrides (NEVER overwritten by Firefly sync!)
    user_category_id INTEGER REFERENCES categories(id),
    user_effective_month TEXT,
    user_is_fixed INTEGER,                          -- NULL = use auto, 0/1 = override
    user_excluded INTEGER NOT NULL DEFAULT 0,       -- Hide from spend/income analytics
    user_notes TEXT NOT NULL DEFAULT '',
    paperless_doc_id INTEGER,                       -- Optional manual/AI-linked Paperless doc ID
    paperless_doc_title TEXT,

    synced_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(date);
CREATE INDEX IF NOT EXISTS idx_tx_cal_month ON transactions(calendar_month);
CREATE INDEX IF NOT EXISTS idx_tx_eff_month ON transactions(auto_effective_month);
CREATE INDEX IF NOT EXISTS idx_tx_merchant ON transactions(merchant_key);
CREATE INDEX IF NOT EXISTS idx_tx_type ON transactions(tx_type);

CREATE TABLE IF NOT EXISTS merchant_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern TEXT NOT NULL,
    match_type TEXT NOT NULL DEFAULT 'substr',      -- substr | exact | regex
    category_id INTEGER NOT NULL REFERENCES categories(id),
    is_fixed INTEGER,
    priority INTEGER NOT NULL DEFAULT 50,
    source TEXT NOT NULL DEFAULT 'seed',            -- seed | user | llm
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_rules_uniq ON merchant_rules(pattern, match_type, source);

-- Group-purchase / split-bill reimbursements
CREATE TABLE IF NOT EXISTS reimbursement_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT UNIQUE NOT NULL,
    expense_journal_id INTEGER NOT NULL REFERENCES transactions(firefly_journal_id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','confirmed','rejected')),
    confidence REAL NOT NULL DEFAULT 0.7,
    match_type TEXT NOT NULL DEFAULT 'cluster',     -- cluster | single_split | full_refund
    explanation TEXT NOT NULL,
    total_reimbursed REAL NOT NULL,
    net_expense REAL NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    decided_at TEXT
);

CREATE TABLE IF NOT EXISTS reimbursement_links (
    group_id INTEGER NOT NULL REFERENCES reimbursement_groups(id) ON DELETE CASCADE,
    deposit_journal_id INTEGER NOT NULL REFERENCES transactions(firefly_journal_id) ON DELETE CASCADE,
    amount REAL NOT NULL,
    PRIMARY KEY (group_id, deposit_journal_id)
);

-- Unified Quick-Review Feed (Yes / No suggestions)
CREATE TABLE IF NOT EXISTS review_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('reimbursement','month_shift','category_check')),
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','confirmed','rejected')),
    title TEXT NOT NULL,
    subtitle TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.7,
    ref_id INTEGER,                                 -- group_id or journal_id
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    decided_at TEXT
);

-- Pre-generated LLM Financial Reports (stored locally)
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_type TEXT NOT NULL,                      -- monthly | weekly | trend | custom
    period_key TEXT NOT NULL,                       -- e.g. 2026-12, 2026-W50, rolling-6m
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    body_md TEXT NOT NULL,
    metrics_json TEXT NOT NULL DEFAULT '{}',
    model TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_reports_created ON reports(created_at DESC);

-- AI Prompt Box chat history
CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL DEFAULT 'default',
    role TEXT NOT NULL CHECK(role IN ('user','assistant')),
    content TEXT NOT NULL,
    tools_json TEXT NOT NULL DEFAULT '[]',
    actions_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- AI Action Proposals (Preview -> User clicks Apply; local DB only, never Firefly)
CREATE TABLE IF NOT EXISTS ai_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action_type TEXT NOT NULL,                      -- categorize_merchants | create_category | mark_fixed | shift_month | exclude_tx
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','applied','cancelled')),
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    preview_json TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    applied_at TEXT
);

CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def get_conn() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def db_session():
    conn = get_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db_session() as conn:
        conn.executescript(SCHEMA_SQL)
        # Lightweight migration for existing DBs
        cols = {r[1] for r in conn.execute("PRAGMA table_info(chat_messages)")}
        if "actions_json" not in cols:
            conn.execute("ALTER TABLE chat_messages ADD COLUMN actions_json TEXT NOT NULL DEFAULT '[]'")
        # Seed default categories
        for slug, name, kind, color, icon, default_fixed, sort_order in DEFAULT_CATEGORIES:
            conn.execute(
                """INSERT OR IGNORE INTO categories (slug, name, kind, color, icon, default_fixed, sort_order)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (slug, name, kind, color, icon, default_fixed, sort_order),
            )
        cat_map = {r["slug"]: r["id"] for r in conn.execute("SELECT id, slug FROM categories")}
        # Seed default deterministic merchant rules + optional user profile rules
        all_rules = list(DEFAULT_RULES)
        for cr in CUSTOM_RULES:
            if isinstance(cr, dict) and cr.get("pattern") and cr.get("category"):
                all_rules.append((
                    str(cr["pattern"]),
                    str(cr.get("match_type") or "substr"),
                    str(cr["category"]),
                    cr.get("is_fixed"),
                    int(cr.get("priority") or 90),
                ))
        for pattern, match_type, slug, is_fixed, priority in all_rules:
            cid = cat_map.get(slug)
            if cid:
                conn.execute(
                    """INSERT OR IGNORE INTO merchant_rules (pattern, match_type, category_id, is_fixed, priority, source)
                       VALUES (?, ?, ?, ?, ?, 'seed')""",
                    (pattern.lower(), match_type, cid, is_fixed, priority),
                )


def get_app_settings() -> dict:
    """Return runtime app/MCP settings (SQLite app_settings with env defaults)."""
    with db_session() as conn:
        rows = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM app_settings")}
    mcp_enabled = rows.get("mcp_enabled")
    mcp_writes = rows.get("mcp_allow_writes")
    return {
        "mcp_enabled": (mcp_enabled == "1") if mcp_enabled is not None else MCP_ENABLED_DEFAULT,
        "mcp_allow_writes": (mcp_writes == "1") if mcp_writes is not None else MCP_ALLOW_WRITES_DEFAULT,
    }


def set_app_setting(key: str, value: str) -> None:
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, datetime('now'))
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')
            """,
            (key, str(value)),
        )

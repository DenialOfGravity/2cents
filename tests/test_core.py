import app.analytics as analytics
import app.backup as backup
import app.db as db
import app.intelligence as intelligence
import app.mcp_server as mcp_server
import app.sync as sync


def _insert_tx(
    conn,
    *,
    jid: int,
    date: str,
    tx_type: str,
    amount: float,
    counterparty: str,
    description: str = "",
    cat_id: int | None = None,
    is_fixed: int = 0,
):
    signed = -abs(amount) if tx_type == "Withdrawal" else (abs(amount) if tx_type == "Deposit" else 0.0)
    mkey = sync.normalize_merchant(counterparty, description)
    cal_month = date[:7]
    conn.execute(
        """
        INSERT INTO transactions (
            firefly_journal_id, firefly_group_id, date, calendar_month, tx_type,
            amount, signed_amount, currency, source_account_id, source_account_name,
            dest_account_id, dest_account_name, counterparty, merchant_key, description,
            auto_category_id, category_source, category_confidence,
            auto_effective_month, auto_is_fixed, synced_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'EUR', 1, 'Checking', 2, ?, ?, ?, ?, ?, ?, 0.9, ?, ?, '2026-04-01T00:00:00Z')
        """,
        (
            jid,
            jid,
            date,
            cal_month,
            tx_type,
            abs(amount),
            signed,
            counterparty,
            counterparty,
            mkey,
            description,
            cat_id,
            "rule" if cat_id else "none",
            cal_month,
            is_fixed,
        ),
    )


def test_normalize_merchant():
    assert sync.normalize_merchant("CCV*Local Bakery Amsterdam") == "local bakery"
    assert sync.normalize_merchant("SumUp *Craft Coffee") == "craft coffee"
    assert sync.normalize_merchant("") == "unknown"


def test_db_init_and_settings(isolated_db):
    with db.db_session() as conn:
        cats = conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0]
        assert cats >= 15

    db.set_app_setting("mcp_enabled", "0")
    db.set_app_setting("mcp_allow_writes", "0")
    cfg = db.get_app_settings()
    assert cfg == {"mcp_enabled": False, "mcp_allow_writes": False}

    db.set_app_setting("mcp_enabled", "1")
    cfg = db.get_app_settings()
    assert cfg == {"mcp_enabled": True, "mcp_allow_writes": False}


def test_backup_snapshot_and_restore(isolated_db):
    with db.db_session() as conn:
        conn.execute(
            "INSERT INTO accounts (firefly_id, name, account_type, currency, current_balance, updated_at) VALUES (1, 'Checking', 'Asset account', 'EUR', 1000.0, '2026-01-01')"
        )

    snap = backup.snapshot_slot("pre_action", label="Before edit")
    assert snap["ok"] is True

    with db.db_session() as conn:
        conn.execute("UPDATE accounts SET current_balance = 123.0 WHERE firefly_id = 1")

    slots = {s["slot"]: s for s in backup.list_backups()}
    assert slots["pre_action"]["available"] is True

    restored = backup.restore_backup("pre_action")
    assert restored["ok"] is True

    with db.db_session() as conn:
        bal = conn.execute("SELECT current_balance FROM accounts WHERE firefly_id = 1").fetchone()[0]
    assert bal == 1000.0


def test_personal_deposit_detection_and_reimbursement(isolated_db):
    assert intelligence.is_personal_account_deposit(
        {"amount": 40.0, "counterparty": "BANKSYS", "description": "Payment from Alex Martin BIC KREDBEBB"}
    )
    assert (
        intelligence.extract_person_name(
            {"counterparty": "BANKSYS", "description": "Payment from Alex Martin"}
        )
        == "Alex Martin"
    )
    assert not intelligence.is_personal_account_deposit(
        {"amount": 45.0, "counterparty": "Amazon EU Sarl", "description": "Refund"}
    )

    with db.db_session() as conn:
        cats = {r["slug"]: r["id"] for r in conn.execute("SELECT id, slug FROM categories")}
        _insert_tx(conn, jid=101, date="2026-02-10", tx_type="Withdrawal", amount=120.0, counterparty="Concert Hall", description="Concert tickets", cat_id=cats["entertainment"])
        _insert_tx(conn, jid=102, date="2026-02-11", tx_type="Deposit", amount=40.0, counterparty="Alex Martin", description="Instant money transfer Concert tickets")
        _insert_tx(conn, jid=103, date="2026-02-12", tx_type="Deposit", amount=40.0, counterparty="Chris Taylor", description="Instant money transfer Concert tickets")

    out = intelligence.detect_reimbursements()
    assert out["clusters_found"] >= 1 or out["singles_found"] >= 1
    with db.db_session() as conn:
        row = conn.execute("SELECT expense_journal_id, total_reimbursed, net_expense FROM reimbursement_groups LIMIT 1").fetchone()
    assert row is not None
    assert row["expense_journal_id"] == 101
    assert row["total_reimbursed"] == 80.0
    assert row["net_expense"] == 40.0


def test_month_alignment_analytics_and_compare(isolated_db):
    with db.db_session() as conn:
        cats = {r["slug"]: r["id"] for r in conn.execute("SELECT id, slug FROM categories")}
        conn.execute(
            "INSERT INTO accounts (firefly_id, name, account_type, currency, current_balance, updated_at) VALUES (1, 'Checking', 'Asset account', 'EUR', 2500.0, '2026-04-01')"
        )
        # Monthly rent normally lands early each month, except Feb paid twice (Jan 30 counted -> wait: Apr paid twice on Apr 1 & Apr 30)
        for jid, dt in [(1, "2026-01-02"), (2, "2026-02-02"), (3, "2026-03-02"), (4, "2026-04-01"), (5, "2026-04-28")]:
            _insert_tx(conn, jid=jid, date=dt, tx_type="Withdrawal", amount=800.0, counterparty="City Housing", cat_id=cats["housing"], is_fixed=1)
        _insert_tx(conn, jid=6, date="2026-03-05", tx_type="Deposit", amount=3000.0, counterparty="Employer Payroll", cat_id=cats["income"], is_fixed=1)
        _insert_tx(conn, jid=7, date="2026-04-05", tx_type="Deposit", amount=3000.0, counterparty="Employer Payroll", cat_id=cats["income"], is_fixed=1)
        _insert_tx(conn, jid=8, date="2026-03-14", tx_type="Withdrawal", amount=150.0, counterparty="Fresh Market", cat_id=cats["groceries"])

    aligned = intelligence.run_fixed_and_month_alignment()
    assert aligned["fixed_series"] >= 1
    assert aligned["month_shifts"] == 1

    cmp_res = analytics.compare_months("2026-04", "2026-03", mode="aligned")
    assert cmp_res["month_a"]["fixed"] == 800.0
    assert cmp_res["month_b"]["fixed"] == 800.0
    assert cmp_res["delta_spend"] == -150.0

    sankey = analytics.get_monthly_sankey("2026-03", mode="aligned")
    assert len(sankey["nodes"]) > 0
    assert sankey["summary"]["total_income"] == 3000.0


def test_mcp_jsonrpc_read_only_and_disabled_modes(isolated_db):
    init_resp = mcp_server.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init_resp["result"]["protocolVersion"] == mcp_server.PROTOCOL_VERSION

    db.set_app_setting("mcp_allow_writes", "0")
    listed = mcp_server.handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in listed["result"]["tools"]}
    assert "get_monthly_overview" in names
    assert "create_category" not in names

    blocked = mcp_server.handle_jsonrpc(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "create_category", "arguments": {"name": "Test"}}}
    )
    assert blocked["error"]["code"] == -32003

    db.set_app_setting("mcp_enabled", "0")
    disabled = mcp_server.handle_jsonrpc({"jsonrpc": "2.0", "id": 4, "method": "ping"})
    assert disabled["error"]["code"] == -32003

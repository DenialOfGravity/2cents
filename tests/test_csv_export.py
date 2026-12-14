import csv
import io
from fastapi.testclient import TestClient
import pytest

import app.config as config
import app.db as db
import app.main as main


@pytest.fixture
def client_with_txs(tmp_path, monkeypatch):
    db_file = str(tmp_path / "csv_test.db")
    monkeypatch.setattr(config, "DB_PATH", db_file)
    monkeypatch.setattr(db, "DB_PATH", db_file)
    db.init_db()

    with db.db_session() as conn:
        cats = {r["slug"]: r["id"] for r in conn.execute("SELECT id, slug FROM categories")}
        conn.execute(
            """
            INSERT INTO transactions (
                firefly_journal_id, firefly_group_id, date, calendar_month, tx_type,
                amount, signed_amount, currency, source_account_id, source_account_name,
                dest_account_id, dest_account_name, counterparty, merchant_key, description,
                auto_category_id, category_source, category_confidence,
                auto_effective_month, auto_is_fixed, user_notes, synced_at
            ) VALUES
            (1, 1, '2026-03-10', '2026-03', 'Withdrawal', 42.50, -42.50, 'EUR', 1, 'Checking', 2, 'Shop A', '=SUM(A1:A2)', 'shop a', '+cmd|calc', ?, 'rule', 0.9, '2026-03', 0, '@malicious', '2026-03-10'),
            (2, 2, '2026-03-11', '2026-03', 'Withdrawal', 19.00, -19.00, 'EUR', 1, 'Checking', 3, 'Local Grocer', 'Local Grocer', 'local grocer', '   -2+3', ?, 'rule', 0.9, '2026-03', 0, '\t=1+1', '2026-03-11'),
            (3, 3, '2026-04-01', '2026-04', 'Deposit', 2500.00, 2500.00, 'EUR', 9, 'Employer', 1, 'Checking', 'Employer Corp', 'employer corp', 'Salary', ?, 'rule', 0.9, '2026-04', 1, 'Regular pay', '2026-04-01')
            """,
            (cats["shopping"], cats["groceries"], cats["income"]),
        )

    return TestClient(main.app)


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, ""),
        ("", ""),
        ("Normal Merchant", "Normal Merchant"),
        ("=SUM(A1:A2)", "'=SUM(A1:A2)"),
        ("+1+1", "'+1+1"),
        ("-cmd|calc", "'-cmd|calc"),
        ("@evil", "'@evil"),
        ("\t=1+1", "'\t=1+1"),
        ("\r=1+1", "'\r=1+1"),
        ("  -2+3", "'  -2+3"),
    ],
)
def test_csv_safe_cell(raw, expected):
    assert main._csv_safe_cell(raw) == expected


def test_export_csv_endpoint_bom_filters_and_safety(client_with_txs):
    res = client_with_txs.get("/api/transactions/export.csv?month=2026-03")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/csv")
    assert res.content.startswith(b"\xef\xbb\xbf")

    text = res.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == [
        "date",
        "effective_month",
        "tx_type",
        "amount",
        "signed_amount",
        "currency",
        "category",
        "counterparty",
        "merchant_key",
        "description",
        "source_account",
        "dest_account",
        "is_fixed",
        "notes",
    ]
    # Ordered date_desc by default: 2026-03-11 then 2026-03-10; April row filtered out
    assert len(rows) == 3
    r_mar11, r_mar10 = rows[1], rows[2]
    assert r_mar11[3] == "19.00"
    assert r_mar11[4] == "-19.00"
    assert r_mar11[9] == "'   -2+3"
    assert r_mar11[13] == "'\t=1+1"

    assert r_mar10[7] == "'=SUM(A1:A2)"
    assert r_mar10[9] == "'+cmd|calc"
    assert r_mar10[13] == "'@malicious"

import importlib
from pathlib import Path
from unittest.mock import patch

import app.config as config
import app.db as db
import app.sync as sync


class _FakeCursor:
    def __init__(self, accounts, journals):
        self._accounts = accounts
        self._journals = journals
        self._step = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, _sql, _params=None):
        self._step += 1

    def fetchall(self):
        if self._step == 1:
            return self._accounts
        if self._step == 2:
            return self._journals
        return []


class _FakeConn:
    def __init__(self, accounts, journals):
        self._cur = _FakeCursor(accounts, journals)

    def cursor(self):
        return self._cur

    def close(self):
        pass


def test_dockerfile_uses_twocents_env_and_healthcheck():
    root = Path(__file__).resolve().parent.parent
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    assert "TWOCENTS_DB_PATH=/data/2cents.db" in dockerfile
    assert "TWOCENTS_BACKUP_DIR=/data/backups" in dockerfile
    assert "CASH_DB_PATH" not in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert "/api/health" in dockerfile

    compose = (root / "docker-compose.example.yml").read_text(encoding="utf-8")
    assert "healthcheck:" in compose
    assert "condition: service_healthy" in compose


def test_config_and_sync_respect_twocents_currency(tmp_path, monkeypatch):
    db_file = str(tmp_path / "usd.db")
    monkeypatch.setenv("TWOCENTS_DB_PATH", db_file)
    monkeypatch.setenv("TWOCENTS_CURRENCY", "USD")
    importlib.reload(config)
    importlib.reload(db)
    importlib.reload(sync)

    try:
        assert config.CURRENCY_CODE == "USD"
        db.init_db()
        fake = _FakeConn(
            accounts=[{"firefly_id": 1, "name": "Checking", "account_type": "Asset account", "iban": None, "active": 1, "balance": 250.0}],
            journals=[
                {
                    "journal_id": 10,
                    "group_id": 10,
                    "tx_date": "2026-03-10",
                    "tx_type": "Withdrawal",
                    "currency": None,
                    "description": "Coffee Shop",
                    "src_id": 1,
                    "src_name": "Checking",
                    "src_type": "Asset account",
                    "dst_id": 99,
                    "dst_name": "Cafe",
                    "dst_type": "Expense account",
                    "amount": 4.5,
                }
            ],
        )
        with patch.object(sync, "_connect_firefly_ro", return_value=fake):
            res = sync.sync_from_firefly()
        assert res["inserted"] == 1
        with db.db_session() as conn:
            acct = conn.execute("SELECT currency FROM accounts WHERE firefly_id = 1").fetchone()
            tx = conn.execute("SELECT currency FROM transactions WHERE firefly_journal_id = 10").fetchone()
        assert acct["currency"] == "USD"
        assert tx["currency"] == "USD"
    finally:
        monkeypatch.delenv("TWOCENTS_CURRENCY", raising=False)
        monkeypatch.delenv("TWOCENTS_DB_PATH", raising=False)
        importlib.reload(config)
        importlib.reload(db)
        importlib.reload(sync)

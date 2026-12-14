import pytest

import app.backup as backup
import app.config as config
import app.db as db


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    """Point app config, DB sessions, and backups at a fresh temporary directory."""
    db_file = str(tmp_path / "2cents.db")
    backup_dir = str(tmp_path / "backups")

    monkeypatch.setattr(config, "DB_PATH", db_file)
    monkeypatch.setattr(config, "BACKUP_DIR", backup_dir)
    monkeypatch.setattr(db, "DB_PATH", db_file)
    monkeypatch.setattr(backup, "DB_PATH", db_file)
    monkeypatch.setattr(backup, "BACKUP_DIR", backup_dir)

    db.init_db()
    return tmp_path

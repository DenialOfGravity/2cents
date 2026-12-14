import os
from pathlib import Path
import yaml


def _env(primary: str, legacy: str, default: str = "") -> str:
    return os.environ.get(primary) or os.environ.get(legacy) or default


DB_PATH = _env("TWOCENTS_DB_PATH", "CASH_DB_PATH", "/data/2cents.db")
BACKUP_DIR = _env("TWOCENTS_BACKUP_DIR", "CASH_BACKUP_DIR", str(Path(DB_PATH).parent / "backups"))
PROFILE_FILE = _env("TWOCENTS_PROFILE_FILE", "CASH_PROFILE_FILE", "")

# Read-only Firefly III connection (direct MariaDB or REST API)
FIREFLY_SYNC_MODE = _env("FIREFLY_SYNC_MODE", "TWOCENTS_FIREFLY_SYNC_MODE", "auto").strip().lower()
FIREFLY_DB_HOST = os.environ.get("FIREFLY_DB_HOST", "127.0.0.1")
FIREFLY_DB_PORT = int(os.environ.get("FIREFLY_DB_PORT", "3306"))
FIREFLY_DB_NAME = os.environ.get("FIREFLY_DB_NAME", "firefly")
FIREFLY_DB_USER = os.environ.get("FIREFLY_DB_USER", "twocents_ro")
FIREFLY_DB_PASSWORD = os.environ.get("FIREFLY_DB_PASSWORD", "")
FIREFLY_API_URL = os.environ.get("FIREFLY_API_URL", "").rstrip("/")
FIREFLY_API_TOKEN = os.environ.get("FIREFLY_API_TOKEN", "").strip()

# OpenAI-compatible local LLM endpoint (e.g. llama.cpp, Ollama, vLLM)
LLM_ENDPOINT = os.environ.get("LLM_ENDPOINT", "http://127.0.0.1:8080/v1").rstrip("/")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
LLM_MODEL = os.environ.get("LLM_MODEL", "local-model")

# Optional Paperless-ngx read-only search integration (on-demand only; no background sync)
PAPERLESS_URL = os.environ.get("PAPERLESS_URL", "").rstrip("/")
PAPERLESS_PUBLIC_URL = os.environ.get("PAPERLESS_PUBLIC_URL", "").rstrip("/")
PAPERLESS_API_TOKEN = os.environ.get("PAPERLESS_API_TOKEN", "")

# MCP server defaults (can also be toggled live in Settings -> stored in app_settings)
MCP_ENABLED_DEFAULT = _env("TWOCENTS_MCP_ENABLED", "CASH_MCP_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
MCP_ALLOW_WRITES_DEFAULT = _env("TWOCENTS_MCP_ALLOW_WRITES", "CASH_MCP_ALLOW_WRITES", "true").strip().lower() in ("1", "true", "yes", "on")
MCP_PORT = int(_env("TWOCENTS_MCP_PORT", "CASH_MCP_PORT", "8001"))

CURRENCY_CODE = _env("TWOCENTS_CURRENCY", "CASH_CURRENCY", "EUR")
CURRENCY_SYMBOL = _env("TWOCENTS_CURRENCY_SYMBOL", "CASH_CURRENCY_SYMBOL", "€")


def _load_profile() -> dict:
    """Load optional user-specific YAML profile (employer patterns, label aliases, custom rules)."""
    candidates = [PROFILE_FILE, "/etc/2cents/profile.yaml", "/etc/cash/profile.yaml", "config/profile.local.yaml"]
    for p in candidates:
        if not p:
            continue
        fp = Path(p)
        if fp.is_file():
            try:
                data = yaml.safe_load(fp.read_text(encoding="utf-8")) or {}
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
    return {}


PROFILE = _load_profile()
OWNER_NAME = str(PROFILE.get("owner_name") or _env("TWOCENTS_OWNER_NAME", "CASH_OWNER_NAME", "")).strip()
LOCALE_HINT = str(PROFILE.get("locale_hint") or _env("TWOCENTS_LOCALE_HINT", "CASH_LOCALE_HINT", "")).strip()
EMPLOYER_PATTERNS = [str(x).lower() for x in (PROFILE.get("employer_patterns") or []) if x]
EMPLOYER_LABEL = str(PROFILE.get("employer_label") or "Salary").strip()
LABEL_OVERRIDES = {str(k).lower(): str(v) for k, v in (PROFILE.get("label_overrides") or {}).items()}
NON_PERSONAL_PATTERNS = [str(x).lower() for x in (PROFILE.get("non_personal_patterns") or []) if x]
MERCHANT_ALIASES_EXTRA = {
    str(k).lower(): [str(v).lower() for v in vals]
    for k, vals in (PROFILE.get("merchant_aliases") or {}).items()
    if isinstance(vals, list)
}
CUSTOM_RULES = PROFILE.get("rules") or []
LOCATION_STRIP_PATTERNS = [str(x).lower() for x in (PROFILE.get("location_strip_words") or []) if x]

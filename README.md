<p align="left">
  <img src="static/logo-wordmark.svg" alt="2cents" height="44" />
</p>

# Two Cents (`2cents`) — Local-First Personal Finance Dashboard & AI Analyst

**Two Cents** (`2cents` / `2c`) is a lightweight, mobile-first Progressive Web App (PWA) and local AI financial analyst built to sit read-only alongside [Firefly III](https://www.firefly-iii.org/) (or any custom importer writing to its open SQLite schema).

It never writes back to your banking database. Instead, it maintains its own local SQLite copy for smart categorization, payday/fixed-bill month alignment, group-purchase reimbursement matching, interactive cashflow Sankey diagrams, local LLM querying with one-tap **Apply** proposals, rolling backups, and a local-only **Model Context Protocol (MCP)** server.

---

## Key Features

- **Strict Read-Only Banking Sync** — Connects to Firefly III's MariaDB using a `SELECT`-only database user. All local tweaks (categories, fixed-cost overrides, group splits, notes, exclusions) live exclusively in Two Cents's local SQLite DB.
- **Smart Month Alignment** — Aligns recurring monthly salaries and fixed bills (rent, utilities, insurance, subscriptions, loans) to their intended budget month so early/late posting dates never cause false double-bill months.
- **Group Purchase & Reimbursement Matching** — Detects personal-account repayments from named people and lets you confirm, edit, or manually link splits from any transaction. Toggle **Net** vs **Gross** anytime.
- **Interactive Pan/Zoom Sankey** — Portrait-friendly monthly and multi-month average cashflow Sankey diagrams with zero-crossing ribbons, uniform scale, and tap-to-expand branches down to individual merchants and transactions.
- **Manage Hub (Queue · Categories · Merchants)** — Review suggested group splits and categorizations, create/edit/delete categories with data-driven suggestions, and browse/filter/sort all merchants and people with one-tap custom category picking.
- **Local LLM Analyst (`Ask AI`)** — Connects to any OpenAI-compatible local endpoint (`llama.cpp`, Ollama, vLLM):
  - Strictly grounded tool calls (`get_monthly_overview`, `compare_months`, `get_category_trends`, `list_merchants`, `search_transactions`, `get_repayment_candidates`, `search_paperless`).
  - One-tap **Apply** preview cards for merchant/transaction categorization, reimbursement linking, and freeform multi-step action plans (`propose_action_plan`).
  - Server-side background job execution with 3-second SSE heartbeats and automatic resume across phone screen locks or tab switches.
  - Optional PWA notifications when long local-LLM prompts finish (clicking the notification opens that exact chat thread).
  - Scheduled weekly/monthly/6M trend Markdown reports.
- **On-Demand Paperless-ngx Receipt Lookup** — Search your Paperless-ngx instance on demand and link direct document URLs to transactions without syncing documents into Two Cents.
- **Rolling Database Backups** — Maintains 4 SQLite hot backups (`Before Last Change`, `Hourly`, `Daily`, `Weekly`) with one-click verified restore in Settings.
- **Local-Only MCP Server** — Exposes 14 read tools and 13 write tools over Streamable HTTP (`:8001/mcp`) and `stdio`, with live **ON/OFF** and **Read-Only** toggles in Settings and `.env`.

---

## Architecture

```
Firefly III DB (SELECT-only)  ──┐
  (or any custom importer)      │
                                ▼
                     ┌────────────────────┐
                     │ Two Cents (FastAPI)│◄──► SQLite DB + 4 Rolling Backups
                     │  Web/PWA (:8000)   │
                     └─────────┬──────────┘
                               │
         ┌─────────────────────┼─────────────────────┐
         ▼                     ▼                     ▼
  Local LLM API        Paperless-ngx API      Local MCP Server
 (OpenAI-compat)       (on-demand links)     (:8001 / stdio, LAN-only)
```

---

## Quick Start

### 1. Configure Environment & Profile

```bash
cp .env.example .env
cp config/profile.example.yaml config/profile.local.yaml
```

Edit `.env` with your read-only Firefly III connection (REST API token **or** `SELECT`-only MariaDB credentials), local LLM endpoint, and optional Paperless-ngx URL/token.
Edit `config/profile.local.yaml` with your own employer patterns, recurring bill labels, and custom merchant rules (both `.env` and `config/profile.local.yaml` are gitignored).

#### Option A: Firefly III REST API (PostgreSQL, MariaDB, or SQLite)

Set `FIREFLY_API_URL` and a Personal Access Token in `FIREFLY_API_TOKEN` inside `.env`. Only `GET` requests are issued.

#### Option B: Creating a strictly `SELECT`-only Firefly III MariaDB user

```sql
CREATE USER 'twocents_ro'@'%' IDENTIFIED BY 'strong-random-password';
GRANT SELECT ON firefly.* TO 'twocents_ro'@'%';
FLUSH PRIVILEGES;
```

### 2A. Run with Docker Compose

```bash
cp docker-compose.example.yml docker-compose.yml
docker compose up -d --build
```

Run your initial sync:

```bash
docker compose exec twocents python cli.py sync
```

### 2B. Run Bare-Metal / Systemd (Python 3.11+)

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# Load .env and initialize/sync
set -a; source .env; set +a
python cli.py sync

# Start Web UI / API (port 8000)
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1

# Optional: Start Local-Only MCP Server (port 8001)
uvicorn app.mcp_server:mcp_app --host 0.0.0.0 --port 8001 --workers 1
```

### 3. Reverse Proxy & Authentication (Recommended)

Two Cents intentionally delegates authentication to your reverse proxy (e.g., Nginx + Authelia / Authentik / Tailscale):

- Proxy `https://2cents.yourdomain.local` → `http://<2cents-host>:8000`.
- Disable proxy buffering on `/api/ai/` so SSE streaming and heartbeats flow immediately:
  ```nginx
  location ^~ /api/ai/ {
      proxy_buffering off;
      proxy_cache off;
      chunked_transfer_encoding on;
      add_header X-Accel-Buffering "no" always;
      proxy_pass http://<2cents-host>:8000;
  }
  ```
- **Never** proxy port `8001` (MCP) publicly. The MCP server also blocks any request containing `X-Forwarded-*` headers or non-RFC1918 source IPs.

### 4. Scheduled Tasks (Optional)

```bash
# Fast rule-based sync + alignment + rolling backups (e.g. every 4 hours)
python cli.py sync

# Daily LLM categorization for unknown merchants (e.g. 06:25)
python cli.py sync --llm --batches=4

# Weekly / Monthly / Trend AI reports
python cli.py report weekly
python cli.py report monthly
python cli.py report trend
```

---

## Documentation

- **[Data Format & Custom Importers](docs/DATA_FORMAT.md)** — Full SQLite schema and guide to writing your own importer from CSV, OFX, YNAB, GoCardless, or any other banking source.
- **[Local MCP Server Guide](docs/MCP.md)** — Read/Write tool catalog, security controls, and client configuration.

---

## License

PolyForm Noncommercial License 1.0.0 (`PolyForm-Noncommercial-1.0.0`) — free for personal, hobby, educational, and noncommercial use; commercial use is not permitted without a separate license. See [LICENSE](LICENSE).

`Required Notice: Copyright 2026 Two Cents (https://github.com/DenialOfGravity/2cents)`

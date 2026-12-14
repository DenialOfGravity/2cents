# Two Cents (`2cents`) Local-Only MCP Server

Two Cents includes a built-in **Model Context Protocol (MCP `2025-03-26`)** server (`app/mcp_server.py`) so external AI assistants, desktop clients, or home-server orchestrators can query and manage your local financial data cleanly.

---

## Security & Access Controls

1. **Strictly Local / LAN / Tailscale Only**
   - Served on a dedicated port (`TWOCENTS_MCP_PORT`, default `8001`), separate from the web UI (`8000`), and never intended to be exposed through a public reverse proxy.
   - Defense-in-depth middleware rejects any request carrying `X-Forwarded-For`, `X-Forwarded-Host`, `CF-Connecting-IP`, or `Forwarded` headers, as well as any non-local client IP (`HTTP 403`). Loopback (`127.0.0.0/8`, `::1`), RFC1918 private LAN ranges, link-local, and Tailscale (`100.64.0.0/10` CGNAT and `fd7a:115c:a1e0::/48` ULA, including IPv4-mapped `::ffff:`) are allowed.
   - Cross-origin browser requests (`Origin` mismatching `Host` or `Sec-Fetch-Site: cross-site`) are blocked with `HTTP 403` to protect against DNS-rebinding attacks.
2. **Never Touches Your Banking Database**
   - Every write tool operates exclusively on Two Cents's local SQLite copy and automatically takes a `pre_action.db` rolling backup before modifying data.
3. **Live ON/OFF & Read-Only Controls**
   - Toggle **MCP Server (`On` / `Off`)** and **MCP Permissions (`Read` / `Write`)** live inside **Settings** in the Two Cents web UI, or set defaults in `.env`:
     ```env
     TWOCENTS_MCP_ENABLED=true
     TWOCENTS_MCP_ALLOW_WRITES=false   # strictly read-only mode
     ```
   - When set to **Read-Only**:
     - `tools/list` returns **only** the 14 read tools (all write tools are hidden).
     - Calling any write tool directly is rejected with JSON-RPC error `-32003`.
   - When **Off**:
     - `/mcp` returns `HTTP 503` and `stdio` returns JSON-RPC error `-32003`.

---

## Transports

### 1. Streamable HTTP (LAN)

- **Endpoint**: `POST http://<2cents-host>:8001/mcp`
- **Health**: `GET http://<2cents-host>:8001/health`

Example client config (Streamable HTTP):

```json
{
  "mcpServers": {
    "2cents": {
      "url": "http://<2cents-host>:8001/mcp"
    }
  }
}
```

### 2. Stdio (Local / SSH)

```json
{
  "mcpServers": {
    "2cents": {
      "command": "/opt/2cents/venv/bin/python",
      "args": ["-m", "app.mcp_server", "--stdio"],
      "cwd": "/opt/2cents"
    }
  }
}
```

---

## Tool Catalog

### Read-Only Tools (14) — Always Available When MCP Is Enabled

| Tool | Description |
|---|---|
| `get_monthly_overview` | Account balances + monthly income, fixed, variable, and savings series |
| `compare_months` | Side-by-side comparison of two `YYYY-MM` months with category deltas and top drivers |
| `get_category_trends` | Category totals, monthly averages, 3M trends, and top merchants |
| `get_sankey` | Monthly or multi-month average Sankey cashflow graph |
| `list_categories` | All categories with IDs, slugs, colors, merchant counts, and totals |
| `list_category_suggestions` | Data-driven suggested categories based on your merchants |
| `list_merchants` | Searchable, filterable, sortable list of merchants and people (`Withdrawal`/`Deposit`) |
| `search_transactions` | Search transactions with extracted bank transfer memos (supports `\|` OR queries) |
| `get_transaction` | Full details for a single transaction by journal ID |
| `get_repayment_candidates` | All personal deposits around an expense (`-7d` to `+45d`) with bank transfer memos |
| `list_review_queue` | Open or resolved review queue items |
| `search_paperless` | On-demand read-only Paperless-ngx search returning direct links |
| `list_reports` | List stored AI financial reports |
| `list_backups` | Status and timestamps of the 4 rolling backup slots |

### Write Tools (13) — Strictly Blocked When Read-Only

| Tool | Description |
|---|---|
| `create_category` | Create a new expense category |
| `update_category` | Rename, recolor, or toggle `default_fixed` on a category |
| `delete_category` | Delete a custom category and reassign its transactions/rules |
| `categorize_merchant` | Set category / fixed flag for a `merchant_key` and persist a user rule |
| `categorize_transactions` | Assign a category to specific transaction journal IDs |
| `update_transaction` | Update any local field on a transaction (`category_id`, `effective_month`, `is_fixed`, `excluded`, `notes`, `paperless_doc_id`) |
| `link_reimbursements` | Link expense(s) to refund/repayment deposit(s) |
| `unlink_reimbursements` | Remove reimbursement links on an expense |
| `resolve_review_item` | Confirm or reject a pending review item |
| `execute_action_plan` | Atomically execute a multi-step composite plan across any supported operations |
| `propose_action` | Create a pending preview proposal in Two Cents DB without applying yet |
| `apply_action` | Apply or cancel a pending proposal by `action_id` |
| `restore_backup` | Restore one of the 4 rolling backup slots (`pre_action`, `hourly`, `daily`, `weekly`) |

---

## Resources

- `twocents://overview` — Current balances and 6-month cashflow summary
- `twocents://categories` — Full category list with totals
- `twocents://merchants` — Top 100 merchants by spend
- `twocents://review-queue` — Pending review items
- `twocents://backups` — Rolling backup slot status

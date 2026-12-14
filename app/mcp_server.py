"""
Two Cents (2cents) Local-Only MCP Server (Model Context Protocol 2025-03-26).

Supports:
  1. Streamable HTTP on dedicated local port (default :8001, /mcp)
     - NEVER exposed via external reverse proxy; rejects X-Forwarded-* headers & non-RFC1918 clients.
     - Can be switched ON/OFF or locked to READ-ONLY mode live from Settings or env vars
       (TWOCENTS_MCP_ENABLED, TWOCENTS_MCP_ALLOW_WRITES).
  2. Stdio transport for local/SSH MCP clients:
     python -m app.mcp_server --stdio

All write tools operate strictly on Two Cents's local SQLite database and NEVER write to Firefly III.
Every write tool automatically takes a 'pre_action' rolling backup snapshot before modifying data.
"""

import ipaddress
import json
import sys
from typing import Any
from urllib.parse import urlparse
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .config import MCP_PORT
from .db import init_db, db_session, get_app_settings
from .backup import list_backups, restore_backup, snapshot_pre_action
from .analytics import (
    get_overview,
    get_category_trends,
    compare_months,
    get_monthly_sankey,
    get_average_sankey,
)
from .intelligence import suggest_repayments_for_expense
from .llm import (
    _execute_tool,
    apply_ai_action,
    cancel_ai_action,
    search_paperless_on_demand,
    _create_categorize_proposal,
    _create_categorize_transactions_proposal,
    _create_mark_fixed_proposal,
    _create_shift_month_proposal,
    _create_link_reimbursements_proposal,
    _create_category_proposal,
    _create_action_plan_proposal,
)
from .main import (
    api_categories,
    api_category_suggestions,
    api_category_create,
    api_category_patch,
    api_category_delete,
    api_merchants_list,
    api_merchant_patch,
    api_review_list,
    api_review_decide,
    patch_transaction,
    CategoryCreate,
    CategoryPatch,
    MerchantPatch,
    ReviewDecision,
    TxPatch,
)

SERVER_INFO = {"name": "2cents-local-mcp", "version": "1.2.0"}
PROTOCOL_VERSION = "2025-03-26"

# ==================== READ-ONLY MCP TOOLS ====================
MCP_READ_TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_monthly_overview",
        "description": "[READ] Account balances and monthly income, fixed spend, variable spend, and savings series.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "months": {"type": "integer", "description": "Recent months count (1-24, default 12)"},
                "mode": {"type": "string", "enum": ["aligned", "calendar"], "default": "aligned"},
                "net": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "compare_months",
        "description": "[READ] Side-by-side comparison of two YYYY-MM months with category deltas and top drivers.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "month_a": {"type": "string"},
                "month_b": {"type": "string"},
                "mode": {"type": "string", "enum": ["aligned", "calendar"], "default": "aligned"},
                "net": {"type": "boolean", "default": True},
            },
            "required": ["month_a", "month_b"],
        },
    },
    {
        "name": "get_category_trends",
        "description": "[READ] Spending totals, monthly averages, 3M trends, and top merchants per category.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "category_slug": {"type": "string"},
                "months": {"type": "integer", "default": 6},
                "mode": {"type": "string", "enum": ["aligned", "calendar"], "default": "aligned"},
                "net": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "get_sankey",
        "description": "[READ] Monthly or multi-month average cashflow Sankey nodes and links.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["monthly", "average"], "default": "monthly"},
                "month": {"type": "string"},
                "window": {"type": "integer", "default": 6},
                "mode": {"type": "string", "enum": ["aligned", "calendar"], "default": "aligned"},
                "net": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "list_categories",
        "description": "[READ] List all categories with IDs, slugs, colors, merchant counts, tx counts, and totals.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_category_suggestions",
        "description": "[READ] List data-driven suggested categories based on existing merchant patterns.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_merchants",
        "description": "[READ] List distinct merchants or people (Withdrawal/Deposit) with category, fixed flag, count, and total.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "category": {"type": "string"},
                "entity_type": {"type": "string", "enum": ["all", "merchant", "person"], "default": "all"},
                "tx_type": {"type": "string", "enum": ["Withdrawal", "Deposit", "all"], "default": "Withdrawal"},
                "sort": {"type": "string", "enum": ["spend_desc", "spend_asc", "count_desc", "name_asc", "recent_desc", "cat_asc"], "default": "spend_desc"},
                "limit": {"type": "integer", "default": 50},
            },
        },
    },
    {
        "name": "search_transactions",
        "description": "[READ] Search local transactions with payment memos. Supports '|' OR query terms.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "category_slug": {"type": "string"},
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
                "min_amount": {"type": "number"},
                "tx_type": {"type": "string", "enum": ["Withdrawal", "Deposit"]},
                "sort_by": {"type": "string", "enum": ["date_desc", "amount_desc"], "default": "date_desc"},
                "limit": {"type": "integer", "default": 30},
            },
        },
    },
    {
        "name": "get_transaction",
        "description": "[READ] Get full details for a single transaction by firefly_journal_id.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {"journal_id": {"type": "integer"}},
            "required": ["journal_id"],
        },
    },
    {
        "name": "get_repayment_candidates",
        "description": "[READ] Find all personal account deposits around an expense_id (-7d to +45d) with bank transfer memos.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {"expense_id": {"type": "integer"}},
            "required": ["expense_id"],
        },
    },
    {
        "name": "list_review_queue",
        "description": "[READ] List pending or resolved review queue items (group splits, category suggestions).",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {"status": {"type": "string", "enum": ["pending", "confirmed", "rejected", "all"], "default": "pending"}},
        },
    },
    {
        "name": "search_paperless",
        "description": "[READ] On-demand read-only Paperless-ngx document lookup returning clickable links.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "default": 6}},
            "required": ["query"],
        },
    },
    {
        "name": "list_reports",
        "description": "[READ] List generated financial reports stored in Two Cents.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "default": 10}}},
    },
    {
        "name": "list_backups",
        "description": "[READ] List available rolling database backup slots (pre_action, hourly, daily, weekly).",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {"type": "object", "properties": {}},
    },
]

# ==================== WRITE MCP TOOLS (Blocked when read-only!) ====================
MCP_WRITE_TOOLS: list[dict[str, Any]] = [
    {
        "name": "create_category",
        "description": "[WRITE] Create a new expense category in Two Cents's local DB.",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "color": {"type": "string", "default": "#3B82F6"},
                "default_fixed": {"type": "boolean", "default": False},
            },
            "required": ["name"],
        },
    },
    {
        "name": "update_category",
        "description": "[WRITE] Rename, recolor, or toggle default_fixed on an existing category.",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "category_id": {"type": "integer"},
                "name": {"type": "string"},
                "color": {"type": "string"},
                "default_fixed": {"type": "boolean"},
            },
            "required": ["category_id"],
        },
    },
    {
        "name": "delete_category",
        "description": "[WRITE] Delete a custom category, reassigning its items to Uncategorized or reassign_to_id.",
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "category_id": {"type": "integer"},
                "reassign_to_id": {"type": "integer"},
            },
            "required": ["category_id"],
        },
    },
    {
        "name": "categorize_merchant",
        "description": "[WRITE] Set category and/or fixed status for a merchant_key and persist a local rule.",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "merchant_key": {"type": "string"},
                "category_id": {"type": "integer"},
                "is_fixed": {"type": "boolean"},
                "tx_type": {"type": "string", "enum": ["Withdrawal", "Deposit"], "default": "Withdrawal"},
            },
            "required": ["merchant_key"],
        },
    },
    {
        "name": "categorize_transactions",
        "description": "[WRITE] Assign a category to specific transaction journal IDs.",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "journal_ids": {"type": "array", "items": {"type": "integer"}},
                "category_name": {"type": "string"},
            },
            "required": ["journal_ids", "category_name"],
        },
    },
    {
        "name": "update_transaction",
        "description": "[WRITE] Update any local metadata field on a transaction (category_id, effective_month, is_fixed, excluded, notes, paperless_doc_id).",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "journal_id": {"type": "integer"},
                "category_id": {"type": "integer"},
                "apply_to_merchant": {"type": "boolean", "default": False},
                "effective_month": {"type": "string"},
                "is_fixed": {"type": "boolean"},
                "excluded": {"type": "boolean"},
                "notes": {"type": "string"},
                "paperless_doc_id": {"type": "integer"},
                "paperless_doc_title": {"type": "string"},
            },
            "required": ["journal_id"],
        },
    },
    {
        "name": "link_reimbursements",
        "description": "[WRITE] Link Withdrawal expense(s) to Deposit refund/reimbursement transaction(s).",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "links": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "expense_id": {"type": "integer"},
                            "deposit_ids": {"type": "array", "items": {"type": "integer"}},
                            "note": {"type": "string"},
                        },
                        "required": ["expense_id", "deposit_ids"],
                    },
                }
            },
            "required": ["links"],
        },
    },
    {
        "name": "unlink_reimbursements",
        "description": "[WRITE] Remove confirmed reimbursement links for an expense_id.",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {"expense_id": {"type": "integer"}},
            "required": ["expense_id"],
        },
    },
    {
        "name": "resolve_review_item",
        "description": "[WRITE] Confirm or reject a pending review queue item by ID.",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "integer"},
                "decision": {"type": "string", "enum": ["confirmed", "rejected"]},
                "category_id": {"type": "integer"},
            },
            "required": ["item_id", "decision"],
        },
    },
    {
        "name": "execute_action_plan",
        "description": "[WRITE] Atomically execute a freeform multi-step action plan (supports create/update/delete_category, categorize_merchants/transactions, mark_fixed, shift_month, set_excluded, set_notes, link/unlink_reimbursements, resolve_review_item).",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "operations": {"type": "array", "items": {"type": "object"}},
                "apply_immediately": {"type": "boolean", "default": True},
            },
            "required": ["title", "operations"],
        },
    },
    {
        "name": "propose_action",
        "description": "[WRITE] Create a pending AI action proposal in Two Cents DB without applying yet.",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "action_type": {
                    "type": "string",
                    "enum": ["categorize_merchants", "categorize_transactions", "mark_fixed", "shift_month", "link_reimbursements", "create_category", "action_plan"],
                },
                "params": {"type": "object"},
            },
            "required": ["action_type", "params"],
        },
    },
    {
        "name": "apply_action",
        "description": "[WRITE] Apply or cancel a pending AI action proposal by action_id.",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "action_id": {"type": "integer"},
                "cancel": {"type": "boolean", "default": False},
            },
            "required": ["action_id"],
        },
    },
    {
        "name": "restore_backup",
        "description": "[WRITE] Restore a rolling database backup slot (pre_action, hourly, daily, weekly).",
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot": {"type": "string", "enum": ["pre_action", "hourly", "daily", "weekly"]},
            },
            "required": ["slot"],
        },
    },
]

READ_TOOL_NAMES = {t["name"] for t in MCP_READ_TOOLS}
WRITE_TOOL_NAMES = {t["name"] for t in MCP_WRITE_TOOLS}

MCP_RESOURCES = [
    {"uri": "twocents://overview", "name": "Two Cents Overview", "description": "Account balances & recent monthly cashflow summary", "mimeType": "application/json"},
    {"uri": "twocents://categories", "name": "Two Cents Categories", "description": "All categories with spend totals and merchant counts", "mimeType": "application/json"},
    {"uri": "twocents://merchants", "name": "Two Cents Top Merchants", "description": "Top 100 merchants by spend", "mimeType": "application/json"},
    {"uri": "twocents://review-queue", "name": "Pending Review Queue", "description": "Open review items awaiting confirmation", "mimeType": "application/json"},
    {"uri": "twocents://backups", "name": "Database Backups", "description": "Status of rolling database backups", "mimeType": "application/json"},
]


def _call_mcp_tool(name: str, args: dict[str, Any]) -> Any:
    # --- Read tools ---
    if name == "get_monthly_overview":
        n = max(1, min(24, int(args.get("months") or 12)))
        ov = get_overview(mode=args.get("mode", "aligned"), net_mode=bool(args.get("net", True)))
        return {
            "total_balance": ov["total_balance"],
            "checking_balance": ov["checking_balance"],
            "savings_balance": ov["savings_balance"],
            "active_month": ov["active_month"],
            "pending_reviews": ov["pending_reviews"],
            "months": ov["monthly_series"][-n:],
        }

    if name == "compare_months":
        return compare_months(
            args["month_a"],
            args["month_b"],
            mode=args.get("mode", "aligned"),
            net_mode=bool(args.get("net", True)),
        )

    if name == "get_category_trends":
        return get_category_trends(
            category_slug=args.get("category_slug"),
            months_window=max(3, min(36, int(args.get("months") or 6))),
            mode=args.get("mode", "aligned"),
            net_mode=bool(args.get("net", True)),
        )

    if name == "get_sankey":
        mode = args.get("mode", "aligned")
        net = bool(args.get("net", True))
        if args.get("kind") == "average":
            return get_average_sankey(window_months=max(3, min(24, int(args.get("window") or 6))), mode=mode, net_mode=net)
        month = args.get("month") or get_overview(mode=mode, net_mode=net)["active_month"]
        return get_monthly_sankey(month=month, mode=mode, net_mode=net)

    if name == "list_categories":
        return {"categories": api_categories()}

    if name == "list_category_suggestions":
        return api_category_suggestions()

    if name == "list_merchants":
        return api_merchants_list(
            q=args.get("query"),
            category=args.get("category"),
            entity_type=args.get("entity_type", "all"),
            tx_type=args.get("tx_type", "Withdrawal"),
            sort=args.get("sort", "spend_desc"),
            limit=max(1, min(500, int(args.get("limit") or 50))),
        )

    if name == "search_transactions":
        res, _ = _execute_tool("search_transactions", args)
        return res

    if name == "get_transaction":
        jid = int(args["journal_id"])
        with db_session() as conn:
            row = conn.execute(
                """
                SELECT t.*, c.slug AS cat_slug, c.name AS cat_name
                FROM transactions t
                LEFT JOIN categories c ON c.id = COALESCE(t.user_category_id, t.auto_category_id)
                WHERE t.firefly_journal_id = ?
                """,
                (jid,),
            ).fetchone()
        if not row:
            return {"error": f"Transaction {jid} not found"}
        return dict(row)

    if name == "get_repayment_candidates":
        return suggest_repayments_for_expense(int(args["expense_id"]))

    if name == "list_review_queue":
        return api_review_list(status=args.get("status", "pending"))

    if name == "search_paperless":
        return search_paperless_on_demand(args.get("query", ""), int(args.get("limit") or 6))

    if name == "list_reports":
        lim = max(1, min(30, int(args.get("limit") or 10)))
        with db_session() as conn:
            rows = [dict(r) for r in conn.execute("SELECT id, report_type, period_key, title, summary, body_md, created_at FROM reports ORDER BY id DESC LIMIT ?", (lim,))]
        return {"reports": rows}

    if name == "list_backups":
        return {"backups": list_backups()}

    # --- Write tools (all strictly guarded by mcp_allow_writes & pre-action backed up) ---
    if name == "create_category":
        return api_category_create(CategoryCreate(
            name=args["name"],
            color=args.get("color", "#3B82F6"),
            default_fixed=bool(args.get("default_fixed", False)),
        ))

    if name == "update_category":
        return api_category_patch(int(args["category_id"]), CategoryPatch(
            name=args.get("name"),
            color=args.get("color"),
            default_fixed=args.get("default_fixed"),
        ))

    if name == "delete_category":
        return api_category_delete(int(args["category_id"]), reassign_to_id=args.get("reassign_to_id"))

    if name == "categorize_merchant":
        return api_merchant_patch(
            args["merchant_key"],
            MerchantPatch(
                category_id=args.get("category_id"),
                is_fixed=args.get("is_fixed"),
                tx_type=args.get("tx_type", "Withdrawal"),
            ),
        )

    if name == "categorize_transactions":
        prop = _create_categorize_transactions_proposal(args.get("journal_ids") or [], args.get("category_name", ""))
        if "action_id" not in prop:
            return prop
        applied = apply_ai_action(prop["action_id"])
        return {**applied, "preview": prop["preview"]}

    if name == "update_transaction":
        return patch_transaction(
            int(args["journal_id"]),
            TxPatch(
                category_id=args.get("category_id"),
                apply_to_merchant=bool(args.get("apply_to_merchant", False)),
                effective_month=args.get("effective_month"),
                is_fixed=args.get("is_fixed"),
                excluded=args.get("excluded"),
                notes=args.get("notes"),
                paperless_doc_id=args.get("paperless_doc_id"),
                paperless_doc_title=args.get("paperless_doc_title"),
            ),
        )

    if name == "link_reimbursements":
        prop = _create_link_reimbursements_proposal(args.get("links") or [])
        if "action_id" not in prop:
            return prop
        applied = apply_ai_action(prop["action_id"])
        return {**applied, "preview": prop["preview"]}

    if name == "unlink_reimbursements":
        exp_id = int(args["expense_id"])
        snapshot_pre_action(f"Before MCP unlink reimbursements #{exp_id}")
        prop = _create_action_plan_proposal(f"Unlink reimbursements #{exp_id}", "", [{"op": "unlink_reimbursements", "expense_id": exp_id}])
        return apply_ai_action(prop["action_id"]) if "action_id" in prop else prop

    if name == "resolve_review_item":
        return api_review_decide(
            int(args["item_id"]),
            ReviewDecision(decision=args["decision"], category_id=args.get("category_id")),
        )

    if name == "execute_action_plan":
        prop = _create_action_plan_proposal(args.get("title", "MCP Action Plan"), "", args.get("operations") or [])
        if "action_id" not in prop:
            return prop
        if args.get("apply_immediately", True):
            return {**apply_ai_action(prop["action_id"]), "preview": prop["preview"]}
        return prop

    if name == "propose_action":
        atype = args.get("action_type")
        p = args.get("params") or {}
        if atype == "categorize_merchants":
            return _create_categorize_proposal(p.get("query", ""), p.get("category_name", ""), True, p.get("is_fixed"), p.get("queries"), p.get("merchant_keys"))
        if atype == "categorize_transactions":
            return _create_categorize_transactions_proposal(p.get("journal_ids") or [], p.get("category_name", ""))
        if atype == "mark_fixed":
            return _create_mark_fixed_proposal(p.get("query", ""), bool(p.get("is_fixed", True)))
        if atype == "shift_month":
            return _create_shift_month_proposal(p.get("journal_ids") or [], p.get("target_month", ""))
        if atype == "link_reimbursements":
            return _create_link_reimbursements_proposal(p.get("links") or [])
        if atype == "create_category":
            return _create_category_proposal(p.get("name", ""), p.get("color"), bool(p.get("default_fixed", False)))
        if atype == "action_plan":
            return _create_action_plan_proposal(p.get("title", ""), p.get("summary", ""), p.get("operations") or [])
        return {"error": f"Unknown action_type: {atype}"}

    if name == "apply_action":
        aid = int(args["action_id"])
        return cancel_ai_action(aid) if args.get("cancel") else apply_ai_action(aid)

    if name == "restore_backup":
        return restore_backup(str(args["slot"]))

    raise ValueError(f"Unknown MCP tool: {name}")


def _read_mcp_resource(uri: str) -> str:
    norm = uri.replace("cash://", "twocents://")
    if norm == "twocents://overview":
        return json.dumps(_call_mcp_tool("get_monthly_overview", {"months": 6}), ensure_ascii=False, indent=2)
    if norm == "twocents://categories":
        return json.dumps(api_categories(), ensure_ascii=False, indent=2)
    if norm == "twocents://merchants":
        return json.dumps(api_merchants_list(limit=100), ensure_ascii=False, indent=2)
    if norm == "twocents://review-queue":
        return json.dumps(api_review_list(status="pending"), ensure_ascii=False, indent=2)
    if norm == "twocents://backups":
        return json.dumps(list_backups(), ensure_ascii=False, indent=2)
    raise ValueError(f"Unknown resource URI: {uri}")


def handle_jsonrpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single MCP JSON-RPC 2.0 request, enforcing live ON/OFF and READ-ONLY settings."""
    req_id = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {}

    if req_id is None and method.startswith("notifications/"):
        return None

    cfg = get_app_settings()
    if not cfg["mcp_enabled"]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32003, "message": "MCP server is disabled in Two Cents settings."},
        }

    try:
        if method == "initialize":
            result = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {
                    "tools": {"listChanged": True},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {
                    **SERVER_INFO,
                    "mode": "read-write" if cfg["mcp_allow_writes"] else "read-only",
                },
            }
        elif method == "ping":
            result = {"mode": "read-write" if cfg["mcp_allow_writes"] else "read-only"}
        elif method == "tools/list":
            tools = MCP_READ_TOOLS + (MCP_WRITE_TOOLS if cfg["mcp_allow_writes"] else [])
            result = {"tools": tools}
        elif method == "tools/call":
            tname = params.get("name", "")
            targs = params.get("arguments") or {}
            if tname in WRITE_TOOL_NAMES and not cfg["mcp_allow_writes"]:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32003,
                        "message": f"Write tool '{tname}' is strictly blocked (MCP is in read-only mode).",
                    },
                }
            out = _call_mcp_tool(tname, targs)
            is_err = isinstance(out, dict) and "error" in out
            result = {
                "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}],
                "isError": is_err,
            }
        elif method == "resources/list":
            result = {"resources": MCP_RESOURCES}
        elif method == "resources/read":
            uri = params.get("uri", "")
            txt = _read_mcp_resource(uri)
            result = {"contents": [{"uri": uri, "mimeType": "application/json", "text": txt}]}
        elif method == "prompts/list":
            result = {"prompts": []}
        else:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}

        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    except Exception as e:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": f"{type(e).__name__}: {e}"}}


# ---------- Streamable HTTP MCP App (Local LAN Only) ----------

mcp_app = FastAPI(title="Two Cents Local MCP", docs_url=None, redoc_url=None)


@mcp_app.on_event("startup")
def _mcp_startup():
    init_db()


_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def _is_local_request(request: Request) -> bool:
    """Defense-in-depth: block any proxied request or non-private/loopback/Tailscale client IP."""
    for h in ("x-forwarded-for", "x-forwarded-host", "cf-connecting-ip", "forwarded"):
        if h in request.headers:
            return False
    host = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        if ip.is_loopback or ip.is_private or ip.is_link_local:
            return True
        return ip.version == 4 and ip in _TAILSCALE_CGNAT
    except ValueError:
        return False


def _is_allowed_origin(request: Request) -> bool:
    """Block cross-origin browser requests to prevent DNS-rebinding or CSRF against localhost/LAN."""
    origin = request.headers.get("origin")
    if origin:
        parsed = urlparse(origin)
        req_host = (request.headers.get("host") or "").lower()
        return bool(parsed.scheme in ("http", "https") and parsed.netloc and parsed.netloc.lower() == req_host)
    return request.headers.get("sec-fetch-site", "").lower() != "cross-site"


def _authorize_mcp_request(request: Request) -> JSONResponse | None:
    if not _is_local_request(request):
        return JSONResponse({"error": "MCP is strictly local-only (loopback, LAN, or Tailscale)"}, status_code=403)
    if not _is_allowed_origin(request):
        return JSONResponse({"error": "Cross-origin MCP requests are blocked"}, status_code=403)
    return None


@mcp_app.get("/health")
def mcp_health(request: Request):
    denied = _authorize_mcp_request(request)
    if denied:
        return denied
    cfg = get_app_settings()
    return {
        "ok": True,
        "enabled": cfg["mcp_enabled"],
        "allow_writes": cfg["mcp_allow_writes"],
        "mode": "disabled" if not cfg["mcp_enabled"] else ("read-write" if cfg["mcp_allow_writes"] else "read-only"),
        "server": SERVER_INFO,
        "protocol": PROTOCOL_VERSION,
        "read_tools": len(MCP_READ_TOOLS),
        "write_tools": len(MCP_WRITE_TOOLS) if cfg["mcp_allow_writes"] else 0,
    }


@mcp_app.post("/mcp")
async def mcp_endpoint(request: Request):
    denied = _authorize_mcp_request(request)
    if denied:
        return denied
    cfg = get_app_settings()
    if not cfg["mcp_enabled"]:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32003, "message": "MCP server is disabled"}}, status_code=503)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400)

    if isinstance(body, list):
        responses = [r for r in (handle_jsonrpc(item) for item in body) if r is not None]
        if not responses:
            return Response(status_code=202)
        return JSONResponse(responses)

    resp = handle_jsonrpc(body)
    if resp is None:
        return Response(status_code=202)
    return JSONResponse(resp)


@mcp_app.delete("/mcp")
async def mcp_delete(request: Request):
    denied = _authorize_mcp_request(request)
    if denied:
        return denied
    return Response(status_code=204)


def run_stdio():
    """Run MCP over standard input/output (line-delimited JSON-RPC 2.0)."""
    init_db()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_jsonrpc(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    if "--stdio" in sys.argv:
        run_stdio()
    else:
        import uvicorn
        uvicorn.run("app.mcp_server:mcp_app", host="0.0.0.0", port=MCP_PORT)

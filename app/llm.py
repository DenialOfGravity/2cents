import difflib
import json
import re
import threading
import time
import uuid
from datetime import datetime
from typing import Iterator
import httpx

from .config import (
    LLM_ENDPOINT,
    LLM_API_KEY,
    LLM_MODEL,
    PAPERLESS_URL,
    PAPERLESS_PUBLIC_URL,
    PAPERLESS_API_TOKEN,
    OWNER_NAME,
    MERCHANT_ALIASES_EXTRA,
)
from .db import db_session
from .backup import snapshot_pre_action
from .analytics import get_overview, get_category_trends, get_average_sankey, compare_months
from .intelligence import run_fixed_and_month_alignment, suggest_repayments_for_expense

# Generic brand alias expansions + optional user profile aliases (CASH_PROFILE_FILE)
_MERCHANT_ALIASES = {
    "amazon": ["amazon", "amzn"],
    "mcdonalds": ["mcdonald", "mcdo"],
    "mcdonald": ["mcdonald", "mcdo"],
    "uber eats": ["uber *eats", "ubereats"],
    "pharmacy": ["pharma", "apothe"],
    "pharma": ["pharma", "apothe"],
    **MERCHANT_ALIASES_EXTRA,
}


def _extract_memo(desc: str) -> str:
    """Extract the human-readable payment memo/reference from a raw bank description."""
    d = (desc or "").strip()
    if not d:
        return ""
    m = re.search(r"MESSAGE\s*:\s*(.+?)(?:\s+(?:EXECUTED ON|BANK REFERENCE|VALUE DATE|VIREMENT DE)\b|$)", d, re.I)
    if m:
        return m.group(1).strip()[:64]
    # Remove noisy IBAN/BIC/debit-card boilerplate
    cleaned = re.sub(r"PAYMENT WITH DEBIT CARD NUMBER [0-9X ]+", "", d, flags=re.I)
    cleaned = re.sub(r"INSTANT MONEY TRANSFER IN EURO [A-Z0-9 ]+ BIC [A-Z0-9]+", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:64]


def _llm_headers() -> dict:
    h = {"Content-Type": "application/json"}
    if LLM_API_KEY:
        h["Authorization"] = f"Bearer {LLM_API_KEY}"
    return h


def _slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")
    return s[:32] or "custom"


def search_paperless_on_demand(query: str, limit: int = 6) -> dict:
    """On-demand read-only search against Paperless-ngx API. No background sync."""
    if not PAPERLESS_API_TOKEN:
        return {"available": False, "error": "Paperless token not configured", "results": []}
    try:
        with httpx.Client(timeout=15.0) as client:
            r = client.get(
                f"{PAPERLESS_URL}/api/documents/",
                params={"query": query, "page_size": min(max(1, limit), 10)},
                headers={"Authorization": f"Token {PAPERLESS_API_TOKEN}", "Accept": "application/json"},
            )
            r.raise_for_status()
            data = r.json()
        results = []
        for doc in data.get("results", []):
            did = doc.get("id")
            results.append(
                {
                    "id": did,
                    "title": doc.get("title", ""),
                    "created": (doc.get("created_date") or doc.get("created") or "")[:10],
                    "snippet": (doc.get("content") or "")[:220].replace("\n", " "),
                    "url": f"{PAPERLESS_PUBLIC_URL}/documents/{did}/details",
                }
            )
        return {"available": True, "count": data.get("count", len(results)), "results": results}
    except Exception as e:
        return {"available": False, "error": f"{type(e).__name__}: {e}", "results": []}


def get_suggested_prompts() -> list[dict]:
    """Generate dynamic, data-aware suggested prompts (including actionable command examples)."""
    ov = get_overview(mode="aligned", net_mode=True)
    trends = get_category_trends(months_window=6, mode="aligned", net_mode=True)
    months = [m for m in ov["monthly_series"] if m["month"] != datetime.now().strftime("%Y-%m")]
    latest_m = months[-1]["month"] if months else ov["active_month"]
    prev_m = months[-2]["month"] if len(months) >= 2 else None

    rising = [
        c for c in trends["categories"]
        if c["delta_pct"] is not None and c["delta_pct"] > 10 and c["avg_monthly"] >= 30 and c["fixed_share"] < 60
    ]
    rising.sort(key=lambda x: x["delta_pct"], reverse=True)

    prompts = []
    if prev_m:
        prompts.append({
            "label": f"Compare {latest_m} vs {prev_m}",
            "prompt": f"Compare my spending and savings in {latest_m} versus {prev_m}. What drove the biggest differences?",
        })
    if rising:
        c = rising[0]
        prompts.append({
            "label": f"Why is {c['name']} up {c['delta_pct']:+.0f}%?",
            "prompt": f"My {c['name']} spending is up {c['delta_pct']:+.0f}% over the last 3 months. Show me the trend and top merchants.",
        })
    prompts.extend([
        {
            "label": "Savings rate & fixed costs",
            "prompt": "Break down my fixed monthly costs vs discretionary spending over the last 6 months and how to save more.",
        },
        {
            "label": "Find receipts in Paperless",
            "prompt": "Look at my 5 largest non-rent purchases in the last 60 days and search Paperless for matching receipts.",
        },
        {
            "label": "Action: Categorize merchant…",
            "prompt": "Find my top uncategorized merchants and propose categories for them.",
        },
        {
            "label": "Dining vs groceries",
            "prompt": "Compare my monthly Dining & Delivery spending against Groceries over the last 6 months.",
        },
    ])
    return prompts[:6]


def _find_matching_merchants(conn, query: str = "", queries: list[str] | None = None, merchant_keys: list[str] | None = None) -> list[dict]:
    """Find all merchants matching exact merchant_keys and/or one or more query strings (space-insensitive + alias + fuzzy)."""
    rows = [
        dict(r)
        for r in conn.execute(
            """
            SELECT COALESCE(NULLIF(t.merchant_key, ''), LOWER(t.counterparty)) AS merchant_key,
                   MAX(t.counterparty) AS sample_counterparty,
                   COUNT(*) AS tx_count,
                   ROUND(SUM(t.amount), 2) AS total_eur,
                   COALESCE(t.user_category_id, t.auto_category_id) AS current_cat_id,
                   MAX(c.name) AS current_cat_name,
                   MAX(c.slug) AS current_cat_slug,
                   MAX(COALESCE(t.user_is_fixed, t.auto_is_fixed)) AS current_is_fixed
            FROM transactions t
            LEFT JOIN categories c ON c.id = COALESCE(t.user_category_id, t.auto_category_id)
            WHERE t.tx_type = 'Withdrawal' AND t.user_excluded = 0
            GROUP BY COALESCE(NULLIF(t.merchant_key, ''), LOWER(t.counterparty))
            ORDER BY tx_count DESC, total_eur DESC
            """
        )
    ]

    exact_keys = {k.strip().lower() for k in (merchant_keys or []) if k and k.strip()}
    raw_queries: list[str] = []
    if query:
        raw_queries.extend([p.strip().lower() for p in re.split(r"[|,]", query) if p.strip()])
    for qx in (queries or []):
        if qx:
            raw_queries.extend([p.strip().lower() for p in re.split(r"[|,]", str(qx)) if p.strip()])

    hits = []
    seen_mk = set()
    for r in rows:
        mk = (r["merchant_key"] or "").lower()
        cp = (r["sample_counterparty"] or "").lower()
        mk_nosp = mk.replace(" ", "")
        cp_nosp = cp.replace(" ", "")
        matched_by = None

        if mk in exact_keys or cp in exact_keys or mk_nosp in {k.replace(" ", "") for k in exact_keys}:
            matched_by = "exact key"

        if not matched_by:
            for q in raw_queries:
                terms = _MERCHANT_ALIASES.get(q, [q])
                for term in terms:
                    t_nosp = term.replace(" ", "")
                    if term in mk or term in cp or (len(t_nosp) >= 4 and (t_nosp in mk_nosp or t_nosp in cp_nosp)):
                        matched_by = "exact/substring" if term == q else f"alias ({term})"
                        break
                if matched_by:
                    break
                if len(q) >= 4:
                    tokens = re.findall(r"[a-z0-9]+", mk + " " + cp)
                    best_ratio = max([difflib.SequenceMatcher(None, q, tok).ratio() for tok in tokens] + [0.0])
                    if best_ratio >= 0.80:
                        matched_by = f"fuzzy ({int(best_ratio * 100)}%)"
                        break

        if matched_by and mk not in seen_mk:
            seen_mk.add(mk)
            r["matched_by"] = matched_by
            hits.append(r)
    return hits


def _create_categorize_proposal(
    query: str = "",
    category_name: str = "",
    create_if_missing: bool = True,
    is_fixed: bool | None = None,
    queries: list[str] | None = None,
    merchant_keys: list[str] | None = None,
) -> dict:
    with db_session() as conn:
        cats = [dict(r) for r in conn.execute("SELECT * FROM categories ORDER BY sort_order")]
        target_cat = None
        cn_low = (category_name or "").strip().lower()
        for c in cats:
            if c["slug"] == cn_low or c["name"].lower() == cn_low or _slugify(cn_low) == c["slug"]:
                target_cat = c
                break

        will_create_cat = False
        if not target_cat:
            if not create_if_missing:
                return {"error": f"Category '{category_name}' does not exist.", "available_categories": [c["name"] for c in cats]}
            will_create_cat = True
            target_slug = _slugify(category_name)
            target_label = category_name.strip().title()
        else:
            target_slug = target_cat["slug"]
            target_label = target_cat["name"]

        matches = _find_matching_merchants(conn, query=query, queries=queries, merchant_keys=merchant_keys)
        if not matches:
            label_q = query or ", ".join((queries or []) + (merchant_keys or []))
            return {"error": f"No merchants found matching '{label_q}'."}

        matches.sort(
            key=lambda m: (
                not ((m["current_cat_slug"] != target_slug) or (is_fixed is not None and bool(m["current_is_fixed"]) != bool(is_fixed))),
                -m["total_eur"],
                -m["tx_count"],
            )
        )
        total_tx = sum(m["tx_count"] for m in matches)
        will_change_tx = sum(
            m["tx_count"]
            for m in matches
            if (m["current_cat_slug"] != target_slug) or (is_fixed is not None and bool(m["current_is_fixed"]) != bool(is_fixed))
        )

        label_q = query.strip() if query and not merchant_keys and not queries else f"{len(matches)} selected"
        preview = {
            "query": label_q,
            "target_category": target_label,
            "target_slug": target_slug,
            "will_create_category": will_create_cat,
            "is_fixed": is_fixed,
            "total_merchants": len(matches),
            "total_transactions": total_tx,
            "transactions_changing": will_change_tx,
            "merchants": [
                {
                    "merchant_key": m["merchant_key"],
                    "counterparty": m["sample_counterparty"],
                    "tx_count": m["tx_count"],
                    "total_eur": m["total_eur"],
                    "from_category": m["current_cat_name"] or "Uncategorized",
                    "to_category": target_label,
                    "will_change": (m["current_cat_slug"] != target_slug) or (is_fixed is not None and bool(m["current_is_fixed"]) != bool(is_fixed)),
                    "matched_by": m["matched_by"],
                }
                for m in matches
            ],
        }
        payload = {
            "merchant_keys": [m["merchant_key"] for m in matches],
            "target_slug": target_slug,
            "target_name": target_label,
            "create_if_missing": will_create_cat,
            "is_fixed": is_fixed,
        }
        title = (
            f"Categorize {len(matches)} '{query}' merchant(s) → {target_label}"
            if (query and not merchant_keys and not queries)
            else f"Categorize {len(matches)} merchant(s) → {target_label}"
        )
        summary = (
            f"{will_change_tx} of {total_tx} transactions will change"
            + (f" (creates new category '{target_label}')" if will_create_cat else "")
            + " · adds persistent local rules"
        )
        cur = conn.execute(
            """
            INSERT INTO ai_actions (action_type, status, title, summary, preview_json, payload_json)
            VALUES ('categorize_merchants', 'pending', ?, ?, ?, ?)
            """,
            (title, summary, json.dumps(preview, ensure_ascii=False), json.dumps(payload, ensure_ascii=False)),
        )
        aid = cur.lastrowid

    return {
        "action_id": aid,
        "action_type": "categorize_merchants",
        "status": "pending",
        "title": title,
        "summary": summary,
        "preview": preview,
    }


def _create_mark_fixed_proposal(query: str, is_fixed: bool) -> dict:
    with db_session() as conn:
        matches = _find_matching_merchants(conn, query)
        if not matches:
            return {"error": f"No merchants found matching '{query}'."}
        matches.sort(
            key=lambda m: (
                not (bool(m["current_is_fixed"]) != bool(is_fixed)),
                -m["tx_count"],
                -m["total_eur"],
            )
        )
        total_tx = sum(m["tx_count"] for m in matches)
        will_change_tx = sum(m["tx_count"] for m in matches if bool(m["current_is_fixed"]) != bool(is_fixed))
        label = "Fixed Recurring" if is_fixed else "Variable"
        preview = {
            "query": query,
            "is_fixed": is_fixed,
            "total_merchants": len(matches),
            "total_transactions": total_tx,
            "transactions_changing": will_change_tx,
            "merchants": [
                {
                    "merchant_key": m["merchant_key"],
                    "counterparty": m["sample_counterparty"],
                    "tx_count": m["tx_count"],
                    "total_eur": m["total_eur"],
                    "from_category": "Fixed" if m["current_is_fixed"] else "Variable",
                    "to_category": label,
                    "will_change": bool(m["current_is_fixed"]) != bool(is_fixed),
                    "matched_by": m["matched_by"],
                }
                for m in matches
            ],
        }
        payload = {"merchant_keys": [m["merchant_key"] for m in matches], "is_fixed": bool(is_fixed)}
        title = f"Mark {len(matches)} '{query}' merchant(s) as {label}"
        summary = f"{will_change_tx} of {total_tx} transactions will change"
        cur = conn.execute(
            """
            INSERT INTO ai_actions (action_type, status, title, summary, preview_json, payload_json)
            VALUES ('mark_fixed', 'pending', ?, ?, ?, ?)
            """,
            (title, summary, json.dumps(preview, ensure_ascii=False), json.dumps(payload, ensure_ascii=False)),
        )
        aid = cur.lastrowid

    return {
        "action_id": aid,
        "action_type": "mark_fixed",
        "status": "pending",
        "title": title,
        "summary": summary,
        "preview": preview,
    }


def _create_shift_month_proposal(journal_ids: list[int], target_month: str) -> dict:
    if not re.fullmatch(r"\d{4}-\d{2}", target_month or ""):
        return {"error": "target_month must be YYYY-MM"}
    clean_ids = sorted({int(x) for x in journal_ids})
    if not clean_ids:
        return {"error": "No transaction IDs provided"}
    with db_session() as conn:
        ph = ",".join("?" for _ in clean_ids)
        rows = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT firefly_journal_id AS id, date, amount, counterparty,
                       COALESCE(user_effective_month, auto_effective_month) AS cur_month
                FROM transactions WHERE firefly_journal_id IN ({ph})
                """,
                clean_ids,
            )
        ]
        if not rows:
            return {"error": "No matching transactions found"}
        changing = [r for r in rows if r["cur_month"] != target_month]
        preview = {
            "target_month": target_month,
            "total_transactions": len(rows),
            "transactions_changing": len(changing),
            "transactions": [
                {
                    "id": r["id"],
                    "date": r["date"],
                    "counterparty": r["counterparty"],
                    "amount": r["amount"],
                    "from_month": r["cur_month"],
                    "to_month": target_month,
                    "will_change": r["cur_month"] != target_month,
                }
                for r in rows
            ],
        }
        payload = {"journal_ids": [r["id"] for r in rows], "target_month": target_month}
        title = f"Move {len(rows)} transaction(s) → {target_month}"
        summary = f"{len(changing)} of {len(rows)} will change budget month"
        cur = conn.execute(
            """
            INSERT INTO ai_actions (action_type, status, title, summary, preview_json, payload_json)
            VALUES ('shift_month', 'pending', ?, ?, ?, ?)
            """,
            (title, summary, json.dumps(preview, ensure_ascii=False), json.dumps(payload, ensure_ascii=False)),
        )
        aid = cur.lastrowid

    return {
        "action_id": aid,
        "action_type": "shift_month",
        "status": "pending",
        "title": title,
        "summary": summary,
        "preview": preview,
    }


def _create_categorize_transactions_proposal(journal_ids: list[int], category_name: str) -> dict:
    clean_ids = sorted({int(x) for x in journal_ids})
    if not clean_ids:
        return {"error": "No transaction IDs provided"}
    with db_session() as conn:
        cats = [dict(r) for r in conn.execute("SELECT * FROM categories ORDER BY sort_order")]
        target_cat = None
        cn_low = (category_name or "").strip().lower()
        for c in cats:
            if c["slug"] == cn_low or c["name"].lower() == cn_low or _slugify(cn_low) == c["slug"]:
                target_cat = c
                break
        will_create = target_cat is None
        target_slug = _slugify(category_name) if will_create else target_cat["slug"]
        target_label = category_name.strip().title() if will_create else target_cat["name"]

        ph = ",".join("?" for _ in clean_ids)
        rows = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT t.firefly_journal_id AS id, t.date, t.amount, t.counterparty,
                       c.name AS cur_cat, c.slug AS cur_slug
                FROM transactions t
                LEFT JOIN categories c ON c.id = COALESCE(t.user_category_id, t.auto_category_id)
                WHERE t.firefly_journal_id IN ({ph})
                ORDER BY t.date DESC
                """,
                clean_ids,
            )
        ]
        if not rows:
            return {"error": "No matching transactions found"}
        changing = [r for r in rows if r["cur_slug"] != target_slug]
        preview = {
            "target_category": target_label,
            "target_slug": target_slug,
            "will_create_category": will_create,
            "total_transactions": len(rows),
            "transactions_changing": len(changing),
            "transactions": [
                {
                    "id": r["id"],
                    "date": r["date"],
                    "counterparty": r["counterparty"],
                    "amount": r["amount"],
                    "from_category": r["cur_cat"] or "Uncategorized",
                    "to_category": target_label,
                    "will_change": r["cur_slug"] != target_slug,
                }
                for r in rows
            ],
        }
        payload = {
            "journal_ids": [r["id"] for r in rows],
            "target_slug": target_slug,
            "target_name": target_label,
            "create_if_missing": will_create,
        }
        title = f"Categorize {len(rows)} transaction(s) → {target_label}"
        summary = f"{len(changing)} of {len(rows)} will change" + (f" (creates '{target_label}')" if will_create else "")
        cur = conn.execute(
            """
            INSERT INTO ai_actions (action_type, status, title, summary, preview_json, payload_json)
            VALUES ('categorize_transactions', 'pending', ?, ?, ?, ?)
            """,
            (title, summary, json.dumps(preview, ensure_ascii=False), json.dumps(payload, ensure_ascii=False)),
        )
        aid = cur.lastrowid

    return {
        "action_id": aid,
        "action_type": "categorize_transactions",
        "status": "pending",
        "title": title,
        "summary": summary,
        "preview": preview,
    }


def _create_link_reimbursements_proposal(links: list[dict]) -> dict:
    """Propose linking one or more expenses to their refund/reimbursement deposit(s)."""
    if not links:
        return {"error": "No links provided"}
    clean_links = []
    preview_pairs = []
    with db_session() as conn:
        for item in links[:20]:
            exp_id = int(item.get("expense_id") or 0)
            dep_ids = sorted({int(d) for d in (item.get("deposit_ids") or []) if d})
            if not exp_id or not dep_ids:
                continue
            exp = conn.execute(
                "SELECT firefly_journal_id AS id, date, amount, counterparty FROM transactions WHERE firefly_journal_id=? AND tx_type='Withdrawal'",
                (exp_id,),
            ).fetchone()
            if not exp:
                continue
            ph = ",".join("?" for _ in dep_ids)
            deps = [
                dict(r)
                for r in conn.execute(
                    f"SELECT firefly_journal_id AS id, date, amount, counterparty FROM transactions WHERE firefly_journal_id IN ({ph}) AND tx_type='Deposit' ORDER BY date",
                    dep_ids,
                )
            ]
            if not deps:
                continue
            reimb_total = round(sum(float(d["amount"]) for d in deps), 2)
            net_eur = round(max(0.0, float(exp["amount"]) - reimb_total), 2)
            note = (item.get("note") or "").strip()[:120]
            clean_links.append({"expense_id": exp_id, "deposit_ids": [d["id"] for d in deps], "note": note})
            preview_pairs.append({
                "expense_id": exp["id"],
                "expense_date": exp["date"],
                "expense_counterparty": exp["counterparty"],
                "expense_amount": round(float(exp["amount"]), 2),
                "deposits": [
                    {"id": d["id"], "date": d["date"], "counterparty": d["counterparty"], "amount": round(float(d["amount"]), 2)}
                    for d in deps
                ],
                "reimbursed_total": reimb_total,
                "net_amount": net_eur,
                "note": note,
            })

        if not clean_links:
            return {"error": "No valid Withdrawal expense + Deposit refund pairs found."}

        total_reimb = round(sum(p["reimbursed_total"] for p in preview_pairs), 2)
        title = f"Link {len(clean_links)} expense(s) to refund(s)"
        summary = f"Offsets €{total_reimb:,.2f} in reimbursements across {len(clean_links)} pair(s)"
        preview = {"pairs": preview_pairs, "total_reimbursed": total_reimb}
        payload = {"links": clean_links}
        cur = conn.execute(
            """
            INSERT INTO ai_actions (action_type, status, title, summary, preview_json, payload_json)
            VALUES ('link_reimbursements', 'pending', ?, ?, ?, ?)
            """,
            (title, summary, json.dumps(preview, ensure_ascii=False), json.dumps(payload, ensure_ascii=False)),
        )
        aid = cur.lastrowid

    return {
        "action_id": aid,
        "action_type": "link_reimbursements",
        "status": "pending",
        "title": title,
        "summary": summary,
        "preview": preview,
    }


def _create_category_proposal(name: str, color: str | None = None, default_fixed: bool = False) -> dict:
    clean_name = (name or "").strip()
    if not clean_name:
        return {"error": "Category name is required"}
    slug = _slugify(clean_name)
    palette = ["#22C55E", "#3B82F6", "#F97316", "#A855F7", "#14B8A6", "#EC4899", "#EAB308", "#06B6D4", "#F43F5E"]
    with db_session() as conn:
        existing = conn.execute("SELECT id, name, slug FROM categories WHERE slug=? OR LOWER(name)=LOWER(?)", (slug, clean_name)).fetchone()
        if existing:
            return {"error": f"Category '{existing['name']}' already exists (slug: {existing['slug']})."}
        chosen_color = color if (color and re.fullmatch(r"#[0-9A-Fa-f]{6}", color)) else palette[conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0] % len(palette)]
        preview = {"name": clean_name, "slug": slug, "color": chosen_color, "default_fixed": bool(default_fixed)}
        title = f"Create category '{clean_name}'"
        summary = "Fixed by default" if default_fixed else "Variable expense category"
        cur = conn.execute(
            """
            INSERT INTO ai_actions (action_type, status, title, summary, preview_json, payload_json)
            VALUES ('create_category', 'pending', ?, ?, ?, ?)
            """,
            (title, summary, json.dumps(preview, ensure_ascii=False), json.dumps(preview, ensure_ascii=False)),
        )
        aid = cur.lastrowid

    return {
        "action_id": aid,
        "action_type": "create_category",
        "status": "pending",
        "title": title,
        "summary": summary,
        "preview": preview,
    }


def _resolve_or_create_cat_id(conn, name_or_slug: str, color: str | None = None, default_fixed: bool = False) -> int:
    low = (name_or_slug or "").strip().lower()
    slug = _slugify(low)
    row = conn.execute(
        "SELECT id FROM categories WHERE slug=? OR LOWER(name)=? LIMIT 1",
        (slug, low),
    ).fetchone()
    if row:
        return int(row["id"])
    palette = ["#22C55E", "#3B82F6", "#F97316", "#A855F7", "#14B8A6", "#EC4899", "#EAB308"]
    col = color if (color and re.fullmatch(r"#[0-9A-Fa-f]{6}", color)) else palette[conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0] % len(palette)]
    cur = conn.execute(
        "INSERT INTO categories (slug, name, kind, color, icon, default_fixed, sort_order) VALUES (?, ?, 'expense', ?, 'tag', ?, 20)",
        (slug, name_or_slug.strip().title(), col, 1 if default_fixed else 0),
    )
    return int(cur.lastrowid)


def _create_action_plan_proposal(title: str, summary: str, operations: list[dict]) -> dict:
    """
    Freeform composite action proposal supporting ANY combination of local Two Cents DB writes
    rendered into a single preview card with one Apply button.
    """
    if not operations:
        return {"error": "No operations provided in action plan"}
    valid_ops = []
    step_previews = []
    allowed = {
        "create_category", "update_category", "delete_category",
        "categorize_merchants", "categorize_transactions", "mark_fixed",
        "shift_month", "set_excluded", "set_notes",
        "link_reimbursements", "unlink_reimbursements", "resolve_review_item",
    }
    with db_session() as conn:
        for op in operations[:25]:
            if not isinstance(op, dict):
                continue
            otype = str(op.get("op") or op.get("type") or "").strip().lower()
            if otype not in allowed:
                continue
            valid_ops.append({"op": otype, **{k: v for k, v in op.items() if k not in ("op", "type")}})
            if otype == "create_category":
                step_previews.append(f"Create category '{op.get('name', '')}'")
            elif otype == "update_category":
                step_previews.append(f"Update category '{op.get('category_name') or op.get('category_id')}' → '{op.get('new_name') or op.get('color') or 'updated'}'")
            elif otype == "delete_category":
                step_previews.append(f"Delete category '{op.get('category_name') or op.get('category_id')}'")
            elif otype == "categorize_merchants":
                m = _find_matching_merchants(conn, query=op.get("query", ""), queries=op.get("queries"), merchant_keys=op.get("merchant_keys"))
                step_previews.append(f"Categorize {len(m)} merchant(s) → {op.get('category_name', '')}")
            elif otype == "categorize_transactions":
                step_previews.append(f"Categorize {len(op.get('journal_ids') or [])} tx(s) → {op.get('category_name', '')}")
            elif otype == "mark_fixed":
                lbl = "Fixed" if op.get("is_fixed", True) else "Variable"
                step_previews.append(f"Mark as {lbl}: {op.get('query') or op.get('merchant_keys') or op.get('journal_ids')}")
            elif otype == "shift_month":
                step_previews.append(f"Move {len(op.get('journal_ids') or [])} tx(s) → {op.get('target_month', '')}")
            elif otype == "set_excluded":
                lbl = "Exclude" if op.get("excluded", True) else "Include"
                step_previews.append(f"{lbl} {len(op.get('journal_ids') or [])} tx(s)")
            elif otype == "set_notes":
                step_previews.append(f"Set note on {len(op.get('journal_ids') or [])} tx(s): '{str(op.get('notes', ''))[:40]}'")
            elif otype == "link_reimbursements":
                step_previews.append(f"Link expense #{op.get('expense_id')} ← {len(op.get('deposit_ids') or [])} refund(s)")
            elif otype == "unlink_reimbursements":
                step_previews.append(f"Unlink reimbursements on expense #{op.get('expense_id')}")
            elif otype == "resolve_review_item":
                step_previews.append(f"Review #{op.get('item_id')} → {op.get('decision')}")

        if not valid_ops:
            return {"error": f"No valid operations. Allowed ops: {', '.join(sorted(allowed))}"}

        clean_title = (title or f"Apply {len(valid_ops)} change(s)").strip()[:120]
        clean_summary = (summary or f"{len(valid_ops)} database operation(s) queued").strip()[:180]
        preview = {"steps": step_previews, "operations": valid_ops}
        payload = {"operations": valid_ops}
        cur = conn.execute(
            """
            INSERT INTO ai_actions (action_type, status, title, summary, preview_json, payload_json)
            VALUES ('action_plan', 'pending', ?, ?, ?, ?)
            """,
            (clean_title, clean_summary, json.dumps(preview, ensure_ascii=False), json.dumps(payload, ensure_ascii=False)),
        )
        aid = cur.lastrowid

    return {
        "action_id": aid,
        "action_type": "action_plan",
        "status": "pending",
        "title": clean_title,
        "summary": clean_summary,
        "preview": preview,
    }


def _apply_plan_op(conn, op: dict) -> tuple[int, bool]:
    """Execute one structured operation inside an open SQLite transaction. Returns (rows_touched, needs_realign)."""
    otype = op["op"]
    touched = 0
    realign = False

    if otype == "create_category":
        _resolve_or_create_cat_id(conn, op.get("name", ""), op.get("color"), bool(op.get("default_fixed", False)))
        touched += 1
    elif otype == "update_category":
        cid = op.get("category_id")
        if not cid and op.get("category_name"):
            r = conn.execute("SELECT id FROM categories WHERE slug=? OR LOWER(name)=LOWER(?)", (_slugify(op["category_name"]), op["category_name"])).fetchone()
            cid = r["id"] if r else None
        if cid:
            ups, ps = [], []
            if op.get("new_name"):
                ups.append("name=?"); ps.append(str(op["new_name"]).strip())
            if op.get("color") and re.fullmatch(r"#[0-9A-Fa-f]{6}", str(op["color"])):
                ups.append("color=?"); ps.append(op["color"])
            if op.get("default_fixed") is not None:
                ups.append("default_fixed=?"); ps.append(1 if op["default_fixed"] else 0)
            if ups:
                ps.append(int(cid))
                conn.execute(f"UPDATE categories SET {', '.join(ups)} WHERE id=?", ps)
                touched += 1
    elif otype == "delete_category":
        cid = op.get("category_id")
        if not cid and op.get("category_name"):
            r = conn.execute("SELECT id, slug FROM categories WHERE slug=? OR LOWER(name)=LOWER(?)", (_slugify(op["category_name"]), op["category_name"])).fetchone()
            cid = r["id"] if (r and r["slug"] not in ("other", "income", "transfer")) else None
        if cid:
            fb = None
            if op.get("reassign_to"):
                fb = conn.execute("SELECT id FROM categories WHERE slug=? OR LOWER(name)=LOWER(?)", (_slugify(op["reassign_to"]), op["reassign_to"])).fetchone()
            if not fb:
                fb = conn.execute("SELECT id FROM categories WHERE slug='other'").fetchone()
            fb_id = fb["id"] if fb else None
            conn.execute("UPDATE transactions SET user_category_id=? WHERE user_category_id=?", (fb_id, cid))
            conn.execute("UPDATE transactions SET auto_category_id=? WHERE auto_category_id=?", (fb_id, cid))
            if fb_id:
                conn.execute("UPDATE merchant_rules SET category_id=? WHERE category_id=?", (fb_id, cid))
            conn.execute("DELETE FROM categories WHERE id=? AND slug NOT IN ('other','income','transfer')", (cid,))
            touched += 1
    elif otype == "categorize_merchants":
        cid = _resolve_or_create_cat_id(conn, op.get("category_name", "Uncategorized"), default_fixed=bool(op.get("is_fixed")))
        matches = _find_matching_merchants(conn, query=op.get("query", ""), queries=op.get("queries"), merchant_keys=op.get("merchant_keys"))
        is_fixed = op.get("is_fixed")
        for m in matches:
            mk = m["merchant_key"]
            conn.execute(
                """
                INSERT INTO merchant_rules (pattern, match_type, category_id, is_fixed, priority, source)
                VALUES (?, 'exact', ?, ?, 120, 'user')
                ON CONFLICT(pattern, match_type, source) DO UPDATE SET
                    category_id=excluded.category_id,
                    is_fixed=COALESCE(excluded.is_fixed, merchant_rules.is_fixed),
                    priority=120
                """,
                (mk, cid, (1 if is_fixed else 0) if is_fixed is not None else None),
            )
            res = conn.execute("UPDATE transactions SET user_category_id=?, category_source='user' WHERE merchant_key=? AND tx_type='Withdrawal'", (cid, mk))
            touched += res.rowcount
            if is_fixed is not None:
                conn.execute("UPDATE transactions SET user_is_fixed=? WHERE merchant_key=? AND tx_type='Withdrawal'", (1 if is_fixed else 0, mk))
                realign = True
    elif otype == "categorize_transactions":
        jids = [int(x) for x in (op.get("journal_ids") or []) if x]
        if jids:
            cid = _resolve_or_create_cat_id(conn, op.get("category_name", "Uncategorized"))
            ph = ",".join("?" for _ in jids)
            touched += conn.execute(f"UPDATE transactions SET user_category_id=?, category_source='user' WHERE firefly_journal_id IN ({ph})", (cid, *jids)).rowcount
    elif otype == "mark_fixed":
        val = 1 if op.get("is_fixed", True) else 0
        jids = [int(x) for x in (op.get("journal_ids") or []) if x]
        if jids:
            ph = ",".join("?" for _ in jids)
            touched += conn.execute(f"UPDATE transactions SET user_is_fixed=? WHERE firefly_journal_id IN ({ph})", (val, *jids)).rowcount
            realign = True
        matches = _find_matching_merchants(conn, query=op.get("query", ""), queries=op.get("queries"), merchant_keys=op.get("merchant_keys"))
        for m in matches:
            mk = m["merchant_key"]
            touched += conn.execute("UPDATE transactions SET user_is_fixed=? WHERE merchant_key=? AND tx_type='Withdrawal'", (val, mk)).rowcount
            conn.execute("UPDATE merchant_rules SET is_fixed=? WHERE pattern=?", (val, mk))
            realign = True
    elif otype == "shift_month":
        tm = str(op.get("target_month") or "").strip()
        jids = [int(x) for x in (op.get("journal_ids") or []) if x]
        if jids and re.fullmatch(r"\d{4}-\d{2}", tm):
            ph = ",".join("?" for _ in jids)
            touched += conn.execute(f"UPDATE transactions SET user_effective_month=? WHERE firefly_journal_id IN ({ph})", (tm, *jids)).rowcount
    elif otype == "set_excluded":
        val = 1 if op.get("excluded", True) else 0
        jids = [int(x) for x in (op.get("journal_ids") or []) if x]
        if jids:
            ph = ",".join("?" for _ in jids)
            touched += conn.execute(f"UPDATE transactions SET user_excluded=? WHERE firefly_journal_id IN ({ph})", (val, *jids)).rowcount
    elif otype == "set_notes":
        note = str(op.get("notes") or "")
        jids = [int(x) for x in (op.get("journal_ids") or []) if x]
        if jids:
            ph = ",".join("?" for _ in jids)
            touched += conn.execute(f"UPDATE transactions SET user_notes=? WHERE firefly_journal_id IN ({ph})", (note, *jids)).rowcount
    elif otype == "link_reimbursements":
        exp_id = int(op.get("expense_id") or 0)
        dep_ids = [int(d) for d in (op.get("deposit_ids") or []) if d]
        if exp_id and dep_ids:
            exp = conn.execute("SELECT firefly_journal_id, amount FROM transactions WHERE firefly_journal_id=?", (exp_id,)).fetchone()
            ph = ",".join("?" for _ in dep_ids)
            deps = [dict(r) for r in conn.execute(f"SELECT firefly_journal_id, amount FROM transactions WHERE firefly_journal_id IN ({ph})", dep_ids)]
            if exp and deps:
                old_g = conn.execute("SELECT id FROM reimbursement_groups WHERE expense_journal_id=?", (exp_id,)).fetchone()
                if old_g:
                    conn.execute("DELETE FROM reimbursement_links WHERE group_id=?", (old_g["id"],))
                    conn.execute("DELETE FROM review_items WHERE kind='reimbursement' AND ref_id=?", (old_g["id"],))
                    conn.execute("DELETE FROM reimbursement_groups WHERE id=?", (old_g["id"],))
                reimb_total = round(sum(float(d["amount"]) for d in deps), 2)
                net_eur = round(max(0.0, float(exp["amount"]) - reimb_total), 2)
                cur = conn.execute(
                    """
                    INSERT INTO reimbursement_groups (fingerprint, expense_journal_id, status, confidence, match_type, explanation, total_reimbursed, net_expense, decided_at)
                    VALUES (?, ?, 'confirmed', 1.0, 'manual', ?, ?, ?, datetime('now'))
                    """,
                    (f"ai:{exp_id}:{'-'.join(map(str, sorted(dep_ids)))}", exp_id, op.get("note") or f"Linked {len(deps)} reimbursement(s)", reimb_total, net_eur),
                )
                gid = cur.lastrowid
                for d in deps:
                    conn.execute("INSERT INTO reimbursement_links (group_id, deposit_journal_id, amount) VALUES (?, ?, ?)", (gid, int(d["firefly_journal_id"]), float(d["amount"])))
                touched += 1 + len(deps)
    elif otype == "unlink_reimbursements":
        exp_id = int(op.get("expense_id") or 0)
        if exp_id:
            old_g = conn.execute("SELECT id FROM reimbursement_groups WHERE expense_journal_id=?", (exp_id,)).fetchone()
            if old_g:
                conn.execute("DELETE FROM reimbursement_links WHERE group_id=?", (old_g["id"],))
                conn.execute("DELETE FROM review_items WHERE kind='reimbursement' AND ref_id=?", (old_g["id"],))
                conn.execute("DELETE FROM reimbursement_groups WHERE id=?", (old_g["id"],))
                touched += 1
    elif otype == "resolve_review_item":
        iid = int(op.get("item_id") or 0)
        dec = str(op.get("decision") or "").lower()
        if iid and dec in ("confirmed", "rejected"):
            conn.execute("UPDATE review_items SET status=?, decided_at=datetime('now') WHERE id=?", (dec, iid))
            touched += 1

    return touched, realign


def apply_ai_action(action_id: int) -> dict:
    """Execute a user-approved AI action proposal against Two Cents's LOCAL SQLite DB only."""
    with db_session() as conn:
        row = conn.execute("SELECT * FROM ai_actions WHERE id=?", (action_id,)).fetchone()
        if not row:
            raise ValueError("Action not found")
        if row["status"] == "applied":
            return {"ok": True, "already_applied": True, "action_id": action_id}
        action_title = row["title"]

    # Always snapshot the 'one action behind' rolling backup before modifying DB!
    snapshot_pre_action(f"Before: {action_title}")

    needs_realign = False
    with db_session() as conn:
        row = conn.execute("SELECT * FROM ai_actions WHERE id=?", (action_id,)).fetchone()
        payload = json.loads(row["payload_json"])
        atype = row["action_type"]
        updated_tx = 0

        if atype == "categorize_merchants":
            slug = payload["target_slug"]
            name = payload["target_name"]
            cat = conn.execute("SELECT id FROM categories WHERE slug=?", (slug,)).fetchone()
            if not cat:
                palette = ["#22C55E", "#3B82F6", "#F97316", "#A855F7", "#14B8A6", "#EC4899", "#EAB308"]
                color = palette[conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0] % len(palette)]
                cur = conn.execute(
                    "INSERT INTO categories (slug, name, kind, color, icon, default_fixed, sort_order) VALUES (?, ?, 'expense', ?, 'tag', ?, 20)",
                    (slug, name, color, 1 if payload.get("is_fixed") else 0),
                )
                cid = cur.lastrowid
            else:
                cid = cat["id"]

            is_fixed = payload.get("is_fixed")
            for mk in payload["merchant_keys"]:
                conn.execute(
                    """
                    INSERT INTO merchant_rules (pattern, match_type, category_id, is_fixed, priority, source)
                    VALUES (?, 'exact', ?, ?, 120, 'user')
                    ON CONFLICT(pattern, match_type, source) DO UPDATE SET
                        category_id = excluded.category_id,
                        is_fixed = COALESCE(excluded.is_fixed, merchant_rules.is_fixed),
                        priority = 120
                    """,
                    (mk, cid, (1 if is_fixed else 0) if is_fixed is not None else None),
                )
                res = conn.execute(
                    "UPDATE transactions SET user_category_id=?, category_source='user' WHERE merchant_key=? AND tx_type='Withdrawal'",
                    (cid, mk),
                )
                updated_tx += res.rowcount
                if is_fixed is not None:
                    conn.execute(
                        "UPDATE transactions SET user_is_fixed=? WHERE merchant_key=? AND tx_type='Withdrawal'",
                        (1 if is_fixed else 0, mk),
                    )

        elif atype == "mark_fixed":
            val = 1 if payload["is_fixed"] else 0
            for mk in payload["merchant_keys"]:
                res = conn.execute(
                    "UPDATE transactions SET user_is_fixed=? WHERE merchant_key=? AND tx_type='Withdrawal'",
                    (val, mk),
                )
                updated_tx += res.rowcount
                conn.execute("UPDATE merchant_rules SET is_fixed=? WHERE pattern=?", (val, mk))

        elif atype == "shift_month":
            tm = payload["target_month"]
            jids = payload["journal_ids"]
            ph = ",".join("?" for _ in jids)
            res = conn.execute(
                f"UPDATE transactions SET user_effective_month=? WHERE firefly_journal_id IN ({ph})",
                (tm, *jids),
            )
            updated_tx = res.rowcount

        elif atype == "categorize_transactions":
            slug = payload["target_slug"]
            name = payload["target_name"]
            cat = conn.execute("SELECT id FROM categories WHERE slug=?", (slug,)).fetchone()
            if not cat:
                palette = ["#22C55E", "#3B82F6", "#F97316", "#A855F7", "#14B8A6", "#EC4899", "#EAB308"]
                color = palette[conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0] % len(palette)]
                cur = conn.execute(
                    "INSERT INTO categories (slug, name, kind, color, icon, default_fixed, sort_order) VALUES (?, ?, 'expense', ?, 'tag', 0, 20)",
                    (slug, name, color),
                )
                cid = cur.lastrowid
            else:
                cid = cat["id"]
            jids = payload["journal_ids"]
            ph = ",".join("?" for _ in jids)
            res = conn.execute(
                f"UPDATE transactions SET user_category_id=?, category_source='user' WHERE firefly_journal_id IN ({ph})",
                (cid, *jids),
            )
            updated_tx = res.rowcount

        elif atype == "link_reimbursements":
            for link in payload.get("links", []):
                exp_id = int(link["expense_id"])
                dep_ids = [int(d) for d in link.get("deposit_ids", [])]
                if not dep_ids:
                    continue
                exp = conn.execute(
                    "SELECT firefly_journal_id, amount, counterparty FROM transactions WHERE firefly_journal_id=?",
                    (exp_id,),
                ).fetchone()
                if not exp:
                    continue
                ph = ",".join("?" for _ in dep_ids)
                deps = [
                    dict(r)
                    for r in conn.execute(
                        f"SELECT firefly_journal_id, amount, counterparty FROM transactions WHERE firefly_journal_id IN ({ph})",
                        dep_ids,
                    )
                ]
                if not deps:
                    continue
                # Replace any existing group for this expense
                old_g = conn.execute("SELECT id FROM reimbursement_groups WHERE expense_journal_id=?", (exp_id,)).fetchone()
                if old_g:
                    conn.execute("DELETE FROM reimbursement_links WHERE group_id=?", (old_g["id"],))
                    conn.execute("DELETE FROM review_items WHERE kind='reimbursement' AND ref_id=?", (old_g["id"],))
                    conn.execute("DELETE FROM reimbursement_groups WHERE id=?", (old_g["id"],))
                reimb_total = round(sum(float(d["amount"]) for d in deps), 2)
                net_eur = round(max(0.0, float(exp["amount"]) - reimb_total), 2)
                note = link.get("note") or f"Linked via AI ({len(deps)} refund)"
                fp = f"ai:{exp_id}:{'-'.join(map(str, sorted(dep_ids)))}"
                cur = conn.execute(
                    """
                    INSERT INTO reimbursement_groups (fingerprint, expense_journal_id, status, confidence, match_type, explanation, total_reimbursed, net_expense, decided_at)
                    VALUES (?, ?, 'confirmed', 1.0, 'manual', ?, ?, ?, datetime('now'))
                    """,
                    (fp, exp_id, note, reimb_total, net_eur),
                )
                gid = cur.lastrowid
                for d in deps:
                    conn.execute(
                        "INSERT INTO reimbursement_links (group_id, deposit_journal_id, amount) VALUES (?, ?, ?)",
                        (gid, int(d["firefly_journal_id"]), float(d["amount"])),
                    )
                # Reject any conflicting pending groups claiming those same deposits
                conflict_gids = [
                    r[0]
                    for r in conn.execute(
                        f"SELECT DISTINCT group_id FROM reimbursement_links WHERE deposit_journal_id IN ({ph}) AND group_id != ?",
                        (*dep_ids, gid),
                    )
                ]
                for cgid in conflict_gids:
                    conn.execute("UPDATE reimbursement_groups SET status='rejected', decided_at=datetime('now') WHERE id=? AND status='pending'", (cgid,))
                    conn.execute("UPDATE review_items SET status='rejected', decided_at=datetime('now') WHERE kind='reimbursement' AND ref_id=? AND status='pending'", (cgid,))
                updated_tx += 1 + len(deps)

        elif atype == "create_category":
            slug = payload["slug"]
            existing = conn.execute("SELECT id FROM categories WHERE slug=?", (slug,)).fetchone()
            if not existing:
                conn.execute(
                    "INSERT INTO categories (slug, name, kind, color, icon, default_fixed, sort_order) VALUES (?, ?, 'expense', ?, 'tag', ?, 20)",
                    (slug, payload["name"], payload["color"], 1 if payload.get("default_fixed") else 0),
                )
            updated_tx = 1

        elif atype == "action_plan":
            for op in payload.get("operations", []):
                t_cnt, realign = _apply_plan_op(conn, op)
                updated_tx += t_cnt
                needs_realign = needs_realign or realign

        conn.execute("UPDATE ai_actions SET status='applied', applied_at=datetime('now') WHERE id=?", (action_id,))

    if needs_realign or atype in ("mark_fixed", "categorize_merchants"):
        run_fixed_and_month_alignment()

    return {"ok": True, "action_id": action_id, "updated_transactions": updated_tx}


def cancel_ai_action(action_id: int) -> dict:
    with db_session() as conn:
        conn.execute("UPDATE ai_actions SET status='cancelled' WHERE id=? AND status='pending'", (action_id,))
    return {"ok": True, "action_id": action_id, "status": "cancelled"}


# Lean, complete 10-tool schema (~820 tokens) covering 100% of reads + every possible DB write via Apply button
TOOLS_SPEC = [
    {
        "type": "function",
        "function": {
            "name": "get_monthly_overview",
            "description": "Monthly income, fixed, variable, savings, balances.",
            "parameters": {"type": "object", "properties": {"months": {"type": "integer"}}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compare_months",
            "description": "Fast side-by-side comparison of two YYYY-MM months with category deltas and top 3 drivers.",
            "parameters": {
                "type": "object",
                "properties": {"month_a": {"type": "string"}, "month_b": {"type": "string"}},
                "required": ["month_a", "month_b"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_category_trends",
            "description": "Category totals, avg/mo, 3M trend, top merchants.",
            "parameters": {
                "type": "object",
                "properties": {"category_slug": {"type": "string"}, "months": {"type": "integer"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_merchants",
            "description": "Distinct merchants or Deposit payers (returns merchant_key, total_eur, current_cat).",
            "parameters": {
                "type": "object",
                "properties": {
                    "tx_type": {"type": "string", "enum": ["Withdrawal", "Deposit"]},
                    "category_slug": {"type": "string"},
                    "query": {"type": "string"},
                    "sort_by": {"type": "string", "enum": ["spend_desc", "count_desc", "recent_desc"]},
                    "limit": {"type": "integer"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_transactions",
            "description": "Find transactions with payment memo. query supports '|' OR terms. Use date range without query to list all deposits/expenses in a window.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "category_slug": {"type": "string"},
                    "start_date": {"type": "string"},
                    "end_date": {"type": "string"},
                    "min_amount": {"type": "number"},
                    "tx_type": {"type": "string", "enum": ["Withdrawal", "Deposit"]},
                    "sort_by": {"type": "string", "enum": ["date_desc", "amount_desc"]},
                    "limit": {"type": "integer"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_repayment_candidates",
            "description": "List ALL personal deposits around an expense_id (-7d to +45d) with bank transfer messages for group-gift/split matching.",
            "parameters": {
                "type": "object",
                "properties": {"expense_id": {"type": "integer"}},
                "required": ["expense_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_paperless",
            "description": "Search Paperless receipts/docs (read-only links).",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_categorize_merchants",
            "description": "Propose categorizing 1 or many merchants into one category -> Apply button. Pass merchant_keys (from list_merchants) and/or queries.",
            "parameters": {
                "type": "object",
                "properties": {
                    "category_name": {"type": "string"},
                    "merchant_keys": {"type": "array", "items": {"type": "string"}},
                    "queries": {"type": "array", "items": {"type": "string"}},
                    "query": {"type": "string"},
                    "is_fixed": {"type": "boolean"},
                },
                "required": ["category_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_link_reimbursements",
            "description": "Propose linking Withdrawal expense_id to Deposit refund/repayment deposit_ids -> Apply button.",
            "parameters": {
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
    },
    {
        "type": "function",
        "function": {
            "name": "propose_action_plan",
            "description": "Freeform multi-step DB proposal -> single Apply button. Supports ops: create_category, update_category, delete_category, categorize_merchants, categorize_transactions, mark_fixed, shift_month, set_excluded, set_notes, link_reimbursements, unlink_reimbursements, resolve_review_item.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "operations": {"type": "array", "items": {"type": "object"}},
                },
                "required": ["title", "operations"],
            },
        },
    },
]


def _execute_tool(name: str, args: dict) -> tuple[dict, dict | None]:
    """Returns (tool_result_dict, optional_action_proposal_dict)."""
    if name == "get_monthly_overview":
        n = max(1, min(24, int(args.get("months") or 8)))
        ov = get_overview(mode="aligned", net_mode=True)
        return {
            "total_balance": ov["total_balance"],
            "checking": ov["checking_balance"],
            "savings": ov["savings_balance"],
            "months": ov["monthly_series"][-n:],
        }, None

    if name == "compare_months":
        return compare_months(args.get("month_a", ""), args.get("month_b", ""), mode="aligned", net_mode=True), None

    if name == "get_repayment_candidates":
        return suggest_repayments_for_expense(int(args.get("expense_id") or 0)), None

    if name == "get_category_trends":
        n = max(1, min(24, int(args.get("months") or 6)))
        slug = args.get("category_slug")
        tr = get_category_trends(category_slug=slug, months_window=n, mode="aligned", net_mode=True)
        if slug and tr["selected"]:
            return tr["selected"], None
        return {
            "months": tr["months"],
            "categories": [
                {
                    "slug": c["slug"], "name": c["name"], "total": c["total"],
                    "avg_monthly": c["avg_monthly"], "delta_pct": c["delta_pct"],
                    "fixed_share": c["fixed_share"],
                }
                for c in tr["categories"] if c["total"] > 0
            ],
        }, None

    if name == "list_categories":
        with db_session() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT c.id, c.slug, c.name, c.kind, c.color, c.default_fixed,
                           COUNT(t.firefly_journal_id) AS tx_count,
                           ROUND(COALESCE(SUM(t.amount), 0), 2) AS total_eur
                    FROM categories c
                    LEFT JOIN transactions t
                      ON COALESCE(t.user_category_id, t.auto_category_id) = c.id
                     AND t.user_excluded = 0 AND t.tx_type = 'Withdrawal'
                    GROUP BY c.id
                    ORDER BY c.sort_order, c.name
                    """
                )
            ]
        return {"categories": rows}, None

    if name == "list_merchants":
        limit = max(1, min(60, int(args.get("limit") or 30)))
        tx_type = args.get("tx_type") or "Withdrawal"
        where = ["t.user_excluded = 0", "t.tx_type = ?"]
        params: list = [tx_type]
        if args.get("category_slug"):
            where.append("c.slug = ?")
            params.append(args["category_slug"])
        if args.get("query"):
            raw_terms = [t.strip().lower() for t in re.split(r"[|,]", args["query"]) if t.strip()]
            expanded = []
            for t in raw_terms:
                expanded.extend(_MERCHANT_ALIASES.get(t, [t]))
            or_parts = []
            for term in dict.fromkeys(expanded):
                like = f"%{term}%"
                t_nosp = term.replace(" ", "")
                if len(t_nosp) >= 4:
                    like_nosp = f"%{t_nosp}%"
                    or_parts.append("(LOWER(t.counterparty) LIKE ? OR LOWER(t.merchant_key) LIKE ? OR REPLACE(LOWER(t.counterparty), ' ', '') LIKE ? OR REPLACE(LOWER(t.merchant_key), ' ', '') LIKE ?)")
                    params.extend([like, like, like_nosp, like_nosp])
                else:
                    or_parts.append("(LOWER(t.counterparty) LIKE ? OR LOWER(t.merchant_key) LIKE ?)")
                    params.extend([like, like])
            if or_parts:
                where.append("(" + " OR ".join(or_parts) + ")")
        sort_map = {
            "count_desc": "tx_count DESC, total_eur DESC",
            "recent_desc": "last_date DESC, total_eur DESC",
        }
        order = sort_map.get(args.get("sort_by") or "spend_desc", "total_eur DESC, tx_count DESC")
        with db_session() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT COALESCE(NULLIF(t.merchant_key, ''), LOWER(t.counterparty)) AS merchant_key,
                           MAX(t.counterparty) AS name,
                           COUNT(*) AS tx_count,
                           ROUND(SUM(t.amount), 2) AS total_eur,
                           MAX(t.date) AS last_date,
                           MAX(c.name) AS category
                    FROM transactions t
                    LEFT JOIN categories c ON c.id = COALESCE(t.user_category_id, t.auto_category_id)
                    WHERE {' AND '.join(where)}
                    GROUP BY COALESCE(NULLIF(t.merchant_key, ''), LOWER(t.counterparty))
                    ORDER BY {order}
                    LIMIT ?
                    """,
                    (*params, limit),
                )
            ]
        return {"tx_type": tx_type, "count": len(rows), "merchants": rows}, None

    if name == "search_transactions":
        limit = max(1, min(50, int(args.get("limit") or 25)))
        where = ["t.user_excluded = 0"]
        params = []
        if args.get("query"):
            raw_terms = [t.strip().lower() for t in re.split(r"[|,]", args["query"]) if t.strip()]
            expanded = []
            for t in raw_terms:
                expanded.extend(_MERCHANT_ALIASES.get(t, [t]))
            or_parts = []
            for term in dict.fromkeys(expanded):
                like = f"%{term}%"
                or_parts.append("(LOWER(t.counterparty) LIKE ? OR LOWER(t.description) LIKE ? OR LOWER(t.merchant_key) LIKE ?)")
                params.extend([like, like, like])
            if or_parts:
                where.append("(" + " OR ".join(or_parts) + ")")
        if args.get("category_slug"):
            where.append("c.slug = ?")
            params.append(args["category_slug"])
        if args.get("start_date"):
            where.append("t.date >= ?")
            params.append(args["start_date"])
        if args.get("end_date"):
            where.append("t.date <= ?")
            params.append(args["end_date"])
        if args.get("min_amount") is not None:
            where.append("t.amount >= ?")
            params.append(float(args["min_amount"]))
        if args.get("tx_type"):
            where.append("t.tx_type = ?")
            params.append(args["tx_type"])
        order = "t.amount DESC, t.date DESC" if args.get("sort_by") == "amount_desc" else "t.date DESC, t.firefly_journal_id DESC"
        sql = f"""
            SELECT t.firefly_journal_id AS id, t.date,
                   COALESCE(t.user_effective_month, t.auto_effective_month) AS month,
                   t.tx_type, t.amount, t.counterparty, t.merchant_key,
                   t.description AS desc,
                   c.name AS category
            FROM transactions t
            LEFT JOIN categories c ON c.id = COALESCE(t.user_category_id, t.auto_category_id)
            WHERE {' AND '.join(where)}
            ORDER BY {order}
            LIMIT ?
        """
        params.append(limit)
        with db_session() as conn:
            rows = [dict(r) for r in conn.execute(sql, params)]
            reimb_map = {
                int(r["expense_journal_id"]): round(float(r["reimb"]), 2)
                for r in conn.execute(
                    """
                    SELECT rg.expense_journal_id, SUM(rl.amount) AS reimb
                    FROM reimbursement_groups rg
                    JOIN reimbursement_links rl ON rl.group_id = rg.id
                    WHERE rg.status = 'confirmed'
                    GROUP BY rg.expense_journal_id
                    """
                )
            }
            linked_deps = {
                int(r[0])
                for r in conn.execute(
                    """
                    SELECT rl.deposit_journal_id
                    FROM reimbursement_groups rg
                    JOIN reimbursement_links rl ON rl.group_id = rg.id
                    WHERE rg.status = 'confirmed'
                    """
                )
            }
        for r in rows:
            r["memo"] = _extract_memo(r.pop("desc", ""))
            if r["tx_type"] == "Withdrawal":
                r["reimbursed_amount"] = reimb_map.get(r["id"], 0.0)
            else:
                r["already_linked"] = r["id"] in linked_deps
        return {"count": len(rows), "sum_eur": round(sum(r["amount"] for r in rows), 2), "rows": rows}, None

    if name == "search_paperless":
        return search_paperless_on_demand(args.get("query", ""), int(args.get("limit") or 5)), None

    if name == "propose_categorize_merchants":
        res = _create_categorize_proposal(
            query=args.get("query", ""),
            category_name=args.get("category_name", ""),
            create_if_missing=True,
            is_fixed=args.get("is_fixed"),
            queries=args.get("queries"),
            merchant_keys=args.get("merchant_keys"),
        )
        return res, (res if "action_id" in res else None)

    if name == "propose_categorize_transactions":
        res = _create_categorize_transactions_proposal(
            args.get("journal_ids") or [],
            args.get("category_name", ""),
        )
        return res, (res if "action_id" in res else None)

    if name == "propose_mark_fixed":
        res = _create_mark_fixed_proposal(args.get("query", ""), bool(args.get("is_fixed", True)))
        return res, (res if "action_id" in res else None)

    if name == "propose_shift_month":
        res = _create_shift_month_proposal(args.get("journal_ids") or [], args.get("target_month", ""))
        return res, (res if "action_id" in res else None)

    if name == "propose_link_reimbursements":
        res = _create_link_reimbursements_proposal(args.get("links") or [])
        return res, (res if "action_id" in res else None)

    if name == "propose_create_category":
        res = _create_category_proposal(
            args.get("name", ""),
            color=args.get("color"),
            default_fixed=bool(args.get("default_fixed", False)),
        )
        return res, (res if "action_id" in res else None)

    if name == "propose_action_plan":
        res = _create_action_plan_proposal(
            args.get("title", ""),
            args.get("summary", ""),
            args.get("operations") or [],
        )
        return res, (res if "action_id" in res else None)

    return {"error": f"Unknown tool: {name}"}, None


def _sse(obj: dict) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


_TRIVIAL_GREETING_RE = re.compile(
    r"^\s*(hi|hello|hey|thanks|thank you|thx|ok|okay|cool|great|awesome|bye|goodbye|cheers)[!.?\s]*$",
    re.I,
)
_ACTION_INTENT_RE = re.compile(
    r"\b(categorize|categorise|reclassify|move\b.*\b(to|into)|put\b.*\b(in|into)|set\b.*\b(as|to)|"
    r"assign\b.*\bto|mark\b.*\b(fixed|variable)|link\b.*\b(to|with)|shift\b.*\bto|"
    r"create\b.*\bcategory|add\b.*\bcategory)\b",
    re.I,
)


def _needs_tools(question: str) -> bool:
    return not bool(_TRIVIAL_GREETING_RE.match(question or ""))


def _is_action_request(question: str) -> bool:
    return bool(_ACTION_INTENT_RE.search(question or ""))


# ---------- Server-Side Background AI Job Runner (Immune to Mobile Disconnects) ----------

class _AIJob:
    def __init__(self, job_id: str, session_id: str, question: str):
        self.job_id = job_id
        self.session_id = session_id
        self.question = question
        self.created_at = time.monotonic()
        self.finished_at: float | None = None
        self.status = "running"  # running | done | error
        self.status_text = "Thinking"
        self.progress = 8
        self.steps: list[str] = []
        self.content = ""
        self.actions: list[dict] = []
        self.events: list[dict] = []
        self.cond = threading.Condition()

    def push(self, ev: dict):
        with self.cond:
            et = ev.get("type")
            if et == "status":
                txt = ev.get("text") or self.status_text
                if txt and (not self.steps or self.steps[-1] != txt):
                    self.steps.append(txt)
                self.status_text = txt
                if ev.get("progress") is not None:
                    self.progress = ev["progress"]
            elif et == "reset_text":
                self.content = ""
            elif et == "token":
                self.content += ev.get("text") or ""
            elif et == "action" and ev.get("action"):
                self.actions.append(ev["action"])
            elif et == "done":
                self.status = "done"
                self.progress = 100
                self.finished_at = time.monotonic()
            elif et == "error":
                self.status = "error"
                self.finished_at = time.monotonic()
            self.events.append(ev)
            self.cond.notify_all()


_JOBS_LOCK = threading.Lock()
_AI_JOBS: dict[str, _AIJob] = {}
_ACTIVE_SESSION_JOB: dict[str, str] = {}


def _prune_old_jobs():
    now = time.monotonic()
    stale = [jid for jid, j in _AI_JOBS.items() if j.finished_at is not None and (now - j.finished_at) > 900]
    for jid in stale:
        j = _AI_JOBS.pop(jid, None)
        if j and _ACTIVE_SESSION_JOB.get(j.session_id) == jid:
            _ACTIVE_SESSION_JOB.pop(j.session_id, None)


def get_running_session_jobs() -> dict[str, dict]:
    """Return map of session_id -> running job summary for all currently generating chats."""
    with _JOBS_LOCK:
        _prune_old_jobs()
        out = {}
        for sid, jid in _ACTIVE_SESSION_JOB.items():
            job = _AI_JOBS.get(jid)
            if job and job.status == "running":
                out[sid] = {
                    "job_id": job.job_id,
                    "status_text": job.status_text,
                    "elapsed": int(time.monotonic() - job.created_at),
                }
        return out


def get_job_status(job_id: str) -> dict | None:
    """Return status + reply snippet for any tracked job (used by PWA notification watcher)."""
    with _JOBS_LOCK:
        _prune_old_jobs()
        job = _AI_JOBS.get(job_id)
        if not job:
            return None
        return {
            "job_id": job.job_id,
            "session_id": job.session_id,
            "status": job.status,
            "status_text": job.status_text,
            "elapsed": int((job.finished_at or time.monotonic()) - job.created_at),
            "snippet": (job.content or "").strip()[:140],
            "actions_count": len(job.actions),
        }


def get_active_session_job(session_id: str) -> dict | None:
    with _JOBS_LOCK:
        _prune_old_jobs()
        jid = _ACTIVE_SESSION_JOB.get(session_id)
        job = _AI_JOBS.get(jid) if jid else None
        if not job or job.status != "running":
            return None
        return {
            "job_id": job.job_id,
            "session_id": job.session_id,
            "question": job.question,
            "status": job.status,
            "status_text": job.status_text,
            "progress": job.progress,
            "steps": list(job.steps),
            "elapsed": int(time.monotonic() - job.created_at),
            "content": job.content,
            "actions": list(job.actions),
            "event_count": len(job.events),
        }


_TOOL_STEP_LABELS = {
    "get_monthly_overview": "Checking monthly cashflow",
    "compare_months": "Comparing months",
    "get_category_trends": "Analyzing category trends",
    "list_categories": "Checking categories",
    "list_merchants": "Searching merchants",
    "search_transactions": "Searching transactions",
    "get_repayment_candidates": "Finding repayments around purchase",
    "search_paperless": "Searching Paperless receipts",
    "propose_categorize_merchants": "Building category proposal",
    "propose_categorize_transactions": "Building transaction proposal",
    "propose_mark_fixed": "Building fixed-cost proposal",
    "propose_shift_month": "Building month-shift proposal",
    "propose_link_reimbursements": "Building reimbursement links",
    "propose_create_category": "Preparing new category",
    "propose_action_plan": "Building action plan",
}

_UNGROUNDED_DRAFT_RE = re.compile(
    r"(€\s*\d|\b(proposed|click\s+\*{0,2}apply|tap\s+\*{0,2}apply|already\s+in\s+[A-Z]|categoris|categoriz)\b)",
    re.I,
)


def _run_assistant_events(question: str, session_id: str, emit):
    """
    Core grounded tool-calling assistant loop executed inside a server-side background thread.
    Strictly enforces tool grounding, prevents repetition loops, and ALWAYS saves to chat_messages.
    """
    today = datetime.now().strftime("%Y-%m-%d")
    t0 = time.monotonic()
    max_tool_rounds = 4
    tool_budget_secs = 165.0
    require_tools_r0 = _needs_tools(question)

    with db_session() as conn:
        conn.execute(
            "INSERT INTO chat_messages (session_id, role, content) VALUES (?, 'user', ?)",
            (session_id, question),
        )
        cat_names = [
            r["name"]
            for r in conn.execute("SELECT name FROM categories WHERE kind='expense' ORDER BY sort_order, name")
        ]
        raw_hist = [
            dict(r)
            for r in conn.execute(
                "SELECT role, content, actions_json FROM chat_messages WHERE session_id=? ORDER BY id DESC LIMIT 4",
                (session_id,),
            )
        ]
    raw_hist.reverse()
    history = []
    prev_assistant_txt = ""
    for r in raw_hist:
        txt = (r["content"] or "").strip()
        # Strip any legacy bracketed repetition lines so they can never poison future turns
        txt = re.sub(r"\n*\[Previous action proposal already completed and shown to user\.\]", "", txt).strip()
        if not txt and r["role"] == "assistant":
            continue
        if r["role"] == "assistant":
            prev_assistant_txt = txt
            # Keep assistant history compact (prevents context bloat & speeds up prompt eval)
            if len(txt) > 500:
                txt = txt[:500] + "…"
        history.append({"role": r["role"], "content": txt})

    # Detect both explicit action requests AND implicit follow-ups ("X is a bar, Y is a burger joint")
    wants_action = _is_action_request(question) or bool(
        prev_assistant_txt
        and re.search(r"\b(categoris|categoriz|remaining|would you like me to|recognise|recognize|which categor)\b", prev_assistant_txt, re.I)
        and re.search(r"\b(is\s+a|goes\s+in|belongs|should\s+be|are\s+|into\s+|for\s+)\b", question, re.I)
    )

    owner_prefix = f"{OWNER_NAME}'s " if OWNER_NAME else "a "
    system_prompt = (
        f"You are {owner_prefix}strictly grounded local finance analyst (today {today}, currency EUR €). "
        f"Existing expense categories (use exact names, do NOT invent synonyms): {', '.join(cat_names)}.\n"
        "CRITICAL RULES:\n"
        "1. NEVER invent or copy EUR amounts, tx counts, or a merchant's current category from earlier chat messages. "
        "Every number, merchant, and current category MUST come from a tool call in THIS turn.\n"
        "2. Respond ONLY to the user's LATEST message. Earlier turns are already finished — never re-propose earlier actions.\n"
        "3. Be fast & tool-efficient: use compare_months(a, b) for month comparisons instead of looping search_transactions; "
        "to find group/gift repayments for a purchase, ALWAYS call get_repayment_candidates(expense_id) (it returns ALL nearby personal transfers with their bank memos — friends often write nicknames, gift recipient names, or casual notes rather than exact keywords!).\n"
        "4. WHENEVER the user asks to change ANY data (categorize, link/unlink reimbursements, edit/delete categories, shift months, mark fixed, add notes, exclude, or multi-step changes), "
        "call propose_categorize_merchants, propose_link_reimbursements, or propose_action_plan so the UI renders an Apply button.\n"
        "5. NEVER say 'I proposed' or 'Click Apply' unless a propose_* tool returned ok=true in THIS turn.\n"
        "6. Link Paperless docs as [Title](url). Be concise and never repeat lines."
    )

    messages = [{"role": "system", "content": system_prompt}] + history
    tools_used = []
    actions_created = []
    final_chunks = []

    emit({"type": "status", "text": "Reading your question", "progress": 12})

    def _compact_tool_payload(fn_name: str, res: dict) -> str:
        """Compact pipe-delimited output for large tables so llama-server prompt eval stays 4x faster."""
        if fn_name == "search_transactions" and "rows" in res:
            lines = [f"count={res['count']} sum=€{res['sum_eur']}", "id|date|type|eur|counterparty|cat|status|memo"]
            for r in res["rows"]:
                extra = f"reimb={r.get('reimbursed_amount', 0)}" if r["tx_type"] == "Withdrawal" else ("linked" if r.get("already_linked") else "unlinked")
                memo = (r.get("memo") or "").replace("|", "/")
                lines.append(f"{r['id']}|{r['date']}|{r['tx_type'][0]}|{r['amount']}|{r['counterparty']}|{r.get('category') or ''}|{extra}|{memo}")
            return "\n".join(lines)[:4500]
        if fn_name == "get_repayment_candidates" and "candidates" in res:
            exp = res.get("expense") or {}
            lines = [
                f"expense id={exp.get('id')} date={exp.get('date')} eur={exp.get('amount')} name={exp.get('counterparty')}",
                "dep_id|date|eur|person|linked|memo",
            ]
            for c in res["candidates"][:40]:
                memo = _extract_memo(c.get("description") or "").replace("|", "/")
                lines.append(f"{c['journal_id']}|{c['date']}|{c['amount']}|{c['person_name']}|{'yes' if c.get('linked') else 'no'}|{memo}")
            return "\n".join(lines)[:4500]
        if fn_name == "list_merchants" and "merchants" in res:
            lines = [f"tx_type={res['tx_type']} count={res['count']}", "merchant_key|name|tx_count|total_eur|last_date|current_cat"]
            for m in res["merchants"]:
                lines.append(f"{m['merchant_key']}|{m['name']}|{m['tx_count']}|{m['total_eur']}|{m['last_date']}|{m.get('category') or 'Uncategorized'}")
            return "\n".join(lines)[:4500]
        if fn_name.startswith("propose_") and "action_id" in res:
            prev = res.get("preview") or {}
            brief_merch = [
                f"{m['counterparty']} (€{m['total_eur']}, {m['tx_count']}x, {m['from_category']}->{m['to_category']})"
                for m in (prev.get("merchants") or [])[:20]
            ]
            out = {
                "ok": True,
                "action_id": res["action_id"],
                "title": res["title"],
                "summary": res["summary"],
                "note": "Apply button card is now displayed to the user.",
            }
            if brief_merch:
                out["matched_merchants"] = brief_merch
            return json.dumps(out, ensure_ascii=False)[:3500]
        return json.dumps(res, ensure_ascii=False)[:4500]

    def _run_llm_round(client, tool_mode: str, round_idx: int):
        """tool_mode: 'required' | 'auto' | 'none'."""
        body = {
            "model": LLM_MODEL,
            "temperature": 0.1,
            "repeat_penalty": 1.12,
            "max_tokens": 900,
            "stream": True,
            "cache_prompt": True,
            "messages": messages,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        if tool_mode in ("required", "auto"):
            body["tools"] = TOOLS_SPEC
            body["tool_choice"] = tool_mode

        acc_content = ""
        acc_tool_calls: dict[int, dict] = {}
        got_first_token = False
        round_tokens: list[str] = []

        with client.stream("POST", f"{LLM_ENDPOINT}/chat/completions", headers=_llm_headers(), json=body) as resp:
            resp.raise_for_status()
            for raw_line in resp.iter_lines():
                if not raw_line or not raw_line.startswith("data: "):
                    continue
                data_str = raw_line[6:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except Exception:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}

                tok = delta.get("content")
                if tok:
                    if not got_first_token:
                        got_first_token = True
                        emit({"type": "status", "text": "Writing reply", "progress": 78})
                    acc_content += tok
                    # Live repetition circuit-breaker: if the same line repeats 3x in a row, stop immediately
                    non_empty = [ln.strip() for ln in acc_content.splitlines() if len(ln.strip()) >= 18]
                    if len(non_empty) >= 3 and non_empty[-1] == non_empty[-2] == non_empty[-3]:
                        break
                    round_tokens.append(tok)
                    emit({"type": "token", "text": tok})

                if tool_mode in ("required", "auto"):
                    for tc in delta.get("tool_calls") or []:
                        idx = int(tc.get("index", 0))
                        if idx not in acc_tool_calls:
                            acc_tool_calls[idx] = {
                                "id": tc.get("id") or f"call_{round_idx}_{idx}",
                                "type": "function",
                                "function": {"name": "", "arguments": ""},
                            }
                        if tc.get("id"):
                            acc_tool_calls[idx]["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            acc_tool_calls[idx]["function"]["name"] += fn["name"]
                        if fn.get("arguments"):
                            acc_tool_calls[idx]["function"]["arguments"] += fn["arguments"]

        return acc_content, acc_tool_calls, round_tokens

    try:
        with httpx.Client(timeout=httpx.Timeout(connect=15.0, read=210.0, write=30.0, pool=15.0)) as client:
            completed = False
            nudge_used = False
            for round_idx in range(max_tool_rounds):
                tmode = "required" if (round_idx == 0 and require_tools_r0) else "auto"
                acc_content, acc_tool_calls, round_tokens = _run_llm_round(client, tool_mode=tmode, round_idx=round_idx)

                if not acc_tool_calls:
                    draft_txt = "".join(round_tokens).strip()
                    # Programmatic guard 1: model skipped tools entirely yet claimed figures/proposals/categories!
                    ungrounded_r0 = (not tools_used) and (wants_action or bool(_UNGROUNDED_DRAFT_RE.search(draft_txt)))
                    # Programmatic guard 2: user asked to categorize/change data & no propose_* action was created yet!
                    missing_proposal = wants_action and (not actions_created)

                    if (ungrounded_r0 or missing_proposal) and not nudge_used and round_idx < max_tool_rounds - 1:
                        nudge_used = True
                        if round_tokens:
                            emit({"type": "reset_text"})
                        if ungrounded_r0:
                            nudge = (
                                "STOP: You did not call any tool yet. Never claim a proposal exists or cite EUR amounts/categories without calling tools first. "
                                "Call list_merchants / search_transactions or propose_categorize_merchants NOW."
                            )
                            emit({"type": "status", "text": "Verifying in database", "progress": 34})
                        else:
                            nudge = (
                                "You have NOT called any propose_* tool yet, so no Apply button was created. "
                                "Call the matching propose_* tool NOW (e.g. propose_categorize_merchants with category_name and merchant_keys=[...] or queries=[...])."
                            )
                            emit({"type": "status", "text": "Building Apply proposal", "progress": 64})
                        messages.append({"role": "user", "content": nudge})
                        continue

                    final_chunks.extend(round_tokens)
                    completed = True
                    break

                if round_tokens:
                    emit({"type": "reset_text"})

                tc_list = [acc_tool_calls[k] for k in sorted(acc_tool_calls)][:5]
                messages.append({"role": "assistant", "content": acc_content or None, "tool_calls": tc_list})

                for step_i, tc in enumerate(tc_list):
                    fn_name = tc["function"]["name"]
                    try:
                        fn_args = json.loads(tc["function"]["arguments"] or "{}")
                    except Exception:
                        fn_args = {}
                    prog = min(68, 24 + round_idx * 15 + step_i * 5)
                    step_label = _TOOL_STEP_LABELS.get(fn_name, f"Running {fn_name.replace('_', ' ')}")
                    emit({"type": "status", "text": step_label, "progress": prog})
                    result, action_prop = _execute_tool(fn_name, fn_args)
                    tools_used.append({"tool": fn_name, "args": fn_args})
                    emit({"type": "tool", "tool": fn_name, "args": fn_args})
                    if action_prop:
                        actions_created.append(action_prop)
                        emit({"type": "action", "action": action_prop})

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "name": fn_name,
                            "content": _compact_tool_payload(fn_name, result),
                        }
                    )

                if (time.monotonic() - t0) >= tool_budget_secs:
                    break
                emit({"type": "status", "text": "Analyzing results", "progress": 72})

            if not completed:
                messages.append({
                    "role": "user",
                    "content": "Present your concise final answer now using ONLY exact figures and categories from the tool outputs above (do not call any more tools).",
                })
                emit({"type": "status", "text": "Writing reply", "progress": 76})
                _, _, round_tokens = _run_llm_round(client, tool_mode="none", round_idx=max_tool_rounds)
                final_chunks.extend(round_tokens)

        final_text = "".join(final_chunks).strip()
        # Strip any accidental trailing repeated identical lines
        lines = final_text.splitlines()
        cleaned_lines = []
        for ln in lines:
            if len(cleaned_lines) >= 2 and ln.strip() and ln.strip() == cleaned_lines[-1].strip() == cleaned_lines[-2].strip():
                continue
            cleaned_lines.append(ln)
        final_text = "\n".join(cleaned_lines).strip()

        if not final_text and actions_created:
            final_text = f"Prepared {len(actions_created)} proposal(s) above — tap **Apply** to confirm."
            emit({"type": "token", "text": final_text})
        elif not final_text:
            final_text = "I checked your data but couldn't find matching records. Try narrowing the merchant name or date range."
            emit({"type": "token", "text": final_text})
        elif not actions_created and re.search(r"\b(click|tap|see\s+an)\s+\*{0,2}apply\*{0,2}\b", final_text, re.I):
            note = "\n\n*(No Apply proposal card was created — ask again naming the merchant(s) and target category to generate one.)*"
            final_text += note
            emit({"type": "token", "text": note})

        with db_session() as conn:
            conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, tools_json, actions_json) VALUES (?, 'assistant', ?, ?, ?)",
                (
                    session_id,
                    final_text,
                    json.dumps(tools_used, ensure_ascii=False),
                    json.dumps([a["action_id"] for a in actions_created]),
                ),
            )
        emit({"type": "done", "progress": 100, "tools_used": tools_used, "actions": actions_created})
    except Exception as e:
        err_msg = f"Local LLM error: {type(e).__name__}: {e}"
        emit({"type": "error", "error": err_msg})


def start_ai_job(question: str, session_id: str = "default") -> _AIJob:
    """Start a decoupled server-side background thread for an Ask AI prompt."""
    job_id = uuid.uuid4().hex[:16]
    job = _AIJob(job_id=job_id, session_id=session_id, question=question)
    with _JOBS_LOCK:
        _prune_old_jobs()
        _AI_JOBS[job_id] = job
        _ACTIVE_SESSION_JOB[session_id] = job_id

    t = threading.Thread(
        target=_run_assistant_events,
        args=(question, session_id, job.push),
        name=f"cash-ai-{job_id}",
        daemon=True,
    )
    t.start()
    return job


def stream_ai_job(job_id: str, from_index: int = 0) -> Iterator[str]:
    """Stream events from a running or finished server-side AIJob with 3s keepalive heartbeats."""
    with _JOBS_LOCK:
        job = _AI_JOBS.get(job_id)
    if not job:
        yield _sse({"type": "error", "error": "AI job not found"})
        return

    idx = max(0, from_index)
    yield _sse({"type": "job", "job_id": job.job_id, "session_id": job.session_id})

    while True:
        with job.cond:
            if idx < len(job.events):
                batch = job.events[idx:]
                idx = len(job.events)
            elif job.status != "running":
                break
            else:
                job.cond.wait(timeout=3.0)
                if idx < len(job.events):
                    batch = job.events[idx:]
                    idx = len(job.events)
                elif job.status != "running":
                    break
                else:
                    # 3-second heartbeat keeps mobile Chrome & Nginx sockets alive during long prompt eval!
                    yield _sse({
                        "type": "heartbeat",
                        "job_id": job.job_id,
                        "elapsed": int(time.monotonic() - job.created_at),
                        "text": job.status_text,
                        "progress": job.progress,
                    })
                    continue

        for ev in batch:
            yield _sse(ev)
            if ev.get("type") in ("done", "error"):
                return


def stream_financial_assistant(question: str, session_id: str = "default") -> Iterator[str]:
    """Start a server-side background AI job and stream its events + 3s heartbeats over SSE."""
    job = start_ai_job(question, session_id=session_id)
    yield from stream_ai_job(job.job_id, from_index=0)


def ask_financial_assistant(question: str, session_id: str = "default") -> dict:
    """Non-streaming wrapper around stream_financial_assistant."""
    tokens = []
    tools_used = []
    actions = []
    for line in stream_financial_assistant(question, session_id=session_id):
        if not line.startswith("data: "):
            continue
        ev = json.loads(line[6:])
        if ev["type"] == "token":
            tokens.append(ev["text"])
        elif ev["type"] == "done":
            tools_used = ev.get("tools_used", [])
            actions = ev.get("actions", [])
        elif ev["type"] == "error":
            raise RuntimeError(ev["error"])
    return {"answer": "".join(tokens), "tools_used": tools_used, "actions": actions}


def generate_report(report_type: str = "monthly", period_key: str | None = None) -> dict:
    """
    Generate a pre-computed LLM financial report using exact SQL metrics and save to DB.
    Stored locally without external alert pings.
    """
    ov = get_overview(mode="aligned", net_mode=True)
    trends = get_category_trends(months_window=6, mode="aligned", net_mode=True)
    avg_sankey = get_average_sankey(window_months=6, mode="aligned", net_mode=True)

    now_ym = datetime.now().strftime("%Y-%m")
    complete_months = [m for m in ov["monthly_series"] if m["month"] != now_ym]
    target_month = period_key or (complete_months[-1]["month"] if complete_months else ov["active_month"])

    if report_type == "weekly":
        period_key = period_key or datetime.now().strftime("%Y-W%W")
        title = f"Weekly Financial Pulse · {period_key}"
        focus_instr = (
            "Write a crisp Weekly Financial Pulse covering: (1) Current balances & month-to-date pacing vs "
            "6-month average, (2) Notable recent spending categories or spikes, and (3) 2 concrete tips."
        )
    elif report_type == "trend":
        period_key = period_key or f"rolling-6m-{now_ym}"
        title = f"6-Month Spending & Savings Evolution · {now_ym}"
        focus_instr = (
            "Write an insightful 6-Month Financial Evolution report covering: (1) Savings rate & net worth trajectory, "
            "(2) Fixed vs variable split, (3) Fastest-rising & falling categories with top merchants, and (4) 3 actionable decisions."
        )
    else:
        report_type = "monthly"
        period_key = target_month
        title = f"Monthly Financial Review · {target_month}"
        focus_instr = (
            f"Write a sharp Monthly Financial Review for {target_month} vs prior month & 6-month average: "
            "(1) Income, Fixed, Variable, Savings Rate, (2) Category winners & overspends with exact EUR figures, "
            "(3) Notable merchants, (4) 3 practical recommendations."
        )

    metrics = {
        "generated_date": datetime.now().strftime("%Y-%m-%d"),
        "target_period": period_key,
        "total_balance_eur": ov["total_balance"],
        "checking_eur": ov["checking_balance"],
        "savings_eur": ov["savings_balance"],
        "recent_months": ov["monthly_series"][-6:],
        "six_month_avg_summary": avg_sankey.get("summary", {}),
        "category_trends_6m": [
            {
                "name": c["name"],
                "avg_monthly": c["avg_monthly"],
                "delta_pct": c["delta_pct"],
                "top_merchants": c["top_merchants"][:3],
                "last_3_months": c["series"][-3:],
            }
            for c in trends["categories"]
            if c["total"] > 30
        ],
    }

    owner_prefix = f"{OWNER_NAME}'s " if OWNER_NAME else "a "
    prompt = (
        f"You are {owner_prefix}personal financial analyst. Use ONLY the verified EUR data below.\n"
        f"{focus_instr}\n"
        "Format in clean Markdown for mobile reading: 1-2 sentence takeaway first, then short scannable bullets with bold EUR figures.\n\n"
        f"METRICS:\n{json.dumps(metrics, ensure_ascii=False)}"
    )

    body = {
        "model": LLM_MODEL,
        "temperature": 0.2,
        "max_tokens": 1200,
        "messages": [{"role": "user", "content": prompt}],
        "chat_template_kwargs": {"enable_thinking": False},
    }

    with httpx.Client(timeout=300.0) as client:
        resp = client.post(f"{LLM_ENDPOINT}/chat/completions", headers=_llm_headers(), json=body)
        resp.raise_for_status()
        body_md = (resp.json()["choices"][0]["message"]["content"] or "").strip()

    lines = [ln.strip() for ln in body_md.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    summary = (lines[0] if lines else title)[:220]

    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT INTO reports (report_type, period_key, title, summary, body_md, metrics_json, model)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (report_type, period_key, title, summary, body_md, json.dumps(metrics, ensure_ascii=False), LLM_MODEL),
        )
        rid = cur.lastrowid
        row = dict(conn.execute("SELECT * FROM reports WHERE id=?", (rid,)).fetchone())

    return row

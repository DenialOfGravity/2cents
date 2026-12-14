import csv
import io
import json
import re
import threading
import time
from pathlib import Path
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .db import init_db, db_session, get_app_settings, set_app_setting
from .backup import (
    list_backups,
    restore_backup,
    snapshot_pre_action,
    maybe_run_scheduled_backups,
)
from .sync import sync_from_firefly
from .categorizer import apply_rules, categorize_with_llm
from .intelligence import (
    run_fixed_and_month_alignment,
    detect_reimbursements,
    suggest_repayments_for_expense,
    save_manual_group_purchase,
    get_review_group_edit_options,
    update_and_confirm_review_group,
    is_personal_account_deposit,
)
from .analytics import (
    get_overview,
    get_category_trends,
    get_monthly_sankey,
    get_average_sankey,
    get_sankey_branch_items,
)
from .llm import (
    get_suggested_prompts,
    ask_financial_assistant,
    stream_financial_assistant,
    stream_ai_job,
    get_active_session_job,
    get_job_status,
    get_running_session_jobs,
    generate_report,
    search_paperless_on_demand,
    apply_ai_action,
    cancel_ai_action,
)
from .config import PAPERLESS_PUBLIC_URL, MCP_PORT

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(title="Two Cents", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

_sync_lock = threading.Lock()


def _backup_ticker():
    while True:
        try:
            maybe_run_scheduled_backups()
        except Exception:
            pass
        time.sleep(900)


@app.on_event("startup")
def _startup():
    init_db()
    maybe_run_scheduled_backups()
    threading.Thread(target=_backup_ticker, name="twocents-backup-ticker", daemon=True).start()


# ---------- PWA / Static root endpoints ----------

@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    return FileResponse(STATIC_DIR / "sw.js", media_type="application/javascript")


@app.get("/icon.svg")
def icon_svg():
    return FileResponse(STATIC_DIR / "icon.svg", media_type="image/svg+xml")


@app.get("/api/health")
def health():
    with db_session() as conn:
        tx_count = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        last_sync = conn.execute("SELECT value FROM sync_state WHERE key='last_sync'").fetchone()
    return {
        "ok": True,
        "transactions": tx_count,
        "last_sync": last_sync["value"] if last_sync else None,
        "paperless_public_url": PAPERLESS_PUBLIC_URL,
    }


# ---------- Sync & Pipeline ----------

def run_full_pipeline(run_llm_cat: bool = False, llm_batches: int = 4, reset_pending_reimb: bool = False) -> dict:
    with _sync_lock:
        s = sync_from_firefly()
        r = apply_rules()
        llm_res = categorize_with_llm(max_batches=llm_batches) if run_llm_cat else {"skipped": True}
        align = run_fixed_and_month_alignment()
        reimb = detect_reimbursements(reset_pending=reset_pending_reimb)
        bkp = maybe_run_scheduled_backups()
        return {"sync": s, "rules": r, "llm_categorization": llm_res, "alignment": align, "reimbursements": reimb, "backups": bkp}


@app.post("/api/sync")
def trigger_sync(run_llm: bool = False):
    try:
        return run_full_pipeline(run_llm_cat=run_llm, llm_batches=3)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Sync failed: {type(e).__name__}: {e}")


# ---------- Analytics Endpoints ----------

@app.get("/api/overview")
def api_overview(
    mode: str = Query("aligned", pattern="^(aligned|calendar)$"),
    net: bool = Query(True),
    month: str | None = Query(None),
):
    return get_overview(mode=mode, net_mode=net, selected_month=month)


@app.get("/api/trends")
def api_trends(
    category: str | None = Query(None),
    months: int = Query(12, ge=3, le=36),
    mode: str = Query("aligned", pattern="^(aligned|calendar)$"),
    net: bool = Query(True),
):
    return get_category_trends(category_slug=category, months_window=months, mode=mode, net_mode=net)


@app.get("/api/sankey")
def api_sankey(
    kind: str = Query("monthly", pattern="^(monthly|average)$"),
    month: str | None = Query(None),
    window: int = Query(6, ge=3, le=24),
    mode: str = Query("aligned", pattern="^(aligned|calendar)$"),
    net: bool = Query(True),
):
    if kind == "average":
        return get_average_sankey(window_months=window, mode=mode, net_mode=net)
    if not month:
        ov = get_overview(mode=mode, net_mode=net)
        month = ov["active_month"]
    return get_monthly_sankey(month=month, mode=mode, net_mode=net)


@app.get("/api/sankey/branch")
def api_sankey_branch(
    slug: str | None = Query(None),
    group: str | None = Query(None),
    kind: str = Query("monthly", pattern="^(monthly|average)$"),
    month: str | None = Query(None),
    window: int = Query(6, ge=3, le=24),
    mode: str = Query("aligned", pattern="^(aligned|calendar)$"),
    net: bool = Query(True),
):
    return get_sankey_branch_items(
        slug=slug, group=group, kind=kind, month=month, window_months=window, mode=mode, net_mode=net
    )


def _slugify_cat(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")
    return s[:32] or "custom"


_CATEGORY_SUGGESTION_TEMPLATES = [
    {"name": "Pharmacy & Medical", "slug": "pharmacy_medical", "color": "#4E8E85", "default_fixed": False, "keywords": ["pharma", "apothe", "doct", "dent", "clinic", "hospital", "medic"]},
    {"name": "Coffee & Bakeries", "slug": "coffee_bakeries", "color": "#B67300", "default_fixed": False, "keywords": ["coffee", "cafe", "bakery", "boulanger", "patisser", "starbucks", "espresso", "roast"]},
    {"name": "Fitness & Sport", "slug": "fitness_sport", "color": "#5A8C96", "default_fixed": False, "keywords": ["gym", "fitness", "decathlon", "sport", "climb", "padel", "swim", "yoga"]},
    {"name": "Clothing & Fashion", "slug": "clothing_fashion", "color": "#AE6A7E", "default_fixed": False, "keywords": ["uniqlo", "zara", "h&m", "nike", "adidas", "mango", "zalando", "vinted", "apparel"]},
    {"name": "Home & Furniture", "slug": "home_furniture", "color": "#8A72A6", "default_fixed": False, "keywords": ["ikea", "hardware", "furniture", "garden", "homeware", "lighting", "decor"]},
    {"name": "Events & Concerts", "slug": "events_concerts", "color": "#C29B40", "default_fixed": False, "keywords": ["ticketmaster", "cinema", "eventbrite", "museum", "concert", "theatre", "festival"]},
    {"name": "Car & Fuel", "slug": "car_fuel", "color": "#8E8479", "default_fixed": False, "keywords": ["shell", "bp ", "esso", "totalenergies", "fuel", "petrol", "parking", "charging", "toll"]},
    {"name": "Education & Books", "slug": "education_books", "color": "#5B829E", "default_fixed": False, "keywords": ["book", "udemy", "coursera", "kindle", "audible", "university", "tuition"]},
    {"name": "Investments & Savings", "slug": "investments", "color": "#63936E", "default_fixed": False, "keywords": ["degiro", "trade republic", "interactive brokers", "vanguard", "etf", "broker"]},
    {"name": "Pets", "slug": "pets", "color": "#B86666", "default_fixed": False, "keywords": ["vet", "zooplus", "pet ", "animal", "grooming"]},
    {"name": "Hobbies", "slug": "hobbies", "color": "#9A6E9E", "default_fixed": False, "keywords": ["steam", "playstation", "nintendo", "lego", "guitar", "music", "camera", "photo"]},
    {"name": "Charity & Donations", "slug": "charity", "color": "#C07A74", "default_fixed": False, "keywords": ["red cross", "unicef", "oxfam", "donat", "charity", "msf"]},
]


@app.get("/api/categories")
def api_categories():
    with db_session() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT c.*,
                       COUNT(DISTINCT CASE WHEN t.tx_type='Withdrawal' AND t.user_excluded=0 THEN t.merchant_key END) AS merchant_count,
                       COUNT(CASE WHEN t.tx_type='Withdrawal' AND t.user_excluded=0 THEN 1 END) AS tx_count,
                       ROUND(COALESCE(SUM(CASE WHEN t.tx_type='Withdrawal' AND t.user_excluded=0 THEN t.amount ELSE 0 END), 0), 2) AS total_eur
                FROM categories c
                LEFT JOIN transactions t ON COALESCE(t.user_category_id, t.auto_category_id) = c.id
                GROUP BY c.id
                ORDER BY c.sort_order, c.name
                """
            )
        ]
    return rows


@app.get("/api/categories/suggestions")
def api_category_suggestions():
    with db_session() as conn:
        existing_slugs = {r["slug"] for r in conn.execute("SELECT slug FROM categories")}
        existing_names = {r["name"].strip().lower() for r in conn.execute("SELECT name FROM categories")}
        merchants = [
            (r["merchant_key"] or "", (r["cp"] or "").lower(), int(r["cnt"]), float(r["tot"]))
            for r in conn.execute(
                """
                SELECT merchant_key, MAX(counterparty) AS cp, COUNT(*) AS cnt, SUM(amount) AS tot
                FROM transactions
                WHERE tx_type='Withdrawal' AND user_excluded=0
                GROUP BY merchant_key
                """
            )
        ]
    suggestions = []
    for tpl in _CATEGORY_SUGGESTION_TEMPLATES:
        if tpl["slug"] in existing_slugs or tpl["name"].lower() in existing_names:
            continue
        matched = []
        matched_eur = 0.0
        for mk, cp, cnt, tot in merchants:
            hay = f"{mk} {cp}"
            if any(kw in hay for kw in tpl["keywords"]):
                matched.append(cp or mk)
                matched_eur += tot
        suggestions.append({
            "name": tpl["name"],
            "slug": tpl["slug"],
            "color": tpl["color"],
            "default_fixed": tpl["default_fixed"],
            "matched_merchants": len(matched),
            "matched_eur": round(matched_eur, 2),
            "sample_merchants": matched[:3],
        })
    suggestions.sort(key=lambda s: (-s["matched_merchants"], -s["matched_eur"], s["name"]))
    return {"suggestions": suggestions}


class CategoryCreate(BaseModel):
    name: str
    color: str = "#B67300"
    default_fixed: bool = False
    kind: str = "expense"


@app.post("/api/categories")
def api_category_create(body: CategoryCreate):
    name = (body.name or "").strip()
    if not name or len(name) > 48:
        raise HTTPException(status_code=400, detail="Category name must be 1–48 characters")
    slug = _slugify_cat(name)
    color = body.color if re.fullmatch(r"#[0-9A-Fa-f]{6}", body.color or "") else "#B67300"
    kind = body.kind if body.kind in ("expense", "income", "transfer") else "expense"
    snapshot_pre_action(f"Before creating category '{name}'")
    with db_session() as conn:
        dup = conn.execute("SELECT id, name FROM categories WHERE slug=? OR LOWER(name)=LOWER(?)", (slug, name)).fetchone()
        if dup:
            raise HTTPException(status_code=409, detail=f"Category '{dup['name']}' already exists")
        max_ord = conn.execute("SELECT COALESCE(MAX(sort_order), 15) FROM categories WHERE kind='expense'").fetchone()[0]
        cur = conn.execute(
            "INSERT INTO categories (slug, name, kind, color, icon, default_fixed, sort_order) VALUES (?, ?, ?, ?, 'tag', ?, ?)",
            (slug, name, kind, color, 1 if body.default_fixed else 0, max_ord + 1),
        )
        cat = dict(conn.execute("SELECT * FROM categories WHERE id=?", (cur.lastrowid,)).fetchone())
    cat.update({"merchant_count": 0, "tx_count": 0, "total_eur": 0.0})
    return cat


class CategoryPatch(BaseModel):
    name: str | None = None
    color: str | None = None
    default_fixed: bool | None = None
    sort_order: int | None = None


@app.patch("/api/categories/{cat_id}")
def api_category_patch(cat_id: int, body: CategoryPatch):
    snapshot_pre_action(f"Before updating category #{cat_id}")
    with db_session() as conn:
        cat = conn.execute("SELECT * FROM categories WHERE id=?", (cat_id,)).fetchone()
        if not cat:
            raise HTTPException(status_code=404, detail="Category not found")
        updates, params = [], []
        if body.name is not None:
            nm = body.name.strip()
            if not nm or len(nm) > 48:
                raise HTTPException(status_code=400, detail="Invalid name")
            updates.append("name = ?")
            params.append(nm)
        if body.color is not None:
            if not re.fullmatch(r"#[0-9A-Fa-f]{6}", body.color):
                raise HTTPException(status_code=400, detail="Invalid hex color")
            updates.append("color = ?")
            params.append(body.color)
        if body.default_fixed is not None:
            updates.append("default_fixed = ?")
            params.append(1 if body.default_fixed else 0)
        if body.sort_order is not None:
            updates.append("sort_order = ?")
            params.append(int(body.sort_order))
        if updates:
            params.append(cat_id)
            conn.execute(f"UPDATE categories SET {', '.join(updates)} WHERE id = ?", params)
        updated = dict(conn.execute("SELECT * FROM categories WHERE id=?", (cat_id,)).fetchone())
    return updated


@app.delete("/api/categories/{cat_id}")
def api_category_delete(cat_id: int, reassign_to_id: int | None = Query(None)):
    snapshot_pre_action(f"Before deleting category #{cat_id}")
    with db_session() as conn:
        cat = conn.execute("SELECT * FROM categories WHERE id=?", (cat_id,)).fetchone()
        if not cat:
            raise HTTPException(status_code=404, detail="Category not found")
        if cat["slug"] in ("other", "income", "transfer"):
            raise HTTPException(status_code=400, detail=f"System category '{cat['name']}' cannot be deleted")
        fallback = None
        if reassign_to_id and reassign_to_id != cat_id:
            fallback = conn.execute("SELECT id FROM categories WHERE id=?", (reassign_to_id,)).fetchone()
        if not fallback:
            fallback = conn.execute("SELECT id FROM categories WHERE slug='other'").fetchone()
        fb_id = fallback["id"] if fallback else None
        conn.execute("UPDATE transactions SET user_category_id=? WHERE user_category_id=?", (fb_id, cat_id))
        conn.execute("UPDATE transactions SET auto_category_id=? WHERE auto_category_id=?", (fb_id, cat_id))
        if fb_id:
            conn.execute("UPDATE merchant_rules SET category_id=? WHERE category_id=?", (fb_id, cat_id))
        else:
            conn.execute("DELETE FROM merchant_rules WHERE category_id=?", (cat_id,))
        conn.execute("DELETE FROM categories WHERE id=?", (cat_id,))
    return {"ok": True, "deleted_id": cat_id, "reassigned_to": fb_id}


# ---------- Merchants & People Manager ----------

@app.get("/api/merchants")
def api_merchants_list(
    q: str | None = Query(None),
    category: str | None = Query(None),
    entity_type: str = Query("all", pattern="^(all|merchant|person)$"),
    tx_type: str = Query("Withdrawal", pattern="^(Withdrawal|Deposit|all)$"),
    sort: str = Query("spend_desc", pattern="^(spend_desc|spend_asc|count_desc|name_asc|recent_desc|cat_asc)$"),
    limit: int = Query(250, ge=1, le=500),
):
    where = ["t.user_excluded = 0", "t.tx_type != 'Opening balance'"]
    params: list = []
    if tx_type != "all":
        where.append("t.tx_type = ?")
        params.append(tx_type)
    else:
        where.append("t.tx_type IN ('Withdrawal', 'Deposit')")
    if q:
        like = f"%{q.lower()}%"
        where.append("(LOWER(t.counterparty) LIKE ? OR LOWER(t.merchant_key) LIKE ?)")
        params.extend([like, like])
    if category:
        where.append("c.slug = ?")
        params.append(category)

    with db_session() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT COALESCE(NULLIF(t.merchant_key, ''), LOWER(t.counterparty)) AS merchant_key,
                       MAX(t.counterparty) AS display_name,
                       MAX(t.description) AS sample_desc,
                       t.tx_type,
                       COUNT(*) AS tx_count,
                       ROUND(SUM(t.amount), 2) AS total_eur,
                       ROUND(AVG(t.amount), 2) AS avg_eur,
                       MAX(t.date) AS last_date,
                       MIN(t.date) AS first_date,
                       COALESCE(t.user_category_id, t.auto_category_id) AS category_id,
                       MAX(c.slug) AS cat_slug,
                       MAX(c.name) AS cat_name,
                       MAX(c.color) AS cat_color,
                       MAX(COALESCE(t.user_is_fixed, t.auto_is_fixed)) AS is_fixed
                FROM transactions t
                LEFT JOIN categories c ON c.id = COALESCE(t.user_category_id, t.auto_category_id)
                WHERE {' AND '.join(where)}
                GROUP BY COALESCE(NULLIF(t.merchant_key, ''), LOWER(t.counterparty)), t.tx_type
                """,
                params,
            )
        ]

    items = []
    for r in rows:
        is_person = is_personal_account_deposit({
            "amount": 50.0,
            "counterparty": r["display_name"] or "",
            "description": r["sample_desc"] or "",
        })
        etype = "person" if is_person else "merchant"
        if entity_type != "all" and etype != entity_type:
            continue
        r["entity_type"] = etype
        r.pop("sample_desc", None)
        items.append(r)

    sort_keys = {
        "spend_desc": lambda x: (-x["total_eur"], -x["tx_count"]),
        "spend_asc": lambda x: (x["total_eur"], x["display_name"].lower()),
        "count_desc": lambda x: (-x["tx_count"], -x["total_eur"]),
        "name_asc": lambda x: ((x["display_name"] or "").lower(), -x["total_eur"]),
        "recent_desc": lambda x: (x["last_date"] or "", x["total_eur"]),
        "cat_asc": lambda x: ((x["cat_name"] or "zzz").lower(), -x["total_eur"]),
    }
    if sort == "recent_desc":
        items.sort(key=lambda x: (x["last_date"] or "", x["total_eur"]), reverse=True)
    else:
        items.sort(key=sort_keys[sort])

    return {"total": len(items), "items": items[:limit]}


class MerchantPatch(BaseModel):
    category_id: int | None = None
    is_fixed: bool | None = None
    tx_type: str = "Withdrawal"


@app.patch("/api/merchants/{merchant_key:path}")
def api_merchant_patch(merchant_key: str, body: MerchantPatch):
    """Update category and/or fixed status for all transactions of a merchant/person + save persistent user rule."""
    mk = merchant_key.strip()
    if not mk:
        raise HTTPException(status_code=400, detail="Empty merchant_key")
    snapshot_pre_action(f"Before updating merchant '{mk}'")
    updated = 0
    with db_session() as conn:
        if body.category_id is not None:
            cat = conn.execute("SELECT id FROM categories WHERE id=?", (body.category_id,)).fetchone()
            if not cat:
                raise HTTPException(status_code=404, detail="Category not found")
            conn.execute(
                """
                INSERT INTO merchant_rules (pattern, match_type, category_id, is_fixed, priority, source)
                VALUES (?, 'exact', ?, ?, 120, 'user')
                ON CONFLICT(pattern, match_type, source) DO UPDATE SET
                    category_id = excluded.category_id,
                    is_fixed = COALESCE(excluded.is_fixed, merchant_rules.is_fixed),
                    priority = 120
                """,
                (mk, body.category_id, (1 if body.is_fixed else 0) if body.is_fixed is not None else None),
            )
            res = conn.execute(
                """
                UPDATE transactions
                SET user_category_id = ?, category_source = 'user'
                WHERE (merchant_key = ? OR LOWER(counterparty) = ?) AND tx_type = ?
                """,
                (body.category_id, mk, mk.lower(), body.tx_type),
            )
            updated = res.rowcount
            # Also resolve any pending category_check review item for this merchant
            conn.execute(
                """
                UPDATE review_items SET status='confirmed', decided_at=datetime('now')
                WHERE kind='category_check' AND status='pending'
                  AND json_extract(payload_json, '$.merchant_key') = ?
                """,
                (mk,),
            )
        if body.is_fixed is not None:
            val = 1 if body.is_fixed else 0
            res = conn.execute(
                "UPDATE transactions SET user_is_fixed = ? WHERE (merchant_key = ? OR LOWER(counterparty) = ?) AND tx_type = ?",
                (val, mk, mk.lower(), body.tx_type),
            )
            updated = max(updated, res.rowcount)
            conn.execute("UPDATE merchant_rules SET is_fixed = ? WHERE pattern = ?", (val, mk))

    if body.is_fixed is not None:
        run_fixed_and_month_alignment()

    return {"ok": True, "merchant_key": mk, "updated_transactions": updated}


# ---------- Transactions (Local-Only Tweaks — NEVER writes to Firefly!) ----------

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe_cell(value: object) -> str:
    """Neutralize spreadsheet formula injection while keeping empty values clean."""
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    stripped = text.lstrip(" ")
    if text.startswith(_FORMULA_PREFIXES) or (stripped and stripped[0] in ("=", "+", "-", "@")):
        return "'" + text
    return text


def _build_tx_query(
    q: str | None,
    category: str | None,
    merchant_key: str | None,
    month: str | None,
    mode: str,
    account_id: int | None,
    tx_type: str | None,
    fixed_only: bool,
    sort: str,
) -> tuple[str, list, str]:
    where = ["t.tx_type != 'Opening balance'"]
    params: list = []
    if q:
        like = f"%{q.lower()}%"
        where.append("(LOWER(t.counterparty) LIKE ? OR LOWER(t.description) LIKE ? OR LOWER(t.user_notes) LIKE ? OR LOWER(t.merchant_key) LIKE ?)")
        params.extend([like, like, like, like])
    if category:
        where.append("c.slug = ?")
        params.append(category)
    if merchant_key:
        where.append("t.merchant_key = ?")
        params.append(merchant_key)
    if month:
        mcol = "COALESCE(t.user_effective_month, t.auto_effective_month)" if mode == "aligned" else "t.calendar_month"
        where.append(f"{mcol} = ?")
        params.append(month)
    if account_id is not None:
        where.append("(t.source_account_id = ? OR t.dest_account_id = ?)")
        params.extend([account_id, account_id])
    if tx_type:
        where.append("t.tx_type = ?")
        params.append(tx_type)
    if fixed_only:
        where.append("COALESCE(t.user_is_fixed, t.auto_is_fixed) = 1")

    order_map = {
        "date_desc": "t.date DESC, t.firefly_journal_id DESC",
        "date_asc": "t.date ASC, t.firefly_journal_id ASC",
        "amount_desc": "t.amount DESC, t.date DESC",
        "amount_asc": "t.amount ASC, t.date DESC",
    }
    return " AND ".join(where), params, order_map[sort]


@app.get("/api/transactions")
def api_transactions(
    q: str | None = Query(None),
    category: str | None = Query(None),
    merchant_key: str | None = Query(None),
    month: str | None = Query(None),
    mode: str = Query("aligned", pattern="^(aligned|calendar)$"),
    account_id: int | None = Query(None),
    tx_type: str | None = Query(None),
    fixed_only: bool = Query(False),
    sort: str = Query("date_desc", pattern="^(date_desc|date_asc|amount_desc|amount_asc)$"),
    limit: int = Query(80, ge=1, le=250),
    offset: int = Query(0, ge=0),
):
    where_sql, params, order_sql = _build_tx_query(
        q, category, merchant_key, month, mode, account_id, tx_type, fixed_only, sort
    )

    with db_session() as conn:
        total = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM transactions t
            LEFT JOIN categories c ON c.id = COALESCE(t.user_category_id, t.auto_category_id)
            WHERE {where_sql}
            """,
            params,
        ).fetchone()[0]

        reimb_map = {
            int(r["expense_journal_id"]): float(r["reimb"])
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
        reimb_deps = {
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

        rows = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT t.firefly_journal_id AS id, t.date, t.calendar_month,
                       COALESCE(t.user_effective_month, t.auto_effective_month) AS effective_month,
                       t.month_shift_reason, t.tx_type, t.amount, t.signed_amount,
                       t.source_account_name, t.dest_account_name,
                       t.counterparty, t.merchant_key, t.description,
                       COALESCE(t.user_category_id, t.auto_category_id) AS category_id,
                       t.category_source,
                       c.slug AS cat_slug, c.name AS cat_name, c.color AS cat_color,
                       COALESCE(t.user_is_fixed, t.auto_is_fixed) AS is_fixed,
                       t.user_excluded, t.user_notes,
                       t.paperless_doc_id, t.paperless_doc_title
                FROM transactions t
                LEFT JOIN categories c ON c.id = COALESCE(t.user_category_id, t.auto_category_id)
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                (*params, limit, offset),
            )
        ]

    for r in rows:
        reimb = reimb_map.get(r["id"], 0.0)
        r["reimbursed_amount"] = round(reimb, 2)
        r["net_amount"] = (
            round(max(0.0, r["amount"] - reimb), 2)
            if r["tx_type"] == "Withdrawal"
            else (0.0 if r["id"] in reimb_deps else r["amount"])
        )
        r["is_reimbursement_deposit"] = r["id"] in reimb_deps
        if r["paperless_doc_id"]:
            r["paperless_url"] = f"{PAPERLESS_PUBLIC_URL}/documents/{r['paperless_doc_id']}/details"

    return {"total": total, "items": rows}


@app.get("/api/transactions/export.csv")
def api_transactions_export_csv(
    q: str | None = Query(None),
    category: str | None = Query(None),
    merchant_key: str | None = Query(None),
    month: str | None = Query(None),
    mode: str = Query("aligned", pattern="^(aligned|calendar)$"),
    account_id: int | None = Query(None),
    tx_type: str | None = Query(None),
    fixed_only: bool = Query(False),
    sort: str = Query("date_desc", pattern="^(date_desc|date_asc|amount_desc|amount_asc)$"),
):
    """Export matching transactions as UTF-8 BOM CSV with spreadsheet formula-injection protection."""
    where_sql, params, order_sql = _build_tx_query(
        q, category, merchant_key, month, mode, account_id, tx_type, fixed_only, sort
    )
    with db_session() as conn:
        rows = conn.execute(
            f"""
            SELECT t.date,
                   COALESCE(t.user_effective_month, t.auto_effective_month) AS effective_month,
                   t.tx_type, t.amount, t.signed_amount, t.currency,
                   c.name AS cat_name, t.counterparty, t.merchant_key, t.description,
                   t.source_account_name, t.dest_account_name,
                   COALESCE(t.user_is_fixed, t.auto_is_fixed) AS is_fixed,
                   t.user_notes
            FROM transactions t
            LEFT JOIN categories c ON c.id = COALESCE(t.user_category_id, t.auto_category_id)
            WHERE {where_sql}
            ORDER BY {order_sql}
            """,
            params,
        ).fetchall()

    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        [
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
    )
    for r in rows:
        writer.writerow(
            [
                _csv_safe_cell(r["date"]),
                _csv_safe_cell(r["effective_month"]),
                _csv_safe_cell(r["tx_type"]),
                f"{float(r['amount'] or 0.0):.2f}",
                f"{float(r['signed_amount'] or 0.0):.2f}",
                _csv_safe_cell(r["currency"]),
                _csv_safe_cell(r["cat_name"] or ""),
                _csv_safe_cell(r["counterparty"]),
                _csv_safe_cell(r["merchant_key"]),
                _csv_safe_cell(r["description"]),
                _csv_safe_cell(r["source_account_name"] or ""),
                _csv_safe_cell(r["dest_account_name"] or ""),
                "yes" if r["is_fixed"] else "no",
                _csv_safe_cell(r["user_notes"] or ""),
            ]
        )

    return Response(
        content=buf.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="2cents-transactions.csv"'},
    )


@app.get("/api/merchants/{merchant_key:path}/samples")
def api_merchant_samples(merchant_key: str, limit: int = Query(8, ge=1, le=20)):
    """Sample transactions for a merchant (used by 'Inspect transactions' on Review cards)."""
    with db_session() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT firefly_journal_id AS id, date, amount, counterparty, description,
                       source_account_name, dest_account_name
                FROM transactions
                WHERE merchant_key = ? AND tx_type = 'Withdrawal'
                ORDER BY date DESC, amount DESC
                LIMIT ?
                """,
                (merchant_key, limit),
            )
        ]
    return {"merchant_key": merchant_key, "samples": rows}


@app.get("/api/transactions/{journal_id}/repayment-candidates")
def api_repayment_candidates(journal_id: int):
    """Suggest personal-account repayments from named people for 'Track group purchase'."""
    res = suggest_repayments_for_expense(journal_id)
    if "error" in res:
        raise HTTPException(status_code=404, detail=res["error"])
    return res


class GroupPurchaseReq(BaseModel):
    deposit_ids: list[int]


@app.post("/api/transactions/{journal_id}/group-purchase")
def api_save_group_purchase(journal_id: int, body: GroupPurchaseReq):
    snapshot_pre_action(f"Before saving group purchase #{journal_id}")
    try:
        return save_manual_group_purchase(journal_id, body.deposit_ids)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


class TxPatch(BaseModel):
    category_id: int | None = None
    apply_to_merchant: bool = False
    effective_month: str | None = None
    is_fixed: bool | None = None
    excluded: bool | None = None
    notes: str | None = None
    paperless_doc_id: int | None = None
    paperless_doc_title: str | None = None


@app.patch("/api/transactions/{journal_id}")
def patch_transaction(journal_id: int, body: TxPatch):
    """Modify local-only metadata for a transaction. Never writes to Firefly III."""
    snapshot_pre_action(f"Before editing transaction #{journal_id}")
    with db_session() as conn:
        tx = conn.execute("SELECT * FROM transactions WHERE firefly_journal_id=?", (journal_id,)).fetchone()
        if not tx:
            raise HTTPException(status_code=404, detail="Transaction not found")

        updates = []
        params = []
        if body.category_id is not None:
            updates.append("user_category_id = ?")
            params.append(body.category_id)
            updates.append("category_source = 'user'")
        if body.effective_month is not None:
            val = body.effective_month.strip() or None
            updates.append("user_effective_month = ?")
            params.append(val)
        if body.is_fixed is not None:
            updates.append("user_is_fixed = ?")
            params.append(1 if body.is_fixed else 0)
        if body.excluded is not None:
            updates.append("user_excluded = ?")
            params.append(1 if body.excluded else 0)
        if body.notes is not None:
            updates.append("user_notes = ?")
            params.append(body.notes)
        if body.paperless_doc_id is not None:
            updates.append("paperless_doc_id = ?")
            params.append(body.paperless_doc_id if body.paperless_doc_id > 0 else None)
            updates.append("paperless_doc_title = ?")
            params.append(body.paperless_doc_title if body.paperless_doc_id > 0 else None)

        if updates:
            params.append(journal_id)
            conn.execute(f"UPDATE transactions SET {', '.join(updates)} WHERE firefly_journal_id = ?", params)

        if body.apply_to_merchant and body.category_id is not None and tx["merchant_key"]:
            mk = tx["merchant_key"]
            conn.execute(
                """
                INSERT INTO merchant_rules (pattern, match_type, category_id, is_fixed, priority, source)
                VALUES (?, 'exact', ?, ?, 120, 'user')
                ON CONFLICT(pattern, match_type, source) DO UPDATE SET
                    category_id = excluded.category_id,
                    is_fixed = excluded.is_fixed,
                    priority = 120
                """,
                (mk, body.category_id, (1 if body.is_fixed else 0) if body.is_fixed is not None else None),
            )
            conn.execute(
                """
                UPDATE transactions
                SET user_category_id = ?, category_source = 'user'
                WHERE merchant_key = ? AND tx_type = ?
                """,
                (body.category_id, mk, tx["tx_type"]),
            )
            if body.is_fixed is not None:
                conn.execute(
                    "UPDATE transactions SET user_is_fixed = ? WHERE merchant_key = ? AND tx_type = ?",
                    (1 if body.is_fixed else 0, mk, tx["tx_type"]),
                )

    if body.is_fixed is not None:
        run_fixed_and_month_alignment()

    return {"ok": True, "journal_id": journal_id}


# ---------- Quick-Review Feed ----------

@app.get("/api/review")
def api_review_list(status: str = Query("pending", pattern="^(pending|confirmed|rejected|all)$")):
    with db_session() as conn:
        if status == "all":
            rows = conn.execute("SELECT * FROM review_items ORDER BY status='pending' DESC, confidence DESC, id DESC LIMIT 100").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM review_items WHERE status=? ORDER BY confidence DESC, id DESC LIMIT 100",
                (status,),
            ).fetchall()
        counts = {
            r["status"]: r["cnt"]
            for r in conn.execute("SELECT status, COUNT(*) AS cnt FROM review_items GROUP BY status")
        }
    items = []
    for r in rows:
        d = dict(r)
        d["payload"] = json.loads(d.pop("payload_json", "{}"))
        items.append(d)
    return {"counts": counts, "items": items}


class ReviewDecision(BaseModel):
    decision: str  # confirmed | rejected
    category_id: int | None = None


@app.post("/api/review/{item_id}")
def api_review_decide(item_id: int, body: ReviewDecision):
    if body.decision not in ("confirmed", "rejected"):
        raise HTTPException(status_code=400, detail="decision must be confirmed or rejected")
    snapshot_pre_action(f"Before review decision #{item_id} ({body.decision})")

    with db_session() as conn:
        item = conn.execute("SELECT * FROM review_items WHERE id=?", (item_id,)).fetchone()
        if not item:
            raise HTTPException(status_code=404, detail="Review item not found")
        payload = json.loads(item["payload_json"])

        conn.execute(
            "UPDATE review_items SET status=?, decided_at=datetime('now') WHERE id=?",
            (body.decision, item_id),
        )

        if item["kind"] == "reimbursement" and item["ref_id"]:
            conn.execute(
                "UPDATE reimbursement_groups SET status=?, decided_at=datetime('now') WHERE id=?",
                (body.decision, item["ref_id"]),
            )
            if body.decision == "confirmed":
                dep_ids = [d["journal_id"] for d in payload.get("deposits", [])]
                if dep_ids:
                    placeholders = ",".join("?" for _ in dep_ids)
                    conflict_gids = [
                        r[0]
                        for r in conn.execute(
                            f"""
                            SELECT DISTINCT group_id FROM reimbursement_links
                            WHERE deposit_journal_id IN ({placeholders}) AND group_id != ?
                            """,
                            (*dep_ids, item["ref_id"]),
                        )
                    ]
                    for cgid in conflict_gids:
                        conn.execute(
                            "UPDATE reimbursement_groups SET status='rejected', decided_at=datetime('now') WHERE id=? AND status='pending'",
                            (cgid,),
                        )
                        conn.execute(
                            "UPDATE review_items SET status='rejected', decided_at=datetime('now') WHERE kind='reimbursement' AND ref_id=? AND status='pending'",
                            (cgid,),
                        )

        elif item["kind"] == "category_check":
            mk = payload.get("merchant_key")
            cid = body.category_id or payload.get("suggested_category_id")
            if body.decision == "confirmed" and mk and cid:
                conn.execute(
                    """
                    INSERT INTO merchant_rules (pattern, match_type, category_id, priority, source)
                    VALUES (?, 'exact', ?, 115, 'user')
                    ON CONFLICT(pattern, match_type, source) DO UPDATE SET category_id=excluded.category_id, priority=115
                    """,
                    (mk, cid),
                )
                conn.execute(
                    "UPDATE transactions SET user_category_id=?, category_source='user' WHERE merchant_key=? AND tx_type='Withdrawal'",
                    (cid, mk),
                )

    return {"ok": True, "id": item_id, "decision": body.decision}


@app.get("/api/review/{item_id}/edit-options")
def api_review_edit_options(item_id: int):
    res = get_review_group_edit_options(item_id)
    if "error" in res:
        raise HTTPException(status_code=404, detail=res["error"])
    return res


class ReviewGroupEditReq(BaseModel):
    expense_journal_id: int
    deposit_ids: list[int]


@app.post("/api/review/{item_id}/edit-confirm")
def api_review_edit_confirm(item_id: int, body: ReviewGroupEditReq):
    snapshot_pre_action(f"Before editing group purchase review #{item_id}")
    try:
        return update_and_confirm_review_group(item_id, body.expense_journal_id, body.deposit_ids)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ---------- LLM Reports, Streaming Prompt Box, Action Proposals & Paperless ----------

@app.get("/api/reports")
def api_reports():
    with db_session() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, report_type, period_key, title, summary, body_md, model, created_at FROM reports ORDER BY id DESC LIMIT 20"
            )
        ]
    return {"reports": rows}


class ReportRequest(BaseModel):
    report_type: str = "monthly"
    period_key: str | None = None


@app.post("/api/reports/generate")
def api_reports_generate(body: ReportRequest):
    try:
        return generate_report(report_type=body.report_type, period_key=body.period_key)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Report generation failed: {type(e).__name__}: {e}")


@app.get("/api/ai/prompts")
def api_ai_prompts():
    return {"prompts": get_suggested_prompts()}


@app.get("/api/ai/sessions")
def api_ai_sessions():
    """List past chat sessions (with live is_running status for currently generating chats)."""
    running = get_running_session_jobs()
    with db_session() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT session_id,
                       MIN(CASE WHEN role='user' THEN content END) AS title,
                       COUNT(*) AS message_count,
                       MAX(created_at) AS last_at
                FROM chat_messages
                GROUP BY session_id
                ORDER BY MAX(id) DESC
                LIMIT 30
                """
            )
        ]
    for r in rows:
        rj = running.get(r["session_id"])
        r["is_running"] = bool(rj)
        r["status_text"] = rj["status_text"] if rj else None
    return {"sessions": rows}


@app.get("/api/ai/history")
def api_ai_history(session_id: str = Query("default")):
    with db_session() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, role, content, tools_json, actions_json, created_at FROM chat_messages WHERE session_id=? ORDER BY id ASC LIMIT 60",
                (session_id,),
            )
        ]
        all_action_ids = set()
        for r in rows:
            for aid in json.loads(r.get("actions_json") or "[]"):
                all_action_ids.add(int(aid))
        actions_map = {}
        if all_action_ids:
            ph = ",".join("?" for _ in all_action_ids)
            for ar in conn.execute(f"SELECT * FROM ai_actions WHERE id IN ({ph})", tuple(all_action_ids)):
                ad = dict(ar)
                actions_map[ad["id"]] = {
                    "action_id": ad["id"],
                    "action_type": ad["action_type"],
                    "status": ad["status"],
                    "title": ad["title"],
                    "summary": ad["summary"],
                    "preview": json.loads(ad["preview_json"]),
                }

    for r in rows:
        r["tools_used"] = json.loads(r.pop("tools_json", "[]"))
        aids = json.loads(r.pop("actions_json", "[]"))
        r["actions"] = [actions_map[int(i)] for i in aids if int(i) in actions_map]
    return {"messages": rows}


class AskRequest(BaseModel):
    question: str
    session_id: str = "default"


@app.post("/api/ai/ask")
def api_ai_ask(body: AskRequest):
    q = body.question.strip()
    if not q:
        raise HTTPException(status_code=400, detail="Empty question")
    try:
        return ask_financial_assistant(q, session_id=body.session_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"LLM query failed: {type(e).__name__}: {e}")


@app.get("/api/ai/job")
def api_ai_active_job(session_id: str = Query("default")):
    """Return active background AI job for this session (enables seamless resume after phone lock/tab switch)."""
    return {"job": get_active_session_job(session_id)}


@app.get("/api/ai/job/{job_id}/status")
def api_ai_job_status(job_id: str):
    """Lightweight status check for PWA completion notifications."""
    st = get_job_status(job_id)
    if not st:
        return {"job": None}
    return {"job": st}


@app.get("/api/ai/job/{job_id}/stream")
def api_ai_job_stream(job_id: str):
    """Attach/re-attach to a running or recently finished server-side AI job stream."""
    return StreamingResponse(
        stream_ai_job(job_id, from_index=0),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/ai/ask/stream")
def api_ai_ask_stream(body: AskRequest):
    q = body.question.strip()
    if not q:
        raise HTTPException(status_code=400, detail="Empty question")
    return StreamingResponse(
        stream_financial_assistant(q, session_id=body.session_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/ai/actions/{action_id}/apply")
def api_ai_action_apply(action_id: int):
    try:
        return apply_ai_action(action_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/ai/actions/{action_id}/cancel")
def api_ai_action_cancel(action_id: int):
    return cancel_ai_action(action_id)


@app.delete("/api/ai/history")
def api_ai_clear(session_id: str = Query("default")):
    with db_session() as conn:
        conn.execute("DELETE FROM chat_messages WHERE session_id=?", (session_id,))
    return {"ok": True}


@app.get("/api/paperless/search")
def api_paperless_search(q: str = Query(..., min_length=2), limit: int = Query(6, ge=1, le=10)):
    """On-demand read-only Paperless document lookup (returns direct links; no background sync)."""
    return search_paperless_on_demand(q, limit=limit)


# ---------- Runtime Settings (MCP ON/OFF & Read-Only Toggle) & Rolling Backups ----------

class SettingsPatch(BaseModel):
    mcp_enabled: bool | None = None
    mcp_allow_writes: bool | None = None


@app.get("/api/settings")
def api_get_settings():
    cfg = get_app_settings()
    return {**cfg, "mcp_port": MCP_PORT}


@app.patch("/api/settings")
def api_patch_settings(body: SettingsPatch):
    if body.mcp_enabled is not None:
        set_app_setting("mcp_enabled", "1" if body.mcp_enabled else "0")
    if body.mcp_allow_writes is not None:
        set_app_setting("mcp_allow_writes", "1" if body.mcp_allow_writes else "0")
    cfg = get_app_settings()
    return {"ok": True, **cfg, "mcp_port": MCP_PORT}


@app.get("/api/backups")
def api_backups_list():
    maybe_run_scheduled_backups()
    return {"backups": list_backups()}


@app.post("/api/backups/{slot}/restore")
def api_backups_restore(slot: str):
    try:
        res = restore_backup(slot)
        init_db()
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Restore failed: {type(e).__name__}: {e}")

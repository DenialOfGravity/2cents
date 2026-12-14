import math
from collections import defaultdict
from datetime import datetime
from .db import db_session
from .config import EMPLOYER_PATTERNS, EMPLOYER_LABEL, LABEL_OVERRIDES


def _complete_months(all_months: list[str], txs: list[dict]) -> list[str]:
    """Return complete months for fair averages: exclude current in-progress month and any partial opening month."""
    now_ym = datetime.now().strftime("%Y-%m")
    partial_first = None
    if len(all_months) > 1:
        first_m = all_months[0]
        first_dates = [
            t["date"] for t in txs
            if t["month"] == first_m and t["tx_type"] in ("Withdrawal", "Deposit") and t.get("date")
        ]
        if first_dates:
            earliest_day = int(min(first_dates)[8:10])
            if earliest_day > 5:
                partial_first = first_m
    return [m for m in all_months if m != now_ym and m != partial_first]


def _is_employer_deposit(t: dict) -> bool:
    mk = (t.get("merchant_key") or "").lower()
    cp = (t.get("counterparty") or "").lower()
    if EMPLOYER_PATTERNS:
        return any(p in mk or p in cp for p in EMPLOYER_PATTERNS)
    # Generic fallback for users without explicit employer_patterns: recurring fixed deposit or large payroll-like deposit
    return bool(t.get("is_fixed")) or any(k in mk or k in cp for k in ("payroll", "salary", "wages", "salaire"))


def _load_effective_transactions(conn, mode: str = "aligned", net_mode: bool = True):
    """
    Load active transactions with effective category, effective month, effective fixed flag,
    and confirmed reimbursement adjustments applied if net_mode=True.
    """
    # Confirmed reimbursement maps
    reimb_by_expense: dict[int, float] = defaultdict(float)
    reimb_deposit_ids: set[int] = set()
    if net_mode:
        for r in conn.execute(
            """
            SELECT rg.expense_journal_id, rl.deposit_journal_id, rl.amount
            FROM reimbursement_groups rg
            JOIN reimbursement_links rl ON rl.group_id = rg.id
            WHERE rg.status = 'confirmed'
            """
        ):
            reimb_by_expense[int(r["expense_journal_id"])] += float(r["amount"])
            reimb_deposit_ids.add(int(r["deposit_journal_id"]))

    rows = conn.execute(
        """
        SELECT
            t.firefly_journal_id AS id,
            t.date,
            t.calendar_month,
            COALESCE(t.user_effective_month, t.auto_effective_month) AS aligned_month,
            t.month_shift_reason,
            t.tx_type,
            t.amount,
            t.signed_amount,
            t.source_account_id,
            t.source_account_name,
            t.dest_account_id,
            t.dest_account_name,
            t.counterparty,
            t.merchant_key,
            t.description,
            COALESCE(t.user_is_fixed, t.auto_is_fixed) AS is_fixed,
            t.fixed_series_key,
            t.user_excluded,
            t.user_notes,
            t.paperless_doc_id,
            t.paperless_doc_title,
            COALESCE(t.user_category_id, t.auto_category_id) AS category_id,
            c.slug AS cat_slug,
            c.name AS cat_name,
            c.kind AS cat_kind,
            c.color AS cat_color
        FROM transactions t
        LEFT JOIN categories c ON c.id = COALESCE(t.user_category_id, t.auto_category_id)
        WHERE t.user_excluded = 0
        ORDER BY t.date ASC, t.firefly_journal_id ASC
        """
    ).fetchall()

    out = []
    for r in rows:
        d = dict(r)
        jid = d["id"]
        d["month"] = d["aligned_month"] if mode == "aligned" else d["calendar_month"]
        d["reimbursed_amount"] = 0.0
        d["is_reimbursement_deposit"] = False
        d["net_amount"] = float(d["amount"])

        if net_mode and d["tx_type"] == "Deposit" and jid in reimb_deposit_ids:
            d["is_reimbursement_deposit"] = True
            d["net_amount"] = 0.0
        elif net_mode and d["tx_type"] == "Withdrawal" and jid in reimb_by_expense:
            reimb = min(float(d["amount"]), reimb_by_expense[jid])
            d["reimbursed_amount"] = round(reimb, 2)
            d["net_amount"] = round(max(0.0, float(d["amount"]) - reimb), 2)

        out.append(d)
    return out


def get_overview(mode: str = "aligned", net_mode: bool = True, selected_month: str | None = None) -> dict:
    with db_session() as conn:
        accounts = [
            dict(r)
            for r in conn.execute(
                """
                SELECT firefly_id, name, account_type, currency, current_balance, active
                FROM accounts
                WHERE active = 1 AND (ABS(current_balance) > 0.005 OR name NOT LIKE 'Cash%')
                ORDER BY current_balance DESC
                """
            )
        ]
        pending_reviews = conn.execute(
            "SELECT COUNT(*) FROM review_items WHERE status = 'pending'"
        ).fetchone()[0]
        last_sync_row = conn.execute(
            "SELECT value FROM sync_state WHERE key = 'last_sync'"
        ).fetchone()
        last_sync = last_sync_row["value"] if last_sync_row else None

        txs = _load_effective_transactions(conn, mode=mode, net_mode=net_mode)

    total_balance = round(sum(a["current_balance"] for a in accounts), 2)
    savings_balance = round(
        sum(a["current_balance"] for a in accounts if "saving" in a["name"].lower()), 2
    )
    checking_balance = round(total_balance - savings_balance, 2)

    # Monthly aggregates
    monthly: dict[str, dict] = defaultdict(
        lambda: {
            "month": "",
            "income": 0.0,
            "fixed_spend": 0.0,
            "variable_spend": 0.0,
            "total_spend": 0.0,
            "net_saved": 0.0,
            "savings_rate": 0.0,
            "reimbursed": 0.0,
            "shifted_count": 0,
            "tx_count": 0,
        }
    )

    # Daily/Monthly net worth timeline (based on raw calendar_month signed_amount + opening balance)
    net_worth_by_month: dict[str, float] = defaultdict(float)
    for t in txs:
        cm = t["calendar_month"]
        if t["tx_type"] in ("Withdrawal", "Deposit", "Opening balance"):
            net_worth_by_month[cm] += float(t["signed_amount"])

        if t["tx_type"] in ("Transfer", "Opening balance"):
            continue

        m = t["month"]
        b = monthly[m]
        b["month"] = m
        b["tx_count"] += 1
        if t["month_shift_reason"] and mode == "aligned":
            b["shifted_count"] += 1

        if t["tx_type"] == "Deposit":
            if not t["is_reimbursement_deposit"]:
                b["income"] += t["net_amount"]
        elif t["tx_type"] == "Withdrawal":
            amt = t["net_amount"]
            b["total_spend"] += amt
            b["reimbursed"] += t["reimbursed_amount"]
            if t["is_fixed"]:
                b["fixed_spend"] += amt
            else:
                b["variable_spend"] += amt

    months_sorted = sorted(monthly.keys())
    monthly_list = []
    for m in months_sorted:
        b = monthly[m]
        b["income"] = round(b["income"], 2)
        b["fixed_spend"] = round(b["fixed_spend"], 2)
        b["variable_spend"] = round(b["variable_spend"], 2)
        b["total_spend"] = round(b["total_spend"], 2)
        b["reimbursed"] = round(b["reimbursed"], 2)
        b["net_saved"] = round(b["income"] - b["total_spend"], 2)
        b["savings_rate"] = round((b["net_saved"] / b["income"] * 100.0), 1) if b["income"] > 0 else 0.0
        monthly_list.append(b)

    # Cumulative balance timeline
    nw_months = sorted(net_worth_by_month.keys())
    running = 0.0
    balance_history = []
    for m in nw_months:
        running += net_worth_by_month[m]
        balance_history.append({"month": m, "balance": round(running, 2)})

    # Choose active month (default latest month that has transactions)
    active_month = selected_month if selected_month in monthly else (months_sorted[-1] if months_sorted else datetime.now().strftime("%Y-%m"))
    current_stats = monthly.get(active_month, {
        "month": active_month, "income": 0, "fixed_spend": 0, "variable_spend": 0,
        "total_spend": 0, "net_saved": 0, "savings_rate": 0, "reimbursed": 0, "shifted_count": 0, "tx_count": 0
    })

    # Previous month delta
    prev_stats = None
    if active_month in months_sorted:
        idx = months_sorted.index(active_month)
        if idx > 0:
            prev_stats = monthly[months_sorted[idx - 1]]

    # Category breakdown for active_month
    cat_breakdown: dict[str, dict] = {}
    for t in txs:
        if t["month"] != active_month or t["tx_type"] != "Withdrawal" or t["net_amount"] <= 0:
            continue
        slug = t["cat_slug"] or "other"
        if slug not in cat_breakdown:
            cat_breakdown[slug] = {
                "slug": slug,
                "name": t["cat_name"] or "Uncategorized",
                "color": t["cat_color"] or "#746A60",
                "amount": 0.0,
                "fixed_amount": 0.0,
                "tx_count": 0,
            }
        cat_breakdown[slug]["amount"] += t["net_amount"]
        if t["is_fixed"]:
            cat_breakdown[slug]["fixed_amount"] += t["net_amount"]
        cat_breakdown[slug]["tx_count"] += 1

    cat_list = sorted(
        [
            {**v, "amount": round(v["amount"], 2), "fixed_amount": round(v["fixed_amount"], 2)}
            for v in cat_breakdown.values()
        ],
        key=lambda x: x["amount"],
        reverse=True,
    )

    # Recent transactions (latest 15 overall)
    recent_txs = sorted(
        [t for t in txs if t["tx_type"] != "Opening balance"],
        key=lambda x: (x["date"], x["id"]),
        reverse=True,
    )[:15]

    return {
        "accounts": accounts,
        "total_balance": total_balance,
        "checking_balance": checking_balance,
        "savings_balance": savings_balance,
        "active_month": active_month,
        "available_months": list(reversed(months_sorted)),
        "current_month": current_stats,
        "prev_month": prev_stats,
        "monthly_series": monthly_list[-18:],
        "balance_history": balance_history[-24:],
        "category_breakdown": cat_list,
        "recent_transactions": recent_txs,
        "pending_reviews": pending_reviews,
        "last_sync": last_sync,
        "mode": mode,
        "net_mode": net_mode,
    }


def get_category_trends(
    category_slug: str | None = None,
    months_window: int = 12,
    mode: str = "aligned",
    net_mode: bool = True,
) -> dict:
    with db_session() as conn:
        cats = [
            dict(r)
            for r in conn.execute(
                "SELECT id, slug, name, kind, color, default_fixed FROM categories WHERE kind='expense' ORDER BY sort_order"
            )
        ]
        txs = _load_effective_transactions(conn, mode=mode, net_mode=net_mode)

    all_months = sorted({t["month"] for t in txs if t["tx_type"] in ("Withdrawal", "Deposit")})
    window_months = all_months[-months_window:] if months_window > 0 else all_months
    window_set = set(window_months)

    # Complete months for fair averages (exclude current partial month and any partial opening month)
    complete_set = set(_complete_months(all_months, txs))
    complete_months = [m for m in window_months if m in complete_set]
    if not complete_months:
        complete_months = window_months

    cat_monthly: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    cat_counts: dict[str, int] = defaultdict(int)
    cat_fixed_total: dict[str, float] = defaultdict(float)
    cat_merchants: dict[str, dict[str, dict]] = defaultdict(lambda: defaultdict(lambda: {"name": "", "total": 0.0, "count": 0}))

    for t in txs:
        if t["tx_type"] != "Withdrawal" or t["month"] not in window_set:
            continue
        slug = t["cat_slug"] or "other"
        amt = t["net_amount"]
        cat_monthly[slug][t["month"]] += amt
        cat_counts[slug] += 1
        if t["is_fixed"]:
            cat_fixed_total[slug] += amt
        mk = t["merchant_key"] or t["counterparty"].lower()
        cm = cat_merchants[slug][mk]
        if not cm["name"]:
            cm["name"] = t["counterparty"]
        cm["total"] += amt
        cm["count"] += 1

    summaries = []
    for c in cats:
        slug = c["slug"]
        series = [{"month": m, "amount": round(cat_monthly[slug].get(m, 0.0), 2)} for m in window_months]
        comp_vals = [cat_monthly[slug].get(m, 0.0) for m in complete_months]
        avg_m = sum(comp_vals) / len(comp_vals) if comp_vals else 0.0
        total_w = sum(s["amount"] for s in series)

        # Last 3 complete months vs prior 3 complete months trend
        recent3 = comp_vals[-3:] if len(comp_vals) >= 3 else comp_vals
        prior3 = comp_vals[-6:-3] if len(comp_vals) >= 6 else []
        avg_recent3 = sum(recent3) / len(recent3) if recent3 else 0.0
        avg_prior3 = sum(prior3) / len(prior3) if prior3 else 0.0
        delta_pct = round(((avg_recent3 - avg_prior3) / avg_prior3) * 100.0, 1) if avg_prior3 > 5.0 else None

        top_merch = sorted(
            [
                {"name": v["name"], "total": round(v["total"], 2), "count": v["count"]}
                for v in cat_merchants[slug].values()
            ],
            key=lambda x: x["total"],
            reverse=True,
        )[:8]

        summaries.append(
            {
                "id": c["id"],
                "slug": slug,
                "name": c["name"],
                "color": c["color"],
                "total": round(total_w, 2),
                "avg_monthly": round(avg_m, 2),
                "recent3_avg": round(avg_recent3, 2),
                "prior3_avg": round(avg_prior3, 2),
                "delta_pct": delta_pct,
                "fixed_share": round((cat_fixed_total[slug] / total_w * 100.0), 1) if total_w > 0 else 0.0,
                "tx_count": cat_counts[slug],
                "series": series,
                "top_merchants": top_merch,
            }
        )

    summaries.sort(key=lambda x: x["total"], reverse=True)
    selected = None
    if category_slug:
        selected = next((s for s in summaries if s["slug"] == category_slug), None)
    if not selected and summaries:
        selected = summaries[0]

    return {
        "months": window_months,
        "complete_months_count": len(complete_months),
        "categories": summaries,
        "selected": selected,
    }


def _clean_fixed_label(counterparty: str, cat_name: str) -> str:
    low = counterparty.lower()
    for pat, lbl in LABEL_OVERRIDES.items():
        if pat in low:
            return lbl
    if "student loan" in low:
        return "Student Loan"
    return counterparty[:26]


def get_monthly_sankey(month: str, mode: str = "aligned", net_mode: bool = True) -> dict:
    """
    Build a 3-column Sankey diagram for a single month:
      Col 0: Income sources (Salary, Other Income, or Savings Drawdown if spend > income)
      Col 1: Budget Pool (Fixed Costs, Variable Spending, Savings)
      Col 2: Individual Fixed Items + Variable Categories + Net Savings
    """
    with db_session() as conn:
        txs = _load_effective_transactions(conn, mode=mode, net_mode=net_mode)

    month_txs = [t for t in txs if t["month"] == month and t["tx_type"] in ("Withdrawal", "Deposit")]

    salary = 0.0
    other_income = 0.0
    fixed_items: dict[str, dict] = {}
    var_cats: dict[str, dict] = {}

    for t in month_txs:
        if t["tx_type"] == "Deposit":
            if t["is_reimbursement_deposit"]:
                continue
            if _is_employer_deposit(t):
                salary += t["net_amount"]
            else:
                other_income += t["net_amount"]
        elif t["tx_type"] == "Withdrawal":
            amt = t["net_amount"]
            if amt <= 0:
                continue
            if t["is_fixed"]:
                lbl = _clean_fixed_label(t["counterparty"], t["cat_name"] or "Fixed")
                if lbl not in fixed_items:
                    fixed_items[lbl] = {
                        "name": lbl,
                        "amount": 0.0,
                        "color": t["cat_color"] or "#6E78A8",
                        "merchant_key": t["merchant_key"],
                        "slug": t["cat_slug"] or "other",
                    }
                fixed_items[lbl]["amount"] += amt
            else:
                slug = t["cat_slug"] or "other"
                if slug not in var_cats:
                    var_cats[slug] = {
                        "name": t["cat_name"] or "Other",
                        "slug": slug,
                        "amount": 0.0,
                        "color": t["cat_color"] or "#746A60",
                    }
                var_cats[slug]["amount"] += amt

    salary = round(salary, 2)
    other_income = round(other_income, 2)
    total_income = round(salary + other_income, 2)
    total_fixed = round(sum(v["amount"] for v in fixed_items.values()), 2)
    total_var = round(sum(v["amount"] for v in var_cats.values()), 2)
    total_spend = round(total_fixed + total_var, 2)
    net_saved = round(max(0.0, total_income - total_spend), 2)
    drawdown = round(max(0.0, total_spend - total_income), 2)

    return _assemble_sankey_graph(
        title=f"Cashflow · {month}",
        subtitle="Payday & fixed-bill aligned · net of confirmed reimbursements" if mode == "aligned" and net_mode else f"{mode} · {'net' if net_mode else 'gross'}",
        salary=salary,
        other_income=other_income,
        drawdown=drawdown,
        fixed_items=list(fixed_items.values()),
        var_cats=list(var_cats.values()),
        net_saved=net_saved,
    )


def get_average_sankey(window_months: int = 6, mode: str = "aligned", net_mode: bool = True) -> dict:
    """
    Build an Average Monthly Sankey diagram:
      - Separates stable fixed recurring bills (those that don't change or vary only slightly)
        with their mean + ±std dev
      - Shows monthly averages for variable categories + average monthly savings
    """
    with db_session() as conn:
        txs = _load_effective_transactions(conn, mode=mode, net_mode=net_mode)

    all_months = sorted({t["month"] for t in txs if t["tx_type"] in ("Withdrawal", "Deposit")})
    complete = _complete_months(all_months, txs)
    if window_months > 0 and len(complete) > window_months:
        target_months = complete[-window_months:]
    else:
        target_months = complete or all_months

    n_months = max(1, len(target_months))
    target_set = set(target_months)

    salary_total = 0.0
    other_income_total = 0.0
    # Track per-month values for fixed items to compute variance
    fixed_by_month: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    fixed_colors: dict[str, str] = {}
    fixed_mkeys: dict[str, str] = {}
    fixed_slugs: dict[str, str] = {}
    var_by_cat: dict[str, dict] = {}

    for t in txs:
        if t["month"] not in target_set or t["tx_type"] not in ("Withdrawal", "Deposit"):
            continue
        if t["tx_type"] == "Deposit":
            if t["is_reimbursement_deposit"]:
                continue
            if _is_employer_deposit(t):
                salary_total += t["net_amount"]
            else:
                other_income_total += t["net_amount"]
        elif t["tx_type"] == "Withdrawal":
            amt = t["net_amount"]
            if amt <= 0:
                continue
            if t["is_fixed"]:
                lbl = _clean_fixed_label(t["counterparty"], t["cat_name"] or "Fixed")
                fixed_by_month[lbl][t["month"]] += amt
                fixed_colors[lbl] = t["cat_color"] or "#6E78A8"
                fixed_mkeys[lbl] = t["merchant_key"]
                fixed_slugs[lbl] = t["cat_slug"] or "other"
            else:
                slug = t["cat_slug"] or "other"
                if slug not in var_by_cat:
                    var_by_cat[slug] = {"name": t["cat_name"] or "Other", "slug": slug, "total": 0.0, "color": t["cat_color"] or "#746A60"}
                var_by_cat[slug]["total"] += amt

    avg_salary = round(salary_total / n_months, 2)
    avg_other = round(other_income_total / n_months, 2)

    fixed_items = []
    for lbl, mdict in fixed_by_month.items():
        vals = [mdict.get(m, 0.0) for m in target_months]
        nonzero = [v for v in vals if v > 0]
        avg_v = sum(vals) / n_months
        if avg_v < 2.0:
            continue
        if len(nonzero) >= 2:
            nz_mean = sum(nonzero) / len(nonzero)
            std_v = math.sqrt(sum((v - nz_mean) ** 2 for v in nonzero) / len(nonzero))
        else:
            std_v = 0.0
        stability = "fixed" if std_v < 2.0 else f"±€{std_v:.0f}"
        fixed_items.append(
            {
                "name": lbl,
                "amount": round(avg_v, 2),
                "color": fixed_colors[lbl],
                "meta": stability,
                "merchant_key": fixed_mkeys.get(lbl, ""),
                "slug": fixed_slugs.get(lbl, "other"),
            }
        )

    var_cats = [
        {
            "name": v["name"],
            "slug": v["slug"],
            "amount": round(v["total"] / n_months, 2),
            "color": v["color"],
            "meta": "avg/mo",
        }
        for v in var_by_cat.values()
        if v["total"] / n_months >= 3.0
    ]

    total_income = round(avg_salary + avg_other, 2)
    total_spend = round(sum(x["amount"] for x in fixed_items) + sum(x["amount"] for x in var_cats), 2)
    net_saved = round(max(0.0, total_income - total_spend), 2)
    drawdown = round(max(0.0, total_spend - total_income), 2)

    span_label = f"{target_months[0]} → {target_months[-1]} ({n_months} complete months)" if target_months else ""
    return _assemble_sankey_graph(
        title=f"Average Monthly Cashflow ({n_months}M)",
        subtitle=f"{span_label} · stable fixed bills separated from variable averages",
        salary=avg_salary,
        other_income=avg_other,
        drawdown=drawdown,
        fixed_items=fixed_items,
        var_cats=var_cats,
        net_saved=net_saved,
    )


def _assemble_sankey_graph(
    title: str,
    subtitle: str,
    salary: float,
    other_income: float,
    drawdown: float,
    fixed_items: list[dict],
    var_cats: list[dict],
    net_saved: float,
) -> dict:
    nodes = []
    links = []

    # Col 0: Sources
    if salary > 0:
        nodes.append({"id": "src_salary", "label": EMPLOYER_LABEL, "col": 0, "value": salary, "color": "#5B9A77"})
    if other_income > 0:
        nodes.append({"id": "src_other", "label": "Other Income", "col": 0, "value": other_income, "color": "#76AD8D"})
    if drawdown > 0:
        nodes.append({"id": "src_drawdown", "label": "From Savings", "col": 0, "value": drawdown, "color": "#C98A32"})

    total_in = round(salary + other_income + drawdown, 2)
    if total_in <= 0:
        return {"title": title, "subtitle": subtitle, "nodes": [], "links": [], "summary": {}}

    # Col 1: Central Hub
    nodes.append({"id": "hub_budget", "label": "Monthly Budget", "col": 1, "value": total_in, "color": "#B67300"})
    if salary > 0:
        links.append({"source": "src_salary", "target": "hub_budget", "value": salary, "color": "#5B9A77"})
    if other_income > 0:
        links.append({"source": "src_other", "target": "hub_budget", "value": other_income, "color": "#76AD8D"})
    if drawdown > 0:
        links.append({"source": "src_drawdown", "target": "hub_budget", "value": drawdown, "color": "#C98A32"})

    # Sort & cap small tail into "Other Fixed" / "Other Variable" so Sankey stays crisp on mobile
    fixed_sorted = sorted(fixed_items, key=lambda x: x["amount"], reverse=True)
    if len(fixed_sorted) > 7:
        top_f = fixed_sorted[:6]
        tail_f = round(sum(x["amount"] for x in fixed_sorted[6:]), 2)
        top_f.append({"name": "Other Fixed", "amount": tail_f, "color": "#8790BC", "meta": "fixed"})
        fixed_sorted = top_f

    var_sorted = sorted(var_cats, key=lambda x: x["amount"], reverse=True)
    if len(var_sorted) > 8:
        top_v = var_sorted[:7]
        tail_v = round(sum(x["amount"] for x in var_sorted[7:]), 2)
        top_v.append({"name": "Other Variable", "amount": tail_v, "color": "#746A60", "meta": "avg/mo"})
        var_sorted = top_v

    total_fixed = round(sum(x["amount"] for x in fixed_sorted), 2)
    total_var = round(sum(x["amount"] for x in var_sorted), 2)

    # Col 2: Allocation Groups
    if total_fixed > 0:
        nodes.append({"id": "grp_fixed", "label": "Fixed Costs", "col": 2, "value": total_fixed, "color": "#6E78A8"})
        links.append({"source": "hub_budget", "target": "grp_fixed", "value": total_fixed, "color": "#6E78A8"})
    if total_var > 0:
        nodes.append({"id": "grp_var", "label": "Variable Spend", "col": 2, "value": total_var, "color": "#C77844"})
        links.append({"source": "hub_budget", "target": "grp_var", "value": total_var, "color": "#C77844"})
    if net_saved > 0:
        nodes.append({"id": "grp_saved", "label": "Net Savings", "col": 2, "value": net_saved, "color": "#5B9A77"})
        links.append({"source": "hub_budget", "target": "grp_saved", "value": net_saved, "color": "#5B9A77"})

    # Col 3: Leaf Breakdown
    for i, f in enumerate(fixed_sorted):
        if f["amount"] <= 0:
            continue
        nid = f"fix_{i}"
        nodes.append({
            "id": nid,
            "label": f["name"],
            "meta": f.get("meta", "fixed"),
            "col": 3,
            "value": round(f["amount"], 2),
            "color": f["color"],
            "group": "fixed",
            "merchant_key": f.get("merchant_key", ""),
            "slug": f.get("slug", ""),
            "expandable": False,
        })
        links.append({"source": "grp_fixed", "target": nid, "value": round(f["amount"], 2), "color": f["color"]})

    for i, v in enumerate(var_sorted):
        if v["amount"] <= 0:
            continue
        nid = f"var_{i}"
        nodes.append({
            "id": nid,
            "label": v["name"],
            "meta": v.get("meta", ""),
            "col": 3,
            "value": round(v["amount"], 2),
            "color": v["color"],
            "group": "variable",
            "slug": v.get("slug", ""),
            "expandable": bool(v.get("slug")),
        })
        links.append({"source": "grp_var", "target": nid, "value": round(v["amount"], 2), "color": v["color"]})

    if net_saved > 0:
        nodes.append({
            "id": "leaf_saved",
            "label": "Saved / Unspent",
            "meta": f"{round(net_saved / total_in * 100, 1)}%",
            "col": 3,
            "value": net_saved,
            "color": "#5B9A77",
            "group": "savings",
        })
        links.append({"source": "grp_saved", "target": "leaf_saved", "value": net_saved, "color": "#5B9A77"})

    return {
        "title": title,
        "subtitle": subtitle,
        "nodes": nodes,
        "links": links,
        "summary": {
            "total_income": round(salary + other_income, 2),
            "total_fixed": total_fixed,
            "total_variable": total_var,
            "net_saved": net_saved,
            "drawdown": drawdown,
            "fixed_pct": round(total_fixed / total_in * 100, 1) if total_in else 0,
            "variable_pct": round(total_var / total_in * 100, 1) if total_in else 0,
            "savings_pct": round(net_saved / total_in * 100, 1) if total_in else 0,
        },
    }


def get_sankey_branch_items(
    slug: str | None = None,
    group: str | None = None,
    kind: str = "monthly",
    month: str | None = None,
    window_months: int = 6,
    mode: str = "aligned",
    net_mode: bool = True,
) -> dict:
    """
    Expand a Sankey branch into individual merchants/items sorted by cost descending.
    Clicking an individual item navigates directly to its transactions.
    """
    with db_session() as conn:
        txs = _load_effective_transactions(conn, mode=mode, net_mode=net_mode)

    now_ym = datetime.now().strftime("%Y-%m")
    all_months = sorted({t["month"] for t in txs if t["tx_type"] in ("Withdrawal", "Deposit")})
    if kind == "average":
        complete = _complete_months(all_months, txs)
        target_months = complete[-window_months:] if (window_months > 0 and len(complete) > window_months) else (complete or all_months)
        divisor = max(1, len(target_months))
    else:
        target_months = [month or (all_months[-1] if all_months else now_ym)]
        divisor = 1

    target_set = set(target_months)
    by_item: dict[str, dict] = {}
    color = "#B67300"

    for t in txs:
        if t["tx_type"] != "Withdrawal" or t["month"] not in target_set or t["net_amount"] <= 0:
            continue
        if group == "fixed" and not t["is_fixed"]:
            continue
        if group == "variable" and t["is_fixed"]:
            continue
        if slug and (t["cat_slug"] or "other") != slug:
            continue
        color = t["cat_color"] or color
        mk = t["merchant_key"] or (t["counterparty"] or "unknown").lower()
        if mk not in by_item:
            by_item[mk] = {
                "merchant_key": mk,
                "label": t["counterparty"][:32] or mk,
                "slug": t["cat_slug"] or "other",
                "color": t["cat_color"] or "#746A60",
                "total": 0.0,
                "tx_count": 0,
                "sample_id": t["id"],
            }
        by_item[mk]["total"] += t["net_amount"]
        by_item[mk]["tx_count"] += 1

    items = sorted(
        [
            {
                **v,
                "value": round(v["total"] / divisor, 2),
                "total": round(v["total"], 2),
            }
            for v in by_item.values()
            if v["total"] / divisor >= 0.5
        ],
        key=lambda x: x["value"],
        reverse=True,
    )

    return {
        "slug": slug,
        "group": group,
        "kind": kind,
        "month": month if kind == "monthly" else None,
        "divisor": divisor,
        "color": color,
        "items": items[:18],
    }


def compare_months(month_a: str, month_b: str, mode: str = "aligned", net_mode: bool = True) -> dict:
    """
    Fast side-by-side comparison of two months (month_a vs month_b) including totals,
    category deltas, and top 3 merchants for each changed category — replaces 10+ search calls.
    """
    with db_session() as conn:
        txs = _load_effective_transactions(conn, mode=mode, net_mode=net_mode)

    def _summarize(ym: str) -> dict:
        inc = fix = var = 0.0
        cats: dict[str, dict] = {}
        for t in txs:
            if t["month"] != ym:
                continue
            if t["tx_type"] == "Deposit" and not t["is_reimbursement_deposit"]:
                inc += t["net_amount"]
            elif t["tx_type"] == "Withdrawal" and t["net_amount"] > 0:
                amt = t["net_amount"]
                if t["is_fixed"]:
                    fix += amt
                else:
                    var += amt
                slug = t["cat_slug"] or "other"
                cname = t["cat_name"] or "Uncategorized"
                if slug not in cats:
                    cats[slug] = {"name": cname, "total": 0.0, "merchants": defaultdict(float)}
                cats[slug]["total"] += amt
                cats[slug]["merchants"][t["counterparty"] or t["merchant_key"] or "Unknown"] += amt
        tot = fix + var
        saved = inc - tot
        return {
            "month": ym,
            "income": round(inc, 2),
            "fixed": round(fix, 2),
            "variable": round(var, 2),
            "total_spend": round(tot, 2),
            "net_saved": round(saved, 2),
            "savings_rate": round((saved / inc) * 100, 1) if inc > 0 else 0.0,
            "categories": cats,
        }

    sa = _summarize(month_a)
    sb = _summarize(month_b)
    all_slugs = set(sa["categories"]) | set(sb["categories"])
    deltas = []
    for slug in all_slugs:
        ca = sa["categories"].get(slug)
        cb = sb["categories"].get(slug)
        va = round(ca["total"], 2) if ca else 0.0
        vb = round(cb["total"], 2) if cb else 0.0
        diff = round(va - vb, 2)
        name = (ca or cb)["name"]
        top_a = sorted((ca["merchants"].items() if ca else []), key=lambda x: x[1], reverse=True)[:3]
        top_b = sorted((cb["merchants"].items() if cb else []), key=lambda x: x[1], reverse=True)[:3]
        deltas.append({
            "slug": slug,
            "name": name,
            "month_a": va,
            "month_b": vb,
            "delta": diff,
            "top_a": [{"name": k, "eur": round(v, 2)} for k, v in top_a],
            "top_b": [{"name": k, "eur": round(v, 2)} for k, v in top_b],
        })
    deltas.sort(key=lambda x: abs(x["delta"]), reverse=True)
    sa.pop("categories", None)
    sb.pop("categories", None)
    return {
        "month_a": sa,
        "month_b": sb,
        "delta_income": round(sa["income"] - sb["income"], 2),
        "delta_spend": round(sa["total_spend"] - sb["total_spend"], 2),
        "delta_saved": round(sa["net_saved"] - sb["net_saved"], 2),
        "category_deltas": deltas[:12],
    }

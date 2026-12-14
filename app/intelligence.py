import json
import math
import re
from collections import defaultdict
from datetime import datetime, timedelta
from .db import db_session
from .config import EMPLOYER_PATTERNS, NON_PERSONAL_PATTERNS

_CORPORATE_REJECT_PATTERNS = tuple(
    [
        "revolut", "opening balance", "paypal", "stripe", "ticketmaster",
        "amazon", "amzn", "uber", "deliveroo", "takeaway", "doordash",
        "apple", "google", "booking", "airbnb", "ryanair", "easyjet", "lufthansa",
        "lidl", "aldi", "ikea", "decathlon", "mediamarkt", "uniqlo",
        "student loan", "interest", "refund", "payroll", "salary",
    ]
    + list(EMPLOYER_PATTERNS)
    + list(NON_PERSONAL_PATTERNS)
)

_CORPORATE_LEGAL_RE = re.compile(
    r"\b(sa|nv|srl|sprl|bv|bvba|ltd|inc|llc|gmbh|sas|sarl|cie|sca|corp|plc|"
    r"group|bank|store|shop|market|retail|europe|services|"
    r"online|payments|travel|voyageurs|cinema|hotel|airlines|insurance|"
    r"mutualite|finances|transport|company|retail|restaurant|brasserie)\b",
    re.I,
)

_PAYMENT_FROM_RE = re.compile(
    r"(?:payment\s+from|instant\s+transfer\s+from|betaling\s+van|overschrijving\s+van|"
    r"instantoverschrijving\s+van|paiement\s+de|virement(?:\s+instantan[eé])?\s+de)\s+"
    r"([A-Za-zÀ-ÿ][A-Za-zÀ-ÿ ,.'\-]{1,60})",
    re.I,
)

_SENDER_TRAIL_RE = re.compile(
    r"\s+\b(?:message|mededeling|communication|omschrijving|referentie|reference|"
    r"bic|iban|ref|date|card|kaart|terminal)\b.*$",
    re.I,
)

_STOPWORDS = {
    "payment", "from", "instant", "money", "transfer", "euro", "bic", "with", "debit",
    "card", "number", "the", "and", "for", "sending", "account", "european", "direct",
    "virement", "pour", "avec", "des", "banksys", "bancontact", "sepa",
    "betaling", "overschrijving", "instantoverschrijving", "mededeling", "omschrijving",
    "communication", "referentie", "paiement", "wero", "payconiq", "iban", "voor",
}

_CLEAN_FRACTIONS = [
    (1.0, "full reimbursement (100%)"),
    (0.5, "1/2 split"),
    (1.0 / 3.0, "1/3 split"),
    (2.0 / 3.0, "2/3 split"),
    (0.25, "1/4 split"),
    (0.75, "3/4 split"),
    (0.2, "1/5 split"),
    (0.4, "2/5 split"),
    (1.0 / 6.0, "1/6 split"),
]

_ROUTINE_GROCERY_HINTS = (
    "supermarket", "lidl", "aldi", "mcdonald", "atm ", "cash withdrawal", "grocery",
)

MIN_GROUP_PURCHASE_EUR = 30.0
REPAY_BEFORE_DAYS = 7
REPAY_AFTER_DAYS = 45
CLUSTER_SPREAD_DAYS = 35


def _add_months(ym: str, delta: int) -> str:
    y, m = map(int, ym.split("-"))
    total = y * 12 + (m - 1) + delta
    return f"{total // 12:04d}-{(total % 12) + 1:02d}"


def _parse_date(s: str) -> datetime:
    return datetime.strptime(s[:10], "%Y-%m-%d")


def _extract_tokens(text: str) -> set[str]:
    toks = re.findall(r"[a-z]{4,}", (text or "").lower())
    return {t for t in toks if t not in _STOPWORDS}


def _clean_extracted_person(raw: str) -> str:
    cleaned = _SENDER_TRAIL_RE.sub("", raw or "")
    return cleaned.strip(" .,-:")


def extract_person_name(row: dict) -> str:
    """Return the human sender's display name (unwrapping BANKSYS/Payconiq/Wero 'Payment from <Name>')."""
    cp = (row.get("counterparty") or "").strip()
    desc = (row.get("description") or "").strip()
    m = _PAYMENT_FROM_RE.search(desc)
    cp_low = cp.lower()
    if m and (not cp or any(w in cp_low for w in ("banksys", "bancontact", "revolut", "wero", "payconiq"))):
        sender = _clean_extracted_person(m.group(1))
        if sender:
            return sender
    return cp or (_clean_extracted_person(m.group(1)) if m else "Unknown")


def is_personal_account_deposit(row: dict) -> bool:
    """
    Strictly check whether a Deposit comes from a Personal Account (a named person),
    NOT a company, merchant refund, employer, government agency, or payment processor.
    """
    if float(row.get("amount") or 0) < 4.0:
        return False

    cp = (row.get("counterparty") or "").strip()
    desc = (row.get("description") or "").strip()
    cp_low = cp.lower()
    desc_low = desc.lower()

    # Special case: Revolut / Wero / Payconiq / BANKSYS wrappers where description names the sender
    if any(w in cp_low for w in ("banksys", "bancontact", "payconiq", "wero")):
        m = _PAYMENT_FROM_RE.search(desc)
        if not m:
            return False
        sender = _clean_extracted_person(m.group(1))
        if not sender or len(re.findall(r"[A-Za-zÀ-ÿ]{2,}", sender)) < 2:
            return False
        if any(p in sender.lower() for p in _CORPORATE_REJECT_PATTERNS) or _CORPORATE_LEGAL_RE.search(sender):
            return False
        return True

    # Reject any known corporate/non-personal entity
    if any(p in cp_low for p in _CORPORATE_REJECT_PATTERNS):
        return False
    if _CORPORATE_LEGAL_RE.search(cp_low):
        return False
    # Reject URLs, emails, or numeric merchant codes in counterparty
    if "@" in cp or ".com" in cp_low or ".eu" in cp_low or ".be" in cp_low or "*" in cp:
        return False
    if re.search(r"\d{3,}", cp):
        return False

    # Must look like a personal transfer or named individual (2+ alphabetic tokens, no digits)
    name_words = re.findall(r"[A-Za-zÀ-ÿ]{2,}", cp)
    if len(name_words) < 2 or len(name_words) > 6:
        return False

    # Strongly confirm if it has bank transfer / person-to-person markers
    p2p_hint = any(
        k in desc_low
        for k in (
            "instant money transfer",
            "sending money in euro",
            "payment from",
            "betaling van",
            "overschrijving",
            "instantoverschrijving",
            "paiement de",
            "virement",
            "mededeling",
            "wero",
            "payconiq",
            "iban",
            "bic ",
        )
    )
    if p2p_hint:
        return True

    # Otherwise allow clean human names (letters, spaces, hyphens, dots, commas, +)
    if re.fullmatch(r"[A-Za-zÀ-ÿ\s.,'\-+&/]+", cp):
        return True

    return False


def run_fixed_and_month_alignment() -> dict:
    """
    Detect recurring monthly fixed expenses & salary series, mark auto_is_fixed,
    and align early/late boundary payments into their logical budget month so months
    never double-count or miss fixed monthly bills or paydays.
    """
    fixed_series_found = 0
    shifts_applied = 0

    with db_session() as conn:
        conn.execute(
            """
            UPDATE transactions
            SET auto_effective_month = calendar_month,
                month_shift_reason = NULL,
                fixed_series_key = NULL
            """
        )

        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT t.firefly_journal_id, t.date, t.calendar_month, t.tx_type, t.amount,
                       t.counterparty, t.merchant_key, t.auto_is_fixed, t.user_is_fixed,
                       COALESCE(t.user_category_id, t.auto_category_id) AS eff_cat_id,
                       c.slug AS cat_slug
                FROM transactions t
                LEFT JOIN categories c ON c.id = COALESCE(t.user_category_id, t.auto_category_id)
                WHERE t.tx_type IN ('Withdrawal', 'Deposit') AND t.user_excluded = 0
                ORDER BY t.date ASC, t.firefly_journal_id ASC
                """
            )
        ]

        by_series: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for r in rows:
            mk = r["merchant_key"]
            if not mk or mk == "unknown":
                continue
            by_series[(r["tx_type"], mk)].append(r)

        for (tx_type, mk), items in by_series.items():
            if len(items) < 4:
                continue
            months = sorted({it["calendar_month"] for it in items})
            if len(months) < 4:
                continue

            y1, m1 = map(int, months[0].split("-"))
            y2, m2 = map(int, months[-1].split("-"))
            span_months = (y2 - y1) * 12 + (m2 - m1) + 1
            if span_months < 4:
                continue

            tx_per_month = len(items) / span_months
            if tx_per_month > 1.35 or tx_per_month < 0.55:
                continue

            amounts = [it["amount"] for it in items]
            mean_amt = sum(amounts) / len(amounts)
            if mean_amt < 4.0:
                continue
            std_amt = math.sqrt(sum((a - mean_amt) ** 2 for a in amounts) / len(amounts))
            cv = std_amt / mean_amt if mean_amt > 0 else 1.0

            if EMPLOYER_PATTERNS:
                is_salary = tx_type == "Deposit" and any(p in mk for p in EMPLOYER_PATTERNS)
            else:
                is_salary = tx_type == "Deposit" and mean_amt >= 800.0 and cv <= 0.25 and len(months) >= 3
            rule_marked_fixed = any(it["auto_is_fixed"] == 1 or it["user_is_fixed"] == 1 for it in items)
            looks_fixed_expense = (
                tx_type == "Withdrawal"
                and (rule_marked_fixed or (cv <= 0.35 and len(months) >= 5))
                and "paypal" not in mk
            )

            if not (is_salary or looks_fixed_expense):
                continue

            fixed_series_found += 1
            series_key = f"{'salary' if is_salary else 'fixed'}:{mk}"

            jids = [it["firefly_journal_id"] for it in items]
            placeholders = ",".join("?" for _ in jids)
            if looks_fixed_expense:
                conn.execute(
                    f"UPDATE transactions SET auto_is_fixed=1, fixed_series_key=? WHERE firefly_journal_id IN ({placeholders})",
                    (series_key, *jids),
                )
            else:
                conn.execute(
                    f"UPDATE transactions SET fixed_series_key=? WHERE firefly_journal_id IN ({placeholders})",
                    (series_key, *jids),
                )

            sorted_amts = sorted(amounts)
            median_amt = sorted_amts[len(sorted_amts) // 2]
            align_items = (
                [it for it in items if 0.65 * median_amt <= it["amount"] <= 1.55 * median_amt]
                if is_salary
                else items
            )

            buckets: dict[str, list[dict]] = defaultdict(list)
            for it in align_items:
                buckets[it["calendar_month"]].append(it)

            days = sorted(int(it["date"][8:10]) for it in align_items)
            typical_day = days[len(days) // 2]

            cur_m = months[0]
            end_m = _add_months(months[-1], 1)
            all_span_months = []
            while cur_m <= end_m:
                all_span_months.append(cur_m)
                cur_m = _add_months(cur_m, 1)

            for m in all_span_months:
                mlist = buckets.get(m, [])
                if len(mlist) != 2:
                    continue
                mlist.sort(key=lambda x: x["date"])
                first_tx, second_tx = mlist[0], mlist[1]
                d1 = int(first_tx["date"][8:10])
                d2 = int(second_tx["date"][8:10])
                prev_m = _add_months(m, -1)
                next_m = _add_months(m, 1)

                if d2 >= 22 and len(buckets.get(next_m, [])) == 0:
                    reason = (
                        f"Shifted {second_tx['counterparty'][:28]} ({second_tx['date']}) from {m} → {next_m} "
                        f"to prevent double-counting in {m} (typical day ~{typical_day})"
                    )
                    conn.execute(
                        "UPDATE transactions SET auto_effective_month=?, month_shift_reason=? WHERE firefly_journal_id=?",
                        (next_m, reason, second_tx["firefly_journal_id"]),
                    )
                    buckets[m].remove(second_tx)
                    buckets[next_m].append(second_tx)
                    shifts_applied += 1
                elif d1 <= 8 and prev_m >= months[0] and len(buckets.get(prev_m, [])) == 0:
                    reason = (
                        f"Shifted {first_tx['counterparty'][:28]} ({first_tx['date']}) from {m} → {prev_m} "
                        f"to fill missing payment in {prev_m} (typical day ~{typical_day})"
                    )
                    conn.execute(
                        "UPDATE transactions SET auto_effective_month=?, month_shift_reason=? WHERE firefly_journal_id=?",
                        (prev_m, reason, first_tx["firefly_journal_id"]),
                    )
                    buckets[m].remove(first_tx)
                    buckets[prev_m].append(first_tx)
                    shifts_applied += 1

    return {"fixed_series": fixed_series_found, "month_shifts": shifts_applied}


def detect_reimbursements(reset_pending: bool = False) -> dict:
    """
    Detect group-purchase / split-bill reimbursements from PERSONAL ACCOUNTS (named people) ONLY:
      - Only considers outgoing purchases >= €30 (MIN_GROUP_PURCHASE_EUR)
      - Allows repayments up to 45 days AFTER the purchase (and up to 7 days before)
      - Clusters repayments spread up to 35 days apart
    Never touches already 'confirmed' or 'rejected' decisions.
    """
    clusters_found = 0
    singles_found = 0

    with db_session() as conn:
        if reset_pending:
            conn.execute("DELETE FROM review_items WHERE kind = 'reimbursement' AND status = 'pending'")
            conn.execute("DELETE FROM reimbursement_groups WHERE status = 'pending'")

        claimed_deposits = {
            r[0]
            for r in conn.execute(
                """
                SELECT rl.deposit_journal_id
                FROM reimbursement_links rl
                JOIN reimbursement_groups rg ON rg.id = rl.group_id
                WHERE rg.status = 'confirmed'
                """
            )
        }
        claimed_expenses = {
            r[0]
            for r in conn.execute("SELECT expense_journal_id FROM reimbursement_groups WHERE status = 'confirmed'")
        }
        existing_fps = {
            r["fingerprint"]: r["status"]
            for r in conn.execute("SELECT fingerprint, status FROM reimbursement_groups")
        }

        raw_deposits = [
            dict(r)
            for r in conn.execute(
                """
                SELECT firefly_journal_id, date, amount, counterparty, merchant_key, description
                FROM transactions
                WHERE tx_type = 'Deposit' AND user_excluded = 0
                ORDER BY date ASC, firefly_journal_id ASC
                """
            )
        ]
        deposits = []
        for d in raw_deposits:
            if d["firefly_journal_id"] in claimed_deposits:
                continue
            if not is_personal_account_deposit(d):
                continue
            d["person_name"] = extract_person_name(d)
            d["_dt"] = _parse_date(d["date"])
            d["_toks"] = _extract_tokens(d["person_name"] + " " + d["description"])
            deposits.append(d)

        withdrawals = [
            dict(r)
            for r in conn.execute(
                """
                SELECT firefly_journal_id, date, amount, counterparty, merchant_key, description,
                       auto_is_fixed, user_is_fixed
                FROM transactions
                WHERE tx_type = 'Withdrawal' AND user_excluded = 0 AND amount >= ?
                ORDER BY date ASC, firefly_journal_id ASC
                """,
                (MIN_GROUP_PURCHASE_EUR,),
            )
        ]
        withdrawals = [
            w
            for w in withdrawals
            if w["firefly_journal_id"] not in claimed_expenses
            and not (w["user_is_fixed"] == 1 or (w["user_is_fixed"] is None and w["auto_is_fixed"] == 1))
        ]
        for w in withdrawals:
            w["_dt"] = _parse_date(w["date"])
            w["_toks"] = _extract_tokens(w["counterparty"] + " " + w["description"])

        used_in_cluster = set()

        # --- Pass 1: Multi-person cluster detection (spread up to 35 days; purchase -45..+7 days) ---
        n_dep = len(deposits)
        visited = set()
        for i in range(n_dep):
            if i in visited:
                continue
            seed = deposits[i]
            cluster = [seed]
            cluster_idxs = {i}
            seen_people = {seed["person_name"].lower()}
            for j in range(i + 1, n_dep):
                if j in visited:
                    continue
                cand = deposits[j]
                if (cand["_dt"] - seed["_dt"]).days > CLUSTER_SPREAD_DAYS:
                    break
                # Different person paying a similar amount or sharing a specific keyword
                if cand["person_name"].lower() in seen_people:
                    continue
                amt_ratio = min(seed["amount"], cand["amount"]) / max(seed["amount"], cand["amount"])
                shared_kw = bool(seed["_toks"] & cand["_toks"])
                if amt_ratio >= 0.88 or (shared_kw and amt_ratio >= 0.55):
                    cluster.append(cand)
                    cluster_idxs.add(j)
                    seen_people.add(cand["person_name"].lower())

            if len(cluster) < 2:
                continue

            for idx in cluster_idxs:
                visited.add(idx)

            total_reimb = round(sum(c["amount"] for c in cluster), 2)
            min_dt = min(c["_dt"] for c in cluster)
            max_dt = max(c["_dt"] for c in cluster)
            cluster_toks = set().union(*(c["_toks"] for c in cluster))
            n_people = len(cluster)
            expected_group_total = total_reimb * (n_people + 1) / n_people

            best_w = None
            best_score = 0.0
            for w in withdrawals:
                # Purchase can be up to 45 days BEFORE latest repayment, or up to 7 days AFTER earliest repayment
                days_after_purchase_first = (min_dt - w["_dt"]).days
                days_after_purchase_last = (max_dt - w["_dt"]).days
                if days_after_purchase_first < -REPAY_BEFORE_DAYS or days_after_purchase_last > REPAY_AFTER_DAYS:
                    continue
                # Allow purchase slightly below total_reimb (e.g. gift wrap / card reimbursed too)
                if w["amount"] < total_reimb * 0.78:
                    continue
                if w["amount"] > max(expected_group_total * 2.2, total_reimb * 3.5):
                    continue

                score = 0.42
                # Closeness to group split (N+1)/N — slightly lower main purchase (ancillary costs) is very natural
                diff_vs_expected = expected_group_total - w["amount"]
                if 0 <= diff_vs_expected <= max(12.0, expected_group_total * 0.16):
                    score += 0.34
                else:
                    split_err = abs(w["amount"] - expected_group_total) / max(expected_group_total, 1.0)
                    if split_err <= 0.08:
                        score += 0.32
                    elif split_err <= 0.20:
                        score += 0.20
                    elif split_err <= 0.35:
                        score += 0.10

                full_err = abs(w["amount"] - total_reimb) / max(total_reimb, 1.0)
                if full_err <= 0.08:
                    score += 0.26

                # Strong preference for tight temporal proximity to when repayments started
                if 0 <= days_after_purchase_first <= 4:
                    score += 0.26
                elif -2 <= days_after_purchase_first <= 9:
                    score += 0.16
                elif -4 <= days_after_purchase_first <= 16:
                    score += 0.06

                # Penalize routine daily supermarket trips when non-grocery gifts/events exist nearby
                w_low = f"{w['counterparty']} {w['merchant_key']}".lower()
                if any(g in w_low for g in _ROUTINE_GROCERY_HINTS):
                    score -= 0.16

                if cluster_toks & w["_toks"]:
                    score += 0.18

                if score > best_score:
                    best_score = score
                    best_w = w

            if best_w and best_score >= 0.66:
                dep_ids = sorted(c["firefly_journal_id"] for c in cluster)
                fp = f"reimb:cluster:{best_w['firefly_journal_id']}:{'-'.join(map(str, dep_ids))}"
                for did in dep_ids:
                    used_in_cluster.add(did)

                if fp in existing_fps:
                    continue

                net_exp = round(max(0.0, best_w["amount"] - total_reimb), 2)
                senders = ", ".join(dict.fromkeys(c["person_name"][:22] for c in cluster))
                expl = (
                    f"{n_people} people sent €{total_reimb:.2f} ({senders}) "
                    f"matching €{best_w['amount']:.2f} at {best_w['counterparty']} ({best_w['date']}). "
                    f"Your net share: €{net_exp:.2f}."
                )
                conf = round(min(0.98, best_score), 2)
                cur = conn.execute(
                    """
                    INSERT INTO reimbursement_groups
                        (fingerprint, expense_journal_id, status, confidence, match_type, explanation, total_reimbursed, net_expense)
                    VALUES (?, ?, 'pending', ?, 'cluster', ?, ?, ?)
                    """,
                    (fp, best_w["firefly_journal_id"], conf, expl, total_reimb, net_exp),
                )
                gid = cur.lastrowid
                for c in cluster:
                    conn.execute(
                        "INSERT OR IGNORE INTO reimbursement_links (group_id, deposit_journal_id, amount) VALUES (?, ?, ?)",
                        (gid, c["firefly_journal_id"], c["amount"]),
                    )
                payload = json.dumps(
                    {
                        "group_id": gid,
                        "expense_journal_id": best_w["firefly_journal_id"],
                        "expense_date": best_w["date"],
                        "expense_counterparty": best_w["counterparty"],
                        "expense_amount": best_w["amount"],
                        "total_reimbursed": total_reimb,
                        "net_expense": net_exp,
                        "deposits": [
                            {
                                "journal_id": c["firefly_journal_id"],
                                "date": c["date"],
                                "counterparty": c["person_name"],
                                "amount": c["amount"],
                                "description": c["description"][:90],
                            }
                            for c in cluster
                        ],
                    }
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO review_items
                        (fingerprint, kind, status, title, subtitle, payload_json, confidence, ref_id)
                    VALUES (?, 'reimbursement', 'pending', ?, ?, ?, ?, ?)
                    """,
                    (
                        fp,
                        f"Group purchase at {best_w['counterparty'][:28]}?",
                        f"{n_people} people paid €{total_reimb:.2f} vs €{best_w['amount']:.2f} spend → your share €{net_exp:.2f}",
                        payload,
                        conf,
                        gid,
                    ),
                )
                clusters_found += 1

        # --- Pass 2: Single personal split match (purchase >= €30, repayment -7..+30 days) ---
        for d in deposits:
            did = d["firefly_journal_id"]
            if did in used_in_cluster or d["amount"] < 10.0:
                continue
            best_w = None
            best_frac_label = ""
            best_score = 0.0
            for w in withdrawals:
                day_diff = (d["_dt"] - w["_dt"]).days  # positive = deposit after purchase
                if day_diff < -REPAY_BEFORE_DAYS or day_diff > 30:
                    continue
                if w["amount"] < d["amount"] * 0.97:
                    continue
                ratio = d["amount"] / w["amount"]
                matched_label = None
                best_err = 999.0
                for frac, lbl in _CLEAN_FRACTIONS:
                    err = abs(ratio - frac) / frac
                    if err <= 0.025 and err < best_err:
                        best_err = err
                        matched_label = lbl
                if not matched_label:
                    continue

                score = 0.66
                if best_err <= 0.005:
                    score += 0.14
                if 0 <= day_diff <= 5:
                    score += 0.14
                elif -2 <= day_diff <= 14:
                    score += 0.08
                elif day_diff <= 30:
                    score += 0.03
                if d["_toks"] & w["_toks"]:
                    score += 0.14
                if w["amount"] >= 50.0:
                    score += 0.04

                if score > best_score:
                    best_score = score
                    best_w = w
                    best_frac_label = matched_label

            if best_w and best_score >= 0.78:
                fp = f"reimb:single:{best_w['firefly_journal_id']}:{did}"
                if fp in existing_fps:
                    continue
                net_exp = round(max(0.0, best_w["amount"] - d["amount"]), 2)
                mtype = "full_refund" if best_frac_label.startswith("full") else "single_split"
                expl = (
                    f"{d['person_name']} paid €{d['amount']:.2f} ({d['date']}), matching a {best_frac_label} of "
                    f"€{best_w['amount']:.2f} at {best_w['counterparty']} ({best_w['date']}). "
                    f"Your net share: €{net_exp:.2f}."
                )
                conf = round(min(0.96, best_score), 2)
                cur = conn.execute(
                    """
                    INSERT INTO reimbursement_groups
                        (fingerprint, expense_journal_id, status, confidence, match_type, explanation, total_reimbursed, net_expense)
                    VALUES (?, ?, 'pending', ?, ?, ?, ?, ?)
                    """,
                    (fp, best_w["firefly_journal_id"], conf, mtype, expl, d["amount"], net_exp),
                )
                gid = cur.lastrowid
                conn.execute(
                    "INSERT OR IGNORE INTO reimbursement_links (group_id, deposit_journal_id, amount) VALUES (?, ?, ?)",
                    (gid, did, d["amount"]),
                )
                payload = json.dumps(
                    {
                        "group_id": gid,
                        "expense_journal_id": best_w["firefly_journal_id"],
                        "expense_date": best_w["date"],
                        "expense_counterparty": best_w["counterparty"],
                        "expense_amount": best_w["amount"],
                        "total_reimbursed": d["amount"],
                        "net_expense": net_exp,
                        "split_label": best_frac_label,
                        "deposits": [
                            {
                                "journal_id": did,
                                "date": d["date"],
                                "counterparty": d["person_name"],
                                "amount": d["amount"],
                                "description": d["description"][:90],
                            }
                        ],
                    }
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO review_items
                        (fingerprint, kind, status, title, subtitle, payload_json, confidence, ref_id)
                    VALUES (?, 'reimbursement', 'pending', ?, ?, ?, ?, ?)
                    """,
                    (
                        fp,
                        f"Split with {d['person_name'][:24]}?",
                        f"€{d['amount']:.2f} ({best_frac_label}) of €{best_w['amount']:.2f} at {best_w['counterparty'][:24]} → net €{net_exp:.2f}",
                        payload,
                        conf,
                        gid,
                    ),
                )
                singles_found += 1

    return {"clusters_found": clusters_found, "singles_found": singles_found}


def suggest_repayments_for_expense(journal_id: int) -> dict:
    """
    For the 'Track group purchase' button on ANY withdrawal transaction:
    Return all personal-account deposits from named people within [-7, +45] days,
    scored by relevance, plus any already-confirmed linked deposits.
    """
    with db_session() as conn:
        exp = conn.execute(
            """
            SELECT firefly_journal_id AS id, date, amount, counterparty, description
            FROM transactions WHERE firefly_journal_id = ?
            """,
            (journal_id,),
        ).fetchone()
        if not exp:
            return {"error": "Transaction not found"}
        exp = dict(exp)
        exp_dt = _parse_date(exp["date"])
        exp_toks = _extract_tokens(exp["counterparty"] + " " + exp["description"])

        # Already linked deposits for this expense
        linked_ids = {
            int(r[0])
            for r in conn.execute(
                """
                SELECT rl.deposit_journal_id
                FROM reimbursement_groups rg
                JOIN reimbursement_links rl ON rl.group_id = rg.id
                WHERE rg.expense_journal_id = ? AND rg.status = 'confirmed'
                """,
                (journal_id,),
            )
        }
        # Deposits already confirmed on OTHER expenses
        claimed_other = {
            int(r[0])
            for r in conn.execute(
                """
                SELECT rl.deposit_journal_id
                FROM reimbursement_groups rg
                JOIN reimbursement_links rl ON rl.group_id = rg.id
                WHERE rg.expense_journal_id != ? AND rg.status = 'confirmed'
                """,
                (journal_id,),
            )
        }

        d_start = (exp_dt - timedelta(days=REPAY_BEFORE_DAYS)).strftime("%Y-%m-%d")
        d_end = (exp_dt + timedelta(days=REPAY_AFTER_DAYS)).strftime("%Y-%m-%d")

        raw_deps = [
            dict(r)
            for r in conn.execute(
                """
                SELECT firefly_journal_id AS id, date, amount, counterparty, description
                FROM transactions
                WHERE tx_type = 'Deposit' AND user_excluded = 0 AND date BETWEEN ? AND ?
                ORDER BY date ASC
                """,
                (d_start, d_end),
            )
        ]

    # Count amount clusters among personal deposits to boost matching group repayments
    personal = []
    for d in raw_deps:
        if d["id"] in claimed_other:
            continue
        if not is_personal_account_deposit(d) and d["id"] not in linked_ids:
            continue
        d["person_name"] = extract_person_name(d)
        d["_dt"] = _parse_date(d["date"])
        d["_toks"] = _extract_tokens(d["person_name"] + " " + d["description"])
        personal.append(d)

    amt_bucket_counts = defaultdict(int)
    for d in personal:
        amt_bucket_counts[round(d["amount"])] += 1

    candidates = []
    for d in personal:
        day_diff = (d["_dt"] - exp_dt).days
        score = 0.25
        reasons = []
        if d["id"] in linked_ids:
            score += 1.0
            reasons.append("currently linked")
        if amt_bucket_counts[round(d["amount"])] >= 2:
            score += 0.30
            reasons.append(f"{amt_bucket_counts[round(d['amount'])]}× same amount")
        if exp["amount"] > 0:
            ratio = d["amount"] / exp["amount"]
            for frac, lbl in _CLEAN_FRACTIONS:
                if abs(ratio - frac) / frac <= 0.03:
                    score += 0.28
                    reasons.append(lbl)
                    break
        if d["amount"] <= exp["amount"] * 1.05:
            score += 0.10
        if 0 <= day_diff <= 14:
            score += 0.12
            reasons.append(f"+{day_diff}d")
        elif day_diff < 0:
            reasons.append(f"{day_diff}d")
        else:
            reasons.append(f"+{day_diff}d")
        if d["_toks"] & exp_toks:
            score += 0.20
            reasons.append("keyword match")

        candidates.append(
            {
                "journal_id": d["id"],
                "date": d["date"],
                "day_diff": day_diff,
                "person_name": d["person_name"],
                "amount": d["amount"],
                "description": d["description"][:100],
                "linked": d["id"] in linked_ids,
                "suggested": (d["id"] in linked_ids) or (score >= 0.62 and d["amount"] <= exp["amount"] * 1.02),
                "score": round(score, 2),
                "reason": " · ".join(reasons),
            }
        )

    candidates.sort(key=lambda x: (not x["linked"], -x["score"], abs(x["day_diff"])))
    return {
        "expense": exp,
        "window": {"start": d_start, "end": d_end},
        "candidates": candidates,
    }


def save_manual_group_purchase(journal_id: int, deposit_ids: list[int]) -> dict:
    """Confirm (or clear) a manual group-purchase reimbursement link from a transaction card."""
    with db_session() as conn:
        exp = conn.execute(
            "SELECT firefly_journal_id, date, amount, counterparty FROM transactions WHERE firefly_journal_id = ?",
            (journal_id,),
        ).fetchone()
        if not exp:
            raise ValueError("Transaction not found")

        # Clear any existing manual/confirmed group for this expense
        old_gids = [
            r[0]
            for r in conn.execute("SELECT id FROM reimbursement_groups WHERE expense_journal_id = ?", (journal_id,))
        ]
        for og in old_gids:
            conn.execute("DELETE FROM review_items WHERE kind='reimbursement' AND ref_id=?", (og,))
            conn.execute("DELETE FROM reimbursement_groups WHERE id=?", (og,))

        clean_ids = sorted({int(i) for i in deposit_ids})
        if not clean_ids:
            return {"ok": True, "linked": 0, "total_reimbursed": 0.0, "net_expense": float(exp["amount"])}

        placeholders = ",".join("?" for _ in clean_ids)
        deps = [
            dict(r)
            for r in conn.execute(
                f"SELECT firefly_journal_id, date, amount, counterparty, description FROM transactions WHERE firefly_journal_id IN ({placeholders})",
                clean_ids,
            )
        ]
        total_reimb = round(sum(float(d["amount"]) for d in deps), 2)
        net_exp = round(max(0.0, float(exp["amount"]) - total_reimb), 2)
        fp = f"reimb:manual:{journal_id}:{'-'.join(map(str, clean_ids))}"
        senders = ", ".join(dict.fromkeys(extract_person_name(d)[:22] for d in deps))
        expl = f"Manual group purchase: {len(deps)} people ({senders}) paid €{total_reimb:.2f} toward €{exp['amount']:.2f} at {exp['counterparty']}."

        cur = conn.execute(
            """
            INSERT INTO reimbursement_groups
                (fingerprint, expense_journal_id, status, confidence, match_type, explanation, total_reimbursed, net_expense, decided_at)
            VALUES (?, ?, 'confirmed', 1.0, 'cluster', ?, ?, ?, datetime('now'))
            """,
            (fp, journal_id, expl, total_reimb, net_exp),
        )
        gid = cur.lastrowid
        for d in deps:
            conn.execute(
                "INSERT OR IGNORE INTO reimbursement_links (group_id, deposit_journal_id, amount) VALUES (?, ?, ?)",
                (gid, d["firefly_journal_id"], d["amount"]),
            )
            # Dismiss any pending auto-review groups competing for these deposits
            conflict_gids = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT group_id FROM reimbursement_links WHERE deposit_journal_id=? AND group_id!=?",
                    (d["firefly_journal_id"], gid),
                )
            ]
            for cg in conflict_gids:
                conn.execute("UPDATE reimbursement_groups SET status='rejected', decided_at=datetime('now') WHERE id=? AND status='pending'", (cg,))
                conn.execute("UPDATE review_items SET status='rejected', decided_at=datetime('now') WHERE kind='reimbursement' AND ref_id=? AND status='pending'", (cg,))

        payload = json.dumps(
            {
                "group_id": gid,
                "expense_journal_id": journal_id,
                "expense_date": exp["date"],
                "expense_counterparty": exp["counterparty"],
                "expense_amount": exp["amount"],
                "total_reimbursed": total_reimb,
                "net_expense": net_exp,
                "deposits": [
                    {
                        "journal_id": d["firefly_journal_id"],
                        "date": d["date"],
                        "counterparty": extract_person_name(d),
                        "amount": d["amount"],
                        "description": d["description"][:90],
                    }
                    for d in deps
                ],
            }
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO review_items
                (fingerprint, kind, status, title, subtitle, payload_json, confidence, ref_id, decided_at)
            VALUES (?, 'reimbursement', 'confirmed', ?, ?, ?, 1.0, ?, datetime('now'))
            """,
            (
                fp,
                f"Group purchase at {exp['counterparty'][:28]}",
                f"{len(deps)} people paid €{total_reimb:.2f} vs €{exp['amount']:.2f} → your share €{net_exp:.2f}",
                payload,
                gid,
            ),
        )

    return {"ok": True, "group_id": gid, "linked": len(deps), "total_reimbursed": total_reimb, "net_expense": net_exp}


def get_review_group_edit_options(item_id: int) -> dict:
    """
    Return candidate outgoing purchases and personal repayments so the user can edit
    a proposed group purchase (swap the expense or toggle people) before approving.
    """
    with db_session() as conn:
        item = conn.execute("SELECT * FROM review_items WHERE id=?", (item_id,)).fetchone()
        if not item or item["kind"] != "reimbursement":
            return {"error": "Reimbursement review item not found"}
        payload = json.loads(item["payload_json"])
        cur_exp_id = int(payload["expense_journal_id"])
        cur_dep_ids = {int(d["journal_id"]) for d in payload.get("deposits", [])}
        dep_dates = [_parse_date(d["date"]) for d in payload.get("deposits", [])] or [_parse_date(payload["expense_date"])]
        min_dep_dt = min(dep_dates)
        max_dep_dt = max(dep_dates)

        # Candidate outgoing purchases >= €20 within [-35d before first deposit, +7d after last deposit]
        w_start = (min_dep_dt - timedelta(days=35)).strftime("%Y-%m-%d")
        w_end = (max_dep_dt + timedelta(days=7)).strftime("%Y-%m-%d")
        withdrawals = [
            dict(r)
            for r in conn.execute(
                """
                SELECT firefly_journal_id AS id, date, amount, counterparty, description,
                       COALESCE(user_is_fixed, auto_is_fixed) AS is_fixed
                FROM transactions
                WHERE tx_type='Withdrawal' AND user_excluded=0
                  AND (amount >= 20.0 OR firefly_journal_id = ?)
                  AND date BETWEEN ? AND ?
                ORDER BY date DESC
                """,
                (cur_exp_id, w_start, w_end),
            )
        ]

        # Candidate personal deposits within [-10d before earliest deposit, +20d after latest deposit]
        d_start = (min_dep_dt - timedelta(days=10)).strftime("%Y-%m-%d")
        d_end = (max_dep_dt + timedelta(days=20)).strftime("%Y-%m-%d")
        raw_deps = [
            dict(r)
            for r in conn.execute(
                """
                SELECT firefly_journal_id AS id, date, amount, counterparty, description
                FROM transactions
                WHERE tx_type='Deposit' AND user_excluded=0 AND date BETWEEN ? AND ?
                ORDER BY date ASC
                """,
                (d_start, d_end),
            )
        ]

    # Rank candidate withdrawals by proximity to first repayment + non-grocery bonus
    total_reimb = sum(float(d["amount"]) for d in payload.get("deposits", []))
    n_p = max(1, len(cur_dep_ids))
    expected_total = total_reimb * (n_p + 1) / n_p

    exp_options = []
    for w in withdrawals:
        if w["is_fixed"] and w["id"] != cur_exp_id:
            continue
        dt_diff = abs((min_dep_dt - _parse_date(w["date"])).days)
        amt_diff = abs(w["amount"] - expected_total)
        exp_options.append(
            {
                "id": w["id"],
                "date": w["date"],
                "amount": w["amount"],
                "counterparty": w["counterparty"],
                "description": w["description"][:80],
                "selected": w["id"] == cur_exp_id,
                "_rank": (0 if w["id"] == cur_exp_id else 1, dt_diff * 3 + amt_diff * 0.4),
            }
        )
    exp_options.sort(key=lambda x: x["_rank"])
    for e in exp_options:
        e.pop("_rank", None)

    dep_options = []
    for d in raw_deps:
        if not is_personal_account_deposit(d) and d["id"] not in cur_dep_ids:
            continue
        dep_options.append(
            {
                "journal_id": d["id"],
                "date": d["date"],
                "amount": d["amount"],
                "person_name": extract_person_name(d),
                "description": d["description"][:80],
                "selected": d["id"] in cur_dep_ids,
            }
        )

    return {
        "item_id": item_id,
        "current_expense_id": cur_exp_id,
        "expenses": exp_options[:25],
        "deposits": dep_options,
    }


def update_and_confirm_review_group(item_id: int, expense_journal_id: int, deposit_ids: list[int]) -> dict:
    """Save edited expense + deposits on a review group item and mark it confirmed."""
    with db_session() as conn:
        item = conn.execute("SELECT * FROM review_items WHERE id=?", (item_id,)).fetchone()
        if not item:
            raise ValueError("Review item not found")
        if item["ref_id"]:
            conn.execute("DELETE FROM reimbursement_groups WHERE id=?", (item["ref_id"],))
        conn.execute("DELETE FROM review_items WHERE id=?", (item_id,))
    return save_manual_group_purchase(expense_journal_id, deposit_ids)

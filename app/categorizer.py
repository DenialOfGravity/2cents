import json
import re
import httpx
from .config import LLM_ENDPOINT, LLM_API_KEY, LLM_MODEL, LOCALE_HINT
from .db import db_session

_PERSON_DEPOSIT_HINTS = (
    "instant money transfer",
    "payment from",
    "virement",
    "cadeau",
    "gift",
    "birthday",
    "anniv",
    "split",
    "ticket",
    "dinner",
    "drinks",
    "remboursement",
)


def apply_rules() -> dict:
    """Apply deterministic merchant rules (user + seed + cached llm) to transactions."""
    matched = 0
    uncategorized = 0
    with db_session() as conn:
        cats = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM categories")}
        slug_to_id = {c["slug"]: cid for cid, c in cats.items()}
        transfer_id = slug_to_id["transfer"]
        income_id = slug_to_id["income"]
        other_id = slug_to_id["other"]

        rules = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM merchant_rules ORDER BY priority DESC, id ASC"
            )
        ]

        rows = conn.execute(
            """
            SELECT firefly_journal_id, tx_type, counterparty, merchant_key, description,
                   user_category_id, auto_category_id, category_source
            FROM transactions
            """
        ).fetchall()

        for row in rows:
            jid = row["firefly_journal_id"]
            tx_type = row["tx_type"]

            if tx_type in ("Transfer", "Opening balance"):
                conn.execute(
                    """UPDATE transactions
                       SET auto_category_id=?, category_source='rule', category_confidence=1.0
                       WHERE firefly_journal_id=?""",
                    (transfer_id, jid),
                )
                matched += 1
                continue

            hay_cp = (row["counterparty"] or "").lower()
            hay_mk = (row["merchant_key"] or "").lower()
            hay_desc = (row["description"] or "").lower()
            hay_all = f"{hay_cp} {hay_mk} {hay_desc}"

            hit = None
            for rule in rules:
                pat = rule["pattern"]
                mtype = rule["match_type"]
                if mtype == "exact":
                    ok = (hay_mk == pat) or (hay_cp == pat)
                elif mtype == "regex":
                    ok = bool(re.search(pat, hay_all, re.I))
                else:
                    ok = (pat in hay_all)
                if ok:
                    # Don't let an expense rule overwrite an income deposit unless it's a user rule
                    cat_kind = cats[rule["category_id"]]["kind"]
                    if tx_type == "Deposit" and cat_kind == "expense" and rule["source"] != "user":
                        continue
                    if tx_type == "Withdrawal" and cat_kind == "income" and rule["source"] != "user":
                        continue
                    hit = rule
                    break

            if hit:
                src = "user" if hit["source"] == "user" else ("llm" if hit["source"] == "llm" else "rule")
                conf = 1.0 if src in ("user", "rule") else 0.85
                fixed_val = hit["is_fixed"]
                if fixed_val is not None:
                    conn.execute(
                        """UPDATE transactions
                           SET auto_category_id=?, category_source=?, category_confidence=?, auto_is_fixed=?
                           WHERE firefly_journal_id=?""",
                        (hit["category_id"], src, conf, int(fixed_val), jid),
                    )
                else:
                    conn.execute(
                        """UPDATE transactions
                           SET auto_category_id=?, category_source=?, category_confidence=?
                           WHERE firefly_journal_id=?""",
                        (hit["category_id"], src, conf, jid),
                    )
                matched += 1
            elif tx_type == "Deposit":
                # Default unmatched deposits to Income (reimbursements confirmed later get netted out)
                conn.execute(
                    """UPDATE transactions
                       SET auto_category_id=?, category_source='rule', category_confidence=0.75
                       WHERE firefly_journal_id=?""",
                    (income_id, jid),
                )
                matched += 1
            else:
                # Leave as uncategorized (other_id with source='none') for LLM pass
                if row["category_source"] not in ("llm", "user"):
                    conn.execute(
                        """UPDATE transactions
                           SET auto_category_id=?, category_source='none', category_confidence=0.0
                           WHERE firefly_journal_id=?""",
                        (other_id, jid),
                    )
                    uncategorized += 1

    return {"matched": matched, "uncategorized": uncategorized}


def categorize_with_llm(max_batches: int = 20, batch_size: int = 20) -> dict:
    """Use local LLM to categorize uncategorized expense merchants in batches."""
    if not LLM_ENDPOINT:
        return {"skipped": True, "reason": "LLM_ENDPOINT not configured"}

    with db_session() as conn:
        expense_cats = [
            dict(r)
            for r in conn.execute(
                "SELECT id, slug, name FROM categories WHERE kind='expense' ORDER BY sort_order"
            )
        ]
        slug_to_id = {c["slug"]: c["id"] for c in expense_cats}
        cat_desc = ", ".join(f"{c['slug']} ({c['name']})" for c in expense_cats if c["slug"] != "other")

        # Group uncategorized withdrawals by merchant_key, prioritized by total spend
        merchants = [
            dict(r)
            for r in conn.execute(
                """
                SELECT merchant_key,
                       MAX(counterparty) AS sample_counterparty,
                       MAX(description) AS sample_desc,
                       COUNT(*) AS tx_count,
                       ROUND(AVG(amount), 2) AS avg_eur,
                       ROUND(SUM(amount), 2) AS total_eur
                FROM transactions
                WHERE tx_type = 'Withdrawal'
                  AND user_category_id IS NULL
                  AND category_source = 'none'
                  AND merchant_key != ''
                GROUP BY merchant_key
                ORDER BY total_eur DESC
                LIMIT ?
                """,
                (max_batches * batch_size,),
            )
        ]

    if not merchants:
        return {"merchants_processed": 0, "rules_added": 0, "batches": 0}

    headers = {"Content-Type": "application/json"}
    if LLM_API_KEY:
        headers["Authorization"] = f"Bearer {LLM_API_KEY}"

    schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "merchant_key": {"type": "string"},
                        "category": {"type": "string"},
                        "is_fixed": {"type": "boolean"},
                        "confidence": {"type": "number"},
                    },
                    "required": ["merchant_key", "category", "is_fixed", "confidence"],
                },
            }
        },
        "required": ["items"],
    }

    rules_added = 0
    processed = 0
    batches_run = 0
    errors = []

    with httpx.Client(timeout=180.0) as client:
        for i in range(0, len(merchants), batch_size):
            chunk = merchants[i : i + batch_size]
            prompt_items = [
                {
                    "merchant_key": m["merchant_key"],
                    "counterparty": m["sample_counterparty"][:60],
                    "description": m["sample_desc"][:90],
                    "count": m["tx_count"],
                    "avg_eur": m["avg_eur"],
                }
                for m in chunk
            ]
            locale_ctx = f" for a resident in {LOCALE_HINT}" if LOCALE_HINT else ""
            prompt = (
                f"Categorize these personal bank expense merchants{locale_ctx}.\n"
                f"Allowed category slugs ONLY: {cat_desc}, other.\n"
                "Rules:\n"
                "- Pick the single best slug from the allowed list. Use 'gifts_social' for transfers to personal names (friends/family).\n"
                "- Set is_fixed=true ONLY for recurring fixed monthly bills (rent, utilities, telecom, insurance, subscriptions, loan repayments).\n"
                "- Set confidence between 0.0 and 1.0 (use <0.6 if genuinely ambiguous like generic PayPal or unclear merchant name).\n"
                "Reply with JSON only.\n\n"
                f"Merchants:\n{json.dumps(prompt_items, ensure_ascii=False)}"
            )
            body = {
                "model": LLM_MODEL,
                "temperature": 0.1,
                "max_tokens": 1800,
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "merchant_categories", "schema": schema},
                },
                "chat_template_kwargs": {"enable_thinking": False},
            }
            try:
                resp = client.post(f"{LLM_ENDPOINT}/chat/completions", headers=headers, json=body)
                resp.raise_for_status()
                content = resp.json()["choices"][0]["message"]["content"]
                parsed = json.loads(content)
                items = parsed.get("items", [])
            except Exception as e:
                errors.append(f"batch {batches_run}: {type(e).__name__}: {e}")
                break

            batches_run += 1
            chunk_by_key = {m["merchant_key"]: m for m in chunk}

            with db_session() as conn:
                for it in items:
                    mk = (it.get("merchant_key") or "").strip().lower()
                    slug = (it.get("category") or "other").strip().lower()
                    conf = max(0.0, min(1.0, float(it.get("confidence", 0.7))))
                    is_fixed = 1 if it.get("is_fixed") else 0
                    if mk not in chunk_by_key:
                        continue
                    cid = slug_to_id.get(slug, slug_to_id["other"])
                    # Store as exact LLM rule (priority 40, below seed & user rules)
                    conn.execute(
                        """
                        INSERT INTO merchant_rules (pattern, match_type, category_id, is_fixed, priority, source)
                        VALUES (?, 'exact', ?, ?, 40, 'llm')
                        ON CONFLICT(pattern, match_type, source) DO UPDATE SET
                            category_id = excluded.category_id,
                            is_fixed = excluded.is_fixed
                        """,
                        (mk, cid, is_fixed),
                    )
                    conn.execute(
                        """
                        UPDATE transactions
                        SET auto_category_id=?, category_source='llm', category_confidence=?,
                            auto_is_fixed = CASE WHEN auto_is_fixed=1 THEN 1 ELSE ? END
                        WHERE merchant_key=? AND tx_type='Withdrawal' AND user_category_id IS NULL AND category_source='none'
                        """,
                        (cid, conf, is_fixed, mk),
                    )
                    rules_added += 1
                    processed += chunk_by_key[mk]["tx_count"]

                    # Queue low-confidence significant merchants for quick review
                    m_info = chunk_by_key[mk]
                    if conf < 0.62 and m_info["total_eur"] >= 40.0:
                        fp = f"catcheck:{mk}"
                        payload = json.dumps(
                            {
                                "merchant_key": mk,
                                "counterparty": m_info["sample_counterparty"],
                                "suggested_category_id": cid,
                                "suggested_slug": slug,
                                "tx_count": m_info["tx_count"],
                                "total_eur": m_info["total_eur"],
                            }
                        )
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO review_items
                                (fingerprint, kind, status, title, subtitle, payload_json, confidence)
                            VALUES (?, 'category_check', 'pending', ?, ?, ?, ?)
                            """,
                            (
                                fp,
                                f"Categorize {m_info['sample_counterparty'][:36]}?",
                                f"{m_info['tx_count']} tx (€{m_info['total_eur']:.2f}) → suggested: {slug.replace('_',' ').title()}",
                                payload,
                                conf,
                            ),
                        )

    return {
        "merchants_processed": processed,
        "rules_added": rules_added,
        "batches": batches_run,
        "errors": errors,
    }

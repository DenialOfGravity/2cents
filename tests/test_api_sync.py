import json
import httpx
import pytest

import app.config as config
import app.db as db
import app.sync as sync


@pytest.fixture
def isolated_sync_db(tmp_path, monkeypatch):
    db_file = str(tmp_path / "sync_api.db")
    monkeypatch.setattr(config, "DB_PATH", db_file)
    monkeypatch.setattr(db, "DB_PATH", db_file)
    db.init_db()
    return db_file


def test_firefly_rest_api_sync_pagination_splits_and_override_preservation(isolated_sync_db, monkeypatch):
    monkeypatch.setattr(config, "FIREFLY_SYNC_MODE", "api")
    monkeypatch.setattr(config, "FIREFLY_API_URL", "https://firefly.local")
    monkeypatch.setattr(config, "FIREFLY_API_TOKEN", "pat-test-token")

    deleted_first_sync = {"removed": False}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer pat-test-token"
        path = request.url.path
        page = int(request.url.params.get("page", "1"))

        if path == "/api/v1/accounts":
            acct_type = request.url.params.get("type")
            if acct_type == "asset":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "1",
                                "attributes": {"name": "Checking", "iban": "BE00000000000001", "active": True, "current_balance": "1420.50"},
                            }
                        ],
                        "meta": {"pagination": {"total_pages": 1}},
                    },
                )
            return httpx.Response(200, json={"data": [], "meta": {"pagination": {"total_pages": 1}}})

        if path == "/api/v1/transactions":
            if page == 1:
                items = [
                    {
                        "id": "10",
                        "attributes": {
                            "group_title": "Weekly Groceries",
                            "transactions": [
                                {
                                    "transaction_journal_id": "101",
                                    "type": "withdrawal",
                                    "date": "2026-03-04T00:00:00+00:00",
                                    "currency_code": "EUR",
                                    "amount": "65.40",
                                    "description": "CCV*Fresh Market",
                                    "source_id": "1",
                                    "source_name": "Checking",
                                    "destination_id": "50",
                                    "destination_name": "Fresh Market",
                                    "tags": ["food"],
                                    "notes": "Weekly shop",
                                }
                            ],
                        },
                    }
                ]
                if not deleted_first_sync["removed"]:
                    items.append(
                        {
                            "id": "11",
                            "attributes": {
                                "transactions": [
                                    {
                                        "transaction_journal_id": "102",
                                        "type": "deposit",
                                        "date": "2026-03-01T00:00:00+00:00",
                                        "currency_code": "EUR",
                                        "amount": "2800.00",
                                        "description": "Monthly Salary",
                                        "source_id": "60",
                                        "source_name": "Employer Corp",
                                        "destination_id": "1",
                                        "destination_name": "Checking",
                                    }
                                ]
                            },
                        }
                    )
                return httpx.Response(200, json={"data": items, "meta": {"pagination": {"total_pages": 2}}})

            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "12",
                            "attributes": {
                                "transactions": [
                                    {
                                        "transaction_journal_id": "103",
                                        "type": "transfer",
                                        "date": "2026-03-05T00:00:00+00:00",
                                        "currency_code": "EUR",
                                        "amount": "200.00",
                                        "description": "To Savings",
                                        "source_id": "1",
                                        "source_name": "Checking",
                                        "destination_id": "2",
                                        "destination_name": "Savings",
                                    }
                                ]
                            },
                        }
                    ],
                    "meta": {"pagination": {"total_pages": 2}},
                },
            )

        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    original_client = httpx.Client

    monkeypatch.setattr(
        sync.httpx,
        "Client",
        lambda *args, **kwargs: original_client(transport=transport, timeout=10.0),
    )

    res1 = sync.sync_from_firefly()
    assert res1["accounts"] == 1
    assert res1["inserted"] == 3

    with db.db_session() as conn:
        conn.execute("UPDATE transactions SET user_notes = 'keep my note' WHERE firefly_journal_id = 101")
        row = conn.execute(
            "SELECT amount, signed_amount, firefly_tags, notes_raw FROM transactions WHERE firefly_journal_id = 101"
        ).fetchone()
    assert row["amount"] == 65.4
    assert row["signed_amount"] == -65.4
    assert json.loads(row["firefly_tags"]) == ["food"]
    assert row["notes_raw"] == "Weekly shop"

    # Re-sync with journal 102 deleted in Firefly: user override survives, 102 is pruned
    deleted_first_sync["removed"] = True
    res2 = sync.sync_from_firefly()
    assert res2["updated"] == 2
    assert res2["removed"] == 1

    with db.db_session() as conn:
        kept = conn.execute("SELECT user_notes FROM transactions WHERE firefly_journal_id = 101").fetchone()
        gone = conn.execute("SELECT 1 FROM transactions WHERE firefly_journal_id = 102").fetchone()
    assert kept["user_notes"] == "keep my note"
    assert gone is None

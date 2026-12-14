from fastapi.testclient import TestClient
from starlette.requests import Request
import pytest

import app.config as config
import app.db as db
import app.mcp_server as mcp_server


def _fake_request(client_host: str, headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": raw_headers,
        "client": (client_host, 54321),
    }
    return Request(scope)


@pytest.fixture
def isolated_mcp_db(tmp_path, monkeypatch):
    db_file = str(tmp_path / "test_2cents.db")
    monkeypatch.setattr(config, "DB_PATH", db_file)
    monkeypatch.setattr(db, "DB_PATH", db_file)
    db.init_db()
    return db_file


@pytest.mark.parametrize(
    "client_ip,expected",
    [
        ("127.0.0.1", True),
        ("::1", True),
        ("192.168.1.42", True),
        ("10.0.0.5", True),
        ("172.16.4.2", True),
        ("100.64.0.1", True),          # Tailscale CGNAT IPv4 (stdlib is_private is False)
        ("100.127.255.254", True),
        ("fd7a:115c:a1e0::1", True),   # Tailscale IPv6 ULA
        ("::ffff:100.64.0.5", True),   # IPv4-mapped Tailscale
        ("::ffff:192.168.1.10", True), # IPv4-mapped LAN
        ("fe80::1%eth0", True),        # Link-local with zone ID
        ("8.8.8.8", False),
        ("100.63.255.255", False),     # Just below 100.64.0.0/10
        ("100.128.0.1", False),        # Just above 100.64.0.0/10
        ("::ffff:8.8.8.8", False),
        ("testclient", False),
    ],
)
def test_is_local_request_ip_ranges(client_ip, expected):
    assert mcp_server._is_local_request(_fake_request(client_ip)) is expected


@pytest.mark.parametrize(
    "header",
    ["X-Forwarded-For", "X-Forwarded-Host", "CF-Connecting-IP", "Forwarded"],
)
def test_is_local_request_blocks_proxy_headers(header):
    req = _fake_request("127.0.0.1", {header: "1.2.3.4"})
    assert mcp_server._is_local_request(req) is False


def test_is_allowed_origin():
    assert mcp_server._is_allowed_origin(_fake_request("127.0.0.1", {"Host": "localhost:8001"})) is True
    assert mcp_server._is_allowed_origin(
        _fake_request("127.0.0.1", {"Host": "localhost:8001", "Origin": "http://localhost:8001"})
    ) is True
    assert mcp_server._is_allowed_origin(
        _fake_request("127.0.0.1", {"Host": "localhost:8001", "Origin": "https://evil.example"})
    ) is False
    assert mcp_server._is_allowed_origin(
        _fake_request("127.0.0.1", {"Host": "localhost:8001", "Sec-Fetch-Site": "cross-site"})
    ) is False


def test_http_endpoints_enforce_ip_and_origin(isolated_mcp_db):
    tailscale_client = TestClient(mcp_server.mcp_app, client=("100.64.0.12", 50000))
    res = tailscale_client.get("/health")
    assert res.status_code == 200
    assert res.json()["ok"] is True

    # Cross-origin browser request must be blocked even from localhost/Tailscale
    evil_origin = tailscale_client.post(
        "/mcp",
        headers={"Origin": "https://attacker.example"},
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
    )
    assert evil_origin.status_code == 403

    sec_fetch = tailscale_client.post(
        "/mcp",
        headers={"Sec-Fetch-Site": "cross-site"},
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
    )
    assert sec_fetch.status_code == 403

    # Same-origin PING works
    ok = tailscale_client.post(
        "/mcp",
        headers={"Origin": "http://testserver"},
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
    )
    assert ok.status_code == 200
    assert ok.json()["id"] == 1

    # Public client IP must be rejected with 403
    public_client = TestClient(mcp_server.mcp_app, client=("8.8.8.8", 50000))
    assert public_client.get("/health").status_code == 403
    assert public_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 403

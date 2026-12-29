"""The MCP server (app/mcp_server.py): the tools themselves, and the way in over HTTP."""
import json

import anyio
import pytest
from mcp.client import Client

from app.mcp_server import TOOLS, build_mcp_server


def ask(tool: str, **arguments):
    """Calls a tool the way an MCP client does, without the network."""
    async def call():
        async with Client(build_mcp_server(authenticated=False)) as client:
            return await client.call_tool(tool, arguments)

    result = anyio.run(call)
    text = result.content[0].text if result.content else ""
    return (text if result.is_error else result.structured_content), result.is_error


# ------------------------------------------------------------------ the tools
def test_only_reading_tools_are_offered():
    async def look():
        async with Client(build_mcp_server(authenticated=False)) as client:
            return (await client.list_tools()).tools, (await client.list_resources()).resources

    tools, resources = anyio.run(look)
    assert {t.name for t in tools} == {t.__name__ for t in TOOLS}
    assert all(t.annotations.read_only_hint and t.description for t in tools)
    assert not any(word in t.name for t in tools for word in ("move", "confirm", "delete", "upload", "create"))
    assert [str(r.uri) for r in resources] == ["pharmacy://schema"]


def test_alerts_and_batches(db):
    alerts, failed = ask("inventory_alerts", days_ahead=60)
    assert not failed and [len(alerts[k]) for k in ("expired", "expiring_soon", "low_stock")] == [1, 1, 2]
    batches, _ = ask("list_batches")
    assert [b["batch_id"] for b in batches["result"]] == ["IBU-1001", "MET-5510", "AMX-2026", "IBU-9942"]


def test_recommended_batches_are_never_expired(db):
    answer, _ = ask("recommend_batches", medicine="advil", quantity=50)  # brand name; IBU-1001 has expired
    assert answer["medicine"] == "Ibuprofen" and answer["sufficient_stock"]
    assert [b["batch_id"] for b in answer["batches"]] == ["IBU-9942"]
    text, failed = ask("recommend_batches", medicine="Unobtainium", quantity=1)
    assert failed and "No medicine called" in text


def test_guidelines_come_with_their_source(db, kb):
    answer, _ = ask("search_guidelines", query="Amoxicillin storage temperature")
    assert answer["result"] and all(hit["source"] == "fda_guidelines.txt" and hit["text"] for hit in answer["result"])


def test_sql_is_guarded(db):
    answer, _ = ask("query_inventory", sql="SELECT batch_id, expiration_date FROM batches WHERE batch_id = 'AMX-2026'")
    assert answer["columns"] == ["batch_id", "expiration_date"] and answer["rows"][0][0] == "AMX-2026"
    json.dumps(answer)
    for sql in ("DELETE FROM batches", "SELECT password_hash FROM users", "SELECT 1; DROP TABLE batches", "SELECT pg_sleep(9)"):
        text, failed = ask("query_inventory", sql=sql)
        assert failed and "database" not in text.lower(), sql


def test_a_wrong_column_is_named(db):
    text, failed = ask("query_inventory", sql="SELECT colour FROM batches")
    assert failed and "colour" in text


def test_an_internal_error_says_nothing_about_the_inside(db, monkeypatch):
    from app import inventory

    monkeypatch.setattr(inventory, "list_batches", lambda session: 1 / 0)
    text, failed = ask("list_batches")
    assert failed and "logs" in text and "division" not in text


@pytest.mark.parametrize("tool, arguments", [
    ("inventory_alerts", {"days_ahead": 0}), ("recommend_batches", {"medicine": "Advil", "quantity": -5}),
    ("query_inventory", {"sql": "x" * 5000}),
])
def test_arguments_are_checked(db, tool, arguments):
    assert ask(tool, **arguments)[1]


# ------------------------------------------------------------------ over HTTP
def rpc(client, method: str, params: dict | None = None, headers: dict | None = None, host: str = "localhost"):
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                       headers={"Accept": "application/json, text/event-stream", "Host": host} | (headers or {}))


def call(client, headers, tool="list_batches", **arguments):
    return rpc(client, "tools/call", {"name": tool, "arguments": arguments}, headers)


def test_a_token_is_needed(client, viewer_headers):
    assert rpc(client, "tools/list").status_code == 401
    assert rpc(client, "tools/list", headers={"Authorization": "Bearer nonsense"}).status_code == 401
    tools = rpc(client, "tools/list", headers=viewer_headers).json()["result"]["tools"]
    assert len(tools) == len(TOOLS)


def test_calls_are_written_to_the_audit_log(client, viewer_headers, admin_headers):
    assert call(client, viewer_headers).json()["result"]["isError"] is False
    entry = next(e for e in client.get("/api/v1/admin/audit", headers=admin_headers).json() if e["action"] == "mcp_tool")
    assert entry["user"] == "vic" and entry["detail"]["tool"] == "list_batches"


def test_a_blocked_user_is_out_at_once(client, viewer_headers, db):
    from sqlalchemy import text

    assert call(client, viewer_headers).status_code == 200
    with db.begin() as conn:
        conn.execute(text("UPDATE users SET is_active = false WHERE username = 'vic'"))
    assert call(client, viewer_headers).status_code == 401


def test_unknown_hosts_are_refused(client, viewer_headers):
    assert rpc(client, "tools/list", headers=viewer_headers, host="evil.example").status_code == 421


def test_rate_limit(client, viewer_headers, settings, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "mcp_rate_limit_per_minute", 2)
    answers = [call(client, viewer_headers).json()["result"] for _ in range(3)]
    assert [a["isError"] for a in answers] == [False, False, True] and "Too many" in answers[2]["content"][0]["text"]


def test_the_rest_of_the_api_is_as_before(client):
    assert client.get("/health").status_code == 200
    missing = client.get("/nothing-here")
    assert missing.status_code == 404 and missing.json() == {"detail": "Not Found"}

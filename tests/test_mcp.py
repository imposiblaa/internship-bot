"""The MCP server (in-process and over HTTP at /mcp), the fill sheet, and the resume route."""

import json
import socket
import threading
import time

import anyio
import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp import Client

from form_fixture import read_form
from internbot import db, workflow
from internbot.autofill.service import Tools
from internbot.library import Library
from internbot.mcp_server import build_server
from internbot.web import create_app
from test_autofill import OWN_TEXT, root  # noqa: F401 - fixture

HX = {"HX-Request": "true"}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "test", "version": "0"}}}
TOOLS = {"get_profile", "get_resume", "list_inbox", "add_postings", "list_applications",
         "get_application", "fill_plan", "queue_question", "get_answer", "log_status",
         "report_email"}


def payload(result) -> dict:
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


def test_in_process_tools(root):  # noqa: F811
    async def go():
        async with Client(build_server(root)) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert names == TOOLS
            out = payload(await c.call_tool("fill_plan", {"application_id": 1,
                                                         "fields": read_form()}))
            by = {f["id"]: f for f in out["fields"]}
            assert by["email"]["value"] == "testy@example.com"
            assert by["why"]["action"] == "queued"
            err = await c.call_tool("get_application", {"application_id": 404})
            assert err.is_error and "no application #404" in err.content[0].text
            bad = await c.call_tool("fill_plan", {"application_id": 1,
                                                  "fields": [{"id": "a", "kind": "hologram"}]})
            assert bad.is_error
            assert "Never click Submit" in (c.instructions or "")
    anyio.run(go)


def test_http_mcp_guards(root):  # noqa: F811
    with TestClient(create_app(root)) as c:
        r = c.post("/mcp", json=INIT, headers=MCP_HEADERS)  # no HX-Request needed here
        assert r.status_code == 200, r.text
        assert r.json()["result"]["serverInfo"]["name"] == "internbot"
        # A cross-site page can only send "simple" bodies, and always sends its Origin.
        r = c.post("/mcp", content=json.dumps(INIT),
                   headers={**MCP_HEADERS, "Content-Type": "text/plain"})
        assert r.status_code == 415
        r = c.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Origin": "https://evil.example"})
        assert r.status_code == 403
        r = c.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Origin": "null"})
        assert r.status_code == 403
        r = c.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Origin": "http://internships"})
        assert r.status_code == 200
        r = c.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Host": "evil.example"})
        assert r.status_code == 400
        # Other POSTs still need htmx's header.
        assert c.post("/applications/1/status", data={"status": "closed"}).status_code == 403


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_real_http_client_end_to_end(root):  # noqa: F811
    """Claude Code's side of it: a streamable-HTTP MCP client against a running server."""
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(root), host="127.0.0.1", port=port,
                                           log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)

        async def go():
            async with Client(f"http://127.0.0.1:{port}/mcp") as c:
                out = payload(await c.call_tool("fill_plan", {"application_id": 1,
                                                             "fields": read_form()}))
                assert out["status"] == "waiting"
                app = payload(await c.call_tool("get_application", {"application_id": 1}))
                qid = app["questions"][0]["question_id"]
                ans = payload(await c.call_tool("get_answer", {"application_id": 1,
                                                              "question_id": qid}))
                assert ans["ready"] is False and ans["text"] is None
        anyio.run(go)
    finally:
        server.should_exit = True
        t.join(5)


def test_fill_sheet_and_resume(root):  # noqa: F811
    c = TestClient(create_app(root))
    assert "No questions queued yet" in c.get("/apply/1").text
    Tools(root).fill_plan(1, read_form())
    conn = db.connect(root / "tracker.db")
    qid = conn.execute("SELECT id FROM questions ORDER BY id").fetchone()[0]
    workflow.approve_own_text(conn, Library(root / "answers"), qid, OWN_TEXT + " <b>x</b>")
    conn.close()
    page = c.get("/apply/1").text
    assert "testy@example.com" in page and "identity.email" in page
    assert "OWN_TEXT" not in page and "Placeholder words that Colin typed himself" in page
    assert "&lt;b&gt;x&lt;/b&gt;" in page  # escaped
    assert "Not ready. Leave this field empty." in page
    assert "identity.preferred_name" in page  # missing fields are listed
    r = c.get("/resume/latest.pdf")
    assert r.status_code == 200 and r.content == b"%PDF-1.4 fake"
    assert r.headers["content-type"] == "application/pdf"
    assert c.get("/apply/99").text.count("No application #99") == 1

    ws = c.get("/applications/1").text
    assert "Last autofill: pass 1" in ws and "Social Security Number" in ws
    assert "/apply/1" in ws


def test_no_resume_404(root):  # noqa: F811
    (root / "resume" / "resume.pdf").unlink()
    assert TestClient(create_app(root)).get("/resume/latest.pdf").status_code == 404

"""App tools for Claude in Chrome: fill_plan pass 1/2, questions, answers, postings."""

import ast
import json
import shutil
from pathlib import Path

import pytest
import yaml

from form_fixture import read_form
from internbot import db, workflow
from internbot.autofill.service import Tools, ToolError
from internbot.library import Library
from internbot.models import Posting
from internbot.schemas import PostingScore

EXAMPLES = Path(__file__).parent.parent / "src" / "internbot" / "examples"
SRC = Path(__file__).parent.parent / "src" / "internbot"

# Made-up placeholder data, not Colin's.
PROFILE = {
    "identity": {"first_name": "Testy", "last_name": "McTest", "email": "testy@example.com",
                 "phone": "206-555-0100"},
    "address": {"city": "Testville", "state": "WA"},
    "education": {"school": "University of Washington", "degree": "BS",
                  "major": "Electrical & Computer Engineering", "expected_graduation": "2029-06"},
    "work_authorization": {"us_authorized": True, "requires_sponsorship_now": False,
                           "requires_sponsorship_future": False},
    "eeo": {"gender": "decline"},
}
OWN_TEXT = "Placeholder words that Colin typed himself for this test."


@pytest.fixture
def root(tmp_path) -> Path:
    r = tmp_path / "data"
    (r / "answers").mkdir(parents=True)
    (r / "resume").mkdir()
    (r / "resume" / "resume.pdf").write_bytes(b"%PDF-1.4 fake")
    (r / "profile.yaml").write_text(yaml.safe_dump(PROFILE), "utf-8")
    shutil.copy(EXAMPLES / "interests.example.yaml", r / "interests.yaml")
    conn = db.connect(r / "tracker.db")
    db.upsert_postings(conn, "t", [
        Posting(source="t", external_id="1", company="Example Robotics", title="Firmware Intern",
                url="https://example.com/jobs/1"),
        Posting(source="t", external_id="2", company="Other Co", title="Hardware Intern",
                url="https://example.com/jobs/2")], full_snapshot=False)
    db.save_score(conn, 2, PostingScore(score=85, matched_interests=[], eligibility_flags=[],
                                        reason="fits"), model=None, cost_usd=None)
    workflow.triage(conn, 1, "apply")
    conn.close()
    return r


@pytest.fixture
def tools(root) -> Tools:
    return Tools(root)


def conn_for(root):
    return db.connect(root / "tracker.db")


def test_pass1_fills_facts_and_queues_questions(tools, root):
    out = tools.fill_plan(1, read_form(), page_url="http://localhost/form")
    by = {f["id"]: f for f in out["fields"]}
    assert by["email"] == {"id": "email", "label": "Email *", "action": "fill",
                           "value": "testy@example.com", "source": "identity.email"}
    assert by["why"]["action"] == "queued" and by["project"]["action"] == "queued"
    assert by["resume"]["action"] == "upload_resume"
    assert out["resume"]["url_path"] == "/resume/latest.pdf"
    assert by["ssn"]["action"] == "ask_colin"
    assert out["status"] == "waiting"
    assert "Never click Submit" in out["rules"]
    app = tools.get_application(1)
    assert [q["prompt"] for q in app["questions"]] == [
        "Why are you interested in working at Example Robotics? (500 characters max)",
        "Describe a technical project you're proud of."]
    assert app["questions"][0]["char_limit"] == 500
    assert app["last_fill"]["pass"] == 1
    # The run log keeps labels and actions, never the typed values.
    c = conn_for(root)
    stored = c.execute("SELECT fields FROM fill_runs").fetchone()[0]
    c.close()
    assert "testy@example.com" not in stored and "Testy" not in stored
    assert json.loads(stored)[0]["action"] == "fill"


def test_pass1_twice_does_not_duplicate_questions(tools):
    tools.fill_plan(1, read_form())
    tools.fill_plan(1, read_form())
    assert len(tools.get_application(1)["questions"]) == 2
    again = tools.queue_question(1, "  Describe a technical   project you're proud of. ")
    assert again["new"] is False


def test_pass2_pastes_only_approved_answers_and_checks_fields(tools, root):
    tools.fill_plan(1, read_form())
    qs = tools.get_application(1)["questions"]
    assert tools.get_answer(1, qs[0]["question_id"]) == {
        "question_id": qs[0]["question_id"], "ready": False, "text": None,
        "next": "not ready: leave the field empty"}
    c = conn_for(root)
    workflow.approve_own_text(c, Library(root / "answers"), qs[0]["question_id"], OWN_TEXT)
    c.close()
    assert tools.get_answer(1, qs[0]["question_id"])["text"] == OWN_TEXT

    fields = read_form()
    for f in fields:
        if f["id"] == "email":
            f["current_value"] = "testy@example.com"
        if f["id"] == "first_name":
            f["current_value"] = "Wrong"
        if f["id"] == "tshirt":
            f["current_value"] = "M"  # should be blank: flagged
    out = tools.fill_plan(1, fields, pass_number=2)
    by = {f["id"]: f for f in out["fields"]}
    assert by["why"]["action"] == "paste_answer" and by["why"]["value"] == OWN_TEXT
    assert by["project"]["action"] == "queued"  # not approved yet: stays empty
    assert by["email"]["check"] == "ok"
    assert set(out["mismatches"]) == {"first_name", "tshirt"}
    assert out["status"] == "waiting"

    c = conn_for(root)
    workflow.approve_own_text(c, Library(root / "answers"), qs[1]["question_id"], OWN_TEXT + " Two.")
    c.close()
    out = tools.fill_plan(1, read_form(), pass_number=2)
    assert out["status"] == "ready" and tools.get_application(1)["all_answers_ready"]


def test_approved_answer_too_long_for_field_is_flagged(tools, root):
    tools.fill_plan(1, read_form())
    qid = tools.get_application(1)["questions"][0]["question_id"]
    c = conn_for(root)
    workflow.approve_own_text(c, Library(root / "answers"), qid, OWN_TEXT)
    c.close()
    fields = [f for f in read_form() if f["id"] == "why"]
    fields[0]["max_length"] = 10
    f = tools.fill_plan(1, fields, pass_number=2)["fields"][0]
    assert f["action"] == "leave_blank" and "value" not in f


def test_get_answer_checks_application(tools):
    tools.fill_plan(1, read_form())
    qid = tools.get_application(1)["questions"][0]["question_id"]
    with pytest.raises(ToolError):
        tools.get_answer(99, qid)
    with pytest.raises(ToolError):
        tools.get_answer(1, 999)


def test_fill_plan_errors(tools, root):
    with pytest.raises(ToolError, match="no application"):
        tools.fill_plan(42, [{"id": "a", "label": "Email"}])
    with pytest.raises(ToolError, match="invalid fields"):
        tools.fill_plan(1, [{"id": "a", "label": "Email", "kind": "hologram"}])
    (root / "profile.yaml").write_text("identity:\n  ssn_number: x\n", "utf-8")
    with pytest.raises(ToolError, match="profile.yaml"):
        tools.fill_plan(1, [{"id": "a", "label": "Email"}])


def test_get_profile_and_resume(tools, root):
    p = tools.get_profile()
    assert p["profile"]["identity"]["email"] == "testy@example.com"
    assert "identity.preferred_name" in p["missing"]
    r = tools.get_resume()
    assert r["filename"] == "resume.pdf" and r["bytes"] == len(b"%PDF-1.4 fake")
    (root / "resume" / "resume.pdf").unlink()
    with pytest.raises(ToolError):
        tools.get_resume()


def test_postings_inbox_and_status(tools, root):
    inbox = tools.list_inbox()
    assert [p["posting_id"] for p in inbox["postings"]] == [2]  # #1 already triaged
    out = tools.add_postings([{"company": "Hand Co", "title": "Embedded Intern",
                               "url": "https://app.joinhandshake.com/jobs/5"}], source="handshake")
    assert out["added"] == 1
    c = conn_for(root)
    assert c.execute("SELECT stage FROM postings WHERE source = 'handshake'").fetchone()[0] == "new"
    c.close()
    with pytest.raises(ToolError):
        tools.add_postings([{"company": "X", "title": "Y", "url": "javascript:alert(1)"}])
    with pytest.raises(ToolError):
        tools.add_postings([{"company": "X", "title": "Y", "url": "https://x", "bogus": 1}])
    assert tools.log_status(1, "submitted")["status"] == "submitted"
    with pytest.raises(ToolError):
        tools.log_status(1, "hired")
    assert tools.list_applications("submitted")["applications"][0]["application_id"] == 1


def test_autofill_never_approves():
    """Tools hand out approved text; they can't create it (PLAN §7.6)."""
    for path in (SRC / "autofill").rglob("*.py"):
        names = {n.attr if isinstance(n, ast.Attribute) else n.id
                 for n in ast.walk(ast.parse(path.read_text("utf-8")))
                 if isinstance(n, (ast.Attribute, ast.Name))}
        assert not names & {"approve_own_text", "approve_proposal", "_set_approved",
                            "record_proposal", "reopen"}, path

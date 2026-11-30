"""Applications/questions workflow, and the PLAN §7.6 invariant:
model output can't reach an approved answer without passing adapt_guard."""

import ast
import json
import re
from pathlib import Path

import pytest

from internbot import adapt_guard, db, workflow
from internbot.library import Library
from internbot.models import Posting
from internbot.schemas import parse_answer

SRC = Path(__file__).parent.parent / "src" / "internbot"

BODY = (
    "At Oldco I build a blue widget for the gadget lab. The widget uses a small gear "
    "and a long spring to move the lever. I test the widget every week and log each "
    "result in a green notebook. The lab manager likes the widget because it is cheap."
)


def write_answer(lib: Library, answer_id: str, body: str = BODY, tags=("widget",)) -> None:
    lib.root.mkdir(parents=True, exist_ok=True)
    (lib.root / f"{answer_id}.md").write_text(
        f"---\nprompt: Describe a gadget you built.\ntags: [{', '.join(tags)}]\n"
        f"words: {len(body.split())}\n---\n{body}\n", encoding="utf-8")


@pytest.fixture
def lib(tmp_path) -> Library:
    lib = Library(tmp_path / "answers")
    write_answer(lib, "widget")
    return lib


@pytest.fixture
def app_id(conn) -> int:
    db.upsert_postings(conn, "t", [Posting(source="t", external_id="1", company="Acme Robotics",
                                           title="Firmware Intern", url="https://x.example/1")],
                       full_snapshot=False)
    return workflow.triage(conn, 1, "apply")


def q_status(conn, qid):
    return conn.execute("SELECT status FROM questions WHERE id = ?", (qid,)).fetchone()[0]


def app_status(conn, aid):
    return conn.execute("SELECT status FROM applications WHERE id = ?", (aid,)).fetchone()[0]


# --- triage + applications -----------------------------------------------------

def test_triage_apply_creates_one_application(conn, app_id):
    assert workflow.triage(conn, 1, "apply") == app_id
    assert app_status(conn, app_id) == "found"


def test_skip_keeps_short_reason_only_for_skip(conn, app_id):
    workflow.triage(conn, 1, "skip", "  too   software  " + "x" * 100)
    r = conn.execute("SELECT decision, reason FROM triage WHERE posting_id = 1").fetchone()
    assert r["decision"] == "skip" and r["reason"].startswith("too software")
    assert len(r["reason"]) <= workflow.SKIP_REASON_MAX
    workflow.triage(conn, 1, "later", "ignored")
    assert conn.execute("SELECT reason FROM triage").fetchone()[0] is None


def test_bad_inputs(conn, app_id):
    with pytest.raises(workflow.WorkflowError):
        workflow.triage(conn, 1, "submit")
    with pytest.raises(workflow.WorkflowError):
        workflow.set_status(conn, app_id, "hired")
    with pytest.raises(workflow.WorkflowError):
        workflow.set_deadline(conn, app_id, "next friday")
    with pytest.raises(workflow.WorkflowError):
        workflow.add_question(conn, app_id, "   ")


def test_app_status_follows_questions(conn, lib, app_id):
    q1 = workflow.add_question(conn, app_id, "Describe a gadget.", 2000)
    assert app_status(conn, app_id) == "waiting"
    workflow.approve_own_text(conn, lib, q1, "My own words here.")
    assert app_status(conn, app_id) == "ready"
    workflow.reopen(conn, q1)
    assert app_status(conn, app_id) == "waiting"


# --- approval paths -------------------------------------------------------------

def test_own_text_approval_saves_to_library(conn, lib, app_id):
    qid = workflow.add_question(conn, app_id, "Why this team? 123456789", 500)
    assert workflow.approved_answer(conn, qid) is None
    a = workflow.approve_own_text(conn, lib, qid, "  My own words here.  ")
    assert a.new_file
    assert workflow.approved_answer(conn, qid) == "My own words here."
    saved = parse_answer(lib.path_for(a.answer_id))
    assert saved.body == "My own words here."
    assert saved.meta.written_for.startswith("Acme Robotics, Firmware Intern, ")
    assert "[number]" in saved.meta.prompt  # SSN-shaped digits in a page prompt are masked


def test_using_existing_answer_unchanged_links_it(conn, lib, app_id):
    qid = workflow.add_question(conn, app_id, "Describe a gadget.")
    a = workflow.approve_own_text(conn, lib, qid, BODY)
    assert (a.answer_id, a.new_file) == ("widget", False)


def test_char_limit_enforced(conn, lib, app_id):
    qid = workflow.add_question(conn, app_id, "Short one.", 10)
    with pytest.raises(workflow.WorkflowError, match="limit"):
        workflow.approve_own_text(conn, lib, qid, "This is more than ten characters.")
    assert q_status(conn, qid) == "open"


def test_accepted_proposal_approves_and_records_provenance(conn, lib, app_id):
    qid = workflow.add_question(conn, app_id, "Describe a gadget.")
    text = BODY.replace("At Oldco", "At Acme Robotics")
    g = adapt_guard.check([BODY], text, workflow.posting_names(conn, app_id))
    use = workflow.record_proposal(conn, qid, ["widget"], text, g)
    assert q_status(conn, qid) == "proposed"  # recorded, NOT approved
    a = workflow.approve_proposal(conn, lib, qid, use)
    assert q_status(conn, qid) == "approved" and a.new_file
    saved = parse_answer(lib.path_for(a.answer_id))
    assert saved.meta.derived_from == "widget" and saved.meta.tags == ["widget"]


def test_rejected_proposal_cannot_be_approved_even_if_db_tampered(conn, lib, app_id):
    qid = workflow.add_question(conn, app_id, "Describe a gadget.")
    text = BODY + " Purple elephants juggle seven quiet moons over a sleepy harbor town."
    g = adapt_guard.check([BODY], text)
    assert not g.accepted
    use = workflow.record_proposal(conn, qid, ["widget"], text, g)
    assert q_status(conn, qid) == "open"
    with conn:  # pretend something flipped the stored verdict
        conn.execute("UPDATE answer_uses SET accepted = 1 WHERE id = ?", (use,))
    with pytest.raises(workflow.WorkflowError, match="adapt_guard"):
        workflow.approve_proposal(conn, lib, qid, use)
    # ...and pasting the same model text into the writing box is refused too
    with pytest.raises(workflow.WorkflowError, match="rejected proposal"):
        workflow.approve_own_text(conn, lib, qid, text)
    assert q_status(conn, qid) == "open"


def test_proposal_rechecked_against_current_sources(conn, lib, app_id):
    qid = workflow.add_question(conn, app_id, "Describe a gadget.")
    g = adapt_guard.check([BODY], BODY)
    use = workflow.record_proposal(conn, qid, ["widget"], BODY, g)
    write_answer(lib, "widget", body="Completely different placeholder words now in this file.")
    with pytest.raises(workflow.WorkflowError):
        workflow.approve_proposal(conn, lib, qid, use)
    lib.path_for("widget").unlink()
    with pytest.raises(workflow.WorkflowError, match="re-check"):
        workflow.approve_proposal(conn, lib, qid, use)


def test_cannot_approve_colin_use_through_proposal_path(conn, lib, app_id):
    qid = workflow.add_question(conn, app_id, "Describe a gadget.")
    workflow.approve_own_text(conn, lib, qid, "My own words here.")
    workflow.reopen(conn, qid)
    use = conn.execute("SELECT id FROM answer_uses WHERE origin = 'colin'").fetchone()[0]
    with pytest.raises(workflow.WorkflowError, match="not an adaptation"):
        workflow.approve_proposal(conn, lib, qid, use)


def test_db_rejects_approved_status_without_text(conn, app_id):
    qid = workflow.add_question(conn, app_id, "Describe a gadget.")
    with pytest.raises(Exception):
        with conn:
            conn.execute("UPDATE questions SET status = 'approved' WHERE id = ?", (qid,))


# --- structural invariant: only workflow.approve_* can approve -----------------------

_QUESTION_WRITE = re.compile(r"\b(UPDATE|INSERT\s+(OR\s+\w+\s+)?INTO|REPLACE\s+INTO)\s+questions\b",
                             re.I)
_SETS_APPROVED = re.compile(r"status\s*=\s*'approved'", re.I)


def _strings(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node


def test_only_workflow_writes_questions_table():
    offenders = []
    for path in SRC.rglob("*.py"):
        if path.name in ("workflow.py",) or path == SRC / "db.py":
            continue
        for s in _strings(ast.parse(path.read_text("utf-8"))):
            if _QUESTION_WRITE.search(s.value):
                offenders.append(f"{path.relative_to(SRC)}:{s.lineno}")
    assert not offenders, f"question rows may only be written by workflow.py: {offenders}"


def test_only_set_approved_writes_approved_status():
    tree = ast.parse((SRC / "workflow.py").read_text("utf-8"))
    writers = set()
    for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
        for s in _strings(fn):
            if _QUESTION_WRITE.search(s.value) and _SETS_APPROVED.search(s.value):
                writers.add(fn.name)
    assert writers == {"_set_approved"}


def test_set_approved_called_only_from_the_two_approval_functions():
    callers = set()
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text("utf-8"))
        for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            for node in ast.walk(fn):
                if isinstance(node, ast.Name) and node.id == "_set_approved" or \
                        isinstance(node, ast.Attribute) and node.attr == "_set_approved":
                    callers.add(f"{path.name}:{fn.name}")
    assert callers == {"workflow.py:approve_own_text", "workflow.py:approve_proposal"}


def test_approve_proposal_runs_the_guard():
    tree = ast.parse((SRC / "workflow.py").read_text("utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
              and n.name == "approve_proposal")
    called = {n.func.id for n in ast.walk(fn) if isinstance(n, ast.Call)
              and isinstance(n.func, ast.Name)}
    assert "recheck_use" in called


def test_guard_result_round_trips_to_json():
    g = adapt_guard.check([BODY], BODY + " zip")
    d = json.loads(json.dumps(g.to_dict()))
    assert d["accepted"] is True and d["inserted"][0]["text"] == "zip"

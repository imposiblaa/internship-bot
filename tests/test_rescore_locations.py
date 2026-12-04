"""Re-score all (pipeline, CLI, web) and the Inbox's preferred-locations filter."""

import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from internbot import db, locations, pipeline, workflow
from internbot.cli import main
from internbot.config import load_interests, load_profile
from internbot.models import Posting
from internbot.schemas import Profile
from internbot.schemas.score import PostingScore
from internbot.scoring import context_hash
from internbot.web import create_app

EXAMPLES = Path(__file__).parent.parent / "src" / "internbot" / "examples"
NO_NET = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
HX = {"HX-Request": "true"}


def P(i, **kw):
    d = dict(source="s", external_id=str(i), company=f"Co{i}", title="Firmware Intern",
             url=f"https://x.example/{i}")
    d.update(kw)
    return Posting(**d)


def score(n, flags=()):
    return PostingScore(score=n, matched_interests=[], eligibility_flags=list(flags), reason="r")


def claude_says(n, flags=()):
    calls = []

    def run(cmd, stdin):
        calls.append(stdin)
        out = {"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.01,
               "structured_output": {"score": n, "matched_interests": [],
                                     "eligibility_flags": list(flags), "reason": "ok"}}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")
    run.calls = calls
    return run


# --- location matching -------------------------------------------------------------------

@pytest.mark.parametrize("posting, preferred, remote, expected", [
    (["Seattle, WA"], ["Seattle"], False, True),
    (["Seattle, Washington"], ["Seattle, WA"], False, True),
    (["Seattle, WA"], ["Seattle, Washington"], False, True),
    (["Hybrid - Seattle, WA 98101"], ["seattle wa"], False, True),
    (["Bellevue, WA, USA"], ["Bellevue"], False, True),
    (["Austin, TX", "Redmond, WA"], ["Redmond"], False, True),     # any location counts
    (["Austin, TX"], ["Seattle", "Redmond"], True, False),
    (["Remote in USA"], ["Seattle"], True, True),
    (["Remote"], ["Seattle"], False, False),                        # remote off
    (["Remote"], ["Seattle", "Remote"], False, True),               # but listed explicitly
    (["Washington, DC"], ["Washington"], False, False),             # DC isn't the state
    (["Washington, D.C."], ["Washington DC"], False, True),
    (["New York, NY"], ["NYC"], False, True),
    (["St. Louis, MO"], ["Saint Louis"], False, True),
    (["Seattleish Labs"], ["Seattle"], False, False),               # whole words only
    ([], ["Seattle"], True, False),
])
def test_location_matching(posting, preferred, remote, expected):
    assert locations.matches(posting, preferred, remote) is expected


# --- re-score all: pipeline ---------------------------------------------------------------

def test_queue_rescore_skips_applied_and_skipped(conn, interests, profile):
    db.upsert_postings(conn, "s", [P(i) for i in range(1, 6)], full_snapshot=False)
    for i, n in zip(range(1, 6), (80, 50, 70, 90, 30)):
        db.save_score(conn, i, score(n), model=None, cost_usd=None)
    workflow.triage(conn, 2, "skip", "too software")
    workflow.triage(conn, 3, "apply")
    workflow.triage(conn, 4, "later")                    # still considering: re-scored
    with conn:
        conn.execute("UPDATE postings SET active = 0 WHERE id = 5")   # taken down
    assert pipeline.rescore_candidates(conn) == 2
    assert pipeline.queue_rescore(conn) == 2
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM postings")}
    assert [i for i, r in rows.items() if r["stage"] == "queued"] == [1, 4]
    assert rows[4]["priority"] > rows[1]["priority"]     # higher old score goes first
    assert rows[1]["score_attempts"] == 0
    # old scores stay visible until replaced
    assert conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 5


def test_rescore_run_replaces_stale_flags(conn, interests, profile):
    def grad(when):
        return Profile.model_validate({**profile.model_dump(mode="json"),
                                       "education": {**profile.education.model_dump(mode="json"),
                                                     "expected_graduation": when}})
    wrong, fixed = grad("2026-06"), grad("2029-06")
    db.upsert_postings(conn, "s", [P(1), P(2)], full_snapshot=False)
    pipeline.run(conn, interests, wrong, fetch=False, client=NO_NET,
                 runner=claude_says(70, ["graduation date outside window"]))
    old_hash = conn.execute("SELECT context_hash FROM scores").fetchone()[0]
    assert old_hash == context_hash(interests, wrong)
    new_hash = context_hash(interests, fixed)
    assert new_hash != old_hash
    assert pipeline.rescore_candidates(conn, stale_hash=new_hash) == 2
    run = claude_says(75)
    rep = pipeline.run(conn, interests, fixed, fetch=False, client=NO_NET, runner=run,
                       rescore=True, limit=1)
    assert rep.requeued_all == 2 and rep.scored == 1 and rep.backlog == 1
    assert '"expected_graduation": "2029-06"' in run.calls[0]
    assert "re-score all: queued 2" in "\n".join(rep.lines())
    # the rest is picked up by the next (normal) run
    rep = pipeline.run(conn, interests, fixed, fetch=False, client=NO_NET, runner=run)
    assert rep.scored == 1 and rep.backlog == 0
    assert pipeline.rescore_candidates(conn, stale_hash=new_hash) == 0
    flags = {r[0] for r in conn.execute("SELECT eligibility_flags FROM scores")}
    assert flags == {"[]"}


# --- web ----------------------------------------------------------------------------------

@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.delenv("INTERNBOT_ALLOWED_HOSTS", raising=False)
    root = tmp_path / "data"
    root.mkdir()
    shutil.copyfile(EXAMPLES / "interests.example.yaml", root / "interests.yaml")
    shutil.copyfile(EXAMPLES / "profile.example.yaml", root / "profile.yaml")
    conn = db.connect(root / "tracker.db")
    places = {1: ["Seattle, Washington"], 2: ["Austin, TX"], 3: ["Remote in USA"],
              4: ["Boston, MA", "Bellevue, WA"], 5: ["Chicago, IL"]}
    db.upsert_postings(conn, "s", [P(i, title=f"Job {i} Intern", locations=tuple(loc))
                                   for i, loc in places.items()], full_snapshot=False)
    h = context_hash(load_interests(root), load_profile(root))
    for i, n in zip(places, (85, 80, 75, 50, 45)):
        db.save_score(conn, i, score(n), model=None, cost_usd=None, context_hash=h)
    conn.close()
    return root


@pytest.fixture
def client(data):
    with TestClient(create_app(data)) as c:
        yield c


def test_inbox_preferred_locations_filter(client):
    html = client.get("/inbox").text
    for i in range(1, 6):
        assert f"Job {i} Intern" in html                 # default view keeps everything
    assert html.count("chip pref") == 3                  # Seattle, remote, Bellevue
    html = client.get("/inbox?place=preferred").text
    assert "Job 1 Intern" in html and "Job 3 Intern" in html and "Job 4 Intern" in html
    assert "Job 2 Intern" not in html and "Job 5 Intern" not in html
    assert "2 postings elsewhere hidden" in html
    assert "Seattle, Redmond, Bellevue, Remote" in html and "+ remote" not in html


def test_inbox_filter_counts_remote_only_when_allowed(data, client):
    y = (data / "interests.yaml").read_text().replace("allow_remote: true", "allow_remote: false")
    y = y.replace("preferred: [Seattle, Redmond, Bellevue, Remote]", "preferred: [Seattle]")
    (data / "interests.yaml").write_text(y)
    html = client.get("/inbox?place=preferred").text
    assert "Job 1 Intern" in html and "Job 3 Intern" not in html


def test_stale_scores_hint_and_rescore(data, client):
    assert "changed since" not in client.get("/inbox").text
    page = client.get("/settings").text
    assert "Re-score 5 postings" in page and "hx-confirm" in page and "Claude plan" in page
    p = (data / "profile.yaml").read_text().replace("expected_graduation: null",
                                                     "expected_graduation: 2029-06")
    (data / "profile.yaml").write_text(p)
    assert "changed since <strong>5</strong>" in client.get("/inbox").text
    assert "5 postings</strong> were scored before" in client.get("/settings").text

    mgr = client.app.state.jobs
    seen = {}

    def fake(conn, interests, profile, **kw):
        seen.update(kw)
        return pipeline.RunReport(requeued_all=5, scored=5)
    mgr.pipeline_fn = fake
    assert client.post("/rescore", data={}).status_code == 403          # needs HX-Request
    r = client.post("/rescore", data={"max": "20"}, headers=HX)
    assert "5 postings queued for re-scoring" in r.text
    mgr.wait(5)
    assert seen["rescore"] is True and seen["fetch"] is False and seen["limit"] == 20
    assert mgr.last.trigger == "re-score all" and not mgr.last.error
    assert "from 1 to 1000" in client.post("/rescore", data={"max": "0"}, headers=HX).text


def test_cli_rescore_flag(data, capsys):
    assert main(["--data", str(data), "run", "--no-fetch", "--no-score", "--rescore"]) == 0
    assert "re-score all: queued 5" in capsys.readouterr().out
    conn = db.connect(data / "tracker.db")
    assert conn.execute("SELECT COUNT(*) FROM postings WHERE stage = 'queued'").fetchone()[0] == 5
    conn.close()

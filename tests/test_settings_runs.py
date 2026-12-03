"""Settings page (interests.yaml / profile.yaml), Run now, and the editable schedule."""

import asyncio
import json
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from internbot import db, jobs, pipeline, settings
from internbot.config import load_profile
from internbot.models import Posting
from internbot.web import app as web_app
from internbot.web import create_app

HX = {"HX-Request": "true"}


def P(**kw):
    d = dict(source="s", external_id="1", company="Acme", title="Firmware Intern",
             url="https://x.example/1")
    d.update(kw)
    return Posting(**d)


def form_for(name: str, root: Path, **changes) -> list[tuple[str, str]]:
    """The settings form as the page would submit it, with some fields changed."""
    values = settings.form_values(name, settings.read_text(root, name))
    values.update(changes)
    items = []
    for f in settings.FIELDS[name]:
        v = values[f.path]
        if f.kind == "bool":
            if v:
                items.append((f.path, "1"))
        elif f.kind == "multi":
            items += [(f.path, c) for c in v]
        else:
            items.append((f.path, v))
    return items


@pytest.fixture
def empty(tmp_path):
    return tmp_path / "data"


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "data"
    settings.init_data(r)
    return r


@pytest.fixture
def client(root):
    with TestClient(create_app(root)) as c:
        yield c


def post(client, url, data=None, **kw):
    headers = {**HX, **kw.pop("headers", {})}
    if isinstance(data, list):          # repeated keys (checkbox groups): encode by hand
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        return client.post(url, content=urlencode(data), headers=headers, **kw)
    return client.post(url, data=data or {}, headers=headers, **kw)


# --- first run -----------------------------------------------------------------------

def test_first_run_offers_init(empty):
    empty.mkdir()
    with TestClient(create_app(empty)) as c:
        assert "Create starter files" in c.get("/settings").text
        assert "Welcome" in c.get("/inbox").text and "/settings" in c.get("/inbox").text
        assert "Set up your preferences first" in c.get("/status").text
        assert c.post("/settings/init").status_code == 403          # needs HX-Request
        assert not (empty / "interests.yaml").exists()
        r = post(c, "/settings/init")
        assert "Created profile.yaml and interests.yaml" in r.text
        assert (empty / "interests.yaml").is_file() and (empty / "profile.yaml").is_file()
        assert (empty / "answers").is_dir()
        # a second click changes nothing
        (empty / "interests.yaml").write_text("# mine\n" + (empty / "interests.yaml").read_text())
        assert "nothing was changed" in post(c, "/settings/init").text
        assert (empty / "interests.yaml").read_text().startswith("# mine")
        assert "Run now" in c.get("/status").text


# --- form ----------------------------------------------------------------------------

def test_form_save_keeps_comments_and_refilters(root, client):
    conn = db.connect(root / "tracker.db")
    db.upsert_postings(conn, "s", [P(), P(external_id="2", company="Other Co")],
                       full_snapshot=False)
    with conn:
        conn.execute("UPDATE postings SET stage = 'queued'")
    before = (root / "interests.yaml").read_text()
    r = post(client, "/settings/interests/form", form_for(
        "interests", root, **{"deal_breakers.companies_excluded": "Acme, Foo Corp",
                              "scoring.max_postings_per_run": "40",
                              "watchlist": "Nvidia | greenhouse | nvidia"}))
    assert r.status_code == 200
    assert "Saved interests.yaml" in r.text and "Re-filtered 2 unscored postings" in r.text
    assert "1 queued for scoring, 1 dropped" in r.text
    after = (root / "interests.yaml").read_text()
    assert "max_postings_per_run: 40     # cap on Claude calls per daily run" in after
    assert "# Simplify categories: Software, Hardware" in after       # comments kept
    assert "companies_excluded: [Acme, Foo Corp]" in after
    assert "- {company: Nvidia, ats: greenhouse, slug: nvidia}" in after
    assert (root / "interests.yaml.bak").read_text() == before
    stages = dict(conn.execute("SELECT company, stage FROM postings").fetchall())
    assert stages == {"Acme": "filtered", "Other Co": "queued"}
    conn.close()


def test_form_unchanged_is_a_no_op(root, client):
    before = (root / "interests.yaml").read_text()
    r = post(client, "/settings/interests/form", form_for("interests", root))
    assert "No changes." in r.text and (root / "interests.yaml").read_text() == before
    assert not (root / "interests.yaml.bak").exists()


def test_form_schema_error_is_not_saved(root, client):
    before = (root / "interests.yaml").read_text()
    r = post(client, "/settings/interests/form", form_for(
        "interests", root, core="Bad Name: firmware", **{"scoring.max_postings_per_run": "5000"}))
    assert "Not saved" in r.text and "has-err" in r.text
    assert "less than or equal to 1000" in r.text and "should match pattern" in r.text
    assert "Bad Name: firmware" in r.text                    # what he typed stays in the box
    assert (root / "interests.yaml").read_text() == before


def test_form_parse_error_is_not_saved(root, client):
    before = (root / "interests.yaml").read_text()
    r = post(client, "/settings/interests/form",
             form_for("interests", root, watchlist="Acme | workday | acme"))
    assert "greenhouse, lever or ashby" in r.text
    assert (root / "interests.yaml").read_text() == before


def test_profile_form_quotes_yaml_lookalikes(root, client):
    r = post(client, "/settings/profile/form", form_for(
        "profile", root, **{"identity.first_name": "Test", "identity.pronouns": "yes",
                            "work_authorization.us_authorized": "yes",
                            "logistics.earliest_start": "2027-06-15",
                            "education.gpa": "3.7"}))
    assert "Saved profile.yaml" in r.text
    p = load_profile(root)
    assert p.identity.first_name == "Test" and p.identity.pronouns == "yes"
    assert p.work_authorization.us_authorized is True and p.education.gpa == 3.7
    assert str(p.logistics.earliest_start) == "2027-06-15"


def test_profile_rejects_sensitive_data(root, client):
    before = (root / "profile.yaml").read_text()
    r = post(client, "/settings/profile/form",
             form_for("profile", root, **{"identity.pronouns": "123-45-6789"}))
    assert "looks like an SSN" in r.text and (root / "profile.yaml").read_text() == before


# --- raw editor -----------------------------------------------------------------------

def test_raw_editor(root, client):
    before = (root / "interests.yaml").read_text()
    r = post(client, "/settings/interests/raw", {"text": "core: [unclosed"})
    assert "invalid YAML" in r.text and "core: [unclosed" in r.text
    r = post(client, "/settings/interests/raw", {"text": before + "\napi_key: abc\n"})
    assert "password/SSN/bank/secret" in r.text
    assert (root / "interests.yaml").read_text() == before
    new = before.replace("min_fit_score: 60", "min_fit_score: 65  # raised")
    r = post(client, "/settings/interests/raw", {"text": new.replace("\n", "\r\n")})
    assert "Saved interests.yaml" in r.text
    assert (root / "interests.yaml").read_text() == new
    assert post(client, "/settings/nope/raw", {"text": "x"}).status_code == 404


def test_broken_file_shows_errors_and_raw_editor(root, client):
    (root / "interests.yaml").write_text("version: 1\ncore: []\nseasons: []\n")
    page = client.get("/settings").text
    assert "This file has errors" in page and "core" in page
    assert 'hx-post="/settings/interests/form"' not in page     # no form on a broken file
    assert 'hx-post="/settings/interests/raw"' in page


def test_foreign_origin_is_refused(root, client):
    r = post(client, "/settings/init", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = post(client, "/settings/init", headers={"Origin": "http://internships"})
    assert r.status_code == 200


# --- Run now ------------------------------------------------------------------------

class FakePipeline:
    def __init__(self):
        self.go = threading.Event()
        self.calls = []

    def __call__(self, conn, interests, profile, **kw):
        self.calls.append(kw)
        kw["progress"]("scoring 1/3")
        assert self.go.wait(5)
        r = pipeline.RunReport(new=4, queued=3, scored=3)
        return r


def wait_until(cond, timeout=5.0):
    import time
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError("timed out")


def test_run_now_one_at_a_time(root, client):
    mgr = client.app.state.jobs
    fake = mgr.pipeline_fn = FakePipeline()
    r = post(client, "/runs", {"max": "25", "no_score": "1"})
    assert "Running" in r.text and 'hx-trigger="every 2s"' in r.text
    wait_until(lambda: fake.calls)
    assert fake.calls[0]["limit"] == 25 and fake.calls[0]["score"] is False
    assert "scoring 1/3" in client.get("/runs/panel").text
    r = post(client, "/runs", {})
    assert "already in progress" in r.text and len(fake.calls) == 1
    # saving preferences mid-run defers the refilter until the run is over
    r = post(client, "/settings/interests/form",
             form_for("interests", root, **{"scoring.stretch_min": "45"}))
    assert "re-filtered with the new settings as soon as it finishes" in r.text
    fake.go.set()
    mgr.wait(5)
    r = client.get("/runs/panel?was_running=1")
    assert r.headers.get("HX-Refresh") == "true"
    assert "Last run from the app" in r.text and "new 4, taken down 0" in r.text
    assert "No unscored postings to re-filter yet." in r.text
    assert "Run now" in client.get("/status").text


def test_run_now_validates_max(client):
    assert "from 1 to 1000" in post(client, "/runs", {"max": "abc"}).text
    assert client.app.state.jobs.current is None


def test_run_lock_blocks_a_second_process(root, client):
    mgr = client.app.state.jobs
    mgr.pipeline_fn = FakePipeline()
    with jobs.run_lock(root):
        post(client, "/runs", {})
        mgr.wait(5)
    assert "already in progress (started outside the app)" in mgr.last.error
    assert not mgr.pipeline_fn.calls


def test_run_with_broken_settings_says_so(root, client):
    (root / "interests.yaml").write_text("version: 1\n")
    post(client, "/runs", {})
    client.app.state.jobs.wait(5)
    assert "settings need fixing first" in client.get("/runs/panel").text


def test_cli_run_respects_the_lock(root, capsys):
    from internbot.cli import main
    with jobs.run_lock(root):
        assert main(["--data", str(root), "run", "--no-fetch", "--no-score"]) == 1
    assert "already in progress" in capsys.readouterr().err


# --- schedule -------------------------------------------------------------------------

def test_schedule_times_and_next():
    s = jobs.make_schedule(True, "6:30", 3)
    assert s.times() == ["06:30", "14:30", "22:30"]
    now = datetime(2027, 1, 1, 15, 0).astimezone()
    assert s.next_after(now).strftime("%H:%M") == "22:30"
    assert jobs.make_schedule(False, "07:00", 1).next_after(now) is None
    with pytest.raises(ValueError):
        jobs.make_schedule(True, "25:00", 1)
    with pytest.raises(ValueError):
        jobs.make_schedule(True, "07:00", 5)


def test_schedule_saved_in_data_dir(root, client):
    assert jobs.load_schedule(root, "07:00").from_file is False
    assert "INTERNBOT_RUN_AT" in client.get("/status").text
    r = post(client, "/schedule", {"enabled": "1", "first": "06:30", "per_day": "2"})
    assert "Saved." in r.text and "06:30, 18:30" in r.text
    assert json.loads((root / "schedule.json").read_text()) == {
        "enabled": True, "first": "06:30", "per_day": 2}
    s = jobs.load_schedule(root, "09:00")       # the file wins over INTERNBOT_RUN_AT
    assert s.from_file and s.times() == ["06:30", "18:30"]
    r = post(client, "/schedule", {"first": "06:30", "per_day": "2"})
    assert "Automatic runs are off" in r.text
    assert "HH:MM" in post(client, "/schedule", {"enabled": "1", "first": "nope"}).text
    (root / "schedule.json").write_text("{broken")
    assert jobs.load_schedule(root, "09:00").times() == ["09:00"]


def test_scheduler_picks_up_changes_without_restart(root, monkeypatch):
    clock = {"now": datetime(2027, 1, 1, 6, 0).astimezone()}

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    monkeypatch.setattr(web_app, "datetime", FakeDT)
    monkeypatch.setattr(web_app, "SCHEDULER_TICK", 0.01)
    fired = []

    class Mgr:
        def run_blocking(self, trigger):
            fired.append((clock["now"].strftime("%H:%M"), trigger))

    jobs.save_schedule(root, jobs.make_schedule(True, "07:00", 1))

    async def scenario():
        task = asyncio.create_task(web_app._scheduler(root, "07:00", Mgr()))
        await asyncio.sleep(0.05)
        assert fired == []
        clock["now"] = clock["now"].replace(hour=7, minute=0, second=1)
        await asyncio.sleep(0.05)
        assert fired == [("07:00", "scheduled")]
        # edit the schedule while it's running: 08:00 is picked up on the next tick
        jobs.save_schedule(root, jobs.make_schedule(True, "08:00", 1))
        await asyncio.sleep(0.05)
        clock["now"] = clock["now"].replace(hour=8, minute=0, second=1)
        await asyncio.sleep(0.05)
        assert fired[-1] == ("08:00", "scheduled") and len(fired) == 2
        # turned off: nothing more fires
        jobs.save_schedule(root, jobs.make_schedule(False, "08:00", 1))
        await asyncio.sleep(0.05)
        clock["now"] = clock["now"].replace(day=2)
        await asyncio.sleep(0.05)
        assert len(fired) == 2
        task.cancel()

    asyncio.run(scenario())


def test_unwritable_data_dir_is_reported(tmp_path):
    import os
    if os.geteuid() == 0:
        pytest.skip("root can write anywhere")
    ro = tmp_path / "ro"
    ro.mkdir()
    with TestClient(create_app(ro)) as c:
        ro.chmod(0o555)
        try:
            r = post(c, "/settings/init")
            assert r.status_code == 200 and "must be owned by UID/GID 1000" in r.text
        finally:
            ro.chmod(0o755)

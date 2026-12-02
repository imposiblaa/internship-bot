"""Fill a scratch data dir with made-up postings, applications, questions and Phase 4
data, to look at every screen of Answer Studio. Never point this at your real data/.

    uv run python scripts/seed_demo.py /tmp/internbot-demo
    uv run internbot --data /tmp/internbot-demo serve --no-scheduler
"""

from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

from internbot import cli, db, workflow
from internbot.library import Library
from internbot.models import Posting
from internbot.schemas.score import PostingScore

POSTINGS = [
    ("Northwind Robotics", "Embedded Firmware Intern (Summer 2027)", 91, ["embedded-firmware"], [], "Seattle, WA"),
    ("Contoso Silicon", "FPGA Design Intern", 88, ["fpga-digital-design"], ["juniors only"], "Redmond, WA"),
    ("Fabrikam Labs", "Hardware Validation Intern", 82, ["hardware-test-validation"], [], "Bellevue, WA"),
    ("Tailspin Audio", "Audio DSP Firmware Intern", 74, ["audio-dsp", "embedded-firmware"], [], "Remote"),
    ("Litware Systems", "Linux Kernel Intern", 69, ["linux-systems"], ["must be declared ECE"], "Portland, OR"),
    ("Adatum Networks", "Network Infrastructure Intern", 58, ["it-infra-networking"], [], "Seattle, WA"),
    ("Wingtip Controls", "Controls Engineering Intern", 52, ["controls"], ["US citizenship required"], "Everett, WA"),
    ("Proseware", "Test Automation Intern", 47, ["hardware-test-validation"], [], "San Jose, CA"),
    ("Woodgrove", "Sales Engineering Intern", 37, [], [], "Chicago, IL"),
    ("Margie's Travel", "IT Support Intern", 34, ["it-infra-networking"], [], "Tacoma, WA"),
    ("Blue Yonder Air", "Avionics Software Intern", 66, ["embedded-firmware"], ["requires security clearance"], "Renton, WA"),
    ("Coho Vineyard Tech", "Sales Ops Intern", 22, [], [], "Napa, CA"),
    ("Lucerne Publishing", "Marketing Intern", 12, [], [], "New York, NY"),
    ("Alpine Ski House Tech", "Firmware Engineering Intern", 86, ["embedded-firmware"], [], "Seattle, WA"),
    ("Graphic Design Institute", "ASIC Verification Intern", 79, ["fpga-digital-design", "hardware-test-validation"], ["juniors only"], "Hillsboro, OR"),
    ("Humongous Insurance Labs", "Systems Software Intern (Linux)", 71, ["linux-systems"], [], "Remote"),
    ("Southridge Video", "Audio Hardware Test Intern", 63, ["audio-dsp", "hardware-test-validation"], [], "Kirkland, WA"),
]
REASONS = {"Alpine Ski House Tech": "Bare-metal firmware on ARM MCUs, board bring-up; squarely core.",
           "Graphic Design Institute": "UVM/SystemVerilog verification of ASIC blocks; digital design plus test.",
           "Northwind Robotics": "Embedded team, STM32 and RTOS work; strong core match.",
           "Contoso Silicon": "RTL design and FPGA prototyping; centered on digital design."}
ANSWER = ("Placeholder answer text for the demo. Lorem ipsum project widget: the board would not "
          "boot, so the demo person traced the reset line with a scope and fixed a pull-up. "
          "It is not anyone's real answer.")


def main(root: Path) -> None:
    cli.cmd_init(root)
    conn = db.connect(root / "tracker.db")
    ps = [Posting(source="demo", external_id=str(i), company=c, title=t,
                  url=f"https://jobs.example/{i}", locations=(loc,), terms=("Summer 2027",),
                  description=f"Made-up posting {i} for the demo. Firmware, FPGA, KiCad, Linux.",
                  posted_at=(date.today() - timedelta(days=i)).isoformat())
          for i, (c, t, *_r, loc) in enumerate(POSTINGS, 1)]
    db.upsert_postings(conn, "demo", ps, full_snapshot=False)
    ids = {}
    for i, (c, t, score, mi, fl, _loc) in enumerate(POSTINGS, 1):
        ids[c] = i
        db.save_score(conn, i, PostingScore(score=score, matched_interests=mi, eligibility_flags=fl,
                                            reason=REASONS.get(c, f"Fit with {', '.join(mi) or 'nothing listed'}.")),
                      model="haiku", cost_usd=0.004)
    for c, why in [("Woodgrove", "sales"), ("Coho Vineyard Tech", "sales"), ("Lucerne Publishing", "marketing"),
                   ("Margie's Travel", "")]:
        workflow.triage(conn, ids[c], "skip", why)
    workflow.triage(conn, ids["Litware Systems"], "later")

    lib = Library(root / "answers")
    lib.create(base_id="demo-project", body=ANSWER, prompt="Describe a technical project you're proud of.",
               tags=["project", "debugging", "hardware"], written_for="Demo Co, Intern, 2026-11")

    apps = {}
    for c, status, days in [("Northwind Robotics", "found", 2), ("Contoso Silicon", "found", 6),
                            ("Fabrikam Labs", "found", 12), ("Tailspin Audio", "found", None),
                            ("Blue Yonder Air", "submitted", None), ("Proseware", "interview", None)]:
        aid = workflow.triage(conn, ids[c], "apply")
        apps[c] = aid
        if days is not None:
            workflow.set_deadline(conn, aid, (date.today() + timedelta(days=days)).isoformat())
        if status != "found":
            workflow.set_status(conn, aid, status)
    a = apps["Northwind Robotics"]
    workflow.add_question(conn, a, "Describe a technical project you're proud of. What was your role?", 1500)
    workflow.add_question(conn, a, "Why do you want to intern at Northwind Robotics?", 600)
    workflow.add_question(conn, apps["Contoso Silicon"], "Tell us about a project you built outside of class.", 800)
    workflow.add_question(conn, apps["Contoso Silicon"], "Describe a time you worked through a conflict on a team.", 1000)
    q = workflow.add_question(conn, apps["Fabrikam Labs"], "Tell us about a hardware project you're proud of.", 500)
    workflow.approve_own_text(conn, lib, q, ANSWER[:480])
    workflow.add_question(conn, apps["Tailspin Audio"], "What do you hope to learn this summer?", 400)
    workflow.set_status(conn, apps["Fabrikam Labs"], "ready")

    now = db.now()
    with conn:
        conn.execute("INSERT INTO email_events (message_id, received_at, sender, subject, snippet, kind, "
                     "application_id, suggested_status, created_at) VALUES "
                     "('demo-1', ?, 'Blue Yonder Air Recruiting <no-reply@jobs.example>', "
                     "'Next steps: interview for Avionics Software Intern', "
                     "'We would like to schedule an interview with you...', 'interview', ?, 'interview', ?)",
                     (now, apps["Blue Yonder Air"], now))
        conn.execute("INSERT INTO email_events (message_id, received_at, sender, subject, snippet, kind, "
                     "application_id, suggested_status, created_at) VALUES "
                     "('demo-2', ?, 'Proseware Talent <talent@jobs.example>', 'Your application to Proseware', "
                     "'Unfortunately we have decided to move forward with other candidates...', 'rejection', ?, "
                     "'closed', ?)", (now, apps["Proseware"], now))
        for p in [("add", "deal_breakers.title_terms", "sales", "Two skips said sales; both titles had Sales.",
                   [ids["Woodgrove"], ids["Coho Vineyard Tech"]]),
                  ("add", "deal_breakers.categories_excluded", "Marketing", "Skipped as marketing.",
                   [ids["Lucerne Publishing"]])]:
            conn.execute("INSERT INTO tuning_proposals (batch, op, path, value, why, evidence, cost_usd, "
                         "created_at) VALUES (?, ?, ?, ?, ?, ?, 0.01, ?)", (now, *p[:4], json.dumps(p[4]), now))
        pts = [{"text": "warehouse robot fleet, in-house motor controllers", "kind": "team", "source_url": "https://example.com/a"},
               {"text": "new Seattle hardware lab opened this fall", "kind": "news", "source_url": "https://example.com/b"},
               {"text": "STM32 and Zephyr RTOS on drive boards", "kind": "tech", "source_url": "https://example.com/c"},
               {"text": "safety reviews before every field test", "kind": "values", "source_url": "https://example.com/d"}]
        conn.execute("INSERT INTO company_research (company_key, company, depth, status, points, cost_usd, "
                     "created_at, finished_at) VALUES ('northwind robotics', 'Northwind Robotics', 'light', 'done', "
                     "?, 0.31, ?, ?)", (json.dumps(pts), now, now))
        for d, scored, new, err, fetched in [
                (3, 41, 64, None, {"simplify": "2310 listings, 64 new", "greenhouse:northwind": "3 internships, 1 new"}),
                (2, 18, 22, None, {"simplify": "2318 listings, 22 new", "greenhouse:northwind": "3 internships, 0 new"}),
                (1, 9, 11, None, {"simplify": "unchanged since last run", "lever:litware": "ERROR HTTP 503"}),
                (0, 12, 15, None, {"simplify": "2331 listings, 15 new", "greenhouse:northwind": "4 internships, 1 new"})]:
            ts = (date.today() - timedelta(days=d)).isoformat() + "T15:00:00+00:00"
            conn.execute("INSERT INTO runs (started_at, finished_at, fetched, new, queued, scored, cost_usd, "
                         "backlog, error) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
                         (ts, ts, json.dumps(fetched), new, scored, scored, scored * 0.004, err))
    db.record_fetch(conn, "lever:litware", error="HTTP 503")
    conn.close()
    (root / "resume" / "projects.md").write_text(
        "# Projects (demo)\n\n## FPGA VGA driver\nPlaceholder notes.\n\n## Home NAS build\nPlaceholder.\n\n"
        "## Pi audio setup\nPlaceholder.\n", encoding="utf-8")
    print(f"demo data in {root}")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/internbot-demo").resolve())

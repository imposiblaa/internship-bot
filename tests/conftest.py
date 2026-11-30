from pathlib import Path

import pytest
import yaml

from internbot import db
from internbot.schemas import Interests, Profile

EXAMPLES = Path(__file__).parent.parent / "src" / "internbot" / "examples"


@pytest.fixture
def interests() -> Interests:
    d = yaml.safe_load((EXAMPLES / "interests.example.yaml").read_text("utf-8"))
    d["watchlist"] = [
        {"company": "GH Co", "ats": "greenhouse", "slug": "ghco"},
        {"company": "Lever Co", "ats": "lever", "slug": "leverco"},
        {"company": "Ashby Co", "ats": "ashby", "slug": "ashbyco"},
    ]
    return Interests.model_validate(d)


@pytest.fixture
def profile() -> Profile:
    return Profile.model_validate({
        "identity": {"first_name": "Test", "email": "test@example.com", "phone": "206-555-0100"},
        "address": {"street": "1 Secret St"},
        "education": {"major": "ECE", "major_status": "intended", "class_standing": "sophomore",
                      "expected_graduation": "2029-06"},
        "work_authorization": {"requires_sponsorship_now": False},
    })


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "tracker.db")
    yield c
    c.close()

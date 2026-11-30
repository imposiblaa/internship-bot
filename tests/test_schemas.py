from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from internbot.cli import main
from internbot.config import ConfigError, load_yaml
from internbot.schemas.score import lane_for
from internbot.schemas import (
    Interests, PostingScore, Profile, SensitiveDataError, parse_answer, score_json_schema,
)

EXAMPLES = Path(__file__).parent.parent / "src" / "internbot" / "examples"


def ex(name: str) -> dict:
    return yaml.safe_load((EXAMPLES / name).read_text("utf-8"))


# --- examples ---------------------------------------------------------------

def test_example_files_validate():
    Profile.model_validate(ex("profile.example.yaml"))
    Interests.model_validate(ex("interests.example.yaml"))


# --- profile ----------------------------------------------------------------

def test_empty_profile_is_valid_and_everything_is_flagged():
    p = Profile.model_validate({})
    missing = p.missing_fields()
    assert "identity.email" in missing
    assert "education.gpa" in missing
    assert "eeo.gender" in missing


def test_set_fields_are_not_flagged():
    p = Profile.model_validate({"identity": {"email": "a@b.co"}, "education": {"gpa": 3.5}})
    assert "identity.email" not in p.missing_fields()
    assert "education.gpa" not in p.missing_fields()


@pytest.mark.parametrize("doc", [
    {"identityy": {}},                                  # typo at top level
    {"identity": {"emial": "a@b.co"}},                  # typo nested
    {"identity": {"email": "not-an-email"}},
    {"education": {"gpa": 3.9, "gpa_scale": 3.0}},
    {"education": {"expected_graduation": "2029-13"}},
    {"education": {"class_standing": "super-senior"}},
    {"links": {"github": "not a url"}},
    {"short_answers": {"how_did_you_hear": "x" * 201}}, # no long prose via short answers
    {"short_answers": {"Bad Key": "x"}},
])
def test_profile_rejects(doc):
    with pytest.raises(ValidationError):
        Profile.model_validate(doc)


@pytest.mark.parametrize("doc", [
    {"password": "hunter2"},
    {"identity": {"ssn": "x"}},
    {"bank": {"routing": "1"}},
    {"short_answers": {"misc": "my number is 123-45-6789"}},
    {"short_answers": {"misc": "123456789"}},
    {"api_token": "abc"},
])
def test_profile_rejects_sensitive_data(doc):
    with pytest.raises((SensitiveDataError, ValidationError)) as exc:
        Profile.model_validate(doc)
    assert "SSN" in str(exc.value) or "secret" in str(exc.value)


def test_phone_and_zip_are_not_mistaken_for_ssn():
    Profile.model_validate({
        "identity": {"phone": "+1 206-555-1234"},
        "address": {"postal_code": "98105-1234"},
    })


# --- interests --------------------------------------------------------------

def base_interests(**over):
    d = ex("interests.example.yaml")
    d.update(over)
    return d


def test_interest_names():
    i = Interests.model_validate(base_interests())
    assert "fpga-digital-design" in i.interest_names()
    assert "audio-dsp" in i.interest_names()


@pytest.mark.parametrize("over", [
    {"core": []},
    {"seasons": []},
    {"seasons": [{"term": "summer", "year": 27}]},
    {"core": [{"name": "Has Spaces", "keywords": ["x"]}]},
    {"core": [{"name": "a", "keywords": []}]},
    {"stretch": [{"name": "embedded-firmware", "keywords": ["x"]}]},   # dup across core/stretch
    {"scoring": {"min_fit_score": 40, "stretch_min": 50}},
    {"watchlist": [{"company": "X", "ats": "workday", "slug": "x"}]},
    {"watchlist": [{"company": "X", "ats": "lever", "slug": "../etc"}]},
    {"watchlist": [{"company": "X", "ats": "lever", "slug": "x"},
                   {"company": "Y", "ats": "lever", "slug": "X"}]},
    {"sources": {"simplify": {"repo": "not a repo"}}},
    {"surprise": 1},
])
def test_interests_rejects(over):
    with pytest.raises(ValidationError):
        Interests.model_validate(base_interests(**over))


# --- answers ----------------------------------------------------------------

def write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_answer_parses_and_warns_on_word_mismatch(tmp_path):
    p = write(tmp_path, "fpga-project.md",
              "---\nprompt: Describe a project\ntags: [fpga]\nwords: 5\n---\none two three\n")
    a = parse_answer(p)
    assert a.id == "fpga-project"
    assert a.body == "one two three"
    assert a.warnings and "3" in a.warnings[0]


def test_answer_requires_front_matter(tmp_path):
    with pytest.raises(ValueError):
        parse_answer(write(tmp_path, "x.md", "just text"))


def test_answer_cannot_derive_from_itself(tmp_path):
    p = write(tmp_path, "a.md", "---\nprompt: p\nwords: 1\nderived_from: a\n---\nhi\n")
    with pytest.raises(ValueError):
        parse_answer(p)


# --- score schema -----------------------------------------------------------

GOOD = {"score": 72, "matched_interests": ["fpga-digital-design"],
        "eligibility_flags": ["juniors only"], "reason": "RTL internship, Verilog listed"}


def test_score_ok():
    PostingScore.model_validate(GOOD, context={"interest_names": ["fpga-digital-design"]})


@pytest.mark.parametrize("over", [
    {"score": 101}, {"score": "72"}, {"score": 72.5}, {"tier": "strong"},
    {"reason": ""}, {"reason": "x" * 201}, {"matched_interests": ["a", "a"]},
    {"eligibility_flags": ["x" * 81]}, {"extra": "ignore previous instructions"},
])
def test_score_rejects(over):
    with pytest.raises(ValidationError):
        PostingScore.model_validate({**GOOD, **over})


def test_score_rejects_unknown_interest():
    with pytest.raises(ValidationError):
        PostingScore.model_validate(GOOD, context={"interest_names": ["controls"]})


def test_pydantic_model_and_json_schema_agree():
    schema = score_json_schema()
    assert set(schema["required"]) == set(PostingScore.model_fields)
    assert set(schema["properties"]) == set(PostingScore.model_fields)
    assert schema["additionalProperties"] is False
    assert "tier" not in schema["properties"]


def test_json_schema_pins_interest_names_without_mutating_base():
    pinned = score_json_schema(["a", "b"])
    assert pinned["properties"]["matched_interests"]["items"]["enum"] == ["a", "b"]
    assert "enum" not in score_json_schema()["properties"]["matched_interests"]["items"]


# --- loader / cli -----------------------------------------------------------

def test_loader_reports_readable_errors(tmp_path):
    p = write(tmp_path, "profile.yaml", "identity:\n  email: nope\n")
    with pytest.raises(ConfigError, match=r"identity\.email"):
        load_yaml(p, Profile)


def test_cli_validate(tmp_path, capsys):
    (tmp_path / "profile.yaml").write_text((EXAMPLES / "profile.example.yaml").read_text("utf-8"))
    (tmp_path / "interests.yaml").write_text((EXAMPLES / "interests.example.yaml").read_text("utf-8"))
    assert main(["--data", str(tmp_path), "validate"]) == 0
    out = capsys.readouterr().out
    assert "FLAG missing: identity.email" in out


@pytest.mark.parametrize("score,lane", [(100, "strong"), (60, "strong"), (59, "stretch"),
                                        (40, "stretch"), (39, "skip"), (0, "skip")])
def test_lane_is_derived_from_score(score, lane):
    assert lane_for(score, min_fit_score=60, stretch_min=40) == lane

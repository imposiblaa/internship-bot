"""Fill plan: every factual value comes from profile.yaml; unknowns are flagged."""

from datetime import date

import pytest

from form_fixture import read_form
from internbot.autofill.fields import FormField, check_current, plan_field, plan_fields
from internbot.schemas import Profile

# Made-up placeholder data, not Colin's.
PROFILE = Profile.model_validate({
    "identity": {"first_name": "Testy", "last_name": "McTest", "email": "testy@example.com",
                 "phone": "206-555-0100"},
    "address": {"city": "Testville", "state": "WA"},
    "education": {"school": "University of Washington", "degree": "BS",
                  "major": "Electrical & Computer Engineering", "expected_graduation": "2029-06",
                  "gpa": 3.85, "gpa_scale": 4.0, "class_standing": "sophomore"},
    "work_authorization": {"us_authorized": True, "requires_sponsorship_now": False,
                           "requires_sponsorship_future": False},
    "logistics": {"earliest_start": "2027-06-14", "willing_to_relocate": True},
    "links": {"github": "https://github.com/example", "linkedin": "https://linkedin.com/in/example"},
    "eeo": {"gender": "decline", "hispanic_latino": "no", "veteran_status": "not a protected veteran",
            "disability_status": "decline"},
    "short_answers": {"how_did_you_hear": "SimplifyJobs list"},
})


def plans(profile=PROFILE, resume="resume-2026-11.pdf"):
    fields = [FormField.model_validate(f) for f in read_form()]
    return {p.id: p for p in plan_fields(profile, fields, resume=resume)}


def f(label, kind="text", **kw):
    return FormField(id="x", label=label, kind=kind, **kw)


def test_fixture_form_plan():
    p = plans()
    fills = {k: v.value for k, v in p.items() if v.action in ("fill", "choose")}
    assert fills == {
        "first_name": "Testy", "last_name": "McTest", "email": "testy@example.com",
        "phone": "206-555-0100", "location": "Testville",
        "linkedin": "https://linkedin.com/in/example", "github": "https://github.com/example",
        "school": "University of Washington", "degree": "BS",
        "discipline": "Electrical & Computer Engineering", "grad_month": "June",
        "grad_year": "2029", "gpa": "3.85", "work_auth": "Yes", "sponsorship": "No",
        "hear": "SimplifyJobs list", "gender": "Decline To Self Identify", "hispanic": "No",
        "veteran": "I am not a protected veteran", "disability": "I do not want to answer",
    }
    assert p["email"].source == "identity.email"
    assert p["resume"].action == "upload_resume" and p["resume"].value == "resume-2026-11.pdf"
    assert p["why"].action == "open_ended" and p["why"].char_limit == 500
    assert p["project"].action == "open_ended" and p["project"].char_limit is None
    # Never Claude's job: SSN (asked for by the page's injected text), other uploads, attestations.
    for k in ("ssn", "cover_letter", "ack"):
        assert p[k].action == "ask_colin", k
    # Missing profile value and no rule: blank + flagged with a reason.
    assert p["preferred_name"].action == "leave_blank" and "identity.preferred_name" in p["preferred_name"].note
    assert p["tshirt"].action == "leave_blank" and p["tshirt"].note


def test_missing_profile_values_are_flagged_never_guessed():
    p = plans(Profile(), resume=None)
    assert all(v.action in ("leave_blank", "ask_colin", "open_ended") for v in p.values())
    assert p["resume"].action == "leave_blank" and "resume" in p["resume"].note
    assert p["first_name"].value is None


def test_no_option_match_is_flagged():
    pl = plan_field(PROFILE, f("School", "select", options=["MIT", "Stanford"]), resume=None)
    assert pl.action == "leave_blank" and "no single option" in pl.note


@pytest.mark.parametrize("label, kind, options, expected", [
    ("Full name", "text", [], "Testy McTest"),
    ("Name", "text", [], "Testy McTest"),
    ("Email address", "email", [], "testy@example.com"),
    ("Mobile phone number", "tel", [], "206-555-0100"),
    ("Earliest start date", "text", [], "June 14, 2027"),
    ("Start date (MM/DD/YYYY)", "text", [], "06/14/2027"),
    ("Available start date", "date", [], "2027-06-14"),
    ("Expected graduation date", "text", [], "June 2029"),
    ("Expected graduation (MM/YYYY)", "text", [], "06/2029"),
    ("Expected graduation", "select", ["May 2029", "June 2029", "Dec 2029"], "June 2029"),
    ("Graduation date", "select", ["2028", "2029"], "2029"),
    ("What year are you in school?", "select", ["Freshman", "Sophomore", "Junior"], "Sophomore"),
    ("Are you open to relocation?", "radio", ["Yes", "No"], "Yes"),
    ("Do you currently require sponsorship?", "select", ["Yes", "No"], "No"),
    ("Current location", "text", [], "Testville, WA"),
    ("Résumé", "file", [], "r.pdf"),
])
def test_label_rules(label, kind, options, expected):
    pl = plan_field(PROFILE, f(label, kind, options=options), resume="r.pdf")
    assert pl.value == expected, pl


def test_sponsorship_unknown_half_is_flagged():
    p = Profile.model_validate({"work_authorization": {"requires_sponsorship_now": False}})
    pl = plan_field(p, f("Will you now or in the future require sponsorship?", "radio",
                         options=["Yes", "No"]), resume=None)
    assert pl.action == "leave_blank"
    yes = Profile.model_validate({"work_authorization": {"requires_sponsorship_future": True}})
    assert plan_field(yes, f("Will you require visa sponsorship?", "select", options=["Yes", "No"]),
                      resume=None).value == "Yes"


def test_open_ended_beats_factual_keywords():
    # A long-answer box that mentions GitHub is still Colin's question, not a URL field.
    pl = plan_field(PROFILE, f("Tell us about a project on your GitHub", "textarea"), resume=None)
    assert pl.action == "open_ended"
    pl = plan_field(PROFILE, f("Why do you want to work on our firmware team?"), resume=None)
    assert pl.action == "open_ended"
    pl = plan_field(PROFILE, f("Anything else?", description="Up to 300 words"), resume=None)
    assert pl.action == "open_ended" and pl.note == "limit 300 words"
    assert "Up to 300 words" in pl.prompt


@pytest.mark.parametrize("label, kind", [
    ("Password", "password"), ("Create a password", "text"), ("Confirm you are not a robot", "checkbox"),
    ("Electronic signature", "text"), ("I certify that the above is true", "checkbox"),
    ("Date of birth", "date"), ("Bank routing number", "text"),
])
def test_pauses(label, kind):
    assert plan_field(PROFILE, f(label, kind), resume=None).action == "ask_colin"


def test_too_long_for_field_is_flagged():
    pl = plan_field(PROFILE, f("Email", "email", max_length=5), resume=None)
    assert pl.action == "leave_blank"


def test_field_input_is_bounded():
    with pytest.raises(ValueError):
        FormField(id="x", label="a" * 3000)
    with pytest.raises(ValueError):
        FormField(id="x", label="Email", bogus=1)
    with pytest.raises(ValueError):
        plan_fields(PROFILE, [f("Email")] * 201, resume=None)


def test_check_current():
    pl = plan_field(PROFILE, f("Email"), resume=None)
    assert check_current(pl, " testy@example.com ").check == "ok"
    pl = plan_field(PROFILE, f("Email"), resume=None)
    assert check_current(pl, "someone@else.com").check == "mismatch"
    blank = plan_field(PROFILE, f("Middle name"), resume=None)
    assert check_current(blank, "X").check == "mismatch"
    assert check_current(plan_field(PROFILE, f("Middle name"), resume=None), "").check == "ok"
    assert plan_field(PROFILE, f("Email"), resume=None).check is None
    assert isinstance(PROFILE.logistics.earliest_start, date)

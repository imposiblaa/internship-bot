"""EEO / choice matcher: one confident option or None (leave blank and flag)."""

import pytest

from internbot.autofill.choice import is_decline, match_exact, match_option

GENDER_GH = ["Male", "Female", "Decline To Self Identify"]
GENDER_ASHBY = ["Man", "Woman", "Non-binary", "I prefer not to say"]
GENDER_TRANS = ["Man", "Woman", "Transgender man", "Transgender woman", "Non-binary"]
RACE_GH = [
    "American Indian or Alaskan Native", "Asian", "Black or African American",
    "Hispanic or Latino", "White", "Native Hawaiian or Other Pacific Islander",
    "Two or More Races", "Decline To Self Identify",
]
RACE_LONG = [
    "Asian (Not Hispanic or Latino)", "White (Not Hispanic or Latino)",
    "Black or African American (Not Hispanic or Latino)", "Hispanic or Latino",
    "Two or More Races (Not Hispanic or Latino)", "I don't wish to answer",
]
VETERAN_GH = [
    "I am not a protected veteran",
    "I identify as one or more of the classifications of protected veteran",
    "I don't wish to answer",
]
DISABILITY = [
    "Yes, I have a disability (or previously had a disability)",
    "No, I do not have a disability and have not had one in the past",
    "I do not want to answer",
]
YES_NO = ["Yes", "No"]
YES_NO_LONG = ["Yes, I am authorized to work in the US", "No, I am not authorized"]
HISPANIC = ["Yes", "No", "Decline to self-identify"]


@pytest.mark.parametrize("value, options, expected", [
    # decline wordings
    ("decline", GENDER_GH, "Decline To Self Identify"),
    ("decline", GENDER_ASHBY, "I prefer not to say"),
    ("decline", VETERAN_GH, "I don't wish to answer"),
    ("decline", DISABILITY, "I do not want to answer"),
    ("decline", HISPANIC, "Decline to self-identify"),
    ("Decline", ["Prefer not to answer", "Yes", "No"], "Prefer not to answer"),
    ("decline", ["I choose not to disclose", "Male"], "I choose not to disclose"),
    # gender synonyms (female contains "male": token match, not substring)
    ("Male", GENDER_ASHBY, "Man"),
    ("female", GENDER_ASHBY, "Woman"),
    ("Woman", GENDER_GH, "Female"),
    ("Male", GENDER_GH, "Male"),
    ("non-binary", GENDER_ASHBY, "Non-binary"),
    ("Man", GENDER_TRANS, "Man"),
    # race
    ("Asian", RACE_GH, "Asian"),
    ("Asian", RACE_LONG, "Asian (Not Hispanic or Latino)"),
    ("white", RACE_LONG, "White (Not Hispanic or Latino)"),
    ("Black", RACE_GH, "Black or African American"),
    ("Two or more races", RACE_LONG, "Two or More Races (Not Hispanic or Latino)"),
    # yes/no from booleans and strings
    (True, YES_NO, "Yes"),
    (False, YES_NO, "No"),
    (True, YES_NO_LONG, "Yes, I am authorized to work in the US"),
    (False, YES_NO_LONG, "No, I am not authorized"),
    ("no", DISABILITY, "No, I do not have a disability and have not had one in the past"),
    ("no", HISPANIC, "No"),
    (False, ["True", "False"], "False"),
    # veteran: negation must match
    ("not a protected veteran", VETERAN_GH, "I am not a protected veteran"),
    ("I am not a veteran", VETERAN_GH, "I am not a protected veteran"),
    # small typo
    ("Decline To Self Identfy", GENDER_GH, "Decline To Self Identify"),
])
def test_matches(value, options, expected):
    assert match_option(value, options) == expected


@pytest.mark.parametrize("value, options", [
    (None, YES_NO),
    ("", YES_NO),
    ("Asian", []),
    # ambiguous: two decline options
    ("decline", ["Decline to answer", "Prefer not to say", "Yes"]),
    # no yes/no style option at all
    (True, VETERAN_GH),
    # "protected veteran" (positive) must not pick the "not a protected veteran" option
    ("I am a protected veteran", ["I am not a protected veteran", "I don't wish to answer"]),
    # value not offered
    ("Asian", ["White", "Black or African American"]),
    # two plausible
    ("Native", ["Native Hawaiian or Other Pacific Islander", "American Indian or Alaska Native"]),
    ("Man", ["Transgender man", "Cisgender man"]),
    # yes/no where two options start with yes
    (True, ["Yes", "Yes, with sponsorship", "No"]),
])
def test_no_confident_match(value, options):
    assert match_option(value, options) is None


def test_is_decline():
    assert is_decline("I don’t wish to answer")  # curly apostrophe
    assert is_decline("Decline to self-identify")
    assert not is_decline("No, I do not have a disability")
    assert not is_decline("I am not a protected veteran")


def test_match_exact():
    opts = ["2027", "2028", "2029", "2030"]
    assert match_exact(["June 2029", "2029"], opts) == "2029"
    assert match_exact(["June 2029"], ["May 2029", "June 2029"]) == "June 2029"
    assert match_exact(["Spring 2029"], opts) is None
    assert match_exact(["2029", "June 2029"], ["2029", "June 2029"]) is None  # two hits

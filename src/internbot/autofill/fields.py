"""Decide what goes in each field of an application form (PLAN "Autofill", pass 1 and 2).

Claude in Chrome reads the form and sends each field's label, kind and options
here. This module answers, in code, what to do with it:

  fill / choose / set_checkbox   a value taken ONLY from profile.yaml
  upload_resume                  the current resume PDF
  open_ended                     a long question for Colin (the caller queues it)
  leave_blank                    no profile value, or no option matches: flag it
  ask_colin                      passwords, CAPTCHAs, signatures, attestations,
                                 accounts, other uploads: not Claude's job

So the browser agent never decides a factual value itself, and an unknown
field is flagged, never guessed. Labels and options are untrusted page text:
they are only pattern-matched here, never followed.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..schemas.profile import Profile
from .choice import match_exact, match_option, norm

Kind = Literal["text", "email", "tel", "url", "number", "date", "textarea", "select", "radio",
               "checkbox", "checkbox_group", "file", "password", "other"]
Action = Literal["fill", "choose", "set_checkbox", "upload_resume", "open_ended", "paste_answer",
                 "queued", "leave_blank", "ask_colin"]

MAX_FIELDS = 200
TEXT_KINDS = {"text", "email", "tel", "url", "number", "date", "other"}
CHOICE_KINDS = {"select", "radio", "checkbox_group"}


class FormField(BaseModel):
    """One field as Claude read it off the page. All text is untrusted."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: Annotated[str, Field(min_length=1, max_length=200)]  # Claude's own handle for the field
    label: Annotated[str, Field(max_length=2000)] = ""
    kind: Kind = "text"
    options: Annotated[list[Annotated[str, Field(max_length=500)]], Field(max_length=300)] = []
    description: Annotated[str, Field(max_length=4000)] | None = None  # help text under the label
    max_length: Annotated[int, Field(gt=0)] | None = None
    required: bool = False
    # Pass 2 only: what the field holds now, to check it against the profile/answers.
    current_value: Annotated[str, Field(max_length=20000)] | None = None


@dataclass
class FieldPlan:
    id: str
    label: str
    action: Action
    value: str | None = None  # exactly what to type / which option to pick
    source: str | None = None  # profile path, resume file, or "question #n"
    note: str | None = None  # why it's flagged or paused
    question_id: int | None = None
    prompt: str | None = None  # open_ended: the question text to queue
    char_limit: int | None = None
    check: Literal["ok", "mismatch"] | None = None  # pass 2, when current_value was sent

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}


# --- label rules -----------------------------------------------------------------

Value = str | bool | date | None
Resolver = Callable[[Profile, str], tuple[str, Value]]


def _path(path: str) -> Resolver:
    def get(p: Profile, _label: str) -> tuple[str, Value]:
        obj = p
        for part in path.split("."):
            obj = getattr(obj, part)
        if obj is not None and not isinstance(obj, (str, bool, date)):
            obj = str(obj)  # HttpUrl, floats, enums
        return path, obj
    return get


def _full_name(p: Profile, _label: str) -> tuple[str, Value]:
    i = p.identity
    return "identity.first_name + identity.last_name", (
        f"{i.first_name} {i.last_name}" if i.first_name and i.last_name else None)


def _location(p: Profile, _label: str) -> tuple[str, Value]:
    a = p.address
    return "address.city + address.state", (f"{a.city}, {a.state}" if a.city and a.state else None)


def _gpa(p: Profile, _label: str) -> tuple[str, Value]:
    g = p.education.gpa
    return "education.gpa", None if g is None else str(g)


def _sponsorship(p: Profile, label: str) -> tuple[str, Value]:
    """'Now' / 'in the future' / both. Unknown half -> None (flag), never assumed."""
    w = p.work_authorization
    now_only = re.search(r"\b(now|currently|current)\b", label) and "future" not in label
    future_only = "future" in label and not re.search(r"\b(now|currently)\b", label)
    if now_only:
        return "work_authorization.requires_sponsorship_now", w.requires_sponsorship_now
    if future_only:
        return "work_authorization.requires_sponsorship_future", w.requires_sponsorship_future
    vals = (w.requires_sponsorship_now, w.requires_sponsorship_future)
    path = "work_authorization.requires_sponsorship_now/_future"
    if True in vals:
        return path, True
    return path, False if vals == (False, False) else None


# (pattern on the normalized label, resolver). First match wins, so order matters:
# specific before general ("preferred name" before "name", "email" before "address").
RULES: list[tuple[re.Pattern, Resolver]] = [(re.compile(p), r) for p, r in [
    (r"\b(preferred|nick) ?(first )?name\b", _path("identity.preferred_name")),
    (r"\b(first|given) name\b", _path("identity.first_name")),
    (r"\b(last|family) name\b|\bsurname\b", _path("identity.last_name")),
    (r"^(full |legal |your )*name$|\bfull name\b|\blegal name\b", _full_name),
    (r"\bpronouns?\b", _path("identity.pronouns")),
    (r"\be ?mail\b", _path("identity.email")),
    (r"\b(phone|mobile|cell)\b", _path("identity.phone")),
    (r"\bgithub\b", _path("links.github")),
    (r"\blinked ?in\b", _path("links.linkedin")),
    (r"\bportfolio\b|\b(personal )?web ?site\b", _path("links.portfolio")),
    (r"\b(authori[sz]ed|eligible|legally able) to work\b|\bwork authori[sz]ation\b",
     _path("work_authorization.us_authorized")),
    (r"\bsponsor(ship)?\b|\bvisa\b", _sponsorship),
    (r"\brelocat", _path("logistics.willing_to_relocate")),
    (r"\b(earliest )?start date\b|\bavailable to start\b|\bwhen can you start\b",
     _path("logistics.earliest_start")),
    (r"\bend date\b|\bavailable until\b|\blatest end\b", _path("logistics.latest_end")),
    (r"\btransgender\b", _path("eeo.transgender")),
    (r"\bsexual orientation\b", _path("eeo.sexual_orientation")),
    (r"\bgender\b|\bsex\b", _path("eeo.gender")),
    (r"\bhispanic\b|\blatin[oax]\b", _path("eeo.hispanic_latino")),
    (r"\brace\b|\bethnicity\b|\bracial\b", _path("eeo.race_ethnicity")),
    (r"\bveteran\b", _path("eeo.veteran_status")),
    (r"\bdisabilit", _path("eeo.disability_status")),
    (r"\b(address line 1|street address|street|mailing address|home address)\b|^address$",
     _path("address.street")),
    (r"\bcity\b", _path("address.city")),
    (r"\b(state|province|region)\b", _path("address.state")),
    (r"\b(zip|postal)( code)?\b", _path("address.postal_code")),
    (r"\bcountry\b", _path("address.country")),
    (r"^(current )?location$|\bwhere are you (currently )?(located|based)\b|\bcurrent location\b",
     _location),
    (r"\bgpa\b.*\bscale\b|\bscale\b.*\bgpa\b", _path("education.gpa_scale")),
    (r"\bgpa\b|\bgrade point\b", _gpa),
    (r"\bgraduat", _path("education.expected_graduation")),
    (r"\b(class standing|academic (year|standing)|current year|class level)\b|\byear\b.*\bschool\b",
     _path("education.class_standing")),
    (r"\bminor\b", _path("education.minor")),
    (r"\b(major|field of study|area of study|discipline|concentration)\b",
     _path("education.major")),
    (r"\bdegree\b", _path("education.degree")),
    (r"\b(school|university|college|institution)\b", _path("education.school")),
]]

# Never Claude's job (CLAUDE.md): checked on the label before any other rule.
PAUSE = re.compile(
    r"\b(password|passcode|ssn|social security|bank|routing|account number|credit card|"
    r"captcha|not a robot|signature|sign here|e ?sign|attest|certify|i agree|i acknowledge|"
    r"acknowledge|consent|terms (of|and)|privacy (policy|notice)|create (an )?account|"
    r"date of birth|birth ?date|drivers? licen[cs]e|passport)\b")
OPEN_ENDED = re.compile(
    r"\b(why|describe|tell us|tell me|explain|share|walk us through|what (interests|excites|"
    r"draws|motivates)|anything else|cover letter|additional information)\b")
_CHAR_LIMIT = re.compile(r"\b(?:max(?:imum)?|up to|limit(?:ed)? to|no more than|under)?\s*"
                         r"(\d{2,5})\s*(?:characters|chars)\b")
_WORD_LIMIT = re.compile(r"\b(\d{2,4})\s*words?\b")
_RESUME = re.compile(r"\b(resume|cv|curriculum vitae)\b")

_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December"]


def _key(label: str) -> str:
    return norm(label)


def question_prompt(f: FormField) -> str:
    """The queued question's text: label, plus help text that often holds the real ask."""
    parts = [f.label.strip()]
    if f.description and f.description.strip() and f.description.strip() != f.label.strip():
        parts.append(f.description.strip())
    return "\n".join(p for p in parts if p)


def char_limit(f: FormField) -> int | None:
    m = _CHAR_LIMIT.search(f"{f.label} {f.description or ''}".lower())
    found = int(m.group(1)) if m else None
    if f.max_length and found:
        return min(f.max_length, found)
    return f.max_length or found


def word_limit_hint(f: FormField) -> str | None:
    m = _WORD_LIMIT.search(f"{f.label} {f.description or ''}".lower())
    return f"limit {m.group(1)} words" if m else None


# --- value rendering --------------------------------------------------------------

def _date_text(d: date, hint: str) -> str:
    if "mm/dd/yyyy" in hint:
        return d.strftime("%m/%d/%Y")
    if "yyyy-mm-dd" in hint:
        return d.isoformat()
    return f"{_MONTHS[d.month - 1]} {d.day}, {d.year}"


def _year_month_renderings(ym: str) -> list[str]:
    y, m = ym.split("-")
    name = _MONTHS[int(m) - 1]
    return [f"{name} {y}", f"{name[:3]} {y}", f"{m}/{y}", f"{int(m)}/{y}", ym, f"{y}-{m}",
            f"{m}/{y[2:]}"]


def _graduation(f: FormField, ym: str, hint: str) -> FieldPlan:
    y, m = ym.split("-")
    label = _key(f.label)
    if f.kind in CHOICE_KINDS:
        if re.search(r"\byear\b", label) and not re.search(r"\b(month|date)\b", label):
            cands = [y]
        elif f.options and all(re.fullmatch(r"\d{4}", o.strip()) for o in f.options):
            cands = [y]
        elif re.search(r"\bmonth\b", label) and not re.search(r"\byear\b", label):
            cands = [_MONTHS[int(m) - 1], _MONTHS[int(m) - 1][:3], m, str(int(m))]
        else:
            cands = _year_month_renderings(ym)
        opt = match_exact(cands, f.options)
        if opt is None:
            return _blank(f, "education.expected_graduation",
                          f"no option matches graduation {ym} exactly")
        return FieldPlan(f.id, f.label, "choose", opt, "education.expected_graduation")
    if f.kind == "date":
        return FieldPlan(f.id, f.label, "leave_blank", None, "education.expected_graduation",
                         "date input needs a day; profile has only year-month. Colin fills it")
    if re.search(r"\byear\b", label) and not re.search(r"\b(month|date)\b", label):
        text = y
    elif "mm/yyyy" in hint:
        text = f"{m}/{y}"
    elif "mm/yy" in hint:
        text = f"{m}/{y[2:]}"
    else:
        text = f"{_MONTHS[int(m) - 1]} {y}"
    return FieldPlan(f.id, f.label, "fill", text, "education.expected_graduation")


def _blank(f: FormField, source: str | None, note: str) -> FieldPlan:
    return FieldPlan(f.id, f.label, "leave_blank", None, source, note)


def _apply_value(f: FormField, source: str, value: Value) -> FieldPlan:
    hint = f"{f.label} {f.description or ''}".lower()
    if value is None:
        return _blank(f, source, f"profile.yaml has no {source}: fill it in there or answer it yourself")
    if source == "education.expected_graduation" and isinstance(value, str):
        return _graduation(f, value, hint)
    if f.kind in CHOICE_KINDS:
        if not f.options:
            return _blank(f, source, "no options were read for this choice field")
        if isinstance(value, date):
            opt = match_exact([value.isoformat(), _date_text(value, ""),
                               value.strftime("%m/%d/%Y")], f.options)
        else:
            opt = match_option(value, f.options)
        if opt is None:
            return _blank(f, source, f"no single option matches profile value {_show(value)}")
        return FieldPlan(f.id, f.label, "choose", opt, source)
    if f.kind == "checkbox":
        if not isinstance(value, bool):
            return _blank(f, source, "single checkbox but the profile value isn't yes/no")
        return FieldPlan(f.id, f.label, "set_checkbox", "checked" if value else "unchecked", source)
    if isinstance(value, bool):
        text = "Yes" if value else "No"
    elif isinstance(value, date):
        text = value.isoformat() if f.kind == "date" else _date_text(value, hint)
    else:
        text = value
    if f.max_length and len(text) > f.max_length:
        return _blank(f, source, f"profile value is longer than the field's {f.max_length} characters")
    return FieldPlan(f.id, f.label, "fill", text, source)


def _show(v: Value) -> str:
    return "yes" if v is True else "no" if v is False else repr(str(v))


def _short_answer(p: Profile, label: str) -> tuple[str, Value] | None:
    """profile.short_answers: a slug matches when all its words are in the label."""
    words = set(label.split())
    best: tuple[int, str, Value] | None = None
    for slug, value in p.short_answers.items():
        toks = [t for t in re.split(r"[_-]+", slug) if t]
        if toks and all(t in words for t in toks) and (best is None or len(toks) > best[0]):
            best = (len(toks), slug, value)
    return None if best is None else (f"short_answers.{best[1]}", best[2])


# --- the planner ------------------------------------------------------------------

def _open_ended(f: FormField) -> FieldPlan:
    return FieldPlan(f.id, f.label, "open_ended", prompt=question_prompt(f),
                     char_limit=char_limit(f), note=word_limit_hint(f))


def plan_field(p: Profile, f: FormField, *, resume: str | None) -> FieldPlan:
    label = _key(f.label)
    if f.kind == "password":
        return FieldPlan(f.id, f.label, "ask_colin", note="password field: never typed by Claude")
    if PAUSE.search(label):
        return FieldPlan(f.id, f.label, "ask_colin",
                         note="signature, attestation, account, CAPTCHA or sensitive field: Colin does this")
    if f.kind == "file":
        if _RESUME.search(label) or _RESUME.search(_key(f.description or "")):
            if resume is None:
                return _blank(f, "resume/", "no resume PDF in data/resume/")
            return FieldPlan(f.id, f.label, "upload_resume", resume, f"resume/{resume}")
        return FieldPlan(f.id, f.label, "ask_colin",
                         note="upload other than the resume (cover letter, transcript...): Colin decides")
    if not label:
        return _blank(f, None, "field has no label; can't tell what it asks")
    # A long-answer box is always Colin's, even if it mentions "GitHub" or "start date".
    if f.kind == "textarea" or (f.kind in TEXT_KINDS and OPEN_ENDED.search(label)
                                and len(label.split()) >= 6):
        return _open_ended(f)
    for pattern, resolve in RULES:
        if pattern.search(label):
            source, value = resolve(p, label)
            return _apply_value(f, source, value)
    sa = _short_answer(p, label)
    if sa is not None:
        return _apply_value(f, *sa)
    if f.kind in TEXT_KINDS and (OPEN_ENDED.search(label) or (char_limit(f) or 0) >= 200
                                 or word_limit_hint(f)):
        return _open_ended(f)
    if f.kind in CHOICE_KINDS or f.kind == "checkbox":
        return _blank(f, None, "no profile rule for this choice: Colin picks")
    return _blank(f, None, "no profile rule for this field: add one under short_answers in "
                           "profile.yaml, or fill it yourself")


def plan_fields(p: Profile, fields: list[FormField], *, resume: str | None) -> list[FieldPlan]:
    if len(fields) > MAX_FIELDS:
        raise ValueError(f"too many fields ({len(fields)} > {MAX_FIELDS}); send one page at a time")
    return [plan_field(p, f, resume=resume) for f in fields]


def check_current(plan: FieldPlan, current: str | None) -> FieldPlan:
    """Pass 2: compare what the page holds now with what it should hold."""
    if current is None:
        return plan
    have = " ".join(current.split())
    if plan.action in ("fill", "choose", "paste_answer"):
        want = " ".join((plan.value or "").split())
        same = have == want if plan.action == "paste_answer" else norm(have) == norm(want)
        plan.check = "ok" if same else "mismatch"
    elif plan.action == "set_checkbox":
        plan.check = "ok" if norm(have) in ({"checked", "true", "on", "yes"} if plan.value == "checked"
                                            else {"unchecked", "false", "off", "no", ""}) else "mismatch"
    elif plan.action in ("leave_blank", "queued", "open_ended"):
        plan.check = "ok" if not have else "mismatch"
    return plan

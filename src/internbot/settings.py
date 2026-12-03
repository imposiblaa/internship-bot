"""Edit data/interests.yaml and data/profile.yaml from the web app.

Two ways in: a form for the common fields, and the raw file. Both end the same way:
the new text is validated exactly like `internbot validate` (YAML parse + schema,
including the sensitive-data guard) and only then written, atomically, with the
previous version kept as `<name>.yaml.bak`. An invalid file is never written.

Form edits go through ruamel's round-trip loader, so comments, key order and
flow/block style of everything the form didn't change are kept. Values that didn't
change aren't touched at all.
"""

from __future__ import annotations

import io
import os
import shutil
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import SingleQuotedScalarString

from .schemas import Interests, Profile

MODELS: dict[str, type[BaseModel]] = {"interests": Interests, "profile": Profile}


@dataclass(frozen=True)
class Field:
    path: str
    kind: str          # list|groups|seasons|watchlist|bool|tri|int|float|str|date|choice|multi
    label: str
    help: str = ""
    choices: tuple[str, ...] = ()
    section: str = ""


def _f(section: str, path: str, kind: str, label: str, help: str = "", choices=()) -> Field:
    return Field(path, kind, label, help, tuple(choices), section)


INTERESTS_FIELDS: list[Field] = [
    _f("What you're looking for", "core", "groups", "Core interests",
       "One per line: name: keyword, keyword. The name is lowercase-with-dashes."),
    _f("What you're looking for", "stretch", "groups", "Stretch interests",
       "Same format. Matches here land in the Stretch lane."),
    _f("What you're looking for", "nice_to_have", "list", "Nice to have",
       "Comma-separated keywords that raise fit a little."),
    _f("What you're looking for", "seasons", "seasons", "Seasons",
       "Comma-separated, e.g. summer 2027, fall 2027."),
    _f("Locations", "locations.preferred", "list", "Preferred locations", "Comma-separated."),
    _f("Locations", "locations.allow_remote", "bool", "Remote is fine"),
    _f("Deal-breakers (dropped before any Claude call)", "deal_breakers.title_terms", "list",
       "Title words", "Comma-separated; a whole-word match in the title drops the posting."),
    _f("Deal-breakers (dropped before any Claude call)", "deal_breakers.companies_excluded",
       "list", "Companies", "Comma-separated."),
    _f("Deal-breakers (dropped before any Claude call)", "deal_breakers.locations_excluded",
       "list", "Locations", "Dropped only if every location of a posting matches."),
    _f("Deal-breakers (dropped before any Claude call)", "deal_breakers.categories_excluded",
       "list", "Source categories", "e.g. Product, Quant."),
    _f("Deal-breakers (dropped before any Claude call)", "deal_breakers.degree_levels", "multi",
       "Degrees you don't have", "Postings that require only these are dropped.",
       ("masters", "phd", "mba")),
    _f("Deal-breakers (dropped before any Claude call)",
       "deal_breakers.drop_no_sponsorship_if_needed", "bool",
       "Drop \"no sponsorship\" postings if my profile says I need it"),
    _f("Scoring", "scoring.max_postings_per_run", "int", "Max postings scored per run",
       "Cap on Claude calls per run (1–1000)."),
    _f("Scoring", "scoring.min_fit_score", "int", "Strong lane from score", "0–100."),
    _f("Scoring", "scoring.stretch_min", "int", "Stretch lane from score",
       "0–100, below the Strong score."),
    _f("Scoring", "scoring.model", "str", "Model", "e.g. haiku; empty = Claude CLI default."),
    _f("Where to look", "sources.simplify.enabled", "bool", "SimplifyJobs internship list"),
    _f("Where to look", "watchlist", "watchlist", "Company boards",
       "One per line: Company | greenhouse, lever or ashby | board slug "
       "(the name in boards.greenhouse.io/<slug>, jobs.lever.co/<slug>, jobs.ashbyhq.com/<slug>)."),
]

_S = ("Who you are", "Address", "Education", "Work authorization", "Logistics", "Links")
PROFILE_FIELDS: list[Field] = [
    _f(_S[0], "identity.first_name", "str", "First name"),
    _f(_S[0], "identity.last_name", "str", "Last name"),
    _f(_S[0], "identity.preferred_name", "str", "Preferred name"),
    _f(_S[0], "identity.pronouns", "str", "Pronouns"),
    _f(_S[0], "identity.email", "str", "Email"),
    _f(_S[0], "identity.phone", "str", "Phone"),
    _f(_S[1], "address.street", "str", "Street"),
    _f(_S[1], "address.city", "str", "City"),
    _f(_S[1], "address.state", "str", "State"),
    _f(_S[1], "address.postal_code", "str", "Postal code"),
    _f(_S[1], "address.country", "str", "Country"),
    _f(_S[2], "education.school", "str", "School"),
    _f(_S[2], "education.degree", "str", "Degree", "e.g. BS"),
    _f(_S[2], "education.major", "str", "Major"),
    _f(_S[2], "education.major_status", "choice", "Major status", "",
       ("declared", "intended")),
    _f(_S[2], "education.minor", "str", "Minor"),
    _f(_S[2], "education.class_standing", "choice", "Class standing", "",
       ("freshman", "sophomore", "junior", "senior")),
    _f(_S[2], "education.expected_graduation", "str", "Expected graduation", "YYYY-MM"),
    _f(_S[2], "education.gpa", "float", "GPA"),
    _f(_S[2], "education.gpa_scale", "float", "GPA scale"),
    _f(_S[3], "work_authorization.us_authorized", "tri", "Authorized to work in the US"),
    _f(_S[3], "work_authorization.requires_sponsorship_now", "tri", "Needs sponsorship now"),
    _f(_S[3], "work_authorization.requires_sponsorship_future", "tri",
       "Will need sponsorship later"),
    _f(_S[4], "logistics.willing_to_relocate", "tri", "Willing to relocate"),
    _f(_S[4], "logistics.earliest_start", "date", "Earliest start"),
    _f(_S[4], "logistics.latest_end", "date", "Latest end"),
    _f(_S[5], "links.github", "str", "GitHub URL"),
    _f(_S[5], "links.linkedin", "str", "LinkedIn URL"),
    _f(_S[5], "links.portfolio", "str", "Portfolio URL"),
]

FIELDS = {"interests": INTERESTS_FIELDS, "profile": PROFILE_FIELDS}


def _sections(fields: list[Field]) -> list[tuple[str, list[Field]]]:
    out: list[tuple[str, list[Field]]] = []
    for f in fields:
        if not out or out[-1][0] != f.section:
            out.append((f.section, []))
        out[-1][1].append(f)
    return out


SECTIONS = {name: _sections(fs) for name, fs in FIELDS.items()}
ATS = ("greenhouse", "lever", "ashby")


class FormError(Exception):
    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = errors


# --- files ----------------------------------------------------------------------------

def path_for(root: Path, name: str) -> Path:
    if name not in MODELS:
        raise KeyError(name)
    return root / f"{name}.yaml"


def missing(root: Path) -> list[str]:
    return [n for n in MODELS if not path_for(root, n).is_file()]


def init_data(root: Path) -> list[tuple[str, bool]]:
    """`internbot init`: data dir skeleton and example files. Never overwrites.
    Returns (file name, created?) for profile.yaml and interests.yaml."""
    root.mkdir(parents=True, exist_ok=True)
    for sub in ("answers", "resume"):
        (root / sub).mkdir(exist_ok=True)
    examples = resources.files("internbot").joinpath("examples")
    out = []
    for name in ("profile", "interests"):
        dest = root / f"{name}.yaml"
        if dest.exists():
            out.append((dest.name, False))
            continue
        with resources.as_file(examples.joinpath(f"{name}.example.yaml")) as src:
            shutil.copyfile(src, dest)
        out.append((dest.name, True))
    return out


def validate_text(name: str, text: str) -> list[tuple[str, str]]:
    """Same checks as `internbot validate`. Returns [(dotted path or '', message)]."""
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        return [("", f"invalid YAML: {e}")]
    try:
        MODELS[name].model_validate(raw if raw is not None else {})
    except ValidationError as e:
        return [(".".join(map(str, err["loc"])), err["msg"]) for err in e.errors()]
    return []


def save_text(root: Path, name: str, text: str) -> list[tuple[str, str]]:
    """Validate, then write atomically (keeping one .bak). Returns errors; [] = saved."""
    errors = validate_text(name, text)
    if errors:
        return errors
    path = path_for(root, name)
    if path.is_file():
        shutil.copyfile(path, path.with_suffix(".yaml.bak"))
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return []


def read_text(root: Path, name: str) -> str:
    return path_for(root, name).read_text(encoding="utf-8")


def missing_profile_fields(text: str) -> list[str]:
    try:
        return Profile.model_validate(yaml.safe_load(text) or {}).missing_fields()
    except (ValidationError, yaml.YAMLError):
        return []


# --- form <-> file ----------------------------------------------------------------------

def _yaml() -> YAML:
    y = YAML()  # round-trip
    y.preserve_quotes = True
    y.width = 4096
    y.indent(mapping=2, sequence=4, offset=2)
    y.representer.add_representer(
        type(None), lambda r, _: r.represent_scalar("tag:yaml.org,2002:null", "null"))
    return y


def _get(data: Any, path: str) -> Any:
    for p in path.split("."):
        if not isinstance(data, dict):
            return None
        data = data.get(p)
    return data


def _csv(v: Any) -> str:
    return ", ".join(str(x) for x in v) if isinstance(v, list) else ""


def form_values(name: str, text: str) -> dict[str, Any] | None:
    """What the form shows for the file as it is. None if the file doesn't parse."""
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    out: dict[str, Any] = {}
    for f in FIELDS[name]:
        v = _get(data, f.path)
        match f.kind:
            case "list":
                out[f.path] = _csv(v)
            case "multi":
                out[f.path] = [str(x) for x in v] if isinstance(v, list) else []
            case "groups":
                out[f.path] = "\n".join(
                    f"{g.get('name', '')}: {_csv(g.get('keywords'))}"
                    for g in (v or []) if isinstance(g, dict))
            case "seasons":
                out[f.path] = ", ".join(f"{s.get('term', '')} {s.get('year', '')}"
                                        for s in (v or []) if isinstance(s, dict))
            case "watchlist":
                out[f.path] = "\n".join(
                    " | ".join(str(w.get(k, "")) for k in ("company", "ats", "slug"))
                    for w in (v or []) if isinstance(w, dict))
            case "bool":
                out[f.path] = bool(v)
            case "tri":
                out[f.path] = "yes" if v is True else "no" if v is False else ""
            case _:
                out[f.path] = "" if v is None else str(v)
    return out


def posted_values(name: str, form: Any) -> dict[str, Any]:
    """The same shape as form_values, from a submitted form (to re-show after an error)."""
    out: dict[str, Any] = {}
    for f in FIELDS[name]:
        if f.kind == "bool":
            out[f.path] = form.get(f.path) is not None
        elif f.kind == "multi":
            out[f.path] = list(form.getlist(f.path))
        else:
            out[f.path] = str(form.get(f.path) or "")
    return out


def _q(s: str) -> str:
    """Quote a string the app's YAML 1.1 reader (PyYAML) would read as something else
    (yes/no/on/off, numbers, dates, null...). ruamel writes YAML 1.2 and wouldn't."""
    try:
        plain = yaml.safe_load(s) == s and "#" not in s and not s.startswith(("'", '"'))
    except yaml.YAMLError:
        plain = False
    return s if plain else SingleQuotedScalarString(s)


def _split(s: str) -> list[str]:
    return [_q(x.strip()) for x in s.replace("\n", ",").split(",") if x.strip()]


def _parse(f: Field, raw: Any) -> Any:
    """Form value -> YAML value. Raises ValueError with a message for the field."""
    s = raw.strip() if isinstance(raw, str) else raw
    match f.kind:
        case "list":
            return _split(s)
        case "multi":
            bad = [x for x in s if x not in f.choices]
            if bad:
                raise ValueError(f"unknown choice {bad[0]!r}")
            return [c for c in f.choices if c in s]
        case "bool":
            return bool(s)
        case "tri":
            if s not in ("", "yes", "no"):
                raise ValueError("choose yes, no or not set")
            return {"yes": True, "no": False}.get(s)
        case "int" | "float":
            if s == "":
                return None
            try:
                return int(s) if f.kind == "int" else float(s)
            except ValueError:
                raise ValueError("must be a number") from None
        case "choice":
            if s and s not in f.choices:
                raise ValueError(f"choose one of {', '.join(f.choices)}")
            return s or None
        case "groups":
            groups = []
            for n, line in enumerate(s.splitlines(), 1):
                if not line.strip():
                    continue
                gname, sep, kws = line.partition(":")
                if not sep or not gname.strip():
                    raise ValueError(f"line {n}: write it as name: keyword, keyword")
                groups.append((_q(gname.strip()), _split(kws)))
            return groups
        case "seasons":
            out = []
            for item in _split(s):
                parts = item.split()
                if len(parts) != 2 or not parts[1].isdigit():
                    raise ValueError(f"{item!r}: write a season as e.g. summer 2027")
                out.append((parts[0].lower(), int(parts[1])))
            return out
        case "watchlist":
            out = []
            for n, line in enumerate(s.splitlines(), 1):
                if not line.strip():
                    continue
                parts = [p.strip() for p in line.split("|")]
                if len(parts) != 3 or not all(parts):
                    raise ValueError(f"line {n}: write it as Company | greenhouse | slug")
                if parts[1].lower() not in ATS:
                    raise ValueError(f"line {n}: the board must be greenhouse, lever or ashby")
                out.append((_q(parts[0]), parts[1].lower(), _q(parts[2])))
            return out
        case "date":
            return s or None
        case _:  # str
            return _q(s) if s else None


def _flow_seq(items) -> CommentedSeq:
    seq = CommentedSeq(items)
    seq.fa.set_flow_style()
    return seq


def _flow_map(d: dict) -> CommentedMap:
    m = CommentedMap(d)
    m.fa.set_flow_style()
    return m


def _set_list(parent: CommentedMap, key: str, items: list) -> None:
    cur = parent.get(key)
    if isinstance(cur, CommentedSeq):
        if list(cur) == items:
            return
        if not len(cur):
            cur.fa.set_flow_style()   # `key: []` isn't marked flow; keep it inline
        cur[:] = items      # in place: keeps flow style and the key's comments
    else:
        parent[key] = _flow_seq(items)


def _container(doc: CommentedMap, path: str) -> tuple[CommentedMap, str]:
    parts = path.split(".")
    parent = doc
    for p in parts[:-1]:
        if not isinstance(parent.get(p), dict):
            parent[p] = CommentedMap()
        parent = parent[p]
    return parent, parts[-1]


def _apply(doc: CommentedMap, f: Field, value: Any) -> None:
    parent, key = _container(doc, f.path)
    cur = parent.get(key)
    match f.kind:
        case "list" | "multi":
            if not value and key not in parent:
                return
            _set_list(parent, key, value)
        case "groups":
            if not value and key not in parent:
                return
            old = {g.get("name"): g for g in (cur or []) if isinstance(g, dict)}
            new = []
            for gname, kws in value:
                g = old.get(gname)
                if g is None:
                    g = CommentedMap([("name", gname), ("keywords", _flow_seq(kws))])
                else:
                    _set_list(g, "keywords", kws)
                new.append(g)
            if isinstance(cur, CommentedSeq):
                if [id(x) for x in cur] != [id(x) for x in new]:
                    cur[:] = new
            else:
                parent[key] = CommentedSeq(new)
        case "seasons":
            if [(s.get("term"), s.get("year")) for s in (cur or []) if isinstance(s, dict)] \
                    == value:
                return
            seq = CommentedSeq([_flow_map({"term": t, "year": y}) for t, y in value])
            if isinstance(cur, CommentedSeq):
                cur[:] = list(seq)
            else:
                parent[key] = seq
        case "watchlist":
            old = {(str(w.get("ats")), str(w.get("slug")).lower()): w
                   for w in (cur or []) if isinstance(w, dict)}
            items = []
            for company, ats, slug in value:
                w = old.get((ats, slug.lower()))
                if w is not None and w.get("company") == company and w.get("slug") == slug:
                    items.append(w)          # unchanged: keep as written (research_depth etc.)
                    continue
                d = {"company": company, "ats": ats, "slug": slug}
                if w is not None and w.get("research_depth"):
                    d["research_depth"] = w["research_depth"]
                items.append(_flow_map(d))
            if isinstance(cur, CommentedSeq) and [id(x) for x in cur] == [id(x) for x in items]:
                return
            if not items and key not in parent:
                return
            if isinstance(cur, CommentedSeq) and len(cur) and items:
                cur[:] = items
            else:
                parent[key] = CommentedSeq(items) if items else _flow_seq([])
        case _:
            if value is None and key not in parent:
                return
            if cur == value or (cur is not None and value is not None
                                and str(cur) == str(value) and type(cur) is not bool):
                return
            if value is None and f.kind in ("int", "float") and _is_default_ok(f):
                del parent[key]      # empty scoring number -> back to the default
                return
            parent[key] = value


def _is_default_ok(f: Field) -> bool:
    return f.path.startswith("scoring.")


def apply_form(name: str, text: str, form: Any) -> str:
    """Return the file text with the form's values applied. Raises FormError for
    values that can't even be parsed (schema errors come from validate_text)."""
    errors: dict[str, str] = {}
    parsed: dict[str, Any] = {}
    for f in FIELDS[name]:
        raw = form.getlist(f.path) if f.kind == "multi" else (
            form.get(f.path) is not None if f.kind == "bool" else str(form.get(f.path) or ""))
        try:
            parsed[f.path] = _parse(f, raw)
        except ValueError as e:
            errors[f.path] = str(e)
    if errors:
        raise FormError(errors)
    y = _yaml()
    doc = y.load(text)
    if not isinstance(doc, CommentedMap):
        raise FormError({"": "the file isn't a YAML mapping; fix it in the raw editor"})
    for f in FIELDS[name]:
        _apply(doc, f, parsed[f.path])
    buf = io.StringIO()
    y.dump(doc, buf)
    return buf.getvalue()


def field_errors(name: str, errors: list[tuple[str, str]]) -> tuple[dict[str, str], list[str]]:
    """Attach validation errors to the closest form field; the rest are general."""
    paths = {f.path for f in FIELDS[name]}
    by_field: dict[str, str] = {}
    general: list[str] = []
    for loc, msg in errors:
        parts = loc.split(".") if loc else []
        hit = next((".".join(parts[:i]) for i in range(len(parts), 0, -1)
                    if ".".join(parts[:i]) in paths), None)
        if hit:
            by_field[hit] = f"{by_field[hit]}; {msg}" if hit in by_field else msg
        else:
            general.append(f"{loc}: {msg}" if loc else msg)
    return by_field, general

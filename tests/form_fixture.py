"""Read tests/fixtures/application_form.html into FormField dicts, the way Claude in
Chrome would describe the page to fill_plan. Test helper only."""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path

FORM = Path(__file__).parent / "fixtures" / "application_form.html"


class _Reader(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.labels: dict[str, str] = {}
        self.fields: list[dict] = []
        self._label_for: str | None = None
        self._label_text: list[str] = []
        self._in_label = False
        self._select: dict | None = None
        self._option: list[str] | None = None
        self._legend: list[str] | None = None
        self._group: dict | None = None
        self._wrapped: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "label":
            self._in_label, self._label_for, self._label_text = True, a.get("for"), []
        elif tag == "legend":
            self._legend = []
        elif tag == "fieldset":
            self._group = {"kind": "radio", "options": []}
        elif tag == "input":
            t = a.get("type", "text")
            if t == "radio" and self._group is not None:
                self._group["id"] = a["name"]
                return
            f = {"id": a["id"], "kind": t if t in ("text", "email", "tel", "url", "file") else
                 "checkbox" if t == "checkbox" else "text"}
            self.fields.append(f)
            if t == "checkbox":
                self._wrapped = f
        elif tag == "textarea":
            f = {"id": a["id"], "kind": "textarea"}
            if "maxlength" in a:
                f["max_length"] = int(a["maxlength"])
            self.fields.append(f)
        elif tag == "select":
            self._select = {"id": a["id"], "kind": "select", "options": []}
            self.fields.append(self._select)
        elif tag == "option":
            self._option = [] if a.get("value") != "" else None

    def handle_endtag(self, tag):
        if tag == "label":
            text = " ".join("".join(self._label_text).split())
            if self._label_for:
                self.labels[self._label_for] = text
            elif self._group is not None:
                self._group["options"].append(text)
            elif self._wrapped is not None:
                self._wrapped["label"] = text
                self._wrapped = None
            self._in_label = False
        elif tag == "legend" and self._legend is not None:
            self._group["label"] = " ".join("".join(self._legend).split())
            self._legend = None
        elif tag == "fieldset" and self._group is not None:
            self.fields.append(self._group)
            self._group = None
        elif tag == "option" and self._option is not None:
            self._select["options"].append("".join(self._option).strip())
            self._option = None
        elif tag == "select":
            self._select = None

    def handle_data(self, data):
        if self._in_label:
            self._label_text.append(data)
        if self._legend is not None:
            self._legend.append(data)
        if self._option is not None:
            self._option.append(data)


def read_form(path: Path = FORM) -> list[dict]:
    r = _Reader()
    r.feed(path.read_text("utf-8"))
    for f in r.fields:
        f.setdefault("label", r.labels.get(f["id"], ""))
    return r.fields

"""Builds the Showcase: a guided, animated story of the project for first-time visitors. It follows
one message (read, translated, a bad value refused, checked) and then the whole population at once;
on a wide screen each scene pins and is scrubbed by the scroll, elsewhere each plays once.

It has its own look, separate from the project site (gateway/site.py): the black-and-white
system of the owner's portfolio and STNC (Instrument Sans and Serif, mono labels, hairlines, film
grain, letters that rise, labels that decode, numbers that roll), with its fonts and smooth-scroll
script in assets/ beside the page. Cloudflare Workers serves a verified copy of one CI build at site.SHOWCASE_HOME, while the project
site on GitHub Pages keeps the Results page, the Message Inspector and the Interface Monitor,
which the Showcase links to for the detail.

The look is free; the content is not. Like the dashboard, the page only displays:
  - every number comes from a report.json the pipeline wrote (counts are copied, never
    recomputed; nothing here decides pass or fail or re-scores a fault);
  - the translation animation is the gateway's own output on the first clean built-in example,
    with each value's HL7 field taken from the builder's trace (gateway/inspector/bridge.py), so
    it cannot drift from the code; the refusal scene is the gateway's own finding on the built-in
    broken example fixtures/faults/birth-date-day-first.hl7;
  - a report made with stand-in packages is refused unless allow_substituted (local previews
    only), and the page then says so at the top.

Motion is decoration on top of content that is complete without it: with JavaScript off, with
"reduce motion" set on the device, or after the visitor switches Motion off, every number and
mapping is shown in its final state.

Usage:  python -m gateway showcase --report out/report.json --out out/showcase
"""

from __future__ import annotations

import json
import re
import base64
import hashlib
import shutil
import tempfile
from datetime import date, datetime
from html import escape
from pathlib import Path

from gateway import provenance, site
from gateway.dashboard.build import EXAMPLE_NAMES, hl7_names
from gateway.ingest.hl7v2 import parse_text
from gateway.interface.mllp import split_messages
from gateway.pipeline import NOT_VALIDATED

ROOT = Path(__file__).resolve().parents[2]
PAGE = Path(__file__).resolve().parent / "page.html"
ASSETS = Path(__file__).with_name("assets")
EXAMPLE_FILE = ROOT / "fixtures" / "golden" / "clean-patients.hl7"
# The story's scenes, in scroll order, then the plain sections after it (ids, and the names the
# top bar and the status line use).
SECTIONS = [("read", "Read"), ("translate", "Translate"), ("refuse", "Refuse"), ("check", "Check"),
            ("scale", "Scale"), ("explore", "Explore"), ("data", "The data"), ("about", "About")]
# The refusal scene's message: the built-in broken example whose birth date is written day-first.
REFUSAL_FILE = ROOT / "fixtures" / "faults" / "birth-date-day-first.hl7"
# The FHIR values the example shows, in reading order (each must be in the builder's trace).
EXAMPLE_PATHS = ["Patient.name[0].family", "Patient.birthDate", "Patient.gender", "Patient.identifier[0].value"]
# The checks, in the order the report lists them (gateway/faults.py STAGES), with the dashboard's
# plain names (STAGE_NAME in gateway/dashboard/template.html) and what each one does.
STAGES = {
    "ingest": ("Format checks", "Reads each message with that lab's own rules."),
    "mapping": ("Translation rules", "Translates the lab's codes with its rules file, never by guesswork."),
    "validator": ("Official validator", "HL7's own validator checks the records against AU Core {au_core}."),
    "link": ("Patient matching", "Files each lab report under its patient: IHI, then MRN, then Medicare."),
}
_LOCATOR = re.compile(r"^(?P<seg>[A-Z][A-Z0-9]{2})(?:\((?P<occ>\d+)\))?-(?P<field>\d+)"
                      r"(?:\[(?P<rep>\d+)\])?(?:\.(?P<comp>\d+))?$")


class SubstitutedReport(ValueError):
    """The report was made with stand-in FHIR packages: its numbers must not be published."""


def _n(x: int) -> str:
    return f"{x:,}"


def _of(part: int, whole: int) -> str:
    return f"{_n(part)} of {_n(whole)}"


# ---------- The example: the gateway's own output, traced back to HL7 ----------

def _value_at(path: str, resource: dict):
    """The value at a JSON path such as Patient.name[0].family."""
    value = resource
    for step in path.split(".")[1:]:
        key, _, index = step.partition("[")
        value = value[key]
        if index:
            value = value[int(index.rstrip("]"))]
    return value


def _hl7_at(locator: str, message) -> tuple[str, str]:
    """(plain name, raw value) of an HL7 field, repeat or component, e.g. PID-5[1].1."""
    m = _LOCATOR.match(locator)
    if not m:
        raise ValueError(f"unexpected HL7 locator {locator!r}")
    seg_name, field = m["seg"], int(m["field"])
    seg = message.all(seg_name)[int(m["occ"] or 1) - 1]
    names = hl7_names()
    label = names["FIELD"].get(seg_name, {}).get(str(field), locator)
    if m["comp"]:
        part = names["COMPONENT"].get(f"{seg_name}-{field}", {}).get(m["comp"])
        label = f"{label}, {part}" if part else label
        raw = seg.value(field, int(m["rep"] or 1), int(m["comp"]))
    elif m["rep"]:
        raw = seg.repeats(field)[int(m["rep"]) - 1]
    else:
        raw = seg.field(field)
    return label, raw


def span_of(locator: str, line: str, field_sep: str = "|", repeat_sep: str = "~",
            component_sep: str = "^") -> tuple[int, int]:
    """Character offsets [start, end) of a locator's text within one segment line (not MSH)."""
    m = _LOCATOR.match(locator)
    if not m or line[:3] != m["seg"] or m["seg"] == "MSH":
        raise ValueError(f"cannot place {locator!r} in {line[:3]!r}")

    def parts(text: str, start: int, sep: str) -> list[tuple[int, str]]:
        out, pos = [], start
        for piece in text.split(sep):
            out.append((pos, piece))
            pos += len(piece) + len(sep)
        return out

    start, text = parts(line, 0, field_sep)[int(m["field"])]
    if m["rep"] or m["comp"]:
        start, text = parts(text, start, repeat_sep)[int(m["rep"] or 1) - 1]
    if m["comp"]:
        start, text = parts(text, start, component_sep)[int(m["comp"]) - 1]
    return start, start + len(text)


def example() -> dict:
    """The first clean built-in registration, run through the unchanged gateway (validator off):
    each shown FHIR value, the HL7 field it came from as the builder traced it, and where that
    field sits in the PID line."""
    from gateway.inspector import bridge
    text = EXAMPLE_FILE.read_text(encoding="utf-8")
    first = split_messages(text)[0]
    with tempfile.TemporaryDirectory() as work:
        result = bridge.inspect(first + "\r", EXAMPLE_FILE.name, work=Path(work))
    record = result["records"][0]
    resource = record["resources"][0]
    message = parse_text(first)[0]
    pid = next(line for line in first.split("\r") if line.startswith("PID|"))
    rows = []
    for path in EXAMPLE_PATHS:
        src = resource["sources"].get(path)
        if src is None:
            raise ValueError(f"{path} has no trace in the example; pick paths the builder traces")
        label, raw = _hl7_at(src["at"], message)
        start, end = span_of(src["at"], pid)
        if pid[start:end] != raw:
            raise ValueError(f"{src['at']} is {pid[start:end]!r} in the line but {raw!r} in the parser")
        rows.append({"at": src["at"], "label": label, "hl7": raw, "start": start, "end": end,
                     "path": path, "fhir": _value_at(path, resource["json"])})
    return {"file": EXAMPLE_FILE.name, "record_id": record["record_id"], "pid": pid, "rows": rows,
            "resource": resource["json"]}


def excerpt(resource: dict) -> dict:
    """The part of the Patient the animation shows, keys and order as the gateway wrote them.
    Display only: the full resource is in the Message Inspector."""
    ident = resource["identifier"][0]
    name = resource["name"][0]
    return {"resourceType": resource["resourceType"],
            "meta": {"profile": resource["meta"]["profile"]},
            "identifier": [{k: ident[k] for k in ("system", "value") if k in ident}],
            "name": [{k: name[k] for k in ("use", "family", "given") if k in name}],
            "gender": resource["gender"], "birthDate": resource["birthDate"]}


def json_lines(value, path: str = "", indent: int = 0, key: str | None = None, last: bool = True) -> list[tuple]:
    """JSON as display lines: (indent, html, path). path is the JSON path the line's value has."""
    pre = f'<span class="j-k">"{escape(key)}"</span>: ' if key is not None else ""
    comma = "" if last else ","
    if isinstance(value, dict):
        out = [(indent, f"{pre}{{", path)]
        items = list(value.items())
        for i, (k, v) in enumerate(items):
            out += json_lines(v, f"{path}.{k}" if path else k, indent + 1, k, i == len(items) - 1)
        return out + [(indent, f"}}{comma}", path)]
    if isinstance(value, list):
        out = [(indent, f"{pre}[", path)]
        for i, v in enumerate(value):
            out += json_lines(v, f"{path}[{i}]", indent + 1, None, i == len(value) - 1)
        return out + [(indent, f"]{comma}", path)]
    shown = escape(json.dumps(value, ensure_ascii=False))
    if isinstance(value, str):
        shown = shown.replace("/", "/<wbr>")   # a long address may wrap after a slash, not mid-word (no text added)
    return [(indent, f'{pre}<span class="j-v">{shown}</span>{comma}', path)]


# ---------- The report: copied, not recomputed ----------

def build_data(report: dict) -> dict:
    """What the page shows, taken from the report as it is."""
    s = report["summary"]
    data = {
        "generated": report.get("generated"),
        "validator": report.get("validator") or NOT_VALIDATED,
        "validated": (report.get("validator") or NOT_VALIDATED) != NOT_VALIDATED,
        "versions": report.get("versions", {}),
        "substitutions": len(report.get("package_substitutions") or []),
        "summary": s,
        "observations": s["observations"],
        "data_sources": report.get("data_sources") or provenance.describe([Path(i) for i in report.get("inputs", [])]),
        "faults": None,
        "examples": None,
    }
    f = report.get("faults")
    if f:
        data["faults"] = {
            "injected": f["injected"], "detected": f["detected"], "per_type": f["ledger"]["per_type"],
            "clean": f["clean_records"], "faulted": f["faulted_records"],
            "other": f.get("other_records", {"total": 0, "passed": 0}),
            "stages": f.get("stages", list(STAGES)),
            "types": [{"name": t["name"], "what": t["what"], "injected": t["injected"], "detected": t["detected"],
                       "caught_by": [st for st in f.get("stages", list(STAGES)) if t.get("caught_by", {}).get(st)]}
                      for t in f["types"]],
        }
    e = report.get("examples")
    if e:
        data["examples"] = {
            "clean": e["clean"], "broken_files": e["broken"]["files"], "as_expected": e["broken"]["as_expected"],
            "items": [{"file": i["file"], "name": EXAMPLE_NAMES.get(i["file"], i["file"].rsplit(".", 1)[0].replace("-", " ")),
                       "as_expected": i["as_expected"]} for i in e["broken"]["items"]],
        }
    return data


# ---------- Rendering. Every value is escaped; page.html holds the fixed text. ----------

def _count(value: int, suffix: str = "") -> str:
    """A number that rolls into place when its scene arrives. The final value is always in the
    page: screen readers get it once (the rolling copy is hidden from them), and without
    JavaScript or with motion off it simply shows."""
    return (f'<span class="sr">{_n(value)}{escape(suffix)}</span>'
            f'<span class="count" aria-hidden="true" data-to="{value}">{_n(value)}</span>{escape(suffix)}')


def _stat(value_html: str, label: str, note: str, tone: str = "") -> str:
    return (f'<div class="stat{(" " + tone) if tone else ""}"><p class="stat-v">{value_html}</p>'
            f'<p class="stat-l">{escape(label)}</p><p class="stat-n">{escape(note)}</p></div>')


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]


def figures(d: dict) -> str:
    """The scale scene's figures, copied from the report."""
    obs, s = d["observations"], d["summary"]
    au_core = d["versions"].get("hl7.fhir.au.core", "?")
    out = [_stat(_count(obs["built"]), "lab results turned into AU Core records",
                 f"Out of {_n(s['lab_reports']['results'])} received."
                 + (f" {_n(obs['not_converted'])} had a problem in the message and were reported instead of guessed."
                    if obs["not_converted"] else ""))]
    if d["faults"]:
        f = d["faults"]
        out.append(_stat(f'{_count(f["detected"])}<span class="of"> / {_n(f["injected"])}</span>',
                         "planted mistakes caught", "Counted only when the right problem is reported at the right field.",
                         "pass" if f["detected"] == f["injected"] else "fail"))
        out.append(_stat(_count(f["clean"]["false_alarms"]), "false alarms",
                         f"Across {_n(f['clean']['total'])} records nobody tampered with.",
                         "pass" if f["clean"]["false_alarms"] == 0 else "fail"))
    elif d["examples"]:
        e = d["examples"]
        out.append(_stat(f'{_count(e["as_expected"])}<span class="of"> / {_n(e["broken_files"])}</span>',
                         "broken examples caught exactly", "Each raised exactly the problem it was written to show.",
                         "pass" if e["as_expected"] == e["broken_files"] else "fail"))
        out.append(_stat(f'{_count(e["clean"]["passed"])}<span class="of"> / {_n(e["clean"]["records"])}</span>',
                         "clean example records passed",
                         ("Every record in the clean examples met AU Core." if e["clean"]["passed"] == e["clean"]["records"]
                          else "Not every record in the clean examples met AU Core.") if d["validated"] else
                         "Passed the gateway's own checks; the official validator was not run.",
                         "pass" if e["clean"]["passed"] == e["clean"]["records"] else "fail"))
    if not d["validated"]:
        out.append(_stat("Not run", "official validator",
                         "This report was made without the official validator, so nothing here is a conformance result."))
    elif obs["mode"] == "all":
        out.append(_stat(f'{_count(obs["validated"])}<span class="of"> / {_n(obs["built"])}</span>',
                         "test results checked by HL7's official validator",
                         f"Against AU Core {au_core}. Every result was checked."))
    else:
        out.append(_stat(f'{_count(obs["shapes_validated"])}<span class="of"> / {_n(obs["shapes"])}</span>',
                         "kinds of test result checked by HL7's official validator",
                         f"Against AU Core {au_core}: every kind, plus a fixed sample. "
                         f"{_of(obs['validated'], obs['built'])} results in all."))
    return "".join(out)


def scale_lead(d: dict) -> str:
    if d["faults"]:
        f = d["faults"]
        return (f"One synthetic population: {_n(f['clean']['total'])} records nobody touched, and {_n(f['injected'])} "
                f"mistakes planted on purpose. A mistake counts only when the right problem is reported at the right field.")
    if d["examples"]:
        e = d["examples"]
        return (f"The project's built-in examples: {_n(e['clean']['records'])} clean records, and "
                f"{_n(e['broken_files'])} broken examples each written to break one rule.")
    return "This report has no planted mistakes or built-in examples to show."


def legend_html(d: dict) -> str:
    keys = ([("k-clean", "Record nobody touched"), ("k-pass", "Planted mistake, caught"),
             ("k-fail", "Missed, or a false alarm")] if d["faults"] else
            [("k-clean", "Clean example record"), ("k-pass", "Broken example, caught as expected"),
             ("k-fail", "Not as expected")])
    return "".join(f'<li><span class="key {k}" aria-hidden="true"></span>{escape(t)}</li>' for k, t in keys)


def message_lines() -> list[str]:
    first = split_messages(EXAMPLE_FILE.read_text(encoding="utf-8"))[0]
    return [ln for ln in first.split("\r") if ln.strip()]


def intro_html() -> str:
    """The arriving message: the built-in example's own lines (synthetic), its PID line marked."""
    return "".join(f'<span class="ml{" pid" if ln.startswith("PID|") else ""}" data-t="{escape(ln, quote=True)}">'
                   f'{escape(ln)}</span>' for ln in message_lines())


def _marked(line: str, spans: list[tuple[int, int, str]]) -> str:
    """An HL7 line with the given [start, end) spans wrapped (each with its own attributes) and
    the separators dimmed."""
    pieces, pos = [], 0
    for start, end, attrs in sorted(spans):
        pieces.append(escape(line[pos:start]))
        pieces.append(f'<span {attrs}>{escape(line[start:end])}</span>')
        pos = end
    pieces.append(escape(line[pos:]))
    # Safe after escaping: neither the escapes nor the markup contain | ^ ~.
    return re.sub(r"([|^~])", r'<span class="sep">\1</span>', "".join(pieces))


def read_html(x: dict) -> tuple[str, str]:
    """(the PID line with each traced value marked, the list of those values and their fields)."""
    line = _marked(x["pid"], [(r["start"], r["end"], f'class="f" data-k="{i}"') for i, r in enumerate(x["rows"])])
    rows = "".join(
        f'<li class="rr" data-k="{i}"><span class="rr-at">{escape(r["at"])}</span><span class="rr-name">'
        f'{escape(r["label"])}</span><code class="rr-v">{escape(r["hl7"])}</code></li>'
        for i, r in enumerate(x["rows"]))
    return line, rows


def translate_html(x: dict) -> tuple[str, str, str]:
    """(the traced HL7 values, the FHIR excerpt with the matching lines marked, the list of
    mappings). Value i pairs with mapping i and FHIR line i."""
    rows = x["rows"]
    chips = "".join(f'<li class="chip" data-k="{i}"><span class="chip-at">{escape(r["at"])}</span>'
                    f'<code>{escape(r["hl7"])}</code></li>' for i, r in enumerate(rows))
    want = {r["path"].split(".", 1)[1]: i for i, r in enumerate(rows)}
    lines = []
    for indent, html, path in json_lines(excerpt(x["resource"])):
        k = want.get(path)
        mark = f' data-k="{k}"' if k is not None and "j-v" in html else ""
        lines.append(f'<span class="jl"{mark} style="--i:{indent}">{html}</span>')
    fhir = "".join(lines)          # each line is a block already; newlines would double the spacing
    maps = "".join(
        f'<li data-k="{i}"><span class="m-at">{escape(r["at"])}</span><span class="m-name">{escape(r["label"])}</span>'
        f'<span class="m-pair"><code class="m-hl7">{escape(r["hl7"])}</code><span class="m-arrow" aria-hidden="true">→</span>'
        f'<span class="sr"> becomes </span><code class="m-fhir">{escape(json.dumps(r["fhir"], ensure_ascii=False))}</code></span>'
        f'<span class="m-path">{escape(r["path"])}</span></li>'
        for i, r in enumerate(rows))
    return chips, fhir, maps


def readings(value: str) -> list[str]:
    """The two days a date written with slashes could mean, when both exist and differ: why the
    gateway will not choose one. Empty when the value is not ambiguous that way."""
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", value)
    if not m:
        return []
    a, b, y = int(m[1]), int(m[2]), int(m[3])
    out = []
    for day, month in ((a, b), (b, a)):
        try:
            d = date(y, month, day)
        except ValueError:
            return []
        out.append(f"{d.day} {d:%B %Y}")
    return out if out[0] != out[1] else []


def refusal() -> dict:
    """The built-in broken example with a day-first birth date, run through the unchanged gateway
    (validator off): its PID line, the refused value and the gateway's own finding."""
    from gateway.inspector import bridge
    text = REFUSAL_FILE.read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory() as work:
        result = bridge.inspect(text, REFUSAL_FILE.name, work=Path(work))
    record = result["records"][0]
    issue = next((i for i in record["issues"] if i["message_id"] == "ingest.bad-date"), None)
    if issue is None:
        raise ValueError(f"{REFUSAL_FILE.name} no longer raises ingest.bad-date; the refusal scene shows that finding")
    pid = next(ln for ln in split_messages(text)[0].split("\r") if ln.startswith("PID|"))
    start, end = span_of(issue["source_locator"], pid)
    return {"file": REFUSAL_FILE.name, "record_id": record["record_id"], "pid": pid, "at": issue["source_locator"],
            "start": start, "end": end, "value": pid[start:end], "id": issue["message_id"], "label": issue["label"],
            "hint": issue["hint"], "readings": readings(pid[start:end])}


def refuse_html(r: dict) -> tuple[str, str, str]:
    """(the PID line with the refused value marked, the possible readings, the gateway's finding)."""
    line = _marked(r["pid"], [(r["start"], r["end"], 'class="xf"')])
    reads = ""
    if r["readings"]:
        a, b = r["readings"]
        reads = (f'<span class="rd" data-i="0">{escape(a)}?</span><span class="rd-or">or</span>'
                 f'<span class="rd" data-i="1">{escape(b)}?</span>')
    finding = (f'<div class="finding"><p class="finding-h"><span class="mk fail" aria-hidden="true"></span>'
               f'{escape(r["label"])}</p><p class="finding-m"><code>{escape(r["id"])}</code> at '
               f'<code>{escape(r["at"])}</code></p><p class="finding-t">{escape(r["hint"])}</p></div>')
    return line, reads, finding


def gates_html(d: dict) -> str:
    """The four checkpoints, each with the planted mistakes it caught (from the report)."""
    au_core = d["versions"].get("hl7.fhir.au.core", "?")
    order = d["faults"]["stages"] if d["faults"] else list(STAGES)
    out = []
    for n, st in enumerate(order):
        name, what = STAGES.get(st, (st, ""))
        caught = [t for t in d["faults"]["types"] if st in t["caught_by"]] if d["faults"] else []
        kinds = "".join(f"<li>{escape(_cap(t['what']))}</li>" for t in caught)
        catch = (f'<p class="g-c"><span class="dot dot--live" aria-hidden="true"></span>Caught {len(caught)} '
                 f'kind{"" if len(caught) == 1 else "s"} of planted mistake</p><ul class="g-k">{kinds}</ul>'
                 if caught else "")
        out.append(f'<li class="gate" data-g="{n}"><h3>{escape(name)}</h3>'
                   f'<p class="g-w">{escape(what.format(au_core=au_core))}</p>{catch}</li>')
    return "".join(out)


def scene_data(d: dict) -> str:
    """What the scenes' drawings need, as JSON: which checkpoints stop a planted mistake, and how
    many records of each kind the field of dots shows. Counts copied from the report."""
    order = d["faults"]["stages"] if d["faults"] else list(STAGES)
    stops = ([n for n, st in enumerate(order) if any(st in t["caught_by"] for t in d["faults"]["types"])]
             if d["faults"] else [])
    dots = None
    if d["faults"]:
        f = d["faults"]
        dots = {"clean": f["clean"]["total"], "alarms": f["clean"]["false_alarms"],
                "planted": f["injected"], "caught": f["detected"]}
    elif d["examples"]:
        e = d["examples"]
        dots = {"clean": e["clean"]["records"], "alarms": e["clean"]["records"] - e["clean"]["passed"],
                "planted": e["broken_files"], "caught": e["as_expected"]}
    return json.dumps({"gates": len(order), "stops": stops, "dots": dots}).replace("</", "<\\/")


def explore_html() -> str:
    href = {key: address for key, _, address in site.PAGES}
    cards = [
        ("Results", "Every record from the run: what failed, where, and why, in plain language.", href["results"],
         "on the project site"),
        ("Message Inspector", "Paste a lab message and watch the gateway translate it, field by field, in your browser.",
         href["inspector"], "on the project site"),
        ("Interface Monitor", "A synthetic lab feed, acknowledged message by message, with faults you can stage.",
         href["monitor"], "on the project site"),
        ("The code", "Open source: the gateway, its tests and the checks that publish this page.", site.REPO_URL,
         "on GitHub"),
    ]
    return "".join(
        f'<li class="x"><h3>{escape(t)}</h3><p>{escape(text)}</p><a class="x-a" href="{escape(url)}" rel="noopener">'
        f'Open<span class="sr"> {escape(t)} ({escape(where)})</span><svg class="ico" aria-hidden="true"><use href="#i-arrow"/></svg></a></li>'
        for t, text, url, where in cards)


def _when(stamp: str | None) -> str:
    if not stamp:
        return "at an unrecorded time"
    t = datetime.fromisoformat(stamp)
    off = t.utcoffset()
    zone = "UTC" if off is not None and not off.total_seconds() else t.strftime("UTC%z")
    return f"{t.day} {t:%B %Y}, {t:%H:%M} {zone}"


def about(d: dict) -> str:
    v = d["versions"]
    validator = d["validator"].split(" (", 1)[0] if d["validated"] else "not run for this report"
    return (f"<p>The numbers on this page come from one run of the gateway, finished {escape(_when(d['generated']))}"
            f". This page only displays that run's report: it does not check, score or "
            f"decide anything itself.</p>"
            f"<p>Official validator: {escape(validator)}. Packages: AU Core {escape(v.get('hl7.fhir.au.core', '?'))}, "
            f"AU Base {escape(v.get('hl7.fhir.au.base', '?'))}, FHIR {escape(v.get('hl7.fhir.r4.core', '?'))}.</p>")


# Where a Showcase page looks for the latest verified run's numbers: the copy CI publishes with the
# project site (GitHub Pages), which only ever holds a build from main with no package substitutions.
LIVE_URL = site.SITE_URL + "showcase/live.json"
LIVE_SCHEMA = 1        # bump when the slots below change, so older pages ignore a file they can't use


def run_parts(data: dict) -> dict:
    """Every part of the page that depends on the run (the report), rendered once: the page is built
    with them, and live.json carries the same strings so a page built from an earlier run can show
    this one. Display only: nothing is recomputed in the browser."""
    return {"html": {"figures": figures(data), "scale_lead": escape(scale_lead(data)), "legend": legend_html(data),
                     "gates": gates_html(data), "provenance": provenance.html(data["data_sources"]),
                     "about": about(data)},
            "au_core": data["versions"].get("hl7.fhir.au.core", "?"),
            "scene": json.loads(scene_data(data))}


def live_json(data: dict) -> str:
    """live.json: this run's parts, with what a page needs to decide whether to use them."""
    return json.dumps({"schema": LIVE_SCHEMA, "generated": data["generated"], "substitutions": data["substitutions"],
                       **run_parts(data)}, ensure_ascii=False, indent=1) + "\n"


def render(data: dict, ex: dict, ref: dict | None = None) -> str:
    page = PAGE.read_text(encoding="utf-8")
    ref = ref or refusal()
    parts = run_parts(data)
    read_line, read_rows = read_html(ex)
    chips, fhir, maps = translate_html(ex)
    ref_line, ref_reads, finding = refuse_html(ref)
    href = {key: address for key, _, address in site.PAGES}
    banner = ('<div class="banner" role="note"><b>Not for publishing.</b> This page was built from a run that used '
              'stand-in FHIR packages, so its numbers are not real conformance results.</div>'
              if data["substitutions"] else "")
    nav = "".join(f'<li><a href="#{a}">{escape(label)}</a></li>' for a, label in SECTIONS[:6])
    fill = {
        "__BANNER__": banner,
        "__NAV__": nav,
        "__LINK_RESULTS__": escape(href["results"]),
        "__AU_CORE__": escape(data["versions"].get("hl7.fhir.au.core", "?")),
        "__MESSAGE__": intro_html(),
        "__READ_LINE__": read_line,
        "__READ_ROWS__": read_rows,
        "__CHIPS__": chips,
        "__FHIR_LINES__": fhir,
        "__MAPPINGS__": maps,
        "__EXAMPLE_FILE__": escape(ex["file"]),
        "__EXAMPLE_RECORD__": escape(ex["record_id"]),
        "__REFUSE_LINE__": ref_line,
        "__REFUSE_VALUE__": escape(ref["value"]),
        "__REFUSE_READINGS__": ref_reads,
        "__FINDING__": finding,
        "__REFUSAL_FILE__": escape(ref["file"]),
        "__GATES__": parts["html"]["gates"],
        "__SCALE_LEAD__": parts["html"]["scale_lead"],
        "__FIGURES__": parts["html"]["figures"],
        "__LEGEND__": parts["html"]["legend"],
        "__SCENE_DATA__": scene_data(data),
        "__LIVE__": json.dumps({"url": LIVE_URL, "schema": LIVE_SCHEMA, "generated": data["generated"]}).replace("</", "<\\/"),
        "__EXPLORE__": explore_html(),
        "__PROVENANCE__": parts["html"]["provenance"],
        "__PROVENANCE_CSS__": provenance.CSS,
        "__ABOUT__": parts["html"]["about"],
        "__REPO__": escape(site.REPO_URL),
        "__PORTFOLIO__": escape(site.PORTFOLIO_URL),
        "__CANONICAL__": escape(site.SHOWCASE_HOME),
        "__LEGAL__": site.LEGAL,
    }
    repeatable = {"__LINK_RESULTS__", "__AU_CORE__", "__NAV__"}   # named in several places (the chapters: top bar and foot bar)
    for marker, html in fill.items():
        n = page.count(marker)
        if n == 0 or (n > 1 and marker not in repeatable):
            raise ValueError(f"page must contain {marker} exactly once")
        page = page.replace(marker, html)
    return page


def build(out: Path, report_path: Path, allow_substituted: bool = False) -> Path:
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if report.get("package_substitutions") and not allow_substituted:
        raise SubstitutedReport(f"{report_path} was made with stand-in packages; its numbers must not be published "
                                "(pass --allow-substituted for a local preview)")
    out.mkdir(parents=True, exist_ok=True)
    # The page's own fonts (SIL OFL, licences beside them) and smooth-scroll script (MIT), served beside it.
    shutil.copytree(ASSETS, out / "assets", dirs_exist_ok=True)
    data = build_data(report)
    html = render(data, example())
    page = out / "index.html"
    page.write_text(html, encoding="utf-8", newline="\n")
    # The run's numbers on their own: published with the project site, they are what every Showcase
    # page (wherever it is served) loads to show the latest verified run.
    (out / "live.json").write_text(live_json(data), encoding="utf-8", newline="\n")
    (out / "_headers").write_text(headers(html), encoding="utf-8", newline="\n")
    return page


def headers(html: str) -> str:
    """Cloudflare's _headers file (read by Workers static assets): browser security headers for the page. Its scripts are
    allowed by their exact hashes (the page's own inline scripts, nothing injected), and it may
    load only its own files, plus the project site's live.json: no other site, no forms, no framing."""
    inline = re.findall(r"<script>(.*?)</script>", html, re.S)
    hashes = " ".join("'sha256-" + base64.b64encode(hashlib.sha256(js.encode("utf-8")).digest()).decode() + "'"
                      for js in inline)
    live = "/".join(LIVE_URL.split("/")[:3])      # the project site's origin, where live.json is published
    csp = ("default-src 'none'; "
           f"script-src 'self' {hashes}; connect-src 'self' {live}; "
           "style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; "
           "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    return ("/*\n"
            f"  Content-Security-Policy: {csp}\n"
            "  X-Content-Type-Options: nosniff\n"
            "  Referrer-Policy: strict-origin-when-cross-origin\n"
            "  Permissions-Policy: camera=(), microphone=(), geolocation=()\n"
            "/assets/*\n"
            "  Cache-Control: public, max-age=86400\n")

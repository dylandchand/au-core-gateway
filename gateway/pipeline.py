"""The end-to-end run: HL7 v2 files -> canonical -> AU Core FHIR -> validator -> report.

Two passes over the input, because an Observation must reference its patient:

  Pass 1  registrations (ADT)  -> PatientRecord -> AU Core Patient + trace
  Pass 2  lab results (ORU^R01) -> LabReport, linked to a registered patient (IHI, then MRN,
          then Medicare; identifiers that name two people are refused); each result that passed ingest checks -> AU Core pathology
          Observation + trace. Results stream through, so memory stays flat at any volume.
  Then    one validator run over every Patient and the selected Observations
  Report  every issue joined back to its HL7 source field through the trace

Which Observations are validated (see ObservationSelection): all of them in small runs.
In large runs, every distinct result shape (test code, value type, unit, status) plus a
fixed-seed random sample, so the validator's hour-long job takes about a minute while every
kind of result the feed contains is still checked. The report states the coverage.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from gateway import examples, faults, provenance
from gateway.identifiers.au import ihi_problems
from gateway.ingest.hl7v2 import HL7EncodingError, split_file
from gateway.ingest.lab_adapter import extract_lab_report
from gateway.ingest.patient_adapter import extract_patient
from gateway.ingest.routing import Router
from gateway.mapping.fhir_json import dumps
from gateway.mapping.observation_builder import build_observation
from gateway.mapping.patient_builder import build_patient
from gateway.mapping.trace import locate
from gateway.model.canonical import IngestIssue, LabReport, SourceRef
from gateway.validate import validator

PATIENT_EVENTS = {"ADT^A01", "ADT^A04", "ADT^A08", "ADT^A28", "ADT^A31"}
LAB_EVENTS = {"ORU^R01"}
LINK_ORDER = ("ihi", "mrn", "medicare")      # most to least trustworthy
CATEGORIES = ("error", "could-not-check", "warning", "info")
VALIDATE_ALL_UP_TO = 2000                    # lab reports; larger runs validate a selection
NOT_VALIDATED = "not run"
SAMPLE_PER_THOUSAND = 5                      # random share validated beyond one per shape


def _issue_dict(issue: IngestIssue, stage: str, resource: str | None = None) -> dict:
    return {"stage": stage, "severity": issue.severity,
            "category": "error" if issue.severity == "error" else "warning",
            "message_id": issue.code, "expression": "", "message": issue.message,
            "source": str(issue.source), "source_locator": issue.source.locator,
            "resource": resource}


def _new_entry(kind: str, record_id: str, file: str, control_id: str,
               path: Path | None = None, lines: tuple[int, int] | None = None) -> dict:
    return {"kind": kind, "record_id": record_id, "source_file": file,
            "source_path": _display_path(path) if path else file,
            "lines": list(lines) if lines else None,
            "message_control_id": control_id, "resource": None, "issues": []}


def _record_id(path: Path, msg, seen: set) -> tuple[str, IngestIssue | None]:
    """file stem + MSH-10, unique in the run. A missing or repeated control id is flagged
    and the record is told apart by its line number instead."""
    issue = None
    rid = f"{path.stem}-{msg.control_id or f'line{msg.msh.line}'}"
    here = (str(path), msg.control_id)
    if not msg.control_id:
        issue = IngestIssue("warning", "ingest.missing-control-id", "message has no control id (MSH-10)",
                            SourceRef(path.name, msg.msh.line, "MSH-10"))
    elif here in seen:
        issue = IngestIssue("warning", "ingest.duplicate-control-id",
                            f"control id {msg.control_id!r} is used by an earlier message in this file",
                            SourceRef(path.name, msg.msh.line, "MSH-10"))
    if msg.control_id and rid in seen:       # also when a file of the same name is in another folder
        rid = f"{rid}-line{msg.msh.line}"
    seen.add(here)
    return _unique(rid, seen), issue


def _unique(rid: str, seen: set) -> str:
    """rid, or rid with the first free number after it: a record never takes another's id."""
    out, n = rid, 2
    while out in seen:
        out, n = f"{rid}-{n}", n + 1
    seen.add(out)
    return out


def _display_path(path: Path) -> str:
    """Path as shown in reports: relative to the working directory when possible, so a
    published report never carries a machine's absolute paths (home folders, runner dirs)."""
    try:
        return str(path.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return path.name


def input_files(inputs: list[Path]) -> list[Path]:
    """The .hl7 files a run reads: each file given, and every .hl7 file under each folder."""
    return sorted(p for i in inputs for p in ([i] if i.is_file() else i.rglob("*.hl7")))


def source_locations(inputs: list[Path]) -> dict[str, Path]:
    """Where each input file really is, keyed by the path the report shows (_display_path).
    The report keeps only a file's name for inputs outside the working directory, so a
    dashboard built straight after a run needs this to show the lab's original lines.
    It is passed in memory and never written to the report."""
    return {_display_path(f): f for f in input_files(inputs)}


class ObservationSelection:
    """Decides which built Observations go to the validator.

    Conformance depends on a result's shape: which test, value type, unit, status, whether it
    has a note, and how precise its time is (AU Core requires a time to at least the day, au-core-obs-02). Two
    final mg/dL glucose results timed to the second differ only in their numbers, which the
    profile does not constrain. So large runs validate the first result of every shape, plus a
    share chosen by a hash of the Observation id (the same results every run, on every machine).
    Every shape is validated by construction; whether the shape key misses something that
    matters is tested by the weekly full validation, which checks every Observation.
    """

    def __init__(self, validate_all: bool, per_thousand: int = SAMPLE_PER_THOUSAND):
        self.validate_all = validate_all
        self.per_thousand = per_thousand
        self.shapes: set[tuple] = set()
        self.shapes_validated: set[tuple] = set()
        self.built = self.selected = 0

    def choose(self, obs: dict, always: bool = False) -> bool:
        """always: validate this one whatever the sample (the built-in examples, whose
        expectations name validator findings)."""
        q = obs.get("valueQuantity", {})
        when = obs.get("effectiveDateTime", "")
        precision = {0: "none", 4: "year", 7: "month", 10: "day"}.get(len(when), "time")
        shape = (tuple((c.get("system"), c.get("code")) for c in obs["code"].get("coding", [])),
                 "Quantity" if q else "string" if "valueString" in obs else "none",
                 q.get("system"), q.get("code"), obs.get("status"), precision, "note" in obs)
        self.built += 1
        self.shapes.add(shape)
        if self.validate_all or always or shape not in self.shapes_validated:
            chosen = True
        else:
            digest = hashlib.sha256(obs["id"].encode()).digest()
            chosen = int.from_bytes(digest[:4], "big") % 1000 < self.per_thousand
        if chosen:
            self.shapes_validated.add(shape)
            self.selected += 1
        return chosen

    def summary(self) -> dict:
        return {"built": self.built, "validated": self.selected,
                "shapes": len(self.shapes), "shapes_validated": len(self.shapes_validated),
                "mode": "all" if self.validate_all else
                        f"every shape + {self.per_thousand}/1000 sample"}


CARD_AND_PERSON = 11       # digits in a Medicare number that says who: 10 for the card + 1 (IRN)


def _key(kind: str, value: str, namespace: str) -> tuple[str, ...] | None:
    """How an identifier is looked up; None when it cannot say who the patient is. IHI and
    Medicare numbers are national. A Medicare card is often shared by a family, so its number
    names one person only with the individual reference number (the 11th digit): without it, a
    child's result could be filed under a parent. An MRN is unique only within the organisation that issued it, so it is looked up
    with its issuer's system: MRN 104522 at one lab and MRN 104522 at another are different
    people, and matching on the number alone would file one person's results under another."""
    if kind == "medicare" and len(value) != CARD_AND_PERSON:
        return None
    return (kind, namespace, value) if kind == "mrn" else (kind, value)


def _patient_keys(patient: dict) -> set[tuple[str, ...]]:
    keys = set()
    for ident in patient.get("identifier", []):
        kind = {"NI": "ihi", "MR": "mrn", "MC": "medicare"}.get(ident["type"]["coding"][0]["code"])
        if kind and ident.get("value"):
            keys.add(_key(kind, ident["value"], ident.get("system", "")))
    return keys - {None}


def _index(patients: list[tuple[dict, dict]]) -> dict[tuple[str, ...], dict]:
    """Identifier -> the registration that stands for it: the latest one read, because a later
    message for the same patient (an update, or a corrected resend) replaces what was known. One
    with an error of its own never replaces one without."""
    index: dict[tuple[str, ...], dict] = {}
    for n, (entry, patient) in enumerate(patients):
        keys = _patient_keys(patient)
        reg = {"n": n, "entry": entry, "patient": patient, "keys": keys,
               "sound": not any(i["category"] == "error" for i in entry["issues"])}
        for key in keys:
            if key not in index or _supersedes(reg, index[key]):
                index[key] = reg
    return index


def _supersedes(a: dict, b: dict) -> bool:
    return (a["sound"], a["n"]) > (b["sound"], b["n"])


def _valid_ihis(keys) -> set[str]:
    """Only a well-formed IHI can contradict another: one that fails its own checks is a typing
    error, which the validator reports, not evidence of a second person."""
    return {k[1] for k in keys if k[0] == "ihi" and not ihi_problems(k[1])}


def _same_person(a: dict, b: dict) -> bool:
    """Two registrations of one patient: they share an identifier and their IHIs do not disagree."""
    ia, ib = _valid_ihis(a["keys"]), _valid_ihis(b["keys"])
    return bool(a["keys"] & b["keys"]) and not (ia and ib and ia.isdisjoint(ib))


def _contradiction(match: dict, given: list[tuple[tuple[str, ...], object]], index: dict):
    """The first identifier in the report that belongs to someone other than the matched patient."""
    registered_ihi = _valid_ihis(match["keys"])
    for key, ident in given:
        if key in match["keys"]:
            continue
        other = index.get(key)
        if other is not None and not _same_person(match, other):
            return ident, f"registered to another patient ({other['entry']['record_id']})"
        if other is None and registered_ihi and _valid_ihis([key]):
            return ident, "not the IHI this patient is registered with"
    return None


def _link_one(entry: dict, report: LabReport, index: dict, sex_map: dict | None = None) -> dict | None:
    """Attach one lab report to a registered patient, or flag it. Returns the Patient.
    sex_map: the report's own rules for PID-8, to compare it with the registration."""
    by_kind: dict[str, list] = {}
    for i in report.patient_identifiers:
        if i.value.value:
            by_kind.setdefault(i.kind, []).append(i)
    given = [(key, ident) for kind in LINK_ORDER for ident in by_kind.get(kind, [])   # strongest first
             if (key := _key(kind, ident.value.value, ident.namespace)) is not None]
    hits = [(index[key], ident) for key, ident in given if key in index]
    match, used = hits[0] if hits else (None, None)
    clash = _contradiction(match, given, index) if match else None
    if clash:
        ident, why = clash
        entry["linked_patient"] = None
        entry["issues"].append(_issue_dict(IngestIssue(
            "error", "link.conflicting-identifiers",
            f"the {used.kind.upper()} matches {match['entry']['record_id']}, but the {ident.kind.upper()} "
            f"{ident.value.value!r} is {why}; not filed under either", ident.value.source), "link"))
        return None
    for other, _ in hits[1:]:                # the same patient's later registration is the current one
        if _same_person(match, other) and _supersedes(other, match):
            match = other
    if match is None:
        card_only = any(len(i.value.value) != CARD_AND_PERSON for i in by_kind.get("medicare", []))
        entry["linked_patient"] = None
        entry["issues"].append(_issue_dict(IngestIssue(
            "error", "link.orphan-result",
            "no registered patient matches this report's identifiers "
            f"({', '.join(sorted(by_kind)) or 'none'})"
            + ("; a Medicare number without its individual reference number does not say who" if card_only else ""),
            report.identifiers_source or SourceRef(report.source_file, 0, "PID-3")), "link"))
        return None
    patient = match["patient"]
    entry["linked_patient"] = match["entry"]["record_id"]
    entry["linked_by"] = used.kind
    registered_family = (patient.get("name") or [{}])[0].get("family", "")
    # Compare only what both sides recorded: a value missing from the registration is already
    # reported on the Patient, and is not a mismatch.
    if report.patient_family and report.patient_family.value and registered_family \
            and report.patient_family.value.casefold() != registered_family.casefold():
        entry["issues"].append(_issue_dict(IngestIssue(
            "warning", "link.demographic-mismatch",
            f"family name {report.patient_family.value!r} differs from registered "
            f"{registered_family!r} for the same {used.kind.upper()}",
            report.patient_family.source), "link"))
    registered_given = ((patient.get("name") or [{}])[0].get("given") or [""])[0]
    if report.patient_given and report.patient_given.value and registered_given \
            and report.patient_given.value.casefold() != registered_given.casefold():
        entry["issues"].append(_issue_dict(IngestIssue(
            "warning", "link.demographic-mismatch",
            f"given name {report.patient_given.value!r} differs from registered "
            f"{registered_given!r} for the same {used.kind.upper()}",
            report.patient_given.source), "link"))
    sex = (sex_map or {}).get(report.patient_sex.value) if report.patient_sex else None
    if sex and patient.get("gender") and "unknown" not in (sex, patient["gender"]) and sex != patient["gender"]:
        entry["issues"].append(_issue_dict(IngestIssue(
            "warning", "link.demographic-mismatch",
            f"sex {sex!r} differs from registered {patient['gender']!r} for the same {used.kind.upper()}",
            report.patient_sex.source), "link"))
    if report.patient_birth_date and report.patient_birth_date.value and patient.get("birthDate") \
            and report.patient_birth_date.value != patient["birthDate"]:
        entry["issues"].append(_issue_dict(IngestIssue(
            "warning", "link.demographic-mismatch",
            f"birth date {report.patient_birth_date.value} differs from registered "
            f"{patient.get('birthDate')} for the same {used.kind.upper()}",
            report.patient_birth_date.source), "link"))
    return patient


def _link(patients: list[tuple[dict, dict]], labs: list[tuple[dict, LabReport]]) -> None:
    """Link a batch of lab reports (kept for callers and tests that link without building)."""
    index = _index(patients)
    for entry, report in labs:
        _link_one(entry, report, index)


def _messages(path: Path, entries: list[dict], seen: set) -> list:
    """The readable messages of one file. Each message that cannot be read becomes a failed
    record of its own, and the rest carry on; a file that is not UTF-8 is not read at all."""
    try:
        messages, errors = split_file(path)
    except HL7EncodingError as exc:
        messages, errors = [], [exc]
    alone = not messages and len(errors) == 1
    for exc in errors:
        rid = _unique(path.stem if alone else f"{path.stem}-line{exc.line}", seen)
        entry = _new_entry("unparseable", rid, path.name, "", path)
        code = "ingest.bad-encoding" if isinstance(exc, HL7EncodingError) else "ingest.parse-error"
        entry["issues"].append(_issue_dict(IngestIssue(
            "error", code, str(exc), SourceRef(path.name, exc.line, "")), "ingest"))
        entries.append(entry)
    return messages


def run(inputs: list[Path], source: str, out_dir: Path, validate_all_observations: bool | None = None,
        sample_per_thousand: int = SAMPLE_PER_THOUSAND, fault_ledger: Path | None = None,
        example_expectations: Path | None = None, validate: bool = True,
        traces_out: dict | None = None) -> dict:
    """fault_ledger: faults.json from scripts/inject_faults.py; adds a "faults" section that
    measures detection against it (gateway/faults.py).
    example_expectations: fixtures/expectations.yaml; when the run includes the built-in
    examples next to it, adds an "examples" section checking each one (gateway/examples.py).
    validate=False skips the official validator (the browser inspector cannot run it): the
    report says so in "validator", and statuses then reflect the gateway's own checks only.
    traces_out: filled with each written resource file's trace (FHIR path -> HL7 source).
    source: a rules file name to apply to every message, or "auto" to choose each message's
    rules by its sender (MSH-3, MSH-4; gateway/ingest/routing.py)."""
    router = Router(source)
    resources_dir = out_dir / "resources"
    resources_dir.mkdir(parents=True, exist_ok=True)
    for old in resources_dir.glob("*.json"):
        old.unlink()

    files = input_files(inputs)
    started = datetime.now(timezone.utc)
    entries: list[dict] = []
    traces: dict[str, dict[str, SourceRef]] = {}
    owner: dict[str, dict] = {}                  # resource file -> report entry it belongs to
    patients: list[tuple[dict, dict]] = []
    lab_files: list[Path] = []
    lab_count = 0
    seen_ids: set = set()                        # record ids, and (file, control id) pairs
    fixtures = Path(example_expectations).parent if example_expectations is not None else None
    example_files = {f for f in files if fixtures and examples.group_of(f, fixtures)}

    # Pass 1: registrations.
    for path in files:
        for msg in _messages(path, entries, seen_ids):
            span = (msg.segments[0].line, msg.segments[-1].line)
            if msg.message_type in LAB_EVENTS:
                lab_count += 1
                if not lab_files or lab_files[-1] != path:
                    lab_files.append(path)
                continue
            record_id, id_issue = _record_id(path, msg, seen_ids)
            if msg.message_type not in PATIENT_EVENTS:
                entry = _new_entry("unsupported", record_id, path.name, msg.control_id, path, span)
                entry["issues"].append(_issue_dict(IngestIssue(
                    "warning", "ingest.unsupported-message",
                    f"message type {msg.message_type!r} is not handled; skipped",
                    SourceRef(path.name, msg.msh.line, "MSH-9")), "ingest"))
                entries.append(entry)
                continue
            entry = _new_entry("patient", record_id, path.name, msg.control_id, path, span)
            if id_issue:
                entry["issues"].append(_issue_dict(id_issue, "ingest"))
            name, rules = router.rules_for(msg)
            if name is None:                     # no rules for this sender: not read at all
                entry["issues"].append(_issue_dict(rules, "ingest"))
                entries.append(entry)
                continue
            rec, issues = extract_patient(msg, name, rules)
            entry["issues"] += [_issue_dict(i, "ingest") for i in issues]
            if rec is not None:
                rec.record_id = record_id
                patient, trace, map_issues = build_patient(rec, rules)
                entry["issues"] += [_issue_dict(i, "mapping") for i in map_issues]
                resource_file = f"{patient['id']}.json"
                (resources_dir / resource_file).write_text(dumps(patient), encoding="utf-8")
                entry["resource"] = resource_file
                traces[resource_file] = trace
                owner[resource_file] = entry
                patients.append((entry, patient))
            entries.append(entry)

    # Pass 2: lab results, linked and converted as they stream past.
    index = _index(patients)
    if validate_all_observations is None:
        validate_all_observations = lab_count <= VALIDATE_ALL_UP_TO
    selection = ObservationSelection(validate_all_observations, sample_per_thousand)
    for path in lab_files:
        for msg in split_file(path)[0]:          # unreadable messages were reported in pass 1
            if msg.message_type not in LAB_EVENTS:
                continue
            span = (msg.segments[0].line, msg.segments[-1].line)
            record_id, id_issue = _record_id(path, msg, seen_ids)
            entry = _new_entry("lab-report", record_id, path.name, msg.control_id, path, span)
            entries.append(entry)
            if id_issue:
                entry["issues"].append(_issue_dict(id_issue, "ingest"))
            name, rules = router.rules_for(msg)
            if name is None:
                entry["issues"].append(_issue_dict(rules, "ingest"))
                continue
            report, issues = extract_lab_report(msg, rules)
            entry["issues"] += [_issue_dict(i, "ingest") for i in issues]
            if report is None:                   # no patient, or several: nothing can be filed
                entry["result_count"], entry["observations"] = len(msg.all("OBX")), 0
                continue
            report.record_id = record_id
            entry["result_count"] = len(report.results)
            entry["observations"] = 0
            entry["resources"] = []
            patient = _link_one(entry, report, index, rules["patient"]["sex"]["map"])
            if patient is None:
                continue
            # Results with an ingest error are not converted: the error already fails the
            # report, and a resource built from a broken value would only restate it.
            broken = {i.source.locator.split("-", 1)[0] for i in issues if i.severity == "error"}
            for result in report.results:
                if result.segment.locator in broken:
                    continue
                obs, trace, map_issues = build_observation(report, result, patient["id"], rules)
                entry["observations"] += 1
                resource_file = f"{obs['id']}.json"
                if resource_file in owner:       # a Patient may have the same id: ids are per type
                    resource_file = f"Observation-{resource_file}"
                entry["issues"] += [_issue_dict(i, "mapping", resource_file) for i in map_issues]
                if selection.choose(obs, always=path in example_files):
                    (resources_dir / resource_file).write_text(dumps(obs), encoding="utf-8")
                    traces[resource_file] = trace
                    owner[resource_file] = entry
                    entry["resources"].append(resource_file)

    # One validator run over every Patient and the selected Observations.
    validated_at = datetime.now(timezone.utc)
    results = validator.validate_folder(resources_dir) if traces and validate else {}
    for file, issues in results.items():
        entry = owner.get(file)
        if entry is None:
            continue
        for issue in issues:
            ref = locate(traces[file], issue.expression, issue.message, issue.message_id)
            entry["issues"].append({"stage": "validator", **issue.to_dict(),
                                    "source": str(ref) if ref else "",
                                    "source_locator": ref.locator if ref else "",
                                    "resource": file})
    finished = datetime.now(timezone.utc)

    for entry in entries:
        cats = [i["category"] for i in entry["issues"]]
        entry["status"] = "fail" if "error" in cats else "pass"
        entry["counts"] = {c: cats.count(c) for c in CATEGORIES}

    report = _report(entries, files, router.describe(), out_dir, selection, started, validated_at, finished, validate)
    if traces_out is not None:
        traces_out.update(traces)
    report = {"inputs": [_display_path(i) for i in inputs],
              "data_sources": provenance.describe(inputs)} | report
    if fault_ledger is not None:
        report["faults"] = faults.score(report["records"], faults.load_ledger(fault_ledger))
    if example_files:
        paths = {_display_path(f): (examples.group_of(f, fixtures), f.name) for f in example_files}
        scored = examples.score(report["records"], examples.load(example_expectations), paths)
        if scored:
            report["examples"] = scored
    (out_dir / "report.json").write_text(dumps(report, indent=1), encoding="utf-8")
    return report


def _report(entries, files, source, out_dir, selection, started, validated_at, finished,
            validate: bool = True) -> dict:
    def kind(k: str) -> list[dict]:
        return [e for e in entries if e["kind"] == k]
    labs = kind("lab-report")
    obs_failed = {i["resource"] for e in labs for i in e["issues"]
                  if i["stage"] == "validator" and i["category"] == "error"}
    obs = selection.summary() | {"failed_validation": len(obs_failed),
                                 "not_converted": sum(e.get("result_count", 0) - e.get("observations", 0)
                                                      for e in labs)}
    return {
        "generated": finished.isoformat(timespec="seconds"),
        "source_rules": source,
        "out_dir": _display_path(out_dir),
        "validator": validator.validator_version() if validate else NOT_VALIDATED,
        "versions": validator.config()["packages"],
        "terminology_server": validator.config()["terminology"]["server"],
        "package_substitutions": validator.substitutions(),
        "timing_seconds": {"ingest_and_mapping": round((validated_at - started).total_seconds(), 1),
                           "validation_and_linking": round((finished - validated_at).total_seconds(), 1)},
        "summary": {
            "files": len(files),
            "records": len(entries),
            "passed": sum(e["status"] == "pass" for e in entries),
            "failed": sum(e["status"] == "fail" for e in entries),
            "patients": {"total": len(kind("patient")),
                         "passed": sum(e["status"] == "pass" for e in kind("patient"))},
            "lab_reports": {"total": len(labs),
                            "linked": sum(bool(e.get("linked_patient")) for e in labs),
                            "orphans": sum(e.get("linked_patient") is None and "result_count" in e for e in labs),
                            "results": sum(e.get("result_count", 0) for e in labs),
                            "passed": sum(e["status"] == "pass" for e in labs)},
            "observations": obs,
            **{c: sum(e["counts"][c] for e in entries) for c in CATEGORIES},
        },
        "records": entries,
    }


def print_summary(report: dict, max_failures: int = 25) -> None:
    s = report["summary"]
    p, lab, obs = s["patients"], s["lab_reports"], s["observations"]
    print(f"\nFiles: {s['files']}   records: {s['records']}   passed: {s['passed']}   failed: {s['failed']}")
    print(f"Patients:     {p['passed']}/{p['total']} conform to AU Core")
    print(f"Lab reports:  {lab['linked']}/{lab['total']} linked to a registered patient "
          f"({lab['results']} results, {lab['orphans']} orphan{'' if lab['orphans'] == 1 else 's'})")
    print(f"Observations: {obs['built']} built, {obs['validated']} validated "
          f"({obs['shapes_validated']}/{obs['shapes']} result shapes; {obs['mode']}), "
          f"{obs['failed_validation']} failed, {obs['not_converted']} results not converted")
    print(f"Issues:       {s['error']} errors, {s['could-not-check']} could-not-check, "
          f"{s['warning']} warnings, {s['info']} info")
    t = report["timing_seconds"]
    print(f"Time:         {t['ingest_and_mapping']}s ingest + mapping, "
          f"{t['validation_and_linking']}s validation")
    if "faults" in report:
        print_fault_summary(report["faults"])
    if "examples" in report:
        e = report["examples"]
        c, b = e["clean"], e["broken"]
        print(f"Examples:     {b['as_expected']}/{b['files']} broken examples showed exactly their expected problem; "
              f"{c['passed']}/{c['records']} records in {c['files']} clean example files passed")
        for item in b["items"]:
            if not item["as_expected"]:
                print(f"  NOT AS EXPECTED {item['file']}: missing {[m['id'] for m in item['missing']]}, "
                      f"unexpected {[u['id'] for u in item['unexpected']]} {item['reason']}".rstrip())
    if report["package_substitutions"]:
        print(f"NOTE: {len(report['package_substitutions'])} package substitutions in effect "
              "(offline bootstrap). Do not publish these numbers.")
    failing = [e for e in report["records"] if e["status"] == "fail"]
    passing = [e for e in report["records"] if e["status"] == "pass"]
    print()
    for e in failing[:max_failures]:
        print(f"  [FAIL] {e['record_id']}")
        for i in e["issues"]:
            if i["category"] == "error":
                where = i["source"] or i["expression"]
                print(f"         {where:<34} {i['message_id'].split('#')[-1]}: {i['message'][:90]}")
    if len(failing) > max_failures:
        print(f"  ... and {len(failing) - max_failures} more failing records (see report.json)")
    if len(passing) <= 10:
        for e in passing:
            print(f"  [PASS] {e['record_id']}")
    else:
        print(f"  [PASS] {len(passing)} records")


def print_fault_summary(f: dict) -> None:
    c, ft = f["clean_records"], f["faulted_records"]
    print(f"Faults:       {f['detected']}/{f['injected']} injected faults detected at the right field; "
          f"{c['false_alarms']} false alarms on {c['total']} untouched records")
    print(f"Collateral:   {f['collateral_findings']} findings at fields the injector did not change")
    print(f"Pass rate:    {c['passed']}/{c['total']} untouched records, {ft['passed']}/{ft['total']} faulted records")
    for line in f.get("false_alarm_details", []):
        print(f"  false alarm {line}")
    for t in f["types"]:
        caught = "+".join(st for st in f["stages"] if t["caught_by"][st]) or "nothing"
        confirmed = "+".join(st for st in f["stages"] if t["confirmed_by"][st])
        print(f"  fault {t['name']:<24} {t['detected']}/{t['injected']} detected, caught by {caught}"
              + (f", confirmed by {confirmed}" if confirmed else ""))

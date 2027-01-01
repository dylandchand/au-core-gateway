"""Which registered patient a lab report belongs to, or why nobody can be said.

Filing a result under the wrong person is the worst thing this gateway could do, so the rule is:
take the patient who fits the report's identifiers best, and refuse when two people fit.

  1. Every registration stands as it was sent: nothing is merged. Two registrations are taken as
     one patient only on positive evidence (_relation), never because nothing speaks against it.
  2. A report is matched on IHI, then MRN, then Medicare number. The registration that matches on
     most, strongest first, wins. If that patient was registered more than once, the one that
     agrees best with the report stands for them, then the latest; one with an error of its own
     never replaces one without.
  3. If two people fit equally well, the report's own name and birth date may settle it. If they
     do not, or an identifier names somebody else, the report is filed under nobody
     (link.conflicting-identifiers).

What counts as an identifier: an IHI or Medicare number that passes its own check, and an MRN with
its issuer. A mistyped number, a placeholder (all zeros) or HL7's null ("") says nothing about who.
Some identifiers count only when the report's own name and birth date confirm them:
  - a Medicare number. A family shares the card, so it needs the individual reference number (the
    11th digit), and even then hospitals register newborns under their mother's number. It never
    overrules the lab's own MRN.
  - an IHI or MRN that a later registration of what looks like the same patient has changed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from gateway.identifiers.au import ihi_problems, medicare_problems
from gateway.model.canonical import LabReport, SourceRef

LINK_ORDER = ("ihi", "mrn", "medicare")      # most to least trustworthy
KINDS = {"NI": "ihi", "MR": "mrn", "MC": "medicare"}
CARD_AND_PERSON = 11       # digits in a Medicare number that says who: 10 for the card + 1 (IRN)
# A report that fits more than one person: filed under nobody, whoever is registered.
REFUSED = ("link.conflicting-identifiers", "ingest.several-patients")
HL7_NULL = '""'            # HL7 v2 for "this value is deleted": the same on every patient that has it
SAME, UNSURE, DIFFERENT = "same", "unsure", "different"

Key = tuple[str, ...]
Details = dict[str, str]   # family, given, birth date, sex; "" when not recorded


@dataclass(eq=False)
class Registration:
    entry: dict            # its report entry
    patient: dict          # its AU Core Patient
    keys: set[Key]
    details: Details
    sound: bool            # it has no error of its own
    n: int                 # when it was read
    deleted: set[Key] = field(default_factory=set)       # slots it explicitly empties ("")
    doubtful: set[Key] = field(default_factory=set)      # keys a later registration changed

    @property
    def record_id(self) -> str:
        return self.entry["record_id"]


def key(kind: str, value: str, namespace: str) -> Key | None:
    """How an identifier is looked up; None when it cannot say who the patient is. IHI and
    Medicare numbers are national. An MRN is unique only within the organisation that issued it,
    so it is looked up with its issuer's system: MRN 104522 at one lab and at another are
    different people."""
    if value in ("", HL7_NULL):
        return None
    if kind == "ihi":
        return None if ihi_problems(value) else (kind, value)
    if kind == "medicare":
        return None if len(value) != CARD_AND_PERSON or medicare_problems(value) else (kind, value)
    return (kind, namespace, value)


def _slot(k: Key) -> Key:
    """What an identifier is one of: a person's IHI, their Medicare number, their MRN at one issuer."""
    return k[:-1]


def _slots(keys: set[Key]) -> set[Key]:
    return {_slot(k) for k in keys}


def _strong(keys) -> set[Key]:
    return {k for k in keys if k[0] != "medicare"}


def _differ(a: set[Key], b: set[Key], kind: str) -> bool:
    """Both have an identifier of this kind (an MRN: from the same issuer) and it is not the same."""
    return any({k for k in a if _slot(k) == s}.isdisjoint({k for k in b if _slot(k) == s})
               for s in _slots(a) & _slots(b) if s[0] == kind)


def _registration(entry: dict, patient: dict, n: int) -> Registration:
    keys, deleted = set(), set()
    for i in patient.get("identifier", []):
        if (kind := KINDS.get(i["type"]["coding"][0]["code"])) and i.get("value"):
            namespace = i.get("system", "")
            if k := key(kind, i["value"], namespace):
                keys.add(k)
            elif i["value"] == HL7_NULL:
                deleted.add((kind, namespace) if kind == "mrn" else (kind,))
    name = (patient.get("name") or [{}])[0]
    details = {"family": name.get("family", "").casefold(), "given": (name.get("given") or [""])[0].casefold(),
               "birth date": patient.get("birthDate", ""), "sex": patient.get("gender", "")}
    return Registration(entry, patient, keys, _known(details), not any(i["category"] == "error" for i in entry["issues"]),
                        n, deleted)


def _known(details: Details) -> Details:
    return details | {"sex": "" if details["sex"] == "unknown" else details["sex"]}


def _report_details(report: LabReport, sex_map: dict) -> Details:
    def text(t) -> str:
        return t.value if t and t.value and t.value != HL7_NULL else ""
    return _known({"family": text(report.patient_family).casefold(), "given": text(report.patient_given).casefold(),
                   "birth date": text(report.patient_birth_date), "sex": sex_map.get(text(report.patient_sex), "")})


def _agree(a: Details, b: Details) -> set[str]:
    return {d for d in a if a[d] and a[d] == b[d]}


def _clash(a: Details, b: Details) -> set[str]:
    return {d for d in a if a[d] and b[d] and a[d] != b[d]}


def _confirms(a: Details, b: Details) -> bool:
    """The given name and birth date are in both, and the same: enough to say who in a family."""
    return {"given", "birth date"} <= _agree(a, b)


def _fits(a: Details, b: Details) -> bool:
    """Nothing differs, and the given name and at least one more detail are the same."""
    same = _agree(a, b)
    return not _clash(a, b) and "given" in same and len(same) >= 2


def _relation(a: Registration, b: Registration) -> str:
    """Are two registrations of one patient? A shared Medicare number never says so (a mother and
    her newborns share it), and a single shared IHI or MRN may have been typed onto the wrong
    person, so the details must speak for it."""
    shared = {k[0] for k in _strong(a.keys & b.keys)}
    if not shared:
        return DIFFERENT
    agree, clash = _agree(a.details, b.details), _clash(a.details, b.details)
    if len(shared) == 2 or (_confirms(a.details, b.details) and "sex" not in clash) \
            or (not clash and {"family", "given"} <= agree):
        return SAME                          # also when a name was corrected, or a surname changed
    if {"given", "birth date"} <= clash or (len(clash) >= 2 and not agree & {"given", "birth date"}):
        return DIFFERENT
    return UNSURE


def index(patients: list[tuple[dict, dict]]) -> dict[Key, list[Registration]]:
    """Identifier -> the registrations that carry it, from registrations in the order read."""
    registered: dict[Key, list[Registration]] = {}
    for n, (entry, patient) in enumerate(patients):
        new = _registration(entry, patient, n)
        for old in {r: None for k in _strong(new.keys) for r in registered.get(k, [])}:
            if new.sound or not old.sound:
                _supersede(old, new, registered)
        for k in new.keys | {_name(new.details)}:
            registered.setdefault(k, []).append(new)
    return registered


def _name(details: Details) -> Key:
    """Registrations are also listed by name, to see who else a Medicare number could mean."""
    return ("name", details["family"], details["given"])


def _supersede(old: Registration, new: Registration, registered: dict[Key, list[Registration]]) -> None:
    """A later registration of the same patient that changes or deletes an identifier. A person has
    one IHI, so the old one names them no more. An old MRN may be a second number of theirs or a
    mistake, and when it is unsure who the later registration is, so may the IHI: in doubt."""
    relation = _relation(old, new)
    for k in [k for k in _strong(old.keys - new.keys) if _slot(k) in _slots(new.keys) | new.deleted]:
        if k[0] == "ihi" and relation == SAME:
            old.keys.discard(k)
            registered[k].remove(old)
        elif relation == SAME or (relation == UNSURE and k[0] == "ihi"):
            old.doubtful.add(k)


def _related(r: Registration, registered: dict[Key, list[Registration]], *relations: str) -> list[Registration]:
    """The other registrations that stand in one of these relations to this one."""
    others = {o: None for k in _strong(r.keys) for o in registered.get(k, []) if o is not r}
    return [o for o in others if _relation(r, o) in relations]


def _issue(severity: str, code: str, message: str, source: SourceRef) -> dict:
    return {"stage": "link", "severity": severity, "category": severity, "message_id": code, "expression": "",
            "message": message, "source": str(source), "source_locator": source.locator, "resource": None}


def _candidates(given: dict, details: Details, registered: dict[Key, list[Registration]]) -> list[Registration]:
    """The registrations the report could belong to, all with the same, best fit."""
    keys = set(given)
    matched = list({r: None for k in given for r in registered.get(k, [])})
    solid = [r for r in matched if _strong(keys & r.keys) - r.doubtful]
    if solid:
        def fit(r: Registration) -> tuple:
            return tuple(any(k[0] == kind for k in keys & r.keys) for kind in ("ihi", "mrn"))
        best = max(solid, key=lambda r: (fit(r), r.sound, r.n))
        return [r for r in solid if _strong(keys & r.keys) == _strong(keys & best.keys)]
    # Only weak evidence: the details must confirm it, on this registration or a later one of theirs.
    found = {}
    for r in matched:
        confirmed = _confirms if not _strong(keys & r.keys) else _fits
        for who in [r] + _related(r, registered, SAME, UNSURE):
            if confirmed(details, who.details) and not _differ(keys, who.keys, "mrn"):
                found[who] = None
                if confirmed is _confirms:   # a card is not enough if anyone else fits the name and birth date
                    found |= {o: None for o in matched + registered[_name(who.details)] if not _clash(details, o.details)}
                break
    return list(found)


def _settle(tied: list[Registration], given: dict, details: Details) -> list[Registration]:
    """Several registrations share the identifier that matched: those the rest of the report points to."""
    card = {k for k in given if k[0] == "medicare"}
    on_card = [r for r in tied if card & r.keys]
    others_out = bool(on_card) and all(_differ(card, r.keys, "medicare") for r in tied if r not in on_card)
    return [r for r in tied if not _clash(details, r.details) and (r in on_card or not (on_card and _differ(card, r.keys, "medicare")))
            and (_fits(details, r.details) or (r in on_card and others_out))]


def link(entry: dict, report: LabReport, registered: dict[Key, list[Registration]],
         sex_map: dict | None = None) -> dict | None:
    """Attach one lab report to a registered patient, or flag it. Returns the Patient.
    sex_map: the report's own rules for PID-8, to compare it with the registration."""
    def flag(severity: str, code: str, message: str, source: SourceRef) -> None:
        entry["issues"].append(_issue(severity, code, message, source))

    def refuse(message: str, source: SourceRef) -> None:
        flag("error", "link.conflicting-identifiers", message, source)

    sent = sorted((i for i in report.patient_identifiers if i.value.value and i.kind in LINK_ORDER),
                  key=lambda i: LINK_ORDER.index(i.kind))
    given: dict[Key, object] = {}            # lookup key -> the report's identifier, strongest first
    for i in sent:
        if (k := key(i.kind, i.value.value, i.namespace)) is not None:
            given.setdefault(k, i)
    details = _report_details(report, sex_map or {})

    entry["linked_patient"] = None
    found = _candidates(given, details, registered)
    if not found:
        flag("error", "link.orphan-result",
             f"no registered patient matches this report's identifiers ({', '.join(sorted({i.kind for i in sent})) or 'none'})"
             + _why_not(sent, given, registered), report.identifiers_source or SourceRef(report.source_file, 0, "PID-3"))
        return None

    def patient_of(r: Registration) -> list[Registration]:
        return [r] + _related(r, registered, SAME)

    best = max(found, key=lambda r: (r.sound, r.n))
    person = patient_of(best)
    # The identifier that matched: on one of them or, for a Medicare number, on an earlier registration.
    used = next((i for k, i in given.items() if k in best.keys), None) or next(i for k, i in given.items() if registered.get(k))
    if any(r not in person for r in found):  # two people fit equally well
        rival = next(r for r in found if r not in person)
        # An IHI that two plainly different people hold proves nothing; that is for a person to settle.
        settled = [] if used.kind == "medicare" or (used.kind == "ihi" and _relation(best, rival) == DIFFERENT) \
            else _settle(found, given, details)
        if settled:
            best = max(settled, key=lambda r: (r.sound, r.n))
            person = patient_of(best)
        if not settled or any(r not in person for r in settled):
            return refuse(f"the {used.kind.upper()} fits two different patients ({rival.record_id} and "
                          f"{best.record_id}), and nothing else in the report says which; not filed under either",
                          used.value.source)

    # One patient can be registered at two labs with nothing in common but their details. A report
    # that quotes both numbers, with those same details, says they are one.
    for k in _strong(given):
        for other in registered.get(k, []):
            if other not in person and _confirms(details, best.details) and _confirms(details, other.details) \
                    and not _clash(best.details, other.details) \
                    and not any(_differ({k for r in person for k in r.keys}, other.keys, kind) for kind in LINK_ORDER):
                person.append(other)

    known = {k for r in person for k in r.keys}
    used = next((i for k, i in given.items() if k in known), used)
    clash = _conflict(person, given, details, registered)
    if clash:
        ident, why = clash
        return refuse(f"the {used.kind.upper()} matches {best.record_id}, but the {ident.kind.upper()} "
                      f"{ident.value.value!r} {why}; not filed under either", ident.value.source)

    best = max(person, key=lambda r: (r.sound, len(_agree(details, r.details)) - len(_clash(details, r.details)),
                                      len(r.keys & set(given)), r.n))
    entry["linked_patient"], entry["linked_by"] = best.record_id, used.kind
    _compare(report, best, known, registered, sent, used, sex_map or {}, flag)
    return best.patient


def _why_not(sent: list, given: dict, registered: dict[Key, list[Registration]]) -> str:
    """The rest of the sentence when an identifier is known but does not say who."""
    if any(registered.get(k) for k in _strong(given)):
        return "; one is on a registration that was changed later, and nothing else in the report confirms who it is"
    if any(registered.get(k) for k in given):
        return ("; the Medicare number is registered, but families share one and nothing else in the report confirms "
                "who it is")
    if any(i.kind == "medicare" and len(i.value.value) != CARD_AND_PERSON for i in sent):
        return "; a Medicare number without its individual reference number does not say who"
    return ""


def _conflict(person: list[Registration], given: dict, details: Details,
              registered: dict[Key, list[Registration]]) -> tuple[object, str] | None:
    """The identifier that shows the report cannot be filed under this patient, and why."""
    known = {k for r in person for k in r.keys}
    for k, ident in given.items():
        if any(k in r.keys and k not in r.doubtful for r in person):
            continue
        others = [r for r in registered.get(k, []) if r not in person and k not in r.doubtful]
        if k[0] == "medicare":               # a relative on the same card is not a second person, unless
            others = [r for r in others      # this patient has another card, or the details are the relative's
                      if k not in known and (_differ({k}, known, "medicare") or (
                          _confirms(details, r.details) and not any(_confirms(details, p.details) for p in person)))]
        if others:
            return ident, f"is registered to another patient ({others[0].record_id})"
        if k[0] == "ihi" and _differ({k}, known, "ihi"):
            return ident, "is not the IHI this patient is registered with"
    return None


def _compare(report: LabReport, best: Registration, known: set[Key], registered: dict[Key, list[Registration]],
             sent: list, used, sex_map: dict, flag) -> None:
    """Warn about every detail that differs from the registration: a person should look. Only what
    both sides recorded is compared: a value missing from the registration is already reported on
    the Patient, and is not a mismatch. known: every identifier this patient is registered with."""
    same = f"for the same {used.kind.upper()}"
    patient, name = best.patient, (best.patient.get("name") or [{}])[0]

    def differs(what: str, value: str, registered: str, source: SourceRef) -> None:
        flag("warning", "link.demographic-mismatch", f"{what} {value!r} differs from registered {registered!r} {same}", source)

    for i in sent:
        k = key(i.kind, i.value.value, i.namespace)
        if k in known or i.value.value == HL7_NULL:
            continue
        if i.kind == "medicare":             # a new number alone is no mismatch: cards are reissued
            others = [r for r in registered.get(k, []) if r not in _related(best, registered, SAME, UNSURE)] if k else []
            if others:
                flag("warning", "link.demographic-mismatch", f"Medicare number {i.value.value!r} is registered to "
                     f"another patient ({others[0].record_id}), perhaps family on the same card", i.value.source)
            continue
        slot = ("ihi",) if i.kind == "ihi" else ("mrn", i.namespace)
        numbers = sorted(r[-1] for r in known if _slot(r) == slot)
        if numbers:                          # an IHI that fails its check, or an MRN nobody is registered with
            differs(i.kind.upper(), i.value.value, numbers[0], i.value.source)
    family, given_name = name.get("family", ""), (name.get("given") or [""])[0]
    if report.patient_family and report.patient_family.value and family \
            and report.patient_family.value.casefold() != family.casefold():
        differs("family name", report.patient_family.value, family, report.patient_family.source)
    if report.patient_given and report.patient_given.value and given_name \
            and report.patient_given.value.casefold() != given_name.casefold():
        differs("given name", report.patient_given.value, given_name, report.patient_given.source)
    sex = sex_map.get(report.patient_sex.value) if report.patient_sex else None
    if sex and patient.get("gender") and "unknown" not in (sex, patient["gender"]) and sex != patient["gender"]:
        differs("sex", sex, patient["gender"], report.patient_sex.source)
    if report.patient_birth_date and report.patient_birth_date.value and patient.get("birthDate") \
            and report.patient_birth_date.value != patient["birthDate"]:
        differs("birth date", report.patient_birth_date.value, patient["birthDate"], report.patient_birth_date.source)

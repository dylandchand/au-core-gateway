"""Which registered patient a lab report belongs to, or why nobody can be said.

Filing a result under the wrong person is the worst thing this gateway could do, so the rule is:
take the patient who fits the report's identifiers best, and refuse when two people fit.

  1. Registrations are read into people (Person). A later registration of the same patient (an
     update, or a corrected resend) replaces what was known; one with an error of its own never
     replaces one without.
  2. A report is matched on IHI, then MRN, then Medicare number. The person who matches on the
     strongest identifier wins, and the other identifiers decide between people who share it.
  3. If an identifier names somebody else, or two people fit equally well, the report is filed
     under nobody (link.conflicting-identifiers).

What counts as an identifier: an IHI or Medicare number that passes its own check, and an MRN with
its issuer. A mistyped number, a placeholder (all zeros) or HL7's null ("") says nothing about who.
A Medicare card is shared by a family, so its number needs the individual reference number (the
11th digit); even then hospitals register newborns under their mother's number. So a Medicare
number never overrules the lab's own MRN, and on its own it files a report only when the given name
and birth date are the registered ones.
"""

from __future__ import annotations

from dataclasses import dataclass

from gateway.identifiers.au import ihi_problems, medicare_problems
from gateway.model.canonical import IngestIssue, LabReport, SourceRef

LINK_ORDER = ("ihi", "mrn", "medicare")      # most to least trustworthy
CARD_AND_PERSON = 11       # digits in a Medicare number that says who: 10 for the card + 1 (IRN)
# A report that names more than one person: filed under nobody, whoever is registered.
REFUSED = ("link.conflicting-identifiers", "ingest.several-patients")
HL7_NULL = '""'            # HL7 v2 for "this value is deleted": the same on every patient that has it

Key = tuple[str, ...]


@dataclass(eq=False)
class Person:
    """One registered patient: the registration that stands for them, and their identifiers."""
    entry: dict            # the report entry of that registration
    patient: dict          # its AU Core Patient
    keys: set[Key]
    sound: bool            # that registration has no error of its own
    n: int                 # when it was read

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


def _differ(a: set[Key], b: set[Key], kind: str) -> bool:
    """Both have an identifier of this kind (an MRN: from the same issuer) and it is not the same."""
    return any({k for k in a if _slot(k) == s}.isdisjoint({k for k in b if _slot(k) == s})
               for s in _slots(a) & _slots(b) if s[0] == kind)


def patient_keys(patient: dict) -> set[Key]:
    kinds = {"NI": "ihi", "MR": "mrn", "MC": "medicare"}
    found = (key(kinds[code], i["value"], i.get("system", "")) for i in patient.get("identifier", [])
             if (code := i["type"]["coding"][0]["code"]) in kinds and i.get("value"))
    return {k for k in found if k}


def _details(patient: dict) -> tuple[str, str, str, str]:
    name = (patient.get("name") or [{}])[0]
    gender = patient.get("gender", "")
    return (name.get("family", "").casefold(), (name.get("given") or [""])[0].casefold(),
            patient.get("birthDate", ""), "" if gender == "unknown" else gender)


def _details_agree(a: Person, b: Person) -> bool:
    """Same family name, given name and birth date, all recorded, and no difference in sex."""
    (fa, ga, ba, sa), (fb, gb, bb, sb) = _details(a.patient), _details(b.patient)
    return bool(fa and ga and ba) and (fa, ga, ba) == (fb, gb, bb) and not (sa and sb and sa != sb)


def _details_clash(a: Person, b: Person) -> bool:
    """Two or more of family name, given name, birth date and sex differ. One can be a marriage or
    a correction; two are more likely another person."""
    return sum(bool(x and y and x != y) for x, y in zip(_details(a.patient), _details(b.patient))) >= 2


def _is_update(old: Person, new: Person) -> bool:
    """Is `new` a later registration of the patient `old` already stands for?"""
    shared = {k[0] for k in old.keys & new.keys}
    if not shared or _differ(old.keys, new.keys, "mrn"):
        return False                         # the same issuer gave them different numbers
    if _differ(old.keys, new.keys, "ihi"):   # a corrected IHI, or an MRN typed onto someone else?
        return "mrn" in shared and _details_agree(old, new)
    if shared == {"medicare"}:               # a mother and her newborn can share the whole number
        return _details_agree(old, new)
    return not _details_clash(old, new)


def _same_person(a: Person, b: Person) -> bool:
    """One patient registered twice (an issuer can give a second MRN by mistake)."""
    return _is_update(a, b) or (bool(a.keys & b.keys) and not _differ(a.keys, b.keys, "ihi")
                                and _details_agree(a, b))


def _update(old: Person, new: Person) -> None:
    """Fold a later registration into the person. Identifiers it does not mention are kept."""
    if (new.sound, new.n) > (old.sound, old.n):
        old.keys = new.keys | {k for k in old.keys if _slot(k) not in _slots(new.keys)}
        old.entry, old.patient, old.sound, old.n = new.entry, new.patient, new.sound, new.n
    else:
        old.keys = old.keys | {k for k in new.keys if _slot(k) not in _slots(old.keys)}


def index(patients: list[tuple[dict, dict]]) -> dict[Key, list[Person]]:
    """Identifier -> the people registered with it, from registrations in the order read."""
    people: dict[Key, list[Person]] = {}
    for n, (entry, patient) in enumerate(patients):
        new = Person(entry, patient, patient_keys(patient),
                     not any(i["category"] == "error" for i in entry["issues"]), n)
        near = [p for kind in ("mrn", "ihi", "medicare") for k in sorted(new.keys) if k[0] == kind
                for p in people.get(k, [])]
        person = next((p for p in near if _is_update(p, new)), None)
        if person is None:
            person = new
        else:
            for k in person.keys:
                people[k].remove(person)
            _update(person, new)
        for k in person.keys:
            people.setdefault(k, []).append(person)
    return people


def _issue(severity: str, code: str, message: str, source: SourceRef) -> dict:
    return {"stage": "link", "severity": severity, "category": severity, "message_id": code, "expression": "",
            "message": message, "source": str(source), "source_locator": source.locator, "resource": None}


def _confirmed(report: LabReport, person: Person) -> bool:
    """The report's given name and birth date are both there, and the registered ones."""
    _, given_name, birth_date, _ = _details(person.patient)
    sent = (report.patient_given, report.patient_birth_date)
    return all(t and t.value for t in sent) and (sent[0].value.casefold(), sent[1].value) == (given_name, birth_date)


def _candidates(report: LabReport, given: dict, people: dict[Key, list[Person]]) -> list[Person]:
    """Everyone the report could belong to, best fit first."""
    keys = set(given)
    found = list(dict.fromkeys(p for k in given for p in people.get(k, [])))
    # A Medicare number alone: not theirs if the same lab's MRN says otherwise, and not enough
    # without the name and birth date to confirm it.
    found = [p for p in found if {k[0] for k in keys & p.keys} != {"medicare"}
             or (not _differ(keys, p.keys, "mrn") and _confirmed(report, p))]

    def fit(p: Person) -> tuple:
        kinds = {k[0] for k in keys & p.keys}
        return tuple(kind in kinds for kind in LINK_ORDER) + (p.sound, p.n)
    return sorted(found, key=fit, reverse=True)


def _somebody_else(k: Key, best: Person, people: dict[Key, list[Person]]) -> Person | None:
    return next((p for p in people.get(k, []) if not _same_person(best, p)), None)


def _conflict(best: Person, given: dict, people: dict[Key, list[Person]]) -> tuple[object, str] | None:
    """The identifier that shows the report cannot be filed under `best`, and why."""
    for k, ident in given.items():
        if k in best.keys:
            continue
        other = _somebody_else(k, best, people)
        # A relative on the same card is not a second person, unless this patient has another card.
        if other is not None and (k[0] != "medicare" or _differ({k}, best.keys, "medicare")):
            return ident, f"is registered to another patient ({other.record_id})"
        if k[0] == "ihi" and _differ({k}, best.keys, "ihi"):
            return ident, "is not the IHI this patient is registered with"
    return None


def link(entry: dict, report: LabReport, people: dict[Key, list[Person]],
         sex_map: dict | None = None) -> dict | None:
    """Attach one lab report to a registered patient, or flag it. Returns the Patient.
    sex_map: the report's own rules for PID-8, to compare it with the registration."""
    def flag(severity: str, code: str, message: str, source: SourceRef) -> None:
        entry["issues"].append(_issue(severity, code, message, source))

    sent = sorted((i for i in report.patient_identifiers if i.value.value and i.kind in LINK_ORDER), key=lambda i: LINK_ORDER.index(i.kind))
    given: dict[Key, object] = {}            # lookup key -> the report's identifier, strongest first
    for i in sent:
        if (k := key(i.kind, i.value.value, i.namespace)) is not None:
            given.setdefault(k, i)

    entry["linked_patient"] = None
    found = _candidates(report, given, people)
    if not found:
        card_only = any(i.kind == "medicare" and len(i.value.value) != CARD_AND_PERSON for i in sent)
        unconfirmed = any(k in people for k in given)      # only a Medicare number can get here
        flag("error", "link.orphan-result",
             f"no registered patient matches this report's identifiers ({', '.join(sorted({i.kind for i in sent})) or 'none'})"
             + ("; a Medicare number without its individual reference number does not say who" if card_only else
                "; the Medicare number is registered, but families share one and nothing else in the report confirms "
                "who it is" if unconfirmed else ""),
             report.identifiers_source or SourceRef(report.source_file, 0, "PID-3"))
        return None

    best = found[0]
    used = next(ident for k, ident in given.items() if k in best.keys)
    clash = _conflict(best, given, people)
    if clash:
        ident, why = clash
        flag("error", "link.conflicting-identifiers",
             f"the {used.kind.upper()} matches {best.record_id}, but the {ident.kind.upper()} "
             f"{ident.value.value!r} {why}; not filed under either", ident.value.source)
        return None
    fits = best.keys & set(given)
    twin = next((p for p in found[1:] if p.keys & set(given) == fits and not _same_person(best, p)), None)
    if twin:
        flag("error", "link.conflicting-identifiers",
             f"the {used.kind.upper()} is registered to two different patients ({twin.record_id} and {best.record_id}), "
             "and nothing else in the report says which; not filed under either", used.value.source)
        return None

    entry["linked_patient"], entry["linked_by"] = best.record_id, used.kind
    _compare(report, best, people, sent, used, sex_map or {}, flag)
    return best.patient


def _compare(report: LabReport, best: Person, people: dict[Key, list[Person]], sent: list, used, sex_map: dict, flag) -> None:
    """Warn about every detail that differs from the registration: a person should look. Only what
    both sides recorded is compared: a value missing from the registration is already reported on
    the Patient, and is not a mismatch."""
    same = f"for the same {used.kind.upper()}"
    patient, name = best.patient, (best.patient.get("name") or [{}])[0]

    def differs(what: str, value: str, registered: str, source: SourceRef) -> None:
        flag("warning", "link.demographic-mismatch", f"{what} {value!r} differs from registered {registered!r} {same}", source)

    for i in sent:
        k = key(i.kind, i.value.value, i.namespace)
        if k in best.keys or i.value.value == HL7_NULL:
            continue
        if i.kind == "medicare":             # a new number alone is no mismatch: cards are reissued
            if k and (other := _somebody_else(k, best, people)):
                flag("warning", "link.demographic-mismatch", f"Medicare number {i.value.value!r} is registered to "
                     f"another patient ({other.record_id}), perhaps family on the same card", i.value.source)
            continue
        slot = ("ihi",) if i.kind == "ihi" else ("mrn", i.namespace)
        registered = sorted(r[-1] for r in best.keys if _slot(r) == slot)
        if registered:                       # an IHI that fails its check, or an MRN nobody is registered with
            differs(i.kind.upper(), i.value.value, registered[0], i.value.source)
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

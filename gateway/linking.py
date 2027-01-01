"""Which registered patient a lab report belongs to, or why nobody can be said.

Filing a result under the wrong person is the worst thing this gateway could do, so the rule is:
take the patient who fits the report's identifiers best, and refuse when two people fit.

  1. Every registration stands as it was sent: nothing is merged. Two that share an IHI or MRN are
     one patient, two people, or it is unsure (_relation): a first name or birth date may have been
     corrected, or the number typed onto a relative.
  2. A report is matched on IHI, then MRN, then Medicare number. The registration that matches on
     most, strongest first, wins. If that patient was registered more than once, the one that
     agrees best with the report stands for them, then the latest; one with an error of its own
     never replaces one without.
  3. If two people fit equally well, the report's own name and birth date may settle it. If they
     do not, or an identifier names somebody else, the report is filed under nobody
     (link.conflicting-identifiers). So is one matched on an IHI that two different people are
     registered with: a person must settle the registrations first. If it is unsure that they are two, it goes to the one that
     agrees best, or to the latest with a warning.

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
    former: set[Key] = field(default_factory=set)        # an IHI a later registration corrected or deleted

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
    """What is recorded in both and cannot both be right. A birth date known only to the year or
    month does not clash with a full one that starts the same."""
    return {d for d in a if a[d] and b[d] and a[d] != b[d]
            and not (d == "birth date" and (a[d].startswith(b[d]) or b[d].startswith(a[d])))}


WHO = ("family", "given", "birth date")


def _who(a: Details, b: Details) -> tuple[int, int]:
    """How many of family name, given name and birth date agree, and how many clash. Names entered
    the wrong way round agree."""
    agree = clash = 0
    for d in WHO:
        if a[d] and b[d]:
            if a[d] == b[d]:
                agree += 1
            elif d != "birth date" or not (a[d].startswith(b[d]) or b[d].startswith(a[d])):
                clash += 1
    if clash >= 2 and a["family"] and a["given"] and (a["family"], a["given"]) == (b["given"], b["family"]):
        return agree + 2, clash - 2
    return agree, clash


def _points_to(a: Details, b: Details) -> bool:
    """At least two of the three agree: enough to choose between people who share a number."""
    return _who(a, b)[0] >= 2


def _score(a: Details, b: Details) -> int:
    return len(_agree(a, b)) - len(_clash(a, b))


def _confirms(a: Details, b: Details) -> bool:
    """The given name and birth date are in both, and the same: enough to say who in a family."""
    return {"given", "birth date"} <= _agree(a, b)


def _relation(a: Registration, b: Registration) -> str:
    """Are two registrations of one patient? A shared Medicare number never says so (a mother and
    her newborns share it), and a single shared IHI or MRN may have been typed onto the wrong
    person, so the details must speak for it."""
    if a.keys.isdisjoint(b.keys):
        return DIFFERENT
    agree, clash = _who(a.details, b.details)
    shared = {k[0] for k in a.keys & b.keys if k[0] != "medicare"}
    if len(shared) != 1:
        return SAME if shared else DIFFERENT
    born = a.details["birth date"]
    if clash >= 2 and not (len(born) == len("2026-10-10") and born == b.details["birth date"]):
        return DIFFERENT                     # with the same full birth date: perhaps a newborn who was named
    if agree >= 2 and (not clash or _confirms(a.details, b.details)):
        return SAME                          # also when a surname changed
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
    changed = [k for k in _strong(old.keys - new.keys) if _slot(k) in _slots(new.keys) | new.deleted]
    relation = _relation(old, new) if changed else DIFFERENT
    for k in changed:
        if k[0] == "ihi" and relation == SAME:
            old.keys.discard(k)
            old.former.add(k)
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
        card_only = not _strong(keys & r.keys)
        for who in [r] + _related(r, registered, SAME, UNSURE):
            if not card_only and _points_to(details, who.details):
                found[r] = None              # an old number, but theirs
                break
            if card_only and _confirms(details, who.details) and not _differ(keys, who.keys, "mrn"):
                # Not enough if anyone else registered, and not with another card, fits the name and birth date.
                found |= {who: None} | {o: None for o in matched + registered[_name(who.details)]
                                        if not _clash(details, o.details) and not _differ(keys, o.keys, "medicare")
                                        and o.details["birth date"] in ("", details["birth date"])}
                break
    return list(found)


def _settle(tied: list[Registration], given: dict, details: Details) -> tuple[Registration, str] | None:
    """Several registrations share the number that matched and are not surely one patient. The one
    the rest of the report points to, and why a person should look ("" if it is clear); None when
    two people fit."""
    card = {k for k in given if k[0] == "medicare"}

    def rank(r: Registration) -> tuple:
        return (_score(details, r.details), bool(card & r.keys) - _differ(card, r.keys, "medicare"), r.sound, r.n)
    best = max(tied, key=rank)
    if any(_relation(best, r) == DIFFERENT for r in tied if r is not best):
        on_card = [r for r in tied if card & r.keys]
        if on_card and not any(details[d] for d in WHO) \
                and all(_differ(card, r.keys, "medicare") for r in tied if r not in on_card):
            tied = on_card                   # no name or birth date, but each has a card of their own
        else:
            tied = [r for r in tied if _points_to(details, r.details)]
        if not tied:
            return None
        best = max(tied, key=rank)
        if any(_relation(best, r) == DIFFERENT for r in tied if r is not best):
            return None
    for r in tied:
        if _relation(best, r) == UNSURE and r is not best:
            if card & r.keys and not card & best.keys and not _confirms(details, best.details):
                return None                  # the name says one, the Medicare number the other
            if _score(details, r.details) == _score(details, best.details):
                if _differ(best.keys, r.keys, "ihi") or _differ(best.keys, r.keys, "mrn"):
                    return None
                what = " and ".join(sorted(_clash(best.details, r.details)))
                return best, f"is registered twice with {'a different ' + what if what else 'different details'} ({r.record_id} and {best.record_id}), and " \
                             f"the report does not say which is right; filed under {best.record_id}"
    return best, ""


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
    look = ""
    if any(r not in person for r in found):  # more than one may fit
        rival = next(r for r in found if r not in person)
        two = f"the {used.kind.upper()} fits two different patients ({rival.record_id} and {best.record_id})"
        if used.kind == "ihi" and any(_relation(best, r) == DIFFERENT for r in found if r is not best):
            return refuse(f"{two}; an IHI belongs to one person, so the registrations must be settled first; not filed under either",
                          used.value.source)
        settled = None if used.kind == "medicare" else _settle(found, given, details)
        if settled is None:
            return refuse(f"{two}, and the rest of the report does not settle which; not filed under either",
                          used.value.source)
        best, look = settled
        person = patient_of(best)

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

    if not look:                             # the registration that stands for them
        best = _stands_for(person, found, given, details)
    else:
        flag("warning", "link.demographic-mismatch", f"the {used.kind.upper()} {look}", used.value.source)
    entry["linked_patient"], entry["linked_by"] = best.record_id, used.kind
    _compare(report, best, known, registered, sent, used, sex_map or {}, flag)
    return best.patient


def _stands_for(person: list[Registration], found: list[Registration], given: dict, details: Details) -> Registration:
    """Which of a patient's registrations the report is filed under: never one with another IHI, and
    one that matched on less only if it agrees better on who the patient is."""
    def rank(r: Registration) -> tuple:
        return (r.sound, _score(details, r.details), len(r.keys & set(given)), r.n)
    own = [r for r in person if not _differ(set(given), r.keys | r.former, "ihi")] or person
    exact = [r for r in own if r in found]
    if not exact:
        return max(own, key=rank)
    best = max(exact, key=rank)
    better = [r for r in own if r not in exact and (r.sound or not best.sound)
              and _who(details, r.details)[0] > _who(details, best.details)[0]]
    return max(better, key=rank) if better else best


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
    confirmed = any(_confirms(details, p.details) for p in person)
    for k, ident in given.items():
        if any(k in r.keys and k not in r.doubtful for r in person):
            continue
        others = [r for r in registered.get(k, []) if r not in person and k not in r.doubtful]
        if k[0] == "medicare":               # a relative on the same card is not a second person, unless
            others = [r for r in others      # this patient has another card, or the details are the relative's
                      if k not in known and (_differ({k}, known, "medicare") or _confirms(details, r.details))
                      and not (confirmed and (not _differ({k}, known, "medicare")      # nor is a card they renewed
                                              or any(_relation(p, r) == UNSURE for p in person)))]
        if others:
            return ident, f"is registered to another patient ({others[0].record_id})"
        if k[0] == "ihi" and _differ({k}, known, "ihi") and not (confirmed and any(k in p.former for p in person)):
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

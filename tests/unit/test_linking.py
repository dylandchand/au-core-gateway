"""Linking lab reports to registered patients (pipeline._link), without the validator."""

from gateway.ingest.hl7v2 import parse_text
from gateway.ingest.lab_adapter import extract_lab_report
from gateway.ingest.patient_adapter import extract_patient, load_rules
from gateway.mapping.patient_builder import build_patient
from gateway.pipeline import _link

RULES = load_rules("demo-lab")
MSH = r"MSH|^~\&|DEMOLAB|QLD|GW|AU|20261012083000+1000||{type}|{ctrl}|P|2.4"
PID_JANE = "PID|1||8003608333647261^^^AUSHIC^NI~22968184811^^^AUSHIC^MC~DL1^^^DEMOLAB^MR||CITIZEN^JANE^^^^^L||19800215|F"
OBX = "OBX|1|NM|4548-4^Hemoglobin A1c^LN||6.1|%^^UCUM|||||F|||20261012083000+1000"


def registered(pid: str = PID_JANE):
    msg = parse_text("\r".join([MSH.format(type="ADT^A04^ADT_A01", ctrl="A1"), pid]), file="adt.hl7")[0]
    rec, _ = extract_patient(msg, "", RULES)
    patient, _, _ = build_patient(rec, RULES)
    return {"record_id": "adt-A1", "issues": []}, patient


def lab(pid: str):
    msg = parse_text("\r".join([MSH.format(type="ORU^R01^ORU_R01", ctrl="R1"), pid, OBX]), file="oru.hl7")[0]
    report, _ = extract_lab_report(msg, RULES)
    return {"record_id": "oru-R1", "issues": []}, report


def link(pid: str) -> dict:
    entry, report = lab(pid)
    _link([registered()], [(entry, report)])
    return entry


def codes(entry: dict) -> list[tuple[str, str, str]]:
    return [(i["category"], i["message_id"], i["source_locator"]) for i in entry["issues"]]


def test_links_by_ihi():
    entry = link(PID_JANE)
    assert (entry["linked_patient"], entry["linked_by"], codes(entry)) == ("adt-A1", "ihi", [])


def test_falls_back_to_mrn_when_ihi_is_absent():
    entry = link(PID_JANE.replace("8003608333647261^^^AUSHIC^NI~", ""))
    assert (entry["linked_patient"], entry["linked_by"]) == ("adt-A1", "mrn")


def test_ihi_beats_a_conflicting_mrn():
    entry = link(PID_JANE.replace("DL1^^^DEMOLAB^MR", "DL999^^^DEMOLAB^MR"))
    assert entry["linked_by"] == "ihi"


def test_unknown_patient_is_an_orphan_traced_to_pid3():
    entry = link("PID|1||8003608833357361^^^AUSHIC^NI||NOBODY^NEW^^^^^L||19700101|M")
    assert entry["linked_patient"] is None
    assert codes(entry) == [("error", "link.orphan-result", "PID-3")]


def test_same_ihi_different_name_or_birth_date_is_flagged():
    entry = link(PID_JANE.replace("CITIZEN^JANE", "SMITH^JANE").replace("19800215", "19800216"))
    assert entry["linked_patient"] == "adt-A1"
    assert codes(entry) == [("warning", "link.demographic-mismatch", "PID-5[1].1"),
                            ("warning", "link.demographic-mismatch", "PID-7")]


def test_name_case_differences_are_not_flagged():
    assert codes(link(PID_JANE.replace("CITIZEN^JANE", "Citizen^Jane"))) == []


def test_values_missing_from_the_registration_are_not_mismatches():
    # The registration's missing birth date is reported on the Patient; the lab report is fine.
    entry, report = lab(PID_JANE)
    _link([registered(PID_JANE.replace("||19800215|F", "|||F"))], [(entry, report)])
    assert entry["linked_patient"] == "adt-A1" and codes(entry) == []


def test_record_ids_stay_unique_without_or_with_repeated_control_ids():
    from pathlib import Path
    from gateway.pipeline import _record_id
    text = "\n".join("\r".join([MSH.format(type="ORU^R01^ORU_R01", ctrl=c), PID_JANE, OBX]) for c in ("", "", "R1", "R1"))
    seen, got = set(), []
    for msg in parse_text(text, file="oru.hl7"):
        rid, issue = _record_id(Path("oru.hl7"), msg, seen)
        got.append((rid, issue.code if issue else None))
    assert len({rid for rid, _ in got}) == 4
    assert [code for _, code in got] == ["ingest.missing-control-id", "ingest.missing-control-id",
                                          None, "ingest.duplicate-control-id"]


# ---------------------------------------------------------------- never the wrong patient

IHI, CARD, MRN = "8003608333647261^^^AUSHIC^NI", "22968184811^^^AUSHIC^MC", "DL1^^^DEMOLAB^MR"
OTHER_IHI = "8003608833357361^^^AUSHIC^NI"
PID_TOM = f"PID|1||{OTHER_IHI}~DL2^^^DEMOLAB^MR||OTHER^TOM^^^^^L||19700101|M"


def link_to(pid: str, *registrations: str) -> dict:
    """Link one report against several registrations (A1, A2, ... in the order read)."""
    entry, report = lab(pid)
    patients = []
    for n, text in enumerate(registrations, 1):
        reg, patient = registered(text)
        patients.append((reg | {"record_id": f"adt-A{n}", "issues": []}, patient))
    _link(patients, [(entry, report)])
    return entry


def test_identifiers_of_two_registered_patients_are_refused():
    entry = link_to(PID_JANE.replace(MRN, "DL2^^^DEMOLAB^MR"), PID_JANE, PID_TOM)
    assert entry["linked_patient"] is None
    assert codes(entry) == [("error", "link.conflicting-identifiers", "PID-3[3]")]


def test_an_ihi_that_is_not_the_matched_patients_is_refused():
    entry = link_to(PID_JANE.replace(IHI, OTHER_IHI), PID_JANE)
    assert entry["linked_patient"] is None
    assert codes(entry) == [("error", "link.conflicting-identifiers", "PID-3[1]")]


def test_a_mistyped_registered_ihi_is_not_evidence_of_another_person():
    # The registration's IHI fails its check digit, which the validator reports there.
    entry = link_to(PID_JANE, PID_JANE.replace("8003608333647261", "8003608333647262"))
    assert (entry["linked_patient"], entry["linked_by"], codes(entry)) == ("adt-A1", "mrn", [])


def test_a_record_number_registered_to_two_people_does_not_move_a_report():
    # Tom was registered later with Jane's number by mistake; Jane's own report agrees with Jane.
    entry = link_to(PID_JANE, PID_JANE, PID_TOM.replace("DL2", "DL1"))
    assert (entry["linked_patient"], codes(entry)) == ("adt-A1", [])


def test_a_medicare_card_number_alone_does_not_say_who():
    # Parent and child share the card; only the 11th digit (IRN) tells them apart.
    card = "2296818481^^^AUSHIC^MC"
    entry = link_to(f"PID|1||{card}||CITIZEN^MIA^^^^^L|||F", PID_JANE.replace(CARD, card))
    assert entry["linked_patient"] is None
    assert codes(entry) == [("error", "link.orphan-result", "PID-3")]
    assert "individual reference number" in entry["issues"][0]["message"]


def test_a_medicare_number_with_its_person_digit_links():
    entry = link_to(f"PID|1||{CARD}||CITIZEN^JANE^^^^^L||19800215|F", PID_JANE)
    assert (entry["linked_patient"], entry["linked_by"]) == ("adt-A1", "medicare")


def test_a_later_registration_replaces_an_earlier_one():
    married = PID_JANE.replace("CITIZEN^JANE", "SMITH^JANE")
    entry = link_to(married, PID_JANE, married)
    assert (entry["linked_patient"], codes(entry)) == ("adt-A2", [])
    # also when the update quotes only one of the patient's identifiers
    entry = link_to(married, PID_JANE, married.replace(f"{IHI}~{CARD}~", ""))
    assert (entry["linked_patient"], entry["linked_by"], codes(entry)) == ("adt-A2", "ihi", [])


def test_a_registration_with_an_error_does_not_replace_a_sound_one():
    good, bad = registered(), registered()
    bad = (bad[0] | {"record_id": "adt-A2", "issues": [{"category": "error"}]}, bad[1])
    for order in ([good, bad], [bad, good]):
        entry, report = lab(PID_JANE)
        _link(order, [(entry, report)])
        assert entry["linked_patient"] == "adt-A1"


def test_a_different_given_name_or_sex_is_flagged():
    from gateway import linking
    entry, report = lab(PID_JANE.replace("CITIZEN^JANE", "CITIZEN^TOM").replace("|F", "|M"))
    linking.link(entry, report, linking.index([registered()]), RULES["patient"]["sex"]["map"])
    assert codes(entry) == [("warning", "link.demographic-mismatch", "PID-5[1].2"),
                            ("warning", "link.demographic-mismatch", "PID-8")]


# The best fit wins, and two equal fits are refused. Each case below once filed a result under the
# wrong person, some of them with no warning at all.

JANE_REPORT_BLANK = PID_JANE.replace("CITIZEN^JANE^^^^^L||19800215|F", "|||")
NEWBORN = f"PID|1||{CARD}~DL2^^^DEMOLAB^MR||CITIZEN^BABY^^^^^L||20261010|F"     # mother's card, no IHI yet


def test_a_newborn_registered_under_the_mothers_medicare_number_is_not_the_mother():
    for report in (PID_JANE, JANE_REPORT_BLANK):
        for order, mother in (((PID_JANE, NEWBORN), "adt-A1"), ((NEWBORN, PID_JANE), "adt-A2")):
            entry = link_to(report, *order)
            assert (entry["linked_patient"], codes(entry)) == (mother, [])
    for order, baby in (((PID_JANE, NEWBORN), "adt-A2"), ((NEWBORN, PID_JANE), "adt-A1")):
        entry = link_to(NEWBORN, *order)
        assert (entry["linked_patient"], codes(entry)) == (baby, [])


def test_a_shared_medicare_number_alone_is_refused():
    for registrations in ((PID_JANE, NEWBORN), (PID_JANE,), (NEWBORN,)):
        entry = link_to(f"PID|1||{CARD}||CITIZEN^^^^^^L|||F", *registrations)
        assert entry["linked_patient"] is None and codes(entry) == [("error", "link.orphan-result", "PID-3")]
        assert "families share one" in entry["issues"][0]["message"]


def test_a_shared_medicare_number_with_a_name_and_birth_date_says_who():
    for who, n in (("CITIZEN^JANE^^^^^L||19800215|F", 1), ("CITIZEN^BABY^^^^^L||20261010|F", 2)):
        entry = link_to(f"PID|1||{CARD}||{who}", PID_JANE, NEWBORN)
        assert (entry["linked_patient"], entry["linked_by"], codes(entry)) == (f"adt-A{n}", "medicare", [])


def test_a_relative_on_the_same_card_is_flagged_not_refused():
    # Jane's registration has no Medicare number; her child's has the family card.
    jane = PID_JANE.replace(f"~{CARD}", "")
    entry = link_to(PID_JANE, jane, NEWBORN)
    assert (entry["linked_patient"], entry["linked_by"]) == ("adt-A1", "ihi")
    assert codes(entry) == [("warning", "link.demographic-mismatch", "PID-3[2]")]
    # but Jane registered with a card of her own, and somebody else's on the report, is two people
    entry = link_to(PID_JANE, PID_JANE.replace("22968184811", "24774045385"), NEWBORN)
    assert entry["linked_patient"] is None
    assert codes(entry) == [("error", "link.conflicting-identifiers", "PID-3[2]")]


def test_a_medicare_match_with_another_mrn_from_the_same_lab_waits_for_its_patient():
    # The newborn is registered; the mother's registration has not arrived. Her report is not the baby's.
    entry = link_to(PID_JANE, NEWBORN)
    assert entry["linked_patient"] is None and codes(entry) == [("error", "link.orphan-result", "PID-3")]


def test_a_namesake_registered_later_does_not_take_over():
    namesake = PID_JANE.replace(f"{IHI}~", "").replace("DL1", "DL2").replace("19800215", "19911111")
    first = PID_JANE.replace(f"{IHI}~", "")
    entry = link_to(first.replace("19800215", ""), first, namesake)
    assert (entry["linked_patient"], entry["linked_by"], codes(entry)) == ("adt-A1", "mrn", [])


def test_an_ihi_registered_to_someone_else_by_mistake_does_not_move_a_report():
    tom = PID_TOM
    jane_wrong = PID_JANE.replace(f"{IHI}~{CARD}", OTHER_IHI)            # Jane, with Tom's IHI
    assert link_to(tom, tom, jane_wrong)["linked_patient"] == "adt-A1"
    only_ihi = f"PID|1||{OTHER_IHI}||OTHER^TOM^^^^^L||19700101|M"
    entry = link_to(only_ihi, tom, jane_wrong)                           # the IHI alone fits both
    assert entry["linked_patient"] is None
    assert codes(entry) == [("error", "link.conflicting-identifiers", "PID-3[1]")]
    # once Jane's registration is corrected, the IHI is Tom's alone again
    jane_right = PID_JANE.replace(f"~{CARD}", "")
    for report in (tom, only_ihi):
        entry = link_to(report, tom, jane_wrong, jane_right)
        assert (entry["linked_patient"], codes(entry)) == ("adt-A1", [])


def test_an_mrn_typed_onto_someone_else_is_not_an_update_of_them():
    # Both registered as DL1, no other number: the surname and birth date say they are two people.
    jane, other = ("PID|1||" + MRN + "||" + who for who in ("CITIZEN^JANE^^^^^L||19800215|F", "OTHER^JANE^^^^^L||19911111|F"))
    entry = link_to(jane.replace("CITIZEN^JANE^^^^^L||19800215|F", "|||"), jane, other)
    assert entry["linked_patient"] is None
    assert codes(entry) == [("error", "link.conflicting-identifiers", "PID-3[1]")]


def test_an_ihi_that_was_corrected_no_longer_names_the_patient():
    wrong = PID_JANE.replace(IHI, OTHER_IHI)
    entry = link_to(f"PID|1||{OTHER_IHI}||||||", wrong, PID_JANE)
    assert entry["linked_patient"] is None and codes(entry) == [("error", "link.orphan-result", "PID-3")]
    assert link_to(PID_JANE, wrong, PID_JANE)["linked_patient"] == "adt-A2"


def test_blank_and_placeholder_numbers_name_nobody():
    for junk in ('""^^^AUSHIC^NI', "0000000000000000^^^AUSHIC^NI", "00000000000^^^AUSHIC^MC", '""^^^AUSHIC^MC'):
        jane, tom = (f"PID|1||{junk}~{mrn}^^^DEMOLAB^MR||{who}" for mrn, who in
                     (("DL1", "CITIZEN^JANE^^^^^L||19800215|F"), ("DL2", "OTHER^TOM^^^^^L||19700101|M")))
        entry = link_to(jane, jane, tom)
        assert (entry["linked_patient"], entry["linked_by"], codes(entry)) == ("adt-A1", "mrn", [])
        stranger = link_to(f"PID|1||{junk}~DL9^^^DEMOLAB^MR||NEW^ZOE^^^^^L||19700101|F", jane)
        assert stranger["linked_patient"] is None
    null_mrn = 'PID|1||""^^^DEMOLAB^MR||{}'
    entry = link_to(null_mrn.format("NEW^ZOE^^^^^L||19700101|F"), null_mrn.format("CITIZEN^JANE^^^^^L||19800215|F"))
    assert entry["linked_patient"] is None


def test_another_mrn_from_the_same_lab_is_flagged():
    # Nobody is registered with DL999 yet: the IHI still decides, but a person should look.
    entry = link(PID_JANE.replace("DL1", "DL999"))
    assert entry["linked_patient"] == "adt-A1"
    assert codes(entry) == [("warning", "link.demographic-mismatch", "PID-3[3]")]


def test_an_ihi_that_fails_its_check_is_flagged_and_not_matched_on():
    entry = link(PID_JANE.replace("8003608333647261", "8003608333647262"))
    assert (entry["linked_patient"], entry["linked_by"]) == ("adt-A1", "mrn")
    assert codes(entry) == [("warning", "link.demographic-mismatch", "PID-3[1]")]


def test_one_patient_registered_twice_by_a_lab_still_links():
    twice = PID_JANE.replace("DL1", "DL7")                               # a second MRN by mistake
    assert link_to(PID_JANE, PID_JANE, twice)["linked_patient"] == "adt-A1"
    assert link_to(twice, PID_JANE, twice)["linked_patient"] == "adt-A2"
    entry = link_to(PID_JANE.replace(f"~{MRN}", ""), PID_JANE, twice)     # no MRN: the later one
    assert (entry["linked_patient"], codes(entry)) == ("adt-A2", [])

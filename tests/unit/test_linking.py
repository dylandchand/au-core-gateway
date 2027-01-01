"""Linking lab reports to registered patients (pipeline._link), without the validator."""

from gateway.ingest.hl7v2 import parse_text
from gateway.ingest.lab_adapter import extract_lab_report
from gateway.ingest.patient_adapter import extract_patient, load_rules
from gateway.mapping.patient_builder import build_patient
from gateway.pipeline import _link

RULES = load_rules("demo-lab")
RULES_B = load_rules("demo-lab-b")       # the second lab: it can quote its own MRN and DEMOLAB's
MSH = r"MSH|^~\&|DEMOLAB|QLD|GW|AU|20261012083000+1000||{type}|{ctrl}|P|2.4"
PID_JANE = "PID|1||8003608333647261^^^AUSHIC^NI~22968184811^^^AUSHIC^MC~DL1^^^DEMOLAB^MR||CITIZEN^JANE^^^^^L||19800215|F"
OBX = "OBX|1|NM|4548-4^Hemoglobin A1c^LN||6.1|%^^UCUM|||||F|||20261012083000+1000"


def rules_for(pid: str) -> dict:
    return RULES_B if "^^^DEMOLAB2^MR" in pid else RULES


def registered(pid: str = PID_JANE):
    msg = parse_text("\r".join([MSH.format(type="ADT^A04^ADT_A01", ctrl="A1"), pid]), file="adt.hl7")[0]
    rec, _ = extract_patient(msg, "", rules_for(pid))
    patient, _, _ = build_patient(rec, rules_for(pid))
    return {"record_id": "adt-A1", "issues": []}, patient


def lab(pid: str):
    msg = parse_text("\r".join([MSH.format(type="ORU^R01^ORU_R01", ctrl="R1"), pid, OBX]), file="oru.hl7")[0]
    report, _ = extract_lab_report(msg, rules_for(pid))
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


# Nothing is merged: a registration that matches better is never passed over for another that looks
# like the same patient. Each case below went wrong while registrations were folded together.

TWIN = "CITIZEN^BABY^^^^^L||20261010|F"                                   # both twins, before they are named
TWIN_1, TWIN_2 = f"PID|1||{OTHER_IHI}~{CARD}~DL2^^^DEMOLAB^MR||{TWIN}", f"PID|1||{CARD}~DL3^^^DEMOLAB^MR||{TWIN}"


def test_twins_registered_under_one_name_and_card_stay_two_people():
    for second in (TWIN_2, f"PID|1||{CARD}||{TWIN}", f"PID|1||{CARD}~B3^^^DEMOLAB2^MR||{TWIN}"):
        for order, n in (((TWIN_1, second), 1), ((second, TWIN_1), 2)):
            entry = link_to(TWIN_1, *order)
            assert (entry["linked_patient"], codes(entry)) == (f"adt-A{n}", [])
    card_only = f"PID|1||{CARD}||{TWIN}"
    for second in (TWIN_2, TWIN_2.replace("20261010", ""), TWIN_2.replace(f"{CARD}~", "")):
        entry = link_to(card_only, TWIN_1, second)                       # it could be either of them
        assert entry["linked_patient"] is None
        assert codes(entry) == [("error", "link.conflicting-identifiers", "PID-3[1]")]


def test_a_record_number_typed_onto_a_relative_does_not_take_over():
    father, son = (f"PID|1||{ids}||SMITH^JOHN^^^^^L||{born}|M" for ids, born in
                   ((f"{IHI}~{MRN}", "19500101"), (MRN, "19800101")))
    mother, baby = f"PID|1||{IHI}~{MRN}||CITIZEN^JANE^^^^^L|||F", f"PID|1||{MRN}||{TWIN}"
    for report, *people in ((father, father, son), (father.replace("19500101", ""), father, son),
                            (mother, mother, baby), (mother.replace("CITIZEN^JANE^^^^^L|||F", "|||"), mother, baby)):
        entry = link_to(report, *people)
        assert (entry["linked_patient"], codes(entry)) == ("adt-A1", [])


def test_a_number_on_two_registrations_is_settled_by_the_reports_own_details():
    jane = f"PID|1||{MRN}||CITIZEN^JANE^^^^^L||19800215|F"
    for before in ("UNKNOWN^UNKNOWN^^^^^L||19000101|F", "JANE^CITIZEN^^^^^L||19800215|F",
                   "CITIZEN^JANE^^^^^L||19810215|F", "OTHER^TOM^^^^^L||19700101|M"):
        entry = link_to(jane, f"PID|1||{MRN}||{before}", jane)
        assert (entry["linked_patient"], entry["linked_by"], codes(entry)) == ("adt-A2", "mrn", [])


def test_a_corrected_name_with_every_identifier_unchanged_is_the_same_patient():
    for before in ("JANE^CITIZEN^^^^^L||19800215|F", "SMITH^BABY^^^^^L||19800216|F"):
        entry = link_to(PID_JANE, PID_JANE.replace("CITIZEN^JANE^^^^^L||19800215|F", before), PID_JANE)
        assert (entry["linked_patient"], codes(entry)) == ("adt-A2", [])


def test_an_ihi_deleted_or_corrected_later_does_not_bring_its_owners_results():
    wrong = PID_JANE.replace(IHI, OTHER_IHI)                             # Jane, with Tom's IHI
    for correction in (wrong.replace("8003608833357361", '""'),          # HL7's "delete this value"
                       PID_JANE.replace("19800215", "19800216")):        # the birth date corrected as well
        for report in (f"PID|1||{OTHER_IHI}||||||", f"PID|1||{OTHER_IHI}||OTHER^TOM^^^^^L||19700101|M"):
            entry = link_to(report, wrong, correction)
            assert entry["linked_patient"] is None and codes(entry) == [("error", "link.orphan-result", "PID-3")]


def test_a_card_name_and_birth_date_of_somebody_else_are_refused():
    bob = f"PID|1||{OTHER_IHI}~DL2^^^DEMOLAB^MR||OTHER^BOB^^^^^L||19700101|M"     # no card on his registration
    entry = link_to(f"PID|1||{CARD}~DL2^^^DEMOLAB^MR||CITIZEN^JANE^^^^^L||19800215|F", PID_JANE, bob)
    assert entry["linked_patient"] is None
    assert codes(entry) == [("error", "link.conflicting-identifiers", "PID-3[1]")]


def test_a_card_on_an_earlier_registration_still_counts_after_a_correction():
    wrong, right = f"PID|1||{CARD}~{MRN}||CITIZEN^JANE^^^^^L||19810215|F", f"PID|1||{MRN}||CITIZEN^JANE^^^^^L||19800215|F"
    entry = link_to(f"PID|1||{CARD}||CITIZEN^JANE^^^^^L||19800215|F", wrong, right)
    assert (entry["linked_patient"], entry["linked_by"], codes(entry)) == ("adt-A2", "medicare", [])


def test_one_patient_at_two_labs_links_when_the_report_quotes_both_numbers():
    here, there = f"PID|1||{MRN}||CITIZEN^JANE^^^^^L||19800215|F", "PID|1||B1^^^DEMOLAB2^MR||CITIZEN^JANE^^^^^L||19800215|F"
    both = here.replace(MRN, f"{MRN}~B1^^^DEMOLAB2^MR")
    assert {i.namespace for i in lab(both)[1].patient_identifiers if i.kind == "mrn"} == {
        i["system"] for pid in (here, there) for i in registered(pid)[1]["identifier"]}        # two issuers, both read
    entry = link_to(both, here, there)
    assert entry["linked_patient"] and codes(entry) == []
    # but not when the details are somebody else's, or the report gives none
    for report, other in ((both, there.replace("JANE", "TOM")), (both.replace("CITIZEN^JANE^^^^^L||19800215|F", "|||"), there)):
        assert link_to(report, here, other)["linked_patient"] is None


# A correction must not turn a patient into two: each of these was refused when it should be filed.

def registered_twice(ids: str, before: str, after: str, report: str) -> dict:
    return link_to(*(f"PID|1||{ids}||{who}" for who in (report, before, after)))


def test_a_second_registration_does_not_make_ordinary_reports_a_tie():
    jane, one_name, newborn = ("CITIZEN^JANE^^^^^L||19800215|F", "SUKARNO^^^^^^L||19700101|M", "CITIZEN^^^^^^L||20261010|F")
    for ids in (MRN, IHI):
        for before, after, report in (
                (one_name, one_name, one_name), (newborn, newborn, newborn),          # no first name
                (jane.replace("|F", "|M"), jane, jane.replace("|F", "|")),             # sex corrected
                (jane.replace("|F", "|M"), jane, jane.replace("|F", "|U")),
                (jane.replace("JANE", ""), jane, jane.replace("JANE", "")),            # first name added
                (jane.replace("CITIZEN", "SMITH"), jane, jane)):                       # surname changed
            entry = registered_twice(ids, before, after, report)
            assert (entry["linked_patient"], codes(entry)) == ("adt-A2", [])


def test_after_a_correction_a_detail_that_differs_is_still_only_a_warning():
    jane = "CITIZEN^JANE^^^^^L||19800215|F"
    before = jane.replace("19800215", "19810215")
    for report, field in ((jane.replace("JANE", "JAN"), "PID-5[1].2"), (jane.replace("CITIZEN", "SMITH"), "PID-5[1].1")):
        entry = registered_twice(MRN, before, jane, report)
        assert (entry["linked_patient"], codes(entry)) == ("adt-A2", [("warning", "link.demographic-mismatch", field)])


def test_a_report_that_cannot_say_which_registration_is_right_is_filed_with_a_warning():
    jane = "CITIZEN^JANE^^^^^L||19800215|F"
    for before, report in ((jane.replace("19800215", "19810215"), jane.replace("19800215", "")),
                           (jane.replace("JANE", "JAYNE"), jane.replace("JANE", ""))):
        entry = registered_twice(MRN, before, jane, report)
        assert (entry["linked_patient"], codes(entry)) == ("adt-A2", [("warning", "link.demographic-mismatch", "PID-3[1]")])
        assert "registered twice" in entry["issues"][0]["message"]
    # two IHIs: two people share the record number, not one who was corrected
    a, b = (f"PID|1||{ihi}~{MRN}||SMITH^JOHN^^^^^L||{born}|M" for ihi, born in ((IHI, "19500101"), (OTHER_IHI, "19800101")))
    entry = link_to(f"PID|1||{MRN}||SMITH^JOHN^^^^^L|||M", a, b)
    assert entry["linked_patient"] is None and codes(entry) == [("error", "link.conflicting-identifiers", "PID-3[1]")]


def test_the_medicare_number_of_one_and_the_name_of_the_other_are_refused():
    father, son = f"PID|1||{MRN}||SMITH^JOHN^^^^^L||19500101|M", f"PID|1||{CARD}~{MRN}||SMITH^^^^^^L||19800101|M"
    entry = link_to(f"PID|1||{CARD}~{MRN}||SMITH^JOHN^^^^^L|||M", father, son)
    assert entry["linked_patient"] is None and codes(entry) == [("error", "link.conflicting-identifiers", "PID-3[2]")]


def test_the_registration_with_the_ihi_stands_for_the_patient():
    there, here = f"PID|1||{OTHER_IHI}~B1^^^DEMOLAB2^MR||{TWIN}", f"PID|1||{CARD}~{MRN}||{TWIN}"
    for order, n in (((there, here), 1), ((here, there), 2)):
        entry = link_to(f"PID|1||{OTHER_IHI}~{MRN}||{TWIN}", *order)
        assert (entry["linked_patient"], entry["linked_by"]) == (f"adt-A{n}", "ihi")


def test_an_old_record_number_still_links_when_the_details_agree():
    old, new = PID_JANE, PID_JANE.replace("DL1", "DL2").replace("CITIZEN", "SMITH")
    entry = link_to(new.replace(f"{IHI}~{CARD}~DL2", "DL1"), old, new)
    assert (entry["linked_patient"], entry["linked_by"], codes(entry)) == ("adt-A2", "mrn", [])


def test_a_registration_with_another_ihi_never_stands_in_for_an_exact_match():
    # Two people of one name and birth date; Jane's record number was typed onto the first of them.
    namesake, jane = PID_JANE.replace(IHI, OTHER_IHI), f"PID|1||{IHI}~{MRN}||CITIZEN^JANE^^^^^L||19800215|F"
    people = [registered(namesake), registered(jane)]
    people[0][0]["record_id"], people[1][0]["record_id"] = "adt-A1", "adt-A2"
    people[1][0]["issues"] = [{"category": "error"}]                     # hers has an error; theirs has none
    entry, report = lab(f"PID|1||{IHI}~{MRN}||||||")
    _link(people, [(entry, report)])
    assert (entry["linked_patient"], codes(entry)) == ("adt-A2", [])


def test_a_renewed_card_and_a_correction_do_not_make_a_patient_someone_else():
    new_card = CARD.replace("22968184811", "24774045385")
    jane = "CITIZEN^JANE^^^^^L||19800215|F"
    for before in (jane.replace("19800215", "19810215"), jane.replace("JANE", "JAYNE"), jane.replace("19800215", "1980")):
        for card in (CARD, new_card):
            entry = link_to(f"PID|1||{card}~{MRN}||{jane}", f"PID|1||{CARD}~{MRN}||{before}", f"PID|1||{new_card}~{MRN}||{jane}")
            assert (entry["linked_patient"], codes(entry)) == ("adt-A2", [])


def test_a_namesake_with_another_card_does_not_stop_a_card_only_report():
    jane = f"PID|1||{CARD}||CITIZEN^JANE^^^^^L||19800215|F"
    namesake = f"PID|1||24774045385^^^AUSHIC^MC~DL9^^^DEMOLAB^MR||CITIZEN^JANE^^^^^L||19800215|F"
    for other in (namesake, namesake.replace("19800215", "")):
        entry = link_to(jane, PID_JANE, other)
        assert (entry["linked_patient"], entry["linked_by"], codes(entry)) == ("adt-A1", "medicare", [])


def test_a_partial_birth_date_completed_later_is_not_a_difference():
    for ids in (IHI, MRN):
        full = "SMITH^JANE^^^^^L||19800215|F"
        entry = registered_twice(ids, "CITIZEN^JANE^^^^^L||1980|F", full, full)
        assert (entry["linked_patient"], codes(entry)) == ("adt-A2", [])


def test_a_partial_birth_date_completed_later_is_not_another_person_on_the_card():
    full = f"PID|1||{CARD}||CITIZEN^JANE^^^^^L||19800215|F"
    for partial in ("1980", "198002"):
        entry = link_to(full, full.replace("19800215", partial), full)
        assert (entry["linked_patient"], entry["linked_by"], codes(entry)) == ("adt-A2", "medicare", [])


def test_a_newborn_who_is_named_keeps_their_results():
    named = "NGUYEN^MIA^^^^^L||20261010|F"
    for ids in (IHI, MRN):
        entry = registered_twice(ids, TWIN, named, named)
        assert (entry["linked_patient"], codes(entry)) == ("adt-A2", [])


def test_the_patients_own_former_ihi_is_flagged_not_refused():
    before = PID_JANE.replace(IHI, OTHER_IHI)
    entry = link_to(before, before, PID_JANE)                            # the lab still sends the old IHI
    assert (entry["linked_patient"], entry["linked_by"]) == ("adt-A1", "mrn")   # the registration that had it
    assert codes(entry) == [("warning", "link.demographic-mismatch", "PID-3[1]")]
    # a twin's record number typed onto the other's registration looks the same: still the right twin
    first, second = (f"PID|1||{ihi}~{MRN}||{TWIN}" for ihi in (IHI, OTHER_IHI))
    assert link_to(first, first, second)["linked_patient"] == "adt-A1"
    # but not when it is somebody else's, or the report does not say it is hers
    assert link_to(before, before, PID_JANE, PID_TOM)["linked_patient"] is None
    assert link_to(before.replace("CITIZEN^JANE^^^^^L||19800215|F", "|||"), before, PID_JANE)["linked_patient"] is None

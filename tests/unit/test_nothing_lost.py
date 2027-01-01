"""Nothing the lab sent is lost in silence: each record keeps its own files, one bad message does
not take others with it, and content that is not carried over is reported."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from gateway import pipeline, store
from gateway.ingest.hl7v2 import HL7ParseError, parse_text, split_text
from gateway.interface import session as session_module
from gateway.interface.mllp import split_messages
from gateway.interface.session import Session
from gateway.mapping.fhir_json import ID_MAX, resource_id

ROOT = Path(__file__).resolve().parents[2]
REGS = split_messages((ROOT / "fixtures/golden/clean-patients.hl7").read_text(encoding="utf-8"))
LABS = split_messages((ROOT / "fixtures/golden/lab-results.hl7").read_text(encoding="utf-8"))


def run(tmp_path, files: dict[str, str]):
    for name, text in files.items():
        path = tmp_path / "in" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")
    report = pipeline.run([tmp_path / "in"], "auto", tmp_path / "out", validate=False)
    resources = [json.loads(p.read_text(encoding="utf-8")) for p in (tmp_path / "out" / "resources").glob("*.json")]
    return report, resources


def found(record: dict) -> list[tuple[str, str]]:
    return [(i["message_id"], i["source_locator"]) for i in record["issues"]]


def lab_record(report: dict) -> dict:
    return next(r for r in report["records"] if r["kind"] == "lab-report")


# ---------------------------------------------------------------- several patients

def test_a_second_patients_results_are_never_filed_under_the_first(tmp_path):
    both = LABS[0] + "\r" + LABS[1].split("\r", 1)[1]
    report, resources = run(tmp_path, {"a.hl7": "\n".join(REGS[:2]), "l.hl7": both})
    assert found(lab_record(report)) == [("ingest.several-patients", "PID(2)-3")]
    assert [r["resourceType"] for r in resources] == ["Patient", "Patient"]
    o = report["summary"]["observations"]
    assert (o["built"], o["not_converted"]) == (0, 3)          # counted, not forgotten


def test_a_registration_naming_two_patients_registers_neither(tmp_path):
    both = REGS[0] + "\r" + next(s for s in REGS[1].split("\r") if s.startswith("PID"))
    report, resources = run(tmp_path, {"a.hl7": both})
    assert found(report["records"][0]) == [("ingest.several-patients", "PID(2)-3")] and not resources


def test_a_patient_segment_repeated_word_for_word_is_one_patient(tmp_path):
    seg = LABS[0].split("\r")
    pid = next(s for s in seg if s.startswith("PID"))
    again = pid.replace("PID|1|", "PID|2|")                      # as some senders do before each group
    report, _ = run(tmp_path, {"a.hl7": REGS[0], "l.hl7": "\r".join([*seg, again, seg[-1]])})
    rec = lab_record(report)
    assert found(rec) == [] and rec["linked_patient"] and rec["observations"] == rec["result_count"] == LABS[0].count("OBX|") + 1


def test_empty_fields_at_the_end_of_a_repeated_patient_segment_mean_nothing(tmp_path):
    seg = LABS[0].split("\r")
    pid = next(s for s in seg if s.startswith("PID"))
    report, _ = run(tmp_path, {"a.hl7": REGS[0], "l.hl7": "\r".join([*seg, pid + "|||", seg[-1]])})
    assert found(lab_record(report)) == [] and lab_record(report)["linked_patient"]


def test_refused_and_unmatched_reports_are_counted_apart(tmp_path):
    both = LABS[0] + "\r" + LABS[1].split("\r", 1)[1]
    report, _ = run(tmp_path, {"a.hl7": REGS[1], "l.hl7": both, "m.hl7": LABS[0]})
    got = report["summary"]["lab_reports"]
    assert (got["total"], got["linked"], got["orphans"], got["refused"]) == (2, 0, 1, 1)


# ---------------------------------------------------------------- content not carried over

def test_a_unit_sent_only_by_name_is_reported(tmp_path):
    named = LABS[0].replace("|%^^UCUM|", "|^percent|")
    assert named != LABS[0]
    report, _ = run(tmp_path, {"a.hl7": REGS[0], "l.hl7": named})
    assert ("ingest.not-carried", "OBX(1)-6.2") in found(lab_record(report))


def test_comments_ranges_and_flags_left_behind_are_reported(tmp_path):
    lab = LABS[0].replace("|%^^UCUM|||||F|", "|%^^UCUM|4.0-6.0|H|||F|", 1).replace(
        "\rOBX|2|", "\rNTE|1|L|Specimen haemolysed\rOBX|2|")
    report, _ = run(tmp_path, {"a.hl7": REGS[0], "l.hl7": lab})
    record = lab_record(report)
    assert found(record) == [("ingest.not-carried", at) for at in ("NTE(1)-3", "OBX(1)-7", "OBX(1)-8")]
    assert record["status"] == "pass" and record["observations"] == 2


@pytest.mark.parametrize("unit, kept", [("ug/L", True), ("ratio", True), ("{titer}", True),
                                        ("{nominal}", False), ("n/a", False), ("", False)])
def test_a_text_results_unit_is_kept_beside_the_value_unless_it_says_there_is_none(tmp_path, unit, kept):
    lab = LABS[1].replace("Cloudy urine (finding)||", f"Cloudy urine (finding)|{unit}^^UCUM|")
    report, resources = run(tmp_path, {"a.hl7": REGS[1], "l.hl7": lab})
    obs = next(r for r in resources if r["resourceType"] == "Observation")
    assert found(lab_record(report)) == [] and obs["valueString"] == "Cloudy urine (finding)"
    assert obs.get("note") == ([{"text": f"Unit sent by the lab: {unit}"}] if kept else None)


def test_an_unreadable_birth_date_on_a_report_is_said_not_skipped(tmp_path):
    report, _ = run(tmp_path, {"a.hl7": REGS[0], "l.hl7": LABS[0].replace("|19910601|", "|01/06/1991|")})
    record = lab_record(report)
    assert found(record) == [("ingest.bad-date", "PID-7")] and record["observations"] == 2


def test_digits_json_cannot_hold_are_not_numbers(tmp_path):
    report, resources = run(tmp_path, {"a.hl7": REGS[0], "l.hl7": LABS[0].replace("||6.1|", "||\u0666.\u0661|")})
    assert found(lab_record(report)) == [("ingest.bad-numeric", "OBX(1)-5")]
    assert len(resources) == 2          # the patient and the other result, both readable JSON


# ---------------------------------------------------------------- records keep their own files

def test_ids_that_fit_are_kept_and_others_never_meet():
    assert resource_id("lab-results-GOLDLAB0001-1") == "lab-results-GOLDLAB0001-1"
    made = [resource_id(n) for n in ("x" * 70 + "-1", "x" * 70 + "-2", "a_b", "a b", "a-b")]
    assert len(set(made)) == 5 and all(len(i) <= ID_MAX for i in made)


def test_results_from_a_long_file_name_do_not_overwrite_each_other(tmp_path):
    report, resources = run(tmp_path, {"a.hl7": REGS[0], "l" * 64 + ".hl7": LABS[0]})
    assert sum(r["resourceType"] == "Observation" for r in resources) == lab_record(report)["observations"] == 2


def test_a_patient_and_a_result_with_the_same_id_both_survive(tmp_path):
    reg = REGS[0].replace("|GOLD0001|", "|X-1|")
    report, resources = run(tmp_path, {"m.hl7": reg + "\n" + LABS[0].replace("|GOLDLAB0001|", "|X|")})
    assert sorted(r["resourceType"] for r in resources) == ["Observation", "Observation", "Patient"]
    assert sorted(r["id"] for r in resources) == ["m-X-1", "m-X-1", "m-X-2"]


def test_ids_that_differ_only_in_case_keep_separate_files(tmp_path):
    # Windows and macOS hold abc.json and ABC.json as one file.
    def reg(n, cid):
        return REGS[n].replace(f"|GOLD000{n + 1}|", f"|{cid}|")
    report, resources = run(tmp_path, {"a.hl7": "\n".join([reg(0, "abc"), reg(1, "ABC")])})
    files = [r["resource"] for r in report["records"]]
    assert len({f.casefold() for f in files}) == 2 and sorted(r["id"] for r in resources) == ["a-ABC", "a-abc"]


def test_same_named_files_keep_separate_records_and_the_run_can_be_saved(tmp_path):
    files = {f"{d}/a.hl7": REGS[0] for d in "xyz"} | {f"{d}/b.hl7": "garbage" for d in "xy"}
    report, _ = run(tmp_path, files)
    ids = [r["record_id"] for r in report["records"]]
    assert len(ids) == len(set(ids)) == 5
    db = store.connect(tmp_path / "history.db")
    store.save(db, report)
    db.close()


# ---------------------------------------------------------------- one bad message

def test_one_unreadable_message_does_not_lose_the_others(tmp_path):
    text = "\n".join([REGS[0], REGS[1] + "\rTHIS IS NOT HL7\rPV1|1|O", REGS[2]])
    report, _ = run(tmp_path, {"a.hl7": text})
    assert [(r["kind"], r["message_control_id"]) for r in report["records"]] == [
        ("unparseable", ""), ("patient", "GOLD0001"), ("patient", "GOLD0003")]
    assert report["records"][0]["status"] == "fail"


def test_split_text_reports_each_bad_message_once_and_parse_text_still_refuses():
    text = "PID|1\rPID|2\r" + REGS[0] + "\rnope\rnope\r" + REGS[1]
    messages, errors = split_text(text)
    assert [m.control_id for m in messages] == ["GOLD0002"] and [e.line for e in errors] == [1, 7]
    with pytest.raises(HL7ParseError):
        parse_text(text)


# ---------------------------------------------------------------- live session

def test_a_report_the_full_queue_refused_is_processed_when_sent_again(tmp_path, monkeypatch):
    monkeypatch.setattr(session_module, "MAX_HELD", 0)
    s = Session(tmp_path / "w")
    assert "not held" in s.receive(LABS[0])["text"]
    s.receive(REGS[0])
    again = s.receive(LABS[0])
    assert (again["code"], again["duplicate_of"], again["resources"]) == ("AA", None, 2)


def test_a_corrected_registration_takes_effect(tmp_path):
    s = Session(tmp_path / "w")
    assert s.receive(REGS[0].replace("|19910601|", "|01/06/1991|"))["code"] == "AE"
    fixed = s.receive(REGS[0].replace("|GOLD0001|", "|GOLD0101|").replace("CHEN^", "CHENG^"))
    report = s.receive(LABS[0].replace("CHEN^", "CHENG^"))
    assert report["linked_patient"].endswith("GOLD0101") and fixed["code"] == "AA" and report["issues"] == []


# ---------------------------------------------------------------- any machine

def test_names_survive_whatever_the_machines_default_encoding(tmp_path):
    (tmp_path / "in.hl7").write_text(REGS[0].replace("CHEN^", "NGUY\u1ec4N^"), encoding="utf-8", newline="")
    code = ("import sys; from pathlib import Path; from gateway import pipeline; t = Path(sys.argv[1]); "
            "pipeline.run([t / 'in.hl7'], 'auto', t / 'out', validate=False)")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env |= {"PYTHONUTF8": "0", "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0"}        # not UTF-8 by default
    subprocess.run([sys.executable, "-c", code, str(tmp_path)], check=True, env=env, cwd=ROOT)
    [patient] = (tmp_path / "out" / "resources").glob("*.json")
    assert "NGUY\u1ec4N" in patient.read_text(encoding="utf-8")

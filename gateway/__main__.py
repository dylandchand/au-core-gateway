"""Command line entry point.

    python -m gateway run fixtures/golden fixtures/faults --out out
    python -m gateway history              # runs recorded in out/history.db
    python -m gateway diff                 # errors that appeared or went away since the last
                                           # run over the same inputs (exit 1 if any appeared)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from gateway import examples, pipeline, store


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gateway", description="AU Core FHIR conformance gateway",
        epilog="For synthetic data only. Not certified, not for clinical use: do not process real patient data.")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="convert HL7 v2 files and validate against AU Core")
    run.add_argument("inputs", nargs="+", type=Path, help=".hl7 files or folders")
    run.add_argument("--source", default="auto",
                     help="mapping rules file (gateway/mapping/rules/<name>.yaml) for every message, or "
                          "'auto' (default) to choose each message's rules by its sender (MSH-3, MSH-4)")
    run.add_argument("--out", type=Path, default=Path("out"), help="output folder")
    run.add_argument("--dashboard", action="store_true", help="also write out/dashboard.html")
    run.add_argument("--validate-all-observations", action="store_true", default=None,
                     help="validate every Observation, however large the run (slow at scale)")
    run.add_argument("--observation-sample", type=int, default=pipeline.SAMPLE_PER_THOUSAND, metavar="N",
                     help="in large runs, validate every result shape plus N per 1000 others (default %(default)s)")
    run.add_argument("--faults", type=Path, default=None, metavar="LEDGER",
                     help="faults.json from scripts/inject_faults.py: measure detection against it")
    run.add_argument("--store", type=Path, default=store.DEFAULT,
                     help="results store to record the run in (default %(default)s)")
    run.add_argument("--no-store", action="store_true", help="do not record the run")
    hist = sub.add_parser("history", help="list recorded runs")
    hist.add_argument("--store", type=Path, default=store.DEFAULT)
    hist.add_argument("--limit", type=int, default=20)
    df = sub.add_parser("diff", help="errors that appeared or were resolved between two runs (exit 1 if any appeared)")
    df.add_argument("old", type=int, nargs="?", help="run id (default: the run before NEW over the same inputs)")
    df.add_argument("new", type=int, nargs="?", help="run id (default: the latest run)")
    df.add_argument("--store", type=Path, default=store.DEFAULT)
    df.add_argument("--show", type=int, default=30, help="findings listed per side (default %(default)s)")
    dash = sub.add_parser("dashboard", help="turn a report.json into a self-contained dashboard page")
    dash.add_argument("report", type=Path, help="path to report.json")
    dash.add_argument("--html", type=Path, default=None, help="output page (default: next to the report)")
    dash.add_argument("--fragment", action="store_true",
                      help="write the page body only (for hosts that add their own <html> skeleton)")
    dash.add_argument("--inputs", type=Path, nargs="+", default=None,
                      help="the .hl7 files or folders the run read, if they are outside this folder "
                           "(so the page can show the lab's original lines)")
    lis = sub.add_parser("listen", help="receive HL7 v2 over MLLP on this computer and answer each message with an ACK")
    lis.add_argument("--host", default="127.0.0.1", help="address to listen on (default: this computer only)")
    lis.add_argument("--port", type=int, default=2575, help="port (default 2575, IANA's registered HL7 port)")
    lis.add_argument("--state", type=Path, default=None,
                     help="keep registrations and held lab reports in this file across restarts")
    snd = sub.add_parser("send", help="send .hl7 files to a listener over MLLP, one message at a time, and print each ACK")
    snd.add_argument("inputs", type=Path, nargs="+")
    snd.add_argument("--host", default="127.0.0.1")
    snd.add_argument("--port", type=int, default=2575)
    insp = sub.add_parser("inspector", help="build the Message Inspector page (runs the gateway in a browser)")
    insp.add_argument("--report", type=Path, default=None,
                      help="a report.json that includes the built-in examples, for their recorded validator findings")
    insp.add_argument("--out", type=Path, default=Path("out/inspector"))
    insp.add_argument("--allow-substituted", action="store_true",
                      help="accept a report made with stand-in packages (local previews only, never publish)")
    mon = sub.add_parser("monitor", help="build the Interface Monitor page (a simulated lab feed, acknowledged in a browser)")
    mon.add_argument("--feed", type=Path, default=None,
                     help="a Synthea feed folder with adt/ and oru/ (default: the built-in examples only)")
    mon.add_argument("--out", type=Path, default=Path("out/monitor"))
    show = sub.add_parser("showcase", help="build the Showcase page (the project in one page, with one run's headline numbers)")
    show.add_argument("--report", type=Path, required=True, help="the report.json whose numbers the page shows")
    show.add_argument("--out", type=Path, default=Path("out/showcase"))
    show.add_argument("--allow-substituted", action="store_true",
                      help="accept a report made with stand-in packages (local previews only, never publish)")
    args = parser.parse_args(argv)

    if args.command == "listen":
        import asyncio
        from gateway.interface import mllp
        try:
            from gateway.interface.session import Session
            asyncio.run(mllp.serve(args.host, args.port, Session(state=args.state)))
        except KeyboardInterrupt:
            print("Stopped.")
        return 0
    if args.command == "send":
        from gateway.interface import mllp
        for ack in mllp.send(args.inputs, args.host, args.port):
            msa = next((s for s in ack.split("\r") if s.startswith("MSA")), "MSA")
            print(msa)
        return 0
    if args.command == "inspector":
        from gateway.inspector import build as inspector
        page = inspector.build(args.out, args.report, args.allow_substituted)
        print(f"Message Inspector: {page}")
        return 0
    if args.command == "monitor":
        from gateway.monitor import build as monitor
        page = monitor.build(args.out, args.feed)
        print(f"Interface Monitor: {page}")
        return 0
    if args.command == "showcase":
        from gateway.showcase import build as showcase
        try:
            page = showcase.build(args.out, args.report, args.allow_substituted)
        except showcase.SubstitutedReport as e:
            print(f"Showcase not built: {e}", file=sys.stderr)
            return 1
        print(f"Showcase: {page}")
        return 0

    if args.command == "dashboard":
        return _dashboard(args.report, args.html or args.report.parent / "dashboard.html", args.fragment,
                          pipeline.source_locations(args.inputs) if args.inputs else None)
    if args.command == "history":
        return _history(args.store, args.limit)
    if args.command == "diff":
        return _diff(args.store, args.old, args.new, args.show)

    report = pipeline.run(args.inputs, args.source, args.out, args.validate_all_observations,
                          args.observation_sample, args.faults,
                          examples.EXPECTATIONS if examples.EXPECTATIONS.exists() else None)
    pipeline.print_summary(report)
    print(f"\nFull report: {args.out / 'report.json'}")
    if not args.no_store:
        db = store.connect(args.store)
        run_id = store.save(db, report)
        print(f"Recorded as run {run_id} in {args.store} (compare with: python -m gateway diff)")
    if args.dashboard:
        _dashboard(args.out / "report.json", args.out / "dashboard.html", False,
                   pipeline.source_locations(args.inputs))
    return 0


def _history(path: Path, limit: int) -> int:
    if not path.exists():
        print(f"no runs recorded yet ({path})")
        return 0
    rows = store.history(store.connect(path), limit)
    print(f"{'run':>4}  {'generated (UTC)':<25} {'records':>8} {'passed':>8} {'errors':>7} {'faults':>9}  inputs")
    for r in rows:
        flag = "  (substituted packages)" if r["substitutions"] else ""
        print(f"{r['id']:>4}  {r['generated']:<25} {r['records']:>8} {r['passed']:>8} {r['errors']:>7} "
              f"{r['faults']:>9}  {' '.join(r['inputs'])}{flag}")
    return 0


def _diff(path: Path, old: int | None, new: int | None, show: int) -> int:
    if not path.exists():
        print(f"no runs recorded yet ({path})")
        return 2
    db = store.connect(path)
    new = new or store.latest_run(db)
    old = old or (store.previous_run(db, new) if new else None)
    if not new or not old:
        print("need two runs over the same inputs to compare (or pass two run ids)")
        return 2
    d = store.diff(db, old, new)
    print(f"Run {old} -> run {new}: {len(d['appeared'])} findings appeared, {len(d['resolved'])} resolved, "
          f"{d['unchanged']} unchanged (errors and gateway warnings, by record, id and field)")
    for title, rows in (("Appeared", d["appeared"]), ("Resolved", d["resolved"])):
        if rows:
            print(f"\n{title}:")
            for f in rows[:show]:
                print(f"  {f['category']:<8} {f['record_id']:<34} {f['at']:<12} {f['id']}")
            if len(rows) > show:
                print(f"  ... and {len(rows) - show} more")
    return 1 if d["appeared"] else 0


def _dashboard(report: Path, html: Path, fragment: bool, sources: dict[str, Path] | None = None) -> int:
    from gateway.dashboard.build import build
    data = build(report, html, fragment, sources)
    size_mb = html.stat().st_size / 1_000_000
    print(f"Dashboard: {html} ({size_mb:.1f} MB, full detail for "
          f"{data['meta']['detail_records']} of {data['meta']['total_records']} records)")
    if data['meta'].get("source_lines_missing"):
        print(f"Note: the lab's original lines were not found for {data['meta']['source_lines_missing']} record(s); "
              "the page shows their findings only. Rebuild with: python -m gateway dashboard "
              f"{report} --inputs <the .hl7 files or folders>")
    return 0


if __name__ == "__main__":
    sys.exit(main())

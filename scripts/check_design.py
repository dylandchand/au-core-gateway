"""Advisory design check of the built site pages with Impeccable's deterministic rules.

Runs `npx impeccable@<pinned> detect --json` on each page (version pinned in versions.toml),
lists every finding, and sets aside the few that are deliberate, each with its reason. It never
fails the build: these are design heuristics, a second opinion, not a conformance check.
In GitHub Actions, findings that are not set aside become warning annotations.

Usage:  python scripts/check_design.py site/index.html site/inspector/index.html
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# (rule, text in the finding's snippet, why it stays[, the one page it applies to])
DELIBERATE = [
    ("side-tab", ".json .ln.", "a coloured bar at the start of a code line marks that line (a problem, or the "
                               "one selected), as code editors do; it sits on a line, not a card"),
    ("side-tab", ".ln-", "the shared problem-line marker (gateway/site.py): the same coloured bar at the start "
                         "of a code line that holds an error or warning, as code editors do; on a line, not a card"),
    ("cramped-padding", "prov-table", "a bordered frame round a data table ('Where this data comes from'): the "
                                      "table's own cells carry the padding, as in any data table"),
    # The Showcase keeps the owner's portfolio and STNC system on purpose (CLAUDE.md); only there:
    ("cramped-padding", "children flush against border", "hairline-ruled columns and rows, text aligned to the start "
     "of each rule, as on the owner's portfolio and its case studies", "showcase/"),
    ("overused-font", "instrument s", "Instrument Sans and Serif are the owner's brand type, shared with the portfolio "
     "and STNC, chosen by the owner for the Showcase", "showcase/"),
    ("all-caps-body", "uppercase on", "the mono labels and buttons of the owner's system; the counted characters include "
     "each link's visually hidden screen-reader text, e.g. '(on the project site)'", "showcase/"),
]


def deliberate(f: dict, page: str = "") -> str | None:
    page = page.replace("\\", "/")
    for rule, text, why, *only in DELIBERATE:
        if only and f"/{only[0]}" not in page and not page.startswith(only[0]):
            continue
        if f.get("antipattern") == rule and text in f.get("snippet", "").lower():
            return why
    return None


def main(pages: list[str]) -> int:
    version = tomllib.loads((ROOT / "versions.toml").read_text(encoding="utf-8"))["design_check"]["impeccable"]
    gha = os.environ.get("GITHUB_ACTIONS") == "true"
    open_count = 0
    for page in pages:
        run = subprocess.run(["npx", "-y", f"impeccable@{version}", "detect", "--json", page],
                             capture_output=True, text=True)
        try:
            findings = json.loads(run.stdout or "[]")
        except json.JSONDecodeError:
            print(f"{page}: the design check did not run ({run.stderr.strip()[:200]})")
            continue
        kept = [(f, deliberate(f, page)) for f in findings]
        live = [f for f, why in kept if not why]
        open_count += len(live)
        print(f"{page}: {len(live)} finding(s), {len(findings) - len(live)} set aside as deliberate")
        for f, why in kept:
            line = f"  {f['severity']}: {f['name']} ({f['antipattern']}): {f.get('snippet', '')}"
            print(line + (f"  [deliberate: {why}]" if why else ""))
            if gha and not why:
                print(f"::warning title=Design check ({Path(page).parent.name or 'site'})::{f['name']}: {f.get('snippet', '')}")
    print(f"Impeccable {version}: {open_count} open finding(s) (advisory; never fails the build)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Replace showcase-live/ (what Cloudflare serves at gateway.dylanchand.com) with the Showcase one
CI run built and checked.

    python scripts/refresh_showcase.py            # the latest successful CI run on main
    python scripts/refresh_showcase.py 1234567890 # a given run (it must still be a push to main)

Only a successful run of the CI workflow, from a push to main, is accepted: that run built the page
from its own report (the official validator, no package substitutions, which the build refuses) and
passed the accessibility, keyboard and design checks. The page is copied byte for byte from the
run's "dashboard" artifact, never rebuilt here, and showcase-live/release.json records which run and
commit it came from (it is served too, so anyone can trace the page back). Commit the result; the
push to main is what Cloudflare deploys. Needs the GitHub CLI (gh), signed in; no Cloudflare token.

The copy is never edited by hand: tests/unit/test_showcase.py checks it is a whole, publishable
build with its record.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIVE = ROOT / "showcase-live"
WORKFLOW = "ci.yml"
ARTIFACT = "dashboard"            # the scale job's upload: site/, with the Showcase in showcase/


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], cwd=ROOT, check=True, capture_output=True, text=True,
                          encoding="utf-8").stdout


def latest_run() -> str:
    runs = json.loads(gh("run", "list", "--workflow", WORKFLOW, "--branch", "main", "--event", "push",
                         "--status", "success", "--limit", "1", "--json", "databaseId"))
    if not runs:
        sys.exit("no successful CI run from a push to main yet")
    return str(runs[0]["databaseId"])


def check_run(run_id: str) -> dict:
    run = json.loads(gh("run", "view", run_id, "--json",
                        "databaseId,headSha,headBranch,event,conclusion,workflowName,createdAt,url"))
    problems = [f"{what} is {run[key]!r}, not {want!r}" for key, want, what in [
        ("conclusion", "success", "the run's result"), ("headBranch", "main", "its branch"),
        ("event", "push", "what started it"), ("workflowName", "CI", "its workflow")] if run[key] != want]
    if problems:
        sys.exit(f"run {run_id} cannot be published: " + "; ".join(problems))
    return run


def check_page(folder: Path) -> None:
    """The same promises the unit tests hold the committed copy to."""
    sys.path.insert(0, str(ROOT))
    from gateway.showcase.build import headers   # the build's own _headers, recomputed from the page
    page = folder / "index.html"
    if not page.is_file() or not (folder / "_headers").is_file():
        sys.exit(f"the artifact has no complete Showcase in {folder.name}/")
    html = page.read_bytes().decode("utf-8")
    if "Not for publishing." in html:
        sys.exit("the artifact's Showcase was built from a substituted report")
    if (folder / "_headers").read_bytes().decode("utf-8") != headers(html):
        sys.exit("the artifact's _headers does not match its page's scripts")
    if re.search(r"__[A-Z_]+__", html):
        sys.exit("the artifact's page has unfilled markers")


def main(argv: list[str]) -> int:
    run_id = argv[0] if argv else latest_run()
    run = check_run(run_id)
    with tempfile.TemporaryDirectory() as tmp:
        gh("run", "download", run_id, "--name", ARTIFACT, "--dir", tmp)
        built = Path(tmp) / "showcase"
        check_page(built)
        if LIVE.exists():
            shutil.rmtree(LIVE)
        shutil.copytree(built, LIVE)
    record = {"run": run["databaseId"], "run_url": run["url"], "commit": run["headSha"],
              "branch": run["headBranch"], "run_started": run["createdAt"], "artifact": f"{ARTIFACT}/showcase"}
    (LIVE / "release.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"showcase-live/ is now CI run {run['databaseId']} (commit {run['headSha'][:12]}): {run['url']}")
    print("Review and commit it; the push to main is what Cloudflare deploys.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

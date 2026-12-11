"""The Showcase (gateway/showcase/): a guided story that only displays a report. Its numbers are
the report's own, its translation and its refusal are the gateway's real output wired to the right
characters of the HL7 line, a report made with stand-in packages is refused, and the page is
complete without motion (every scene's final state is in the HTML)."""

import json
import re

import pytest

from gateway.showcase import build as show

ROOT = show.ROOT

REPORT = {
    "generated": "2026-10-30T08:38:44+00:00",
    "validator": "FHIR Validation tool Version 7.0.2 (Git# x)",
    "versions": {"hl7.fhir.au.core": "2.0.0", "hl7.fhir.au.base": "6.0.0", "hl7.fhir.r4.core": "4.0.1"},
    "package_substitutions": [],
    "data_sources": [{"kind": "examples", "path": "fixtures/golden", "files": 3, "seed": 20261019, "suburbs": 5,
                      "made_by": "scripts/make_fixtures.py"}],
    "summary": {"files": 4, "records": 7419, "passed": 7301, "failed": 118,
                "patients": {"total": 517, "passed": 480},
                "lab_reports": {"total": 6902, "linked": 6880, "orphans": 22, "results": 123457, "passed": 6821},
                "observations": {"built": 123401, "validated": 912, "shapes": 77, "shapes_validated": 77,
                                 "mode": "every shape + 5/1000 sample", "failed_validation": 3, "not_converted": 56},
                "error": 1, "could-not-check": 2, "warning": 3, "info": 4},
    "faults": {"injected": 40, "detected": 39, "ledger": {"seed": 1, "per_type": 20, "source_feed": "x"},
               "stages": ["ingest", "mapping", "validator", "link"],
               "clean_records": {"total": 7349, "passed": 7349, "false_alarms": 0, "false_alarm_examples": []},
               "faulted_records": {"total": 40, "passed": 20, "passing_by_type": {}},
               "other_records": {"total": 30, "passed": 12},
               "types": [{"name": "ihi-check-digit", "what": "last digit of the IHI changed", "injected": 20,
                          "detected": 20, "caught_by": {"validator": 20}},
                         {"name": "orphan-result", "what": "lab report for nobody", "injected": 20,
                          "detected": 19, "caught_by": {"link": 19}}]},
}


def _text(html: str) -> str:
    html = re.sub(r'<span class="count" aria-hidden="true"[^>]*>[^<]*</span>', "", html)   # read the .sr copy once
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


@pytest.fixture(scope="module")
def page(tmp_path_factory):
    out = tmp_path_factory.mktemp("site")
    report = out / "report.json"
    report.write_text(json.dumps(REPORT), encoding="utf-8")
    return show.build(out / "showcase", report).read_text(encoding="utf-8")


def test_numbers_are_the_reports_own(page):
    text = _text(page)
    assert "123,401 lab results turned into AU Core records" in text
    assert "Out of 123,457 received. 56 had a problem" in text
    assert "39 / 40 planted mistakes caught" in text          # as scored by gateway/faults.py
    assert "0 false alarms" in text and "Across 7,349 records" in text
    assert "77 / 77 kinds of test result checked" in text and "912 of 123,401 results in all" in text
    assert "7,349 records nobody touched, and 40 mistakes planted on purpose" in text


def test_counters_carry_their_final_value_without_javascript(page):
    for to, shown in re.findall(r'<span class="count" aria-hidden="true" data-to="(\d+)">([\d,]+)</span>', page):
        assert shown == f"{int(to):,}"


def test_a_miss_is_marked_red_and_a_full_catch_green(page):
    tones = dict((label, tone) for tone, label in
                 re.findall(r'<div class="stat ([a-z]+)">.*?<p class="stat-l">([^<]+)</p>', page))
    assert tones["planted mistakes caught"] == "fail"       # 39 of 40 is not all
    assert tones["false alarms"] == "pass"


def test_the_field_of_dots_draws_the_reports_counts(page):
    data = json.loads(re.search(r'<script type="application/json" id="scene-data">(.*?)</script>', page, re.S)[1])
    assert data["dots"] == {"clean": 7349, "alarms": 0, "planted": 40, "caught": 39}
    assert data["stops"] == [2, 3]                          # the checks that caught something: validator, link


def test_each_checkpoint_lists_what_it_caught(page):
    text = _text(page)
    assert "Official validator" in text and "Last digit of the IHI changed" in text
    assert "Patient matching" in text and "Lab report for nobody" in text
    assert text.count("Caught 1 kind of planted mistake") == 2


def test_every_section_and_the_provenance_are_there(page):
    for anchor, _ in show.SECTIONS:
        assert f'id="{anchor}"' in page
    assert "Where this data comes from" in page
    assert not re.findall(r"__[A-Z_]+__", page)


def test_translation_is_the_gateways_real_output():
    ex = show.example()
    rows = {r["path"]: r for r in ex["rows"]}
    assert [r["path"] for r in ex["rows"]] == show.EXAMPLE_PATHS
    for r in ex["rows"]:
        assert ex["pid"][r["start"]:r["end"]] == r["hl7"]     # the wire starts at the exact characters
    hl7, fhir = rows["Patient.birthDate"]["hl7"], rows["Patient.birthDate"]["fhir"]
    assert rows["Patient.birthDate"]["at"] == "PID-7"
    assert fhir == f"{hl7[:4]}-{hl7[4:6]}-{hl7[6:8]}"
    assert rows["Patient.name[0].family"]["hl7"] == rows["Patient.name[0].family"]["fhir"]


def test_every_mapping_has_a_field_and_a_fhir_line():
    ex = show.example()
    line, rows = show.read_html(ex)
    chips, fhir, maps = show.translate_html(ex)
    for k in range(len(show.EXAMPLE_PATHS)):
        assert line.count(f'class="f" data-k="{k}"') == 1
        assert rows.count(f'class="rr" data-k="{k}"') == 1
        assert chips.count(f'class="chip" data-k="{k}"') == 1
        assert fhir.count(f'data-k="{k}"') == 1
        assert maps.count(f'<li data-k="{k}">') == 1


def test_the_refusal_is_the_gateways_own_finding():
    r = show.refusal()
    assert r["id"] == "ingest.bad-date" and r["at"] == "PID-7"
    assert r["pid"][r["start"]:r["end"]] == r["value"] == "02/04/1998"
    assert r["readings"] == ["2 April 1998", "4 February 1998"]
    line, reads, finding = show.refuse_html(r)
    assert '<span class="xf">02/04/1998</span>' in line
    assert "ingest.bad-date" in finding and r["hint"].split(".")[0] in finding


def test_a_date_is_ambiguous_only_when_both_readings_exist_and_differ():
    assert show.readings("02/04/1998") == ["2 April 1998", "4 February 1998"]
    assert show.readings("13/04/1998") == []                  # no 13th month: only one reading
    assert show.readings("04/04/1998") == []                  # the same day either way
    assert show.readings("19980402") == []


def test_span_of_finds_fields_repeats_and_components():
    line = "PID|1||111^^^A^NI~222^^^B^MC||SMITH^JO||19900102|F"
    for locator, text in [("PID-7", "19900102"), ("PID-3[2]", "222^^^B^MC"), ("PID-5[1].2", "JO"), ("PID-8", "F")]:
        start, end = show.span_of(locator, line)
        assert line[start:end] == text


def test_a_report_with_stand_in_packages_is_refused(tmp_path):
    report = tmp_path / "report.json"
    report.write_text(json.dumps(REPORT | {"package_substitutions": ["hl7.fhir.au.core#2.0.0"]}), encoding="utf-8")
    with pytest.raises(show.SubstitutedReport):
        show.build(tmp_path / "showcase", report)
    html = show.build(tmp_path / "showcase", report, allow_substituted=True).read_text(encoding="utf-8")
    assert "Not for publishing." in html


def test_without_the_validator_nothing_claims_a_conformance_check():
    text = _text(show.figures(show.build_data(REPORT | {"validator": "not run"})))
    assert "Not run" in text and "checked by HL7" not in text


def test_examples_only_run_shows_the_examples():
    report = {k: v for k, v in REPORT.items() if k != "faults"}
    report["examples"] = {"clean": {"files": 1, "records": 3, "passed": 3, "expected_records": 3, "failed": []},
                          "broken": {"files": 2, "as_expected": 2, "items": [
                              {"file": "missing-sex.hl7", "as_expected": True},
                              {"file": "lab-name-mismatch.hl7", "as_expected": True}]}}
    data = show.build_data(report)
    assert "2 / 2 broken examples caught exactly" in _text(show.figures(data))
    assert "3 / 3 clean example records passed" in _text(show.figures(data))
    assert json.loads(show.scene_data(data)) == {"gates": 4, "stops": [],
                                                 "dots": {"clean": 3, "alarms": 0, "planted": 2, "caught": 2}}
    assert "Caught" not in show.gates_html(data)            # no planted mistakes in this run


def test_the_page_brings_its_own_fonts_and_script(page, tmp_path_factory):
    """Fonts and the smooth-scroll script are served beside the page, with their licences;
    nothing loads from another site (no font or script CDN)."""
    out = show.build(tmp_path_factory.mktemp("own") / "showcase", _report(tmp_path_factory)).parent
    for f in ["fonts/instrument-sans-latin.woff2", "fonts/instrument-serif-latin.woff2",
              "fonts/instrument-serif-italic-latin.woff2", "fonts/OFL-instrument-sans.txt",
              "fonts/OFL-instrument-serif.txt", "vendor/lenis.min.js", "vendor/LICENSE-lenis.txt"]:
        assert (out / "assets" / f).is_file(), f
    for ref in re.findall(r'(?:src|href)="([^"#]+)"', re.sub(r'<a [^>]*>|<link rel="canonical"[^>]*>', "", page)):
        assert ref.startswith("assets/"), f"loads {ref} from elsewhere"


def _report(factory):
    p = factory.mktemp("rep") / "report.json"
    p.write_text(json.dumps(REPORT), encoding="utf-8")
    return p


def test_the_published_headers_allow_only_the_pages_own_scripts(tmp_path):
    """Cloudflare's _headers: the inline scripts are allowed by hash, so an edited page that
    is not rebuilt (or anything injected) does not run."""
    page = show.build(tmp_path / "showcase", _report_at(tmp_path))
    rules = (page.parent / "_headers").read_text(encoding="utf-8")
    html = page.read_bytes().decode("utf-8")      # the bytes a browser hashes (read_text would hide \r\n)
    import base64, hashlib
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(scripts) == 2                                   # the theme pre-paint and the page script
    for js in scripts:
        digest = base64.b64encode(hashlib.sha256(js.encode("utf-8")).digest()).decode()
        assert f"'sha256-{digest}'" in rules
    assert "'unsafe-inline'" not in rules.split("script-src", 1)[1].split(";", 1)[0]
    assert "frame-ancestors 'none'" in rules


def test_live_json_carries_exactly_what_the_page_was_built_with(tmp_path):
    """live.json (published with the project site) holds the same rendered parts as the page, so a
    page built from an earlier run shows this run's numbers as the build would have written them."""
    page = show.build(tmp_path / "showcase", _report_at(tmp_path))
    html = page.read_bytes().decode("utf-8")
    live = json.loads((page.parent / "live.json").read_text(encoding="utf-8"))
    assert live["schema"] == show.LIVE_SCHEMA and live["substitutions"] == 0
    assert live["generated"] == REPORT["generated"]
    assert live["scene"] == json.loads(re.search(r'id="scene-data">(.*?)</script>', html, re.S)[1])
    for key, part in live["html"].items():
        el = re.search(rf'data-live="{key}">(.*?)</(?:div|ol|ul|p|section)>\s', html, re.S)
        assert el and part in html, f"{key}: the page and live.json disagree"
    assert f'data-live-text="au_core">{live["au_core"]}<' in html
    config = json.loads(re.search(r'id="live">(.*?)</script>', html, re.S)[1])
    assert config == {"url": show.LIVE_URL, "schema": show.LIVE_SCHEMA, "generated": REPORT["generated"]}


def test_the_page_may_read_live_numbers_only_from_the_project_site(tmp_path):
    from gateway import site
    page = show.build(tmp_path / "showcase", _report_at(tmp_path))
    rules = (page.parent / "_headers").read_text(encoding="utf-8")
    origin = site.SITE_URL.split("/")[2]
    assert show.LIVE_URL.startswith(site.SITE_URL)
    assert re.search(r"connect-src ([^;]*);", rules)[1] == f"'self' https://{origin}"


def test_every_part_that_depends_on_the_run_is_marked_for_live_numbers():
    """A page built from an older run must not mix its numbers with a newer run's: every part
    rendered from the report is one of the parts live.json replaces."""
    src = show.PAGE.read_text(encoding="utf-8")
    from_report = {"__GATES__": "gates", "__SCALE_LEAD__": "scale_lead", "__FIGURES__": "figures",
                   "__LEGEND__": "legend", "__PROVENANCE__": "provenance", "__ABOUT__": "about"}
    for marker, key in from_report.items():
        assert re.search(rf'data-live="{key}"[^>]*>\s*{marker}', src), marker
    assert 'data-live-text="au_core">__AU_CORE__<' in src
    assert set(from_report.values()) == set(show.run_parts({**show.build_data(REPORT)})["html"])


def _report_at(path):
    p = path / "report.json"
    p.write_text(json.dumps(REPORT), encoding="utf-8")
    return p


def test_the_workers_config_serves_the_verified_copy_at_the_showcases_own_address():
    """wrangler.jsonc deploys showcase-live/ (the verified copy) at the address the page names as
    canonical, and nowhere else, with the versions pinned in versions.toml."""
    import tomllib
    from gateway import site
    text = (ROOT / "wrangler.jsonc").read_text(encoding="utf-8")
    config = json.loads(re.sub(r"^\s*//.*$", "", text, flags=re.M))
    host = site.SHOWCASE_HOME.removeprefix("https://").rstrip("/")
    assert config["routes"] == [{"pattern": host, "custom_domain": True}]
    assert config["workers_dev"] is False and config["preview_urls"] is False
    assert config["assets"] == {"directory": "./showcase-live"}
    pins = tomllib.loads((ROOT / "versions.toml").read_text(encoding="utf-8"))["showcase"]
    assert config["compatibility_date"] == pins["compatibility_date"]
    assert config["$schema"].startswith(f"https://unpkg.com/wrangler@{pins['wrangler']}/")
    assert f"npx wrangler@{pins['wrangler']} deploy" in text   # the deploy command Cloudflare is told to run


def test_the_live_copy_is_a_whole_publishable_ci_build():
    """showcase-live/ is what Cloudflare serves: a CI build from main, copied byte for byte by
    scripts/refresh_showcase.py, never edited by hand."""
    live = ROOT / "showcase-live"
    if not (live / "index.html").exists():
        pytest.skip("no live copy yet: run scripts/refresh_showcase.py after a CI run on main")
    import base64, hashlib
    from gateway import site
    record = json.loads((live / "release.json").read_text(encoding="utf-8"))
    assert record["branch"] == "main" and re.fullmatch(r"[0-9a-f]{40}", record["commit"])
    assert record["run_url"].endswith(f"/actions/runs/{record['run']}")
    html = (live / "index.html").read_bytes().decode("utf-8")    # bytes: line endings untouched
    assert "Not for publishing." not in html and not re.findall(r"__[A-Z_]+__", html)
    assert f'<link rel="canonical" href="{site.SHOWCASE_HOME}">' in html
    rules = (live / "_headers").read_bytes().decode("utf-8")
    for js in re.findall(r"<script>(.*?)</script>", html, re.S):
        digest = base64.b64encode(hashlib.sha256(js.encode("utf-8")).digest()).decode()
        assert f"'sha256-{digest}'" in rules, "the page's scripts would be blocked by its own headers"
    for ref in re.findall(r'(?:src|href)="(assets/[^"#]+)"', html):
        assert (live / ref).is_file(), f"{ref} is missing from the copy"


def test_the_page_names_its_published_address(page):
    from gateway import site
    assert f'<link rel="canonical" href="{site.SHOWCASE_HOME}">' in page


def test_the_page_links_back_to_the_owners_portfolio(page):
    """The portfolio's case study links here; the footer links back, marked as leaving the page."""
    from gateway import site
    foot = page[page.index('<footer class="foot">'):page.index("</footer>")]
    link = re.search(rf'<a [^>]*href="{re.escape(site.PORTFOLIO_URL)}"[^>]*>(.*?)</a>', foot, re.S)
    assert link and 'rel="noopener"' in link[0]
    assert "dylanchand.com" in link[1] and '<span class="sr"> (portfolio)</span>' in link[1]


def test_narrower_screens_reach_every_chapter_from_the_foot(page):
    """Where the top bar has no room for the chapters, a bar at the foot lists every one (and the
    opening) in a native disclosure, and still offers the live results."""
    bar = page[page.index('<nav class="chap"'):]
    bar = bar[:bar.index("</nav>")]
    assert 'aria-label="Chapters"' in bar and "<details" in bar and "<summary" in bar
    top = page[page.index('<nav class="secnav"'):]
    top = top[:top.index("</nav>")]
    chapters = re.findall(r'href="(#[a-z]+)"', top)
    assert len(chapters) == 6 and re.findall(r'href="(#[a-z]+)"', bar) == ["#intro", *chapters]
    assert 'class="toplink chap__live"' in bar

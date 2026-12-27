"""I flussi di GitHub e gli script di manutenzione tengono le loro promesse."""
from __future__ import annotations

import importlib.util
import json
import re
from datetime import date, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from einvoice.payments import rates_known_until

yaml = pytest.importorskip("yaml")

_ROOT = Path(__file__).resolve().parent.parent
_FLOWS = sorted((_ROOT / ".github" / "workflows").glob("*.yml"))


def _script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, _ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _flow(path: Path) -> dict[Any, Any]:
    return dict(yaml.safe_load(path.read_text(encoding="utf-8")))


@pytest.mark.parametrize("path", _FLOWS, ids=lambda path: path.name)
def test_every_action_is_pinned_to_a_commit(path: Path) -> None:
    used = re.findall(r"uses: (\S+)(.*)", path.read_text(encoding="utf-8"))
    assert used
    loose = [name for name, note in used
             if not name.startswith("./") and not (re.search(r"@[0-9a-f]{40}$", name) and re.search(r"# v\d", note))]
    assert loose == []


@pytest.mark.parametrize("path", _FLOWS, ids=lambda path: path.name)
def test_a_flow_can_only_read_unless_a_job_says_otherwise(path: Path) -> None:
    flow = _flow(path)
    assert flow["permissions"] in ({}, {"contents": "read"})
    writes = {name: job["permissions"] for name, job in flow["jobs"].items()
              if any(level == "write" for level in job.get("permissions", {}).values())}
    assert writes in ({}, {"release": {"contents": "write"}})


def test_a_release_starts_from_a_tag_and_stays_on_github() -> None:
    path = _ROOT / ".github" / "workflows" / "release.yml"
    flow = _flow(path)
    # YAML legge «on» come True.
    assert flow[True] == {"push": {"tags": ["[0-9]+.[0-9]+.[0-9]+"]}}
    release = flow["jobs"]["release"]
    assert release["needs"] == "build" and flow["jobs"]["build"]["needs"] == "ci"
    # Chi può scrivere nel repository non esegue il codice del pacchetto.
    download, create = release["steps"]
    assert download["uses"].partition("@")[0] == "actions/download-artifact"
    assert create["run"].startswith("gh release create ") and "--verify-tag" in create["run"]
    for flow_path in _FLOWS:
        assert not re.search(r"pypi-publish|twine upload|uv publish", flow_path.read_text(encoding="utf-8"))


def test_the_issue_forms_are_valid_and_ask_for_no_real_data() -> None:
    folder = _ROOT / ".github" / "ISSUE_TEMPLATE"
    forms = {path.name: _flow(path) for path in sorted(folder.glob("*.yml")) if path.name != "config.yml"}
    assert len(forms) == 4
    for form in forms.values():
        fields = [part for part in form["body"] if part["type"] != "markdown"]
        ids = [part["id"] for part in fields]
        assert len(ids) == len(set(ids)) and all(re.fullmatch(r"[a-z_]+", name) for name in ids)
        # Senza virgolette YAML legge «No» come un booleano, e GitHub rifiuta il modulo.
        options = [option for part in fields if part["type"] == "dropdown" for option in part["attributes"]["options"]]
        assert all(isinstance(option, str) for option in options)
    for name in ("bug.yml", "wrong_document.yml"):
        assert forms[name]["body"][-1]["attributes"]["options"][0]["required"] is True
    assert f"«{forms['wrong_document.yml']['name']}»" in (_ROOT / "SECURITY.md").read_text(encoding="utf-8")


def test_the_issue_chooser_says_how_to_report_a_flaw() -> None:
    chooser = _flow(_ROOT / ".github" / "ISSUE_TEMPLATE" / "config.yml")
    assert chooser["blank_issues_enabled"] is False
    links = [link["url"] for link in chooser["contact_links"]]
    # La segnalazione riservata di GitHub c'è solo nei repository pubblici.
    assert links[0].endswith("/blob/main/SECURITY.md")
    assert not any("/security/advisories/new" in path.read_text(encoding="utf-8")
                   for path in (*_ROOT.glob("*.md"), *(_ROOT / "docs").glob("*.md")) if path.name != "CHANGELOG.md")
    pages = [url.partition("/blob/main/")[2] for url in links if "/blob/main/" in url]
    assert pages and all((_ROOT / page).is_file() for page in pages)


def test_an_ignored_advisory_is_explained_in_the_security_page() -> None:
    flow = (_ROOT / ".github" / "workflows" / "audit.yml").read_text(encoding="utf-8")
    page = (_ROOT / "SECURITY.md").read_text(encoding="utf-8")
    ignored = re.findall(r"--ignore-vuln[ =](\S+)", flow)
    explained = re.findall(r"^\| \[((?:GHSA|CVE|PYSEC)-[\w-]+)\]", page, re.MULTILINE)
    assert sorted(ignored) == sorted(explained)


def test_the_python_versions_tested_are_the_ones_declared() -> None:
    tomllib = pytest.importorskip("tomllib")
    classifiers = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["classifiers"]
    declared = [entry.rpartition(" ")[2] for entry in classifiers if re.search(r":: 3\.\d+$", entry)]
    jobs = _flow(_ROOT / ".github" / "workflows" / "ci.yml")["jobs"]
    on_main, everywhere = (json.loads(found) for found in
                           re.findall(r"'(\[.*?\])'", jobs["test"]["strategy"]["matrix"]["python-version"]))
    assert everywhere == declared
    # Su main si risparmia sulle versioni, mai su quelle che usano i prodotti.
    assert set(on_main) < set(declared) and {"3.12", "3.14"} <= set(on_main)
    page = (_ROOT / "docs" / "STABILITY.md").read_text(encoding="utf-8")
    assert re.findall(r"^\| (3\.\d+) \|", page, re.MULTILINE) == declared


def test_the_age_of_the_data_is_read_from_the_sources(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    dates = _script("reference_dates")
    (tmp_path / "formats").mkdir()
    (tmp_path / "formats" / "rules.py").write_text(
        "from datetime import date\nRULES_VERIFIED_AS_OF = date(2020, 2, 3)\n", encoding="utf-8")
    assert dates.verified_dates(tmp_path) == {"formats.rules.RULES_VERIFIED_AS_OF": date(2020, 2, 3)}
    assert {"rates.RATES_VERIFIED_AS_OF", "countries.MANDATES_VERIFIED_AS_OF"} <= dates.verified_dates().keys()
    assert dates.main(["--max-age", "-1"]) == 1
    assert "da rileggere" in capsys.readouterr().out


def test_a_missing_late_payment_rate_is_announced_from_the_first_day() -> None:
    dates = _script("reference_dates")
    last = rates_known_until()
    assert "tasso BCE del semestre" not in dates.missing_rates(last)
    assert dates.missing_rates(last + timedelta(days=1))["tasso BCE del semestre"] == 1
    assert dates.missing_rates(date(2099, 7, 1)).keys() == {
        "tasso BCE del semestre", "saggio legale dell'anno"}

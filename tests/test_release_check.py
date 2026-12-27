"""I controlli prima di rilasciare (``scripts/release_check.py``)."""
from __future__ import annotations

import importlib.util
import io
import tarfile
import zipfile
from datetime import date
from pathlib import Path
from types import ModuleType

import pytest

_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def check() -> ModuleType:
    spec = importlib.util.spec_from_file_location("release_check", _ROOT / "scripts" / "release_check.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def project(tmp_path: Path) -> Path:
    package = tmp_path / "src" / "einvoice"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text('__version__ = "1.2.3"\n', encoding="utf-8")
    (package / "py.typed").touch()
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "einvoice"\nversion = "1.2.3"\n', encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n## [1.2.3] — 2027-01-10\n", encoding="utf-8")
    return tmp_path


def _archives(check: ModuleType, folder: Path, *, wheel: tuple[str, ...] = (), sources: tuple[str, ...] = (),
              without: str = "") -> Path:
    folder.mkdir()
    with zipfile.ZipFile(folder / "einvoice-1.2.3-py3-none-any.whl", "w") as archive:
        for name in ("einvoice/__init__.py", "einvoice/py.typed", "einvoice-1.2.3.dist-info/METADATA", *wheel):
            if name != without:
                archive.writestr(name, "")
    with tarfile.open(folder / "einvoice-1.2.3.tar.gz", "w:gz") as archive:
        for name in (*check._IN_THE_SOURCES, "src/einvoice/__init__.py", "src/einvoice/py.typed", *sources):
            if name != without:
                archive.addfile(tarfile.TarInfo(f"einvoice-1.2.3/{name}"), io.BytesIO())
    return folder


def test_this_repository_has_one_version_and_it_is_in_the_changelog(check: ModuleType) -> None:
    assert check.version_problems(_ROOT) == []
    assert check.changelog_problems(_ROOT) == []


def test_a_tag_of_another_version_stops(check: ModuleType, project: Path) -> None:
    assert check.version_problems(project, "1.2.3") == []
    assert "il tag è v1.2.3" in check.version_problems(project, "v1.2.3")[0]
    (project / "src" / "einvoice" / "__init__.py").write_text('__version__ = "1.2.2"\n', encoding="utf-8")
    assert "einvoice.__version__ 1.2.2" in check.version_problems(project)[0]


@pytest.mark.parametrize(("heading", "reason"), [
    ("## [1.2.2] — 2027-01-10", "la prima voce"),
    ("## [1.2.3]", "non ha il giorno"),
    ("## [1.2.3] — da rilasciare", "non ha il giorno"),
    ("## [1.2.3] — 2027-01-12", "data futura"),
])
def test_a_changelog_that_does_not_say_the_day_stops(
        check: ModuleType, project: Path, heading: str, reason: str) -> None:
    (project / "CHANGELOG.md").write_text(f"# Changelog\n\n{heading}\n", encoding="utf-8")
    assert reason in check.changelog_problems(project, date(2027, 1, 11))[0]


def test_a_package_that_could_reach_pypi_stops(check: ModuleType, project: Path) -> None:
    assert check.privacy_problems(_ROOT) == []
    assert "Private :: Do Not Upload" in check.privacy_problems(project)[0]
    with (project / "pyproject.toml").open("a", encoding="utf-8") as handle:
        handle.write('classifiers = ["Private :: Do Not Upload"]\n')
    assert check.privacy_problems(project) == []


def test_the_notes_are_the_entry_of_this_version(
        check: ModuleType, project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (project / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.2.3] — 2027-01-10\n\n### Nuovo\n\n- una cosa\n\n## [1.2.2] — 2027-01-02\n\n- prima\n",
        encoding="utf-8")
    assert check.notes(project) == "### Nuovo\n\n- una cosa"
    assert check.main(["--notes"]) == 0
    assert "### " in capsys.readouterr().out


def test_complete_archives_pass(check: ModuleType, project: Path, tmp_path: Path) -> None:
    assert check.dist_problems(project, _archives(check, tmp_path / "dist")) == []


@pytest.mark.parametrize(("change", "reason"), [
    ({"without": "einvoice/py.typed"}, ".whl: manca einvoice/py.typed"),
    ({"without": "src/einvoice/__init__.py"}, ".tar.gz: manca src/einvoice/__init__.py"),
    ({"without": "CHANGELOG.md"}, ".tar.gz: manca CHANGELOG.md"),
    ({"wheel": ("tests/test_x.py",)}, ".whl: di troppo tests/test_x.py"),
    ({"sources": ("tests/firma.p12",)}, ".tar.gz: contiene tests/firma.p12"),
    ({"sources": (".venv/bin/python",)}, ".tar.gz: contiene .venv/bin/python"),
    ({"wheel": ("einvoice/__pycache__/x.cpython-312.pyc",)}, ".whl: contiene einvoice/__pycache__"),
])
def test_an_archive_with_something_missing_or_extra_stops(
        check: ModuleType, project: Path, tmp_path: Path, change: dict, reason: str) -> None:
    problems = check.dist_problems(project, _archives(check, tmp_path / "dist", **change))
    assert len(problems) == 1 and reason in problems[0], problems


def test_an_empty_folder_stops(check: ModuleType, project: Path, tmp_path: Path) -> None:
    assert "servono un .whl e un .tar.gz" in check.dist_problems(project, tmp_path)[0]

"""Il pacchetto consegnato ai progetti che lo usano (``scripts/vendor.py``)."""
from __future__ import annotations

import importlib.util
import subprocess
import tomllib
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_TEMPLATE = (_ROOT / "tests" / "data" / "product.toml").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def vendor() -> ModuleType:
    spec = importlib.util.spec_from_file_location("vendor", _ROOT / "scripts" / "vendor.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def product(tmp_path: Path) -> Path:
    folder = tmp_path / "product"
    folder.mkdir()
    (folder / "pyproject.toml").write_text(_TEMPLATE, encoding="utf-8")
    return folder


def _wheel(folder: Path, version: str = "0.13.0", *, code: str = "x = 1", tool: str = "84") -> Path:
    folder.mkdir(exist_ok=True)
    path = folder / f"einvoice-{version}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("einvoice/__init__.py", code)
        archive.writestr(f"einvoice-{version}.dist-info/METADATA", f"Version: {version}")
        archive.writestr(f"einvoice-{version}.dist-info/WHEEL", f"Generator: setuptools ({tool})")
    return path


def _asked(product: Path) -> str:
    project = tomllib.loads((product / "pyproject.toml").read_text(encoding="utf-8"))
    return next(name for name in project["project"]["dependencies"] if name.startswith("einvoice"))


def _source(product: Path) -> dict[str, str]:
    return dict(tomllib.loads((product / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["uv"]["sources"])


def test_the_requirement_becomes_the_file_with_its_fingerprint(
        vendor: ModuleType, product: Path, tmp_path: Path) -> None:
    wheel = _wheel(tmp_path / "dist")
    changed = vendor.deliver(wheel, product)
    assert changed == [f"vendor/{wheel.name}", "pyproject.toml"]
    assert (product / "vendor" / wheel.name).read_bytes() == wheel.read_bytes()
    assert _asked(product) == f"einvoice[pdf] @ {{root:uri}}/vendor/{wheel.name}#sha256={vendor.digest(wheel)}"
    assert _source(product) == {"einvoice": {"path": f"vendor/{wheel.name}"}}
    assert vendor.problems(product, wheel) == []


def test_nothing_else_of_the_project_changes(vendor: ModuleType, product: Path, tmp_path: Path) -> None:
    vendor.deliver(_wheel(tmp_path / "dist"), product)
    after = (product / "pyproject.toml").read_text(encoding="utf-8").splitlines()
    before = _TEMPLATE.splitlines()
    assert [line for line in before if line not in after] == [
        '    "einvoice[pdf] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK.git@0.12.1",']
    assert after[:8] == before[:8]


@pytest.mark.parametrize("written", [
    '"einvoice @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK.git@0.13.0"', '"einvoice==0.13.0"',
    '"einvoice[pdf,signing] >= 0.12"', '"einvoice @ {root:uri}/vendor/einvoice-0.12.1-py3-none-any.whl"',
])
def test_the_requirement_is_recognised_however_it_is_written(
        vendor: ModuleType, product: Path, tmp_path: Path, written: str) -> None:
    text = _TEMPLATE.replace(
        '"einvoice[pdf] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK.git@0.12.1"', written)
    assert written in text
    (product / "pyproject.toml").write_text(text, encoding="utf-8")
    vendor.deliver(_wheel(tmp_path / "dist"), product)
    assert _asked(product).startswith(written.strip('"').partition(" ")[0].partition("=")[0] + " @ {root:uri}/vendor/")


def test_a_source_of_uv_is_moved_to_the_file(vendor: ModuleType, product: Path, tmp_path: Path) -> None:
    """Chi sviluppava sulla cartella dell'SDK non resta agganciato a quella."""
    wheel = _wheel(tmp_path / "dist")
    for sources in ('[tool.uv.sources]\neinvoice = { path = "../../sdk", editable = true }\n',
                    '[tool.uv.sources]\nother = { path = "../other" }\n'):
        (product / "pyproject.toml").write_text(f"{_TEMPLATE}\n{sources}", encoding="utf-8")
        vendor.deliver(wheel, product)
        assert _source(product)["einvoice"] == {"path": f"vendor/{wheel.name}"}
        assert vendor.problems(product, wheel) == []
    assert _source(product)["other"] == {"path": "../other"}


def test_a_new_version_replaces_the_old_file(vendor: ModuleType, product: Path, tmp_path: Path) -> None:
    vendor.deliver(_wheel(tmp_path / "old", "0.13.0"), product)
    (product / "vendor" / "README.md").write_text("del progetto", encoding="utf-8")
    new = _wheel(tmp_path / "new", "0.14.0")
    assert vendor.deliver(new, product) == [
        "vendor/einvoice-0.14.0-py3-none-any.whl", "tolto vendor/einvoice-0.13.0-py3-none-any.whl", "pyproject.toml"]
    assert sorted(path.name for path in (product / "vendor").iterdir()) == ["README.md", new.name]
    assert "0.14.0" in _asked(product) and "0.14.0" in _source(product)["einvoice"]["path"]


def test_the_same_content_is_not_delivered_twice(vendor: ModuleType, product: Path, tmp_path: Path) -> None:
    """Un altro setuptools cambia i byte del file e non il pacchetto."""
    first = _wheel(tmp_path / "first", tool="84")
    vendor.deliver(first, product)
    again = _wheel(tmp_path / "again", tool="85")
    assert vendor.digest(again) != vendor.digest(first)
    assert vendor.deliver(again, product) == []
    assert vendor.problems(product, again) == []
    changed = _wheel(tmp_path / "changed", code="x = 2")
    assert vendor.problems(product, changed) == ["diverso dai sorgenti di adesso: einvoice/__init__.py"]
    assert vendor.deliver(changed, product) == [f"vendor/{changed.name}", "pyproject.toml"]


def _delivered(vendor: ModuleType, product: Path, tmp_path: Path) -> Path:
    vendor.deliver(_wheel(tmp_path / "dist"), product)
    return product / "vendor" / "einvoice-0.13.0-py3-none-any.whl"


def test_the_check_says_what_does_not_match(vendor: ModuleType, product: Path, tmp_path: Path) -> None:
    assert vendor.problems(product)[0].startswith("il requisito non è un file consegnato: git+https://")
    file = _delivered(vendor, product, tmp_path)
    assert vendor.problems(product) == []

    (product / "uv.lock").write_text('hash = "sha256:0"', encoding="utf-8")
    assert vendor.problems(product) == ["uv.lock non ha questa impronta: uv lock"]
    (product / "uv.lock").write_text(f'hash = "sha256:{vendor.digest(file)}"', encoding="utf-8")
    assert vendor.problems(product) == []

    (file.parent / "einvoice-0.12.1-py3-none-any.whl").touch()
    assert vendor.problems(product) == ["di troppo vendor/einvoice-0.12.1-py3-none-any.whl"]
    (file.parent / "einvoice-0.12.1-py3-none-any.whl").unlink()

    text = (product / "pyproject.toml").read_text(encoding="utf-8")
    (product / "pyproject.toml").write_text(text.replace('path = "vendor/', 'path = "../'), encoding="utf-8")
    assert vendor.problems(product) == [f"[tool.uv.sources] non punta a vendor/{file.name}"]
    (product / "pyproject.toml").write_text(text, encoding="utf-8")

    file.write_bytes(file.read_bytes() + b" ")
    assert vendor.problems(product) == [f"vendor/{file.name} non ha l'impronta scritta nel requisito"]
    file.unlink()
    assert vendor.problems(product) == [f"manca vendor/{file.name}"]


def test_a_file_that_git_ignores_is_said(vendor: ModuleType, product: Path, tmp_path: Path) -> None:
    """Sulla macchina di chi consegna c'è, e in CI no."""
    try:
        subprocess.run(["git", "init", "-q", str(product)], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git non c'è")
    file = _delivered(vendor, product, tmp_path)
    assert vendor.problems(product) == []
    (product / ".gitignore").write_text("*.whl\n", encoding="utf-8")
    assert vendor.problems(product) == [
        f"git ignora vendor/{file.name}: una regola di .gitignore da togliere"]


@pytest.mark.parametrize(("change", "reason"), [
    (("hatchling.build", "setuptools.build_meta"), "lo capisce solo hatchling"),
    (("allow-direct-references = true", ""), "manca allow-direct-references"),
    (('"einvoice[pdf] @', '"another @'), "una volta sola"),
    (('    "tzdata', '    "einvoice==0.1", "tzdata'), "una volta sola"),
])
def test_a_project_that_cannot_take_the_file_is_refused(
        vendor: ModuleType, product: Path, tmp_path: Path, change: tuple[str, str], reason: str) -> None:
    text = _TEMPLATE.replace(*change)
    assert text != _TEMPLATE
    (product / "pyproject.toml").write_text(text, encoding="utf-8")
    with pytest.raises(vendor.Refused, match=reason):
        vendor.deliver(_wheel(tmp_path / "dist"), product)
    assert not (product / "vendor").exists()
    assert (product / "pyproject.toml").read_text(encoding="utf-8") == text
    with pytest.raises(vendor.Refused, match="non c'è un pyproject"):
        vendor.deliver(_wheel(tmp_path / "dist"), tmp_path)


def test_the_command_delivers_then_checks(
        vendor: ModuleType, product: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    wheel = str(_wheel(tmp_path / "dist"))
    (product / "uv.lock").touch()
    assert vendor.main(["--wheel", wheel, str(product)]) == 0
    said = capsys.readouterr().out
    assert "→ uv lock" in said and "--reinstall-package einvoice" in said
    assert vendor.main(["--check", "--wheel", wheel, str(product)]) == 1
    assert "✗ uv.lock non ha questa impronta" in capsys.readouterr().out
    (product / "uv.lock").unlink()
    assert vendor.main(["--check", "--wheel", wheel, str(product)]) == 0
    assert vendor.main(["--wheel", wheel, str(product)]) == 0
    assert "era già questa" in capsys.readouterr().out
    # Un progetto sbagliato non ferma gli altri, e l'esito lo dice.
    (tmp_path / "second").mkdir()
    (tmp_path / "second" / "pyproject.toml").write_text(_TEMPLATE, encoding="utf-8")
    assert vendor.main(["--wheel", wheel, str(tmp_path), str(tmp_path / "second")]) == 1
    assert vendor.problems(tmp_path / "second") == []


def test_the_build_reads_the_sources_and_leaves_them_clean(
        vendor: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Il giorno del rilascio fissa le date dei file: stessi sorgenti, stesso wheel."""
    seen = {}

    def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        source = Path(command[-1])
        seen["epoch"] = options["env"]["SOURCE_DATE_EPOCH"]  # type: ignore[index]
        seen["files"] = sorted(str(path.relative_to(source)) for path in source.rglob("*") if path.is_file())
        seen["modes"] = {oct(path.stat().st_mode & 0o777) for path in source.rglob("*") if path.is_file()}
        _wheel(tmp_path / "out")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(vendor.subprocess, "run", run)
    before = set(_ROOT.iterdir())
    assert vendor.build(_ROOT, tmp_path / "out").name == "einvoice-0.13.0-py3-none-any.whl"
    assert set(_ROOT.iterdir()) == before
    assert {"pyproject.toml", "README.md", "LICENSE", "src/einvoice/py.typed"} <= set(seen["files"])
    assert not [name for name in seen["files"] if name.endswith(".pyc") or "egg-info" in name]
    assert seen["modes"] == {"0o644"}
    assert int(seen["epoch"]) % 86400 == 0

    monkeypatch.setattr(vendor.subprocess, "run",
                        lambda command, **_: subprocess.CompletedProcess(command, 1, "", "manca setuptools"))
    with pytest.raises(vendor.Refused, match="manca setuptools"):
        vendor.build(_ROOT, tmp_path / "empty")

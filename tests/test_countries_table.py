"""``docs/COUNTRIES.md`` dice ciò che dicono i profili dei Paesi."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

from einvoice.countries import profile_for, supported_countries

_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("countries_table", _ROOT / "scripts" / "countries_table.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_page_is_current(tool: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    assert tool.main(["--check"]) == 0, capsys.readouterr().out


def test_every_country_has_its_row(tool: ModuleType) -> None:
    rows = tool.table().splitlines()[2:]
    assert [row.split("|")[1].strip() for row in rows] == supported_countries()


def test_a_row_says_format_rates_and_what_is_missing(tool: ModuleType) -> None:
    cells = dict(zip(tool.HEADER, tool.row(profile_for("HR")), strict=True))
    assert cells["B2B"] == "mandatory"
    assert cells["Aliquote"] == "25 / 13 / 5"
    assert cells["Coperto"].startswith("⚠️")
    assert dict(zip(tool.HEADER, tool.row(profile_for("US")), strict=True))["Aliquote"] == "—"


def test_a_stale_page_is_red_and_the_text_around_the_table_stays(
    tool: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = tmp_path / "COUNTRIES.md"
    page.write_text(f"prima\n{tool.BEGIN}\nvecchia\n{tool.END}\ndopo\n", encoding="utf-8")
    monkeypatch.setattr(tool, "PAGE", page)
    assert tool.main(["--check"]) == 1
    assert tool.main(["--write"]) == 0
    text = page.read_text(encoding="utf-8")
    assert text.startswith("prima\n") and text.endswith("\ndopo\n") and "vecchia" not in text
    assert tool.main(["--check"]) == 0

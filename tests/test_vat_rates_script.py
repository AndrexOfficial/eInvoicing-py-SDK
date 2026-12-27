"""Il confronto fra le aliquote del pacchetto e TEDB (``scripts/vat_rates.py``), senza rete."""
from __future__ import annotations

import importlib.util
import sys
import urllib.error
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import pytest

from einvoice.rates import COUNTRY_RATES

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "vat_rates.py"
_TYPES = "urn:ec.europa.eu:taxud:tedb:services:v1:IVatRetrievalService:types"


@pytest.fixture(scope="module")
def tool() -> Iterator[ModuleType]:
    spec = importlib.util.spec_from_file_location("vat_rates_script", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module        # le dataclass cercano qui il proprio modulo
    spec.loader.exec_module(module)
    yield module
    del sys.modules[spec.name]


def _row(state: str, rate: object, category: str = "", kind: str = "REDUCED_RATE", comment: str = "") -> str:
    listed = f"<category><identifier>{category}</identifier></category>" if category else ""
    return (f"<vatRateResults><memberState>{state}</memberState><type>REDUCED</type><rate><type>{kind}</type>"
            f"<value>{rate}</value></rate>{listed}<comment>{comment}</comment></vatRateResults>")


def _answer(tool: ModuleType, *more: str, without: tuple[str, Decimal] | None = None) -> bytes:
    """Una risposta che dà le aliquote del pacchetto, più le righe chieste."""
    rows = [_row(tool.TEDB_CODES.get(code, code), entry.rate) for code in tool.members()
            for entry in COUNTRY_RATES[code]
            if (code, entry.rate) not in tool.MISSING_IN_TEDB and (code, entry.rate) != without]
    return f'<answer xmlns="{_TYPES}">{"".join(rows)}{"".join(more)}</answer>'.encode()


def _run(tool: ModuleType, tmp_path: Path, data: bytes, *options: str) -> int:
    saved = tmp_path / "risposta.xml"
    saved.write_bytes(data)
    return int(tool.main(["--file", str(saved), *options]))


def test_the_same_rates_are_green(tool: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(tool, tmp_path, _answer(tool)) == 0
    assert "27 Paesi: stesse aliquote" in capsys.readouterr().out


def test_a_new_rate_and_a_dropped_one_are_red(
    tool: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _answer(tool, _row("FI", "12.0"), without=("FI", Decimal("13.5")))
    assert _run(tool, tmp_path, data) == 1
    said = capsys.readouterr().err.splitlines()
    assert said == ["FI: TEDB ha il 12%, il pacchetto no", "FI: il pacchetto ha il 13,5%, TEDB no"]


def test_a_silent_country_is_red(tool: ModuleType) -> None:
    answer = tool.read_answer(_answer(tool))
    del answer["SI"]
    assert tool.different_rates(answer) == ["SI: TEDB non ha risposto"]


@pytest.mark.parametrize("row", [
    _row("PT", "22.0", "REGION", comment="Madeira Autonomous Region"),
    _row("ES", "7.0", kind="DEFAULT", comment="VAT - Canary Islands - None"),
    _row("DE", "3.0", "FOODSTUFFS", kind="NOT_APPLICABLE"),
    _row("DE", "0.0", "SOLAR_PANELS"),
])
def test_what_is_not_a_national_rate_is_ignored(tool: ModuleType, row: str) -> None:
    assert tool.different_rates(tool.read_answer(_answer(tool, row))) == []


def test_greece_is_asked_with_its_vat_code(tool: ModuleType) -> None:
    body = tool.request_body(date(2026, 12, 26)).decode()
    assert "isoCode>EL<" in body and "isoCode>GR<" not in body
    assert "isoCode>CH<" not in body and "isoCode>GB<" not in body
    assert "situationOn>2026-12-26<" in body
    assert "GR" in tool.read_answer(_answer(tool))


def test_categories_are_listed_but_not_red(
    tool: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _answer(tool, _row("IT", "22.0", "LOAN_LIBRARIES"), _row("FR", "10.0", "SUPPLY_WATER"),
                   _row("DE", "7.0", "LOAN_LIBRARIES"))
    assert _run(tool, tmp_path, data, "--categories") == 0
    said = capsys.readouterr().out
    assert "IT books: pacchetto 4, TEDB 22\n" in said
    assert "FR water: pacchetto 5,5, TEDB 10  (già letta: " in said
    assert "DE" not in said


def test_without_a_network_it_says_so(tool: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    def unreachable(*_: object, **__: object) -> None:
        raise urllib.error.URLError("nessuna rete")

    monkeypatch.setattr(tool.urllib.request, "urlopen", unreachable)
    with pytest.raises(SystemExit, match=r"TEDB non risponde: .*nessuna rete"):
        tool.main([])


def test_the_exceptions_still_exist_in_the_package(tool: ModuleType) -> None:
    """Un'eccezione che il pacchetto non ha più coprirebbe un errore nuovo."""
    from einvoice.rates import categories_for

    assert [key for key in tool.SETTLED if key[1] not in categories_for(key[0])] == []
    assert [key for key in tool.MISSING_IN_TEDB if key[1] not in {entry.rate for entry in COUNTRY_RATES[key[0]]}] == []

"""Le tabelle di ``docs/PROVIDERS.md`` dicono ciò che dicono le schede."""
from __future__ import annotations

import dataclasses
import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from einvoice import transport_for_provider
from einvoice.transport.presets import model
from einvoice.transport.providers import PROVIDER_PRESETS, ProviderPreset

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _ROOT / "scripts" / "providers_table.py"


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("providers_table", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_provider_has_its_row(tool: ModuleType) -> None:
    text = tool.tables()
    assert [key for key in PROVIDER_PRESETS if f"`{key}` |" not in text] == []
    assert f"Sono **{len(PROVIDER_PRESETS)}**" in text


def test_the_summary_adds_up(tool: ModuleType) -> None:
    summary = "\n".join(tool._summary(list(PROVIDER_PRESETS.values())))
    for title in ("Da qui", "Ambiente di prova del fornitore"):
        rows = summary.partition(f"| {title} | Quanti |")[2].partition("\n\n")[0]
        assert sum(map(int, re.findall(r"\| (\d+) \|$", rows, re.MULTILINE))) == len(PROVIDER_PRESETS)


@pytest.mark.parametrize(("page", "quote"), [
    ("README.md", r'providers marked "[^"]+" \(\*([^*]+)\*\)'),
    ("README.it.md", r"fornitori segnati «([^»]+)»"),
])
def test_the_readmes_use_the_words_of_the_page(tool: ModuleType, page: str, quote: str) -> None:
    readme = " ".join((_SCRIPT.parent.parent / page).read_text(encoding="utf-8").split())
    quoted = re.findall(quote, readme)
    assert quoted and [word for word in quoted if f"| **{word}** |" not in tool.tables()] == []


def _preset(**changes: Any) -> ProviderPreset:
    base = ProviderPreset(key="nuovo", name="Nuovo", countries=("IT",), transport="hub", base_url="https://x.example")
    return dataclasses.replace(base, **changes)


@pytest.mark.parametrize(("changes", "words"), [
    ({}, "da completare con il contratto"),
    ({"base_url": None}, "da completare con il contratto e l'indirizzo"),
    ({"endpoints_verified": True}, "**pronto**"),
    ({"endpoints_verified": True, "missing_adapter": "l'invio è in due passi"}, "non ancora: l'invio è in due passi"),
    ({"incompatible_national_format": "cXML"}, "non ancora: accetta solo cXML"),
    ({"transport": "pec"}, "trasporto dedicato"),
    ({"transport": "file", "manual_delivery": "portal"}, "il file si consegna a mano"),
])
def test_what_is_missing_is_said(tool: ModuleType, changes: dict[str, Any], words: str) -> None:
    assert tool.integration(_preset(**changes)) == words


def test_only_the_part_between_the_marks_is_rewritten(tool: ModuleType) -> None:
    page = tool.page(f"prima\n{tool.BEGIN}\nvecchio\n{tool.END}\ndopo\n")
    assert page.startswith("prima\n") and page.endswith("\ndopo\n")
    assert "vecchio" not in page and "`aruba`" in page
    with pytest.raises(SystemExit, match="segni"):
        tool.page("una pagina senza segni")


def test_every_word_of_the_presets_has_its_translation(tool: ModuleType) -> None:
    assert tool._SANDBOX.keys() == set(model.SANDBOX_STATUSES)
    assert tool._ACCESS.keys() == model.SANDBOX_ACCESS.keys()
    assert tool._KINDS.keys() == model.PROVIDER_KINDS.keys()
    assert tool._NOTIFICATIONS.keys() == set(model.NOTIFICATION_MODES)
    assert tool._PERIODS.keys() == set(model.RATE_PERIODS)


def test_the_page_is_current(tool: ModuleType) -> None:
    text = tool.PAGE.read_text(encoding="utf-8")
    assert tool.page(text) == text, "python scripts/providers_table.py --write"


def _asked_in_extra() -> list[tuple[str, str]]:
    """(fornitore, opzione) per ogni riga della tabella «Che cosa alcuni chiedono in più»."""
    page = (_ROOT / "docs" / "PROVIDERS.md").read_text(encoding="utf-8")
    section = page.split("### Che cosa alcuni chiedono in più")[1].split("\n### ")[0]
    rows = [line.split("|") for line in section.splitlines() if line.startswith("| `")]
    return [(key, option) for row in rows for key in re.findall(r"`(\w+)`", row[1]) for option in re.findall(r"`(\w+)`", row[2])]


@pytest.mark.parametrize(("provider", "option"), _asked_in_extra(), ids=str)
def test_the_options_of_the_page_are_read_by_the_transport(provider: str, option: str) -> None:
    """Un nome sbagliato in quella tabella non darebbe un errore: l'opzione resterebbe ignorata."""
    pytest.importorskip("httpx")
    transport = type(transport_for_provider(provider, environment="simulator"))
    modules = {module for one in transport.__mro__ for module in _reached(one.__module__)}
    assert any(f'"{option}"' in Path(str(sys.modules[module].__file__)).read_text(encoding="utf-8") for module in modules)


def _reached(name: str) -> set[str]:
    """Il modulo di una classe e quelli del pacchetto che importa: le opzioni si leggono anche lì."""
    if not name.startswith("einvoice.transport"):
        return set()
    beside = {found.__module__ for found in vars(sys.modules[name]).values() if hasattr(found, "__module__")}
    return {name} | {other for other in beside if str(other).startswith("einvoice.transport")}

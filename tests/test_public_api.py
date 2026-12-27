"""L'API pubblica: la fotografia, il confronto fra due fotografie, le docstring.

Un cambiamento voluto si registra con ``python scripts/public_api.py --write``
(vedi ``docs/STABILITY.md``).
"""
from __future__ import annotations

import enum
import importlib.util
import inspect
from pathlib import Path
from types import ModuleType

import pytest

import einvoice

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "public_api.py"


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("public_api", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_BEFORE = """\
[einvoice.sales]
def total(lines: list[Line], *, rounding: str = 'up') -> Decimal
class Line(Priced)
  field text: str
  field price: Decimal = Decimal('0')
  def discounted(self, percent: Decimal) -> Line
class Priced
  def gross(self) -> Decimal
class Kind(str, Enum)
  SALE = 'sale'
[einvoice.trial] sperimentale
def anything(x: int) -> int
"""


@pytest.mark.parametrize(("old", "new", "reason"), [
    ("def total(lines: list[Line], *, rounding: str = 'up') -> Decimal\n", "",
     "einvoice.sales.total: tolto"),
    ("*, rounding: str = 'up'", "*, precision: int = 2", "argomenti tolti: rounding"),
    ("def total(lines: list[Line], *,", "def total(currency: str, lines: list[Line], *,",
     "argomenti posizionali diversi"),
    ("rounding: str = 'up'", "rounding: str", "argomenti diventati obbligatori: rounding"),
    ("rounding: str = 'up'", "rounding: str = 'up', currency: str", "obbligatori: currency"),
    ("  field price: Decimal = Decimal('0')\n", "", "campo tolto: price"),
    ("  field price", "  field code: str = ''\n  field price", "campi in un altro ordine"),
    ("  def discounted(self, percent: Decimal) -> Line\n", "", "einvoice.sales.Line.discounted: tolto"),
    ("discounted(self, percent: Decimal)", "discounted(self)", "einvoice.sales.Line.discounted: argomenti"),
    ("  SALE = 'sale'\n", "", "einvoice.sales.Kind.SALE: tolto"),
])
def test_what_breaks_a_caller_is_named(tool: ModuleType, old: str, new: str, reason: str) -> None:
    after = _BEFORE.replace(old, new)
    assert after != _BEFORE
    problems = tool.breaking(_BEFORE, after)
    assert len(problems) == 1 and reason in problems[0], problems


@pytest.mark.parametrize(("old", "new"), [
    ("rounding: str = 'up'", "rounding: str = 'up', currency: str = 'EUR'"),
    ("def total(lines: list[Line],", "def total(lines: list[Line], currency: str = 'EUR',"),
    ("*, rounding: str = 'up'", "rounding: str = 'up'"),
    ("Decimal('0')\n", "Decimal('0')\n  field code: str = ''\n"),
    ("  SALE = 'sale'\n", "  SALE = 'sale'\n  GIFT = 'gift'\n"),
    # Il metodo sale nella base pubblica: chi lo chiama non se ne accorge.
    ("  def discounted(self, percent: Decimal) -> Line\nclass Priced\n",
     "class Priced\n  def discounted(self, percent: Decimal) -> Line\n"),
    ("def anything(x: int) -> int\n", ""),
])
def test_what_does_not_break_a_caller_is_let_through(tool: ModuleType, old: str, new: str) -> None:
    after = _BEFORE.replace(old, new)
    assert after != _BEFORE
    assert tool.breaking(_BEFORE, after) == []


def test_every_module_is_either_public_or_declared_internal(tool: ModuleType) -> None:
    modules = tool.public_modules()
    assert {"einvoice", "einvoice.models", "einvoice.transport.base", "einvoice.simulator"} <= set(modules)
    assert not [name for name in modules if "._" in name or name.startswith("einvoice.simulator.")]


def _documented(value: object) -> bool:
    doc = value.__doc__ or ""
    generated = doc.startswith(f"{getattr(value, '__name__', '')}(") or (
        isinstance(value, enum.EnumMeta) and doc == enum.Enum.__doc__)
    return bool(doc.strip()) and not generated


def test_every_exported_name_says_what_it_is() -> None:
    silent = [name for name in einvoice.__all__
              if (inspect.isclass(value := getattr(einvoice, name)) or inspect.isfunction(value))
              and not _documented(value)]
    assert silent == []


def test_the_snapshot_is_current(tool: ModuleType) -> None:
    assert tool.SNAPSHOT.read_text(encoding="utf-8") == tool.snapshot(), (
        "l'API pubblica è cambiata: se è voluto, python scripts/public_api.py --write")

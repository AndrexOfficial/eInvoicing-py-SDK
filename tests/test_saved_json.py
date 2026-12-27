"""Un documento salvato da una versione precedente si rilegge uguale.

``tests/data/saved_json_<versione>.json`` è scritto da quella versione e non si
rigenera: è ciò che gli utenti hanno nei loro database.
"""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from einvoice import (
    deposit_from_dict,
    deposit_to_dict,
    document_from_dict,
    document_to_dict,
    receipt_from_dict,
    receipt_to_dict,
    voucher_from_dict,
    voucher_to_dict,
)

_FILES = sorted((Path(__file__).parent / "data").glob("saved_json_*.json"))
_SAVED = {path.stem.removeprefix("saved_json_"): json.loads(path.read_text(encoding="utf-8"))
          for path in _FILES}


def _lost(before: Any, after: Any, where: str = "") -> list[str]:
    """Ciò che ``before`` diceva e ``after`` non dice più. Un campo nuovo va bene."""
    if isinstance(before, dict) and isinstance(after, dict):
        return [problem for key, value in before.items()
                for problem in _lost(value, after.get(key), f"{where}.{key}")]
    if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        return [problem for index, (old, new) in enumerate(zip(before, after, strict=True))
                for problem in _lost(old, new, f"{where}[{index}]")]
    return [] if before == after else [f"{where}: {before!r} → {after!r}"]


@pytest.mark.parametrize("version", _SAVED)
def test_every_saved_document_comes_back_whole(version: str) -> None:
    saved = _SAVED[version]
    assert saved["written_by"] == version
    for name, data in saved["documents"].items():
        assert _lost(data, document_to_dict(document_from_dict(data)), name) == []
    assert _lost(saved["receipt"], receipt_to_dict(receipt_from_dict(saved["receipt"])), "receipt") == []
    assert _lost(saved["voucher"], voucher_to_dict(voucher_from_dict(saved["voucher"])), "voucher") == []
    for data in saved["deposits"]:
        assert _lost(data, deposit_to_dict(deposit_from_dict(data)), data["number"]) == []


@pytest.mark.parametrize("version", _SAVED)
def test_every_saved_document_has_the_same_totals(version: str) -> None:
    saved = _SAVED[version]
    for name, expected in saved["totals"].items():
        document: Any = document_from_dict(saved["documents"][name])
        assert [document.taxable_total(), document.tax_total(), document.total_document()] == [
            Decimal(value) for value in expected], name
    invoice: Any = document_from_dict(saved["documents"]["invoice"])
    assert invoice.total_payable() == Decimal(saved["payable"])
    assert receipt_from_dict(saved["receipt"]).total() == Decimal(saved["receipt_total"])


def test_a_field_written_by_a_newer_version_is_left_out() -> None:
    data = {**_SAVED["0.12.1"]["documents"]["invoice"], "field_of_tomorrow": {"x": 1}}
    again = document_to_dict(document_from_dict(data))
    assert "field_of_tomorrow" not in again
    assert _lost(_SAVED["0.12.1"]["documents"]["invoice"], again) == []

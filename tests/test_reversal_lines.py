"""Una riga di storno in UBL e in CII.

Nel modello lo storno ha il prezzo negativo. La EN 16931 non lo ammette («The Item net price (BT-146) shall NOT
be negative», BR-27, fra le regole che fermano una fattura): il segno va sulla quantità.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

import pytest

from einvoice import Address, Invoice, LineItem, Party, get_renderer
from einvoice.parsing import parse_invoice

_PRICES = {"ubl": r"<cbc:PriceAmount[^>]*>([^<]*)<",
           "cii": r"<ram:NetPriceProductTradePrice>\s*<ram:ChargeAmount>([^<]*)<"}


def _invoice(*lines: LineItem) -> Invoice:
    seller = Party("Weber GmbH", Address("Hauptstrasse 1", "10115", "Berlin", country="DE"), "DE136695976", "DE")
    buyer = Party("Dupont SARL", Address("1 rue de la Paix", "75002", "Paris", country="FR"), "FR83404833048", "FR")
    return Invoice("2026-7", date(2026, 12, 14), seller, buyer, list(lines))


@pytest.mark.parametrize("name", ["ubl", "cii"])
def test_a_reversal_has_its_sign_on_the_quantity(name):
    invoice = _invoice(LineItem("Tastiera", "3", "19.90", "19"), LineItem("Tastiera resa", "1", "-19.90", "19"))
    content = get_renderer(name).render(invoice).content
    assert re.findall(_PRICES[name], content.decode()) == ["19.90", "19.90"]
    read = parse_invoice(content)
    assert [(line.quantity, line.total) for line in read.lines] == [
        (Decimal(3), Decimal("59.70")), (Decimal(-1), Decimal("-19.90"))]
    assert read.total_document() == invoice.total_document()


@pytest.mark.parametrize("name", ["ubl", "cii"])
def test_a_reversal_already_written_on_the_quantity_stays(name):
    invoice = _invoice(LineItem("Tastiera", "3", "19.90", "19"), LineItem("Tastiera resa", "-1", "19.90", "19"))
    read = parse_invoice(get_renderer(name).render(invoice).content)
    assert [(line.quantity, line.unit_price) for line in read.lines] == [
        (Decimal(3), Decimal("19.90")), (Decimal(-1), Decimal("19.90"))]

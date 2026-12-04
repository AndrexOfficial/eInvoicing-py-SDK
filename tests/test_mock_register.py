"""Il registratore di cassa simulato: numera, rifiuta, chiude, si guasta."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from einvoice import (
    LineItem,
    ProviderError,
    ReceiptKind,
    ReceiptPayment,
    ValidationError,
    check_receipt,
    receipt_lines,
)
from einvoice.mock import REGISTER_FAULTS, MockRegister

DAY = date(2026, 12, 1)


def _register(country: str = "IT") -> MockRegister:
    return MockRegister(country=country, merchant="Trattoria Da Mario", today=DAY)


def _lines() -> list[LineItem]:
    return [LineItem.from_gross("Pizza margherita", 2, "9.00", 10),
            LineItem.from_gross("Birra media", 1, "6.00", 22)]


def test_documents_are_numbered_like_a_real_device():
    rt = _register()
    first = rt.sale(_lines(), payments=[ReceiptPayment("card", "24.00")])
    second = rt.sale(_lines(), payments=[ReceiptPayment("cash", "30.00")])
    assert (first.number, second.number) == ("0001-0001", "0001-0002")
    assert first.fiscal and first.rt_serial.startswith("MOCK")
    assert first.date == DAY and first.total() == Decimal("24.00")
    assert check_receipt(first) == []
    assert "MOCK96SRT000001" in "\n".join(receipt_lines(first))
    rt.close_day()
    assert rt.sale(_lines()).number == "0002-0001"       # la chiusura fa ripartire


def test_returns_and_voids_follow_the_rules_of_the_device():
    rt = _register()
    sale = rt.sale(_lines(), payments=[ReceiptPayment("card", "24.00")])
    back = rt.return_goods(sale, lines={0: 1})
    assert back.kind is ReceiptKind.RETURN and back.number == "0001-0002"
    assert back.refers_to.number == sale.number and back.total() == Decimal("9.00")
    # Il dispositivo ricorda cosa è già tornato.
    with pytest.raises(ValidationError, match="fuori da"):
        rt.return_goods(sale.number, lines={0: 2})
    rt.return_goods(sale.number, lines={0: 1})
    # Un documento con un reso non si annulla più.
    with pytest.raises(ValidationError, match="ha già un reso"):
        rt.void(sale)

    other = rt.sale(_lines())
    void = rt.void(other)
    assert void.kind is ReceiptKind.VOID and void.total() == other.total()
    with pytest.raises(ValidationError, match="ha già un reso o un annullo"):
        rt.void(other)
    with pytest.raises(ValidationError, match="non è fra quelli"):
        rt.return_goods("9999-0001")
    with pytest.raises(ValidationError, match="senza righe"):
        rt.sale([])


def test_the_daily_closure_transmits_what_the_documents_say():
    rt = _register()
    sale = rt.sale(_lines(), payments=[ReceiptPayment("card", "24.00")])
    rt.sale(_lines(), payments=[ReceiptPayment("cash", "30.00")])
    rt.return_goods(sale, lines={1: 1}, payments=[ReceiptPayment("card", "6.00")])
    closure = rt.close_day()
    assert closure.number == 1 and closure.documents == 3 and closure.day == DAY
    assert closure.transmitted and closure.confirmation.startswith("MOCK-")
    assert closure.takings.total == Decimal("42.00")
    assert closure.takings.payments == {"card": Decimal("18.00"), "cash": Decimal("24.00")}
    assert closure.to_dict()["takings"]["total"] == "42.00"
    # Una giornata senza documenti si chiude a zero.
    empty = rt.close_day()
    assert empty.number == 2 and empty.documents == 0
    assert empty.takings.total == Decimal("0.00")
    assert rt.open_documents() == []


@pytest.mark.parametrize("fault", ["paper_out", "offline", "out_of_service"])
def test_a_broken_device_issues_nothing_until_it_is_repaired(fault):
    rt = _register()
    rt.fail(fault)
    with pytest.raises(ProviderError, match=REGISTER_FAULTS[fault]):
        rt.sale(_lines())
    assert rt.documents == []
    rt.fail(None)
    assert rt.sale(_lines()).number == "0001-0001"       # nessun numero bruciato


def test_a_failed_transmission_still_closes_the_day_and_says_so():
    rt = _register()
    rt.sale(_lines(), payments=[ReceiptPayment("cash", "24.00")])
    rt.fail("transmission_failed")
    closure = rt.close_day()
    assert not closure.transmitted and closure.confirmation is None
    assert closure.takings.total == Decimal("24.00")
    assert closure.message == REGISTER_FAULTS["transmission_failed"]
    with pytest.raises(ValidationError, match="Guasto sconosciuto"):
        rt.fail("meteorite")


def test_the_device_follows_the_regime_of_its_country():
    croatia = _register("HR")                 # ogni scontrino confermato in tempo reale
    sale = croatia.sale(_lines())
    assert croatia.confirmations[sale.number].startswith("MOCK-")
    assert sale.fiscal and sale.country == "HR"

    italy = _register("IT")                   # chiusura giornaliera, nessuna conferma per documento
    assert italy.confirmations == {} and italy.sale(_lines()).fiscal
    assert italy.close_day().transmitted

    germany = _register("DE")                 # TSE: firma, nessuna trasmissione
    germany.sale(_lines())
    closure = germany.close_day()
    assert not closure.transmitted and "non prevede" in closure.message

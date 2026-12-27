"""Reso, annullo e contanti: i soldi che tornano sono quelli incassati.

Un annullo restituiva la banconota invece del prezzo, tre resi di un pezzo per
volta perdevano un centesimo, e un prezzo diverso di un'inezia non faceva
riconoscere la merce già tornata.
"""
from __future__ import annotations

import copy
from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from einvoice import (
    CommercialDocument,
    LineItem,
    ReceiptPayment,
    ValidationError,
    check_receipt,
    daily_takings,
    percent_discounts,
    plan_refund,
    receipt_from_dict,
    receipt_to_dict,
    returned_quantities,
)
from einvoice.pos import cash_limit

D = Decimal
DAY = date(2026, 12, 23)
CENT = D("0.01")


def _net(gross: str, rate: str = "22") -> Decimal:
    return D(gross) / (1 + D(rate) / 100)


def _sale(*lines: LineItem, payments: tuple[ReceiptPayment, ...] = (), **changes) -> CommercialDocument:
    fields: dict = {"number": "0001-0007", "date": DAY, "lines": list(lines), "payments": list(payments)}
    return CommercialDocument(**{**fields, **changes})


def _priced(gross: str, *payments: tuple[str, str], **changes) -> CommercialDocument:
    return _sale(LineItem("Batteria", D(1), _net(gross), D(22)),
                 payments=tuple(ReceiptPayment(*p) for p in payments), **changes)


def _codes(doc: CommercialDocument) -> list[str]:
    return [a.code for a in check_receipt(doc)]


def _tenders(doc: CommercialDocument) -> list[tuple[str, Decimal]]:
    return [(p.method.value, p.amount) for p in doc.payments]


# ── annullo ────────────────────────────────────────────────────────────────


def test_a_void_gives_back_the_price_and_not_the_banknote():
    """122,00 pagati con 150,00: annullata la vendita, nel cassetto mancavano 28 euro."""
    sale = _priced("122.00", ("cash", "150"))
    void = sale.void_document(number="0001-0008", date=DAY)
    assert _tenders(void) == [("cash", D("122.00"))]
    day = daily_takings([sale, void])
    assert (day.cash, day.collected, day.total) == (0, 0, 0)
    assert "receipt_refund_exceeds_total" not in _codes(void)


@pytest.mark.parametrize("paid, back", [
    ([("card", "50"), ("cash", "100")], [("card", "50"), ("cash", "72.00")]),
    ([("cash", "100"), ("cash", "50")], [("cash", "100"), ("cash", "22.00")]),
    ([("card", "122"), ("cash", "20")], [("card", "122")]),      # il contante era tutto resto
    ([("cash", "20"), ("card", "130")], [("card", "122.00")]),   # più resto che contanti
    ([("card", "122")], [("card", "122")]),
    ([("cash", "60")], [("cash", "60")]),                        # incassato meno del totale
    ([], []),
])
def test_the_change_comes_out_of_the_cash_first(paid, back):
    sale = _priced("122.00", *paid)
    void = sale.void_document(number="0001-0008", date=DAY)
    assert _tenders(void) == [(method, D(amount)) for method, amount in back]
    assert daily_takings([sale, void]).collected == 0
    assert _tenders(sale) == [(method, D(amount)) for method, amount in paid], "la vendita non cambia"


def test_every_tender_of_the_day_is_back_to_zero():
    sale = _priced("122.00", ("cash", "100"), ("card", "50"))
    day = daily_takings([sale, sale.void_document(number="0001-0008", date=DAY)])
    assert day.payments == {"cash": D(0), "card": D(0)}
    assert [(rate.taxable, rate.tax) for rate in day.vat] == [(0, 0)]


def test_a_tranche_of_zero_and_a_negative_one_stay_where_they_are():
    """Chi registra il resto come contante negativo ha già i conti giusti."""
    sale = _priced("122.00", ("cash", "150"), ("cash", "-28"), ("card", "0"))
    assert _tenders(sale.void_document(number="A", date=DAY)) == [
        ("cash", D("150")), ("cash", D("-28")), ("card", D("0"))]


def test_a_voided_refund_plan_follows_the_same_rule():
    plan = plan_refund(_priced("122.00", ("cash", "150")), number="0001-0008", date=DAY, void=True)
    assert _tenders(plan.document) == [("cash", D("122.00"))] and plan.amount == D("122.00")


def test_payments_given_by_the_caller_are_left_alone():
    void = _priced("122.00", ("cash", "150")).void_document(
        number="0001-0008", date=DAY, payments=[ReceiptPayment("card", "122")])
    assert _tenders(void) == [("card", D("122"))]


# ── resi al centesimo ──────────────────────────────────────────────────────


def _return_all(sale: CommercialDocument, pieces: list[Decimal]) -> list[CommercialDocument]:
    done: list[CommercialDocument] = []
    for n, quantity in enumerate(pieces):
        done.append(sale.return_document(number=f"R{n}", date=DAY, lines={0: quantity},
                                         already_returned=done))
    return done


@pytest.mark.parametrize("gross, pieces", [
    ("81.10", 3), ("0.01", 3), ("0.05", 7), ("10.00", 7), ("1.99", 2), ("99.99", 13), ("0.50", 100)])
def test_a_line_returned_piece_by_piece_comes_back_whole(gross, pieces):
    """81,10 reso in tre volte faceva 81,09: il cliente ci rimetteva un centesimo."""
    sale = _sale(LineItem("Candela", D(pieces), _net(gross) / pieces, D(22)))
    back = _return_all(sale, [D(1)] * pieces)
    assert sum(doc.total() for doc in back) == sale.total() == D(gross)
    assert all(abs(doc.total() - D(gross) / pieces) <= 2 * CENT and doc.total() >= 0 for doc in back)
    assert returned_quantities(sale, back) == [D(pieces)]
    assert daily_takings([sale, *back]).total == 0
    with pytest.raises(ValidationError, match="non resta niente"):
        sale.return_document(number="R", date=DAY, already_returned=back)


def test_a_return_that_was_already_right_does_not_change():
    sale = _sale(LineItem("Candela", D(3), _net("81.10") / 3, D(22)))
    first = sale.return_document(number="R1", date=DAY, lines={0: 1})
    assert first.total() == D("27.03") and first.lines[0].unit_price == sale.lines[0].unit_price
    rest = sale.return_document(number="R2", date=DAY, already_returned=[first])
    assert rest.total() == D("54.07") and rest.lines[0].unit_price == sale.lines[0].unit_price


def test_the_last_piece_makes_up_for_the_cent_even_after_reading_it_back():
    """I resi di ieri tornano dal database: il conto riparte da ciò che dicono."""
    sale = _sale(LineItem.from_gross("Candela", 3, "27.0333", 22))
    back = _return_all(sale, [D(1), D(1)])
    stored = [receipt_from_dict(receipt_to_dict(doc)) for doc in back]
    last = sale.return_document(number="R3", date=DAY, already_returned=stored)
    assert [doc.total() for doc in (*back, last)] == [D("27.03"), D("27.03"), D("27.04")]
    assert returned_quantities(sale, [*stored, last]) == [D(3)]


def test_a_discounted_line_comes_back_with_its_discount():
    line = LineItem("Filtro", D(3), D(100), D(22), discounts=percent_discounts("100", 3, 10))
    sale = _sale(line)
    assert sale.line_gross(line) == D("329.40")
    assert _sale(LineItem("Filtro", D(1), D(100), D(22),
                          discounts=percent_discounts("100", 1, 10))).total() == D("109.80")
    assert sum(doc.total() for doc in _return_all(sale, [D(1)] * 3)) == D("329.40")
    odd = _sale(LineItem("Olio", D(3), D(10), D(22), discounts=percent_discounts("10", 3, 33)))
    assert sum(doc.total() for doc in _return_all(odd, [D(1)] * 3)) == odd.total()


def test_returns_that_gave_back_too_much_never_make_a_negative_document():
    """Cinque centesimi in sette pezzi, resi con la regola di prima: un centesimo
    per volta fa sette. L'ultimo pezzo vale zero, non meno due."""
    sale = _sale(LineItem("Rondella", D(7), _net("0.05") / 7, D(22)))
    back = [_sale(LineItem("Rondella", D(1), _net("0.01"), D(22)), kind="return", number=f"R{n}")
            for n in range(6)]
    last = sale.return_document(number="R7", date=DAY, already_returned=back)
    assert last.total() == 0 and last.lines[0].quantity == 1


def test_a_line_that_lowers_the_total_comes_back_too():
    """L'acconto già versato è una riga negativa: resa intera, vale quanto valeva."""
    sale = _sale(LineItem("Cerchi", D(1), _net("500"), D(22)),
                 LineItem("Acconto versato", D(1), -_net("99.99"), D(22)))
    back = sale.return_document(number="R", date=DAY)
    assert back.total() == sale.total() == D("400.01")


@settings(max_examples=250, deadline=None)
@given(st.data())
def test_any_way_of_returning_a_line_adds_up(data):
    quantity = data.draw(st.sampled_from([D(1), D(2), D(3), D(7), D(12), D("0.350"), D("2.5"), D(48)]))
    unit = data.draw(st.decimals("0.0001", "900", places=data.draw(st.integers(2, 6))))
    rate = data.draw(st.sampled_from([D(4), D(5), D(10), D(22)]))
    discounts = data.draw(st.sampled_from([(), (10,), (33,), (50, 10)]))
    line = LineItem("Merce", quantity, unit, rate, discounts=percent_discounts(unit, quantity, *discounts))
    sale, back, left = _sale(line), [], quantity
    while left > 0:
        part = min(left, data.draw(st.sampled_from([quantity, quantity / 2, D(1), D("0.1")])))
        doc = sale.return_document(number=f"R{len(back)}", date=DAY, lines={0: part}, already_returned=back)
        back.append(doc)
        left -= part
        assert returned_quantities(sale, back) == [quantity - left]
        assert abs(sum(d.total() for d in back) - sale.total() * (quantity - left) / quantity) <= 2 * CENT
    assert sum(d.total() for d in back) == sale.total()


# ── riconoscere ciò che è già tornato ──────────────────────────────────────


@pytest.mark.parametrize("price", ["79.99999", "80.00001", "80", "80.008"])
def test_a_price_off_by_a_hair_is_the_same_article(price):
    """79,99999 contro 80: la quantità resa risultava zero, e lo stesso pezzo
    si poteva rendere due volte."""
    sale = _sale(LineItem("Olio", D(2), D(80), D(22)))
    back = sale.return_document(number="R1", date=DAY, lines={0: 1})
    back.lines[0].unit_price = D(price)
    assert returned_quantities(sale, [back]) == [D(1)]
    with pytest.raises(ValidationError, match="fuori da"):
        sale.return_document(number="R2", date=DAY, lines={0: 2}, already_returned=[back])


def test_another_price_is_another_article():
    sale = _sale(LineItem("Maglia", D(1), D(20), D(22)), LineItem("Maglia", D(1), D(15), D(22)))
    for index, price in enumerate(["20", "15"]):
        back = _sale(LineItem("Maglia", D(1), D(price), D(22)), kind="return")
        assert returned_quantities(sale, [back]) == [D(index == 0), D(index == 1)]
    stranger = _sale(LineItem("Maglia", D(1), D(17), D(22)), kind="return")
    assert returned_quantities(sale, [stranger]) == [D(0), D(0)]


def test_two_prices_a_cent_apart_go_to_their_own_line():
    sale = _sale(LineItem("Vite", D(5), D("1.00"), D(22)), LineItem("Vite", D(5), D("1.005"), D(22)))
    back = _sale(LineItem("Vite", D(2), D("1.005"), D(22)), kind="return")
    assert returned_quantities(sale, [back]) == [D(0), D(2)]
    more = _sale(LineItem("Vite", D(7), D("1.005"), D(22)), kind="return")
    assert returned_quantities(sale, [more]) == [D(2), D(5)]


def test_the_history_is_not_changed_by_counting_it():
    sale = _sale(LineItem("Candela", D(3), _net("81.10") / 3, D(22)))
    back = _return_all(sale, [D(1), D(1)])
    before = copy.deepcopy((sale, back))
    returned_quantities(sale, back)
    sale.return_document(number="R", date=DAY, already_returned=back)
    assert (sale, back) == before


# ── contanti ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("gross, payments, flagged", [
    ("6100", [("cash", "6100")], True),
    ("5000", [("cash", "5000")], True),            # «pari o superiore»
    ("4999.99", [("cash", "4999.99")], False),
    ("4990", [("cash", "5000")], False),           # dieci euro sono tornati al cliente
    ("6100", [("cash", "4000"), ("card", "2100")], False),
    ("6100", [("cash", "3000"), ("cash", "3100")], True),
    ("6100", [("card", "6100")], False),
])
def test_cash_from_five_thousand_euro_up_is_reported(gross, payments, flagged):
    """Vietato fra soggetti diversi (art. 49 D.Lgs. 231/2007), e nessuno lo diceva."""
    sale = _priced(gross, *payments)
    assert ("receipt_cash_limit" in _codes(sale)) is flagged
    # Anche i soldi che tornano al cliente passano di mano.
    assert ("receipt_cash_limit" in _codes(sale.void_document(number="A", date=DAY))) is flagged


def test_the_limit_is_the_italian_one_of_that_day():
    assert "receipt_cash_limit" not in _codes(_priced("6100", ("cash", "6100"), country="DE"))
    assert [cash_limit(d) for d in (date(2026, 12, 26), date(2023, 1, 1), date(2022, 12, 31),
                                    date(2020, 6, 30), date(2015, 12, 31))] == [
        D(5000), D(5000), D(2000), D(3000), None]
    assert "receipt_cash_limit" in _codes(_priced("2000", ("cash", "2000"), date=date(2022, 12, 31)))
    message = next(a.message for a in check_receipt(_priced("6100", ("cash", "6100")))
                   if a.code == "receipt_cash_limit")
    assert "5000" in message and "231/2007" in message

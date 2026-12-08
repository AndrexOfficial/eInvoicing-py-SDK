"""Il conto diviso: ogni parte è uno scontrino che quadra, e le parti ridanno il conto.

Alla romana, per importi, per piatti (anche mezza pizza), o un po' e un po'.
Ogni prova chiude su una somma al centesimo, aliquota per aliquota, e sul
posto dichiarato dei centesimi di resto.
"""
from __future__ import annotations

import random
from datetime import date
from decimal import Decimal

import pytest

from einvoice import (
    CommercialDocument,
    LineItem,
    PosPaymentMethod,
    ReceiptPayment,
    SplitPart,
    ValidationError,
    daily_takings,
    split_bill,
)

DAY = date(2026, 12, 1)


def _bill(**overrides) -> CommercialDocument:
    fields = {"number": "T7", "date": DAY, "merchant": "Trattoria", "lines": [
        LineItem.from_gross("Pizza", 3, "9.99", 10),
        LineItem.from_gross("Vino", 1, "25.00", 22),
        LineItem.from_gross("Acqua", 2, "2.50", 10)]}
    fields.update(overrides)
    return CommercialDocument(**fields)


def _adds_up(bill: CommercialDocument, split) -> None:
    back: dict = {}
    for share in split.shares:
        for key, gross in share.gross_by_rate().items():
            back[key] = back.get(key, Decimal("0")) + gross
        # Ogni parte quadra con il suo scorporo.
        assert sum((s.taxable + s.tax for s in share.vat_summary()), Decimal("0")) == share.total()
    assert back == bill.gross_by_rate()
    assert split.total == bill.total()


@pytest.mark.parametrize("remainder", ["first", "last"])
def test_alla_romana_the_cent_goes_where_it_is_declared(remainder):
    bill = CommercialDocument(number="T8", date=DAY, lines=[LineItem.from_gross("Menu", 1, "100", 10)])
    split = split_bill(bill, 3, remainder=remainder)
    totals = [s.total() for s in split.shares]
    expected = ([Decimal("33.34"), Decimal("33.33"), Decimal("33.33")] if remainder == "first"
                else [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")])
    assert totals == expected
    assert split.remainder_share == (1 if remainder == "first" else 3)
    _adds_up(bill, split)


def test_each_share_pays_its_part_of_every_rate():
    bill = _bill()
    split = split_bill(bill, 3)
    _adds_up(bill, split)
    for share in split.shares:
        assert set(share.gross_by_rate()) == set(bill.gross_by_rate())


def test_by_dishes_with_half_a_pizza():
    bill = _bill()
    split = split_bill(bill, [SplitPart(items={0: 1, 1: 1}), SplitPart(items={0: "1.5"}),
                              SplitPart(items={0: "0.5", 2: 2})])
    _adds_up(bill, split)
    assert [s.total() for s in split.shares] == [Decimal("34.99"), Decimal("14.99"), Decimal("9.99")]
    assert split.shares[0].lines[0].description == "Pizza"


def test_amounts_and_the_rest_shared_equally():
    bill = _bill()
    split = split_bill(bill, [SplitPart(amount="20"), SplitPart(items={1: 1}), SplitPart(), SplitPart()])
    _adds_up(bill, split)
    totals = [s.total() for s in split.shares]
    assert totals[0] == Decimal("20.00") and totals[1] == Decimal("25.00")
    assert totals[2] + totals[3] == bill.total() - Decimal("45.00")
    # Chi ha preso il vino non paga il vino degli altri; l'importo è solo al 10%.
    assert set(split.shares[0].gross_by_rate()) == {(Decimal("10"), None)}


def test_what_nobody_pays_or_what_was_not_ordered_is_refused():
    bill = _bill()
    with pytest.raises(ValidationError, match="nessuna parte paga"):
        split_bill(bill, [SplitPart(items={0: 3})])
    with pytest.raises(ValidationError, match="assegnate"):
        split_bill(bill, [SplitPart(items={0: 2}), SplitPart(items={0: 2})])
    with pytest.raises(ValidationError, match="restano"):
        split_bill(bill, [SplitPart(amount="100"), SplitPart()])
    with pytest.raises(ValidationError, match="non esiste"):
        split_bill(bill, [SplitPart(items={9: 1}), SplitPart()])
    with pytest.raises(ValidationError, match="reso"):
        split_bill(bill.void_document(number="T9", date=DAY), 2)
    with pytest.raises(ValidationError, match="almeno una"):
        split_bill(bill, 0)


@pytest.mark.parametrize("seed", range(40))
def test_any_split_adds_up_to_the_cent(seed):
    rng = random.Random(seed)
    bill = _bill(lines=[LineItem.from_gross(f"Voce {i}", rng.randint(1, 4),
                                            Decimal(rng.randint(50, 4999)) / 100,
                                            rng.choice([4, 10, 22]))
                        for i in range(rng.randint(1, 5))])
    parts = []
    for _ in range(rng.randint(1, 5)):
        kind = rng.random()
        if kind < 0.3 and bill.lines:
            index = rng.randrange(len(bill.lines))
            parts.append(SplitPart(items={index: Decimal("0.5")}, share_rest=rng.random() < 0.5))
        elif kind < 0.5:
            parts.append(SplitPart(amount=Decimal(rng.randint(1, 500)) / 100))
        else:
            parts.append(SplitPart())
    parts.append(SplitPart())
    try:
        split = split_bill(bill, parts, remainder=rng.choice(["first", "last"]))
    except ValidationError as exc:
        assert "assegnate" in str(exc) or "restano" in str(exc), exc
        return
    _adds_up(bill, split)


def test_one_receipt_per_share_and_the_day_adds_up():
    bill = _bill()
    split = split_bill(bill, 2)
    receipts = [share.to_receipt(number=f"0001-000{i}", date=DAY, template=bill,
                                 payments=[ReceiptPayment("card", share.total())],
                                 tips=[ReceiptPayment("card", "1.00")])
                for i, share in enumerate(split.shares, start=1)]
    assert all(r.merchant == "Trattoria" for r in receipts)
    day = daily_takings(receipts)
    assert day.total == bill.total()
    assert day.tips_total == Decimal("2.00")
    assert day.payments["card"] == bill.total() + Decimal("2.00")
    # Lo scarto fra gli scorpori è dichiarato, non nascosto.
    assert day.tax - bill.tax_total() == sum(split.tax_drift.values(), Decimal("0"))


def test_or_one_receipt_with_one_tranche_per_share():
    bill = _bill()
    split = split_bill(bill, 2)
    tranches = split.payments(["card", "cash"])
    assert [t.method for t in tranches] == [PosPaymentMethod.CARD, PosPaymentMethod.CASH]
    assert sum(t.amount for t in tranches) == bill.total()
    with pytest.raises(ValidationError, match="mezzi di pagamento"):
        split.payments(["card"])

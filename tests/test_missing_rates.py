"""Quando il tasso del semestre non è ancora uscito.

Il Ministero dell'economia pubblica il tasso di riferimento a semestre iniziato:
il 16 gennaio nel 2024, il 17 marzo nel 2025, il 20 gennaio nel 2026. In quei
giorni chi sollecita un cliente deve poter andare avanti in un modo dichiarato:
passare il valore uscito in Gazzetta, oppure fermare il conto all'ultimo giorno
noto e saperlo dal risultato.

Le prove usano il 2099, che nessuna tabella avrà mai, e tolgono dalla tabella un
semestre quando servono valori veri: così non scadono a gennaio.
"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal as D

import pytest

from einvoice import (
    Collection,
    InterestBasis,
    Invoice,
    LineItem,
    Party,
    PaymentMeans,
    ValidationError,
    invoice_balance,
    late_interest,
    late_interest_note,
)
from einvoice.models import Payment
from einvoice.payments import (
    ECB_REFERENCE_RATES,
    LEGAL_INTEREST_RATES,
    late_payment_rate,
    rates_known_until,
)

DUE = date(2026, 6, 20)
UNTIL = date(2026, 7, 10)
#: 21-30 giugno: 1000 × 10,15% × 10/365; 1-10 luglio: 1000 × 10,40% × 10/365.
JUNE, JULY = D("2.78"), D("2.85")


@pytest.fixture()
def second_half_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """La tabella com'era a inizio luglio 2026: il secondo semestre non è uscito."""
    for key in [k for k in ECB_REFERENCE_RATES if k >= (2026, 2)]:
        monkeypatch.delitem(ECB_REFERENCE_RATES, key)


@pytest.fixture()
def next_year_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    for year in [y for y in LEGAL_INTEREST_RATES if y >= 2027]:
        monkeypatch.delitem(LEGAL_INTEREST_RATES, year)


# ── l'errore dice che cosa manca e che cosa si può fare ────────────────────


@pytest.mark.usefixtures("second_half_unknown")
def test_the_error_names_what_is_missing_and_the_ways_forward():
    with pytest.raises(ValidationError) as caught:
        late_interest(1000, DUE, UNTIL)
    message = str(caught.value)
    assert "2° semestre 2026 non in tabella" in message
    assert "Gazzetta Ufficiale" in message
    assert 'published_rates={"ecb:2026-2": …}' in message
    assert "rate=" in message
    assert "stop_at_last_rate=True" in message and "30/06/2026" in message


@pytest.mark.usefixtures("next_year_unknown")
def test_the_error_on_the_legal_rate_does_the_same():
    with pytest.raises(ValidationError) as caught:
        late_interest(1000, date(2026, 12, 21), date(2027, 1, 10), basis=InterestBasis.LEGAL)
    message = str(caught.value)
    assert "Saggio degli interessi legali del 2027 non in tabella" in message
    assert 'published_rates={"legal:2027": …}' in message and "31/12/2026" in message


def test_before_the_first_year_of_the_table_stopping_is_not_offered():
    """Un ritardo del 2023 ha un tasso, uscito da anni: fermarsi darebbe zero."""
    for stop in (False, True):
        with pytest.raises(ValidationError) as caught:
            late_interest(1000, date(2023, 3, 1), date(2024, 3, 1), stop_at_last_rate=stop)
        message = str(caught.value)
        assert 'published_rates={"ecb:2023-1": …}' in message
        assert "stop_at_last_rate" not in message


# ── passare il tasso uscito ────────────────────────────────────────────────


@pytest.mark.usefixtures("second_half_unknown")
def test_a_published_rate_is_the_reference_one_and_applies_to_its_semester_only():
    interest = late_interest(1000, DUE, UNTIL, published_rates={"ecb:2026-2": "2.40"})
    assert [(p.rate, p.days, p.amount) for p in interest.periods] == [
        (D("10.15"), 10, JUNE), (D("10.40"), 10, JULY)]
    assert interest.basis is InterestBasis.COMMERCIAL
    assert interest.missing_from is None


@pytest.mark.usefixtures("next_year_unknown")
def test_a_published_legal_rate_has_no_spread():
    interest = late_interest(1000, date(2026, 12, 21), date(2027, 1, 10),
                             basis=InterestBasis.LEGAL, published_rates={"legal:2027": "3.40"})
    assert [(p.rate, p.amount) for p in interest.periods] == [
        (D("1.60"), D("0.44")), (D("3.40"), D("0.93"))]


def test_the_two_kinds_of_rate_stay_apart():
    """Il tasso BCE non serve a un privato, e il messaggio dice quale manca."""
    published = {"ecb:2099-1": "2"}
    assert late_payment_rate(date(2099, 3, 1), published_rates=published) == D("10")
    with pytest.raises(ValidationError, match="legal:2099"):
        late_payment_rate(date(2099, 3, 1), InterestBasis.LEGAL, published_rates=published)


def test_a_value_different_from_the_gazette_is_refused():
    """Un refuso lasciato in configurazione non deve vincere sulla tabella."""
    assert late_payment_rate(date(2026, 3, 1), published_rates={"ecb:2026-1": "2.150"}) == D("10.15")
    with pytest.raises(ValidationError, match=r"ecb:2026-1.*2\.51.*2\.15.*26A00172"):
        late_payment_rate(date(2026, 3, 1), published_rates={"ecb:2026-1": "2.51"})


@pytest.mark.parametrize("key", ["2099-1", "ecb:2099", "ecb:2099-3", "ecb:2099-01", "legal:2099-1",
                                 "bce:2099-1", "ecb:99-1", "", "ecb:２０９９-1"])
def test_a_key_that_means_nothing_is_not_ignored(key: str):
    with pytest.raises(ValidationError, match=r"ecb:AAAA-S.*legal:AAAA"):
        late_payment_rate(date(2026, 3, 1), published_rates={key: "2"})


@pytest.mark.parametrize("value", ["", "due", "-1", "NaN", "Infinity", "120", None])
def test_a_rate_that_is_not_a_percentage_is_refused(value: object):
    with pytest.raises(ValidationError, match="ecb:2099-1"):
        late_payment_rate(date(2099, 3, 1), published_rates={"ecb:2099-1": value})  # type: ignore[dict-item]


def test_the_eight_points_are_not_added_twice():
    """Molti siti pubblicano la mora già maggiorata. Il tasso BCE non ha mai superato
    il 4,75% (6 ottobre 2000): un 10,90 qui chiederebbe al cliente il 18,90."""
    with pytest.raises(ValidationError, match=r"già maggiorato degli 8 punti.*rate="):
        late_interest(1000, DUE, UNTIL, published_rates={"ecb:2099-1": "10.90"})
    assert late_payment_rate(date(2099, 1, 1), published_rates={"ecb:2099-1": "2.90"}) == D("10.90")


# ── fermarsi all'ultimo giorno noto ────────────────────────────────────────


@pytest.mark.usefixtures("second_half_unknown")
def test_stopping_says_from_which_day_nothing_was_computed():
    interest = late_interest(1000, DUE, UNTIL, stop_at_last_rate=True)
    assert interest.total == JUNE
    assert interest.end == date(2026, 6, 30)
    assert interest.missing_from == date(2026, 7, 1)
    assert interest.to_dict()["missing_from"] == "2026-07-01"
    json.dumps(interest.to_dict())


@pytest.mark.usefixtures("second_half_unknown")
def test_what_was_left_out_can_be_asked_for_later_and_the_sum_is_the_same():
    """Dopo l'uscita del tasso, il resto parte dal giorno in cui ci si era fermati."""
    first = late_interest(1000, DUE, UNTIL, stop_at_last_rate=True)
    assert first.end is not None
    rest = late_interest(1000, first.end, UNTIL, published_rates={"ecb:2026-2": "2.40"})
    assert (first + rest).total == JUNE + JULY
    assert rest.start == first.missing_from


@pytest.mark.usefixtures("second_half_unknown")
def test_a_delay_all_in_the_unknown_semester_gives_zero_and_says_so():
    interest = late_interest(1000, date(2026, 7, 5), UNTIL, stop_at_last_rate=True)
    assert interest.periods == () and interest.total == D("0.00")
    assert interest.missing_from == date(2026, 7, 6)


@pytest.mark.usefixtures("second_half_unknown")
def test_a_capital_paid_before_the_unknown_semester_leaves_nothing_missing():
    interest = late_interest(1000, DUE, UNTIL, payments=[(date(2026, 6, 25), 1000)],
                             stop_at_last_rate=True)
    assert interest.total == D("1.39")             # 1000 × 10,15% × 5/365
    assert interest.missing_from is None


def test_when_every_rate_is_known_stopping_changes_nothing():
    plain = late_interest(1000, DUE, UNTIL)
    assert late_interest(1000, DUE, UNTIL, stop_at_last_rate=True) == plain
    assert plain.missing_from is None and plain.to_dict()["missing_from"] is None


def test_an_agreed_rate_needs_no_table():
    interest = late_interest(1000, date(2098, 12, 1), date(2099, 1, 10), rate=5,
                             stop_at_last_rate=True)
    assert interest.missing_from is None and interest.end == date(2099, 1, 10)


# ── la posizione di una fattura ────────────────────────────────────────────


def _invoice() -> Invoice:
    seller = Party(name="Officina Prova Srl", vat_number="01234567897", country_code="IT")
    buyer = Party(name="Cliente Prova Srl", vat_number="09876543217", country_code="IT")
    doc = Invoice(number="7/2026", date=date(2026, 5, 20), seller=seller, buyer=buyer,
                  lines=[LineItem("Lavori", D("1"), D("1000"), D("0"), nature="N2.2")])
    doc.payments = [
        Payment(means=PaymentMeans.BANK_TRANSFER, amount=D("400"), due_date=DUE),
        Payment(means=PaymentMeans.BANK_TRANSFER, amount=D("600"), due_date=date(2026, 7, 5))]
    return doc


@pytest.mark.usefixtures("second_half_unknown")
def test_the_balance_passes_both_ways_forward():
    balance = invoice_balance(_invoice(), [Collection(date(2026, 6, 28), D("100"))], as_of=UNTIL)
    with pytest.raises(ValidationError, match="2° semestre 2026"):
        balance.late_interest()
    stopped = balance.late_interest(stop_at_last_rate=True)
    assert stopped.end == date(2026, 6, 30)
    # Due rate si fermano in giorni diversi: vale il primo.
    assert stopped.missing_from == date(2026, 7, 1)
    whole = balance.late_interest(published_rates={"ecb:2026-2": "2.40"})
    assert whole.end == UNTIL and whole.missing_from is None and whole.total > stopped.total


@pytest.mark.usefixtures("second_half_unknown")
def test_the_note_charges_only_the_days_it_names():
    balance = invoice_balance(_invoice(), as_of=UNTIL)
    stopped = balance.late_interest(stop_at_last_rate=True)
    note = late_interest_note(_invoice(), stopped, number="ND-1", date=UNTIL)
    assert "dal 21/06/2026 al 30/06/2026" in note.lines[0].description
    assert note.lines[0].unit_price == stopped.total


# ── fino a che giorno la tabella basta ─────────────────────────────────────


@pytest.mark.usefixtures("second_half_unknown", "next_year_unknown")
def test_the_last_day_a_rate_is_known():
    assert rates_known_until() == date(2026, 6, 30)
    assert rates_known_until(InterestBasis.LEGAL) == date(2026, 12, 31)
    assert rates_known_until(published_rates={"ecb:2026-2": "2.40"}) == date(2026, 12, 31)
    # Un semestre staccato non chiude il buco che c'è prima.
    assert rates_known_until(published_rates={"ecb:2027-1": "2.40"}) == date(2026, 6, 30)


def test_the_last_known_day_is_the_one_the_calculation_stops_at():
    for basis in InterestBasis:
        last = rates_known_until(basis)
        interest = late_interest(1000, date(2026, 11, 1), date(2099, 1, 1), basis=basis,
                                 stop_at_last_rate=True)
        assert interest.end == last
        assert interest.missing_from is not None and (interest.missing_from - last).days == 1

"""Ogni operazione, su ogni marca, fino a ciò che resta scritto nel registratore."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from register_tools import MAKERS, NOW, TODAY, Counter, dinner, issued, one_line, till

from einvoice.registers import (
    Maker,
    Operation,
    OperationKind,
    OriginalReceipt,
    Paper,
    Problem,
    RegisterDepartment,
    RegisterSale,
    RegisterSettings,
    SaleLine,
    SimulatedRegister,
    Tender,
    supported,
)
from einvoice.registers._simulated_till import Refusal

each_maker = pytest.mark.parametrize("maker", MAKERS, ids=lambda one: one.value)


def _last(counter: Counter):
    return counter.register.till.journal[-1]


# ── vendere ────────────────────────────────────────────────────────────


@each_maker
def test_a_sale_reaches_the_journal_as_it_was_asked(maker):
    counter, sale = till(maker), dinner(header=["Tavolo 12"], footer=["Grazie e a presto"])
    outcome = counter.run(Operation.sell(sale))
    assert outcome.done and not outcome.warnings and outcome.problem is None and not outcome.message()
    assert outcome.document.reference == "0001-0001"
    assert outcome.document.serial == counter.register.till.serial
    slip = _last(counter)
    assert slip.total == 2440 == int(sale.total * 100)
    assert slip.by_vat() == {"10": 240, "22": 1700, "N4": 500}
    assert [(cents, cash) for _, cents, cash in slip.payments] == [(1000, False), (1440, True)]
    printed = "\n".join(counter.register.till.printed)
    assert "Tavolo 12" in printed or maker is Maker.EPSON       # Epson la stampa prima del documento
    assert "Grazie e a presto" in printed


@each_maker
def test_a_discount_on_the_total_is_split_over_the_rates(maker):
    counter = till(maker)
    sale = dinner(discount="4.40", discount_label="Fedeltà", tenders=[Tender("card", "20.00")])
    assert counter.run(Operation.sell(sale)).done
    slip = _last(counter)
    assert slip.total == 2000
    by_vat = slip.by_vat()
    assert by_vat["22"] < 1700 and by_vat["10"] < 240 and by_vat["N4"] < 500


@each_maker
def test_quantities_never_change_the_total(maker):
    """Tre etti a 19,90 al chilo: il conto non torna al centesimo, e il totale resta il nostro."""
    counter = till(maker)
    weighed = SaleLine.of("Prosciutto", "19.90", "0.333", vat_rate=10)
    assert weighed.pieces() is None
    sale = RegisterSale(lines=[weighed, SaleLine.of("Pane", "0.35", 7, vat_rate=4)],
                        tenders=[Tender("card", weighed.amount + Decimal("2.45"))])
    assert counter.run(Operation.sell(sale)).done
    slip = _last(counter)
    assert slip.total == int(sale.total * 100)
    text = "\n".join([*counter.register.till.printed, *slip.notes])
    assert "0,333 x 19,90" in text or "0.333 x 19.90" in text


@each_maker
def test_exact_cash_leaves_the_rounding_to_the_register(maker):
    """10,03 in contanti diventano 10,05 sull'apparecchio: con l'importo esatto mancherebbero due centesimi."""
    counter = till(maker)
    for price, paid in (("10.03", 1005), ("10.02", 1000), ("10.00", 1000), ("0.98", 100)):
        outcome = counter.run(Operation.sell(one_line(price, "cash")))
        assert outcome.done and not outcome.warnings, (price, outcome)
        cents = sum(cents for _, cents, _ in _last(counter).payments)
        assert cents == paid, price


@each_maker
def test_change_is_given_only_on_cash(maker):
    counter = till(maker)
    assert counter.run(Operation.sell(one_line("7.50", "cash", ))).done
    sale = RegisterSale(lines=[SaleLine.of("Cena", "7.50", vat_rate=10)], tenders=[Tender("cash", "50.00")])
    assert sale.change == Decimal("42.50")
    assert counter.run(Operation.sell(sale)).done
    assert counter.register.till.cash == 1500


@each_maker
def test_meal_vouchers_go_one_by_one(maker):
    counter = till(maker)
    sale = RegisterSale(lines=[SaleLine.of("Pranzo", "20.00", vat_rate=10)],
                        tenders=[Tender("meal_voucher", "16.00", count=2), Tender("cash", "4.00")])
    assert counter.run(Operation.sell(sale)).done
    payments = _last(counter).payments
    assert sum(cents for _, cents, cash in payments if not cash) == 1600
    uneven = RegisterSale(lines=[SaleLine.of("Pranzo", "10.01", vat_rate=10)],
                          tenders=[Tender("meal_voucher", "10.01", count=3)])
    assert counter.run(Operation.sell(uneven)).done
    assert [cents for _, cents, _ in _last(counter).payments] == [333, 333, 335]


@each_maker
@pytest.mark.parametrize(("method", "cash"), [
    ("card", False), ("bank_transfer", False), ("direct_debit", False), ("pagopa", False),
    ("cheque", True), ("bankers_draft", True), ("not_collected", False),
    ("not_collected_services", False), ("not_collected_invoiced", False),
    ("discount_at_payment", False), ("multi_purpose_voucher", False)])
def test_every_payment_has_its_row(maker, method, cash):
    counter = till(maker)
    outcome = counter.run(Operation.sell(one_line("12.00", method)))
    assert outcome.done, outcome
    assert _last(counter).payments[0][1:] == (1200, cash)


@each_maker
@pytest.mark.parametrize("method", ["gift", "single_purpose_voucher", "advance_paid", "other"])
def test_a_payment_without_a_row_stops_before_the_register(maker, method):
    """Meglio fermarsi che scegliere una riga a caso: l'importo finirebbe nei corrispettivi sbagliati."""
    counter = till(maker)
    outcome = counter.run(Operation.sell(one_line("12.00", method)))
    assert outcome.repeatable and outcome.problem is Problem.PAYMENT_NOT_MAPPED and outcome.detail == method
    assert not counter.requests


def test_custom_row_zero_would_cancel_the_receipt():
    """Nella tabella di Custom le righe partono da uno, e un pagamento «0» annulla lo scontrino."""
    counter = till(Maker.CUSTOM)
    settings = replace(counter.register.settings, payments={"card": "0"})
    outcome = counter.run(Operation.sell(one_line("12.00", "card")), settings)
    assert outcome.repeatable and outcome.problem is Problem.PAYMENT_NOT_MAPPED and not counter.requests


@each_maker
def test_the_customers_code_goes_on_the_document(maker):
    counter = till(maker)
    assert counter.run(Operation.sell(one_line(lottery_code="abcd1234"))).done
    assert _last(counter).lottery == "ABCD1234"
    for code in ("RSSMRA80A01H501U", "01234567897"):
        assert counter.run(Operation.sell(one_line(customer_tax_id=code))).done
        assert _last(counter).tax_id == code
    for wrong, problem in (({"lottery_code": "ABC"}, Problem.LOTTERY_REFUSED),
                           ({"customer_tax_id": "RSSMRA80A01H501X"}, Problem.TAX_ID_REFUSED)):
        counter.requests.clear()
        outcome = counter.run(Operation.sell(one_line(**wrong)))
        assert outcome.problem is problem and not counter.requests


@each_maker
def test_the_department_is_the_one_of_the_rate(maker):
    counter = till(maker)
    settings = RegisterSettings(maker, departments=[
        RegisterDepartment(3, rate=Decimal(4)), RegisterDepartment(1, rate=Decimal(22), closes_receipt=True),
        RegisterDepartment(2, rate=Decimal(10))])
    for rate, fine in ((4, True), (10, True), (22, False), (5, False)):
        sale = RegisterSale(lines=[SaleLine.of("Articolo", "3.00", vat_rate=rate)], tenders=[Tender("card", "3.00")])
        outcome = counter.run(Operation.sell(sale), settings)
        assert outcome.done is fine, (rate, outcome)
        if not fine:
            assert outcome.problem is Problem.DEPARTMENT_MISSING and outcome.detail == f"IVA {rate}%"


@each_maker
def test_without_vat_the_nature_decides(maker):
    """Esente e fuori campo sono due reparti: lo scambio cambierebbe la natura sul documento."""
    counter = till(maker)
    for nature, printed in (("N4", "N4"), ("N2.2", "N2"), ("N3.1", "N3")):
        sale = RegisterSale(lines=[SaleLine.of("Articolo", "3.00", vat_rate=0, nature=nature)],
                            tenders=[Tender("card", "3.00")])
        assert counter.run(Operation.sell(sale)).done
        assert _last(counter).by_vat() == {printed: 300}
    unknown = RegisterSale(lines=[SaleLine.of("Articolo", "3.00", vat_rate=0)], tenders=[Tender("card", "3.00")])
    assert counter.run(Operation.sell(unknown)).problem is Problem.DEPARTMENT_MISSING
    unnamed = RegisterSale(lines=[SaleLine.of("Articolo", "3.00")], tenders=[Tender("card", "3.00")])
    assert counter.run(Operation.sell(unnamed)).problem is Problem.DEPARTMENT_MISSING
    chosen = RegisterSale(lines=[SaleLine.of("Articolo", "3.00", department=2)], tenders=[Tender("card", "3.00")])
    assert counter.run(Operation.sell(chosen)).done and _last(counter).by_vat() == {"10": 300}


@each_maker
def test_descriptions_arrive_printable(maker):
    """Emoji, virgolette, parentesi e «TOTALE»: sull'apparecchio arriva un testo che sa stampare."""
    counter = till(maker)
    for text in ("Città & «dolci» 🍰 (nuovo)/2 " + "x" * 60, "Totale parziale", "🍕", '<b>"Pane"</b>', "è" * 80):
        sale = RegisterSale(lines=[SaleLine.of(text, "3.00", vat_rate=10)], tenders=[Tender("card", "3.00")],
                            header=[text], footer=[text])
        outcome = counter.run(Operation.sell(sale))
        assert outcome.done, (text, outcome)
        assert _last(counter).lines[0][0].strip()


@each_maker
def test_a_long_receipt_is_complete(maker):
    """Centocinquanta righe: RCH le vuole in più richieste, e in mezzo non si deve perdere niente."""
    lines = [SaleLine.of(f"Articolo numero {n} con un nome lungo", "1.10", 2, vat_rate=22) for n in range(150)]
    sale = RegisterSale(lines=lines, tenders=[Tender("card", "330.00")])
    counter = till(maker)
    outcome = counter.run(Operation.sell(sale))
    assert outcome.done and _last(counter).total == 33000 and len(_last(counter).lines) == 150
    sent = [request for request in counter.requests if request.step == "sale"]
    assert len(sent) == (1 if maker is not Maker.RCH else len(sent)) and (maker is not Maker.RCH or len(sent) > 1)


# ── annullare e rendere ────────────────────────────────────────────────


@each_maker
def test_a_void_undoes_the_whole_receipt_once(maker):
    counter = till(maker)
    original = issued(counter.run(Operation.sell(dinner())))
    outcome = counter.run(Operation.void(original, dinner()))
    assert outcome.done and outcome.document.number == 2
    slip = _last(counter)
    assert slip.kind == "void" and slip.total == 2440 and slip.reference[:2] == (1, 1)
    again = counter.run(Operation.void(original, dinner()))
    assert again.repeatable and again.problem in (Problem.ALREADY_VOIDED, Problem.REFERENCE_REFUSED)
    assert counter.register.till.voids == 2440


@each_maker
def test_a_refund_gives_back_no_more_than_was_sold(maker):
    counter = till(maker)
    original = issued(counter.run(Operation.sell(dinner())))
    coffee = RegisterSale(lines=[SaleLine.of("Caffè", "1.20", vat_rate=10)], tenders=[Tender("card", "1.20")])
    assert counter.run(Operation.refund(original, coffee)).done
    assert counter.run(Operation.refund(original, coffee)).done
    outcome = counter.run(Operation.refund(original, coffee))
    assert outcome.repeatable and outcome.problem in (Problem.REFUND_TOO_HIGH, Problem.LIMIT_EXCEEDED)
    assert counter.register.till.refunds == 240 and counter.register.till.open is None
    voided = counter.run(Operation.void(original, dinner()))
    assert not voided.done                          # dopo un reso l'annullo intero non ha più senso


@each_maker
def test_a_discounted_line_is_refunded_at_what_was_paid(maker):
    counter = till(maker)
    original = issued(counter.run(Operation.sell(dinner())))
    wine = RegisterSale(lines=[SaleLine.of("Vino rosso", "18.00", vat_rate=22, discount="1.00")],
                        tenders=[Tender("card", "17.00")])
    assert counter.run(Operation.refund(original, wine)).done
    assert _last(counter).by_vat() == {"22": 1700}


def shopping() -> RegisterSale:
    """Poche righe piccole e uno sconto sul totale: diviso riga per riga non tornerebbe."""
    return RegisterSale(lines=[SaleLine.of("Pane", "0.33", vat_rate=4), SaleLine.of("Latte", "0.33", vat_rate=4),
                               SaleLine.of("Vino", "10.34", vat_rate=22), SaleLine.of("Olio", "9.00", vat_rate=4)],
                        tenders=[Tender("card", "18.99")], discount="1.01")


@each_maker
@pytest.mark.parametrize("give_back", [Operation.void, Operation.refund])
def test_a_discounted_receipt_goes_back_whole(maker, give_back):
    counter = till(maker)
    original = issued(counter.run(Operation.sell(shopping())))
    taken = _last(counter).by_vat()
    outcome = counter.run(give_back(original, shopping()))
    assert outcome.done, outcome
    assert _last(counter).by_vat() == taken == {"4": 918, "22": 981}


@each_maker
def test_the_smallest_receipts(maker):
    """Un centesimo con la carta si incassa; in contanti si arrotonda a zero, e lo scontrino esce lo stesso."""
    counter = till(maker)
    assert counter.run(Operation.sell(one_line("0.01"))).done and _last(counter).total == 1
    assert counter.run(Operation.sell(one_line("0.02", "cash"))).done and _last(counter).total == 2
    assert counter.register.till.cash == 0


def test_a_paid_receipt_takes_no_other_payment():
    desk = till(Maker.EPSON).register.till
    desk.begin()
    desk.sell("Pane", 100, 1)
    assert desk.pay("CONTANTI", 200, cash=True) == 100
    with pytest.raises(Refusal, match="sequence"):
        desk.pay("CONTANTI", 100, cash=True)


@each_maker
def test_a_receipt_nobody_issued_is_not_voided(maker):
    counter = till(maker)
    counter.run(Operation.sell(dinner()))
    for wrong in (OriginalReceipt(1, 9, TODAY), OriginalReceipt(7, 1, TODAY),
                  OriginalReceipt(1, 1, TODAY - timedelta(days=1))):
        for operation in (Operation.void(wrong, dinner()), Operation.refund(wrong, one_line())):
            outcome = counter.run(operation)
            assert outcome.repeatable, outcome
            assert outcome.problem in (Problem.REFERENCE_NOT_FOUND, Problem.REFERENCE_REFUSED)
    assert len(counter.register.till.journal) == 1


@each_maker
def test_a_receipt_of_another_register_can_be_refunded(maker):
    """Il cliente torna in un altro negozio della catena: la matricola di origine va scritta."""
    other = {Maker.EPSON: "99IEC777777", Maker.RCH: "72MU1777777", Maker.CUSTOM: "96MK3777777"}[maker]
    counter = till(maker)
    original = OriginalReceipt(120, 33, date(2026, 12, 30), other)
    outcome = counter.run(Operation.refund(original, one_line()))
    assert outcome.done, outcome
    assert _last(counter).reference == (120, 33, "2026-12-30", other)


@each_maker
def test_a_receipt_of_another_register_needs_its_lines_to_be_voided(maker):
    counter = till(maker)
    original = OriginalReceipt(120, 33, TODAY, "99XYZ777777")
    outcome = counter.run(Operation.void(original))
    assert outcome.repeatable and outcome.problem is Problem.REFERENCE_NOT_FOUND
    outcome = counter.run(Operation.void(original, dinner()))
    # RCH annulla solo dove è stato emesso; gli altri due riscrivono il documento per intero.
    assert outcome.done is (maker is not Maker.RCH)
    if outcome.done:
        assert _last(counter).kind == "void" and _last(counter).total == 2440


# ── la giornata ────────────────────────────────────────────────────────


@each_maker
def test_the_day_is_closed_once(maker):
    counter = till(maker)
    counter.run(Operation.sell(dinner()))
    outcome = counter.run(Operation.z_report())
    assert outcome.done and outcome.closure.number == 1
    assert outcome.closure.amount == Decimal("24.40")
    again = counter.run(Operation.z_report())
    assert again.repeatable and again.problem is Problem.NOTHING_TO_CLOSE
    assert counter.register.till.closures == 1
    assert counter.run(Operation.sell(dinner())).document.reference == "0002-0001"


@pytest.mark.parametrize("maker", [Maker.EPSON, Maker.RCH], ids=lambda one: one.value)
def test_an_empty_day_is_closed_only_on_request(maker):
    counter = till(maker)
    assert counter.run(Operation.z_report()).problem is Problem.NOTHING_TO_CLOSE
    assert counter.run(Operation.z_report(even_if_empty=True)).closure.number == 1


@each_maker
def test_yesterday_left_open_blocks_the_sales_until_the_closure(maker):
    counter = till(maker)
    counter.run(Operation.sell(dinner()))
    counter.now = NOW + timedelta(days=1)
    blocked = counter.run(Operation.sell(dinner()))
    assert blocked.repeatable and blocked.problem is Problem.CLOSURE_NEEDED, blocked
    assert counter.run(Operation.z_report()).done
    assert counter.run(Operation.sell(dinner())).document.reference == "0002-0001"


@each_maker
def test_reading_the_day_changes_nothing(maker):
    counter = till(maker)
    counter.run(Operation.sell(dinner()))
    before = counter.register.till.to_dict()
    assert counter.run(Operation.x_report()).done
    after = counter.register.till.to_dict()
    assert after.pop("printed") != before.pop("printed")
    before.pop("memo"), after.pop("memo")
    assert after == before


@pytest.mark.parametrize("maker", [Maker.EPSON, Maker.RCH], ids=lambda one: one.value)
def test_a_closure_that_did_not_leave_says_so(maker):
    """Stampare la chiusura non è trasmetterla: senza Internet il file resta nell'apparecchio."""
    counter = till(maker)
    counter.register.till.offline = True
    counter.run(Operation.sell(dinner()))
    closure = counter.run(Operation.z_report()).closure
    assert closure.files_waiting == 1 and not closure.received
    told = counter.run(Operation.transmission(1)).closure
    assert told.files_waiting == 1 and not told.received
    counter.register.till.files_waiting = 0
    told = counter.run(Operation.transmission(1)).closure
    assert told.received is True and told.files_waiting == 0


@each_maker
def test_plain_operations(maker):
    counter = till(maker)
    counter.run(Operation.sell(dinner()))
    assert counter.run(Operation.reprint()).done
    assert counter.register.till.printed[0] == "COPIA"
    assert counter.run(Operation.text(["Prova di stampa", "", "Fine"])).done
    assert counter.register.till.printed == ["Prova di stampa", " ", "Fine"]
    assert counter.run(Operation.open_drawer()).done
    assert len(counter.register.till.journal) == 1
    if "cash_in" in supported(maker):
        cash = counter.register.till.cash
        assert counter.run(Operation.cash_in("50")).done and counter.register.till.cash == cash + 5000
        assert counter.run(Operation.cash_out("20.50")).done and counter.register.till.cash == cash + 2950
        outcome = counter.run(Operation.cash_out("9000"))
        assert outcome.repeatable and counter.register.till.cash == cash + 2950


@each_maker
def test_what_a_maker_cannot_do_never_leaves(maker):
    counter = till(maker)
    everything = {
        "cash_in": Operation.cash_in(1), "cash_out": Operation.cash_out(1),
        "programming": Operation.programming(), "transmission": Operation.transmission(1)}
    for name, operation in everything.items():
        outcome = counter.run(operation)
        assert (outcome.problem is Problem.UNSUPPORTED) is (name not in supported(maker))
    assert {"check", "sale", "void", "refund", "x_report", "z_report", "settle"} <= supported(maker)
    assert supported(maker.value) <= {one.value for one in OperationKind}


# ── lo stato ───────────────────────────────────────────────────────────


@each_maker
def test_the_check_prints_nothing_and_tells_the_state(maker):
    counter = till(maker)
    counter.run(Operation.sell(dinner()))
    counter.requests.clear()
    status = counter.run(Operation.check()).status
    assert not any(request.acts for request in counter.requests)
    assert status.ready and status.maker == maker.value and status.serial == counter.register.till.serial
    assert status.in_service is True and status.clock.date() == TODAY and not status.notes
    assert status.day_open is True and status.document_open is False


@each_maker
@pytest.mark.parametrize(("change", "problem"), [
    ({"paper": "out"}, Problem.PAPER_OUT), ({"cover_open": True}, Problem.COVER_OPEN),
    ({"in_service": False}, Problem.NOT_IN_SERVICE), ({"serial": "99XXX000009"}, Problem.WRONG_REGISTER)])
def test_what_stops_a_sale_is_said_before_printing(maker, change, problem):
    counter = till(maker)
    settings = counter.register.settings
    for name, value in change.items():
        setattr(counter.register.till, name, value)
    if maker is Maker.EPSON and problem is Problem.COVER_OPEN:
        problem = Problem.PAPER_OUT                     # Epson li dice con lo stesso segno
    outcome = counter.run(Operation.sell(dinner()), settings)
    assert outcome.repeatable and outcome.problem is problem, outcome
    assert not any(request.acts for request in counter.requests)
    assert outcome.status is not None and problem in outcome.status.problems
    assert outcome.message() and outcome.message("en") != outcome.message()


@each_maker
def test_a_document_left_open_is_cancelled_first(maker):
    counter = till(maker)
    counter.register.till.begin()
    counter.register.till.sell("Rimasto a metà", 500, 1)
    outcome = counter.run(Operation.sell(dinner()))
    assert outcome.done and _last(counter).total == 2440 and len(counter.register.till.journal) == 1
    assert counter.register.till.cancelled == 1


@each_maker
def test_an_open_document_can_be_cancelled_by_hand(maker):
    counter = till(maker)
    assert counter.run(Operation.cancel_open()).done and counter.register.till.cancelled == 0
    counter.register.till.begin()
    counter.register.till.sell("Rimasto a metà", 500, 1)
    outcome = counter.run(Operation.cancel_open())
    assert outcome.done and outcome.status.document_open is False and counter.register.till.open is None


@pytest.mark.parametrize("maker", [Maker.EPSON, Maker.CUSTOM], ids=lambda one: one.value)
def test_a_trial_register_and_a_live_one_are_never_confused(maker):
    training = till(maker, training=True)
    plain = RegisterSettings(maker, departments=training.register.settings.departments)
    outcome = training.run(Operation.sell(dinner()), plain)
    assert outcome.problem is Problem.TRAINING_MODE and not training.register.till.journal
    assert training.run(Operation.sell(dinner())).warnings == (Problem.TRAINING_MODE,)

    live = till(maker)
    rehearsal = RegisterSettings(maker, training=True, departments=plain.departments)
    for operation in (Operation.sell(dinner()), Operation.z_report(even_if_empty=True)):
        assert live.run(operation, rehearsal).problem is Problem.LIVE_REGISTER
    assert not live.register.till.journal and not live.register.till.closures


def test_low_paper_is_a_warning():
    counter = till(Maker.EPSON)
    counter.register.till.paper = "low"
    assert counter.run(Operation.sell(dinner())).warnings == (Problem.PAPER_LOW,)
    assert counter.run(Operation.check()).status.paper is Paper.LOW


@each_maker
def test_a_wrong_clock_is_noticed(maker):
    counter = till(maker)
    asked = Counter(counter.register, now=NOW + timedelta(hours=2))
    job_time = NOW
    from einvoice.registers import RegisterJob

    status = RegisterJob(counter.register.settings, Operation.check(), at=job_time).run_sync(asked).status
    assert Problem.CLOCK in status.notes and status.ready


@pytest.mark.parametrize("maker", [Maker.EPSON, Maker.RCH], ids=lambda one: one.value)
def test_departments_and_payments_are_read_from_the_register(maker):
    counter = till(maker)
    outcome = counter.run(Operation.programming())
    rates = {one.index: (one.rate, one.nature) for one in outcome.departments}
    assert rates[1] == (Decimal(22), None) and rates[2] == (Decimal(10), None)
    assert {nature for _, nature in rates.values()} >= {"N1", "N2", "N3", "N4"}
    assert any(one.cash for one in outcome.payments) and any(one.collected is False for one in outcome.payments)
    # Ciò che si è letto basta a vendere, senza indicare altro.
    settings = RegisterSettings(maker, departments=outcome.departments)
    assert counter.run(Operation.sell(dinner()), settings).done


def test_the_simulated_settings_match_the_simulated_register():
    for maker in MAKERS:
        register = SimulatedRegister(maker, serial="99ABC123456")
        assert register.settings.serial == "99ABC123456" and len(register.settings.departments) >= 10


def test_aware_times_become_the_shops():
    from datetime import UTC

    from einvoice.registers import RegisterJob

    job = RegisterJob(RegisterSettings(Maker.EPSON), Operation.check(), at=datetime(2027, 7, 1, 8, 0, tzinfo=UTC))
    assert job.at == datetime(2027, 7, 1, 10, 0)

"""La forma esatta dei comandi, e le risposte come le mostrano i manuali e chi ha un apparecchio.

Il registratore simulato legge da sé, ma l'ha scritto la stessa mano: qui i comandi sono
confrontati parola per parola, così un cambiamento si vede anche se il simulato lo accetta.
"""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal

import pytest
from register_tools import NOW, TODAY, Counter, dinner, one_line, till

from einvoice.registers import (
    Maker,
    Operation,
    OriginalReceipt,
    OutcomeState,
    Problem,
    RegisterAnswer,
    RegisterJob,
    RegisterSale,
    RegisterSettings,
    SaleLine,
    SimulatedRegister,
    Tender,
    hello_to,
    identify,
    recognises,
)

FULL = dinner(header=["Tavolo 12"], footer=["Grazie"], discount="2.40", customer_tax_id="RSSMRA80A01H501U")


def _bodies(maker: Maker, *operations: Operation, step: str = "") -> list[str]:
    counter = till(maker)
    counter.run(Operation.sell(one_line()))
    for operation in operations:
        counter.requests.clear()
        assert counter.run(operation).done
    return [request.body for request in counter.requests if request.acts or request.step == step]


# ── Epson ──────────────────────────────────────────────────────────────

_ENVELOPE = ('<?xml version="1.0" encoding="utf-8"?><s:Envelope '
             'xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>', "</s:Body></s:Envelope>")


def test_epson_sale():
    [body] = _bodies(Maker.EPSON, Operation.sell(FULL))
    assert body == _ENVELOPE[0] + "".join((
        '<printerFiscalReceipt>',
        '<printRecMessage operator="1" messageType="1" index="1" font="1" message="Tavolo 12" />',
        '<beginFiscalReceipt operator="1" />',
        '<printRecItem operator="1" description="Caffè" quantity="2" unitPrice="1,20" department="2" '
        'justification="1" />',
        '<printRecItem operator="1" description="Vino rosso" quantity="1" unitPrice="18,00" department="1" '
        'justification="1" />',
        '<printRecItemAdjustment operator="1" adjustmentType="0" description="Sconto" amount="1,00" '
        'justification="1" />',
        '<printRecItem operator="1" description="Lezione" quantity="1" unitPrice="5,00" department="13" '
        'justification="1" />',
        '<printRecMessage operator="1" messageType="2" index="1" font="1" message="Grazie" />',
        '<printRecSubtotalAdjustment operator="1" adjustmentType="1" description="Sconto" amount="2,40" '
        'justification="1" />',
        '<directIO command="1061" data="01RSSMRA80A01H501U" />',
        '<printRecTotal operator="1" description="Carta" payment="10,00" paymentType="2" index="1" '
        'justification="1" />',
        '<printRecTotal operator="1" description="Contanti" payment="20,00" paymentType="0" index="0" '
        'justification="1" />',
        '<endFiscalReceipt operator="1" />',
        '</printerFiscalReceipt>')) + _ENVELOPE[1]


def test_epson_one_root_per_envelope():
    """L'errore di prima in TableOS e GymOS: un documento dentro ``printerCommand`` non è valido."""
    counter = till(Maker.EPSON)
    for operation in (Operation.sell(FULL), Operation.z_report(), Operation.text(["ciao"]), Operation.x_report()):
        counter.run(operation)
    for request in counter.requests:
        inside = request.body.removeprefix(_ENVELOPE[0]).removesuffix(_ENVELOPE[1])
        assert inside.startswith("<printer") and inside.count("<printerCommand>") <= 1
        if "<printerCommand>" in inside:
            assert not any(root in inside for root in ("printerFiscalReceipt", "printerFiscalReport", "printerNonFiscal"))


def test_epson_reversals_name_the_original():
    original = OriginalReceipt(1, 1, TODAY)
    [body] = _bodies(Maker.EPSON, Operation.refund(original, one_line("1.20", "cash")))
    assert '<printRecMessage operator="1" message="REFUND 0001 0001 11012027 99IEC000001" messageType="4" />' in body
    assert "<printRecRefund " in body and "<printRecItem " not in body
    [body] = _bodies(Maker.EPSON, Operation.void(original, one_line()))
    assert body == (_ENVELOPE[0] + '<printerFiscalReceipt><printRecMessage operator="1" '
                    'message="VOID 0001 0001 11012027 99IEC000001" messageType="4" /></printerFiscalReceipt>'
                    + _ENVELOPE[1])


def test_epson_the_password_of_the_journal_is_never_written_down():
    settings = RegisterSettings(Maker.EPSON, journal_password="segreta77")
    counter = till(Maker.EPSON)
    counter.run(Operation.sell(one_line()))
    register = counter.register
    job = RegisterJob(settings, Operation.reprint(), at=NOW)
    shown = []
    while job.pending is not None:
        request = job.pending
        if 'command="4238"' in request.body:            # fuori: bisogna entrare
            job.answer(RegisterAnswer(200, register.answer(request, NOW).body.replace(
                "<responseData>200</responseData>", "<responseData>201</responseData>")))
            continue
        if "segreta77" in request.body:
            assert request.secret
            shown.append(request)
            job.answer(RegisterAnswer(200, '<response success="true" code="" status="0"/>'))
            continue
        job.answer(register.answer(request, NOW))
    assert len(shown) == 1 and job.outcome.done
    assert "segreta77" not in str(job.to_dict()) and "segreta77" not in repr(settings)
    assert "journal_password" not in settings.to_dict()


@pytest.mark.parametrize(("answer", "state", "problem"), [
    # Rifiutato a metà: l'apparecchio lascia il documento aperto, e si annulla.
    ('<response success="false" code="PRINTER ERROR" status="16"><addInfo><lastCommand>80</lastCommand>'
     '</addInfo></response>', OutcomeState.NOT_DONE, Problem.COMMAND_REFUSED),
    ('<response success="false" code="EPTR_REC_EMPTY" status="3"><addInfo><lastCommand>88</lastCommand>'
     '</addInfo></response>', OutcomeState.NOT_DONE, Problem.PAPER_OUT),
    ('<response success="false" code="PRINTER ERROR" status="16"><addInfo><lastCommand>135</lastCommand>'
     '</addInfo></response>', OutcomeState.NOT_DONE, Problem.LOTTERY_REFUSED),
    ('<response success="false" code="PRINTER ERROR" status="13"><addInfo><lastCommand>84</lastCommand>'
     '</addInfo></response>', OutcomeState.NOT_DONE, Problem.PAYMENT_REFUSED),
    ('<response success="false" code="PARSER ERROR" status="0" />', OutcomeState.NOT_DONE, Problem.COMMAND_REFUSED),
    ('<response success="false" code="LAN_TIME_OUT" status="0" />', OutcomeState.NOT_DONE, Problem.INTERRUPTED),
])
def test_epson_refusals(answer, state, problem):
    counter = till(Maker.EPSON)
    position = len(_steps_before_the_sale(Maker.EPSON))
    counter.tampers[position] = lambda register, request: RegisterAnswer(200, answer)
    outcome = counter.run(Operation.sell(one_line()))
    assert (outcome.state, outcome.problem) == (state, problem), outcome
    assert not counter.register.till.journal


def test_epson_paper_out_before_the_first_line_needs_no_look():
    """Si è fermata sul comando che azzera, prima di scrivere: non c'è niente da cercare."""
    counter = till(Maker.EPSON)
    counter.tampers[len(_steps_before_the_sale(Maker.EPSON))] = lambda register, request: RegisterAnswer(
        200, '<response success="false" code="EPTR_REC_EMPTY" status="3"><addInfo><lastCommand>88</lastCommand>'
             "</addInfo></response>")
    outcome = counter.run(Operation.sell(one_line()))
    assert outcome.repeatable and outcome.problem is Problem.PAPER_OUT and counter.steps[-1] == "sale"


def test_epson_an_error_nobody_knows_is_looked_into():
    """Un codice che il manuale non cita non prova niente: lo scontrino può essere uscito."""
    counter = till(Maker.EPSON)

    def strange(register, request):
        register.answer(request, NOW)
        return RegisterAnswer(200, '<response success="false" code="SOMETHING NEW" status="99" />')

    counter.tampers[len(_steps_before_the_sale(Maker.EPSON))] = strange
    outcome = counter.run(Operation.sell(one_line()))
    assert outcome.done and outcome.document.reference == "0001-0001"


def test_epson_a_firmware_without_the_fiscal_state_still_sells():
    """Se lo stato dell'RT non si legge non si sa se è in servizio, e «non si sa» non ferma la cassa."""
    counter = till(Maker.EPSON)
    register = counter.register

    def older(request, now):
        if 'statusType="1"' in request.body:
            return RegisterAnswer(200, '<response success="false" code="NON VALID XML COMMAND" status="0" />')
        return SimulatedRegister.answer(register, request, now)

    counter.register = type("Older", (), {"answer": staticmethod(older), "till": register.till,
                                          "settings": register.settings})()
    status = counter.run(Operation.check()).status
    assert status.in_service is None and status.ready
    assert counter.run(Operation.sell(one_line())).done


def _steps_before_the_sale(maker: Maker) -> list[str]:
    counter = till(maker)
    counter.run(Operation.sell(one_line()))
    return counter.steps[:counter.steps.index("sale")]


def test_epson_the_number_of_an_older_service_is_completed():
    """Prima della 1.042 la risposta non dice la chiusura: si ricava dal segno preso prima."""
    counter = till(Maker.EPSON)
    counter.register.till.closures = 41
    position = len(_steps_before_the_sale(Maker.EPSON))
    counter.tampers[position] = lambda register, request: RegisterAnswer(
        200, '<response success="true" code="" status="2"><addInfo><elementList>x</elementList>'
             "<lastCommand>87</lastCommand><fiscalReceiptNumber>7</fiscalReceiptNumber>"
             "<fiscalReceiptAmount>10,00</fiscalReceiptAmount><fiscalReceiptDate>11/01/2027</fiscalReceiptDate>"
             "<fiscalReceiptTime>10:26</fiscalReceiptTime></addInfo></response>")
    document = counter.run(Operation.sell(one_line())).document
    assert document.reference == "0042-0007" and document.amount == Decimal("10.00")
    assert document.issued_at == datetime(2027, 1, 11, 10, 26)


# ── RCH ────────────────────────────────────────────────────────────────


def _commands(*commands: str) -> str:
    inside = "".join(f"<cmd>{one}</cmd>" for one in commands)
    return f'<?xml version="1.0" encoding="UTF-8"?><Service>{inside}</Service>'


def test_rch_sale():
    [body] = _bodies(Maker.RCH, Operation.sell(FULL))
    assert body == _commands(
        "=K", "=C1", '="/(Tavolo 12)', "=R2/$120/*2/(Caffe)", "=R1/$1800/(Vino rosso)", "=V-/$100/(Sconto)",
        "=R5/$500/(Lezione)", "=S", "=V-/$240/(Sconto)", '="/?C/(RSSMRA80A01H501U)', '="/&amp;1/(Grazie)',
        "=T4/$1000", "=T1/$2000")


def test_rch_reversals_and_closure():
    original = OriginalReceipt(1, 1, TODAY)
    [body] = _bodies(Maker.RCH, Operation.refund(original, one_line("1.20", "cash")))
    assert body == _commands("=K", "=C1", "=r/&amp;110127/[1/]1", "=R2/$120", "=T1")
    [body] = _bodies(Maker.RCH, Operation.void(original, one_line()))
    assert body == _commands("=K", "=C1", "=k/&amp;110127/[1/]1")
    # Il modo Z e l'esecuzione in due richieste, e alla fine di nuovo in registrazione.
    counter = till(Maker.RCH)
    counter.run(Operation.sell(one_line()))
    counter.requests.clear()
    counter.run(Operation.z_report())
    written = [request.body for request in counter.requests if request.step in ("z_report", "finish")]
    assert written == [_commands("=K", "=C3"), _commands("=C10"), _commands("=C1")]


def test_rch_a_stop_without_an_error_is_the_paper():
    """``lastCmd`` più piccolo dei comandi mandati, e nessun errore: si è fermato a metà."""
    counter = till(Maker.RCH)
    counter.tampers[len(_steps_before_the_sale(Maker.RCH))] = lambda register, request: RegisterAnswer(
        200, '<?xml version="1.0" encoding="UTF-8"?><Service><Request><errorCode>0</errorCode>'
             "<printerError>0</printerError><paperEnd>1</paperEnd><coverOpen>0</coverOpen><lastCmd>3</lastCmd>"
             "<busy>0</busy></Request></Service>")
    outcome = counter.run(Operation.sell(one_line()))
    assert outcome.repeatable and outcome.problem is Problem.PAPER_OUT and outcome.detail == "3/4"


def test_rch_paper_ending_on_the_last_line_is_an_issued_receipt():
    """Tutti i comandi eseguiti e la carta finita: il documento c'è, e uscirà cambiando il rotolo."""
    counter = till(Maker.RCH)

    def last_line(register, request):
        answer = register.answer(request, NOW)
        return RegisterAnswer(200, answer.body.replace("<paperEnd>0<", "<paperEnd>1<"))

    counter.tampers[len(_steps_before_the_sale(Maker.RCH))] = last_line
    outcome = counter.run(Operation.sell(one_line()))
    assert outcome.done and outcome.warnings == (Problem.PAPER_OUT,)
    assert len(counter.register.till.journal) == 1


def test_rch_a_receipt_left_open_is_not_the_one_before():
    """Accettato e rimasto aperto: i contatori dicono ancora il numero dello scontrino di prima."""
    counter = till(Maker.RCH)
    counter.run(Operation.sell(one_line()))
    counter.requests.clear()
    counter.run(Operation.sell(one_line()))
    position = counter.steps.index("sale")

    def unpaid(register, request):
        answer = register.answer(replace(request, body=request.body.replace("<cmd>=T4/$1000</cmd>", "")), NOW)
        sent = request.body.count("<cmd>")
        return RegisterAnswer(200, re.sub(r"<lastCmd>\d+<", f"<lastCmd>{sent}<", answer.body))

    counter.requests.clear()
    counter.tampers[position] = unpaid
    outcome = counter.run(Operation.sell(one_line()))
    assert outcome.repeatable and outcome.problem is Problem.PAYMENT_REFUSED, outcome
    assert counter.register.till.open is None and len(counter.register.till.journal) == 2


def test_rch_a_later_piece_that_never_left_is_not_forgotten():
    """Uno scontrino lungo va in più richieste: se la seconda non parte, la prima l'ha già aperto."""
    lines = [SaleLine.of(f"Portata numero {n}", "3.00", vat_rate=10) for n in range(250)]
    long = RegisterSale(lines=lines, tenders=[Tender("card", "750.00")])
    counter = till(Maker.RCH)
    counter.run(Operation.sell(long))
    second = [i for i, step in enumerate(counter.steps) if step == "sale"][1]
    counter = till(Maker.RCH)
    counter.tampers[second] = lambda register, request: RegisterAnswer.not_sent()
    outcome = counter.run(Operation.sell(long))
    assert outcome.repeatable and outcome.problem is Problem.INTERRUPTED, outcome
    assert counter.register.till.open is None and not counter.register.till.journal


def test_rch_without_the_extended_answer_the_number_comes_from_the_journal():
    """Un firmware che non conosce la «risposta estesa»: il numero si legge dal testo dello scontrino."""
    counter = till(Maker.RCH)
    register = counter.register

    def plain(request, now):
        answer = SimulatedRegister.answer(register, request, now)
        for name in ("lastZ", "lastDocF"):
            start, end = f"<{name}>", f"</{name}>"
            while start in answer.body:
                before, _, rest = answer.body.partition(start)
                answer = RegisterAnswer(200, before + rest.partition(end)[2])
        return answer

    counter.register = type("Plain", (), {"answer": staticmethod(plain), "till": register.till,
                                          "settings": register.settings})()
    first = counter.run(Operation.sell(dinner()))
    assert first.done and first.document.reference == "0001-0001"
    # In un reso c'è anche il numero dello scontrino di origine: quello suo è l'ultimo.
    refund = counter.run(Operation.refund(OriginalReceipt(1, 1, TODAY), one_line("1.20")))
    assert refund.document.reference == "0001-0002"


# ── Custom ─────────────────────────────────────────────────────────────


def _file(root: str, *inside: str) -> str:
    return f'<?xml version="1.0" encoding="UTF-8"?><{root}>{"".join(inside)}</{root}>'


def test_custom_sale():
    """Importi in centesimi interi: ``6,00`` uscirebbe come sei centesimi, senza errore."""
    [body] = _bodies(Maker.CUSTOM, Operation.sell(FULL))
    assert body == _file(
        "printerFiscalReceipt",
        "<beginFiscalReceipt></beginFiscalReceipt>",
        '<printRecMessage message="Tavolo 12" messageType="1" font="1"></printRecMessage>',
        '<printRecMessage message="2 x 1,20" messageType="1" font="1"></printRecMessage>',
        '<printRecItem description="Caffe" unitPrice="240" department="2"></printRecItem>',
        '<printRecItem description="Vino rosso" unitPrice="1800" department="1"></printRecItem>',
        '<printRecItemAdjustment adjustmentType="3" amount="100" description="SCONTO" department="1">'
        "</printRecItemAdjustment>",
        '<printRecItem description="Lezione" unitPrice="500" department="5"></printRecItem>',
        '<printRecSubtotalAdjustment adjustmentType="3" description="SCONTO" amount="240">'
        "</printRecSubtotalAdjustment>",
        "<printRecSubtotal></printRecSubtotal>",
        '<fixedLines description="RSSMRA80A01H501U" pitch="B"></fixedLines>',
        '<printRecTotal description="Carta" payment="1000" paymentType="3"></printRecTotal>',
        '<printRecTotal description="Contanti" payment="2000" paymentType="1"></printRecTotal>',
        '<printRecMessage message="Grazie" messageType="4" font="1"></printRecMessage>',
        "<endFiscalReceiptCut></endFiscalReceiptCut>")


def test_custom_asks_before_reversing():
    original = OriginalReceipt(1, 1, TODAY)
    reference = 'docRefZ="0001" docRefNumber="0001" docDate="110127" fiscalSerial="96MK3000001"'
    check, refund = _bodies(Maker.CUSTOM, Operation.refund(original, one_line("1.20", "cash")), step="reference")
    assert check == _file("printerFiscalReceipt",
                          f'<beginRtDocRefund {reference} checkOnly="1"></beginRtDocRefund>')
    assert refund == _file(
        "printerFiscalReceipt", f"<beginRtDocRefund {reference}></beginRtDocRefund>",
        '<printRecItem description="Cena" unitPrice="120" department="2"></printRecItem>',
        '<printRecTotal description="Contanti" payment="120" paymentType="1"></printRecTotal>',
        "<endFiscalReceiptCut></endFiscalReceiptCut>")


def test_custom_voids_its_own_receipt_in_the_short_form():
    """Le righe le sa l'apparecchio: si riscrivono solo se dice di sì e non stampa."""
    [void] = _bodies(Maker.CUSTOM, Operation.void(OriginalReceipt(1, 1, TODAY), one_line()))
    reference = 'docRefZ="0001" docRefNumber="0001" docDate="110127" fiscalSerial="96MK3000001"'
    assert void == _file("printerFiscalReceipt", f"<beginRtDocAnnulment {reference}></beginRtDocAnnulment>",
                         "<endFiscalReceiptCut></endFiscalReceiptCut>")


def test_custom_a_void_that_prints_nothing_is_written_in_full():
    """Una K3-N RT dice di sì all'annullo breve e non stampa niente."""
    counter = till(Maker.CUSTOM, void_needs_lines=True)
    counter.run(Operation.sell(dinner()))
    outcome = counter.run(Operation.void(OriginalReceipt(1, 1, TODAY), dinner()))
    assert outcome.done and outcome.document.number == 2
    assert [slip.kind for slip in counter.register.till.journal] == ["sale", "void"]
    # Senza sapere che cosa si era venduto, resta detto che non è uscito niente.
    counter.run(Operation.sell(dinner()))
    outcome = counter.run(Operation.void(OriginalReceipt(1, 3, TODAY)))
    assert outcome.repeatable and outcome.problem is Problem.NOTHING_PRINTED


def test_custom_a_sale_queued_behind_the_keyboard_is_left_alone():
    """Codice 62: uscirà quando si chiude lo scontrino aperto dalla tastiera. Mai rimandarla."""
    counter = till(Maker.CUSTOM)
    counter.tampers[len(_steps_before_the_sale(Maker.CUSTOM))] = lambda register, request: RegisterAnswer(
        200, '<response success="false" status="62"><addInfo></addInfo></response>')
    outcome = counter.run(Operation.sell(dinner()))
    assert outcome.unknown and outcome.problem is Problem.DOCUMENT_OPEN
    assert not any("resetPrinter" in request.body for request in counter.requests)
    # Ancora aperto dalla tastiera: si guarda, e non si annulla la vendita di un altro.
    counter.register.till.begin()
    counter.register.till.sell("Dalla tastiera", 700, 1)
    counter.requests.clear()
    still = counter.run(Operation.settle(outcome))
    assert still.unknown and not any("resetPrinter" in request.body for request in counter.requests)
    # Chiuso quello, esce anche il nostro.
    counter.register.till.cancel()
    slip = till(Maker.CUSTOM)
    slip.run(Operation.sell(dinner()))
    counter.register.till.journal.append(slip.register.till.journal[0])
    counter.register.till.number, counter.register.till.takings = 1, 2440
    assert counter.run(Operation.settle(still)).done


@pytest.mark.parametrize(("status", "problem"), [
    ("54", Problem.CLOSURE_NEEDED), ("3", Problem.COMMAND_REFUSED), ("46", Problem.PAYMENT_REFUSED),
    ("28", Problem.DEPARTMENT_MISSING), ("44", Problem.CONFIRM_ON_DEVICE), ("219", Problem.WRONG_PROTOCOL),
    ("82", Problem.NOT_IN_SERVICE), ("16", Problem.PAPER_OUT), ("-1", Problem.COMMAND_REFUSED)])
def test_custom_refusals(status, problem):
    counter = till(Maker.CUSTOM)
    counter.tampers[len(_steps_before_the_sale(Maker.CUSTOM))] = lambda register, request: RegisterAnswer(
        200, f'<response success="false" status="{status}"><addInfo></addInfo></response>')
    outcome = counter.run(Operation.sell(dinner()))
    assert outcome.repeatable and outcome.problem is problem, outcome


def test_custom_a_receipt_left_open_is_not_issued():
    """``success="true"`` con ``receiptStep`` diverso da zero: non è uscito niente."""
    counter = till(Maker.CUSTOM)

    def left_open(register, request):
        register.answer(type(request)(request.path, request.body.replace(
            "<endFiscalReceiptCut></endFiscalReceiptCut>", ""), request.headers), NOW)
        return RegisterAnswer(200, '<response success="true" status="0"><addInfo><receiptStep>3</receiptStep>'
                                   "</addInfo></response>")

    counter.tampers[len(_steps_before_the_sale(Maker.CUSTOM))] = left_open
    outcome = counter.run(Operation.sell(dinner()))
    assert outcome.repeatable and outcome.problem is Problem.PAYMENT_REFUSED
    assert counter.register.till.open is None and not counter.register.till.journal


def test_custom_a_model_without_the_daily_totals_still_sells():
    """Un modello che non conosce una lettura facoltativa non resta bloccato: decide il numero."""
    counter = till(Maker.CUSTOM)
    register = counter.register

    def poorer(request, now):
        if "getDailyTotals" in request.body:
            return RegisterAnswer(200, '<response success="false" status="-1"><addInfo></addInfo></response>')
        return SimulatedRegister.answer(register, request, now)

    counter.register = type("Poorer", (), {"answer": staticmethod(poorer), "till": register.till,
                                           "settings": register.settings})()
    assert counter.run(Operation.sell(dinner())).document.reference == "0001-0001"
    position = len(_steps_before_the_sale(Maker.CUSTOM))
    counter.requests.clear()

    def lost(_, request):
        poorer(request, NOW)
        return RegisterAnswer.lost()

    counter.tampers = {position: lost}
    outcome = counter.run(Operation.sell(dinner()))
    assert outcome.done and outcome.document.reference == "0001-0002"


def test_custom_signs_every_request_when_asked():
    settings = RegisterSettings(Maker.CUSTOM, user="STMTE000123", password="STMTE000123")
    job = RegisterJob(settings, Operation.check())
    assert job.pending.headers["Authorization"] == "Basic U1RNVEUwMDAxMjM6U1RNVEUwMDAxMjM="
    assert "Authorization" not in RegisterJob(RegisterSettings(Maker.CUSTOM), Operation.check()).pending.headers


# ── capire che apparecchio c'è ─────────────────────────────────────────


def test_each_maker_recognises_only_itself():
    for maker in Maker:
        register = SimulatedRegister(maker)
        for asked in Maker:
            answer = register.answer(hello_to(asked), NOW)
            assert recognises(asked, answer) is (asked is maker)
        assert not hello_to(maker).acts


def test_identify_stops_at_the_first_that_answers():
    import asyncio

    for maker in Maker:
        assert asyncio.run(identify(SimulatedRegister(maker).carry)) == (maker, None)

    async def nobody(request):
        return RegisterAnswer.not_sent()

    async def a_web_page(request):
        return RegisterAnswer(200, "<html><body>Router</body></html>")

    async def locked(request):
        return RegisterAnswer(401, "")

    async def silent(request):
        return RegisterAnswer.lost()

    assert asyncio.run(identify(nobody)) == (None, Problem.NOT_REACHABLE)
    assert asyncio.run(identify(a_web_page)) == (None, Problem.WRONG_SERVICE)
    assert asyncio.run(identify(locked)) == (None, Problem.CREDENTIALS)
    assert asyncio.run(identify(silent)) == (None, Problem.NOT_REACHABLE)


def test_a_date_in_another_year_is_written_right():
    original = OriginalReceipt(812, 9, date(2026, 12, 31), "99IEC111111")
    counter = Counter(SimulatedRegister(Maker.EPSON))
    counter.run(Operation.refund(original, RegisterSale(
        lines=[SaleLine.of("Cena", "1.00", vat_rate=10)], tenders=[Tender("cash", "1.00")])))
    assert "REFUND 0812 0009 31122026 99IEC111111" in counter.requests[-1].body

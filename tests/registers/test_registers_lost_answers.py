"""Una risposta che si perde, a ogni passo di ogni operazione, con ogni marca.

È la prova che conta: il registratore simulato sa che cosa è uscito davvero, e l'esito
deve dire la stessa cosa. «Non si sa» è ammesso, una bugia no.
"""
from __future__ import annotations

import pytest
from register_tools import MAKERS, TODAY, Counter, dinner, issued, one_line, till

from einvoice.registers import (
    Maker,
    Operation,
    OriginalReceipt,
    OutcomeState,
    Problem,
    RegisterAnswer,
    RegisterFault,
    RegisterJob,
    SaleLine,
)


def _lost_before(register, request):
    return RegisterAnswer.lost("prova")


def _lost_after(register, request):
    register.answer(request, register.till.now)
    return RegisterAnswer.lost("prova")


def _not_sent(register, request):
    return RegisterAnswer.not_sent("prova")


def _unreadable(register, request):
    register.answer(request, register.till.now)
    return RegisterAnswer(200, "<html><body>Errore</body></html>")


def _server_error(register, request):
    register.answer(request, register.till.now)
    return RegisterAnswer(500, "Internal Server Error")


ACCIDENTS = {"persa prima": _lost_before, "persa dopo": _lost_after, "mai partita": _not_sent,
             "illeggibile": _unreadable, "errore 500": _server_error}


def _prepared(maker: Maker) -> tuple[Counter, OriginalReceipt]:
    """Un registratore con due scontrini già in giornata."""
    counter = till(maker)
    first = counter.run(Operation.sell(dinner()))
    counter.run(Operation.sell(one_line()))
    counter.requests.clear()
    return counter, issued(first)


def _operations(original: OriginalReceipt) -> dict[str, Operation]:
    back = dinner(lines=[SaleLine.of("Caffè", "1.20", vat_rate=10)], tenders=one_line("1.20").tenders)
    return {"sale": Operation.sell(dinner()), "refund": Operation.refund(original, back),
            "void": Operation.void(original, dinner()), "z_report": Operation.z_report()}


def _how_many(counter: Counter, kind: str) -> int:
    """Che cosa è uscito davvero."""
    memory = counter.register.till
    return memory.closures if kind == "z_report" else sum(slip.kind == kind for slip in memory.journal)


@pytest.mark.parametrize("accident", ACCIDENTS)
@pytest.mark.parametrize("kind", ["sale", "refund", "void", "z_report"])
@pytest.mark.parametrize("maker", MAKERS, ids=lambda one: one.value)
def test_one_accident_at_every_step(maker, kind, accident):
    """Un guasto a ogni singola richiesta: l'esito dice ciò che è successo davvero."""
    counter, original = _prepared(maker)
    counter.run(_operations(original)[kind])
    length = len(counter.requests)
    assert length > 3
    seen = set()
    for broken in range(length):
        counter, original = _prepared(maker)
        before = _how_many(counter, kind)
        counter.tampers[broken] = ACCIDENTS[accident]
        outcome = counter.run(_operations(original)[kind])
        made = _how_many(counter, kind) - before
        where = f"{counter.steps[broken]} ({broken}): {outcome}"
        assert made in (0, 1), where                    # mai due, qualunque cosa succeda
        if outcome.state is OutcomeState.DONE:
            assert made == 1, where
            if kind != "z_report" and outcome.document.number is not None:
                last = counter.register.till.journal[-1]
                assert (outcome.document.closure, outcome.document.number) == (last.closure, last.number), where
        elif outcome.state is OutcomeState.NOT_DONE:
            assert made == 0, where
        assert counter.register.till.open is None or outcome.unknown, where
        seen.add(outcome.state)
    assert OutcomeState.DONE in seen or accident in ("persa prima", "mai partita")


@pytest.mark.parametrize("kind", ["sale", "refund", "void", "z_report"])
@pytest.mark.parametrize("maker", MAKERS, ids=lambda one: one.value)
def test_the_answer_lost_after_printing_is_found_again(maker, kind):
    """Il caso più comune: è uscito e la risposta non è tornata. Si ritrova, con il suo numero."""
    counter, original = _prepared(maker)
    counter.register.fail(RegisterFault.LOST_AFTER)
    outcome = counter.run(_operations(original)[kind])
    assert outcome.done, outcome
    if kind == "z_report":
        assert outcome.closure.number == 1
    else:
        last = counter.register.till.journal[-1]
        assert outcome.document.reference == f"{last.closure:04d}-{last.number:04d}"


@pytest.mark.parametrize("maker", MAKERS, ids=lambda one: one.value)
def test_a_command_that_never_arrived_can_be_repeated(maker):
    counter, _ = _prepared(maker)
    counter.register.fail(RegisterFault.LOST_BEFORE)
    outcome = counter.run(Operation.sell(dinner()))
    assert outcome.repeatable and outcome.problem is Problem.INTERRUPTED
    assert counter.run(Operation.sell(dinner())).document.number == 3 or maker is Maker.EPSON


@pytest.mark.parametrize("maker", MAKERS, ids=lambda one: one.value)
def test_a_register_switched_off_after_the_command_stays_uncertain(maker):
    """Parte, si spegne, e non risponde più: nessuno può dire com'è finita, e si dice così."""
    counter, _ = _prepared(maker)
    counter.run(Operation.sell(dinner()))
    acting = next(i for i, request in enumerate(counter.requests) if request.step == "sale")
    counter, _ = _prepared(maker)
    counter.tampers = {acting: _lost_after, **dict.fromkeys(range(acting + 1, acting + 80), _not_sent)}
    outcome = counter.run(Operation.sell(dinner()))
    assert outcome.unknown and not outcome.repeatable
    assert outcome.mark is not None and outcome.amount == dinner().total
    # Riacceso, si chiede a lui: era uscito.
    counter.tampers = {}
    settled = counter.run(Operation.settle(outcome))
    assert settled.done and settled.document.number == counter.register.till.number


@pytest.mark.parametrize("maker", MAKERS, ids=lambda one: one.value)
def test_settling_never_prints(maker):
    counter, _ = _prepared(maker)
    counter.tampers = {n: _lost_after if n < 80 else _not_sent for n in range(4, 80)}
    outcome = counter.run(Operation.sell(dinner()))
    counter.tampers, counter.requests = {}, []
    printed = len(counter.register.till.journal)
    if outcome.unknown:
        counter.run(Operation.settle(outcome))
    assert len(counter.register.till.journal) == printed
    assert not any(request.step == "sale" for request in counter.requests)


@pytest.mark.parametrize("maker", MAKERS, ids=lambda one: one.value)
def test_paper_ending_halfway_leaves_nothing_open(maker):
    counter, _ = _prepared(maker)
    before = len(counter.register.till.journal)
    counter.register.fail(RegisterFault.PAPER_HALFWAY)
    outcome = counter.run(Operation.sell(dinner()))
    assert outcome.state is not OutcomeState.DONE and len(counter.register.till.journal) == before
    assert outcome.problem is Problem.PAPER_OUT, outcome
    # Cambiata la carta si riparte: ciò che era rimasto a metà viene annullato prima.
    counter.register.till.paper = "ok"
    again = counter.run(Operation.sell(dinner()))
    assert again.done and len(counter.register.till.journal) == before + 1


@pytest.mark.parametrize("maker", MAKERS, ids=lambda one: one.value)
def test_a_busy_register_is_waited_for(maker):
    counter, _ = _prepared(maker)
    counter.register.fail(*[RegisterFault.BUSY] * 3)
    assert counter.run(Operation.sell(dinner())).done
    counter.register.fail(*[RegisterFault.BUSY] * 40)
    before = len(counter.register.till.journal)
    outcome = counter.run(Operation.sell(dinner()))
    assert outcome.repeatable and outcome.problem is Problem.BUSY
    assert len(counter.register.till.journal) == before


@pytest.mark.parametrize("maker", MAKERS, ids=lambda one: one.value)
def test_the_day_closed_in_the_middle_is_not_guessed(maker):
    """La risposta si perde e qualcuno chiude la giornata dalla tastiera: i totali non dicono più niente."""
    counter, _ = _prepared(maker)
    counter.run(Operation.sell(dinner()))
    acting = next(i for i, request in enumerate(counter.requests) if request.step == "sale")
    counter, _ = _prepared(maker)

    def closed_behind(register, request):
        register.answer(request, register.till.now)
        register.till.close_day()
        return RegisterAnswer.lost("prova")

    counter.tampers[acting] = closed_behind
    outcome = counter.run(Operation.sell(dinner()))
    assert outcome.unknown, outcome


def _acting(maker: Maker, kind: str) -> int:
    """A quale richiesta parte il comando che stampa."""
    counter, original = _prepared(maker)
    counter.run(_operations(original)[kind])
    return next(i for i, request in enumerate(counter.requests) if request.step == kind and request.acts)


@pytest.mark.parametrize("kind", ["sale", "refund", "void", "z_report"])
@pytest.mark.parametrize("maker", MAKERS, ids=lambda one: one.value)
def test_a_document_still_printing_is_waited_for(maker, kind):
    """La risposta si perde mentre sta ancora stampando: alla prima occhiata non risulta niente."""
    position = _acting(maker, kind)
    counter, original = _prepared(maker)
    before, on_its_way, pauses = _how_many(counter, kind), [], []

    def started(register, request):
        on_its_way.append(request)
        return RegisterAnswer.lost("prova")

    def sleep(seconds):
        pauses.append(seconds)
        if len(pauses) == 2:                            # finisce durante la seconda attesa
            counter.register.answer(on_its_way.pop(), counter.now)

    counter.tampers[position] = started
    job = RegisterJob(counter.register.settings, _operations(original)[kind], at=counter.now)
    outcome = job.run_sync(counter, sleep=sleep)
    assert outcome.done and _how_many(counter, kind) == before + 1, outcome


@pytest.mark.parametrize("maker", MAKERS, ids=lambda one: one.value)
def test_two_closures_are_not_one(maker):
    """Un'altra chiusura fatta dalla tastiera nello stesso momento: quale sia la nostra non si sa."""
    position = _acting(maker, "z_report")
    counter, _ = _prepared(maker)

    def closed_twice(register, request):
        register.answer(request, register.till.now)
        register.till.close_day()
        return RegisterAnswer.lost("prova")

    counter.tampers[position] = closed_twice
    outcome = counter.run(Operation.z_report())
    assert outcome.unknown and counter.register.till.closures == 2, outcome


@pytest.mark.parametrize("maker", MAKERS, ids=lambda one: one.value)
def test_a_job_resumed_after_a_crash_does_not_print_again(maker):
    """Il server si spegne con la richiesta in viaggio e riparte: si guarda, non si ristampa."""
    counter, _ = _prepared(maker)
    register = counter.register
    job = RegisterJob(register.settings, Operation.sell(dinner()), at=counter.now)
    while job.pending.step != "sale":
        job.answer(counter(job.pending))
    job.sent()
    saved = job.to_dict()
    counter(job.pending)                                # eseguita, ma il processo muore qui
    printed = len(register.till.journal)
    resumed = RegisterJob.from_dict(saved, register.settings)
    assert resumed.in_flight and resumed.pending.step == "sale"
    outcome = resumed.run_sync(counter, sleep=lambda seconds: None)
    assert outcome.done and len(register.till.journal) == printed
    assert outcome.document.number == register.till.number


def test_the_date_used_by_the_tests_is_the_registers_one():
    counter, original = _prepared(Maker.RCH)
    assert original.date == TODAY and counter.register.till.journal[0].at.startswith(TODAY.isoformat())

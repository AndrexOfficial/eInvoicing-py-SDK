"""Chi porta rimanda da solo una richiesta già eseguita: lo fa un browser, e non lo dice.

Se il registratore chiude la connessione senza rispondere, Chrome ripete la richiesta su una
connessione nuova. Il documento esce due volte e al gestionale torna una risposta sola,
oppure torna il rifiuto della seconda copia mentre la prima è uscita. L'esito deve dire
quello che c'è sulla carta.
"""
from __future__ import annotations

import json
from decimal import Decimal

import pytest
from register_tools import MAKERS, TODAY, Counter, dinner, issued, one_line, till

from einvoice.registers import (
    Maker,
    Operation,
    OriginalReceipt,
    Outcome,
    OutcomeState,
    Problem,
    RegisterAnswer,
    RegisterFault,
    RegisterJob,
    SaleLine,
    Tender,
)
from einvoice.registers import simulator as pretend
from einvoice.registers.driver import _how_many as _how_many_moved

every_maker = pytest.mark.parametrize("maker", MAKERS, ids=lambda one: one.value)


def _again(register, request):
    """Eseguita due volte; torna la risposta della seconda."""
    register.answer(request, register.till.now)
    return register.answer(request, register.till.now)


def _again_and_lost(register, request):
    _again(register, request)
    return RegisterAnswer.lost("prova")


def _three_times(register, request):
    register.answer(request, register.till.now)
    return _again(register, request)


def _once_then_busy(register, request):
    """La seconda copia arriva mentre stampa la prima."""
    register.answer(request, register.till.now)
    return RegisterAnswer(200, pretend._LANGUAGES[register.maker].busy(register.till))


def _once_then_refused(register, request):
    register.answer(request, register.till.now)
    return RegisterAnswer(403, "Forbidden")


ACCIDENTS = {"due volte": _again, "due volte e persa": _again_and_lost, "tre volte": _three_times,
             "la seconda trova occupato": _once_then_busy, "la seconda è rifiutata": _once_then_refused}


def _prepared(maker: Maker, *, resends: bool = True) -> tuple[Counter, OriginalReceipt]:
    counter = till(maker, resends=resends)
    first = counter.run(Operation.sell(dinner(lines=[SaleLine.of("Caffè", "1.20", 9, vat_rate=10)],
                                              tenders=[Tender("card", "10.80")])))
    counter.run(Operation.sell(one_line()))
    counter.requests.clear()
    return counter, issued(first)


def _operations(original: OriginalReceipt) -> dict[str, Operation]:
    whole = dinner(lines=[SaleLine.of("Caffè", "1.20", 9, vat_rate=10)], tenders=[Tender("card", "10.80")])
    return {"sale": Operation.sell(dinner()), "refund": Operation.refund(original, one_line("1.20")),
            "void": Operation.void(original, whole), "z_report": Operation.z_report()}


def _how_many(counter: Counter, kind: str) -> int:
    memory = counter.register.till
    return memory.closures if kind == "z_report" else sum(slip.kind == kind for slip in memory.journal)


@pytest.mark.parametrize("accident", ACCIDENTS)
@pytest.mark.parametrize("kind", ["sale", "refund", "void", "z_report"])
@every_maker
def test_the_outcome_counts_what_is_on_paper(maker, kind, accident):
    counter, original = _prepared(maker)
    counter.run(_operations(original)[kind])
    acting = [at for at, request in enumerate(counter.requests) if request.step == kind and request.acts]
    counter, original = _prepared(maker)
    before, takings = _how_many(counter, kind), counter.register.till.takings
    counter.tampers[acting[0]] = ACCIDENTS[accident]
    outcome = counter.run(_operations(original)[kind])
    made = _how_many(counter, kind) - before
    assert made >= 1 and outcome.state is OutcomeState.DONE, outcome
    if kind == "z_report":
        assert (outcome.closure.number, outcome.closure.amount * 100) == (1, takings), "la giornata è nella prima"
        return
    last = [slip for slip in counter.register.till.journal if slip.kind == kind][-made:]
    assert (outcome.document.closure, outcome.document.number) == (last[-1].closure, last[-1].number)
    assert [(one.closure, one.number) for one in outcome.copies] == [(one.closure, one.number) for one in last[:-1]]
    assert (Problem.PRINTED_TWICE in outcome.warnings) is (made > 1)
    assert made == (1 if kind == "void" or accident.startswith("la seconda") else 3 if accident == "tre volte" else 2)


@every_maker
def test_the_extra_copy_can_be_voided(maker):
    counter, _ = _prepared(maker)
    counter.register.fail(RegisterFault.RESENT)
    outcome = counter.run(Operation.sell(dinner()))
    [copy] = outcome.copies
    takings = counter.register.till.takings
    voided = counter.run(Operation.void(OriginalReceipt(copy.closure, copy.number, TODAY), dinner()))
    assert voided.done and not voided.copies
    assert counter.register.till.voids == outcome.amount * 100 and counter.register.till.takings == takings
    kept = Operation.void(OriginalReceipt(outcome.document.closure, outcome.document.number, TODAY), dinner())
    assert counter.run(kept).done, "l'originale è rimasto valido"


@every_maker
def test_a_receipt_that_came_out_once_has_no_copies(maker):
    """Con i contanti arrotondati, un omaggio, un importo piccolo, e una vendita uguale appena prima."""
    counter, _ = _prepared(maker)
    for price, method in (("10.00", "cash"), ("10.02", "cash"), ("0.05", "card"), ("0.01", "card"), ("10.00", "card")):
        outcome = counter.run(Operation.sell(one_line(price, method)))
        assert outcome.done and not outcome.copies and Problem.PRINTED_TWICE not in outcome.warnings, price
    assert counter.run(Operation.sell(dinner(discount="3.00"))).copies == ()


@pytest.mark.parametrize(("before", "now", "amount", "how_many"), [
    ("20.80", "30.80", "10.00", 1), ("20.80", "40.80", "10.00", 2), ("0.00", "30.00", "10.00", 3),
    # Dove il totale segue l'arrotondamento dei contanti, 10,02 vale 10,00.
    ("0.00", "10.00", "10.02", 1), ("0.00", "20.00", "10.02", 2), ("0.00", "19.96", "10.00", 2),
    # Non torna, o non si è mosso, o non si può dire.
    ("0.00", "15.00", "10.00", 0), ("0.00", "41.70", "10.00", 0), ("5.00", "5.00", "10.00", 0),
    ("9.00", "0.00", "10.00", 0), (None, "10.00", "10.00", 0), ("0.00", None, "10.00", 0),
    ("0.00", "10.00", None, 0), ("0.00", "10.00", "0.00", 0)])
def test_how_many_documents_moved_the_total(before, now, amount, how_many):
    assert _how_many_moved(*(None if one is None else Decimal(one) for one in (before, now, amount))) == how_many


@every_maker
def test_a_sale_made_on_the_keyboard_meanwhile_is_not_a_copy(maker):
    def and_another_one(register, request):
        answer = register.answer(request, register.till.now)
        RegisterJob(register.settings, Operation.sell(one_line("31.70"))).run_sync(register.answer)
        return answer

    counter, _ = _prepared(maker)
    counter.run(Operation.sell(dinner()))
    acting = counter.steps.index("sale")
    counter, _ = _prepared(maker)
    counter.tampers[acting] = and_another_one
    outcome = counter.run(Operation.sell(dinner()))
    assert outcome.done and not outcome.copies and Problem.PRINTED_TWICE not in outcome.warnings


@every_maker
def test_a_request_that_never_left_did_nothing(maker):
    """Lo dice chi porta, non il registratore: non serve andare a guardare, e non sarebbe raggiungibile."""
    counter, _ = _prepared(maker)
    counter.run(Operation.sell(dinner()))
    acting = counter.steps.index("sale")
    counter, _ = _prepared(maker)
    counter.tampers = dict.fromkeys(range(acting, acting + 80), lambda register, request: RegisterAnswer.not_sent("prova"))
    outcome = counter.run(Operation.sell(dinner()))
    assert outcome.repeatable and outcome.problem is Problem.NOT_REACHABLE, outcome


@every_maker
def test_who_does_not_resend_asks_nothing_more(maker):
    """Il controllo costa una lettura: la fa solo chi porta da un browser."""
    steady, _ = _prepared(maker, resends=False)
    steady.run(Operation.sell(dinner()))
    careful, _ = _prepared(maker)
    careful.run(Operation.sell(dinner()))
    assert len(careful.requests) == len(steady.requests) + 1
    assert careful.requests[-1].acts is False


@every_maker
def test_the_receipt_stands_when_the_check_cannot_be_made(maker):
    counter, _ = _prepared(maker)
    counter.run(Operation.sell(dinner()))
    check = len(counter.requests) - 1
    counter, _ = _prepared(maker)
    counter.tampers = dict.fromkeys(range(check, check + 9), lambda register, request: RegisterAnswer.not_sent("prova"))
    outcome = counter.run(Operation.sell(dinner()))
    assert outcome.done and outcome.document.number and not outcome.copies


@every_maker
def test_an_uncertain_one_that_came_out_twice_is_settled_with_its_copy(maker):
    counter, _ = _prepared(maker)
    counter.run(Operation.sell(dinner()))
    acting = counter.steps.index("sale")
    counter, _ = _prepared(maker)
    gone = dict.fromkeys(range(acting + 1, acting + 80), lambda register, request: RegisterAnswer.not_sent("prova"))
    counter.tampers = {acting: _again_and_lost, **gone}
    outcome = counter.run(Operation.sell(dinner()))
    assert outcome.unknown
    counter.tampers = {}
    settled = counter.run(Operation.settle(outcome))
    assert settled.done and len(settled.copies) == 1
    assert settled.copies[0].number == settled.document.number - 1


@every_maker
def test_a_busy_answer_does_not_print_again(maker):
    """Chi non rimanda aspetta e riprova da sé. Per un browser «occupato» può voler dire «sto stampando il tuo»."""
    for resends in (False, True):
        counter, _ = _prepared(maker, resends=resends)
        counter.run(Operation.sell(dinner()))
        acting = counter.steps.index("sale")
        counter, _ = _prepared(maker, resends=resends)
        counter.tampers[acting] = lambda register, request: RegisterAnswer(
            200, pretend._LANGUAGES[register.maker].busy(register.till))
        outcome = counter.run(Operation.sell(dinner()))
        if resends:
            assert outcome.repeatable and outcome.problem is Problem.BUSY, outcome
        else:
            assert outcome.done
        assert counter.steps.count("sale") == (1 if resends else 2)


@every_maker
def test_the_drawer_waits_for_a_busy_register_all_the_same(maker):
    """Aprirlo due volte non conta due volte."""
    counter, _ = _prepared(maker)
    counter.register.fail(RegisterFault.BUSY, RegisterFault.BUSY)
    assert counter.run(Operation.open_drawer()).done


@pytest.mark.parametrize("maker", [Maker.EPSON, Maker.RCH], ids=lambda one: one.value)
def test_cash_moved_while_busy_is_not_moved_again(maker):
    counter, _ = _prepared(maker)
    counter.run(Operation.cash_in("50.00"))
    acting = counter.steps.index("cash_in")
    counter, _ = _prepared(maker)
    counter.tampers[acting] = _once_then_busy
    outcome = counter.run(Operation.cash_in("50.00"))
    assert outcome.unknown and counter.steps.count("cash_in") == 1


@every_maker
def test_it_is_remembered_when_the_job_is_picked_up_again(maker):
    counter, _ = _prepared(maker)
    register = counter.register
    job = RegisterJob(register.settings, Operation.sell(dinner()), at=counter.now, resends=True)
    while job.pending.step != "sale":
        job.answer(counter(job.pending))
    saved = json.loads(json.dumps(job.to_dict()))
    assert saved["resends"] is True
    resumed = RegisterJob.from_dict(saved, register.settings)
    register.fail(RegisterFault.RESENT)
    outcome = resumed.run_sync(counter, sleep=lambda seconds: None)
    assert outcome.done and len(outcome.copies) == 1
    del saved["resends"]
    assert RegisterJob.from_dict(saved, register.settings).resends is False, "salvata da una versione precedente"


def test_copies_survive_json_and_an_older_outcome_has_none():
    counter, _ = _prepared(Maker.EPSON)
    counter.register.fail(RegisterFault.RESENT)
    outcome = counter.run(Operation.sell(dinner()))
    plain = outcome.to_dict()
    assert plain["copies"][0]["number"] == outcome.document.number - 1
    assert Outcome.from_dict(plain) == outcome
    del plain["copies"]
    assert Outcome.from_dict(plain).copies == ()

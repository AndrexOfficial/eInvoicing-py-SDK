"""Un'operazione passo per passo: salvata, ripresa, e con le risposte che arrivano due volte."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime

import pytest
from register_tools import MAKERS, NOW, dinner, one_line, till

from einvoice import ValidationError
from einvoice.registers import (
    Maker,
    Operation,
    OutcomeState,
    Problem,
    RegisterAnswer,
    RegisterFault,
    RegisterJob,
    RegisterRequest,
    RegisterSettings,
    SimulatedRegister,
)

each_maker = pytest.mark.parametrize("maker", MAKERS, ids=lambda one: one.value)


def _through_json(value):
    return json.loads(json.dumps(value))


@each_maker
def test_a_job_can_be_resumed_after_every_answer(maker):
    """Il server può riavviarsi fra una richiesta e l'altra: il giro continua e non si ripete niente."""
    register = SimulatedRegister(maker)
    settings = register.settings
    job, turns = RegisterJob(settings, Operation.sell(dinner()), at=NOW), 0
    while job.pending is not None:
        job.sent()
        job = RegisterJob.from_dict(_through_json(job.to_dict()), settings)
        assert job.in_flight and job.turn == turns
        request = RegisterRequest.from_dict(_through_json(job.pending.to_dict()))
        assert request == replace(job.pending, headers=dict(job.pending.headers))
        answer = RegisterAnswer.from_dict(_through_json(register.answer(request, NOW).to_dict()))
        assert job.answer(answer, turn=turns)
        turns += 1
        job = RegisterJob.from_dict(_through_json(job.to_dict()), settings)
    assert job.outcome.done and len(register.till.journal) == 1


@each_maker
def test_an_answer_delivered_twice_counts_once(maker):
    register = SimulatedRegister(maker)
    job = RegisterJob(register.settings, Operation.sell(dinner()), at=NOW)
    while job.pending is not None:
        turn, answer = job.turn, register.answer(job.pending, NOW)
        assert job.answer(answer, turn=turn) is True
        assert job.answer(answer, turn=turn) is False
    with pytest.raises(ValidationError, match="non è ancora stata fatta"):
        job.answer(RegisterAnswer(200), turn=job.turn + 3)
    with pytest.raises(ValidationError, match="già conclusa"):
        job.sent()
    assert job.outcome.done and len(register.till.journal) == 1


def test_who_was_carrying_disappears():
    register = SimulatedRegister(Maker.EPSON)
    job = RegisterJob(register.settings, Operation.sell(dinner()), at=NOW)
    while job.pending.step != "sale":
        job.answer(register.answer(job.pending, NOW))
    assert not job.acted
    # Mai partita: si può ripetere. Partita: si va a guardare.
    before = RegisterJob.from_dict(job.to_dict(), register.settings)
    before.abandon("page closed")
    assert before.outcome.state is OutcomeState.NOT_DONE and before.outcome.problem is Problem.NOT_REACHABLE
    job.sent()
    assert job.acted
    job.abandon("page closed")
    assert job.pending is not None and job.outcome is None and job.pending.step == "state"


def test_settings_changed_in_the_middle():
    """Se le domande non sono più le stesse non si inventa come continuare."""
    register = SimulatedRegister(Maker.EPSON)
    job = RegisterJob(register.settings, Operation.sell(dinner()), at=NOW)
    while job.pending.step != "sale":
        job.answer(register.answer(job.pending, NOW))
    other = replace(register.settings, operator=2)
    lost = RegisterJob.from_dict(job.to_dict(), other)
    assert lost.pending is None and lost.outcome.state is OutcomeState.NOT_DONE
    assert lost.outcome.problem is Problem.INTERRUPTED
    job.sent()
    lost = RegisterJob.from_dict(job.to_dict(), other)
    assert lost.outcome.unknown and lost.outcome.problem is Problem.ANSWER_LOST and lost.outcome.operation == "sale"


def test_a_saved_job_keeps_no_command():
    """In un database restano le impronte dei comandi, non i comandi: dentro c'è il codice fiscale di chi compra."""
    register = SimulatedRegister(Maker.EPSON)
    job = RegisterJob(register.settings, Operation.check(), at=NOW)
    job.sent()
    step = job.to_dict()["steps"][0]
    assert set(step) == {"name", "digest", "acts", "answer"} and len(step["digest"]) == 32


@each_maker
def test_run_saves_before_and_after_every_delivery(maker):
    register, saved, slept = SimulatedRegister(maker), [], []

    async def keep(job):
        saved.append((job.turn, job.in_flight))

    async def rest(seconds):
        slept.append(seconds)

    register.fail(RegisterFault.BUSY)
    job = RegisterJob(register.settings, Operation.sell(one_line()))
    outcome = asyncio.run(job.run(register.carry, keep=keep, sleep=rest))
    assert outcome.done and slept == [2.0]
    assert saved == [(n // 2 + n % 2, n % 2 == 0) for n in range(len(saved))]
    # Una funzione qualunque va bene come una coroutine.
    count = []
    again = RegisterJob(register.settings, Operation.check())
    asyncio.run(again.run(register.carry, keep=lambda job: count.append(job.turn)))
    assert len(count) == 2 * again.turn


def test_a_broken_save_is_told():
    settings = RegisterSettings(Maker.RCH)
    for wrong in ({}, {"at": "2027-01-11T10:25:00"}, {"at": "ieri", "operation": {"kind": "check"}},
                  {"operation": {"kind": "check"}}, {"at": "2027-01-11T10:25:00", "operation": {"kind": "boh"}}):
        with pytest.raises((ValidationError, KeyError)):
            RegisterJob.from_dict(wrong, settings)


@each_maker
def test_garbage_from_whoever_carries_never_raises(maker):
    """La risposta può arrivare da una pagina web: qualunque cosa ci sia dentro, si legge o si rifiuta."""
    for body in ("", "<", "<a/>", "<!DOCTYPE x [<!ENTITY a 'b'>]><x>&a;</x>", "\x00\x01", "{}", "<Service/>",
                 '<response success="true"/>', '<response success="maybe" status="abc"/>', "<Service><Request/></Service>",
                 "<Service><Request><errorCode>zero</errorCode></Request></Service>", "é" * 10000):
        for status in (200, 204, 302, 400, 401, 404, 500, 0, -5):
            for operation in (Operation.sell(dinner()), Operation.check(), Operation.z_report()):
                job = RegisterJob(RegisterSettings(maker, departments=SimulatedRegister(maker).settings.departments),
                                  operation, at=NOW)
                outcome = job.run_sync(lambda request, s=status, b=body: RegisterAnswer(s, b), sleep=lambda _: None)
                assert not outcome.done or operation.kind.value == "check", (status, body[:30], outcome)


def test_answers_from_outside_are_read_by_type():
    for wrong in ({"status": "duecento"}, {"failure": "boh"}, {"status": 200, "body": ["x"]}, []):
        with pytest.raises(ValidationError):
            RegisterAnswer.from_dict(wrong)
    assert RegisterAnswer.from_dict({}).failure.value == "lost"
    long = RegisterAnswer.from_dict({"status": 200, "body": "x" * 600_000, "detail": "y" * 900})
    assert len(long.body) == 512 * 1024 and len(long.detail) == 200


def test_the_simulated_register_remembers():
    register = SimulatedRegister(Maker.RCH)
    counter = till(Maker.RCH)
    counter.register = register
    counter.run(Operation.sell(dinner()))
    register.fail("lost_after", RegisterFault.BUSY)
    again = SimulatedRegister.from_dict(_through_json(register.to_dict()))
    assert again.to_dict() == register.to_dict() and again.faults == register.faults
    assert again.till.journal[0].total == 2440
    counter.register = again
    assert counter.run(Operation.sell(dinner())).document.reference == "0001-0002"
    with pytest.raises(ValidationError):
        register.fail("meteorite")
    with pytest.raises(ValidationError):
        SimulatedRegister("olivetti")
    assert register.answer(RegisterRequest("/altro", "")).status == 404
    assert isinstance(register.till.now, datetime)

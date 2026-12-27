"""L'AEAT simulata: risposte secondo i suoi schemi, controlli sui registri veri."""
from __future__ import annotations

import copy
import dataclasses
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from lxml import etree
from sim_tools import adapter, run, sale_for

from einvoice.errors import OutcomeUnknown, ProviderUnreachable
from einvoice.mock import MockClock
from einvoice.simulator import is_simulated_id, simulated_wire
from einvoice.verifactu import (
    FlowControl,
    InvoiceId,
    PreviousRecord,
    TaxLine,
    VerifactuFault,
    build_submission,
    cancellation_record,
    fingerprint,
    soap_envelope,
)
from test_verifactu import AT, RESPONSE_SCHEMA, SOFTWARE, SUBMISSIONS, _record, assert_valid

NIF = "89890001K"
NOW = AT + timedelta(minutes=5)


def _wire(scenario="auto", **options):
    options.setdefault("clock", MockClock(NOW))
    return simulated_wire("verifactu", scenario=scenario, **options)


def _message(*records, nif: str = NIF) -> bytes:
    return build_submission(records, taxpayer_name="Restaurante El Sol SL", taxpayer_nif=nif)


def _send(wire, *records):
    return run(adapter("verifactu", wire=wire).send(_message(*records)))


def _codes(answer) -> list[tuple[str, int | None]]:
    return [(line.status, line.error_code) for line in answer.records]


def _payload(exchange) -> bytes:
    """La risposta dentro ``soap:Body``, com'è passata sul filo."""
    body = etree.fromstring(exchange.response_body).find("{*}Body")
    return etree.tostring(body[0])


def _signed(record, **changes):
    """Il registro cambiato, con la ``Huella`` giusta per ciò che ora dice."""
    changed = dataclasses.replace(record, **changes)
    return dataclasses.replace(changed, fingerprint=fingerprint(changed))


# ── le risposte rispettano lo schema ───────────────────────────────────────


@pytest.mark.parametrize("case", sorted(SUBMISSIONS))
def test_the_answer_to_every_kind_of_record_passes_the_official_schema(case):
    wire = _wire()
    answer = _send(wire, *SUBMISSIONS[case]())
    assert_valid(_payload(wire.log.exchanges[-1]), RESPONSE_SCHEMA)
    assert len(answer.records) == len(SUBMISSIONS[case]())


@pytest.mark.parametrize("scenario", ["auto", "duplicate", "rejected", "rejected:1104", "rejected:2000",
                                      "rejected:1104,2005"])
def test_the_answer_of_every_outcome_passes_the_official_schema(scenario):
    wire = _wire(scenario)
    first = _record(number="A-1")
    _send(wire, first, _record(number="A-2", previous=first.link))
    assert_valid(_payload(wire.log.exchanges[-1]), RESPONSE_SCHEMA)


def test_an_accepted_message_says_who_when_and_how_long_to_wait():
    wire = _wire()
    answer = _send(wire, _record())
    assert (answer.status, answer.wait_seconds, answer.presenter_nif) == ("Correcto", 60, NIF)
    assert answer.submitted_at == NOW
    assert is_simulated_id(answer.csv)
    assert _codes(answer) == [("Correcto", None)]


# ── i controlli ────────────────────────────────────────────────────────────


FIRST = _record(number="A-1")
#: Codice → il registro che lo fa scattare. I 2000 lo accettano con errori.
WRONG = {
    1112: lambda: dataclasses.replace(
        FIRST, invoice=InvoiceId(NIF, "A-1", NOW.date() + timedelta(days=1))),
    2000: lambda: dataclasses.replace(FIRST, fingerprint="0" * 64),
    2002: lambda: _signed(FIRST, previous=PreviousRecord(FIRST.invoice, "ABC")),
    2003: lambda: _signed(FIRST, previous=PreviousRecord(FIRST.invoice, "z" * 64)),
    2004: lambda: _signed(FIRST, generated_at=NOW + timedelta(seconds=61)),
    2005: lambda: _signed(FIRST, total_amount=FIRST.total_amount + Decimal("10.01")),
    2006: lambda: _signed(FIRST, total_tax=FIRST.total_tax + Decimal("10.01")),
    3002: lambda: _signed(FIRST, amendment=True),
}


@pytest.mark.parametrize("code", sorted(WRONG))
def test_a_wrong_record_gets_the_code_of_the_aeat(code):
    answer = _send(_wire(), WRONG[code]())
    status = "AceptadoConErrores" if 2000 <= code < 3000 else "Incorrecto"
    assert _codes(answer) == [(status, code)]
    assert answer.records[0].accepted is (status != "Incorrecto")


@pytest.mark.parametrize(("change", "margin"), [
    ("total_amount", Decimal("10.00")), ("total_tax", Decimal("10.00")), ("total_tax", Decimal("-10.00")),
])
def test_the_totals_have_the_published_margin(change, margin):
    record = _signed(FIRST, **{change: getattr(FIRST, change) + margin})
    assert _codes(_send(_wire(), record)) == [("Correcto", None)]


def test_the_totals_of_the_exempted_regimes_are_not_compared():
    margin_scheme = TaxLine(base=Decimal("100"), rate=Decimal("21"), amount=Decimal("21"), regime="03")
    record = _signed(FIRST, breakdown=(margin_scheme,), total_amount=Decimal("500"))
    assert _codes(_send(_wire(), record)) == [("Correcto", None)]


def test_a_record_of_somebody_else_is_refused():
    """``build_submission`` se ne accorge da sé: qui il messaggio lo scrive qualcun altro."""
    wire = _wire()
    other = _message(FIRST).replace(b"<sum1:NIF>89890001K", b"<sum1:NIF>B12345674", 1)
    assert other != _message(FIRST)
    answer = run(adapter("verifactu", wire=wire).send(other))
    assert _codes(answer) == [("Incorrecto", 1108)]


def test_a_refused_record_leaves_no_trace_and_an_accepted_one_does():
    wire = _wire()
    assert _codes(_send(wire, WRONG[1112]())) == [("Incorrecto", 1112)]
    assert _codes(_send(wire, FIRST)) == [("Correcto", None)]
    assert _codes(_send(wire, FIRST)) == [("Incorrecto", 3000)]
    assert [document.rejected for document in wire.documents] == [True, False, True]


def test_the_chain_of_a_system_starts_only_once():
    wire = _wire()
    _send(wire, FIRST)
    again, chained = _record(number="A-2"), _record(number="A-3", previous=FIRST.link)
    assert _codes(_send(wire, again, chained)) == [("AceptadoConErrores", 2007), ("Correcto", None)]


def test_two_installations_have_two_chains():
    wire = _wire()
    till = dataclasses.replace(SOFTWARE, installation_number="384")
    _send(wire, FIRST)
    assert _codes(_send(wire, _record(number="A-2", software=till))) == [("Correcto", None)]


def test_a_record_that_points_to_itself_is_accepted_with_an_error():
    """La 2008 non si può costruire con una ``Huella`` giusta: la si chiede per nome."""
    assert _codes(_send(_wire("rejected:2008"), FIRST)) == [("AceptadoConErrores", 2008)]


def test_a_cancellation_needs_the_record_it_cancels():
    wire = _wire()
    cancel = cancellation_record(FIRST.invoice, previous=FIRST.link, software=SOFTWARE, generated_at=NOW)
    assert _codes(_send(wire, cancel)) == [("Incorrecto", 3002)]
    _send(wire, FIRST)
    answer = _send(wire, cancel)
    assert (answer.records[0].operation, _codes(answer)) == ("Anulacion", [("Correcto", None)])
    again = _send(wire, FIRST).records[0]
    assert (again.error_code, again.duplicate_status) == (3000, "Anulada")


# ── inviare di nuovo ───────────────────────────────────────────────────────


def test_after_a_lost_answer_the_same_record_is_recognised():
    """Il caso per cui l'adattatore dice di rimandare: un registro solo, accettato."""
    wire = _wire("timeout_after*1")
    transport = adapter("verifactu", wire=wire)
    sale = sale_for("verifactu")
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(*sale))
    again = run(transport.transmit(*sale))
    assert again.status == "accepted"
    line = again.raw["records"][0]
    assert (line["error_code"], line["duplicate_status"]) == (3000, "Correcta")
    assert is_simulated_id(wire.documents[0].key)
    assert [document.rejected for document in wire.documents] == [False, True]


def test_a_duplicate_names_the_request_that_brought_the_first():
    wire = _wire()
    _send(wire, FIRST)
    ticket = _send(wire, FIRST).records[0].duplicate_request_id
    assert ticket
    assert _send(wire, FIRST).records[0].duplicate_request_id == ticket


def test_the_time_to_wait_is_noted_when_nobody_waits():
    clock = MockClock(NOW)
    wire = _wire(clock=clock, extra={"wait_seconds": 90})
    flow, chain = FlowControl(), None
    for number, pause in (("A-1", 0), ("A-2", 60), ("A-3", 90)):
        clock.advance(seconds=pause)
        record = _record(number=number, previous=chain)
        chain = record.link
        flow.sent(clock(), _send(wire, record))
    assert flow.wait_seconds == 90
    assert [document.notes["too_early"] for document in wire.documents] == [False, True, False]


# ── messaggi respinti per intero ───────────────────────────────────────────


@pytest.mark.parametrize(("code", "retryable"), [(4104, False), (4112, False), (3501, True), (4134, True)])
def test_a_fault_refuses_everything(code, retryable):
    wire = _wire([f"rejected:{code}", "auto"])
    with pytest.raises(VerifactuFault) as caught:
        _send(wire, FIRST)
    assert (caught.value.code, caught.value.retryable) == (code, retryable)
    assert not wire.documents
    assert _codes(_send(wire, FIRST)) == [("Correcto", None)]


def test_the_certificate_is_refused_as_the_aeat_does():
    with pytest.raises(VerifactuFault) as caught:
        _send(_wire("bad_credentials"), FIRST)
    assert caught.value.code == 4112
    with pytest.raises(ProviderUnreachable):
        _send(_wire("expired_token"), FIRST)


def _post(wire, body: bytes, method: str = "POST") -> httpx.Response:
    async def go() -> httpx.Response:
        async with wire.http(timeout=5) as client:
            return await client.request(
                method, "https://prewww1.aeat.es.simulator.invalid/wlpl/TIKE-CONT/ws/SistemaFacturacion/"
                "VerifactuSOAP", content=body or None, headers={"Content-Type": "text/xml"})
    return run(go())


@pytest.mark.parametrize(("body", "method", "code"), [
    (b"", "GET", 4135), (b"<non-chiuso", "POST", 4103), (soap_envelope(b"<altro/>"), "POST", 4102),
])
def test_what_is_not_a_message_is_a_fault(body, method, code):
    response = _post(_wire(), body, method)
    assert response.status_code == 500
    assert f"Codigo[{code}]".encode() in response.content


def test_a_message_carries_at_most_a_thousand_records():
    message = etree.fromstring(_message(FIRST))
    holder = message.find("{*}RegistroFactura")
    message.extend(copy.deepcopy(holder) for _ in range(1000))
    assert b"Codigo[4113]" in _post(_wire(), soap_envelope(etree.tostring(message))).content


# ── il giorno ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("now", "today"), [
    (datetime(2026, 12, 26, 23, 30, tzinfo=UTC), date(2026, 12, 27)),
    (datetime(2027, 7, 1, 22, 30, tzinfo=UTC), date(2027, 7, 2)),
])
def test_an_invoice_of_today_sent_after_midnight_in_spain_is_accepted(now, today):
    def outcome(day):
        record = _signed(FIRST, invoice=InvoiceId(NIF, "A-1", day), generated_at=now)
        return _codes(_send(_wire(clock=MockClock(now)), record))

    assert outcome(today) == [("Correcto", None)]
    assert outcome(today + timedelta(days=1)) == [("Incorrecto", 1112)]

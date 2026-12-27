"""SABIS simulata, con l'adattatore di produzione davanti e i codici della specifica.

Le pagine sono in ``test_adapter_sabis.py``, lette il 2026-12-26.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import pytest
from test_adapter_sabis import BUYER, NOON, SELLER, bill, run

from einvoice import DocumentType, LineItem, Party
from einvoice.errors import CredentialsRejected, DocumentRejected, OutcomeUnknown, RateLimited
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.simulator.model import SimRequest
from einvoice.transport import transport_for_provider

YESTERDAY = date(2026, 12, 25)


def _simulated(scenario: Any = "auto", **options: Any) -> tuple[Any, Any]:
    wire = simulated_wire("sabis", scenario=scenario, **{"clock": MockClock(NOON), **options})
    return transport_for_provider("sabis", wire=wire), wire


def _ask(wire: Any, method: str, path: str, asked: Any = None, token: str = "") -> tuple[int, Any]:
    """Una richiesta scritta a mano: lo stato HTTP e il corpo."""
    headers = {"Authorization": f"Bearer {token}"} if token else {"Authorization": "Basic YTpi"}
    answer = wire.provider.handle(SimRequest.build(
        method, f"https://api.sabis.nbfc.lt/api/{path}", {**headers, "Content-Type": "application/json"},
        json.dumps(asked).encode() if asked is not None else b""))
    return answer.status, json.loads(answer.body) if answer.body else None


def _token(wire: Any) -> str:
    return _ask(wire, "POST", "auth")[1]["access_token"]


@pytest.mark.parametrize("scenario, status, word", [
    ("auto", "delivered", "PROVIDED"), ("accepted", "accepted", "ACCEPTED"), ("paid", "accepted", "PAYDED"),
    ("refused", "rejected", "REJECTED"), ("rejected", "rejected", "REJECTED"), ("not_delivered", "delivered", "PROVIDED")])
def test_every_end_of_an_invoice(scenario, status, word):
    transport, wire = _simulated(scenario)
    sent = run(transport.transmit(*bill()))
    read = run(transport.fetch_status(sent.provider_id))
    assert (read.status, read.sdi_status) == (status, word)
    assert (read.message is not None) is (word == "REJECTED"), "SABIS vuole la nota con un rifiuto"
    assert [one.operation for one in wire.log] == ["auth", "send", "status"]
    listed, = run(transport.fetch_statuses(since=YESTERDAY))
    assert (listed.provider_id, listed.status) == (sent.provider_id, status)


@pytest.mark.parametrize("scenario, changes, code, why", [
    ("unknown_recipient", {}, "SB103BR031009B", "non c'è un ente"),
    ("rejected:SB103BR031012B", {}, "SB103BR031012B", "contratto"),
    ("auto", {"payments": []}, None, "BR-CO-25"),
    ("auto", {"lines": [LineItem(f"Prekė {n}", 1, 10, 21) for n in range(301)]}, "SB103BR031019B", "300 righe")])
def test_what_sabis_refuses_at_once(scenario, changes, code, why):
    """Riceve un 400 e non resta registrata: non c'è negli elenchi, e il suo numero è libero."""
    transport, _ = _simulated([scenario, "auto"])
    with pytest.raises(DocumentRejected, match=why) as refused:
        run(transport.transmit(*bill(**changes)))
    assert refused.value.code == code
    assert run(transport.fetch_statuses(since=YESTERDAY)) == []
    assert run(transport.transmit(*bill())).provider_id


def test_the_same_number_twice():
    """§2.2.2.5: ``031035`` se è la stessa fattura, ``031008`` se nell'anno quel numero c'è già."""
    transport, _ = _simulated()
    first = run(transport.transmit(*bill()))
    for changes, code in (({}, "SB103BR031035B"), ({"date": date(2024, 9, 1)}, "SB103BR031008B")):
        with pytest.raises(DocumentRejected) as refused:
            run(transport.transmit(*bill(**changes)))
        assert refused.value.code == code
    assert run(transport.transmit(*bill(date=date(2025, 1, 2)))).provider_id != first.provider_id
    other = replace(SELLER, name="Kita UAB", registration_number="111111111")
    assert run(transport.transmit(*bill(seller=other))).provider_id
    run(transport.cancel(first.provider_id, "Klaida"))
    assert run(transport.transmit(*bill())).provider_id != first.provider_id


def test_the_round_of_an_invoice_to_correct():
    """L'ente la restituisce, chi l'ha emessa la corregge, e resta la stessa."""
    transport, wire = _simulated(["auto", "auto", "accepted"])
    uid = run(transport.transmit(*bill())).provider_id
    with pytest.raises(DocumentRejected) as early:
        run(transport.send_corrected(*bill(), uid))
    assert early.value.code == "SB103BR031093B"
    run(transport.send_response(uid, "under_query", reason="Neteisinga suma"))
    told = run(transport.fetch_status(uid))
    assert (told.status, told.sdi_status) == ("rejected", "RETURNED_TO_SUPPLIER")
    assert told.message.startswith("Neteisinga suma. ")
    corrected = bill(lines=[LineItem("Prekės", 6, 400, 21)])
    assert run(transport.send_corrected(*corrected, uid)).provider_id == uid
    after = run(transport.fetch_status(uid))
    assert (after.status, [one["state"] for one in after.raw["dataStates"]]) == ("accepted", [
        "PROVIDED", "RETURNED_TO_SUPPLIER", "PROVIDED", "CHECKED", "ACCEPTED"])
    assert wire.documents[0].content == corrected[0].content and len(wire.documents) == 1


@pytest.mark.parametrize("uid, changes, code", [
    ("SIM-altra", {}, "SB103BR031036B"), (None, {
        "document_type": DocumentType.CREDIT_NOTE, "payment_terms_note": "Pagal sutartį"}, "SB103BR031100B")])
def test_a_correction_of_something_else(uid, changes, code):
    transport, _ = _simulated()
    sent = run(transport.transmit(*bill())).provider_id
    run(transport.send_response(sent, "under_query", reason="?"))
    with pytest.raises(DocumentRejected) as refused:
        run(transport.send_corrected(*bill(**changes), uid or sent))
    assert refused.value.code == code


def test_an_answer_lost_in_the_simulator():
    for scenario, state in (("timeout_after", "received"), ("timeout_before", "not_received")):
        transport, wire = _simulated(scenario)
        with pytest.raises(OutcomeUnknown) as unknown:
            run(transport.transmit(*bill()))
        found = run(transport.recover(*bill(), raw=unknown.value.raw))
        assert found.state == state
        sent = found.result or run(transport.resend(*bill(), raw=unknown.value.raw))
        assert run(transport.fetch_status(sent.provider_id)).status == "delivered" and len(wire.documents) == 1


def test_a_correction_lost_on_the_way():
    for scenario in ("timeout_after", "timeout_before"):
        transport, wire = _simulated(["auto", scenario])
        uid = run(transport.transmit(*bill())).provider_id
        run(transport.send_response(uid, "under_query", reason="?"))
        with pytest.raises(OutcomeUnknown) as unknown:
            run(transport.send_corrected(*bill(), uid))
        assert run(transport.resend(*bill(), raw=unknown.value.raw)).provider_id == uid
        states = [one["state"] for one in run(transport.fetch_status(uid)).raw["dataStates"]]
        assert states == ["PROVIDED", "RETURNED_TO_SUPPLIER", "PROVIDED"] and len(wire.documents) == 1


def test_the_pauses_between_two_lists():
    """Dieci minuti per le fatture, cinque per gli stati, contati a parte."""
    clock = MockClock(NOON)
    transport, _ = _simulated(provider_limits=True, clock=clock)
    run(transport.list_received())
    run(transport.fetch_statuses(since=YESTERDAY))
    clock.advance(timedelta(minutes=6))
    run(transport.fetch_statuses(since=YESTERDAY))
    with pytest.raises(RateLimited) as refused:
        run(transport.list_received())
    assert refused.value.retry_after == 600
    clock.advance(timedelta(minutes=5))
    run(transport.list_received())


def test_what_arrives_and_what_the_institution_says():
    transport, wire = _simulated()
    page = run(transport.list_received())
    assert [one.provider_id for one in page.documents] == [one.key for one in wire.arrivals]
    first = page.documents[0]
    assert first.content == wire.arrivals[0].content and first.number == first.invoices()[0].number
    assert run(transport.fetch_received(first.provider_id)).content == first.content
    run(transport.send_response(first.provider_id, "refused", reason="Dublikatas"))
    again = run(transport.fetch_received(first.provider_id))
    assert [(one["state"], one.get("note")) for one in again.raw["dataStates"]] == [
        ("PROVIDED", None), ("REJECTED", "Dublikatas")]
    assert run(transport.list_received(since=NOON)).documents == []


def test_a_message_says_what_the_real_sabis_would_miss():
    """Il simulatore non ha i registri: ciò che manca lo dice il messaggio, che in produzione non c'è."""
    transport, _ = _simulated()
    # La scadenza di una nota di credito in UBL non c'è: servono i termini di pagamento.
    bare = bill(references=[], buyer=Party(name="Ministerija", vat_number="LT111222333", country_code="LT",
                                           address=SELLER.address), document_type=DocumentType.CREDIT_NOTE,
                payment_terms_note="Pagal sutartį")
    message = run(transport.transmit(*bare)).message
    for why in ("numero del contratto", "chi compra è senza codice", "quale fattura corregge"):
        assert why in message
    assert "chi emette" not in message


# ── richieste scritte a mano ───────────────────────────────────────────────

XML = bill()[0].content.decode()
MARK = {"state": "ACCEPTED", "date": "2026-12-26T13:00:00.000+02:00"}


@pytest.mark.parametrize("method, path, asked, status", [
    ("POST", "invoices", {"eInvoice": XML}, 200),
    ("POST", "invoices", {"eInvoice": "PEludm9pY2U+"}, 400),
    ("POST", "invoices", {"eInvoice": bill("cii")[0].content.decode()}, 400),
    ("POST", "invoices", {}, 400),
    ("GET", "invoices/SIM-altra", None, 400),
    ("GET", "invoices/changes?state=PROVIDED&partyType=SUPPLIER", None, 400),
    ("GET", "invoice-states?date=ieri&partyType=SUPPLIER", None, 400),
    ("POST", "invoice-states", {"items": []}, 400),
    ("POST", "invoice-states", {"items": [{"invoiceUID": "SIM-altra", "dataStates": [MARK]}]}, 400),
    ("POST", "invoice-states", {"items": [{"invoiceUID": "SIM-IN-20261225", "dataStates": [MARK]}]}, 200),
    ("POST", "invoice-supplier-states", {"items": [{"invoiceUID": "SIM-IN-20261225", "dataStates": [MARK]}]}, 400),
    *(("POST", "invoice-states", {"items": [{"invoiceUID": "SIM-IN-20261225", "dataStates": [{**MARK, **wrong}]}]}, 400)
      for wrong in ({"state": "PAID"}, {"state": "REJECTED"}, {"date": "2026-12-26"}, {"date": ""}, {"note": "x" * 501})),
])
def test_the_simulator_refuses_what_sabis_would_refuse(method, path, asked, status):
    wire = _simulated()[1]
    answered, body = _ask(wire, method, path, asked, _token(wire))
    assert answered == status
    if status == 400:
        assert all("errorText" in one for one in body), "Array of: Error (§2.3)"


def test_an_institution_without_a_vat_number_needs_its_electronic_address():
    """§2.5: l'indirizzo è obbligatorio, ``9937`` con la partita IVA o ``0200`` col codice."""
    body = replace(BUYER, vat_number=None)
    transport, _ = _simulated(["auto", "auto"])
    with pytest.raises(DocumentRejected, match="PEPPOL-EN16931-R010"):
        run(transport.transmit(*bill(buyer=body)))
    assert run(transport.transmit(*bill(buyer=replace(body, endpoint_scheme="0200", endpoint_id="304768872"))))


def test_the_simulator_wants_the_token():
    """Con ID e codice si entra soltanto: a ogni altra chiamata serve il token, finché dura."""
    clock = MockClock(NOON)
    transport, wire = _simulated(clock=clock)
    assert _ask(wire, "POST", "invoices", {"eInvoice": XML})[0] == 401
    token = _token(wire)
    clock.advance(timedelta(seconds=300))
    assert _ask(wire, "POST", "invoices", {"eInvoice": XML}, token)[0] == 401
    transport, _ = _simulated("bad_credentials")
    with pytest.raises(CredentialsRejected):
        run(transport.transmit(*bill()))

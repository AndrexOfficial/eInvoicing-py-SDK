"""Sovos: le risposte a una fattura francese, dalla busta che parte al giro intero col simulatore.

Le pagine, lette il 2026-12-26, sotto
https://docs.sovos.com/en/e-invoicing/compliance-network-implementation-guide/france/: ``create-a-document`` con
``lifecycle-status-body``, e ``lifecycles/{submit-lifecycle-statuses,required-statuses,retrieving-e-invoices-lifecycle}``.
La fattura, e gli elementi del messaggio com'è negli esempi della norma, sono quelli delle prove di Esker.
"""
from __future__ import annotations

import base64
import json
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from test_adapter_esker import CII, UBL
from test_adapter_esker_after import BUYER, PORTAL, SELLER, message
from test_adapter_esker_responses import SELF_BILLED, _detail, _elements
from test_adapter_sovos import (
    COMPANIES,
    DOCUMENT,
    FRENCH,
    LIVE,
    NOW,
    TAKEN,
    _envelope,
    _file,
    _keys,
    _listed,
    _notice,
    _said,
    _scopes,
    _sovos,
    refused,
    run,
)
from test_adapter_sovos import UBL as INVOICE
from test_adapter_sovos_after import CHECKS, CLOUD, GOVERNMENT, MONDAY, _all, _asked, _one, answered, notice

from einvoice.errors import OutcomeUnknown, ProviderError, ProviderUnreachable, ValidationError
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from wire_tools import ScriptedWire, lost

FILE = UBL.encode()
#: Chi compra e chi vende la fattura, con la partita IVA che hanno lì.
BUYS, SELLS = "FR37200000008", "FR88100000009"
#: L'istante delle prove, e quello in cui la fattura è arrivata, sull'orologio di Parigi.
AT, ARRIVED = "20261226113000", "20261226111320"


def _company(company: str, *replies: Any, **given: Any) -> tuple[Any, ScriptedWire]:
    return _sovos(*replies, country="FR", company_id=company, **given)


def _arrival(content: bytes = FILE) -> httpx.Response:
    """La notifica di una fattura ricevuta: il suo contenuto è la fattura (france/retrieve-invoices)."""
    return _one(notice("215", content=content, arrived=True))


def _delivery(content: bytes = FILE) -> httpx.Response:
    """Le notifiche di una fattura mandata. «Émise» (204) allega l'originale e il PDF (france/send-invoices)."""
    issued = answered("AB", (CLOUD, "204", "Document issued"), files=[
        ("PDF", "Sovos PDF", b"%PDF-1.4"), ("Legal", "Sovos Legal Document", content)])
    return _listed(notice("102", "AB", key="n-1"), notice("204", "AB", issued, key="n-2"))


def _message(wire: ScriptedWire) -> bytes:
    """Il messaggio nell'ultima busta partita."""
    return _file(_envelope(wire.seen[-1]))[0]


# ── ciò che parte ──────────────────────────────────────────────────────────


def test_an_answer_travels_like_an_invoice():
    """«The outer structure is the same for all document types»: i valori di lifecycle-status-body, e nessun formato."""
    transport, wire = _company(BUYS, _arrival(), TAKEN)
    run(transport.send_response("n-1", "refused", reason="DOUBLON", note="Déjà reçue"))
    assert "respond" in transport.operations
    assert wire.calls[1:] == ["GET /v1/notifications/FR/n-1", "POST /v1/documents"]
    sent = wire.seen[-1]
    root, key = _envelope(sent), sent.headers["x-idempotency-key"]
    reference = f"F202500003-210-{key[:8]}"
    assert sent.headers["x-correlationid"] == key and "x-sovos-correlation-id" not in sent.headers
    assert _said(root) == [
        ("HeaderVersion", "1.0"), ("Identifier", "200000008"), ("Identifier", "100000009_STATUTS"), ("Standard", INVOICE),
        ("TypeVersion", "2.1"), ("InstanceIdentifier", reference), ("Type", "Invoice"), ("MultipleType", "false"),
        ("CreationDateAndTime", "2026-12-26T00:00:00Z")]
    assert _scopes(root) == [
        ("Country", "FR"), ("CompanyCode", "200000008"), ("ProcessType", "Outbound"), ("BusinessProcess", "", "Default"),
        ("SenderDocumentId", reference), ("SenderSystemId", "DefaultSystemERP"), ("BusinessCategory", "B2B")]
    content, about = _file(root)
    named = next(one.text for one in ET.fromstring(content).iter() if one.tag.endswith("}ID") and "_210_" in (one.text or ""))
    assert about == {"id": named, "fileName": "status.xml", "mimeCode": "application/xml"}


@pytest.mark.parametrize(("word", "given", "code", "to", "detail"), [
    ("acknowledged", {}, "204", (SELLER,), ""), ("in_process", {}, "204", (SELLER,), ""),
    ("accepted", {"note": "merci"}, "205", (SELLER,), _detail(note="merci")),
    ("partly_accepted", {"reason": "QTE_ERR", "amount": Decimal("8000.00")}, "206", (SELLER,),
     _detail("QTE_ERR", "Quantité facturée incorrecte", kind="MAPTTC", amount="8000.00")),
    ("disputed", {"reason": "CALCUL_ERR"}, "207", (SELLER,), _detail("CALCUL_ERR", "Erreur de calcul de la facture")),
    ("under_query", {"reason": "JUSTIF_ABS", "note": "Il manque le bon"}, "208", (SELLER,),
     _detail("JUSTIF_ABS", "Justificatif absent ou insuffisant", "Il manque le bon")),
    ("refused", {"reason": "DEST_ERR", "note": "Pas à nous"}, "210", (SELLER, PORTAL),
     _detail("DEST_ERR", "Erreur de destinataire", "Pas à nous")),
    ("paid", {}, "211", (SELLER,), _detail(kind="MPA", amount="12000.00", day="20261226"))])
def test_what_the_buyer_says(word, given, code, to, detail):
    """«Reference the invoice using invoice number (BT-1), invoice issue date (BT-2), and seller SIREN (BT-30)»."""
    transport, wire = _company(BUYS, _arrival(), TAKEN)
    run(transport.send_response("n-1", word, **given))
    assert list(_elements(_message(wire))) == list(_elements(
        message(code, *to, issuer=BUYER, at=AT, received=ARRIVED, detail=detail)))


def test_what_the_seller_says():
    """«212 for Encaissée»: la fattura è una mandata, e il file sta fra gli allegati delle sue notifiche."""
    transport, wire = _company(SELLS, _delivery(), TAKEN)
    run(transport.send_response(DOCUMENT, "collected", on=date(2026, 12, 20)))
    assert wire.calls[1:] == [f"GET /v1/documents/FR/{DOCUMENT}/notifications", "POST /v1/documents"]
    assert _said(_envelope(wire.seen[-1]))[1:3] == [("Identifier", "100000009"), ("Identifier", "200000008")]
    assert list(_elements(_message(wire))) == list(_elements(message("212", BUYER, PORTAL, issuer=SELLER, at=AT, detail=_detail(
        kind="MEN", amount="12000.00", day="20261220", rate="20.00"))))


@pytest.mark.parametrize(("word", "company", "replies", "code", "writer"), [
    ("accepted", SELLS, [_arrival(SELF_BILLED)], "205", SELLER),
    ("collected", SELLS, [refused(404, "notFound"), _arrival(SELF_BILLED)], "212", SELLER),
    ("paid", BUYS, [refused(400, "invalidParameter"), _delivery(SELF_BILLED)], "211", BUYER)])
def test_a_self_billed_invoice_turns_the_sides(word, company, replies, code, writer):
    """La emette chi compra: chi vende la riceve, la approva e la incassa."""
    transport, wire = _company(company, *replies, TAKEN)
    run(transport.send_response("n-1", word))
    told = {path: text for path, _attributes, text in _elements(_message(wire))}
    header = "/CrossDomainAcknowledgementAndResponse/ExchangedDocument/IssuerTradeParty"
    assert (told[f"{header}/GlobalID"], told[f"{header}/RoleCode"]) == (writer[1], writer[3])
    assert next(text for path, text in told.items() if path.endswith("/ProcessConditionCode")) == code


def test_who_has_the_file_answers_without_the_notification():
    """L'identificativo che torna è quello del messaggio."""
    transport, wire = _company(BUYS, TAKEN)
    assert run(transport.respond_to(CII.encode(), "accepted")) == DOCUMENT
    assert list(_elements(_message(wire))) == list(_elements(message("205", SELLER, issuer=BUYER, at=AT)))


# ── ciò che non parte ──────────────────────────────────────────────────────


@pytest.mark.parametrize(("word", "given", "said"), [
    ("refused", {}, "DOUBLON"), ("refused", {"reason": "QTE_ERR", "note": "x"}, "vuole un motivo"),
    ("refused", {"reason": "DOUBLON"}, "spiegazione"), ("under_query", {"reason": "JUSTIF_ABS"}, "spiegazione"),
    ("partly_accepted", {}, "QTE_ERR"), ("disputed", {"reason": "AUTRE"}, "spiegazione"), ("approvata", {}, "sconosciuta")])
def test_a_reason_and_a_comment_are_asked_first(word, given, said):
    """retrieving-e-invoices-lifecycle: «The buyer must give a reason code and a comment»."""
    transport, wire = _company(BUYS)
    for ask in (transport.send_response("n-1", word, **given), transport.respond_to(FILE, word, **given)):
        with pytest.raises(ValueError, match=said):
            run(ask)
    assert wire.seen == []


@pytest.mark.parametrize(("word", "company"), [
    ("accepted", SELLS), ("paid", SELLS), ("collected", BUYS), ("accepted", COMPANIES["FR"]), ("collected", COMPANIES["FR"])])
def test_an_answer_of_the_other_side(word, company):
    """Anche di un'azienda che con questa fattura non c'entra."""
    transport, wire = _company(company)
    with pytest.raises(ValidationError, match="l'altra parte"):
        run(transport.respond_to(FILE, word))
    assert wire.seen == []


@pytest.mark.parametrize(("word", "calls"), [
    ("accepted", ["GET /v1/notifications/FR/n-1", "GET /v1/documents/FR/n-1/notifications"]),
    ("collected", ["GET /v1/documents/FR/n-1/notifications", "GET /v1/notifications/FR/n-1"])])
def test_an_invoice_that_is_no_longer_there(word, calls):
    """Passati i sette giorni l'errore dice che cosa fare."""
    transport, wire = _company(BUYS, refused(404, "notFound"), refused(404, "notFound"))
    with pytest.raises(ProviderError, match="respond_to"):
        run(transport.send_response("n-1", word))
    assert wire.calls[1:] == calls


def test_a_service_that_does_not_answer_is_not_an_invoice_that_is_missing():
    """Una lettura si ripete da sé, e poi l'errore è quello: la fattura non si cerca altrove."""
    transport, wire = _company(BUYS, *[refused(503, "serviceUnavailable")] * 5)
    with pytest.raises(ProviderUnreachable):
        run(transport.send_response("n-1", "accepted"))
    assert set(wire.calls[1:]) == {"GET /v1/notifications/FR/n-1"}


# ── la stessa risposta due volte ───────────────────────────────────────────


def _given(word: str = "disputed", *, at: datetime = NOW, **given: Any) -> tuple[str, bytes]:
    """La chiave e il corpo della richiesta di una risposta."""
    transport, wire = _company(BUYS, TAKEN, at=at)
    run(transport.respond_to(FILE, word, **{"reason": "CALCUL_ERR", **given}))
    return _keys(wire)[0], wire.seen[-1].content


def test_the_key_is_of_the_answer_and_not_of_the_hour():
    """Il messaggio porta l'ora in cui parte. La chiave no: ripeterlo non ne manda un secondo."""
    first, later = _given(), _given(at=NOW + timedelta(hours=5))
    assert first[0] == later[0] and first[1] != later[1]
    others = [_given(note="la TVA"), _given(reason="TX_TVA_ERR"), _given("accepted", reason=""), _given("paid", reason=""),
              _given("paid", reason="", amount=Decimal("10")), _given("paid", reason="", on=date(2026, 12, 24))]
    assert len({first[0], *(key for key, _body in others)}) == 1 + len(others)


def _found_as(wire: Callable[[], ScriptedWire], code: str = "205", document: str = "m-1") -> Callable[[Any], httpx.Response]:
    """La coda in cui il messaggio c'è, col nome che ha avuto."""
    return lambda _request: _listed(_notice(f"F202500003-{code}-{_keys(wire())[0][:8]}", document))


def test_a_lost_answer_is_given_once():
    """La seconda porta un'altra ora: «idempotency.doesNotMatch». La prima c'era, e si ritrova."""
    transport, wire = _company(BUYS, lost(), refused(409, "idempotency.doesNotMatch"), _found_as(lambda: wire))
    with pytest.raises(ProviderUnreachable) as told:
        run(transport.respond_to(FILE, "accepted"))
    assert not isinstance(told.value, OutcomeUnknown), "nessun documento fiscale è a rischio"
    assert run(transport.respond_to(FILE, "accepted")) == "m-1"
    assert len(set(_keys(wire))) == 1
    assert dict(wire.seen[-1].url.params) == {
        "sourceSystemId": "DefaultSystemERP", "taxId": "200000008", "processType": "0",
        "senderDocumentId": f"F202500003-205-{_keys(wire)[0][:8]}", "includeAcknowledged": "true"}


def test_an_answer_still_on_its_way():
    transport, wire = _company(BUYS, refused(409, "idempotency.inProgress"), _listed())
    with pytest.raises(ProviderError, match="già partita") as told:
        run(transport.respond_to(FILE, "accepted"))
    assert not isinstance(told.value, OutcomeUnknown), "nessun documento fiscale è a rischio"
    assert told.value.raw["status_code"] == 409 and len(_keys(wire)) == 1


def test_an_old_server_error_is_searched_before_a_second_message():
    """Un 500 di un'ora fa non dice se il messaggio è passato."""
    old = refused(500, "system.error", at=NOW - timedelta(hours=1))
    transport, wire = _company(BUYS, old, _found_as(lambda: wire))
    assert run(transport.respond_to(FILE, "accepted")) == "m-1" and len(_keys(wire)) == 1
    transport, wire = _company(BUYS, old, _listed(), TAKEN)
    assert run(transport.respond_to(FILE, "accepted")) == DOCUMENT and len(set(_keys(wire))) == 2


# ── ciò che ne dice Sovos ──────────────────────────────────────────────────

#: L'esempio di submit-lifecycle-statuses, «Validation failure».
INVALID = answered("RE", (CLOUD, "401", "Error processing document"),
                   (CHECKS, "401", "ProcessConditionCode 212 requires PaymentAmount to be present"))
#: Una riga della sua tabella, «PPF rejection of required statuses».
MISMATCH = answered("RE", (CLOUD, "400", "Rejected by the tax authority or the counterparty"), (
    GOVERNMENT, "REJ_ENCAISSEMENT", "One or more collected amounts don't match the VAT breakdown declared on the invoice."))


@pytest.mark.parametrize(("notices", "status", "said"), [
    ([notice("102", "AB", at=1), notice("104", "AB", at=2)], "pending", ""),
    ([notice("401", "RE", INVALID)], "rejected", "212 requires PaymentAmount"),
    ([notice("102", "AB", at=1), notice("104", "AB", at=2), notice("400", "RE", MISMATCH, at=3)], "rejected",
     "[REJ_ENCAISSEMENT]")])
def test_what_became_of_a_message(notices, status, said):
    """«A 202 … doesn't mean the status has been validated or delivered»."""
    transport, _wire = _company(SELLS, TAKEN, _listed(*notices))
    told = run(transport.fetch_status(run(transport.respond_to(FILE, "collected"))))
    assert told.status == status and said in (told.message or "")


def test_a_message_without_an_identifier():
    transport, _wire = _company(BUYS, httpx.Response(202, json={"success": True, "status": 202}))
    with pytest.raises(ProviderError, match="identificativo del messaggio"):
        run(transport.respond_to(FILE, "accepted"))


def test_the_former_way_of_writing_an_answer():
    """Con la forma della 0.12 il numero sbagliato lo dice la prima chiamata."""
    config = TransportConfig(name="sovos", api_key="gettone", base_url=LIVE, wire=ScriptedWire(), sandbox=False)
    transport = get_transport("hub", config)
    with pytest.raises(ProviderError, match="company_id"):
        run(transport.send_response("n-1", "accepted"))
    assert "respond" not in transport.operations


# ── col simulatore ─────────────────────────────────────────────────────────


def _simulated(company: str, scenario: str = "auto") -> tuple[Any, Any]:
    wire = simulated_wire("sovos", scenario=scenario, clock=MockClock(MONDAY), company_id=company)
    return transport_for_provider("sovos", environment="simulator", wire=wire, company_id=company), wire


@pytest.mark.parametrize("company", ["FR40303265045", "FR303265045", "FR30326504500012"])
def test_every_answer_to_an_invoice_that_arrived(company):
    """L'azienda si può scrivere con la partita IVA, il SIREN o il SIRET."""
    transport, wire = _simulated(company)
    first = run(_all(transport.received()))[0]
    given = {"under_query": {"reason": "JUSTIF_ABS", "note": "PO 7"}, "disputed": {"reason": "le total"},
             "partly_accepted": {"reason": "QTE_ERR", "amount": Decimal("10.00")},
             "refused": {"reason": "DOUBLON", "note": "F-1"}, "paid": {"amount": Decimal("5.00")}}
    for word in ("acknowledged", "under_query", "disputed", "partly_accepted", "accepted", "refused", "paid"):
        run(transport.send_response(first.provider_id, word, **given.get(word, {})))
    (arrival,) = [one for one in wire.arrivals if one.key == first.provider_id]
    assert arrival.responses == [
        {"word": "204"}, {"word": "208", "reason": "JUSTIF_ABS", "note": "PO 7"},
        {"word": "207", "reason": "AUTRE", "note": "le total"}, {"word": "206", "reason": "QTE_ERR", "amount": "10.00"},
        {"word": "205"}, {"word": "210", "reason": "DOUBLON", "note": "F-1"}, {"word": "211", "amount": "5.00"}]
    assert wire.documents == [], "una risposta non è una fattura"


def test_the_same_answer_again_and_one_after_the_notification_expired():
    transport, wire = _simulated(COMPANIES["FR"])
    first = run(_all(transport.received()))[0]
    told = run(transport.respond_to(first.content, "accepted"))
    wire.advance(hours=3)
    assert run(transport.respond_to(first.content, "accepted")) == told
    (arrival,) = [one for one in wire.arrivals if one.key == first.provider_id]
    assert len(arrival.responses) == 1
    status = run(transport.fetch_status(told))
    assert (status.status, status.sdi_status) == ("pending", "FR-102")
    wire.advance(days=9)
    with pytest.raises(ProviderError, match="respond_to"):
        run(transport.send_response(first.provider_id, "refused", reason="DOUBLON", note="F-1"))
    run(transport.respond_to(first.content, "refused", reason="DOUBLON", note="F-1"))
    assert [one["word"] for one in arrival.responses] == ["205", "210"]


def _between_two() -> bytes:
    """La fattura francese delle prove, con un compratore diverso da chi vende."""
    text = FRENCH[0].content
    buyer = text.index(b"<cac:AccountingCustomerParty>")
    return text[:buyer] + text[buyer:].replace(b"303265045", b"404833048")


def test_the_money_that_came_in():
    """Il file si rilegge dalle notifiche di ciò che si è mandato."""
    transport, wire = _simulated(COMPANIES["FR"], "accepted")
    rendered, invoice = FRENCH
    sent = run(transport.transmit(type(rendered)(rendered.standard, _between_two(), rendered.mime, rendered.filename), invoice))
    run(transport.fetch_status(sent.provider_id))
    run(transport.send_response(sent.provider_id, "collected"))
    (one,) = wire.documents[0].notes["responses"]
    assert one["word"] == "212" and Decimal(one["amount"]) > 0


@pytest.mark.parametrize(("old", "new", "said"), [
    (b"<ram:ProcessConditionCode>205<", b"<ram:ProcessConditionCode>203<", "non lo scrive un'azienda"),
    (b"<ram:RoleCode>BY<", b"<ram:RoleCode>SE<", "other party"),
    (b"urn.cpro.gouv.fr:1p0:CDV:invoice", b"urn:altro", "BR-FR-CDV-02"),
    (b"<ram:IssuerAssignedID>", b"<ram:IssuerAssignedID>X", "not found")])
def test_the_simulator_reads_the_message_by_itself(old, new, said):
    transport, wire = _simulated(COMPANIES["FR"])
    first = run(_all(transport.received()))[0]
    run(transport.respond_to(first.content, "accepted"))
    (sent,) = [one.request_body for one in wire.log if one.operation == "respond"]
    root = _envelope(httpx.Request("POST", LIVE, content=sent))
    content = _file(root)[0]
    assert old in content
    envelope = base64.b64decode(json.loads(sent)["data"]).replace(
        base64.b64encode(content), base64.b64encode(content.replace(old, new)))
    answer = run(_asked(wire, transport, "POST", "/v1/documents", json={
        "data": base64.b64encode(envelope).decode(), "dataEncoding": "base64"}))
    assert answer.status_code == 400 and said in answer.json()["errors"][0]["message"]
    (arrival,) = [one for one in wire.arrivals if one.key == first.provider_id]
    assert len(arrival.responses) == 1

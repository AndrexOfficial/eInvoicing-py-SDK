"""Maileva (Docaposte): l'accesso, l'invio in tre chiamate, un esito sconosciuto, lo stato.

Le pagine, lette il 2026-12-26, sotto https://www.maileva.com/catalogue-api/ con le specifiche che
linkano: envoi-et-suivi-de-factures-clients-2 e authentification. I valori d'esempio sono i loro. Ciò che
arriva, le prove e le risposte sono in ``test_adapter_docaposte_inbox.py``.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import Any
from uuid import UUID

import httpx
import pytest

from contract_tools import Part, form, parts
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
)
from einvoice.transport import PROVIDER_PRESETS, TransportConfig, get_transport, transport_for_provider
from einvoice.transport.adapters.docaposte import DocaposteTransport
from wire_tools import ScriptedWire, lost, ok, sale

LIVE, TEST = "https://api.maileva.com", "https://api.sandbox.maileva.net"
SENDING, RECIPIENT = "110e8400-e29b-11d4-a716-446655440000", "d905a65e-aa46-4f37-8480-260c4600c810"
DOCUMENT = "cbb7a0f3-bf9b-4179-9a46-c0f28d839e8d"
ONE = f"/invoices/v2/sendings/{SENDING}"
WHEN = "2018-03-14T07:21:40.757Z"
TOKEN = ok({"access_token": "gettone", "expires_in": 300, "token_type": "Bearer"})
APP = {"client_id": "appli.123", "client_secret": "mdp123", "username": "jean.dupont", "password": "test123"}
INVOICE = sale(renderer="ubl")


def _maileva(*replies: Any, environment: str = "production", **given: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(TOKEN, *replies)
    return transport_for_provider("docaposte", environment=environment, wire=wire, **{**APP, **given}), wire


def run(work: Any) -> Any:
    return asyncio.run(work)


def _sending(status: str = "DRAFT", **more: Any) -> dict[str, Any]:
    return {"id": SENDING, "name": "Facture", "reference": "4020110013K", "status": status, **more}


def _recipient(*steps: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"id": RECIPIENT, "document_id": DOCUMENT, "document_format": "UBL", "sending_mode": "APPROVED_PLATFORM",
            "status": "PROCESSED", "delivery_statuses": list(steps), **more}


def _step(code: str, date: str = WHEN, **more: Any) -> dict[str, Any]:
    return {"provider_code": "208", "code": code, "date": date, **more}


def _recipients(*found: dict[str, Any]) -> httpx.Response:
    return ok({"recipients": list(found), "paging": {"total_results": len(found)}})


def _errors(code: str, message: str = "détail", status: int = 400) -> httpx.Response:
    return ok({"errors": [{"code": code, "message": message}]}, status)


OPENED = ok(_sending(), 201, Location=f"/sendings/{SENDING}")
LOADED = ok({"id": DOCUMENT, "name": INVOICE[0].filename, "document_format": "UBL", "size": 1}, 201)
SUBMITTED = httpx.Response(202)


# ── l'accesso e l'invio ────────────────────────────────────────────────────


@pytest.mark.parametrize(("environment", "host", "login"), [
    ("production", LIVE, "https://connexion.maileva.com"),
    ("sandbox", TEST, "https://connexion.sandbox.maileva.net")])
def test_a_document_leaves_in_three_calls(environment, host, login):
    transport, wire = _maileva(OPENED, LOADED, SUBMITTED, environment=environment)
    result = run(transport.transmit(*INVOICE))
    assert isinstance(transport, DocaposteTransport)
    access, _opened, loaded, submitted = wire.seen
    assert (access.method, str(access.url)) == (
        "POST", f"{login}/auth/realms/services/protocol/openid-connect/token")
    assert form(access) == {"grant_type": "password", **APP}
    assert [(request.method, str(request.url)) for request in wire.seen[1:]] == [
        ("POST", f"{host}/invoices/v2/sendings"), ("POST", f"{host}{ONE}/documents"), ("POST", f"{host}{ONE}/submit")]
    assert {request.headers["authorization"] for request in wire.seen[1:]} == {"Bearer gettone"}
    about = wire.body(1)
    assert about == {"name": INVOICE[0].filename, "custom_id": str(UUID(about["custom_id"]))}
    assert parts(loaded) == {
        "metadata": Part(None, "application/json", json.dumps({"name": INVOICE[0].filename}).encode()),
        "document": Part(INVOICE[0].filename, "application/octet-stream", INVOICE[0].content)}
    assert submitted.content == b""
    assert (result.status, result.provider_id) == ("submitted", SENDING)


def test_the_options_of_the_portal_are_the_callers():
    """``portal_options`` è obbligatorio per chi manda sul portale; ``custom_id`` resta nostro."""
    options = {"portal_options": {"recipient_notification_from": "Société Durand",
                                  "recipient_notification_reply_to": "sender@domain.com"}, "custom_id": "loro"}
    transport, wire = _maileva(OPENED, LOADED, SUBMITTED, extra={"extra_fields": options})
    run(transport.transmit(*INVOICE))
    assert wire.body(1)["portal_options"] == options["portal_options"] and UUID(wire.body(1)["custom_id"])


def test_long_names_are_cut_where_maileva_cuts():
    """``name`` arriva a 256 caratteri per un invio e a 80 per un documento, dove resta l'estensione."""
    rendered = replace(INVOICE[0], filename="F" * 300 + ".xml")
    transport, wire = _maileva(OPENED, LOADED, SUBMITTED)
    run(transport.transmit(rendered, INVOICE[1]))
    assert len(wire.body(1)["name"]) == 256
    name = json.loads(parts(wire.seen[2])["metadata"].content)["name"]
    assert len(name) == 80 and name.endswith(".xml")


def test_a_token_that_expires_halfway_is_renewed_once():
    transport, wire = _maileva(OPENED, ok({"code": "UNAUTHORIZED", "message": "jeton expiré"}, 401), TOKEN, LOADED,
                               SUBMITTED)
    assert run(transport.transmit(*INVOICE)).provider_id == SENDING
    assert [call.rpartition("/")[2] for call in wire.calls] == [
        "token", "sendings", "documents", "token", "documents", "submit"]


def test_a_wrong_user_is_a_credential_error():
    """«401: les identifiants de l'application cliente ou […] de l'utilisateur sont invalides»."""
    wire = ScriptedWire(_errors("invalid_grant", status=401))
    transport = transport_for_provider("docaposte", environment="production", wire=wire, **APP)
    with pytest.raises(CredentialsRejected) as refused:
        run(transport.transmit(*INVOICE))
    assert "test123" not in str(refused.value) and "jean.dupont" not in str(refused.value)


# ── ciò che non parte ──────────────────────────────────────────────────────


@pytest.mark.parametrize("before", [(), (OPENED,)])
def test_an_answer_lost_before_the_submission_sent_nothing(before):
    """«Un envoi soumis ne peut pas être annulé»: prima di ``/submit`` è una bozza."""
    transport, _wire = _maileva(*before, lost())
    with pytest.raises(ProviderUnreachable):
        run(transport.transmit(*INVOICE))


@pytest.mark.parametrize("code", ["DOCUMENT_FORMAT_NOT_ACCEPTED", "XSD_CONTROL_FAILED", "DOCUMENT_MAX_SIZE_EXCEEDED"])
def test_a_document_they_do_not_take(code):
    transport, wire = _maileva(OPENED, _errors(code, "Le document est refusé"))
    with pytest.raises(DocumentRejected, match=f"{code}: Le document est refusé"):
        run(transport.transmit(*INVOICE))
    assert not any(call.endswith("/submit") for call in wire.calls)


def test_a_refused_submission_and_a_sending_without_a_name():
    transport, _wire = _maileva(OPENED, LOADED, _errors("NO_DOCUMENT_IN_SENDING"))
    with pytest.raises(DocumentRejected, match="NO_DOCUMENT_IN_SENDING"):
        run(transport.transmit(*INVOICE))
    transport, _wire = _maileva(ok({"status": "DRAFT"}, 201))
    with pytest.raises(ProviderError, match="non è partito"):
        run(transport.transmit(*INVOICE))


@pytest.mark.parametrize("loaded", [
    httpx.Response(200, text="<html><body>Maintenance</body></html>"), httpx.Response(201), ok({"name": "f.xml"}, 201)])
def test_a_document_that_may_not_be_in_the_sending_stays_a_draft(loaded):
    """«201: Un document importé dans l'envoi», col suo ``id``."""
    transport, wire = _maileva(OPENED, loaded)
    with pytest.raises(ProviderError, match="non è partito") as stopped:
        run(transport.transmit(*INVOICE))
    assert not isinstance(stopped.value, OutcomeUnknown) and len(wire.seen) == 3


def test_a_limit_says_how_long_to_wait():
    transport, _wire = _maileva(OPENED, LOADED, ok({"code": "TOO_MANY", "message": "patientez"}, 429, Retry_After="9"))
    with pytest.raises(RateLimited) as limited:
        run(transport.transmit(*INVOICE))
    assert limited.value.retry_after == 9


# ── un invio dall'esito sconosciuto ────────────────────────────────────────

PAGE = httpx.Response(200, text="<html><body>Maintenance</body></html>")


@pytest.mark.parametrize("reply", [lost(), httpx.Response(504, text="Gateway Time-out"), PAGE])
def test_a_lost_answer_to_the_submission_keeps_the_sending(reply):
    transport, _wire = _maileva(OPENED, LOADED, reply)
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*INVOICE))
    assert unknown.value.raw["id"] == SENDING


def _key(transport: Any) -> str:
    return str(transport._idempotency_key(INVOICE[0]))


@pytest.mark.parametrize("status", ["PENDING", "ACCEPTED", "REJECTED", "PROCESSED", "PROCESSED_WITH_ERRORS"])
def test_a_sending_that_left_is_found_by_its_identifier(status):
    transport, wire = _maileva()
    wire.replies.append(ok(_sending(status, custom_id=_key(transport))))
    found = run(transport.recover(*INVOICE, raw={"id": SENDING}))
    assert str(wire.seen[1].url) == f"{LIVE}{ONE}"
    assert found.result is not None and found.result.provider_id == SENDING


def test_a_draft_did_not_leave_and_can_be_sent_again():
    transport, wire = _maileva()
    wire.replies.append(ok(_sending("DRAFT", custom_id=_key(transport))))
    found = run(transport.recover(*INVOICE, raw={"id": SENDING}))
    assert found.result is None and found.safe_to_resend and "bozza" in found.message


@pytest.mark.parametrize("reply", [
    ok({"code": "RESOURCE_NOT_FOUND", "message": "Not found"}, 404), ok(_sending("PROCESSED", custom_id="altro"))])
def test_a_sending_that_is_not_this_one_says_nothing(reply):
    transport, _wire = _maileva(reply)
    found = run(transport.recover(*INVOICE, raw={"id": SENDING}))
    assert found.result is None and not found.safe_to_resend


def test_without_the_identifier_the_sending_is_searched():
    """``q`` è «Chaine de caractères à rechercher»: non si sa in quali campi, e conta ``custom_id``."""
    transport, wire = _maileva()
    listed = [_sending("DRAFT", custom_id=_key(transport)), {**_sending("PROCESSED", custom_id="x"), "id": "altro"},
              {**_sending("PROCESSED", custom_id=_key(transport)), "id": "questo"}]
    wire.replies.append(ok({"sendings": listed, "paging": {"total_results": 3}}))
    found = run(transport.recover(*INVOICE))
    assert str(wire.seen[1].url) == f"{LIVE}/invoices/v2/sendings?q={_key(transport)}"
    assert found.result is not None and found.result.provider_id == "questo"


def test_an_empty_search_is_not_a_no():
    transport, wire = _maileva(ok({"sendings": [], "paging": {"total_results": 0}}))
    found = run(transport.recover(*INVOICE))
    assert found.result is None and not found.safe_to_resend and len(wire.seen) == 2
    transport, _wire = _maileva(PAGE)
    with pytest.raises(ProviderError):
        run(transport.recover(*INVOICE))
    transport, _wire = _maileva(ok({"code": "FORBIDDEN", "message": "non"}, 403))
    with pytest.raises(CredentialsRejected):
        run(transport.recover(*INVOICE, raw={"id": SENDING}))


# ── lo stato ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("word", ["DRAFT", "PENDING", "ACCEPTED"])
def test_a_sending_still_at_work_is_waiting(word):
    """«ACCEPTED: l'envoi a été accepté et il sera traité»: non è l'approvazione del cliente."""
    transport, wire = _maileva(ok(_sending(word)))
    told = run(transport.fetch_status(SENDING))
    assert (told.status, told.sdi_status, len(wire.seen)) == ("pending", word, 2)
    assert ("bozza" in (told.message or "")) is (word == "DRAFT")


#: La tabella di ``delivery_statuses.code``, canale per canale, più gli stati di un invio e di un destinatario.
PUBLISHED = {
    "sending": "DRAFT PENDING ACCEPTED REJECTED PROCESSED PROCESSED_WITH_ERRORS SENDING_REJECTED",
    "Approved platform": "APPROVED PA_REJECTED DEPOSITED COMPLETED ON_HOLD RECEIVED IN_PROCESS UNDER_QUERY PAYMENT_SENT "
                         "PAID ACKNOWLEDGE CONDITIONNALY_ACCEPTED REFUSED SENT",
    "Chorus": "DEPOSITED IN_TRANSIT ACKNOWLEDGE REJECTED_BY_ORDERING_OFFICER_ROUT_ERR REJECTED_BY_ORDERING_OFFICER ON_HOLD "
              "COMPLETED_SERVICE MANDATED ACCOUNTANT_ACKNOWLEDGE ACCOUNTED IN_PAYMENT COMPLETED VALIDATED_1 REFUSED_1 "
              "VALIDATION_1_TIMEOUT VALIDATED_2 REFUSED_2 VALIDATION_2_TIMEOUT REFUSED_BY_MOE REFUSED_BY_SUPPLIER "
              "ASSOCIATED COMPLIANT_NOT_INTEGRATED 1_ACKNOWLEDGE REFUSED_1_ROUT_ERR 2_ACKNOWLEDGE REFUSED_2_ROUT_ERR "
              "MOE_ACKNOWLEDGE REFUSED_BY_MOE_ROUT_ERR IN_PROCESS_MOE MOA_ACKNOWLEDGE REFUSED_BY_MOA_ROUT_ERR "
              "REFUSED_BY_MOA SUPPLIER_ACKNOWLEDGE COMPLEMENT_REQUEST SENT_TO_MOA IN_PROCESS "
              "NOT_COMPLIANT_NOT_INTEGRATED IN_PROCESS_MOA TRANSITED_MOA TRANSITED_MOE",
    "Portal": "REQUEST DELIVERED UNIQUE_OPENED OPENED PROXY_OPEN UNIQUE_PROXY_OPEN CLICK VIEWED DOWNLOADED SPAM "
              "UNSUBSCRIBED DEFERRED INVALID_EMAIL BLOCKED SOFT_BOUNCE HARD_BOUNCE ERROR",
    "Mail": "PND",
}


def test_every_published_word_but_one_has_a_meaning():
    """«Conforme – non intégrée» non ha una spiegazione, e resta sconosciuta."""
    known = {word for words in PUBLISHED.values() for word in words.split()}
    assert known - set(PROVIDER_PRESETS["docaposte"].extra["status_map"]) == {"COMPLIANT_NOT_INTEGRATED"}
    assert set(PROVIDER_PRESETS["docaposte"].extra["status_map"]) <= known


OUTCOMES = {
    "pending": "DEPOSITED SENT RECEIVED IN_TRANSIT DEFERRED SOFT_BOUNCE", "submitted": "REQUEST",
    "delivered": "ACKNOWLEDGE IN_PROCESS UNDER_QUERY ON_HOLD COMPLETED VALIDATED_1 DELIVERED VIEWED COMPLEMENT_REQUEST",
    "accepted": "APPROVED CONDITIONNALY_ACCEPTED PAYMENT_SENT PAID COMPLETED_SERVICE MANDATED",
    "rejected": "PA_REJECTED REFUSED REJECTED_BY_ORDERING_OFFICER REFUSED_BY_MOA NOT_COMPLIANT_NOT_INTEGRATED",
    "not_delivered": "HARD_BOUNCE INVALID_EMAIL PND", "unknown": "COMPLIANT_NOT_INTEGRATED",
}


@pytest.mark.parametrize(("status", "word"), [
    (status, word) for status, words in OUTCOMES.items() for word in words.split()])
def test_who_delivers_says_how_it_went(status, word):
    transport, wire = _maileva(ok(_sending("PROCESSED")), _recipients(_recipient(_step(word))))
    told = run(transport.fetch_status(SENDING))
    assert [str(request.url) for request in wire.seen[1:]] == [f"{LIVE}{ONE}", f"{LIVE}{ONE}/recipients"]
    assert (told.status, told.sdi_status, told.provider_id) == (status, word, SENDING)


def test_the_last_step_is_the_one_with_the_last_date():
    """L'ordine dell'elenco non è promesso."""
    steps = [_step("REFUSED", "2018-03-16T09:00:00Z", details="Erreur de coordonnées bancaires"),
             _step("DEPOSITED"), _step("ACKNOWLEDGE", "2018-03-15T09:00:00Z")]
    transport, _wire = _maileva(ok(_sending("PROCESSED")), _recipients(_recipient(*steps)))
    told = run(transport.fetch_status(SENDING))
    assert (told.status, told.message) == ("rejected", "Erreur de coordonnées bancaires")
    assert told.raw["status"] == "PROCESSED" and told.raw["recipients"][0]["id"] == RECIPIENT


def test_a_recipient_that_is_not_valid():
    details = [{"code": "SENDING_MODE_NOT_FOUND", "message": "Le mode d'envoi n'a pas été trouvé"}]
    transport, _wire = _maileva(ok(_sending("PROCESSED_WITH_ERRORS")),
                                _recipients(_recipient(status="REJECTED", status_details=details)))
    told = run(transport.fetch_status(SENDING))
    assert (told.status, told.sdi_status, told.message) == (
        "rejected", "REJECTED", "Le mode d'envoi n'a pas été trouvé")


@pytest.mark.parametrize(("word", "status"), [("REJECTED", "rejected"), ("PROCESSED", "submitted")])
def test_a_sending_without_recipients_speaks_for_itself(word, status):
    transport, _wire = _maileva(ok(_sending(word)), _recipients())
    assert run(transport.fetch_status(SENDING)).status == status


def test_recipients_that_are_not_a_list():
    transport, _wire = _maileva(ok(_sending("PROCESSED")), ok({"altro": 1}))
    with pytest.raises(ProviderError, match="destinatari"):
        run(transport.fetch_status(SENDING))


# ── gli indirizzi e la forma della 0.12 ────────────────────────────────────


@pytest.mark.parametrize("base_url", [None, LIVE, f"{LIVE}/invoices/v2", f"{LIVE}/invoices/v2/"])
def test_the_address_of_the_specification_is_good_too(base_url):
    transport, wire = _maileva(ok({"sendings": [], "paging": {}}), base_url=base_url)
    assert run(transport.check_access())
    assert str(wire.seen[1].url) == f"{LIVE}/invoices/v2/sendings?count=1"


def test_the_form_of_0_12():
    """Senza ``environment=`` vale l'indirizzo della scheda; chi ne scriveva uno suo trova ancora l'hub."""
    wire = ScriptedWire(TOKEN, OPENED, LOADED, SUBMITTED)
    config = TransportConfig(name="docaposte", wire=wire, base_url=LIVE, username="jean.dupont", password="test123",
                             sandbox=False, extra={"client_id": "appli.123", "client_secret": "mdp123"})
    assert run(get_transport("hub", config).transmit(*INVOICE)).provider_id == SENDING
    assert form(wire.seen[0]) == {"grant_type": "password", **APP}
    other = ScriptedWire(ok({"id": "7"}))
    transport = transport_for_provider("docaposte", api_key="chiave", base_url="https://mio.example", wire=other)
    assert not isinstance(transport, DocaposteTransport)
    assert run(transport.transmit(*INVOICE)).provider_id == "7" and other.calls == ["POST /invoices"]

"""OpusCapita, oggi GEP Business Network: un file entra con la Upload API, contro la sua specifica pubblica.

Pagine lette il 2026-12-26: https://docs.messagesnetwork.com/authentication-api, https://docs.messagesnetwork.com/upload-api
e, per i valori da concordare, https://docs.messagesnetwork.com/documentation/messaging/upload-api.
"""
from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from contract_tools import Part, form, parts
from einvoice import DocumentType
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    NotSupported,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
)
from einvoice.simulator import is_simulated_id, simulated_wire, simulator_of
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.adapters.opuscapita import OpusCapitaTransport
from wire_tools import ScriptedWire, lost, ok, sale

LOGIN, HOST = "https://auth-staging.messagesnetwork.com", "https://restapi-staging.messagesnetwork.com"
KEY = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
SAID = f"Multipart Message received - {KEY} ( invoice.xml  / application/xml / xml )"
TOKEN = ok({"token_type": "Bearer", "expires_in": 3599, "ext_expires_in": 3599, "access_token": "gettone"})
TAKEN = ok({"status": "OK", "description": SAID}, 202)
GIVEN = {"client_id": "oc-int-svc-001", "client_secret": "segreto", "company_id": "SENDER001"}


def refused(status: int, description: str) -> httpx.Response:
    """``ErrorResponse``."""
    return ok({"status": "Error", "description": description}, status)


def gep(*replies: Any, environment: str = "sandbox", **given: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(TOKEN, *replies)
    return transport_for_provider("opuscapita", environment=environment, wire=wire, **{**GIVEN, **given}), wire


def run(work: Any) -> Any:
    return asyncio.run(work)


# ── l'invio ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("kind", "word"), [
    (DocumentType.INVOICE, "Invoice"), (DocumentType.CREDIT_NOTE, "CreditNote")])
def test_a_file_enters_with_a_token(kind, word):
    """«Multipart requests must contain exactly one file»."""
    transport, wire = gep(TAKEN)
    rendered, invoice = sale(renderer="ubl", kind=kind)
    result = run(transport.transmit(rendered, invoice))
    login, sent = wire.seen
    assert (login.method, str(login.url)) == ("POST", f"{LOGIN}/api/v1/gettoken")
    assert form(login) == {"client_id": "oc-int-svc-001", "client_secret": "segreto",
                           "grant_type": "client_credentials", "scope": "api://businessnetwork/.default"}
    assert (sent.method, str(sent.url)) == (
        "POST", f"{HOST}/api/v1/invoicesending/bizdoc?process=Billing&documentType={word}&technicalSenderId=SENDER001")
    assert sent.headers["authorization"] == "Bearer gettone"
    assert parts(sent) == {"file": Part(rendered.filename, "application/xml", rendered.content)}
    assert (result.provider_id, result.status, result.environment) == (KEY, "submitted", "sandbox")
    assert "consegna" not in result.message and "dopo" in result.message, "«confirms receipt only, not delivery»"


def test_the_agreed_values_choose_the_service():
    """«Agree them with your GEP project manager before testing»."""
    transport, wire = gep(TAKEN, extra={
        "offering_segment": "channel", "process": "Invoice", "implementation_key": "ACME_VENDORPORTAL_V2",
        "document_types": {"invoice": "INVOIC"}, "token_fields": {"scope": "api://altro/.default"}})
    assert run(transport.transmit(*sale(renderer="ubl"))).provider_id == KEY
    assert form(wire.seen[0])["scope"] == "api://altro/.default"
    assert str(wire.seen[1].url) == (f"{HOST}/api/v1/channel/bizdoc?process=Invoice&documentType=INVOIC"
                                     "&technicalSenderId=SENDER001&implementationKey=ACME_VENDORPORTAL_V2")


def test_an_agreed_value_cannot_change_the_address():
    transport, wire = gep(TAKEN, company_id="A&B=1", extra={"process": "a b", "implementation_key": "a&b"})
    run(transport.transmit(*sale(renderer="ubl")))
    assert wire.seen[1].url.raw_path.decode() == (
        "/api/v1/invoicesending/bizdoc?process=a%20b&documentType=Invoice&technicalSenderId=A%26B%3D1"
        "&implementationKey=a%26b")
    climbing, wire = gep(extra={"offering_segment": "../x"})
    with pytest.raises(ProviderConfigError):
        run(climbing.transmit(*sale(renderer="ubl")))
    assert wire.calls == ["POST /api/v1/gettoken"], "il documento non parte"


# ── i rifiuti ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(("answer", "kind", "said"), [
    (refused(400, "Missing some required query params ( check: process, documentType, technicalSenderId )"),
     DocumentRejected, "Missing some required query params"),
    (refused(404, "Wrong URL."), ProviderError, "Wrong URL."),
    (refused(415, "Content type should be of: application/octet-stream, multipart/form-data, application/json, not: "
                  "text/plain"), DocumentRejected, "Content type should be of"),
    (refused(500, "An unexpected error occurred. Please try again later."), OutcomeUnknown, ""),
    (lost(), OutcomeUnknown, ""), (httpx.Response(202, text="<html>proxy</html>"), OutcomeUnknown, ""),
    (ok({"status": "Error", "description": "?"}, 202), OutcomeUnknown, "ritrasmettere"),
    (ok({}, 202), OutcomeUnknown, "ritrasmettere")])
def test_a_refusal_carries_the_words_of_gep(answer, kind, said):
    transport, wire = gep(answer)
    with pytest.raises(kind) as told:
        run(transport.transmit(*sale(renderer="ubl")))
    assert said in str(told.value) and len(wire.seen) == 2, "un invio non si ripete da solo"
    assert "gettone" not in f"{told.value} {told.value.raw}" and "segreto" not in f"{told.value} {told.value.raw}"


def test_an_expired_token_is_renewed_once():
    transport, wire = gep(refused(401, "Unauthorized"), TOKEN, TAKEN)
    assert run(transport.transmit(*sale(renderer="ubl"))).provider_id == KEY
    assert [request.url.path for request in wire.seen] == [
        "/api/v1/gettoken", "/api/v1/invoicesending/bizdoc"] * 2
    denied, wire = gep(refused(401, "Unauthorized"), TOKEN, refused(401, "Unauthorized"))
    with pytest.raises(CredentialsRejected, match="Unauthorized"):
        run(denied.transmit(*sale(renderer="ubl")))
    assert len(wire.seen) == 4


def test_a_message_without_its_id_is_still_a_message():
    transport, _ = gep(ok({"status": "OK", "description": "Message received"}, 202))
    result = run(transport.transmit(*sale(renderer="ubl")))
    assert (result.status, result.provider_id) == ("submitted", None)


# ── ciò che da qui non si sa ───────────────────────────────────────────


def test_the_outcome_is_elsewhere_and_no_request_leaves():
    """La Track API vuole un token di un «Auth service» il cui indirizzo non è pubblicato."""
    transport, wire = gep()
    found = run(transport.fetch_status(KEY))
    assert found.status == "unknown" and found.message
    doubt = run(transport.recover(*sale(renderer="ubl")))
    assert doubt.state == "unknown" and not doubt.safe_to_resend
    with pytest.raises(NotSupported):
        run(transport.list_received())
    assert wire.seen == []


def test_the_access_is_the_token():
    transport, wire = gep()
    assert run(transport.check_access()) is True and wire.calls == ["POST /api/v1/gettoken"]


# ── la configurazione ──────────────────────────────────────────────────


@pytest.mark.parametrize("missing", ["client_id", "client_secret", "company_id"])
def test_what_gep_gives_is_needed_at_once(missing):
    with pytest.raises(ProviderConfigError, match=missing):
        gep(**{missing: None})


def test_production_wants_the_two_addresses_of_the_contract():
    """La specifica porta solo lo «Staging Environment»."""
    with pytest.raises(ProviderConfigError, match="base_url"):
        gep(environment="production")
    with pytest.raises(ProviderConfigError, match="auth_url"):
        gep(environment="production", base_url="https://api.gep.example")
    transport, wire = gep(TAKEN, environment="production", base_url="https://api.gep.example",
                          extra={"auth_url": "https://accesso.gep.example"})
    assert run(transport.transmit(*sale(renderer="ubl"))).environment == "production"
    assert [request.url.host for request in wire.seen] == ["accesso.gep.example", "api.gep.example"]


def test_a_test_signs_in_where_the_documentation_says():
    other = {"sandbox_auth_url": "https://accesso.gep.example"}
    with pytest.raises(ProviderConfigError, match="sandbox_auth_url"):
        gep(extra=other)
    gep(extra={"sandbox_auth_url": f"{LOGIN}/"})
    transport, wire = gep(TAKEN, extra=other, sandbox_base_url="https://prova.gep.example")
    run(transport.transmit(*sale(renderer="ubl")))
    assert [request.url.host for request in wire.seen] == ["accesso.gep.example", "prova.gep.example"]


@pytest.mark.parametrize("typed", ["https://api.gep.example", "https://Accesso.gep.example/"], ids=["api", "login"])
def test_a_test_never_signs_in_where_the_live_account_does(typed):
    """La produzione non è pubblicata: la dicono solo gli indirizzi di chi chiama."""
    account = {"base_url": "https://api.gep.example",
               "extra": {"auth_url": "https://accesso.gep.example", "sandbox_auth_url": typed}}
    with pytest.raises(ProviderConfigError, match="produzione"):
        gep(sandbox_base_url="https://prova.gep.example", **account)
    transport, _ = gep(TAKEN, environment="production", **account)
    assert run(transport.transmit(*sale(renderer="ubl"))).environment == "production"


def test_written_as_in_0_12():
    """Il costruttore non rifiuta: lo dice la prima chiamata."""
    wire = ScriptedWire(TOKEN, TAKEN)
    late = get_transport("hub", TransportConfig(name="opuscapita", api_key="chiave", wire=wire))
    assert isinstance(late, OpusCapitaTransport)
    with pytest.raises(ProviderError, match="company_id"):
        run(late.transmit(*sale(renderer="ubl")))
    assert wire.seen == []
    whole = get_transport("hub", TransportConfig(
        name="opuscapita", company_id="SENDER001", wire=wire,
        extra={"client_id": "oc-int-svc-001", "client_secret": "segreto"}))
    assert run(whole.transmit(*sale(renderer="ubl"))).provider_id == KEY
    assert [request.url.host for request in wire.seen] == [LOGIN[8:], HOST[8:]]


# ── il simulatore ──────────────────────────────────────────────────────


def _simulated(scenario: str = "auto", **extra: Any) -> Any:
    return transport_for_provider("opuscapita", environment="simulator", extra=extra,
                                  wire=simulated_wire("opuscapita", scenario=scenario, extra=extra))


def test_the_simulator_takes_a_file_and_says_so():
    transport = _simulated()
    result = run(transport.transmit(*sale(renderer="ubl")))
    assert is_simulated_id(result.provider_id)
    (document,) = simulator_of(transport).documents
    assert document.key == result.provider_id and document.submission.filename == sale(renderer="ubl")[0].filename
    assert run(transport.fetch_status(result.provider_id)).status == "unknown"


def test_the_simulator_refuses_with_the_published_words():
    """Il servizio rilegge la richiesta da sé."""
    transport = _simulated()
    place = "/api/v1/invoicesending/bizdoc"
    routed = f"{place}?process=Billing&documentType=Invoice&technicalSenderId=SENDER001"
    file = ("a.xml", sale(renderer="ubl")[0].content, "application/xml")
    asked = [
        (routed.replace("invoicesending", "altro"), {"files": {"file": file}}, 404, "Wrong URL."),
        (place, {"files": {"file": file}}, 400, "Missing some required query params"),
        (routed, {"content": b"x", "headers": {"Content-Type": "text/plain"}}, 415, "not: text/plain"),
        (routed, {"files": {"file": file, "altro": file, "terzo": file}}, 400, "max one. Received: 3"),
        (routed, {"files": {"file": ("a.pdf", *file[1:])}}, 400, "estensioni"),
        (routed, {"files": {"file": ("a.xml", b"<a/>", "application/xml")}}, 400, "non porta una fattura")]
    for path, sent, status, said in asked:
        with pytest.raises(ProviderError, match=said) as told:
            run(transport._call("POST", path, **sent))
        assert told.value.raw["status_code"] == status
    assert simulator_of(transport).documents == []


@pytest.mark.parametrize(("scenario", "requests"), [("expired_token", 4), ("timeout_after", 2), ("server_error:500", 2)])
def test_a_simulated_fault_is_met_as_a_true_one(scenario, requests):
    transport = _simulated(scenario)
    if scenario == "expired_token":
        run(transport.transmit(*sale(renderer="ubl")))
    else:
        with pytest.raises(OutcomeUnknown):
            run(transport.transmit(*sale(renderer="ubl")))
    assert len(simulator_of(transport).log) == requests

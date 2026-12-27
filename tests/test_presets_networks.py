"""Gli access point e le reti: ciò che dicono i preset è scritto nelle pagine dei fornitori.

I fatti si confrontano con le tabelle qui sotto. Dove il contratto è pubblico e
l'hub lo segue per intero (``endpoints_verified``) la richiesta è ricostruita
per intero: indirizzo, intestazioni, corpo, risposta e stato, con la pagina
accanto. Tutte le pagine sono state lette il 26/12/2026. Le notifiche stanno in
``test_network_notifications.py``.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from einvoice.enums import DocumentType
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    SandboxUnavailable,
)
from einvoice.transport import PROVIDER_PRESETS, transport_for_provider
from einvoice.transport._tokens import forget_tokens
from einvoice.transport.presets.networks import PRESETS
from official_pages import cited, facts, is_official
from wire_tools import ScriptedWire, lost, ok, sale

READ = "2026-12-26"

#: I siti di ogni fornitore, compresi quelli dove pubblica le specifiche.
SITES: dict[str, tuple[str, ...]] = {
    "storecove": ("storecove.com", "storecove.statuspage.io"),
    "pagero": ("pagero.github.io", "app.swaggerhub.com/apis-docs/pagero-api"),
    "basware": ("basware.com",),
    "tradeshift": ("tradeshift.com",),
    "unifiedpost": ("banqup.com",),
    "ecosio": ("ecosio.com", "ecosio-status.com"),
    "b2brouter": ("b2brouter.net",),
    "tickstar": ("tickstar.com", "app.swaggerhub.com/apis/galaxygateway"),
    "galaxygw": ("tickstar.com", "app.swaggerhub.com/apis/galaxygateway"),
    "qvalia": ("qvalia.io", "qvalia.com"),
    "opuscapita": ("messagesnetwork.com",),
    "billit": ("billit.be",),
    "logiq": ("logiqconnect.com",),
    "inexchange": ("inexchange.com",),
    "maventa": ("maventa.com", "gitlab.com/maventa", "status.visma.com"),
    "apix": ("apix.fi",),
}

#: Produzione, indirizzo di prova, stato, come si ottiene, che cosa serve oltre
#: all'interruttore.
ENVIRONMENTS: dict[str, tuple[str | None, str | None, str, str | None, str | None]] = {
    "storecove": ("https://api.storecove.com/api/v2", None, "credentials", "request", "confirmation"),
    "pagero": ("https://api.pageroonline.com", None, "credentials", "request", None),
    "basware": ("https://api.basware.com", "https://test-api.basware.com", "public", "request", None),
    "tradeshift": ("https://api.tradeshift.com/tradeshift/rest/external",
                   "https://api-sandbox.tradeshift.com/tradeshift/rest/external", "public", "signup", None),
    "unifiedpost": ("https://api.btx.eu.banqup.com", "https://api.cve.btx.eu.banqup.com", "public", "request", None),
    "ecosio": ("https://api.ecosio-hub.com/api/v1", "https://api.test.ecosio-hub.com/api/v1", "public", "request",
               None),
    "b2brouter": ("https://api.b2brouter.net", None, "credentials", "signup", "test_credential"),
    "tickstar": ("https://api.galaxygw.com/transaction-api/1.0", "https://api.test.galaxygw.com/transaction-api/1.0",
                 "public", "request", None),
    "galaxygw": ("https://api.galaxygw.com/transaction-api/1.0", "https://api.test.galaxygw.com/transaction-api/1.0",
                 "public", "request", None),
    "qvalia": ("https://api.qvalia.com", "https://api-test.qvalia.com", "public", "request", None),
    "opuscapita": (None, "https://restapi-staging.messagesnetwork.com", "public", "request", None),
    "billit": ("https://api.billit.be/v1", "https://api.sandbox.billit.be/v1", "public", "signup", None),
    "logiq": (None, None, "private", "request", "address"),
    "inexchange": ("https://api.inexchange.com/v1/api", "https://testapi.inexchange.se/v1/api", "public", "request",
                   None),
    "maventa": ("https://ax.maventa.com", "https://ax-stage.maventa.com", "public", "request", None),
    "apix": ("https://api.apix.fi", "https://test-api.apix.fi", "public", "request", None),
}

#: Credenziali della forma che il fornitore dà, per ambiente dove cambia.
CREDENTIALS: dict[str, dict[str, Any]] = {
    "storecove": {"api_key": "chiave", "company_id": "100000"},
    "pagero": {"client_id": "app", "client_secret": "segreto", "username": "utente", "password": "parola"},
    "ecosio": {"username": "utente", "password": "chiave-utente", "app_key": "chiave-app"},
    "b2brouter": {"api_key": "test_1f0a", "company_id": "78234"},
    "qvalia": {"api_key": "chiave", "company_id": "SE5567321707"},
    "billit": {"api_key": "chiave", "company_id": "1005721"},
    "tradeshift": {"api_key": "token"},
    "maventa": {"client_id": "6ba7b810-9dad-11d1-80b4-00c04fd430c8", "client_secret": "chiave-utente",
                "vendor_api_key": "chiave-software"},
}
LIVE_KEY = {"b2brouter": {"api_key": "prod_9c3d"}}

#: Che cosa riceve chi rimanda lo stesso documento con la stessa chiave, dove il
#: fornitore lo scrive.
REPEATS = {"storecove": "refused", "maventa": "refused", "qvalia": "same", "tickstar": "same", "galaxygw": "same",
           "basware": "", "billit": "", "unifiedpost": "refused"}


@pytest.fixture(autouse=True)
def _no_tokens_from_another_test():
    forget_tokens()


def _transport(key: str, wire: ScriptedWire, environment: str = "sandbox", **given: Any) -> Any:
    own = LIVE_KEY.get(key, {}) if environment == "production" else {}
    return transport_for_provider(key, wire=wire, environment=environment, **{**CREDENTIALS[key], **own, **given})


def _send(transport: Any, document: Any = None) -> Any:
    return asyncio.run(transport.transmit(*(document or sale(renderer="ubl"))))


def _status(transport: Any, provider_id: str) -> Any:
    return asyncio.run(transport.fetch_status(provider_id))


def _basic(value: str) -> str:
    return "Basic " + base64.b64encode(value.encode()).decode()


def _form(request: Any) -> dict[str, str]:
    return {name: value[0] for name, value in parse_qs(request.content.decode()).items()}


def _parts(request: Any) -> dict[str, bytes]:
    """Le parti di un modulo ``multipart``, per nome."""
    boundary = b"--" + request.headers["content-type"].partition("boundary=")[2].encode()
    found = {}
    for part in request.content.split(boundary)[1:-1]:
        head, _, body = part.strip(b"\r\n").partition(b"\r\n\r\n")
        found[re.search(rb'name="([^"]+)"', head)[1].decode()] = body  # type: ignore[index]
    return found


# ── i fatti, uno per uno ───────────────────────────────────────────────────


def test_every_network_is_in_the_tables():
    assert set(SITES) == set(ENVIRONMENTS) == set(PRESETS)
    assert all(PROVIDER_PRESETS[key] is preset for key, preset in PRESETS.items())


@pytest.mark.parametrize("key", sorted(PRESETS))
def test_every_page_belongs_to_the_provider(key):
    pages = list(cited(PRESETS[key]))
    assert {"docs_url", "sandbox_source"} <= {field for field, _ in pages}
    strangers = [f"{field}: {url}" for field, url in pages if not is_official(url, SITES[key])]
    assert not strangers


@pytest.mark.parametrize("key", sorted(PRESETS))
def test_every_fact_has_the_day_it_was_read(key):
    preset = PRESETS[key]
    days = {"docs": preset.docs_verified_on, "sandbox": preset.sandbox_verified_on,
            **{f"{field} {fact.source}": fact.verified_on for field, fact in facts(preset)}}
    assert {day: when for day, when in days.items() if when != READ} == {}


@pytest.mark.parametrize("key", sorted(PRESETS))
def test_the_environments_are_the_published_ones(key):
    preset = PRESETS[key]
    assert (preset.base_url, preset.sandbox_url, preset.sandbox_status, preset.sandbox_access,
            preset.sandbox_needs) == ENVIRONMENTS[key]


@pytest.mark.parametrize("key", sorted(k for k, preset in PRESETS.items() if preset.sandbox_url and preset.base_url))
def test_the_test_address_is_another_host(key):
    """GEP pubblica solo quello di prova: di produzione li dà col contratto."""
    preset = PRESETS[key]
    pairs = [(preset.base_url, preset.sandbox_url), (preset.auth_url, preset.sandbox_auth_url)]
    for live, test in pairs:
        if live or test:
            here, there = urlsplit(live or ""), urlsplit(test or "")
            assert here.scheme == there.scheme == "https"
            assert here.hostname and there.hostname and here.hostname != there.hostname


def test_a_provider_that_did_not_publish_says_whom_to_ask():
    for key in ("opuscapita", "logiq"):
        preset = PRESETS[key]
        assert preset.needs_base_url and not preset.endpoints_verified
        assert re.search(r"chied\w+", (preset.notes + preset.sandbox_notes).lower())


def test_a_repeated_key_has_the_answer_the_provider_documents():
    assert {key: preset.idempotency.repeated for key, preset in PRESETS.items() if preset.idempotency} == REPEATS


def test_who_publishes_no_status_call_does_not_promise_one():
    """Billit e Apix rispondono all'invio, Storecove manda notifiche (§3.3.4). GEP ha la Track API, e non dice
    dove se ne chiede l'accesso."""
    silent = {key: preset.notifications for key, preset in PRESETS.items() if "status" not in preset.supports}
    assert silent == {"storecove": "webhook", "billit": "answer", "apix": "answer", "opuscapita": "polling"}


def test_galaxy_gateway_is_the_platform_of_tickstar():
    """Una specifica sola, coi due nomi: https://app.swaggerhub.com/apis/galaxygateway/Transaction-API/2.1.30."""
    assert PRESETS["galaxygw"].extra == PRESETS["tickstar"].extra
    assert "tickstar" in PRESETS["galaxygw"].notes


# ── con chi il pacchetto sa parlare ─────────────────────────────────────────


def test_no_network_is_without_an_adapter():
    """Basware, l'ultima, prende la fattura nel suo JSON: ``tests/adapters/test_adapter_basware.py``."""
    assert [key for key, preset in PRESETS.items()
            if preset.missing_adapter or preset.incompatible_national_format] == []


@pytest.mark.parametrize("key", ["logiq"])
def test_without_the_address_of_the_provider_a_test_does_not_start(key):
    with pytest.raises(SandboxUnavailable) as refused:
        transport_for_provider(key, wire=ScriptedWire(), environment="sandbox", api_key="chiave")
    assert refused.value.source == PRESETS[key].sandbox_source


# ── Qvalia ─────────────────────────────────────────────────────────────────

QVALIA_SENT = {"status": "success", "data": {"message": "Invoice 100-1000 sent", "invoice_id": "100-1000",
                                             "integrationId": "4725a033-e501-4e2f-afa5-3a5c24eb5e28"}}


@pytest.mark.parametrize("environment, host", [
    ("sandbox", "https://api-test.qvalia.com"), ("production", "https://api.qvalia.com")])
@pytest.mark.parametrize("kind, path", [
    (DocumentType.INVOICE, "invoices"), (DocumentType.CREDIT_NOTE, "creditnotes")])
def test_qvalia_takes_the_file_at_the_address_of_its_kind(environment, host, kind, path):
    """https://api.qvalia.io/api-documentation/apis/transaction-api, «Send documents»."""
    document = sale(renderer="ubl", kind=kind)
    wire = ScriptedWire(ok(QVALIA_SENT))
    result = _send(_transport("qvalia", wire, environment), document)
    request = wire.seen[0]
    assert (request.method, str(request.url)) == ("POST", f"{host}/transaction/SE5567321707/{path}/outgoing")
    assert request.headers["authorization"] == "chiave"
    assert request.headers["content-type"] == "application/xml"
    assert request.headers["accept"] == "application/json"
    assert re.fullmatch(r"[\w.:@+-]{8,255}", request.headers["idempotency-key"])
    assert request.content == document[0].content
    assert (result.status, result.provider_id) == ("submitted", "4725a033-e501-4e2f-afa5-3a5c24eb5e28")


@pytest.mark.parametrize("word, error, status", [
    ("pending", None, "pending"), ("delayed", None, "pending"), ("warning", None, "pending"),
    ("processed", None, "delivered"), ("processed_with_warning", None, "delivered"),
    ("error", "Peppol recipient 0007:5567321707 was not found in the Peppol network!", "not_delivered"),
])
def test_qvalia_tells_the_status_of_the_latest_attempt(word, error, status):
    """https://api.qvalia.io/api-documentation/apis/partner-api/webhooks, «The status object»."""
    detail = {"status": word, "deliveryMethod": "peppol", "updatedAt": "2026-09-28T10:15:12.932Z",
              **({"error": error} if error else {})}
    older = {"status": "pending", "deliveryMethod": "peppol", "updatedAt": "2026-09-28T10:14:02.101Z"}
    wire = ScriptedWire(ok({"status": "success", "data": [
        {"integrationId": "29cca64f", "metadata": {"status": detail}},
        {"integrationId": "29cca64f", "metadata": {"status": older}}]}))
    found = _status(_transport("qvalia", wire), "29cca64f")
    assert str(wire.seen[0].url) == ("https://api-test.qvalia.com/transaction/SE5567321707/invoices/outgoing/status"
                                     "?integrationId=29cca64f&includeRead=true")
    assert (found.status, found.sdi_status, found.message) == (status, word, error)


@pytest.mark.parametrize("code, answer", [
    (409, {"status": "error", "type": "E_CONFLICT", "data": "Duplicate invoice, 123456-INV request rejected!"}),
    (422, {"status": "error", "type": "E_VALIDATION", "data": "Invalid payload",
           "metadata": {"description": "Invoice does not conform to UBL 2.1", "details": {}}}),
])
def test_qvalia_refuses_with_a_reason(code, answer):
    with pytest.raises(DocumentRejected) as refused:
        _send(_transport("qvalia", ScriptedWire(ok(answer, code))))
    assert answer["type"] in json.dumps(refused.value.raw)


def test_after_a_lost_answer_qvalia_takes_the_same_document_with_the_same_key():
    """La stessa chiave vale 24 ore e restituisce la prima risposta."""
    document = sale(renderer="ubl")
    wire = ScriptedWire(lost(), ok(QVALIA_SENT))
    transport = _transport("qvalia", wire)
    with pytest.raises(OutcomeUnknown):
        _send(transport, document)
    assert asyncio.run(transport.recover(*document)).safe_to_resend
    _send(transport, document)
    first, second = (request.headers["idempotency-key"] for request in wire.seen)
    assert first == second


# ── B2Brouter ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment, key", [("sandbox", "test_1f0a"), ("production", "prod_9c3d")])
def test_b2brouter_imports_the_file_and_sends_it(environment, key):
    """https://app.b2brouter.net/api/v20260626/bundled/openapi.yaml, ``importInvoice``."""
    document = sale(renderer="ubl")
    wire = ScriptedWire(ok({"invoice": {"id": 4053100, "state": "new", "errors": []}}, 201))
    result = _send(_transport("b2brouter", wire, environment), document)
    request = wire.seen[0]
    assert (request.method, str(request.url)) == (
        "POST", "https://api.b2brouter.net/accounts/78234/invoices/import?send_after_import=true")
    assert request.headers["x-b2b-api-key"] == key and "authorization" not in request.headers
    assert request.headers["x-b2b-api-version"] == "2026-06-26"
    assert request.headers["content-type"] == "application/octet-stream"
    assert request.content == document[0].content
    assert (result.status, result.provider_id) == ("submitted", "4053100")


@pytest.mark.parametrize("environment, key, refusal", [
    ("sandbox", "prod_9c3d", SandboxUnavailable), ("sandbox", "chiave", SandboxUnavailable),
    ("production", "test_1f0a", ProviderConfigError)])
def test_the_key_of_b2brouter_chooses_the_environment(environment, key, refusal):
    """https://docs.b2brouter.net/en/developers/testing/environments/: stesso indirizzo, decide il prefisso."""
    wire = ScriptedWire()
    with pytest.raises(refusal, match="test_"):
        _transport("b2brouter", wire, environment, api_key=key)
    assert wire.seen == []


@pytest.mark.parametrize("state, status", [
    ("new", "pending"), ("sending", "pending"), ("sent", "pending"), ("issued", "submitted"),
    ("registered", "delivered"), ("received", "delivered"), ("read", "delivered"), ("downloaded", "delivered"),
    ("accepted", "accepted"), ("allegedly_paid", "accepted"), ("payment_processed", "accepted"), ("paid", "accepted"),
    ("refused", "rejected"), ("rejected", "rejected"), ("invalid", "rejected"), ("error", "rejected"),
    ("closed", "unknown")])
def test_b2brouter_tells_the_state_of_an_invoice(state, status):
    wire = ScriptedWire(ok({"invoice": {"id": 4053100, "state": state, "to_net_id": "IT-9911", "errors": []}}))
    found = _status(_transport("b2brouter", wire), "4053100")
    assert str(wire.seen[0].url) == "https://api.b2brouter.net/invoices/4053100"
    assert (found.status, found.sdi_status, found.sdi_id) == (status, state, "IT-9911")


@pytest.mark.parametrize("state", ["new", "error"])
def test_a_document_b2brouter_takes_and_cannot_send_keeps_its_id_and_its_reasons(state):
    """``InvoiceErrorsField``: nella risposta all'invio porta gli errori di quell'invio, anche se la fattura
    è rimasta ``new``."""
    answer = {"invoice": {"id": 4053100, "state": state, "errors": [
        {"error": "Tax ID is missing"}, {"error": "The recipient is not registered"}]}}
    result = _send(_transport("b2brouter", ScriptedWire(ok(answer, 201))))
    assert (result.status, result.provider_id) == ("rejected", "4053100")
    assert result.message == "Tax ID is missing; The recipient is not registered"


@pytest.mark.parametrize("listed, state", [
    ([], "not_received"),
    ([{"id": 1, "number": "2026/00070", "date": "2026-12-26"}], "not_received"),
    ([{"id": 1, "number": "2026/00070", "date": "2026-12-26"},
      {"id": 2, "number": "2026/0007", "date": "2026-12-26"}], "received"),
])
def test_after_a_lost_answer_b2brouter_is_asked_for_the_number(listed, state):
    """``number`` cerca per prefisso, quindi il numero si confronta per intero."""
    wire = ScriptedWire(ok({"invoices": listed, "meta": {"total_count": len(listed), "offset": 0, "limit": 500}}))
    found = asyncio.run(_transport("b2brouter", wire).recover(*sale(renderer="ubl")))
    assert (found.state, found.safe_to_resend) == (state, state == "not_received")
    url = urlsplit(str(wire.seen[0].url))
    assert (wire.seen[0].method, url.path) == ("GET", "/accounts/78234/invoices")
    assert parse_qs(url.query) == {
        "type": ["IssuedInvoice"], "number": ["2026/0007"], "date_from": ["2026-12-26"], "date_to": ["2026-12-26"],
        "limit": ["500"]}


# ── Maventa ────────────────────────────────────────────────────────────────

TOKEN = {"access_token": "gettone", "token_type": "bearer", "expires_in": 3600}


@pytest.mark.parametrize("environment, host", [
    ("sandbox", "https://ax-stage.maventa.com"), ("production", "https://ax.maventa.com")])
def test_maventa_signs_in_and_takes_the_file_as_a_part(environment, host):
    """https://documentation.maventa.com/api-specification/rest-api/getting-started/ e la specifica
    pubblicata nella loro implementazione di riferimento."""
    document = sale(renderer="ubl")
    wire = ScriptedWire(ok(TOKEN), ok({
        "id": "a1b2c3d4-5678-90ab-cdef-1234567890ab", "status": "PENDING", "number": "INV-2026-001",
        "destination": "PEPPOL"}, 201))
    result = _send(_transport("maventa", wire, environment), document)
    access, request = wire.seen
    assert (access.method, str(access.url)) == ("POST", f"{host}/oauth2/token")
    assert _form(access) == {
        "grant_type": "client_credentials", "client_id": "6ba7b810-9dad-11d1-80b4-00c04fd430c8",
        "client_secret": "chiave-utente", "scope": "global invoice:send invoice:receive",
        "vendor_api_key": "chiave-software"}
    assert (request.method, str(request.url)) == ("POST", f"{host}/v1/invoices")
    assert request.headers["authorization"] == "Bearer gettone"
    parts = _parts(request)
    assert set(parts) == {"file", "uuid"} and parts["file"] == document[0].content
    assert f'filename="{document[0].filename}"'.encode() in request.content
    assert re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", parts["uuid"].decode())
    assert (result.status, result.provider_id) == ("submitted", "a1b2c3d4-5678-90ab-cdef-1234567890ab")


@pytest.mark.parametrize("word, status", [
    ("PENDING", "pending"), ("DELIVERED", "delivered"), ("FAILED", "not_delivered")])
def test_maventa_tells_three_states(word, status):
    wire = ScriptedWire(ok(TOKEN), ok({"id": "a1b2", "status": word}))
    assert _status(_transport("maventa", wire), "a1b2").status == status
    assert str(wire.seen[1].url) == "https://ax-stage.maventa.com/v1/invoices/a1b2"


def test_after_a_lost_answer_maventa_is_asked_for_the_number():
    """Una ripetizione con lo stesso ``uuid`` è respinta: prima si guarda fra gli inviati."""
    wire = ScriptedWire(ok(TOKEN), ok([{"id": "a1b2", "number": "2026/0007", "date": "2026-12-26"}]))
    found = asyncio.run(_transport("maventa", wire).recover(*sale(renderer="ubl")))
    assert found.state == "received" and found.result.provider_id == "a1b2"
    assert str(wire.seen[1].url) == ("https://ax-stage.maventa.com/v1/invoices?direction=SENT&number=2026%2F0007"
                                     "&per_page=100")


# ── Billit ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment, host", [
    ("sandbox", "https://api.sandbox.billit.be"), ("production", "https://api.billit.be")])
@pytest.mark.parametrize("kind", [DocumentType.INVOICE, DocumentType.CREDIT_NOTE])
def test_billit_takes_the_ubl_as_text(environment, host, kind):
    """https://docs.billit.be/docs/send-ubl-to-peppol-1, «UBL Example» e «Feedback after post»; le intestazioni in
    https://docs.billit.be/docs/header-values e https://docs.billit.be/docs/idempotency-v2."""
    document = sale(renderer="ubl", kind=kind)
    wire = ScriptedWire(ok({"InboxItemID": 69791}))
    result = _send(_transport("billit", wire, environment), document)
    request = wire.seen[0]
    assert (request.method, str(request.url)) == ("POST", f"{host}/v1/peppol/sendxml")
    assert (request.headers["apikey"], request.headers["partyid"]) == ("chiave", "1005721")
    assert request.headers["idempotency-version"] == "2" and request.headers["idempotency-key"]
    assert "authorization" not in request.headers and request.headers["content-type"] == "application/json"
    assert wire.body() == {"XML": document[0].content.decode("utf-8")}
    assert (result.status, result.provider_id) == ("submitted", "69791")


def test_a_product_enters_billit_with_a_token():
    """La chiave è solo per uso proprio: https://docs.billit.be/docs/partyid-and-key."""
    wire = ScriptedWire(ok({"InboxItemID": 69791}))
    _send(_transport("billit", wire, extra={"auth_scheme": "bearer"}))
    assert wire.seen[0].headers["authorization"] == "Bearer chiave" and "apikey" not in wire.seen[0].headers


def test_billit_does_not_send_what_it_refuses():
    """«Error code 400 […] The invoice will not be sent»: https://docs.billit.be/docs/possible-errors; la forma
    dell'errore è in https://docs.billit.be/docs/400."""
    answer = {"errors": [{"Code": "TheCustomerDoesNotSupportPeppolForType_0",
                          "Description": "De klant ondersteunt geen Peppol voor type Invoice"}]}
    with pytest.raises(DocumentRejected, match="ondersteunt geen Peppol"):
        _send(_transport("billit", ScriptedWire(ok(answer, 400))))


# ── Tradeshift ─────────────────────────────────────────────────────────────


def test_tradeshift_goes_out_when_the_customer_chooses_the_profile():
    """``POST /documents/dispatcher``, con un UUID per documento: https://developers.tradeshift.com/rest/docs/api."""
    answer = httpx.Response(201, headers={"Content-Type": "text/xml"}, content=(
        b'<DocumentDispatchResponse xmlns="http://tradeshift.com/api/public/1.0"><DocumentId>e4f2e813</DocumentId>'
        b"<DispatchId>52109541</DispatchId></DocumentDispatchResponse>"))
    wire = ScriptedWire(answer, answer)
    path = "/documents/dispatcher?documentId={idempotency_key}&documentProfileId=nes.p5.invoice.ubl.2.1.dk"
    transport = _transport("tradeshift", wire, extra={"upload_path": path})
    document = sale(renderer="ubl")
    assert _send(transport, document).provider_id == "e4f2e813"
    _send(transport, sale("2026/0008", renderer="ubl"))
    first, second = (request.url for request in wire.seen)
    assert str(first).startswith("https://api-sandbox.tradeshift.com/tradeshift/rest/external/documents/dispatcher?")
    assert first.params["documentProfileId"] == "nes.p5.invoice.ubl.2.1.dk"
    assert re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", first.params["documentId"])
    assert first.params["documentId"] != second.params["documentId"]
    sent = wire.seen[0]
    assert (sent.headers["authorization"], sent.headers["content-type"], sent.headers["accept"]) == (
        "Bearer token", "text/xml", "text/xml")
    assert sent.content == document[0].content


# ── ecosio ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment, host", [
    ("sandbox", "https://api.test.ecosio-hub.com"), ("production", "https://api.ecosio-hub.com")])
def test_ecosio_takes_the_file_in_one_field(environment, host):
    """https://connect.ecosio.com/reference/messaging-api, ``POST /delivery``."""
    document = sale(renderer="ubl")
    wire = ScriptedWire(ok({"messageId": "70d4ec9d-33f9-47c1-94fc-91938dad7612"}))
    result = _send(_transport("ecosio", wire, environment), document)
    request = wire.seen[0]
    assert (request.method, str(request.url)) == ("POST", f"{host}/api/v1/delivery")
    assert request.headers["authorization"] == _basic("utente:chiave-utente")
    assert request.headers["x-app-key"] == "chiave-app"
    assert request.headers["content-type"] == "application/json"
    assert wire.body() == {"message": base64.b64encode(document[0].content).decode()}
    assert (result.status, result.provider_id) == ("submitted", "70d4ec9d-33f9-47c1-94fc-91938dad7612")


def test_ecosio_can_refuse_inside_a_success():
    answer = {"failure": {"errorCode": "110", "reason": "INVALID_JSON_MESSAGE",
                          "details": "Error converting received message into a JSON object!"}}
    with pytest.raises(DocumentRejected, match="INVALID_JSON_MESSAGE; Error converting received message"):
        _send(_transport("ecosio", ScriptedWire(ok(answer))))


@pytest.mark.parametrize("state, status", [
    ("PROCESSING", "pending"), ("REQUEST_RECEIVED", "pending"), ("RECEIVED", "pending"),
    ("EXCEPTION_UNDER_REVIEW", "pending"), ("DELIVERED", "delivered"), ("PICKEDUP", "delivered"),
    ("FORWARDED", "delivered"), ("PROCESSED", "delivered"), ("SENT", "delivered"),
    ("EXCEPTION_CUSTOMER", "rejected"), ("EXCEPTION", "error"), ("ONBOARDING", "error"),
    ("HANDLED", "unknown"), ("ARCHIVED", "unknown")])
def test_ecosio_tells_the_state_of_a_message(state, status):
    """https://connect.ecosio.com/reference/messaging-api-states-and-statuses-overview, i quattro «state mode»."""
    wire = ScriptedWire(ok({"messageId": "70d4ec9d", "state": state}))
    assert _status(_transport("ecosio", wire), "70d4ec9d").status == status
    assert str(wire.seen[0].url) == "https://api.test.ecosio-hub.com/api/v1/delivery/70d4ec9d"


def test_after_a_lost_answer_from_ecosio_a_person_decides():
    """Il contratto non ha una ricerca né una chiave: il doppione è respinto solo entro sei ore."""
    found = asyncio.run(_transport("ecosio", ScriptedWire()).recover(*sale(renderer="ubl")))
    assert found.state == "unknown" and not found.safe_to_resend


# ── provare l'accesso senza mandare niente ─────────────────────────────────


@pytest.mark.parametrize("key, url", [
    ("b2brouter", "https://api.b2brouter.net/accounts"),
    ("ecosio", "https://api.test.ecosio-hub.com/api/v1/securityCredentials"),
    ("maventa", "https://ax-stage.maventa.com/oauth2/current"),
])
def test_the_access_is_checked_with_a_read_only_call(key, url):
    path = f"GET {urlsplit(url).path}"
    wire = ScriptedWire(routes={"POST /oauth2/token": ok(TOKEN), path: ok({})})
    assert asyncio.run(_transport(key, wire).check_access())
    assert (wire.seen[-1].method, str(wire.seen[-1].url)) == ("GET", url)
    refused = ScriptedWire(routes={"POST /oauth2/token": ok(TOKEN), path: ok({}, 401)})
    with pytest.raises(CredentialsRejected):
        asyncio.run(_transport(key, refused).check_access())


# ── Pagero e Storecove: la prova sta nella richiesta o nell'account ────────


@pytest.mark.parametrize("environment, mode", [("sandbox", "Certification"), ("production", "Production")])
def test_pagero_chooses_the_test_with_the_send_mode(environment, mode):
    """https://app.swaggerhub.com/apis-docs/pagero-api/file-api/2.7.0 e
    https://pagero.github.io/additional-functionality/send-modes/."""
    document = sale(renderer="ubl")
    wire = ScriptedWire(ok(TOKEN), ok({"id": "64f976ea-ecd3-4725-a8eb-26a34a626a71"}, 201))
    result = _send(_transport("pagero", wire, environment, company_id="C-9"), document)
    access, request = wire.seen
    assert str(access.url) == "https://sso.pageroonline.com/oauth/v2/oauth-token"
    assert {name: value for name, value in _form(access).items() if name != "sendMode"} == {
        "grant_type": "password", "client_id": "app", "client_secret": "segreto", "username": "utente",
        "password": "parola"}
    assert (request.method, str(request.url)) == ("POST", "https://api.pageroonline.com/file/v2/files")
    assert request.headers["authorization"] == "Bearer gettone"
    assert _parts(request) == {
        "payload": document[0].content, "sendMode": mode.encode(), "documentType": b"Invoice",
        "senderReference": document[0].filename.encode(), "sendingCompanyId": b"C-9"}
    assert result.provider_id == "64f976ea-ecd3-4725-a8eb-26a34a626a71"


def test_a_test_of_pagero_never_leaves_as_a_real_document():
    """Neanche se chi chiama scrive lui ``sendMode``."""
    wire = ScriptedWire(ok(TOKEN), ok({"id": "1"}, 201))
    _send(_transport("pagero", wire, extra={"extra_fields": {"sendMode": "Production"}}))
    assert _parts(wire.seen[1])["sendMode"] == b"Certification"


ROUTING = {"legalEntityId": 100000, "routing": {"eIdentifiers": [{"scheme": "NL:KVK", "id": "60881119"}]},
           "document": {"documentType": "invoice", "rawDocumentData": {"parseStrategy": "ubl"}}}


def test_storecove_takes_the_document_nested_with_its_routing():
    """https://www.storecove.com/docs/, ``DocumentSubmission`` e ``RawDocumentData``."""
    document = sale(renderer="ubl")
    wire = ScriptedWire(ok({"guid": "f4624435-7fc4-4fc2-9379-dcb641d593dc"}))
    result = _send(_transport("storecove", wire, "production", extra={"extra_fields": ROUTING}), document)
    assert (wire.seen[0].method, str(wire.seen[0].url)) == (
        "POST", "https://api.storecove.com/api/v2/document_submissions")
    assert wire.seen[0].headers["authorization"] == "Bearer chiave"
    body = wire.body()
    assert re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", body.pop("idempotencyGuid"))
    assert body == {**ROUTING, "document": {"documentType": "invoice", "rawDocumentData": {
        "parseStrategy": "ubl", "document": base64.b64encode(document[0].content).decode()}}}
    assert result.provider_id == "f4624435-7fc4-4fc2-9379-dcb641d593dc"


def test_a_test_account_of_storecove_has_to_be_declared():
    """La chiave non ha un segno: https://www.storecove.com/us/en/mystorecove/faq."""
    with pytest.raises(SandboxUnavailable, match="confirm_test_credentials"):
        _transport("storecove", ScriptedWire())
    wire = ScriptedWire(ok({"guid": "f4624435"}))
    _send(_transport("storecove", wire, confirm_test_credentials=True, company_id="100000"))
    assert wire.calls == ["POST /api/v2/document_submissions"]


def test_storecove_refuses_the_second_time_because_the_first_one_arrived():
    """«any subsequent ones will trigger an HTTP 422»: chi rimanda deve sapere come leggere il rifiuto."""
    transport = _transport("storecove", ScriptedWire(), confirm_test_credentials=True)
    found = asyncio.run(transport.recover(*sale(renderer="ubl")))
    assert found.safe_to_resend and "il primo invio era arrivato" in found.message

"""Tickstar e Galaxy Gateway, contro la Transaction API 2.1.30.

https://app.swaggerhub.com/apis/galaxygateway/Transaction-API/2.1.30, letta il 2026-12-26. Le
transazioni qui sotto hanno i campi e i valori d'esempio degli schemi ``TransactionItem``,
``CorrelationMls``, ``TransactionEventItem`` e ``TransactionArtefact``.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from einvoice import Payment, get_renderer
from einvoice.enums import NotificationType
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ValidationError,
)
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire, simulator_of
from einvoice.simulator.model import SimRequest
from einvoice.simulator.services._sbdh import opened
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters._sbdh import enveloped
from einvoice.transport.adapters.galaxygw import GalaxyGatewayTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.generic_hub import GenericHubTransport
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, lost, ok, sale

HOSTS = {"sandbox": ("https://api.test.galaxygw.com", "https://auth.test.galaxygw.com"),
         "production": ("https://api.galaxygw.com", "https://auth.tickstar.com")}
BASE = "https://api.test.galaxygw.com/transaction-api/1.0"
TOKEN = ok({"access_token": "gettone", "token_type": "bearer", "expires_in": 3600})
KEY = "e9a286e6-3e8c-4c27-975b-fe04e2319dfe"
FILE = "f5a55e45-62f5-49eb-b8e5-abc64983db16"
INVOICE = ("urn:oasis:names:specification:ubl:schema:xsd:Invoice-2::Invoice##urn:cen.eu:en16931:2017#compliant"
           "#urn:fdc:peppol.eu:2017:poacc:billing:3.0::2.1")
ORDER = ("urn:oasis:names:specification:ubl:schema:xsd:Order-2::Order##urn:fdc:peppol.eu:poacc:trns:order:3::2.1")
#: L'esempio di ``CorrelationMls``.
REFUSED = {"type": "MLS", "transactionId": "3fa85f64-5717-4562-b3fc-2c963f66afa6", "status": "REJECTED",
           "created": "2026-07-24T09:07:04Z", "updated": "2026-07-24T09:12:04Z",
           "mlsDetail": {"scheme": "peppol:mls", "code": "RE", "reason": {
               "code": "FD", "text": "C4 delivery failed, recipient no longer a customer"}}}


def _transaction(key: str = KEY, *, kind: str = INVOICE, **changes: Any) -> dict[str, Any]:
    return {"transactionId": key, "organisationId": "0a1b2c3d", "direction": "OUTBOUND", "networkType": "PEPPOL",
            "transactionSource": "EXTERNAL", "state": "COMPLETED", "transmissionStatus": "DELIVERED",
            "outcome": "SUCCESS", "documentValidationOutcome": "OK", "created": "2026-12-26T09:30:00.120Z",
            "metadata": {"messageIdentifier": "76fe1cda-8a4e-4b5a-950f-e9827ec4d569",
                         "corner1Identifier": "iso6523-actorid-upis::0007:5567212047",
                         "corner4Identifier": "iso6523-actorid-upis::0211:IT01234567897",
                         "documentIdentifier": kind, "processIdentifier": "urn:fdc:peppol.eu:2017:poacc:billing:01:1.0"},
            **changes}


def _arrived(key: str = KEY, **changes: Any) -> dict[str, Any]:
    return _transaction(key, **{"direction": "INBOUND", **changes})


def _page(*items: dict[str, Any], **links: str) -> httpx.Response:
    return ok({"pagination": {"links": {"first": f"{BASE}/transactions?paginationToken=a", **links}},
               "items": list(items)})


def _files(*found: tuple[str, str]) -> httpx.Response:
    return ok({"pagination": {"links": {"first": BASE}}, "items": [
        {"artefactId": key, "type": kind, "size": 65392, "contentType": "application/xml", "purged": False}
        for key, kind in found]})


def _transport(wire: ScriptedWire, environment: str = "sandbox", key: str = "galaxygw", **given: Any) -> Any:
    return transport_for_provider(key, wire=wire, environment=environment, **{
        "client_id": "app", "client_secret": "segreto", **given})


def _payable() -> Any:
    """Una fattura che la rete simulata non scarta: dice quando si paga (BR-CO-25)."""
    invoice = replace(sale(renderer="ubl")[1], payments=[Payment(due_date=date(2027, 1, 31))])
    return get_renderer("ubl").render(invoice), invoice


def run(work: Any) -> Any:
    return asyncio.run(work)


# ── l'invio ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("key", ["galaxygw", "tickstar"])
@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_the_invoice_leaves_in_its_envelope(key, environment):
    """``POST /transactions``: «SBDH wrapped business document for Peppol»."""
    api, auth = HOSTS[environment]
    rendered, invoice = sale(renderer="ubl")
    wire = ScriptedWire(TOKEN, ok({"transactionId": KEY}, 201, X_Ggw_Idempotent_Replayed="false"))
    result = run(_transport(wire, environment, key).transmit(rendered, invoice))
    access, request = wire.seen
    assert (access.method, str(access.url)) == ("POST", f"{auth}/oauth2/token")
    assert parse_qs(access.content.decode()) == {
        "grant_type": ["client_credentials"], "client_id": ["app"], "client_secret": ["segreto"]}
    assert (request.method, str(request.url)) == ("POST", f"{api}/transaction-api/1.0/transactions?networkType=PEPPOL")
    assert request.headers["authorization"] == "Bearer gettone"
    assert request.headers["content-type"] == "application/xml"
    assert re.fullmatch(r"[0-9a-f-]{36}", request.headers["idempotency-key"])  # da 1 a 36 caratteri
    envelope = opened(request.content)
    assert (envelope.sender, envelope.receiver, envelope.country) == ("0211:IT01234567897", "0211:IT09876543217", "IT")
    assert (envelope.document_type, envelope.instance_id) == (INVOICE, request.headers["idempotency-key"])
    assert envelope.document in rendered.content and envelope.mls_type == ""
    assert (result.status, result.provider_id, result.environment) == ("submitted", KEY, environment)


def test_the_same_invoice_has_the_same_key_and_a_corrected_one_another():
    wire = ScriptedWire(routes={"POST /oauth2/token": TOKEN, "POST /transactions": ok({"transactionId": KEY}, 201)})
    transport = _transport(wire)
    for number in ("2026/0007", "2026/0007", "2026/0008"):
        run(transport.transmit(*sale(number, renderer="ubl")))
    first, again, other = (request.headers["idempotency-key"] for request in wire.seen if "Idempotency-Key" in (
        request.headers))
    assert first == again != other


def test_all_the_confirmations_can_be_asked_for():
    wire = ScriptedWire(TOKEN, ok({"transactionId": KEY}, 201))
    run(_transport(wire, extra={"mls_type": "ALWAYS_SEND"}).transmit(*sale(renderer="ubl")))
    assert opened(wire.seen[1].content).mls_type == "ALWAYS_SEND"
    with pytest.raises(ProviderConfigError, match="ALWAYS_SEND, FAILURE_ONLY"):
        _transport(ScriptedWire(), extra={"mls_type": "tutte"})


def test_what_is_not_ubl_does_not_leave():
    wire = ScriptedWire()
    with pytest.raises(ValidationError, match="ubl"):
        run(_transport(wire).transmit(*sale()))
    assert wire.seen == []


def test_a_refusal_says_why():
    """``application/problem+json``: ``title`` e ``detail``."""
    problem = httpx.Response(400, headers={"Content-Type": "application/problem+json"}, json={
        "type": "https://docs.example/problems/invalid-input", "title": "Invalid input", "detail": "SBDH is missing"})
    with pytest.raises(DocumentRejected, match="Invalid input: SBDH is missing"):
        run(_transport(ScriptedWire(TOKEN, problem)).transmit(*sale(renderer="ubl")))


def test_an_expired_token_is_renewed_once():
    """Il ``401`` arriva senza corpo: «In most cases this is due to an expired access token»."""
    wire = ScriptedWire(TOKEN, httpx.Response(401), TOKEN, ok({"transactionId": KEY}, 201))
    assert run(_transport(wire).transmit(*sale(renderer="ubl"))).provider_id == KEY
    first, second = wire.seen[1], wire.seen[3]
    assert first.headers["idempotency-key"] == second.headers["idempotency-key"]
    with pytest.raises(CredentialsRejected):
        run(_transport(ScriptedWire(routes={
            "POST /oauth2/token": TOKEN, "POST /transactions": httpx.Response(401)}), client_id="altra").transmit(
                *sale("2026/0010", renderer="ubl")))


# ── un invio dall'esito sconosciuto ────────────────────────────────────────


def test_a_lost_answer_is_looked_for_by_the_name_of_the_envelope():
    document = sale(renderer="ubl")
    wire = ScriptedWire(TOKEN, lost())
    transport = _transport(wire)
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(*document))
    key = wire.seen[1].headers["idempotency-key"]
    other, mine = _transaction("a1"), _transaction()
    mine["metadata"]["messageIdentifier"] = key
    wire.replies.append(_page(other, mine))
    found = run(transport.recover(*document))
    assert (found.state, found.result.provider_id) == ("received", KEY)
    assert str(wire.seen[2].url) == f"{BASE}/transactions?direction=OUTBOUND&messageIdentifier={key}&limit=50"


def test_when_it_is_not_found_the_same_key_can_leave_again():
    document = sale(renderer="ubl")
    wire = ScriptedWire(TOKEN, lost(), _page(_transaction()), _page(), ok({"transactionId": KEY}, 201))
    transport = _transport(wire)
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(*document))
    found = run(transport.recover(*document))
    assert (found.state, found.safe_to_resend) == ("unknown", True)
    assert run(transport.resend(*document)).provider_id == KEY
    assert wire.seen[1].headers["idempotency-key"] == wire.seen[4].headers["idempotency-key"]


def test_a_search_that_does_not_answer_says_nothing():
    with pytest.raises(ProviderError, match="non dice se"):
        run(_transport(ScriptedWire(TOKEN, ok({"title": "?"}))).recover(*sale(renderer="ubl")))


# ── lo stato ───────────────────────────────────────────────────────────────

ERROR = {"level": "ERROR", "time": "2026-12-26T09:31:00Z", "description": "Transmission failed",
         "details": {"code": -1300, "description": "Transaction could not complete because service X was reporting Y."}}
OLDER = {"level": "ERROR", "time": "2026-12-26T09:30:30Z", "description": "Prima"}
INFO = {"level": "INFO", "time": "2026-12-26T09:32:00Z", "description": "Dopo"}
WHY = "Transmission failed: Transaction could not complete because service X was reporting Y."


@pytest.mark.parametrize("changes, status, message", [
    ({"state": "PROCESSING", "transmissionStatus": "PENDING", "outcome": None}, "pending", None),
    ({}, "delivered", None),
    ({"state": "ACKNOWLEDGED"}, "delivered", None),
    ({"transmissionStatus": "FAILED", "outcome": "FAILED", "events": [ERROR, OLDER, INFO]}, "not_delivered", WHY),
    # La piattaforma ci riprova: «FAILED can still become DELIVERED».
    ({"transmissionStatus": "FAILED", "state": "QUARANTINED", "events": [ERROR]}, "pending", WHY),
    ({"transmissionStatus": "FAILED", "state": "MANUAL_ERROR"}, "pending", "ci lavora ancora"),
    # «outcome can still resolve FAILED if a later correlation comes back negative».
    ({"outcome": "FAILED", "correlations": [REFUSED]}, "not_delivered", "recipient no longer a customer"),
    ({"outcome": "FAILED", "correlations": [{**REFUSED, "mlsDetail": {"scheme": "peppol:mls", "code": "RE", "reason": {
        "code": "BV", "text": "Invoice does not match a known purchase order"}}}]}, "rejected", "known purchase order"),
    ({"outcome": "FAILED", "correlations": [{**REFUSED, "mlsDetail": None}]}, "rejected", "Respinta"),
    # Nessuna risposta entro il termine: la consegna resta riuscita.
    ({"outcome": "FAILED", "correlations": [{"type": "MLS", "status": "ASSUMED_REJECTED"}], "events": [ERROR]},
     "delivered", WHY),
    ({"correlations": [{"type": "MLS", "status": "ACCEPTED"}]}, "delivered", None),
])
def test_the_status_counts_the_answer_of_who_received_it(changes, status, message):
    wire = ScriptedWire(TOKEN, ok(_transaction(**changes)))
    found = run(_transport(wire).fetch_status(KEY))
    assert str(wire.seen[1].url) == f"{BASE}/transactions/{KEY}"
    assert (found.status, found.sdi_status) == (status, changes.get("transmissionStatus", "DELIVERED"))
    assert (message or "") in (found.message or "") and bool(message) == bool(found.message)


def test_the_access_is_tried_with_a_ping():
    wire = ScriptedWire(TOKEN, httpx.Response(200))
    assert run(_transport(wire).check_access())
    assert str(wire.seen[1].url) == f"{BASE}/secure-ping"


# ── ciò che arriva ─────────────────────────────────────────────────────────


def test_only_the_invoices_are_listed():
    order = _arrived("a3", kind=ORDER, state="COMPLETED")
    wire = ScriptedWire(TOKEN, _page(_arrived(), order, _arrived("a2", state="ACKNOWLEDGED")))
    page = run(_transport(wire).list_received(since=datetime(2026, 12, 1, tzinfo=UTC)))
    url = urlsplit(str(wire.seen[1].url))
    assert url.path == "/transaction-api/1.0/transactions" and parse_qs(url.query) == {
        "direction": ["INBOUND"], "networkType": ["PEPPOL"], "state": ["COMPLETED,ACKNOWLEDGED"],
        "createdAfter": ["2026-12-01T00:00:00Z"], "sort": ["created,transactionId"], "limit": ["50"]}
    first, second = page.documents
    assert (first.provider_id, first.sender, first.confirmed) == (KEY, "0007:5567212047", False)
    assert first.received_at == datetime(2026, 12, 26, 9, 30, 0, 120000, tzinfo=UTC)
    assert second.confirmed is True and page.next is None and "altri 1 documenti" in page.message


def test_the_next_page_is_asked_where_the_first_one_was():
    """``links.next`` è un indirizzo intero: il gettone non va a un altro host."""
    wire = ScriptedWire(TOKEN, _page(_arrived(), next="https://altro.example/x?paginationToken=k9qk1po0"), _page())
    transport = _transport(wire)
    page = run(transport.list_received())
    assert "createdAfter" not in str(wire.seen[1].url)
    assert run(transport.list_received(after=page.next)).next is None
    assert str(wire.seen[2].url) == f"{BASE}/transactions?paginationToken=k9qk1po0"


def test_the_file_is_the_envelope_as_it_arrived():
    """``INBOUND_SOURCE``: «The original payload as received for an inbound transaction»."""
    rendered, invoice = sale(renderer="ubl")
    content = enveloped(rendered.content, instance_id="118e3040", at=datetime(2026, 12, 26, tzinfo=UTC))
    wire = ScriptedWire(TOKEN, ok(_arrived()), _files((FILE, "INBOUND_SOURCE")),
                        httpx.Response(200, content=content, headers={"Content-Type": "application/xml"}))
    found = run(_transport(wire).fetch_received(KEY))
    assert [str(request.url) for request in wire.seen[1:]] == [
        f"{BASE}/transactions/{KEY}", f"{BASE}/transactions/{KEY}/artefacts?type=INBOUND_SOURCE&limit=50",
        f"{BASE}/transactions/{KEY}/artefacts/{FILE}"]
    assert found.content == content and found.invoices()[0].number == invoice.number
    assert (found.provider_id, found.sender, found.filename, found.problem) == (
        KEY, "0007:5567212047", f"{KEY}.xml", "")


def test_a_document_the_platform_refused_comes_with_the_reason():
    """«When Tickstar rejects an incoming document by itself […] it sends the rejection (RE) back to the sender and
    the transaction stays COMPLETED»: registrata come buona sarebbe una fattura che per chi vende non c'è."""
    refused = _arrived(outcome="FAILED", events=[ERROR])
    wire = ScriptedWire(TOKEN, _page(refused), ok(refused), _files((FILE, "INBOUND_SOURCE")),
                        httpx.Response(200, content=sale(renderer="ubl")[0].content))

    async def everything() -> list[Any]:
        return [document async for document in _transport(wire).received(confirm=True)]

    document, = run(everything())
    assert document.content and "già respinta al mittente" in document.problem and WHY in document.problem
    assert not any(request.method == "PUT" for request in wire.seen), "non si conferma"


def test_a_purged_document_says_so():
    gone = ok({"items": [{"artefactId": FILE, "type": "INBOUND_SOURCE", "size": 1, "contentType": "", "purged": True}]})
    with pytest.raises(ProviderError, match="PURGED"):
        run(_transport(ScriptedWire(TOKEN, ok(_arrived(state="PURGED")), gone)).fetch_received(KEY))


def test_a_document_is_acknowledged_without_a_body():
    """Senza corpo la conferma non manda un esito che nessuno ha deciso."""
    wire = ScriptedWire(TOKEN, httpx.Response(204))
    run(_transport(wire).confirm_received(KEY))
    assert (wire.seen[1].method, str(wire.seen[1].url), wire.seen[1].content) == (
        "PUT", f"{BASE}/transactions/{KEY}/acknowledge", b"")


@pytest.mark.parametrize("state, fine", [("ACKNOWLEDGED", True), ("PROCESSING", False)])
def test_acknowledging_twice_is_fine_and_too_early_is_not(state, fine):
    conflict = ok({"type": "about:blank", "title": "The transaction cannot be acknowledged"}, 409)
    transport = _transport(ScriptedWire(TOKEN, conflict, ok(_arrived(state=state))))
    if fine:
        run(transport.confirm_received(KEY))
    else:
        with pytest.raises(ProviderError, match="cannot be acknowledged"):
            run(transport.confirm_received(KEY))


# ── la prova di consegna ───────────────────────────────────────────────────


def test_the_answer_of_the_receiving_access_point_is_the_proof():
    """``C2_C3_AP_RESPONSE``: «The response from receiving Access Point in an outbound scenario»."""
    receipt = b"<S12:Envelope xmlns:S12='http://www.w3.org/2003/05/soap-envelope'/>"
    wire = ScriptedWire(TOKEN, ok(_transaction()), _files((FILE, "C2_C3_AP_RESPONSE"), ("x", "OUTBOUND_SOURCE")),
                        httpx.Response(200, content=receipt))
    proof, = run(_transport(wire).fetch_evidence(KEY))
    assert str(wire.seen[2].url) == f"{BASE}/transactions/{KEY}/artefacts?type=C2_C3_AP_RESPONSE&limit=50"
    assert str(wire.seen[3].url) == f"{BASE}/transactions/{KEY}/artefacts/{FILE}"
    assert (proof.kind, proof.content, proof.provider_id) == ("delivery", receipt, KEY)
    assert proof.filename == f"{KEY}_{FILE}.xml"


@pytest.mark.parametrize("word", ["PENDING", "FAILED"])
def test_the_answer_to_a_failed_delivery_is_not_a_proof(word):
    wire = ScriptedWire(TOKEN, ok(_transaction(transmissionStatus=word)))
    assert run(_transport(wire).fetch_evidence(KEY)) == [] and len(wire.seen) == 2


# ── le notifiche ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("changes, kind, positive", [
    ({}, NotificationType.DELIVERED, True),
    ({"transmissionStatus": "FAILED", "outcome": "FAILED", "events": [ERROR]}, NotificationType.NOT_DELIVERED, True),
    ({"outcome": "FAILED", "correlations": [REFUSED]}, NotificationType.NOT_DELIVERED, True),
    ({"outcome": "FAILED", "correlations": [{**REFUSED, "mlsDetail": None}]}, NotificationType.REJECTED, False),
])
def test_a_notification_carries_the_whole_transaction(changes, kind, positive):
    transport = _transport(ScriptedWire())
    found = transport.parse_notification(_transaction(**changes))
    assert (found.type, found.positive, found.provider_id) == (kind, positive, KEY)
    assert bool(found.message) == bool(changes)


def test_what_is_not_about_a_sent_invoice_is_not_an_outcome():
    transport = _transport(ScriptedWire())
    # Il Message Level Status che la piattaforma manda da sé è una transazione in partenza.
    status = _transaction(kind="urn:oasis:names:specification:ubl:schema:xsd:ApplicationResponse-2::"
                               "ApplicationResponse##urn:peppol:edec:mls:1.0::2.1", transactionSource="GENERATED")
    assert transport.parse_notification(status) is None
    assert transport.parse_notification(_transaction(transmissionStatus="FAILED", state="QUARANTINED")) is None
    assert transport.parse_notification(_arrived()) is None and transport.parse_received(_transaction()) is None
    assert transport.parse_received(_arrived(kind=ORDER)) is None
    assert transport.parse_received(_arrived()).provider_id == KEY


# ── chi c'era prima ────────────────────────────────────────────────────────


def test_who_wraps_the_document_alone_still_can():
    """La busta scritta da chi chiama parte com'è, e con un ``upload_path`` suo parte com'è qualunque cosa."""
    rendered, invoice = sale(renderer="ubl")
    mine = replace(rendered, content=enveloped(rendered.content, instance_id="mia", at=datetime.now(UTC)))
    wire = ScriptedWire(TOKEN, ok({"transactionId": KEY}, 201), ok({"transactionId": KEY}, 201))
    run(_transport(wire).transmit(mine, invoice))
    assert wire.seen[1].content == mine.content
    plain = _transport(wire, extra={"upload_path": "/transactions?networkType=PEPPOL&transformationId=b5168f9b"})
    assert type(plain) is GenericHubTransport
    run(plain.transmit(rendered, invoice))
    assert wire.seen[2].content == rendered.content


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
def test_the_form_of_the_past_reaches_the_same_platform():
    """Senza ``environment=`` un segno sbagliato non ferma la costruzione: lo dice la prima chiamata."""
    wire = ScriptedWire(ok({"transactionId": KEY}, 201))
    config = {"api_key": "gettone", "base_url": "https://api.galaxygw.com/transaction-api/1.0", "wire": wire}
    transport = get_transport("hub", TransportConfig(name="galaxygw", **config))
    assert isinstance(transport, GalaxyGatewayTransport)
    assert run(transport.transmit(*sale(renderer="ubl"))).provider_id == KEY
    wrong = get_transport("hub", TransportConfig(name="galaxygw", **config, extra={"mls_type": "tutte"}))
    with pytest.raises(ProviderError, match="ALWAYS_SEND"):
        run(wrong.transmit(*sale(renderer="ubl")))
    assert len(wire.seen) == 1


# ── il simulatore ──────────────────────────────────────────────────────────


def test_the_simulator_refuses_what_the_platform_would():
    transport = transport_for_provider("galaxygw", environment="simulator")
    result = run(transport.transmit(*_payable()))
    handle = simulator_of(transport).provider.handle
    seen = simulator_of(transport).document(result.provider_id).notes["source"]
    token = run(transport._access.token())

    def answer(body: bytes = seen, query: str = "?networkType=PEPPOL", **headers: str) -> int:
        return handle(SimRequest.build("POST", f"{transport.base}/transactions{query}", {
            "Authorization": f"Bearer {token}", "Content-Type": "application/xml",
            **{name.replace("_", "-"): value for name, value in headers.items()}}, body)).status

    assert answer() == 201
    assert answer(query="") == 400 and answer(Idempotency_Key="x" * 37) == 400
    assert answer(Content_Type="application/json") == 415 and answer(Authorization="") == 401
    assert answer(opened(seen).document) == 400, "senza busta"
    assert answer(seen.replace(b"0211:IT09876543217<", b"0211:IT00000000000<")) == 400, "un altro destinatario"
    assert answer(b"") == 400


def test_the_simulator_tells_the_documents_apart():
    transport = transport_for_provider("tickstar", environment="simulator", company_id="SE556721204701")
    run(transport.transmit(*sale(renderer="ubl")))

    async def everything(**asked: Any) -> list[Any]:
        return [document async for document in transport.received(**asked)]

    found = run(everything())
    assert found and all(document.invoices() for document in found)
    assert {document.provider_id for document in found} == {one.key for one in simulator_of(transport).arrivals}
    one = run(transport.list_received(limit=1))
    two = run(transport.list_received(after=one.next, limit=1))
    assert [document.provider_id for document in (*one, *two)] == [document.provider_id for document in found[:2]]
    assert run(everything(since=date(2030, 1, 1))) == []
    run(everything(confirm=True))
    run(transport.confirm_received(found[0].provider_id))  # di nuovo: è già a posto
    assert run(everything(confirm=True)) == []


@pytest.mark.parametrize("scenario, status, proofs", [
    ("delivered", "delivered", 1), ("rejected", "rejected", 1), ("not_delivered", "not_delivered", 0),
    ("late_delivery", "delivered", 1), ("unknown_recipient", "not_delivered", 0), ("stuck", "pending", 0)])
def test_the_simulator_tells_every_ending(scenario, status, proofs):
    wire = simulated_wire("galaxygw", scenario=scenario)
    transport = transport_for_provider("galaxygw", wire=wire)
    result = run(transport.transmit(*_payable()))
    found = run(transport.fetch_status(result.provider_id))
    assert found.status == status and bool(found.message) == (status in ("rejected", "not_delivered"))
    assert len(run(transport.fetch_evidence(result.provider_id))) == proofs
    told = [transport.parse_notification(hook.payload) for hook in wire.webhooks()]
    assert [one.target_state().value for one in told if one] == ([] if status == "pending" else [status])


def test_while_the_platform_retries_the_invoice_is_not_lost():
    """Fra il primo tentativo e il secondo la consegna è fallita, ma non è finita."""
    clock = MockClock(datetime(2026, 12, 7, 9, 0, tzinfo=UTC))
    wire = simulated_wire("galaxygw", scenario="late_delivery", step=60, clock=clock)
    transport = transport_for_provider("galaxygw", wire=wire)
    result = run(transport.transmit(*_payable()))
    seen = []
    for _ in range(4):
        seen.append(run(transport.fetch_status(result.provider_id)).status)
        clock.advance(seconds=60)
    assert seen[0] == "pending" and seen[-1] == "delivered" and "not_delivered" not in seen

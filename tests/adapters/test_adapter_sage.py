"""Sage crea la fattura e ne carica il file, contro le sue pagine pubbliche.

Lette il 2026-12-26 sotto https://developer.sage.com/e-invoicing/docs/v1.15.0/:
get-started/{environments,authentication},
guides/send-e-invoices/{send-an-e-invoice,upload-attachments,invoice-validation/french-ubl-validation},
references/electronic-addresses, guides/invoicing-scenarios/self-billing-france,
guides/invoice-lifecycle/{invoice-statuses,retrieve-a-status-update}, support/processing-error-codes,
resources/best-practices. Ciò che arriva e le risposte sono in ``test_adapter_sage_received.py``.
"""
from __future__ import annotations

import asyncio
import uuid
import warnings
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from contract_tools import form
from einvoice import Address, DocumentType, Invoice, LineItem, Party, Payment, get_renderer
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    EInvoiceWarning,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
    ValidationError,
)
from einvoice.formats.base import RenderedDocument
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire, simulator_of
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.adapters.sage import SageTransport
from wire_tools import ScriptedWire, lost, ok, sale

LIVE, TEST = "https://api.e-invoicing.sage.com", "https://api-sbx.e-invoicing.sage.com"
DATASET = "1f1f72ad-c3a1-68e1-98ec-1e0b2bd35d51"
KEY, OTHER = "497f6eca-6276-4993-bfeb-53cbbbba6f08", "362e8bdb-b2a8-4b73-9c5d-9d57eb0af3af"
POINT = "68fbeae6-9f96-4632-8631-1f7bd70a77af"
ALL, ONE = f"/datasets/{DATASET}/e-invoices", f"/datasets/{DATASET}/e-invoices/{KEY}"
APP = {"client_id": "applicazione", "client_secret": "segreto"}
TOKEN = ok({"access_token": "gettone", "token_type": "Bearer", "expires_in": 3600})
BUCKET, SIGNED = "https://my-bucket-name.s3.amazonaws.com", "X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=fe%2F01"
LINK = f"{BUCKET}/documents/invoice.xml?{SIGNED}"
NOW = datetime(2026, 12, 26, 10, tzinfo=UTC)
SIREN, SIRET = "123456782", "12345678200010"
#: La UBL del pacchetto è quella europea: di che cosa vuole in più la Francia parlano due prove sole.
pytestmark = pytest.mark.filterwarnings("ignore:.*regole francesi:einvoice.errors.EInvoiceWarning")


def french(*, seller: dict[str, Any] | None = None, buyer: dict[str, Any] | None = None,
           kind: DocumentType = DocumentType.INVOICE) -> tuple[RenderedDocument, Invoice]:
    """Una fattura fra due aziende francesi, con due aliquote, e la sua UBL."""
    invoice = Invoice(
        number="F-2026-0007", date=date(2026, 12, 26), document_type=kind,
        seller=Party(**{"name": "Atelier Dubois SARL", "vat_number": "FR11123456782", "country_code": "FR",
                        "address": Address("12 rue de la Paix", "75002", "Paris", country="FR"),
                        "endpoint_id": SIREN, "endpoint_scheme": "0225", **(seller or {})}),
        buyer=Party(**{"name": "Boulangerie Martin SAS", "vat_number": "FR14987654324", "country_code": "FR",
                       "address": Address("3 rue du Four", "69001", "Lyon", country="FR"),
                       "endpoint_id": "987654324", "endpoint_scheme": "0225", **(buyer or {})}),
        lines=[LineItem("Conseil", Decimal(1), Decimal(800), Decimal(20)),
               LineItem("Livres", Decimal(1), Decimal(200), Decimal("5.5"))],
        payments=[Payment(due_date=date(2027, 1, 25))])
    return get_renderer("ubl", customization="urn:cen.eu:en16931:2017").render(invoice), invoice


def hybrid(xml: bytes) -> bytes:
    """Un PDF con la fattura dentro, quanto basta a chi la cerca."""
    return b"%PDF-1.7\n1 0 obj\n<< /Type /EmbeddedFile >>\nstream\n" + xml + b"\nendstream\nendobj\n%%EOF\n"


def _sage(*replies: Any, environment: str = "production", point: str = POINT, **given: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(TOKEN, *replies)
    wire.now = lambda: NOW  # type: ignore[attr-defined]
    extra = {**APP, **({"access_point_id": point} if point else {})}
    return transport_for_provider(
        "sage", environment=environment, company_id=DATASET, extra=extra, wire=wire, **given), wire


def _created(link: str | None = LINK, key: str = KEY, at: datetime = NOW) -> httpx.Response:
    """La risposta alla creazione, come nella pagina."""
    file = {"filename": "invoice.xml", "mimetype": "ubl-2.1/xml", "filetype": "UBL"}
    return ok({"data": {"type": "e-Invoice", "id": key, "attributes": {
        "attachments": [{**file, **({} if link is None else {"uploadUrl": link})}]},
        "meta": {"createdAt": at.isoformat(), "createdSource": "applicazione"}}}, 201)


def _points(**named: str) -> httpx.Response:
    """``GET /datasets/{datasetId}/accesspoints``: nome → stato."""
    return ok({"data": [{"type": "AccessPoint", "id": f"{name}-id", "attributes": {
        "name": name, "status": status, "connectionId": None}} for name, status in named.items()]})


def _record(status: str = "Approved", key: str = KEY, *, code: str | None = None, reasons: dict[str, Any] | None = None,
            file: dict[str, Any] | None = None, at: datetime = NOW, **attributes: Any) -> httpx.Response:
    """Una fattura aperta. Con ``code`` l'ultimo passaggio, a «Rejected», non è riuscito."""
    now = {"statusId": "7d1c2a9e-3b4f-4e8a-9c21-5f6a7b8c9d03", "statusCode": "x", "status": status,
           "operationStatus": "COMPLETED", "errorCode": None, "statusAttributes": reasons or {}}
    history = [{**now, "meta": {"createdAt": "2026-12-26T09:00:00.0000000Z"}}]
    if code:
        history.insert(0, {**now, "status": "Issued by platform", "operationStatus": "ERROR", "errorCode": code,
                           "meta": {"createdAt": "2026-12-26T09:05:00.0000000Z"}})
    return ok({"data": {"type": "e-Invoice", "id": key, "attributes": {
        "currentStatus": now, "history": history, "attachments": [file or {"attachmentStatus": "UPLOADED"}],
        **attributes}, "meta": {"createdAt": at.isoformat()}}})


EMPTY = {"attachmentStatus": "PENDING"}


def run(work: Any) -> Any:
    return asyncio.run(work)


def attributes(wire: ScriptedWire, index: int = 1) -> dict[str, Any]:
    return wire.body(index)["data"]["attributes"]


# ── l'invio ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("environment", "host", "audience"), [
    ("production", LIVE, "snet-cloudops/network/api"), ("sandbox", TEST, "snet-cloudops/sbx/network/api")])
def test_an_invoice_is_created_and_then_its_file_is_loaded(environment, host, audience):
    transport, wire = _sage(_created(), httpx.Response(200), environment=environment)
    rendered, invoice = french()
    assert isinstance(transport, SageTransport)

    result = run(transport.transmit(rendered, invoice))

    entry, create, load = wire.seen
    assert str(entry.url) == "https://id.sage.com/oauth/token"
    assert form(entry) == {"grant_type": "client_credentials", **APP, "audience": audience}

    assert (create.method, str(create.url)) == ("POST", host + ALL)
    assert create.headers["authorization"] == "Bearer gettone"
    assert create.headers["accept"] == create.headers["content-type"] == "application/vnd.api+json"
    key = create.headers["idempotency-key"]
    assert uuid.UUID(key)
    assert wire.body(1) == {"data": {"type": "e-Invoice", "attributes": {
        "attachments": [{"filename": rendered.filename, "mimetype": "ubl-2.1/xml", "filetype": "UBL"}],
        "sender": {"accessPointAddressType": "fr.siren", "accessPointAddress": SIREN},
        "recipient": {"accessPointAddressType": "fr.siren", "accessPointAddress": "987654324"},
        "accessPointId": POINT, "eInvoiceTypeCode": "AR_Invoice", "erpInvoiceId": key}}}

    # «The pre-signed URL authorizes the upload. Do not add the Sage ID bearer token».
    assert (load.method, str(load.url)) == ("PUT", LINK)
    assert load.headers["content-type"] == "ubl-2.1/xml" and "authorization" not in load.headers
    assert load.content == rendered.content
    assert (result.provider_id, result.status) == (KEY, "submitted")
    assert "X-Amz" not in repr(result)


def test_the_only_connected_access_point_needs_no_choice():
    transport, wire = _sage(_points(Demo="CONNECTED", Francia="DISCONNECTED"), _created(), httpx.Response(200),
                            point="")
    run(transport.transmit(*french()))
    assert wire.calls[1] == f"GET /datasets/{DATASET}/accesspoints"
    assert attributes(wire, 2)["accessPointId"] == "Demo-id"


@pytest.mark.parametrize(("points", "listed"), [
    ({"Francia": "DISCONNECTED"}, "nessuno"),
    ({"Demo": "CONNECTED", "Francia": "CONNECTED"}, "Demo (Demo-id), Francia (Francia-id)")])
def test_without_one_access_point_nothing_is_created(points, listed):
    transport, wire = _sage(_points(**points), point="")
    with pytest.raises(ProviderError, match="access_point_id") as error:
        run(transport.transmit(*french()))
    assert listed in str(error.value)
    assert len(wire.seen) == 2


def test_the_access_check_reads_the_access_points():
    transport, wire = _sage(_points(Demo="CONNECTED"), point="Demo-id")
    assert run(transport.check_access()) is True and wire.calls[1:] == [f"GET /datasets/{DATASET}/accesspoints"]
    transport, _ = _sage(_points(Demo="CONNECTED"))
    with pytest.raises(ProviderError, match="Demo-id"):
        run(transport.check_access())


# ── che cosa è il documento, e a chi va ────────────────────────────────


@pytest.mark.parametrize(("kind", "before", "after", "called"), [
    (DocumentType.INVOICE, b">380<", b">380<", "AR_Invoice"), (DocumentType.INVOICE, b">380<", b">389<", "AP_Invoice"),
    (DocumentType.CREDIT_NOTE, b">381<", b">381<", "AR_CreditNote"),
    (DocumentType.CREDIT_NOTE, b">381<", b">261<", "AP_CreditNote")])
def test_a_document_issued_by_the_buyer_travels_the_other_way(kind, before, after, called):
    """«Self-billed invoice (389)»: manda chi compra, e riceve chi vende."""
    transport, wire = _sage(_created(), httpx.Response(200))
    rendered, invoice = french(kind=kind)
    assert rendered.content.count(before) == 1
    run(transport.transmit(replace(rendered, content=rendered.content.replace(before, after)), invoice))
    sent, ends = attributes(wire), [SIREN, "987654324"]
    assert sent["eInvoiceTypeCode"] == called
    assert [sent[role]["accessPointAddress"] for role in ("sender", "recipient")] == (
        ends if called.startswith("AR") else ends[::-1])


@pytest.mark.parametrize("own", [True, False], ids=["invoice", "file_only"])
def test_a_factur_x_travels_alone(own):
    transport, wire = _sage(_created(), httpx.Response(200))
    rendered, invoice = french()
    content = hybrid(rendered.content)
    given = invoice if own else SimpleNamespace(validate=lambda: None)
    run(transport.transmit(replace(rendered, content=content, filename="F-7.pdf", mime="application/pdf"), given))
    assert attributes(wire)["attachments"] == [
        {"filename": "F-7.pdf", "mimetype": "application/pdf", "filetype": "FacturX"}]
    assert attributes(wire)["recipient"]["accessPointAddress"] == "987654324"
    assert wire.seen[2].headers["content-type"] == "application/pdf" and wire.seen[2].content == content


@pytest.mark.parametrize("content", [
    sale()[0].content, get_renderer("cii").render(french()[1]).content, b"%PDF-1.7\n%%EOF\n", b"numero;data\n"],
    ids=["fatturapa", "cii", "plain_pdf", "csv"])
def test_another_file_stops_before_any_request(content):
    transport, wire = _sage()
    rendered, invoice = french()
    with pytest.raises(ValidationError):
        run(transport.transmit(replace(rendered, content=content), invoice))
    assert wire.seen == []


@pytest.mark.parametrize(("party", "kind", "address"), [
    ({"endpoint_id": SIREN}, "fr.siren", SIREN),
    ({"endpoint_id": f"{SIREN}_{SIRET}"}, "fr.sirensiret", f"{SIREN}_{SIRET}"),
    ({"endpoint_id": f"{SIREN}_{SIRET}_SERV1"}, "fr.sirensiret_routing", f"{SIREN}_{SIRET}_SERV1"),
    ({"endpoint_id": f"{SIREN}_ACHATS"}, "fr.siren_suffix", f"{SIREN}_ACHATS"),
    ({"endpoint_id": None, "registration_number": "123 456 782 00010"}, "fr.siren", SIREN),
    ({"endpoint_id": None}, "fr.siren", SIREN),
    ({"endpoint_id": "FR11123456782", "endpoint_scheme": "9957"}, "fr.siren", SIREN)],
    ids=["siren", "siret", "routing", "suffix", "from_siret", "from_vat", "other_scheme"])
def test_an_address_is_told_with_its_type(party, kind, address):
    """references/electronic-addresses: SIREN, SIREN_SIRET, SIREN_SIRET_CODICE, SIREN_SUFFISSO."""
    transport, wire = _sage(_created(), httpx.Response(200))
    run(transport.transmit(*french(buyer={"vat_number": "FR11123456782", **party})))
    assert attributes(wire)["recipient"] == {"accessPointAddressType": kind, "accessPointAddress": address}


@pytest.mark.parametrize("party", [
    {"endpoint_id": "12345"}, {"endpoint_id": f"{SIREN}-ACHATS"},
    {"endpoint_id": None, "vat_number": "DE123456788", "country_code": "DE",
     "address": Address("Hauptstr. 1", "10115", "Berlin", country="DE")}], ids=["short", "dash", "german"])
def test_without_a_french_address_nothing_is_created(party):
    transport, wire = _sage()
    with pytest.raises(ValidationError, match="0225") as error:
        run(transport.transmit(*french(buyer=party)))
    assert wire.seen == [] and "12345" not in str(error.value)


def test_what_the_french_rules_want_is_told_and_the_invoice_leaves():
    """«Passing validation in the demo does not confirm that a document will pass production checks»."""
    transport, _ = _sage(_created(), httpx.Response(200))
    with pytest.warns(EInvoiceWarning, match="regole francesi") as told:
        assert run(transport.transmit(*french())).provider_id == KEY
    message = str(told[0].message)
    assert all(rule in message for rule in ("BR-FR-05", "BR-FR-08", "BR-FR-10")) and SIREN not in message


def test_a_complete_french_invoice_gets_no_warning():
    rendered, invoice = french(seller={"registration_number": SIREN})
    text = rendered.content.decode()
    notes = "".join(f"<cbc:Note>#{code}#{said}</cbc:Note>" for code, said in (
        ("PMT", "Frais de recouvrement : 40 euros"), ("PMD", "Trois fois le taux légal"), ("AAB", "Pas d'escompte")))
    for before, after in (("urn:fdc:peppol.eu:2017:poacc:billing:01:1.0", "S1"),
                          ("</cbc:InvoiceTypeCode>", f"</cbc:InvoiceTypeCode>{notes}")):
        assert text.count(before) == 1
        text = text.replace(before, after)
    transport, _ = _sage(_created(), httpx.Response(200))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        run(transport.transmit(replace(rendered, content=text.encode()), invoice))


# ── una risposta persa ─────────────────────────────────────────────────


def test_a_lost_creation_is_searched_by_its_key_and_then_repeated():
    transport, wire = _sage(lost(), ok({"data": [], "meta": {"count": 0, "hasMore": False}}), _created(),
                            httpx.Response(200))
    rendered, invoice = french()
    with pytest.raises(OutcomeUnknown) as error:
        run(transport.transmit(rendered, invoice))
    key = wire.seen[1].headers["idempotency-key"]

    found = run(transport.recover(rendered, invoice, raw=error.value.raw))
    asked = wire.seen[2]
    assert asked.url.path == ALL and dict(asked.url.params) == {
        "filter": f"erpInvoiceId eq '{key}' and createdAt ge 2026-09-30T10:00:00Z and createdAt le 2026-12-27T10:00:00Z"}
    # «Non c'è» non basta a dire che non è arrivata: la stessa chiave però non ne crea una seconda.
    assert found.result is None and found.safe_to_resend
    run(transport.transmit(rendered, invoice))
    assert wire.seen[3].headers["idempotency-key"] == key and wire.seen[3].content == wire.seen[1].content


def test_an_invoice_found_by_its_key_is_not_sent_again():
    entry = {"type": "e-Invoice", "id": KEY, "attributes": {"eInvoiceTypeCode": "AR_Invoice",
             "availableAttachments": 1}, "meta": {"createdAt": "2026-12-26T09:42:13.336145Z"}}
    transport, wire = _sage(ok({"data": [{**entry, "id": OTHER, "attributes": {"availableAttachments": 0}}, entry]}))
    rendered, invoice = french()
    assert run(transport.resend(rendered, invoice)).provider_id == KEY
    assert len(wire.seen) == 2


@pytest.mark.parametrize(("reply", "kind"), [
    (lost(), OutcomeUnknown), (httpx.Response(504), OutcomeUnknown), (lost(httpx.ConnectError), ProviderUnreachable),
    (httpx.Response(503), ProviderUnreachable), (httpx.Response(400, text="<Error>IncompleteBody</Error>"),
                                                 DocumentRejected)],
    ids=["lost", "gateway", "unreachable", "busy", "refused"])
def test_a_file_that_does_not_load_leaves_the_invoice_to_find(reply, kind):
    transport, wire = _sage(_created(), reply, _record("New", file=EMPTY), _record("Submitted"))
    rendered, invoice = french()
    with pytest.raises(kind) as error:
        run(transport.transmit(rendered, invoice))
    assert error.value.raw["id"] == KEY
    assert "amazonaws" not in f"{error.value} {error.value.raw}"

    waiting = run(transport.recover(rendered, invoice, raw=error.value.raw))
    assert waiting.result is None and waiting.safe_to_resend and "file" in waiting.message
    assert run(transport.recover(rendered, invoice, raw=error.value.raw)).result.provider_id == KEY
    assert [str(seen.url) for seen in wire.seen[3:]] == [LIVE + ONE] * 2


# ── l'indirizzo del file ───────────────────────────────────────────────


@pytest.mark.parametrize("link", [None, "", "http://my-bucket-name.s3.amazonaws.com/documents/invoice.xml?X-Amz=1",
                                  "/documents/invoice.xml", "ftp://files.example/invoice.xml"])
def test_the_file_goes_only_to_an_https_address(link):
    transport, wire = _sage(_created(link))
    with pytest.raises(ProviderError, match="https") as error:
        run(transport.transmit(*french()))
    assert len(wire.seen) == 2 and error.value.raw["id"] == KEY
    assert not link or link not in str(error.value)


def test_a_file_already_loaded_is_a_sent_invoice():
    """Con la stessa chiave torna l'indirizzo di prima, che è scaduto."""
    transport, wire = _sage(_created(), httpx.Response(403, text="Request has expired"), _record("Submitted"))
    assert run(transport.transmit(*french())).provider_id == KEY
    assert wire.calls[-1] == f"GET {ONE}"


def test_an_invoice_left_empty_is_replaced_by_another():
    expired, old = httpx.Response(403, text="Request has expired"), NOW - timedelta(hours=2)
    transport, wire = _sage(_created(at=old), expired, _record("New", file=EMPTY, at=old), _created(key=OTHER),
                            httpx.Response(200))
    assert run(transport.transmit(*french())).provider_id == OTHER
    first, second = wire.seen[1], wire.seen[4]
    assert first.headers["idempotency-key"] != second.headers["idempotency-key"]
    assert first.content == second.content  # l'erpInvoiceId resta quello con cui si cerca


def test_an_invoice_just_created_and_still_empty_is_not_replaced():
    transport, wire = _sage(_created(), httpx.Response(403), _record("New", file=EMPTY))
    with pytest.raises(ProviderError, match="fra un'ora") as error:
        run(transport.transmit(*french()))
    assert not isinstance(error.value, CredentialsRejected)
    assert error.value.raw == {"id": KEY, "status_code": 403} and len(wire.seen) == 4


# ── lo stato ───────────────────────────────────────────────────────────

REFUSED = {"rejectionData": [{"reasonCode": "DEST_ERR", "notes": "The recipient information is incorrect."}]}


@pytest.mark.parametrize(("answer", "status", "told"), [
    (_record("Approved"), "accepted", None),
    (_record("Refused", reasons=REFUSED), "rejected", "DEST_ERR: The recipient information is incorrect."),
    (_record("Submitted", code="ERR-SENDING-DOC-004"), "pending", "non rimandarla"),
    (_record("Submitted", code="ERR-RECEIVING-NOT-26"), "not_delivered", "NON_TRANSMISE"),
    (_record("Submitted", code="ERR-SENDING-DOC-009"), "error", "già stata trasmessa"),
    (_record("New", file={"attachmentStatus": "QUARANTINED"}), "error", "antivirus"),
    (_record("New", file=EMPTY), "pending", "senza non parte")],
    ids=["approved", "refused", "retried_by_sage", "no_platform", "duplicate", "quarantined", "no_file"])
def test_a_status_says_also_what_did_not_work(answer, status, told):
    """retrieve-a-status-update e processing-error-codes: uno stato non riuscito sta nella cronologia."""
    transport, wire = _sage(answer)
    read = run(transport.fetch_status(KEY))
    assert read.status == status and (read.message is None if told is None else told in read.message)
    assert str(wire.seen[1].url) == LIVE + ONE


# ── accesso ed errori ──────────────────────────────────────────────────


def test_an_expired_token_is_renewed_once_and_the_key_stays():
    transport, wire = _sage(httpx.Response(401), TOKEN, _created(), httpx.Response(200))
    run(transport.transmit(*french()))
    assert wire.calls == ["POST /oauth/token", f"POST {ALL}"] * 2 + ["PUT /documents/invoice.xml"]
    assert wire.seen[1].headers["idempotency-key"] == wire.seen[3].headers["idempotency-key"]


@pytest.mark.parametrize(("body", "told"), [
    ({"errors": [{"status": 400, "title": "Bad Request", "detail": "Unknown address type",
                  "source": {"pointer": "/data/attributes/recipient"}}]},
     "Bad Request: Unknown address type (/data/attributes/recipient)"),
    ({"type": "https://tools.ietf.org/html/rfc9110#section-15.5.1", "title": "Bad Request", "status": 400,
      "detail": "Access point not connected"}, "Access point not connected")], ids=["json_api", "problem"])
def test_a_refusal_carries_the_words_of_sage(body, told):
    transport, _ = _sage(ok(body, 400))
    with pytest.raises(DocumentRejected) as error:
        run(transport.transmit(*french()))
    assert told in str(error.value)


def test_written_as_in_0_12():
    """Il costruttore non rifiuta: lo dice la prima chiamata. A un indirizzo di chi chiama va la
    richiesta di allora."""
    config = {"name": "sage", "api_key": "chiave"}
    wire = ScriptedWire(ok({"id": "7"}))
    late = get_transport("hub", TransportConfig(**config, wire=wire))
    assert isinstance(late, SageTransport)
    with pytest.raises(ProviderError, match="company_id"):
        run(late.transmit(*french()))
    assert wire.seen == []
    mine = get_transport("hub", TransportConfig(**config, base_url="https://ponte.example/api", wire=wire))
    assert not isinstance(mine, SageTransport)
    assert run(mine.transmit(*sale())).provider_id == "7" and wire.calls == ["POST /api/invoices"]


# ── il simulatore ──────────────────────────────────────────────────────


def _simulated(scenario: str = "auto", **given: Any) -> Any:
    return transport_for_provider("sage", environment="simulator",
                                  wire=simulated_wire("sage", scenario=scenario, **given))


@pytest.mark.parametrize("pdf", [False, True], ids=["ubl", "facturx"])
def test_the_simulator_takes_the_file_and_answers_with_its_status(pdf):
    transport = _simulated("accepted")
    rendered, invoice = french()
    if pdf:
        rendered = replace(rendered, content=hybrid(rendered.content), filename="F-7.pdf")
    result = run(transport.transmit(rendered, invoice))
    assert run(transport.fetch_status(result.provider_id)).status == "accepted"
    assert [one.operation for one in simulator_of(transport).log] == ["auth", "access", "send", "upload", "status"]


@pytest.mark.parametrize("fault", ["timeout_after@send", "timeout_after@upload", "server_error@upload"])
def test_the_simulator_never_holds_two_copies(fault):
    transport = _simulated(fault)
    rendered, invoice = french()
    with pytest.raises(ProviderError):
        run(transport.transmit(rendered, invoice))
    result = run(transport.resend(rendered, invoice))
    assert len(simulator_of(transport).documents) == 1
    assert run(transport.fetch_status(result.provider_id)).status in ("pending", "delivered", "accepted")


def test_the_simulator_lets_an_address_expire():
    clock = MockClock(NOW)
    transport = _simulated("timeout_before@upload", clock=clock)
    rendered, invoice = french()
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(rendered, invoice))
    clock.advance(minutes=10)
    with pytest.raises(ProviderError, match="fra un'ora"):
        run(transport.resend(rendered, invoice))
    clock.advance(hours=1)
    assert run(transport.resend(rendered, invoice)).status == "submitted"
    assert len(simulator_of(transport).documents) == 1

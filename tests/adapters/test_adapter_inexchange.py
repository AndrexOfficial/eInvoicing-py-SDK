"""InExchange, contro le pagine di https://api.inexchange.com/docs/, lette il 2026-12-26.

Le richieste e le risposte d'esempio sono quelle delle guide ``Send Invoice/Invoicing/SendInvoices`` e
``Receive invoice/Invoicing/FetchInvoices``; gli stati, quelli di ``HowSendInvoicesWork``. Ciò che le guide non
mostrano (la ricerca, lo stato dell'azienda) viene da ``ApiReference``, che scrive i nomi con la maiuscola.
"""
from __future__ import annotations

import asyncio
import io
import time
import zipfile
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest

from einvoice import Address, Party, get_renderer
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    NotSupported,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
)
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.inexchange import InExchangeTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, lost, ok, sale

HOSTS = {"sandbox": "https://testapi.inexchange.se/v1/api", "production": "https://api.inexchange.com/v1/api"}
WHEN = datetime(2026, 5, 26, 12, 54, 10, tzinfo=UTC)
KEY, COMPANY = "chiave-di-chi-integra", "635604692357550266"
FORMAT = {"document_format": "svefaktura"}

# ── le risposte delle guide ────────────────────────────────────────────────
TOKEN = "token-della-azienda"
FILE = "urn:inexchangedocument:4a149d3d-da2d-4d77-9046-694e4ef7b111"
DOCUMENT = "1c4121fb-f850-41c7-ab7b-815d197dc11b"
SIGNED_IN = ok({"token": TOKEN})
UPLOADED = httpx.Response(202, headers={"Location": FILE})
#: La guida scrive ``http`` anche qui: conta solo l'ultimo pezzo.
SENT = httpx.Response(200, headers={"Location": f"http://testapi.inexchange.se/v1/api/documents/outbound/{DOCUMENT}"})
STATUS = {
    "statusHistory": [{"status": "Pending", "time": "2026-05-26T12:54:10+0000"}],
    "id": DOCUMENT, "documentType": "Document",
    "currentStatus": {"status": "Pending", "time": "2026-05-26T12:54:10+0000"}}
RECEIVED = "b52566be-7e82-43f3-bd54-00f6c1111111"
LISTED = {
    "documents": [{
        "id": RECEIVED, "documentType": "Invoice", "documentFormat": "Invoice_Demo_Format",
        "infoUrl": f"https://testapi.inexchange.se/v1/api/documents/{RECEIVED}/info",
        "downloadUrl": f"https://testapi.inexchange.se/v1/api/documents/{RECEIVED}", "sequenceNo": 111}],
    "total": 126}


def _wire(*replies: Any, at: datetime = WHEN) -> ScriptedWire:
    wire = ScriptedWire(*replies)
    wire.now = lambda: at  # type: ignore[attr-defined]
    return wire


def _transport(wire: ScriptedWire, environment: str = "sandbox", **given: Any) -> Any:
    return transport_for_provider("inexchange", wire=wire, environment=environment, **{
        "api_key": KEY, "company_id": COMPANY, "extra": FORMAT, **given})


def _to(buyer: Party) -> tuple[Any, Any]:
    """Una fattura per questo cliente."""
    invoice = replace(sale(renderer="ubl")[1], buyer=buyer)
    return get_renderer("ubl").render(invoice), invoice


def _swedish(**given: Any) -> Party:
    """L'azienda che la guida della ricerca trova: «Testa CompanySearch», 556427-1111."""
    return Party(**{"name": "Testa CompanySearch", "vat_number": "556427111101", "country_code": "SE",
                    "address": Address("sambandsvägen 5", "12345", "Skövde", country="SE"), **given})


def _everything(transport: Any, **asked: Any) -> list[Any]:
    async def read() -> list[Any]:
        return [document async for document in transport.received(**asked)]
    return run(read())


def run(work: Any) -> Any:
    return asyncio.run(work)


# ── l'invio ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_the_three_calls_of_the_guide(environment):
    rendered, invoice = _to(_swedish(registration_number="5564271111"))
    wire = _wire(SIGNED_IN, UPLOADED, SENT)
    result = run(_transport(wire, environment).transmit(rendered, invoice))
    base = HOSTS[environment]
    signing, upload, send = wire.seen
    assert [(one.method, str(one.url)) for one in wire.seen] == [
        ("POST", f"{base}/clientTokens/create"), ("POST", f"{base}/documents"), ("POST", f"{base}/documents/outbound")]

    assert signing.headers["apikey"] == KEY and "clienttoken" not in signing.headers
    assert signing.headers["content-type"] == "application/json"
    assert wire.body(0) == {"erpId": COMPANY, "validTo": "2026-05-26T13:04:10Z"}, "dieci minuti, come consigliano"

    assert upload.headers["content-type"].startswith("multipart/form-data; boundary=")
    assert (f'Content-Disposition: form-data; name="File"; filename="{rendered.filename}"\r\n'
            "Content-Type: application/xml\r\n\r\n").encode() + rendered.content in upload.content

    assert send.headers["content-type"] == "application/json"
    sent = wire.body(2)
    erp_id = sent["document"].pop("erpDocumentId")
    assert len(erp_id) == 36 and sent == {
        "sendDocumentAs": {"type": "Electronic"},
        "recipientInformation": {"orgNo": "556427-1111", "vatNo": "SE556427111101", "name": "Testa CompanySearch",
                                 "countryCode": "SE"},
        "document": {"documentFormat": "svefaktura", "documentUri": FILE}}
    for request in (upload, send):
        assert request.headers["clienttoken"] == TOKEN
        assert "apikey" not in request.headers and "authorization" not in request.headers
    assert (result.status, result.provider_id, result.environment) == ("submitted", DOCUMENT, environment)


def test_the_same_file_has_the_same_identifier_of_ours():
    wire = _wire(SIGNED_IN, UPLOADED, SENT, UPLOADED, SENT, UPLOADED, SENT)
    transport = _transport(wire)
    for number in ("1", "1", "2"):
        run(transport.transmit(*sale(number, renderer="ubl")))
    first, again, other = (wire.body(index)["document"]["erpDocumentId"] for index in (2, 4, 6))
    assert first == again != other


@pytest.mark.parametrize("buyer, told", [
    (_swedish(), {"vatNo": "SE556427111101"}),
    (_swedish(registration_number="556427-1111"), {"vatNo": "SE556427111101", "orgNo": "556427-1111"}),
    (_swedish(endpoint_scheme="0007", endpoint_id="5564271111"),
     {"vatNo": "SE556427111101", "orgNo": "556427-1111"}),
    (_swedish(endpoint_scheme="0088", endpoint_id="7365564211111"),
     {"vatNo": "SE556427111101", "gln": "7365564211111"}),
    (_swedish(country_code="DK", vat_number="12345674", registration_number=" 12345674 "),
     {"vatNo": "DK12345674", "orgNo": "12345674", "countryCode": "DK"})])
def test_what_the_invoice_knows_of_the_recipient(buyer, told):
    """I numeri d'esempio del registro svedese hanno il trattino («556427-1111»)."""
    wire = _wire(SIGNED_IN, UPLOADED, SENT)
    run(_transport(wire).transmit(*_to(buyer)))
    assert wire.body(2)["recipientInformation"] == {"name": "Testa CompanySearch", "countryCode": "SE", **told}


def test_a_product_that_only_has_the_file():
    """Il destinatario si legge da lì."""
    class OnlyTheFile:
        def validate(self) -> None:
            return None

    wire = _wire(SIGNED_IN, UPLOADED, SENT, ok({"Documents": []}))
    transport = _transport(wire)
    rendered = _to(_swedish())[0]
    assert run(transport.transmit(rendered, OnlyTheFile())).provider_id == DOCUMENT
    assert wire.body(2)["recipientInformation"]["name"] == "Testa CompanySearch"
    assert run(transport.recover(rendered, OnlyTheFile())).state == "not_received"


def test_without_the_agreed_format_nothing_leaves():
    """«This needs to be established prior to integrating»."""
    wire = _wire(SIGNED_IN, ok({"Status": "Registered"}))
    transport = _transport(wire, extra={})
    with pytest.raises(ProviderError, match=r"document_format.*non è partito"):
        run(transport.transmit(*sale(renderer="ubl")))
    assert wire.seen == [] and run(transport.check_access()), "le altre chiamate non lo vogliono"


@pytest.mark.parametrize("replies, kind, told", [
    ([lost()], ProviderUnreachable, "nessun documento è partito"),
    ([ok({"message": "Invalid API key"}, 401)], CredentialsRejected, "Invalid API key"),
    ([ok({"Message": "Unknown company"}, 400)], CredentialsRejected, "Unknown company"),
    ([ok({"validTo": "2026-05-26T13:04:10Z"})], ProviderError, "non porta un token"),
    ([SIGNED_IN, lost()], ProviderUnreachable, "Nessun documento è partito"),
    ([SIGNED_IN, httpx.Response(500)], ProviderError, "HTTP 500"),
    ([SIGNED_IN, httpx.Response(504)], ProviderUnreachable, "HTTP 504"),
    ([SIGNED_IN, httpx.Response(202)], ProviderError, "Il documento non è partito"),
    ([SIGNED_IN, httpx.Response(200, text="<html></html>")], ProviderError, "Il documento non è partito"),
    ([SIGNED_IN, UPLOADED, lost(httpx.ConnectError)], ProviderUnreachable, "Errore di rete"),
    ([SIGNED_IN, UPLOADED, ok({"message": "Unknown format"}, 400)], DocumentRejected, "Unknown format"),
    ([SIGNED_IN, UPLOADED, ok({}, 429, Retry_After="7")], RateLimited, "7 s")])
def test_a_document_that_did_not_leave(replies, kind, told):
    """Fino alla terza chiamata si può rifare tutto."""
    wire = _wire(*replies)
    with pytest.raises(ProviderError) as found:
        run(_transport(wire).transmit(*sale(renderer="ubl")))
    assert type(found.value) is kind and told in str(found.value) and wire.replies == []
    assert KEY not in f"{found.value} {found.value.raw}" and TOKEN not in f"{found.value} {found.value.raw}"


@pytest.mark.parametrize("reply", [
    lost(), httpx.Response(500, text="x"), httpx.Response(502), httpx.Response(200),
    httpx.Response(200, text="<html><body>Underhåll</body></html>")])
def test_a_document_that_may_have_left(reply):
    wire = _wire(SIGNED_IN, UPLOADED, reply)
    with pytest.raises(OutcomeUnknown):
        run(_transport(wire).transmit(*sale(renderer="ubl")))
    assert len(wire.seen) == 3, "un invio non si ripete da solo"


# ── il token ───────────────────────────────────────────────────────────────


def test_one_token_serves_every_call_until_it_ends():
    wire = _wire(ok({"Token": TOKEN, "ValidTo": "2026-05-26T13:04:10Z"}), ok(STATUS), ok(STATUS), SIGNED_IN, ok(STATUS))
    transport = _transport(wire)
    run(transport.fetch_status(DOCUMENT))
    run(_transport(wire).fetch_status(DOCUMENT))  # un altro trasporto dello stesso processo
    assert wire.calls == ["POST /v1/api/clientTokens/create", *[f"GET /v1/api/documents/outbound/{DOCUMENT}"] * 2]
    token = transport._access._shelf.token
    assert 500 < token.expires_at - time.monotonic() <= 540, "un minuto prima che scada"
    token.expires_at = 0.0
    run(transport.fetch_status(DOCUMENT))
    assert wire.calls[3] == "POST /v1/api/clientTokens/create"


def test_a_token_belongs_to_one_company():
    wire = _wire(ok({"token": "prima"}), ok(STATUS), ok({"token": "seconda"}), ok(STATUS))
    for company in ("prima", "seconda"):
        run(_transport(wire, company_id=company).fetch_status(DOCUMENT))
    assert [wire.body(0)["erpId"], wire.body(2)["erpId"]] == ["prima", "seconda"]
    assert [wire.seen[index].headers["clienttoken"] for index in (1, 3)] == ["prima", "seconda"]


def test_a_refused_token_is_asked_again_once():
    """Il file caricato resta: si ripete solo la chiamata rifiutata."""
    wire = _wire(SIGNED_IN, UPLOADED, httpx.Response(401), ok({"token": "nuovo"}), SENT)
    assert run(_transport(wire).transmit(*sale(renderer="ubl"))).provider_id == DOCUMENT
    assert [call.rpartition("/")[2] for call in wire.calls] == ["create", "documents", "outbound", "create", "outbound"]
    assert wire.seen[4].headers["clienttoken"] == "nuovo" and wire.body(2) == wire.body(4)

    wire = _wire(ok({"token": "x"}), httpx.Response(401), ok({"token": "y"}), httpx.Response(401))
    with pytest.raises(CredentialsRejected):
        run(_transport(wire, company_id="altra").fetch_status(DOCUMENT))


@pytest.mark.parametrize("missing", ["api_key", "company_id"])
def test_the_key_and_the_company_are_both_needed(missing):
    with pytest.raises(ProviderConfigError, match=missing):
        _transport(_wire(), **{missing: None})
    given = {"api_key": KEY, "company_id": COMPANY, missing: None}
    with pytest.raises(ProviderConfigError, match=missing):
        get_transport("hub", TransportConfig(name="inexchange", environment="sandbox", wire=_wire(), **given))


@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_the_access_is_tried_with_the_status_of_the_company(environment):
    wire = _wire(SIGNED_IN, ok({"Status": "Registered", "CompanyId": "0436cc17", "Details": {"Name": "Testa"}}))
    assert run(_transport(wire, environment).check_access())
    assert (wire.seen[1].method, str(wire.seen[1].url)) == ("GET", f"{HOSTS[environment]}/companies/status")


@pytest.mark.parametrize("reply, told", [
    (ok({"Status": "Pending"}), "la registrazione dell'azienda non è completa"),
    (httpx.Response(200, text="<html></html>"), "una pagina web")])
def test_a_company_that_cannot_send_yet(reply, told):
    """«Pending»: in corso, da lavorare a mano o chiusa. Le API non dicono quale."""
    wire = _wire(SIGNED_IN, reply)
    report = run(_transport(wire).check())
    assert (report.access, report.ready) == ("failed", False) and told in report.access_error


# ── lo stato ───────────────────────────────────────────────────────────────


def test_the_status_of_the_guide():
    wire = _wire(SIGNED_IN, ok(STATUS))
    found = run(_transport(wire).fetch_status(DOCUMENT))
    request = wire.seen[1]
    assert (request.method, str(request.url)) == ("GET", f"{HOSTS['sandbox']}/documents/outbound/{DOCUMENT}")
    assert request.headers["clienttoken"] == TOKEN
    assert (found.status, found.sdi_status) == ("pending", "Pending") and "la loro assistenza" in found.message


@pytest.mark.parametrize("word, status", [
    ("PendingInPlatform", "pending"), ("SentToPlatform", "pending"), ("Converting", "pending"),
    ("ConversionComplete", "pending"), ("Sent", "pending"), ("Delivered", "delivered"),
    ("ConversionFailed", "rejected"), ("Stopped", "not_delivered"), ("Sold", "unknown")])
def test_every_state_in_the_letters_of_the_reference(word, status):
    told = {"Error": {"Message": "Buyer reference is missing", "MoreInfoUri": None, "Status": word},
            "StatusHistory": [], "Id": DOCUMENT, "DocumentType": "Invoice",
            "CurrentStatus": {"Status": word, "Time": "2026-05-26T12:54:10Z"}, "ErpDocumentId": "x"}
    found = run(_transport(_wire(SIGNED_IN, ok(told))).fetch_status(DOCUMENT))
    assert (found.status, found.sdi_status, found.message) == (status, word, "Buyer reference is missing")


def test_a_sold_invoice_says_what_it_means():
    """«All status changes after the document has reached sold status is irrelevant for the sender»."""
    sold = {**STATUS, "currentStatus": {"status": "Sold"}}
    assert "ceduta a una finanziaria" in run(_transport(_wire(SIGNED_IN, ok(sold))).fetch_status(DOCUMENT)).message


# ── un invio dall'esito sconosciuto ────────────────────────────────────────


def _outbound(key: str, erp_id: str | None = None, at: str = "2026-05-26T12:54:10Z") -> dict[str, Any]:
    """Una voce dell'elenco, come la scrive la pagina di riferimento."""
    return {"Error": None, "StatusHistory": [], "Id": key, "DocumentType": "Invoice", "ErpDocumentId": erp_id,
            "CurrentStatus": {"Status": "Delivered", "Time": at}}


def _page(*items: dict[str, Any], total: int = 0) -> httpx.Response:
    return ok({"TotalCount": total, "Documents": list(items)})


def _ours(document: tuple[Any, Any]) -> str:
    """L'identificativo che questo pacchetto dà a un file."""
    return _transport(_wire())._idempotency_key(document[0])


def test_a_lost_document_is_looked_for_among_the_sent_ones():
    document = sale(renderer="ubl", on=date(2026, 5, 20))
    others = [_outbound(f"altro-{number}") for number in range(100)]
    wire = _wire(SIGNED_IN, _page(*others, total=100), _page(_outbound("altra", "x"), _outbound(DOCUMENT, _ours(document))))
    found = run(_transport(wire).recover(*document))
    assert (found.state, found.result.provider_id) == ("received", DOCUMENT)
    assert [str(request.url) for request in wire.seen[1:]] == [f"{HOSTS['sandbox']}/documents/outbound/list"] * 2
    assert wire.body(1) == {"take": 100, "skip": 0, "createdFrom": "2026-04-19T00:00:00Z"}
    assert wire.body(2) == {**wire.body(1), "skip": 100}, "TotalCount non dice se l'elenco è finito"


def test_a_document_that_is_not_there_can_be_sent_again():
    """Finito vuol dire una pagina vuota: quante voci ne porti una piena non è pubblicato."""
    wire = _wire(SIGNED_IN, _page(_outbound("altra", "x"), total=1), _page())
    found = run(_transport(wire).recover(*sale(renderer="ubl", on=date(2027, 1, 31))))
    assert (found.state, found.safe_to_resend) == ("not_received", True)
    assert wire.body(1)["createdFrom"] == "2026-04-25T00:00:00Z", "una fattura con la data di domani è già partita"
    assert wire.body(2)["skip"] == 1


def test_the_same_file_sent_twice_is_the_last_one():
    document = sale(renderer="ubl")
    ours = _ours(document)
    wire = _wire(SIGNED_IN, _page(_outbound("fermata", ours, "2026-05-01T08:00:00Z"), _outbound(DOCUMENT, ours)))
    assert run(_transport(wire).recover(*document)).result.provider_id == DOCUMENT


def test_a_list_without_an_end_leaves_the_doubt():
    wire = _wire(SIGNED_IN)
    wire.routes = {"POST /documents/outbound/list": _page(_outbound("altra"))}
    found = run(_transport(wire).recover(*sale(renderer="ubl")))
    assert (found.state, found.safe_to_resend) == ("unknown", False) and len(wire.seen) == 51


@pytest.mark.parametrize("reply", [
    httpx.Response(200, text="<html></html>"), ok({"TotalCount": 0}), ok({"message": "x"}, 400), lost()])
def test_a_search_that_does_not_answer_is_not_a_no(reply):
    with pytest.raises(ProviderError):
        run(_transport(_wire(SIGNED_IN, reply)).recover(*sale(renderer="ubl")))


# ── ciò che arriva ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_the_list_of_the_guide(environment):
    wire = _wire(SIGNED_IN, ok(LISTED))
    page = run(_transport(wire, environment).list_received())
    assert (wire.seen[1].method, str(wire.seen[1].url)) == (
        "GET", f"{HOSTS[environment]}/documents/incoming?type=invoice")
    assert wire.seen[1].headers["clienttoken"] == TOKEN
    document, = page.documents
    assert (document.provider_id, document.received_at, document.raw["sequenceNo"]) == (RECEIVED, None, 111)
    assert page.next is None and "ne conta 126 e qui ce ne sono 1" in page.message


def test_the_list_does_not_know_when():
    """Con ``since`` si danno tutti: scartarne uno vorrebbe dire perderlo."""
    wire = _wire(SIGNED_IN, ok({**LISTED, "total": 1}), ok({"Documents": [], "Total": 0}))
    transport = _transport(wire)
    page = run(transport.list_received(since=date(2026, 5, 1)))
    assert len(page) == 1 and page.message == (
        "inexchange non dice quando è arrivato un documento: ci sono tutti quelli da confermare.")
    empty = run(transport.list_received(since=date(2026, 5, 1)))
    assert empty.documents == [] and empty.message == ""


@pytest.mark.parametrize("reply", [
    httpx.Response(200, text="<html></html>"), ok({"total": 3}), ok({"documents": [{"documentType": "Invoice"}]})])
def test_a_list_that_does_not_answer_is_not_empty(reply):
    with pytest.raises(ProviderError):
        run(_transport(_wire(SIGNED_IN, reply)).list_received())


def test_a_document_is_an_archive_with_its_name():
    """L'esempio della guida: uno ZIP, col nome in ``Content-Disposition`` senza virgolette."""
    rendered, invoice = sale(renderer="ubl")
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr("invoice.xml", rendered.content)
    wire = _wire(SIGNED_IN, httpx.Response(200, content=packed.getvalue(), headers={
        "Content-Type": "application/zip", "Content-Disposition": "attachment; filename=invoice_demo.zip",
        "X-Filename": "invoice_demo.zip", "X-Document-Format": "Invoice_Demo_Format"}))
    found = run(_transport(wire).fetch_received(RECEIVED))
    assert (wire.seen[1].method, str(wire.seen[1].url)) == ("GET", f"{HOSTS['sandbox']}/documents/{RECEIVED}")
    assert wire.seen[1].headers["accept"] == "*/*"
    assert (found.filename, found.invoices()[0].number) == ("invoice_demo.zip", invoice.number)


def test_the_confirmation_of_the_guide():
    wire = _wire(SIGNED_IN, httpx.Response(200))
    run(_transport(wire).confirm_received(RECEIVED))
    assert (wire.seen[1].method, str(wire.seen[1].url)) == ("POST", f"{HOSTS['sandbox']}/documents/handled")
    assert wire.body(1) == {"documents": [RECEIVED]}


@pytest.mark.parametrize("status", [400, 415, 422, 500])
def test_the_confirmation_of_the_reference(status):
    """``ApiReference`` scrive il corpo come un elenco e basta: si prova se il primo non è stato letto."""
    wire = _wire(SIGNED_IN, httpx.Response(status), httpx.Response(200))
    run(_transport(wire).confirm_received(RECEIVED))
    assert wire.calls[1:] == ["POST /v1/api/documents/handled"] * 2 and wire.body(2) == [RECEIVED]
    with pytest.raises(ProviderError):
        run(_transport(_wire(SIGNED_IN, *[httpx.Response(status)] * 2)).confirm_received(RECEIVED))


@pytest.mark.parametrize("reply, kind", [
    (httpx.Response(403), CredentialsRejected), (httpx.Response(503), ProviderUnreachable), (lost(), ProviderUnreachable),
    (httpx.Response(404), ProviderError)])
def test_a_confirmation_that_failed_is_not_tried_in_another_way(reply, kind):
    wire = _wire(SIGNED_IN, reply)
    with pytest.raises(ProviderError) as found:
        run(_transport(wire).confirm_received(RECEIVED))
    assert type(found.value) is kind and len(wire.seen) == 2


def test_there_are_no_proofs_and_no_answers():
    transport = _transport(_wire())
    assert transport.operations == {"send", "status", "recover", "access", "receive", "confirm"}
    for work in (transport.fetch_evidence(DOCUMENT), transport.send_response(RECEIVED, "accepted")):
        with pytest.raises(NotSupported):
            run(work)


# ── la forma della 0.12 ────────────────────────────────────────────────────


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
@pytest.mark.parametrize("given, environment", [
    ({"sandbox": True}, "sandbox"), ({"sandbox": False}, "production"),
    ({"sandbox": False, "base_url": f"{HOSTS['sandbox']}/"}, "sandbox"),
    ({"sandbox": True, "base_url": HOSTS["production"]}, "production")])
def test_the_form_of_the_past_signs_in_where_it_writes(given, environment):
    wire = _wire(SIGNED_IN, UPLOADED, SENT)
    transport = get_transport("hub", TransportConfig(
        name="inexchange", api_key=KEY, company_id=COMPANY, extra=dict(FORMAT), wire=wire, **given))
    assert isinstance(transport, InExchangeTransport)
    assert run(transport.transmit(*sale(renderer="ubl"))).provider_id == DOCUMENT
    assert all(str(request.url).startswith(HOSTS[environment]) for request in wire.seen)


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
def test_the_form_of_the_past_says_what_is_missing_at_the_first_call():
    wire = _wire()
    transport = get_transport("hub", TransportConfig(name="inexchange", api_key=KEY, wire=wire))
    for work in (transport.transmit(*sale(renderer="ubl")), transport.list_received(), transport.check_access()):
        with pytest.raises(ProviderError, match="company_id"):
            run(work)
    assert wire.seen == []

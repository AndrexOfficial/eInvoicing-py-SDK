"""Finago Apix, contro le pagine del loro wiki, lette il 2026-12-26.

* https://wiki.apix.fi/rest-api-for-external-usage: le chiamate e le risposte d'esempio;
* https://wiki.apix.fi/sha-256-usage-in-apix-webservices-api: la firma, col suo esempio;
* https://wiki.apix.fi/response-message-structure: gli esiti e il rifiuto d'esempio.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import zipfile
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import parse_qsl, quote

import httpx
import pytest

from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    NotSupported,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    SandboxUnavailable,
)
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.apix import ApixTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, lost, sale

HOSTS = {"sandbox": ("https://test-api.apix.fi", "https://test-terminal.apix.fi"),
         "production": ("https://api.apix.fi", "https://terminal.apix.fi")}
#: L'esempio «SendInvoiceZip» della pagina sulla firma.
OWNER, KEY = "18984859858", "8874926028"
INTERFACE = {"software": "Demosoft", "software_version": "1.0"}
WHEN = datetime(2010, 6, 21, 10, 38, tzinfo=UTC)
DIGEST = "SHA-256:82ba4381cfa3584b2f35f8c27014f711dc87dba5600f7b3df14f65b01287ac94"
BATCH = STORAGE = "11111111-2222-3333-4444-555555555555"
STORAGE_KEY = "999888777666"

#: Le risposte d'esempio, com'è scritta ognuna nella sua pagina.
SENT = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Response version="1.0">
    <Status>OK</Status>
    <StatusCode>1000</StatusCode>
    <FreeText language="en">OK</FreeText>
    <Content>
        <Group>
            <Value type="BatchID">11111111-2222-3333-4444-555555555555</Value>
            <Value type="Saldo">250</Value>
            <Value type="CostInCredits">1</Value>
            <Value type="NetworkedInvoices">1</Value>
            <Value type="Letters">0</Value>
            <Value type="LetterPages">0</Value>
            <Value type="AcceptedDocument">1</Value>
        </Group>
        <Group>
            <Value type="AcceptedDocumentID">2001</Value>
            <Value type="ValidateText">Document InvoiceID 2001 Warning: BuyerOrganisationTaxCode is missing</Value>
        </Group>
    </Content>
</Response>"""
REFUSED = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Response version="1.0">
     <Status>ERR</Status>
     <StatusCode>4701</StatusCode>
     <FreeText language="en">Error: The invoice datafile fails validation. Reason: </FreeText>
     <Content>
       <Group>
            <Value type="Saldo">180</Value>
            <Value type="CostInCredits">0</Value>
       </Group>
     </Content>
</Response>"""
COMPANY = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Response>
  <Status>OK</Status>
  <StatusCode>5000</StatusCode>
  <Content>
    <Group>
      <Value type="Username">test.user@example.fi</Value>
      <Value type="TransferId">11111111-2222-3333-4444-555555555555</Value>
      <Value type="TransferKey">8874926028</Value>
      <Value type="Name">Esimerkkiyritys Oy</Value>
      <Value type="Saldo">830.2</Value>
    </Group>
  </Content>
</Response>"""
LISTED = """<Response>
  <Status>OK</Status>
  <StatusCode>2700</StatusCode>
  <Content>
    <Group>
      <Value type="DocumentID">9001</Value>
      <Value type="DueDate">20260301</Value>
      <Value type="SellerReference">REF-001</Value>
      <Value type="SenderVAT">FI12345678</Value>
      <Value type="DocumentDate">20260216</Value>
      <Value type="PaymentStatus">NOTPAID</Value>
      <Value type="PaymentReference">1234567890</Value>
      <Value type="SenderName">Example Software Oy</Value>
      <Value type="TransferStatus">NEW</Value>
      <Value type="ReceiverVAT">FI87654321</Value>
      <Value type="DocumentName">invoice.xml</Value>
      <Value type="ImageName">invoice-9001.pdf</Value>
      <Value type="AmountToPay">122.88</Value>
      <Value type="ReceiverId">2345678-9</Value>
      <Value type="CreatedDate">20260216</Value>
      <Value type="ApprovalStatus">NEUTRAL</Value>
      <Value type="BankAccount">FI0000000000000000</Value>
      <Value type="OrderReference">ORD-9001</Value>
      <Value type="Currency">EUR</Value>
      <Value type="ReceiverName">Example Receiver Oy</Value>
      <Value type="StorageKey">999888777666</Value>
      <Value type="StorageID">11111111-2222-3333-4444-555555555555</Value>
      <Value type="StorageStatus">UNRECEIVED</Value>
      <Value type="DocumentOrigin">eInvoice</Value>
    </Group>
  </Content>
</Response>"""


def _xml(text: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=text.encode(), headers={"Content-Type": "text/xml; charset=utf-8"})


def _answer(code: str, *groups: dict[str, str], status: str = "OK", text: str = "") -> httpx.Response:
    told = "".join("<Group>" + "".join(f'<Value type="{name}">{value}</Value>' for name, value in group.items())
                   + "</Group>" for group in groups)
    return _xml(f'<Response version="1.0"><Status>{status}</Status><StatusCode>{code}</StatusCode>'
                f'<FreeText language="en">{text}</FreeText><Content>{told}</Content></Response>')


def _archive(**files: bytes) -> httpx.Response:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        for name, content in files.items():
            archive.writestr(name.replace("__", "."), content)
    return httpx.Response(200, content=packed.getvalue())


def _wire(*replies: Any, at: datetime = WHEN) -> ScriptedWire:
    wire = ScriptedWire(*replies)
    wire.now = lambda: at  # type: ignore[attr-defined]
    return wire


def _transport(wire: ScriptedWire, environment: str = "sandbox", **given: Any) -> Any:
    return transport_for_provider("apix", wire=wire, environment=environment, **{
        "username": OWNER, "password": KEY, "extra": INTERFACE, **given})


def _signed(*values: str) -> str:
    return "SHA-256:" + hashlib.sha256("+".join(values).encode()).hexdigest()


def _asked(request: httpx.Request) -> tuple[str, str, dict[str, str]]:
    """Metodo, indirizzo e parametri di una richiesta."""
    address, _, query = str(request.url).partition("?")
    return request.method, address, dict(parse_qsl(query))


def _everything(transport: Any, **asked: Any) -> list[Any]:
    async def read() -> list[Any]:
        return [document async for document in transport.received(**asked)]
    return run(read())


def run(work: Any) -> Any:
    return asyncio.run(work)


# ── l'invio ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_the_request_is_the_one_of_the_page(environment):
    """``PUT https://test-api.apix.fi/invoices?soft=Demosoft&ver=1.0&TraID=18984859858&t=20100621103800
    &d=SHA-256:82ba4381…``, con lo ZIP come corpo."""
    rendered, invoice = sale(renderer="ubl")
    wire = _wire(_xml(SENT))
    result = run(_transport(wire, environment).transmit(rendered, invoice))
    request, = wire.seen
    assert str(request.url) == (f"{HOSTS[environment][0]}/invoices?soft=Demosoft&ver=1.0&TraID={OWNER}"
                                f"&t=20100621103800&d={quote(DIGEST, safe='')}")
    assert _asked(request)[0] == "PUT" and _asked(request)[2]["d"] == DIGEST
    assert request.headers["content-type"] == "application/octet-stream"
    with zipfile.ZipFile(io.BytesIO(request.content)) as archive:
        assert [(name, archive.read(name)) for name in archive.namelist()] == [(rendered.filename, rendered.content)]
    assert (result.status, result.provider_id, result.environment) == ("submitted", BATCH, environment)
    assert "BuyerOrganisationTaxCode is missing" in result.message and "carta" not in result.message


def test_the_key_never_travels():
    wire = _wire(_xml(SENT), _xml(COMPANY), _xml(LISTED))
    transport = _transport(wire)
    run(transport.transmit(*sale(renderer="ubl")))
    run(transport.check_access())
    run(transport.list_received())
    for request in wire.seen:
        assert "authorization" not in request.headers
        assert KEY not in f"{request.url}{request.headers}" and KEY.encode() not in request.content


def test_the_same_invoice_makes_the_same_archive():
    wire = _wire(_xml(SENT), _xml(SENT))
    transport = _transport(wire)
    for _ in range(2):
        run(transport.transmit(*sale(renderer="ubl")))
    assert wire.seen[0].content == wire.seen[1].content


def test_an_invoice_that_leaves_on_paper_says_so():
    """«Letters: number of letters»: è carta, e costa di più."""
    letter = _answer("1000", {"BatchID": "E1", "NetworkedInvoices": "0", "Letters": "1", "LetterPages": "2",
                              "AcceptedDocument": "1"})
    assert "su carta" in run(_transport(_wire(letter)).transmit(*sale(renderer="ubl"))).message


@pytest.mark.parametrize("code, kind", [
    ("4701", DocumentRejected), ("1012", DocumentRejected), ("1004", CredentialsRejected), ("1099", OutcomeUnknown),
    ("5002", ProviderError), ("1003", ProviderError), ("", ProviderError)])
def test_a_refusal_with_a_200(code, kind):
    """«The last two characters are the actual error code»: 01 contenuto, 02 credito, 03 contratto, 04
    permesso, 12 richiesta, 99 guasto loro."""
    refused = _answer(code, {"Saldo": "180"}, status="ERR", text="No available saldo")
    with pytest.raises(ProviderError) as found:
        run(_transport(_wire(refused)).transmit(*sale(renderer="ubl")))
    assert type(found.value) is kind and found.value.code == (code or None)
    assert "No available saldo" in str(found.value) and (code or "assente") in str(found.value)
    assert ("potrebbe essere arrivato" in str(found.value)) == (kind is OutcomeUnknown)


def test_the_refusal_of_the_page():
    with pytest.raises(DocumentRejected, match=r"fails validation\. Reason: \(StatusCode 4701\)|StatusCode 4701"):
        run(_transport(_wire(_xml(REFUSED))).transmit(*sale(renderer="ubl")))


def test_a_document_refused_inside_a_yes():
    """Con un ``BatchID`` il risultato lo porta, e dice che è respinta; senza, è un errore."""
    why = {"RejectedDocumentID": "1", "ValidateText": "Buyer is missing", "ValidateText:fi": "Ostaja puuttuu"}
    told = _answer("1000", {"BatchID": BATCH, "RejectedDocument": "1", "AcceptedDocument": "0"}, why)
    result = run(_transport(_wire(told)).transmit(*sale(renderer="ubl")))
    assert (result.status, result.provider_id, result.message) == ("rejected", BATCH, "Buyer is missing")
    with pytest.raises(DocumentRejected, match="Buyer is missing"):
        run(_transport(_wire(_answer("1000", why))).transmit(*sale(renderer="ubl")))
    nothing = _answer("1000", {"BatchID": BATCH, "AcceptedDocument": "0"})
    assert run(_transport(_wire(nothing)).transmit(*sale(renderer="ubl"))).status == "rejected"


@pytest.mark.parametrize("reply, kind", [
    (lost(), OutcomeUnknown), (lost(httpx.ConnectError), ProviderUnreachable),
    (httpx.Response(502), OutcomeUnknown), (httpx.Response(500, text="x"), OutcomeUnknown),
    (httpx.Response(503), ProviderUnreachable),
    (httpx.Response(200, text="<html><body>Huolto</body></html>"), OutcomeUnknown), (httpx.Response(200), OutcomeUnknown),
    (_xml(SENT[:300]), OutcomeUnknown), (httpx.Response(400, text="no"), DocumentRejected)])
def test_what_is_not_an_answer_of_apix(reply, kind):
    """L'errore mostra l'indirizzo senza i parametri: lì ci sono il TransferID e la firma."""
    wire = _wire(reply)
    transport = _transport(wire)
    with pytest.raises(ProviderError) as found:
        run(transport.transmit(*sale(renderer="ubl")))
    assert type(found.value) is kind and len(wire.seen) == 1, "un invio non si ripete da solo"
    told = f"{found.value} {found.value.raw}"
    assert OWNER not in told and KEY not in told and "SHA-256" not in told
    if kind is OutcomeUnknown:  # una ricerca fra gli invii non è pubblicata
        doubt = run(transport.recover(*sale(renderer="ubl"), raw=found.value.raw))
        assert (doubt.state, doubt.safe_to_resend) == ("unknown", False) and len(wire.seen) == 1


@pytest.mark.parametrize("extra", [{}, {"software": "Demosoft"}, {"software_version": "1.0"}])
def test_without_the_interface_agreed_with_apix_nothing_leaves(extra):
    """«This is the "Interface" name agreed between Apix and the software company»."""
    wire = _wire(_xml(COMPANY))
    transport = _transport(wire, extra=extra)
    with pytest.raises(ProviderError, match=r"software_version.*non è partito"):
        run(transport.transmit(*sale(renderer="ubl")))
    assert wire.seen == [] and run(transport.check_access()), "le altre chiamate non la vogliono"


def test_there_is_no_status_to_ask_for():
    wire = _wire()
    found = run(_transport(wire).fetch_status(BATCH))
    assert found.status == "unknown" and "nella risposta all'invio" in found.message and wire.seen == []
    with pytest.raises(NotSupported):
        run(_transport(wire).fetch_evidence(BATCH))


# ── l'accesso ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_the_access_is_tried_with_the_data_of_the_company(environment):
    wire = _wire(_xml(COMPANY))
    assert run(_transport(wire, environment).check_access())
    assert _asked(wire.seen[0]) == ("GET", f"{HOSTS[environment][0]}/getcompanyinfo", {
        "TraID": OWNER, "t": "20100621103800", "d": _signed(OWNER, "20100621103800", KEY)})


@pytest.mark.parametrize("reply, kind", [
    (_answer("5004", status="ERR", text="Permission denied"), CredentialsRejected),
    (_xml(COMPANY[:450]), ProviderError), (httpx.Response(200, text="<html></html>"), ProviderError)])
def test_the_key_of_the_answer_does_not_end_in_an_error(reply, kind):
    """La risposta vera ripete il TransferKey: tagliata a metà non si legge, e non si riporta."""
    with pytest.raises(ProviderError) as found:
        run(_transport(_wire(reply)).check_access())
    assert type(found.value) is kind and KEY not in f"{found.value} {found.value.raw}"


@pytest.mark.parametrize("missing", ["username", "password"])
def test_both_credentials_are_needed(missing):
    with pytest.raises(ProviderConfigError, match=missing):
        _transport(_wire(), **{missing: None})


# ── ciò che arriva ─────────────────────────────────────────────────────────

FEBRUARY = datetime(2026, 2, 16, 12, 50, 30, tzinfo=UTC)


@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_the_list_of_the_page(environment):
    wire = _wire(_xml(LISTED), at=FEBRUARY)
    transport = _transport(wire, environment)
    page = run(transport.list_received())
    assert _asked(wire.seen[0]) == ("GET", f"{HOSTS[environment][1]}/list2", {
        "TraID": OWNER, "t": "20260216125030", "d": _signed(OWNER, "20260216125030", KEY)})
    document, = page.documents
    assert (document.provider_id, document.sender, document.number, document.issued_on, document.confirmed) == (
        STORAGE, "FI12345678", "9001", date(2026, 2, 16), False)
    assert document.received_at is None and document.raw["CreatedDate"] == "20260216", "l'ora non la dice"
    assert page.next is None and "dal 01/01/2026" in page.message
    assert STORAGE_KEY not in repr(page) + str(document.raw), "la chiave per scaricarlo resta qui"


def _stored(key: str, status: str = "UNRECEIVED", created: str = "20260216") -> dict[str, str]:
    return {"DocumentID": key, "StorageID": key, "StorageKey": f"{int(key):012}", "StorageStatus": status,
            "CreatedDate": created}


def test_what_is_not_ready_or_is_going_away_is_counted():
    """«NEW: Still being created, do not fetch» e «DELETED: Scheduled to be removed»."""
    listed = _answer("2700", _stored("1", "NEW"), _stored("2"), _stored("3", "DELETED"), _stored("4", "RECEIVED"))
    page = run(_transport(_wire(listed, at=FEBRUARY)).list_received())
    assert [(one.provider_id, one.confirmed) for one in page] == [("2", False), ("4", True)]
    assert "ancora in preparazione, da leggere più tardi: 1." in page.message
    assert "già segnati per la cancellazione: 1." in page.message


def test_a_full_list_may_miss_something():
    """«Information for up to 500 invoices are returned, those already marked to be received are dropped first»."""
    many = _answer("2700", *(_stored(str(number)) for number in range(500)))
    page = run(_transport(_wire(many, at=FEBRUARY)).list_received(since=date(2026, 2, 1)))
    assert len(page) == 500 and page.message.startswith("L'elenco si ferma a 500")


@pytest.mark.parametrize("since, found, told", [
    (date(2026, 2, 10), ["2", "3", "4"], False), (datetime(2026, 2, 16, 23, 0, tzinfo=UTC), ["3", "4"], False),
    (date(2025, 6, 1), ["1", "2", "3", "4"], True)])
def test_since_when(since, found, told):
    """Il giorno chiesto entra tutto; un documento senza il giorno non si nasconde."""
    listed = _answer("2700", _stored("1", created="20260203"), _stored("2", created="20260210"),
                     _stored("3", created="20260216"), _stored("4", created=""))
    page = run(_transport(_wire(listed, at=FEBRUARY)).list_received(since=since))
    assert [one.provider_id for one in page] == found and bool(page.message) is told


def test_an_empty_list():
    """«05: No data available», oppure un ``Content`` vuoto."""
    for empty in (_answer("2705", status="ERR", text="No data available"), _answer("2700")):
        assert run(_transport(_wire(empty, at=FEBRUARY)).list_received()).documents == []


@pytest.mark.parametrize("reply, kind", [
    (_answer("2704", status="ERR", text="Permission denied"), CredentialsRejected),
    (_answer("2703", status="ERR", text="No signed contract"), ProviderError),
    (httpx.Response(200, text="<html></html>"), ProviderError),
    (_answer("2700", {"DocumentID": "1"}), ProviderError)])
def test_a_list_that_does_not_answer_is_not_empty(reply, kind):
    with pytest.raises(ProviderError) as found:
        run(_transport(_wire(reply)).list_received())
    assert type(found.value) is kind


def test_a_document_is_downloaded_with_its_own_key():
    """«Digest is calculated from: (MarkReceived+) StorageID+TimeStamp+StorageKey». Senza ``markreceived`` lo
    scarico segnerebbe la fattura come presa."""
    rendered, invoice = sale(renderer="ubl")
    wire = _wire(_xml(LISTED), _archive(invoice__xml=rendered.content, invoice_9001__pdf=b"%PDF-1.7"), at=FEBRUARY)
    transport = _transport(wire)
    found = run(transport.fetch_received(STORAGE))  # un altro processo: la chiave si legge dall'elenco
    assert _asked(wire.seen[1]) == ("GET", "https://test-terminal.apix.fi/download", {
        "markreceived": "no", "SID": STORAGE, "t": "20260216125030",
        "d": _signed("no", STORAGE, "20260216125030", STORAGE_KEY)})
    assert (found.filename, found.invoices()[0].number) == (f"{STORAGE}.zip", invoice.number)
    assert found.content.startswith(b"PK") and found.xml == rendered.content


def test_the_mark_is_put_while_downloading_again():
    rendered, _ = sale(renderer="ubl")
    archive = _archive(invoice__xml=rendered.content)
    wire = _wire(_xml(LISTED), archive, archive, _xml(LISTED.replace("UNRECEIVED", "RECEIVED")), at=FEBRUARY)
    document, = _everything(_transport(wire), confirm=True)
    assert (document.number, document.sender, document.raw["SenderName"]) == (
        "9001", "FI12345678", "Example Software Oy")
    assert [_asked(request)[2].get("markreceived") for request in wire.seen] == [None, "no", "yes", None]
    assert _asked(wire.seen[2])[2]["d"] == _signed("yes", STORAGE, "20260216125030", STORAGE_KEY)


def test_an_empty_download_is_an_error():
    """«In case of error (Wrong key, or storageid) nothing»."""
    for work in ("fetch_received", "confirm_received"):
        with pytest.raises(ProviderError, match="la risposta è vuota"):
            run(getattr(_transport(_wire(_xml(LISTED), httpx.Response(200))), work)(STORAGE))


def test_a_document_that_is_no_longer_listed():
    wire = _wire(_xml(LISTED))
    with pytest.raises(ProviderError, match="non è nell'elenco"):
        run(_transport(wire).fetch_received("altro"))
    assert len(wire.seen) == 1


# ── gli indirizzi ──────────────────────────────────────────────────────────


def test_a_trial_never_reads_the_live_terminal():
    live, test = HOSTS["production"][1], HOSTS["sandbox"][1]
    with pytest.raises(SandboxUnavailable, match="terminal_url"):
        _transport(_wire(), extra={**INTERFACE, "terminal_url": live})
    with pytest.raises(ProviderConfigError, match="terminal_url"):
        _transport(_wire(), "production", extra={**INTERFACE, "terminal_url": test})
    assert _transport(_wire()).addresses() == HOSTS["sandbox"]
    assert _transport(_wire(), "production").addresses() == HOSTS["production"]


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
@pytest.mark.parametrize("given, environment", [
    ({"sandbox": True}, "sandbox"), ({"sandbox": False}, "production"),
    ({"sandbox": False, "base_url": "https://test-api.apix.fi"}, "sandbox"),
    ({"sandbox": True, "base_url": "https://api.apix.fi/"}, "production")])
def test_the_form_of_the_past_reads_where_it_writes(given, environment):
    """Senza ``environment=`` il terminale è quello dell'indirizzo dell'API."""
    wire = _wire(_xml(SENT), _xml(LISTED))
    transport = get_transport("hub", TransportConfig(
        name="apix", username=OWNER, password=KEY, extra=dict(INTERFACE), wire=wire, **given))
    assert isinstance(transport, ApixTransport)
    assert run(transport.transmit(*sale(renderer="ubl"))).provider_id == BATCH
    run(transport.list_received())
    assert tuple(_asked(request)[1].rpartition("/")[0] for request in wire.seen) == HOSTS[environment]


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
def test_the_form_of_the_past_says_what_is_missing_at_the_first_call():
    wire = _wire()
    transport = get_transport("hub", TransportConfig(name="apix", api_key="chiave", wire=wire))
    with pytest.raises(ProviderError, match="TransferKey"):
        run(transport.transmit(*sale(renderer="ubl")))
    with pytest.raises(ProviderError, match="TransferKey"):
        run(transport.list_received())
    assert wire.seen == []

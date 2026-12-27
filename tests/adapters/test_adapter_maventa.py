"""Maventa, contro le pagine di https://documentation.maventa.com/, lette il 2026-12-26: integration-guide/invoice-receiving,
…/peppol/invoice-response, …/peppol/document-exchange, services-and-reach/france, …/germany e …/poland. I campi di una
fattura sono quelli della specifica (``ax_swagger_doc_formatted.json``, nel loro GitLab).

L'accesso, l'invio e la ricerca per numero sono in ``test_presets_networks.py``, il fornitore simulato in
``test_adapter_maventa_simulator.py``.
"""
from __future__ import annotations

import asyncio
import email
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest

from einvoice import get_renderer
from einvoice.errors import CredentialsRejected, NotSupported, OutcomeUnknown, ProviderError, ProviderUnreachable
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.maventa import MaventaTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.presets.facts import EvidenceShape, InboxShape, ResponseShape
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, lost, ok, sale

HOSTS = {"sandbox": "https://ax-stage.maventa.com", "production": "https://ax.maventa.com"}
BASE = HOSTS["sandbox"]
KEYS = {"client_id": "53a4e05d-42f0-4e76-acd6-968ab4558c6f", "client_secret": "chiave-utente",
        "vendor_api_key": "chiave-software"}
SIGN_IN = ok({"access_token": "gettone", "expires_in": 3600, "token_type": "bearer"})

# ── le risposte delle pagine ───────────────────────────────────────────────
KEY = "c154feee-399b-488e-aecd-580578b140e0"
FILE = "5f1d2c3b-8a4e-4b6f-9c7d-0e1f2a3b4c5d"
ARRIVED = {
    "event": "DOCUMENTS.INVOICE.RECEIVED", "company_id": "53a4e05d-42f0-4e76-acd6-968ab4558c6f",
    "event_timestamp": "2024-11-23T12:03:48+02:00", "event_data": {
        "invoice_id": KEY, "invoice_number": "1002", "origin": "PEPPOL", "sender_name": "Sender",
        "sender_bid": "937729111"}}
READER = [{"eia": "0216:003751734872004", "network": "PEPPOL", "operator": "PEPPOL", "document_types": [{
    "document_type": "INVOICE_RESPONSE",
    "document_identifier": "urn:oasis:names:specification:ubl:schema:xsd:ApplicationResponse-2::ApplicationResponse"
                           "##urn:fdc:peppol.eu:poacc:trns:invoice_response:3::2.1",
    "process_identifier": "urn:fdc:peppol.eu:poacc:bis:invoice_response:3"}],
    "participant": {"name": "Seller", "country": "FI"}}]
TAKEN = {"id": "e6c1e92b-ceba-4155-89fd-072e7ba6148f", "type": "INVOICE_RESPONSE"}


def _wrong(code: str, status: int, message: str = "", details: Any = None) -> httpx.Response:
    return ok({"code": code, "message": message, "details": details}, status)


NOT_FOUND = _wrong("not_found", 404, "Requested resource not found or you don't have access to it")
REPEATED = _wrong("document_duplicate_transmission_id", 422, "The provided transmission_id is already in use")


def _card(**changed: Any) -> dict[str, Any]:
    """La scheda di una fattura, coi campi di ``Invoices_HttpApi_Entities_Invoice``."""
    return {"id": KEY, "status": "DELIVERED", "reference": None, "number": "1002",
            "sender": {"eia": "0216:003751734872004", "bid": "937729111", "name": "Sender", "country": "FI"},
            "recipient": {"eia": "0216:003751734872001", "bid": "991825827", "name": "Receiver", "country": "FI"},
            "received_at": "2024-11-23T10:03:48Z", "created_at": "2024-11-23T10:03:40Z", "date": "2024-11-22",
            "date_due": "2024-12-22", "source_format": "PEPPOLBIS30", "sum": 100.0, "sum_tax": 125.5,
            "currency": "EUR", "origin": "PEPPOL", "origin_type": None, "destination": None, "comment": None,
            "files": [], "actions": [], **changed}


def _kept(kind: str, key: str = FILE, name: str = "1002.xml", mime: str = "application/xml") -> dict[str, str]:
    """Una voce di ``files``."""
    return {"id": key, "filename": name, "type": kind, "mimetype": mime,
            "href": f"https://ax.maventa.com/v1/invoices/{KEY}/files/{key}"}


def _given(content: bytes, mime: str = "application/xml", name: str = "") -> httpx.Response:
    return httpx.Response(200, content=content, headers={
        "Content-Type": mime, **({"Content-Disposition": f'attachment; filename="{name}"'} if name else {})})


def _of_the_guide() -> bytes:
    """La fattura 567, da ``0216:003751734872004`` a ``0216:003751734872001``."""
    invoice = sale("567", renderer="ubl")[1]
    seller = replace(invoice.seller, name="Seller", endpoint_scheme="0216", endpoint_id="003751734872004")
    buyer = replace(invoice.buyer, name="Buyer", endpoint_scheme="0216", endpoint_id="003751734872001")
    return get_renderer("ubl").render(replace(invoice, seller=seller, buyer=buyer)).content


UBL = _of_the_guide()
ANSWERING = {"POST /oauth2/token": SIGN_IN, f"GET /v1/invoices/{KEY}": _given(UBL), "GET /v1/lookup/receivers": ok(READER),
             "POST /v1/documents": ok(TAKEN, 201)}


def _transport(wire: Any, environment: str = "sandbox", **given: Any) -> Any:
    return transport_for_provider("maventa", wire=wire, environment=environment, **{**KEYS, **given})


def _pair(*replies: Any, **given: Any) -> tuple[Any, ScriptedWire]:
    """L'adattatore e un filo su cui l'accesso è già riuscito."""
    wire = ScriptedWire(SIGN_IN, *replies)
    return _transport(wire, **given), wire


def run(work: Any) -> Any:
    return asyncio.run(work)


def _asked(wire: ScriptedWire, base: str = BASE) -> list[str]:
    """Le richieste dopo l'accesso."""
    return [f"{one.method} {str(one.url).removeprefix(base)}" for one in wire.seen
            if not one.url.path.endswith("/oauth2/token")]


def _parts(request: httpx.Request) -> dict[str, tuple[str | None, str, bytes]]:
    """Le parti di un modulo: nome del file, tipo e contenuto."""
    message = email.message_from_bytes(
        b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n" + request.content)
    return {str(part.get_param("name", header="content-disposition")): (
        part.get_filename(), part.get_content_type(), part.get_payload(decode=True)) for part in message.get_payload()}


# ── una fattura ricevuta ───────────────────────────────────────────────────


@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_an_invoice_is_its_card_and_its_file(environment):
    transport, wire = _pair(ok(_card()), _given(UBL, name="567.xml"), environment=environment)
    found = run(transport.fetch_received(KEY))
    assert _asked(wire, HOSTS[environment]) == [
        f"GET /v1/invoices/{KEY}", f"GET /v1/invoices/{KEY}?return_format=PEPPOLBIS30"]
    assert [one.headers["accept"] for one in wire.seen[1:]] == ["application/json", "application/xml"]
    assert {one.headers["authorization"] for one in wire.seen[1:]} == {"Bearer gettone"}
    assert (found.content, found.filename, found.number, found.sender) == (UBL, "567.xml", "1002", "Sender")
    assert (found.issued_on, found.received_at) == (date(2024, 11, 22), datetime(2024, 11, 23, 10, 3, 48, tzinfo=UTC))
    assert found.raw == {**_card(), "return_format": "PEPPOLBIS30"} and found.confirmed is None


@pytest.mark.parametrize(("written", "asked"), [
    ("FATTURAPA12", "FATTURAPA12"), ("FA3", "FA3"), ("XRECHNUNG30CII", "XRECHNUNG30CII"), ("SIUBL20", "SIUBL20"),
    ("AFNORXPZ12012EXTCII", "AFNORXPZ12012EXTCII"), ("peppolbis30", "PEPPOLBIS30"), ("FINVOICE30", "PEPPOLBIS30"),
    ("TEAPPS30", "PEPPOLBIS30"), ("ORIGINAL_IMAGE", "PEPPOLBIS30"), ("Finvoice", "PEPPOLBIS30"), (None, "PEPPOLBIS30")])
def test_it_comes_as_it_was_written_if_it_can_be_read(written, asked):
    """Convertita perderebbe gli allegati, e una italiana o francese altri dati. I valori di ``source_format`` non
    sono pubblicati: uno sconosciuto vale il formato consigliato."""
    transport, wire = _pair(ok(_card(source_format=written)), _given(UBL))
    found = run(transport.fetch_received(KEY))
    assert wire.seen[2].url.params["return_format"] == asked == found.raw["return_format"]
    assert found.filename == f"{KEY}.xml"


@pytest.mark.parametrize("code", ["invalid_format", "invoice_download_api_error"])
def test_a_format_that_does_not_work_gives_way_to_peppol(code):
    """«Try downloading in the invoice's original format, or use PEPPOLBIS30 as a fallback»."""
    transport, wire = _pair(ok(_card(source_format="FATTURAPA12")), _wrong(code, 400), _given(UBL))
    assert run(transport.fetch_received(KEY)).raw["return_format"] == "PEPPOLBIS30"
    assert _asked(wire)[1:] == [f"GET /v1/invoices/{KEY}?return_format={name}" for name in ("FATTURAPA12", "PEPPOLBIS30")]


@pytest.mark.parametrize(("written", "extra", "reply"), [
    ("FATTURAPA12", {}, NOT_FOUND), ("FATTURAPA12", {}, _wrong("invalid_parameters", 400)),
    ("PEPPOLBIS30", {}, _wrong("invoice_download_api_error", 400)),
    ("FATTURAPA12", {"return_format": "FA3"}, _wrong("invoice_download_api_error", 400))])
def test_every_other_error_stays_one(written, extra, reply):
    transport, wire = _pair(ok(_card(source_format=written)), reply, extra=extra)
    with pytest.raises(ProviderError) as failed:
        run(transport.fetch_received(KEY))
    assert failed.value.raw["status_code"] == reply.status_code and len(wire.seen) == 3


def test_who_wants_a_format_gets_that_one():
    transport, wire = _pair(ok(_card()), _given(b"<Finvoice/>"), extra={"return_format": "FINVOICE30"})
    found = run(transport.fetch_received(KEY))
    assert wire.seen[2].url.params["return_format"] == "FINVOICE30" == found.raw["return_format"]
    assert found.content == b"<Finvoice/>"


@pytest.mark.parametrize(("card", "file", "said"), [
    (ok([_card()]), _given(UBL), "non porta la fattura chiesta"),
    (ok(_card(id="un-altra")), _given(UBL), "non porta la fattura chiesta"),
    (ok(_card()), ok(_card()), "non porta un documento"),
    (ok(_card()), _given(b"<html><body>Huolto</body></html>", "text/html"), "non porta un documento")])
def test_something_else_is_not_the_invoice(card, file, said):
    transport, _wire = _pair(card, file)
    with pytest.raises(ProviderError, match=said):
        run(transport.fetch_received(KEY))


def test_an_expired_token_is_asked_again():
    transport, wire = _pair(_wrong("auth_unauthorized", 401), SIGN_IN, ok(_card()), _given(UBL))
    assert run(transport.fetch_received(KEY)).content == UBL
    assert wire.calls.count("POST /oauth2/token") == 2


def test_the_attachments_come_one_by_one():
    """«Download each attachment separately using GET /v1/invoices/{id}/files/{file_id} with the id from each file entry»."""
    files = [_kept("INVOICE_IMAGE", name="1002.pdf", mime="application/pdf"),
             _kept("ATTACHMENT", "due", "../ore.csv", "text/csv")]
    transport, wire = _pair(ok(_card(files=files)), _given(b"%PDF-1.7", "application/pdf"), _given(b"a;b", "text/csv"))
    found = run(transport.fetch_attachments(KEY))
    assert _asked(wire) == [f"GET /v1/invoices/{KEY}"] + [f"GET /v1/invoices/{KEY}/files/{key}" for key in (FILE, "due")]
    assert [(one.filename, one.content, one.mime) for one in found] == [
        ("1002.pdf", b"%PDF-1.7", "application/pdf"), ("ore.csv", b"a;b", "text/csv")]


def test_who_describes_a_call_has_only_that_one():
    own = {"inbox": InboxShape(path="/v1/documents?direction=RECEIVED&page={page}", id_field="id",
                               file_path="/v1/documents/{id}", notification_match={"event": ARRIVED["event"]},
                               notification_id_field="event_data.invoice_id"),
           "evidence": EvidenceShape(path="/v1/documents/{id}/events", kind="receipt"),
           "responses": ResponseShape(path="/v1/invoices/{id}/responses/nemhandel", words={"accepted": "ACCEPTED"},
                                      body={"response": "{word}"})}
    transport, wire = _pair(_given(b"<Order/>"), _given(b"<Receipt/>"), ok(), extra=own)
    assert run(transport.fetch_received(KEY)).content == b"<Order/>"
    assert [one.content for one in run(transport.fetch_evidence(KEY))] == [b"<Receipt/>"]
    run(transport.send_response(KEY, "accepted"))
    assert _asked(wire) == [f"GET /v1/documents/{KEY}", f"GET /v1/documents/{KEY}/events",
                            f"POST /v1/invoices/{KEY}/responses/nemhandel"]
    assert wire.body() == {"response": "ACCEPTED"} and transport.parse_received(ARRIVED).number is None


# ── l'avviso di un arrivo ──────────────────────────────────────────────────


def test_an_arrival_is_announced():
    transport = _transport(ScriptedWire())
    found = transport.parse_received(ARRIVED)
    assert (found.provider_id, found.number, found.sender) == (KEY, "1002", "Sender")
    assert found.received_at == datetime(2024, 11, 23, 10, 3, 48, tzinfo=UTC)
    assert transport.parse_notification(ARRIVED) is None, "non è l'esito di una fattura inviata"
    assert transport.parse_received({**ARRIVED, "event": "DOCUMENTS.INVOICE.DELIVERED"}) is None


# ── un invio fallito ───────────────────────────────────────────────────────


@pytest.mark.parametrize(("status", "actions", "said"), [
    ("FAILED", [{"type": "ERROR", "message": "Recipient not found."}, {"type": "INFO", "message": "Altro"},
                {"type": "ERROR", "message": "Email bounced"}], "Recipient not found; Email bounced"),
    ("FAILED", [{"type": "ERROR", "message": None}, {"type": "SENT", "message": "Partita"}], None),
    ("FAILED", None, None), ("DELIVERED", [{"type": "ERROR", "message": "Recipient not found"}], None)])
def test_a_failed_sending_says_why(status, actions, said):
    """I passi sono nella stessa risposta: non serve un'altra chiamata."""
    transport, wire = _pair(ok(_card(status=status, actions=actions)))
    found = run(transport.fetch_status(KEY))
    assert (found.status, found.message) == ("not_delivered" if status == "FAILED" else "delivered", said)
    assert _asked(wire) == [f"GET /v1/invoices/{KEY}"]


# ── le prove ───────────────────────────────────────────────────────────────


def test_the_file_delivered_for_a_german_company():
    """https://documentation.maventa.com/services-and-reach/germany/#archiving-sent-invoices"""
    delivered = {"file_id": FILE, "filename": "1002.xml", "mimetype": "application/xml",
                 "href": f"https://ax.maventa.com/v1/invoices/{KEY}/files/{FILE}", "created_at": "2026-12-17T10:15:00Z"}
    transport, wire = _pair(ok(_card()), ok(delivered), _given(UBL))
    found, = run(transport.fetch_evidence(KEY))
    assert _asked(wire) == [f"GET /v1/invoices/{KEY}{rest}" for rest in ("", "/delivered_document", f"/files/{FILE}")]
    assert (found.kind, found.content, found.filename) == ("original", UBL, "1002.xml")
    assert found.at == datetime(2026, 12, 17, 10, 15, tzinfo=UTC) and found.raw == delivered


def test_what_ksef_has_registered():
    """«Both the UPO file and the CLEARED_DOCUMENT … are listed in the files array»."""
    files = [_kept("UPO", name="upo.xml"), _kept("ATTACHMENT", "due"), _kept("CLEARED_DOCUMENT", "tre", "fa3.xml")]
    transport, wire = _pair(ok(_card(files=files)), _given(b"<Potwierdzenie/>"), _given(b"<Faktura/>"))
    found = run(transport.fetch_evidence(KEY))
    assert [(one.kind, one.filename, one.content) for one in found] == [
        ("receipt", "upo.xml", b"<Potwierdzenie/>"), ("original", "fa3.xml", b"<Faktura/>")]
    assert _asked(wire)[1:] == [f"GET /v1/invoices/{KEY}/files/{key}" for key in (FILE, "tre")]


@pytest.mark.parametrize(("code", "status"), [
    ("invoice_not_sent", 409), ("invoice_sending_failed", 409), ("no_delivered_document", 404)])
def test_there_is_no_proof_yet_or_there_never_will_be(code, status):
    transport, wire = _pair(ok(_card()), _wrong(code, status))
    assert run(transport.fetch_evidence(KEY)) == [] and len(wire.seen) == 3


@pytest.mark.parametrize("reply", [NOT_FOUND, _wrong("forbidden", 403), _wrong("internal_server_error", 500),
                                   httpx.Response(404, text="<html></html>"), ok(["altro"], 409)])
def test_any_other_answer_is_not_a_missing_proof(reply):
    wire = ScriptedWire(routes={"POST /oauth2/token": SIGN_IN, f"GET /v1/invoices/{KEY}": ok(_card()),
                                "GET /delivered_document": reply})
    with pytest.raises(ProviderError):
        run(_transport(wire).fetch_evidence(KEY))


# ── la risposta su Peppol ──────────────────────────────────────────────────


@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_an_answer_goes_as_the_guide_says(environment):
    """https://documentation.maventa.com/integration-guide/peppol/invoice-response/, passi 2 e 3. Nell'esempio di
    ``curl`` l'indirizzo comincia con 0126: nel resto della pagina è 0216."""
    transport, wire = _pair(_given(UBL), ok(READER), ok(TAKEN, 201), environment=environment)
    assert run(transport.send_response(KEY, "acknowledged")) is None
    assert _asked(wire, HOSTS[environment]) == [
        f"GET /v1/invoices/{KEY}?return_format=PEPPOLBIS30",
        "GET /v1/lookup/receivers?network=PEPPOL&eia=0216%3A003751734872004&document_type=INVOICE_RESPONSE",
        "POST /v1/documents"]
    parts = _parts(wire.seen[-1])
    name, mime, content = parts.pop("file")
    assert (name, mime) == ("response.xml", "text/xml")
    text = content.decode()
    key = parts["transmission_id"][2].decode()
    assert {name: value for name, (_file, _mime, value) in parts.items()} == {
        "recipient_eia": b"0216:003751734872004", "recipient_operator": b"PEPPOL", "transmission_id": key.encode()}
    for piece in ("<cbc:ProfileID>urn:fdc:peppol.eu:poacc:bis:invoice_response:3</cbc:ProfileID>", f"<cbc:ID>{key}</cbc:ID>",
                  '<cbc:EndpointID schemeID="0216">003751734872001</cbc:EndpointID>', ">AB</cbc:ResponseCode>",
                  '<cbc:EndpointID schemeID="0216">003751734872004</cbc:EndpointID>', "<cbc:ID>567</cbc:ID>",
                  ">380</cbc:DocumentTypeCode>"):
        assert piece in text


def test_a_seller_that_reads_no_answers_gets_none():
    """«If not, the response is an empty array». Mandata lo stesso, si perderebbe."""
    transport, wire = _pair(_given(UBL), ok([]))
    with pytest.raises(ProviderError, match="non riceve risposte su Peppol"):
        run(transport.send_response(KEY, "accepted"))
    assert "POST /v1/documents" not in wire.calls


def test_a_search_without_a_list_is_not_a_yes():
    transport, wire = _pair(_given(UBL), ok({"code": "ok"}))
    with pytest.raises(ProviderError, match="non porta un elenco"):
        run(transport.send_response(KEY, "accepted"))
    assert "POST /v1/documents" not in wire.calls


def test_the_same_answer_twice_is_one():
    transport, wire = _pair(_given(UBL), ok(READER), REPEATED)
    assert run(transport.send_response(KEY, "refused", reason="REF", note="Manca l'ordine")) is None
    assert wire.calls.count("POST /v1/documents") == 1


@pytest.mark.parametrize(("missing", "tries"), [
    (f"GET /v1/invoices/{KEY}", 3), ("GET /v1/lookup/receivers", 3), ("POST /v1/documents", 1)])
def test_a_lost_answer_is_told_and_the_same_one_goes_again(missing, tries):
    """Ciò che si legge si riprova da solo. Una risposta che si manda no: la rifà chi chiama, con lo stesso
    ``transmission_id``."""
    wire = ScriptedWire(routes={**ANSWERING, missing: lost()})
    transport = _transport(wire)
    with pytest.raises(ProviderUnreachable) as failed:
        run(transport.send_response(KEY, "accepted"))
    assert not isinstance(failed.value, OutcomeUnknown) and wire.calls.count(missing) == tries
    wire.routes = ANSWERING
    run(transport.send_response(KEY, "accepted"))
    keys = [_parts(one)["transmission_id"][2] for one in wire.seen if one.url.path == "/v1/documents"]
    assert len(set(keys)) == 1


@pytest.mark.parametrize(("reply", "kind", "said"), [
    (_wrong("invalid_parameters", 400, "Request parameters are invalid", ["file is invalid"]), ProviderError,
     "invalid_parameters: Request parameters are invalid: file is invalid"),
    (_wrong("forbidden", 403), CredentialsRejected, "forbidden"),
    (ok({"type": "INVOICE_RESPONSE"}, 201), ProviderError, "Mandarla di nuovo")])
def test_an_answer_that_did_not_go_is_told(reply, kind, said):
    transport, _wire = _pair(_given(UBL), ok(READER), reply)
    with pytest.raises(ProviderError, match=said) as failed:
        run(transport.send_response(KEY, "accepted"))
    assert type(failed.value) is kind


@pytest.mark.parametrize(("response", "reason", "kind"), [
    ("disputed", "REF", NotSupported), ("refused", "", ValueError), ("accepted", "DOUBLON", ValueError)])
def test_an_answer_that_cannot_be_written_asks_nothing(response, reason, kind):
    wire = ScriptedWire()
    with pytest.raises(kind):
        run(_transport(wire).send_response(KEY, response, reason=reason))
    assert not wire.seen


# ── il rifiuto francese ────────────────────────────────────────────────────
# https://documentation.maventa.com/services-and-reach/france/#refusing-an-invoice

REFUSED = {"id": FILE, "type": "REFUSED", "status": "PENDING", "reason_code": "DOUBLON", "requested_action_code": None,
           "comment": "Facture en double", "timestamp": "2026-12-26T09:00:00Z", "file_id": None}
FINAL = _wrong("invoice_response_already_terminal", 409)


def test_a_french_invoice_is_refused_with_a_reason_of_the_reform():
    transport, wire = _pair(ok(REFUSED, 201), ok(REFUSED, 201))
    run(transport.send_response(KEY, "refused", reason="DOUBLON", note="Facture en double"))
    run(transport.send_response(KEY, "refused", reason="CMD_ERR"))
    assert _asked(wire) == [f"POST /v1/invoices/{KEY}/responses/fr/refused"] * 2
    assert [wire.body(place) for place in (1, 2)] == [
        {"reason_code": "DOUBLON", "comment": "Facture en double"}, {"reason_code": "CMD_ERR"}]


def test_a_refusal_whose_answer_was_lost_can_be_given_again():
    transport, wire = _pair(lost(), FINAL, ok([{**REFUSED, "type": "DEPOSITED", "reason_code": None}, REFUSED]))
    with pytest.raises(ProviderUnreachable):
        run(transport.send_response(KEY, "refused", reason="DOUBLON"))
    assert run(transport.send_response(KEY, "refused", reason="DOUBLON")) is None
    assert _asked(wire)[-1] == f"GET /v1/invoices/{KEY}/responses/fr"


@pytest.mark.parametrize("replies", [
    (FINAL, ok([{**REFUSED, "reason_code": "CMD_ERR"}])), (FINAL, ok([{**REFUSED, "status": "ERROR"}])),
    (FINAL, ok([{**REFUSED, "type": "REJECTED"}])), (FINAL, ok([])), (_wrong("invoice_not_in_fr_regulated_flow", 422),)])
def test_a_refusal_that_is_not_ours_stays_an_error(replies):
    transport, _wire = _pair(*replies)
    with pytest.raises(ProviderError) as failed:
        run(transport.send_response(KEY, "refused", reason="DOUBLON"))
    assert failed.value.raw["status_code"] in (409, 422)


# ── la forma della 0.12 ────────────────────────────────────────────────────


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
def test_the_form_of_0_12_receives_too():
    wire = ScriptedWire(SIGN_IN, ok([_card()]), ok(_card()), _given(UBL))
    transport = get_transport("hub", TransportConfig(name="maventa", wire=wire, extra=dict(KEYS)))
    assert isinstance(transport, MaventaTransport)
    assert transport.operations >= {"receive", "evidence", "respond"} and "confirm" not in transport.operations
    listed, = run(transport.list_received())
    assert run(transport.fetch_received(listed.provider_id)).content == UBL

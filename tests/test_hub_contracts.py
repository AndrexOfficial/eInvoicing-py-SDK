"""L'hub configurabile di fronte ai contratti veri dei fornitori: come viaggia il
documento, dove si leggono identificativo, stato e rifiuti, e che cosa succede
quando la risposta non arriva."""
import asyncio
import base64
import uuid
from dataclasses import replace

import httpx
import pytest

from einvoice.enums import DocumentType, NotificationType
from einvoice.errors import (
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    SandboxUnavailable,
)
from einvoice.formats.base import RenderedDocument
from einvoice.transport import (
    PROVIDER_PRESETS,
    TransportConfig,
    idempotency_key,
    transport_for_provider,
)
from einvoice.transport.generic_hub import GenericHubTransport
from einvoice.transport.presets.facts import DocumentLookup, IdempotencyKey, SandboxCredential
from einvoice.transport.presets.model import _hub, _sandbox
from wire_tools import ScriptedWire, lost, ok, sale

LIVE = "https://api.fornitore.example"
READ = {"source": "https://docs.fornitore.example/api", "verified_on": "2026-12-26"}


def _transport(wire, *, environment="production", **config):
    extra = config.pop("extra", {})
    return GenericHubTransport(TransportConfig(**{
        "name": "prova", "base_url": LIVE, "api_key": "chiave-api", "environment": environment,
        "extra": extra, "wire": wire, **config}))


def _send(hub, document=None):
    return asyncio.run(hub.transmit(*(document or sale())))


def _status(hub, provider_id="D1"):
    return asyncio.run(hub.fetch_status(provider_id))


@pytest.fixture
def preset(monkeypatch):
    def declare(**fields):
        made = _hub("prova", "Fornitore di prova", "IT", **{"base_url": LIVE, **fields})
        monkeypatch.setitem(PROVIDER_PRESETS, "prova", made)
        return made
    return declare


# ── come viaggia il documento ──────────────────────────────────────────────


def test_a_field_name_can_be_a_path_and_the_fixed_fields_stay_beside_the_file():
    """Legalinvoice HUB: ``{"attachment": {"attachment": …, "nome": …}}``."""
    document = sale()
    wire = ScriptedWire(ok({"requestId": "R1"}))
    result = _send(_transport(wire, company_id="42", extra={
        "content_field": "attachment.attachment", "filename_field": "attachment.nome",
        "company_field": "", "extra_fields": {"attachment": {"tipo": "XML"}, "sezionale": "A"},
        "id_field": "requestId"}), document)
    assert result.provider_id == "R1"
    assert wire.body() == {"sezionale": "A", "attachment": {
        "tipo": "XML", "nome": document[0].filename,
        "attachment": base64.b64encode(document[0].content).decode()}}


@pytest.mark.parametrize("extra, kind", [
    ({}, "application/xml"), ({"content_type": "application/octet-stream"}, "application/octet-stream"),
])
def test_the_file_can_be_the_body_with_the_type_the_provider_wants(extra, kind):
    document = sale()
    wire = ScriptedWire(ok({"id": "D1"}))
    _send(_transport(wire, extra={"body_format": "xml", **extra}), document)
    assert wire.seen[0].headers["content-type"] == kind
    assert wire.seen[0].content == document[0].content


def test_the_file_can_be_a_part_of_a_form():
    document = sale()
    wire = ScriptedWire(ok({"id": "D1"}))
    _send(_transport(wire, extra={"body_format": "multipart", "content_field": "file", "filename_field": "",
                                  "extra_fields": {"send_to_pa": True, "metadata": {"paese": "IT"}}}), document)
    body = wire.seen[0].content
    assert wire.seen[0].headers["content-type"].startswith("multipart/form-data; boundary=")
    assert f'name="file"; filename="{document[0].filename}"'.encode() in body and document[0].content in body
    assert b'name="send_to_pa"\r\n\r\ntrue\r\n' in body
    # Avalara: ``--form 'metadata="{…}";type=application/json'``.
    assert b'name="metadata"\r\nContent-Type: application/json\r\n\r\n{"paese": "IT"}\r\n' in body


def test_the_file_can_travel_as_text_inside_the_json():
    """Billit: ``{"XML": "<?xml …"}``, senza base64."""
    document = sale()
    wire = ScriptedWire(ok({"InboxItemID": 5}))
    result = _send(_transport(wire, extra={"content_field": "XML", "content_encoding": "text", "company_field": "",
                                           "filename_field": "", "id_field": "InboxItemID"}), document)
    assert wire.body() == {"XML": document[0].content.decode("utf-8")} and result.provider_id == "5"


def test_the_company_goes_in_the_path_quoted():
    wire = ScriptedWire(ok({"id": "D1"}), ok({"status": "delivered"}))
    hub = _transport(wire, company_id="../12?x", extra={
        "upload_path": "/accounts/{company_id}/invoices?standard=UBL", "status_path": "/accounts/{company_id}/{id}"})
    _send(hub)
    _status(hub, "a/b")
    assert [str(r.url) for r in wire.seen] == [
        f"{LIVE}/accounts/..%2F12%3Fx/invoices?standard=UBL", f"{LIVE}/accounts/..%2F12%3Fx/a%2Fb"]


@pytest.mark.parametrize("kind, words, word", [
    (DocumentType.INVOICE, {}, "invoice"), (DocumentType.CREDIT_NOTE, {}, "credit_note"),
    (DocumentType.CREDIT_NOTE, {"credit_note": "CREDIT_NOTE"}, "CREDIT_NOTE"),
])
def test_a_credit_note_is_declared_in_the_words_of_the_provider(kind, words, word):
    wire = ScriptedWire(ok({"id": "D1"}))
    _send(_transport(wire, extra={
        "upload_path": "/documents/{document_type}/PT", "document_types": words,
        "extra_fields": {"meta": {"types": ["{document_type}"], "draft": False}}}), sale(kind=kind))
    assert wire.calls == [f"POST /documents/{word}/PT"]
    assert wire.body()["meta"] == {"types": [word], "draft": False}


def test_the_fixed_fields_can_carry_what_the_operator_configured():
    wire = ScriptedWire(ok({"id": "D1"}))
    _send(_transport(wire, company_id="42", extra={
        "country_mandate": "GB-B2B-PEPPOL", "company_field": "",
        "extra_fields": {"metadata": {"countryMandate": "{country_mandate}", "companies": ["{company_id}", 7]}}}))
    assert wire.body()["metadata"] == {"countryMandate": "GB-B2B-PEPPOL", "companies": ["42", 7]}


def test_a_value_is_written_as_it_is_even_when_it_looks_like_a_placeholder():
    wire = ScriptedWire(ok({"id": "D1"}))
    _send(_transport(wire, company_id="{username}", extra={"extra_fields": {"who": "{company_id}"}}))
    assert wire.body()["who"] == "{username}"


def test_a_fixed_field_that_wants_a_missing_value_stops_at_the_start():
    """Un ``{country_mandate}`` scritto così in un documento vero lo legge il fornitore."""
    with pytest.raises(ProviderConfigError, match=r"extra\['extra_fields'\] vuole 'country_mandate'"):
        _transport(ScriptedWire(), extra={"extra_fields": {"metadata": {"mandate": "{country_mandate}"}}})


@pytest.mark.parametrize("knob", ["upload_path", "status_path"])
def test_a_path_that_wants_the_company_stops_at_the_start(knob):
    """Senza, ``/accounts//invoices`` è un altro indirizzo e risponde 404."""
    path = {knob: "/accounts/{company_id}/invoices"}
    with pytest.raises(ProviderConfigError, match=rf"extra\['{knob}'\] vuole 'company_id'"):
        _transport(ScriptedWire(), extra=path)
    assert _transport(ScriptedWire(), company_id="42", extra=path)


@pytest.mark.parametrize("extra", [
    {"body_format": "yaml"}, {"answer_format": "csv"}, {"status_map": {"ok": "bene"}}, {"status_map": ["ok"]},
    {"content_encoding": "utf-8"},
])
def test_a_knob_with_a_wrong_value_stops_at_the_start(extra):
    with pytest.raises(ProviderConfigError, match=next(iter(extra))):
        _transport(ScriptedWire(), extra=extra)


# ── il parametro che sceglie la prova ──────────────────────────────────────


def _by_parameter(place):
    return _sandbox("credentials", source=READ["source"], credential=SandboxCredential(
        parameter="sendMode", value="cert", place=place, **READ))


@pytest.mark.parametrize("place, extra, found", [
    ("header", {}, lambda r: r.headers["sendmode"] == "cert"),
    ("query", {"upload_path": "/invoices?standard=UBL"},
     lambda r: dict(r.url.params) == {"standard": "UBL", "sendMode": "cert"}),
    ("body", {}, lambda r: b'"sendMode": "cert"' in r.content or b'"sendMode":"cert"' in r.content),
    ("body", {"body_format": "multipart"}, lambda r: b'name="sendMode"\r\n\r\ncert\r\n' in r.content),
])
def test_a_test_carries_the_parameter_and_a_real_document_does_not(preset, place, extra, found):
    preset(sandbox=_by_parameter(place), extra=extra)
    for environment, carried in (("sandbox", True), ("production", False)):
        wire = ScriptedWire(ok({"id": "D1"}))
        result = _send(_transport(wire, base_url=None, environment=environment))
        assert result.environment == environment
        assert (b"sendMode" in wire.seen[0].content or "sendmode" in str(wire.seen[0].headers).lower()
                or "sendMode" in str(wire.seen[0].url)) is carried
        if carried:
            assert found(wire.seen[0])


def test_a_body_that_cannot_carry_the_parameter_does_not_leave(preset):
    """Il corpo è il file: la prova non si può scegliere, quindi non parte."""
    preset(sandbox=_by_parameter("body"), extra={"body_format": "xml"})
    wire = ScriptedWire(ok({"id": "D1"}))
    with pytest.raises(SandboxUnavailable, match="sendMode"):
        _send(_transport(wire, base_url=None, environment="sandbox"))
    assert wire.seen == []


# ── la risposta all'invio ──────────────────────────────────────────────────


@pytest.mark.parametrize("where, found", [
    ("https://api.fornitore.example/v1/documents/9f%2F2c", "9f/2c"), ("/documents/77/", "77"), ("abc", "abc"),
])
def test_the_id_can_be_in_a_header(where, found):
    """InExchange e Tradeshift rispondono 201 col solo ``Location``."""
    wire = ScriptedWire(httpx.Response(201, headers={"Location": where}))
    assert _send(_transport(wire, extra={"id_header": "Location"})).provider_id == found


def test_the_header_wins_over_an_id_of_something_else():
    wire = ScriptedWire(ok({"id": "utente-3"}, 201, Location="/documents/77"))
    assert _send(_transport(wire, extra={"id_header": "Location"})).provider_id == "77"


ANAF = {"answer_format": "xml", "body_format": "xml", "id_field": "index_incarcare", "status_field": "stare",
        "error_field": "Errors", "status_map": {"ok": "accepted", "nok": "rejected", "in prelucrare": "pending"}}
_UPLOAD = '<header xmlns="mfp:anaf:dgti:spv:respUploadFisier:v1" dateResponse="202612261140" %s</header>'


def _xml(text, status=200):
    return httpx.Response(status, content=text.encode(), headers={"Content-Type": "application/xml"})


def test_an_answer_in_xml_is_read_by_its_attributes():
    wire = ScriptedWire(_xml(_UPLOAD % 'ExecutionStatus="0" index_incarcare="3828">'),
                        _xml('<header xmlns="mfp:anaf:dgti:efactura:stareMesajFactura:v1" stare="in prelucrare"/>'))
    hub = _transport(wire, extra=ANAF)
    assert _send(hub).provider_id == "3828"
    assert wire.seen[0].headers["accept"] == "application/xml"
    status = _status(hub, "3828")
    assert (status.status, status.sdi_status) == ("pending", "in prelucrare")


@pytest.mark.parametrize("errors", [
    '<Errors errorMessage="Fisierul nu este valid"/>',
    '<Errors errorMessage="Fisierul nu este valid"/><Errors errorMessage="CIF gresit"/>',
])
def test_a_refusal_inside_a_200_is_a_refusal(errors):
    """Il servizio risponde 200 e scrive gli errori: niente è stato preso."""
    wire = ScriptedWire(_xml(_UPLOAD % f'ExecutionStatus="1">{errors}'))
    with pytest.raises(DocumentRejected, match="Fisierul nu este valid") as caught:
        _send(_transport(wire, extra=ANAF))
    assert ("CIF gresit" in str(caught.value)) == ("CIF" in errors)


@pytest.mark.parametrize("page", [
    "<html><body>Manutenzione programmata</body></html>",
    '<HTML xmlns="http://www.w3.org/1999/xhtml"><body id="D1"/></HTML>',
])
def test_a_courtesy_page_is_not_an_answer_even_when_it_is_xml(page):
    """Letta come una risposta, la fattura risultava inviata."""
    wire = ScriptedWire(httpx.Response(200, content=page.encode(), headers={"content-type": "text/html"}))
    with pytest.raises(OutcomeUnknown):
        _send(_transport(wire, extra={"answer_format": "xml", "id_field": "DocumentId"}))


def test_an_xml_that_declares_entities_is_not_read():
    bomb = '<!DOCTYPE a [<!ENTITY b "bbbb">]><header index_incarcare="&b;"/>'
    with pytest.raises(OutcomeUnknown):
        _send(_transport(ScriptedWire(_xml(bomb)), extra=ANAF))


@pytest.mark.parametrize("answer, status, said", [
    ({"id": "7", "sdi_stato": "ERRO", "sdi_messaggio": "Partita IVA errata"}, "error", "Partita IVA errata"),
    ({"id": "7", "sdi_stato": "INVI"}, "submitted", "XML caricato su prova"),
])
def test_a_document_taken_and_refused_at_once_keeps_its_id(answer, status, said):
    result = _send(_transport(ScriptedWire(ok(answer)), extra={
        "status_field": "sdi_stato", "message_field": "sdi_messaggio", "status_map": {"ERRO": "error"}}))
    assert (result.provider_id, result.status, result.message) == ("7", status, said)


def test_an_answer_without_an_id_says_which_knob_to_set():
    result = _send(_transport(ScriptedWire(ok({"esitoInvio": "preso"}))))
    assert result.provider_id is None and "id_field" in result.message


@pytest.mark.parametrize("reply", [
    lost(), ok(status=502), ok(status=504), httpx.Response(200, text="<html>filtro</html>"),
    httpx.Response(302, headers={"Location": "https://altrove.example/"}),
])
def test_an_answer_that_never_came_is_an_unknown_outcome(reply):
    wire = ScriptedWire(reply)
    with pytest.raises(OutcomeUnknown) as caught:
        _send(_transport(wire))
    assert caught.value.status == "unknown" and len(wire.seen) == 1


# ── lo stato ───────────────────────────────────────────────────────────────


def test_the_status_can_be_nested_and_in_the_words_of_the_provider():
    wire = ScriptedWire(ok({"datiProcesso": {"stato": "SCARTATO_SDI", "note": "00404"}, "idSdi": 77}))
    status = _status(_transport(wire, extra={
        "status_field": "datiProcesso.stato", "message_field": "datiProcesso.note", "sdi_id_field": "idSdi",
        "status_map": {"scartato-sdi": "rejected"}}))
    assert (status.status, status.sdi_status, status.message, status.sdi_id) == (
        "rejected", "SCARTATO_SDI", "00404", "77")


@pytest.mark.parametrize("field, answer, said", [
    ("processo.erroreSdi", {"processo": {"erroreSdi": ["00404", "Fattura duplicata"]}}, "00404; Fattura duplicata"),
    ("events.message", {"events": [{"message": "Inviata"}, {"message": "Scartata"}, {"message": "Scartata"}]},
     "Inviata; Scartata"),
    ("errors.0.text", {"errors": [{"text": "primo"}, {"text": "secondo"}]}, "primo"),
    ("errors", {"data": {"errors": [{"code": "X1", "text": "respinta"}]}}, "X1; respinta"),
    ("code", {"code": 404}, "404"),
    ("events.message", {"events": []}, None),
    ("", {"descrizione": "Codice destinatario errato"}, "Codice destinatario errato"),
    ("nota", {"data": {"message": "Partita IVA errata"}}, "Partita IVA errata"),
])
def test_the_reason_can_be_a_list_or_inside_one(field, answer, said):
    wire = ScriptedWire(ok({"status": "rejected", **answer}))
    assert _status(_transport(wire, extra={"message_field": field})).message == said


HISTORY = [{"date": "2026-12-26T10:00:00Z", "status": {"code": "SUBMITTED"}},
           {"date": "2026-12-26T12:30:00+01:00", "status": {"code": "REFUSED"}},
           {"date": "2026-12-26T11:00:00Z", "status": {"code": "RECEIVED"}}]


@pytest.mark.parametrize("answer, extra", [
    (HISTORY, {}), (HISTORY[::-1], {}), ({"history": HISTORY}, {"status_items": "history"}),
])
def test_in_a_history_the_most_recent_entry_counts(answer, extra):
    """Iopole risponde con l'elenco dei passaggi, senza garantirne l'ordine. Le
    12:30 di Roma sono le 11:30 UTC, dopo le 11:00."""
    status = _status(_transport(ScriptedWire(ok(answer)), extra={
        "status_latest_by": "date", "status_field": "status.code", "status_map": {"REFUSED": "rejected"}, **extra}))
    assert (status.status, status.sdi_status) == ("rejected", "REFUSED")


@pytest.mark.parametrize("order", [1, -1])
def test_entries_written_together_keep_the_order_of_the_list(order):
    entries = [{"at": 1, "status": "sent"}, {"at": 2, "status": "delivered"}, {"at": 2, "status": "rejected"}]
    status = _status(_transport(ScriptedWire(ok(entries[::order])), extra={"status_latest_by": "at"}))
    assert status.sdi_status == "rejected"


@pytest.mark.parametrize("notifications, where", [
    ("answer", "l'esito è nella risposta all'invio"), ("webhook", "l'esito arriva con le notifiche"),
    ("both", "l'esito è nella risposta all'invio e nelle notifiche"), ("unknown", "chiedere l'esito al fornitore"),
])
def test_a_status_nobody_publishes_is_not_asked_for(preset, notifications, where):
    """Billit: ``POST /peppol/sendxml`` risponde subito, e un indirizzo da cui
    rileggere il documento non c'è (https://docs.billit.be/docs/send-ubl-to-peppol-1.md).
    Storecove avvisa soltanto: nella sua risposta all'invio c'è solo l'identificativo."""
    preset(supports=("send",), notifications=notifications)
    found = _status(_transport(ScriptedWire(), base_url=None))
    assert (found.status, found.provider_id) == ("unknown", "D1") and found.message.endswith(where)

    wire = ScriptedWire(ok({"status": "delivered"}))
    asked = _status(_transport(wire, base_url=None, extra={"status_path": "/mio/{id}"}))
    assert asked.status == "delivered" and wire.calls == ["GET /mio/D1"], "chi conosce il percorso lo dichiara"


def test_an_empty_history_is_an_unknown_status():
    assert _status(_transport(ScriptedWire(ok([])), extra={"status_latest_by": "date"})).status == "unknown"


# ── le notifiche di Openapi ────────────────────────────────────────────────


def _openapi_notice(kind, **message):
    return {"event": "customer-notification", "data": {"notification": {
        "invoice_uuid": "u-1", "type": kind, "message": {"identificativo_sdi": "99", **message}}}}


@pytest.mark.parametrize("payload, kind, positive", [
    (_openapi_notice("NS", lista_errori={"Errore": {"Codice": "00404", "Descrizione": "Fattura duplicata"}}),
     NotificationType.REJECTED, False),
    (_openapi_notice("RC"), NotificationType.DELIVERED, True),
    (_openapi_notice("DT"), NotificationType.DEADLINE_PASSED, True),
    (_openapi_notice("NE", esito_committente={"esito": "EC01"}), NotificationType.OUTCOME, True),
    (_openapi_notice("NE", esito_committente={"esito": "EC02"}), NotificationType.OUTCOME, False),
])
def test_a_notification_wrapped_in_an_event_is_read(payload, kind, positive):
    note = _transport(ScriptedWire()).parse_notification(payload)
    assert (note.type, note.positive, note.sdi_id) == (kind, positive, "99")
    if kind is NotificationType.REJECTED:
        assert note.message == "[00404] Fattura duplicata"


@pytest.mark.parametrize("marking, status", [
    ("accepted-pa", "accepted"), ("rejected-pa", "rejected"), ("deadline-terms", "accepted"),
    ("delivered-pa", "delivered"), ("waiting", "pending"), ("quarantena", "pending"), ("invoice-error", "error"),
])
def test_every_marking_of_openapi_has_a_status(marking, status):
    hub = _transport(ScriptedWire(ok({"marking": marking})), extra={"status_field": "marking"})
    assert _status(hub).status == status


# ── la chiave di idempotenza ───────────────────────────────────────────────


@pytest.mark.parametrize("fact, extra, read", [
    ({"header": "Idempotency-Key"}, {}, lambda wire, n: wire.seen[n].headers["idempotency-key"]),
    ({"header": "Idempotency-Key"}, {"body_format": "xml"}, lambda wire, n: wire.seen[n].headers["idempotency-key"]),
    ({"body_field": "idempotencyGuid"}, {}, lambda wire, n: wire.body(n)["idempotencyGuid"]),
])
def test_the_same_document_carries_the_same_key(preset, fact, extra, read):
    preset(idempotency=IdempotencyKey(**fact, **READ), extra=extra)
    document, corrected = sale(), sale("2026/0008")
    wire = ScriptedWire(*(ok({"id": "D"}) for _ in range(3)))
    for sent in (document, document, corrected):
        _send(_transport(wire, base_url=None), sent)
    first, again, other = (read(wire, n) for n in range(3))
    assert first == again != other
    assert uuid.UUID(first).version == 4, "Avalara risponde 400 a un UUID di un'altra versione"


def test_the_key_can_be_the_id_that_the_provider_wants_in_the_address():
    """Tradeshift: ``POST /documents/dispatcher?documentId=…`` vuole un UUID scelto
    da chi invia, uno per documento (https://developers.tradeshift.com/rest/docs/api)."""
    wire = ScriptedWire(*(ok({"id": "D"}) for _ in range(3)))
    hub = _transport(wire, extra={"upload_path": "/documents/dispatcher?documentId={idempotency_key}"})
    document, other = sale(), sale("2026/0008")
    for sent in (document, document, other):
        _send(hub, sent)
    first, again, different = (r.url.params["documentId"] for r in wire.seen)
    assert first == again == idempotency_key(document[0], "prova", None) != different
    assert str(uuid.UUID(first)) == first


def test_two_companies_never_share_a_key():
    document = RenderedDocument(standard="fatturapa", content=b"<a/>", mime="application/xml", filename="a.xml")
    assert idempotency_key(document, "prova", "1") != idempotency_key(document, "prova", "2")


# ── un invio dall'esito sconosciuto ────────────────────────────────────────


def _recover(hub, document=None):
    return asyncio.run(hub.recover(*(document or sale())))


def test_without_a_search_the_answer_is_to_ask_a_person():
    found = _recover(_transport(ScriptedWire()))
    assert (found.state, found.safe_to_resend) == ("unknown", False)


def test_with_an_idempotency_key_the_same_document_can_be_sent_again(preset):
    preset(idempotency=IdempotencyKey(header="Idempotency-Key", **READ))
    found = _recover(_transport(ScriptedWire(), base_url=None))
    assert (found.state, found.safe_to_resend) == ("unknown", True)
    assert READ["source"] in found.message and "rifiuto" not in found.message


def test_where_a_repeated_key_is_refused_the_refusal_means_that_the_first_arrived(preset):
    """Storecove risponde 422 a un ``idempotencyGuid`` già visto: chi rimanda
    leggerebbe come respinta una fattura arrivata."""
    preset(idempotency=IdempotencyKey(body_field="idempotencyGuid", repeated="refused", **READ))
    found = _recover(_transport(ScriptedWire(), base_url=None))
    assert found.safe_to_resend and "il primo invio era arrivato" in found.message
    with pytest.raises(ValueError, match="same o refused"):
        IdempotencyKey(header="Idempotency-Key", repeated="422", **READ)


def test_a_document_is_found_by_its_file_name(preset):
    preset(document_lookup=DocumentLookup(path="/send?file_name={filename}", match="file_name", **READ))
    document = sale()
    name = document[0].filename
    wire = ScriptedWire(ok([{"id": 5, "file_name": "altro.xml"}, {"id": 6, "file_name": name, "idSdi": 9}]))
    found = _recover(_transport(wire, base_url=None), document)
    assert (found.state, found.result.provider_id, found.result.sdi_id) == ("received", "6", "9")
    assert found.result.environment == "production"
    assert wire.seen[0].method == "GET" and dict(wire.seen[0].url.params) == {"file_name": name}


def test_a_document_that_is_not_in_the_list_can_be_sent_again(preset):
    preset(document_lookup=DocumentLookup(path="/send?file_name={filename}", match="file_name", **READ))
    found = _recover(_transport(ScriptedWire(ok([])), base_url=None))
    assert (found.state, found.safe_to_resend) == ("not_received", True)


@pytest.mark.parametrize("day, state", [
    ("2026-12-26", "received"), ("2025-12-26", "unknown"), (None, "unknown"),
])
def test_a_number_is_recognised_only_with_its_date(preset, day, state):
    """I numeri ricominciano ogni anno: la 2026/0007 di un altro non è questa."""
    preset(document_lookup=DocumentLookup(path="/fatture?numero={number}", match="numero", by="number",
                                          items="fatture", date_field="dati.data", **READ))
    item = {"id": 1, "numero": "2026/0007", "dati": {"data": day}}
    found = _recover(_transport(ScriptedWire(ok({"fatture": [item]})), base_url=None))
    assert (found.state, found.safe_to_resend) == (state, False)


def test_the_search_itself_never_sends_anything(preset):
    preset(document_lookup=DocumentLookup(path="/send?file_name={filename}", match="file_name", **READ))
    wire = ScriptedWire(ok(status=500))
    with pytest.raises(Exception):  # noqa: B017 — conta che non sia partito niente
        _recover(_transport(wire, base_url=None))
    assert {r.method for r in wire.seen} == {"GET"}


# ── un secondo tentativo, chiesto da una persona ───────────────────────────


def _resend(preset, *replies, searchable=True):
    if searchable:
        preset(document_lookup=DocumentLookup(path="/send?file_name={filename}", match="file_name", **READ))
    document = sale()
    wire = ScriptedWire(*(reply(document) if callable(reply) else reply for reply in replies))
    hub = _transport(wire, **({"base_url": None} if searchable else {}))
    return asyncio.run(hub.resend(*document)), [r.method for r in wire.seen]


def test_a_second_try_does_not_send_what_the_provider_already_has(preset):
    result, methods = _resend(preset, lambda document: ok([{"id": 6, "file_name": document[0].filename}]))
    assert (result.status, result.provider_id, methods) == ("submitted", "6", ["GET"])


def test_a_second_try_sends_what_the_provider_does_not_have(preset):
    result, methods = _resend(preset, ok([]), ok({"id": 8}))
    assert (result.status, result.provider_id, methods) == ("submitted", "8", ["GET", "POST"])


def test_a_second_try_sends_when_nobody_can_say():
    """Chi lo chiede ha guardato nel pannello del fornitore."""
    result, methods = _resend(None, ok({"id": 8}), searchable=False)
    assert (result.provider_id, methods) == ("8", ["POST"])


def test_a_second_try_stops_when_the_search_fails(preset):
    # Una seconda richiesta non avrebbe risposta: ``ScriptedWire`` la rifiuta.
    with pytest.raises(ProviderError) as caught:
        _resend(preset, ok({"error": "no"}, 403))
    assert not isinstance(caught.value, OutcomeUnknown), "non è partito niente"


# ── un contratto che l'hub non sa parlare ──────────────────────────────────

CANNOT = [({"missing_adapter": "l'invio è in due chiamate"}, "l'invio è in due chiamate"),
          ({"national_format": "cXML"}, "accetta solo cXML")]


@pytest.mark.parametrize("facts, said", CANNOT)
@pytest.mark.parametrize("asked", [
    {"environment": "production"}, {"environment": "sandbox", "sandbox_base_url": "https://prova.altrove.example"},
])
def test_a_provider_the_hub_cannot_serve_stops_before_the_first_document(preset, facts, said, asked):
    preset(docs="https://docs.fornitore.example", **facts)
    by_key = lambda: transport_for_provider("prova", api_key="k", wire=ScriptedWire(), **asked)
    by_hand = lambda: _transport(ScriptedWire(), base_url=None, **asked)
    for build in (by_key, by_hand):
        with pytest.raises(ProviderConfigError, match=said) as caught:
            build()
        assert "https://docs.fornitore.example" in str(caught.value) and "upload_path" in str(caught.value)


@pytest.mark.parametrize("facts, said", CANNOT)
@pytest.mark.parametrize("status", ["private", "unknown", "none"])
def test_a_refused_test_does_not_ask_for_an_address_that_would_not_help(preset, facts, said, status):
    """Chi si registra per avere l'indirizzo di prova scoprirebbe dopo che il
    pacchetto quel canale non lo parla."""
    preset(sandbox=_sandbox(status, source=READ["source"]), **facts)
    for build in (lambda: transport_for_provider("prova", environment="sandbox"),
                  lambda: _transport(ScriptedWire(), base_url=None, environment="sandbox")):
        with pytest.raises(SandboxUnavailable, match=said) as caught:
            build()
        said_all = str(caught.value)
        assert "sandbox_base_url" not in said_all and "production" not in said_all and "simulator" in said_all


@pytest.mark.parametrize("facts, said", CANNOT)
def test_who_brings_the_shape_of_the_request_still_needs_the_address(preset, facts, said):
    """Con un ``upload_path`` suo l'indirizzo di prova torna a servire: l'errore lo chiede."""
    preset(sandbox=_sandbox("private", source=READ["source"]), **facts)
    own = {"environment": "sandbox", "extra": {"upload_path": "/mia"}}
    for build in (lambda: transport_for_provider("prova", **own),
                  lambda: _transport(ScriptedWire(), base_url=None, **own)):
        with pytest.raises(SandboxUnavailable, match="sandbox_base_url") as caught:
            build()
        assert said not in str(caught.value)


@pytest.mark.parametrize("facts, said", CANNOT)
def test_who_brings_the_shape_of_the_request_can_use_it(preset, facts, said):
    preset(**facts)
    wire = ScriptedWire(ok({"id": "D1"}), ok({"id": "D2"}))
    own = {"extra": {"upload_path": "/mia"}, "environment": "production", "wire": wire}
    _send(transport_for_provider("prova", api_key="k", **own))
    _send(_transport(wire, base_url=None, **{k: v for k, v in own.items() if k != "wire"}))
    assert wire.calls == ["POST /mia", "POST /mia"]


@pytest.mark.parametrize("facts, said", CANNOT)
def test_the_simulator_of_that_provider_still_works(preset, facts, said):
    preset(**facts)
    assert _send(transport_for_provider("prova", environment="simulator")).environment == "simulator"


def test_a_preset_can_say_that_its_contract_is_followed():
    made = _hub("prova", "Fornitore", "IT", endpoints_verified=True)
    assert made.endpoints_verified and not replace(made, endpoints_verified=False).endpoints_verified

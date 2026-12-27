"""Basware, Network API: l'invio. Il documento sta in ``test_adapter_basware_document.py``, ciò che viene dopo in
``test_adapter_basware_after.py``.

Indirizzi, intestazioni ed errori, letti il 2026-12-26, sono quelli di
https://web.archive.org/web/20250117085442/https://network-developer.basware.com/api/ («API for Invoices v3», «API for
Files v2», «Error codes») e dei comandi ``curl`` di
https://web.archive.org/web/20260611075114/https://developer.basware.com/en/api/network/guide.
"""
from __future__ import annotations

import asyncio
import json
import re
from base64 import b64encode
from dataclasses import replace
from decimal import Decimal
from typing import Any

import httpx
import pytest
from test_adapter_basware_document import CUSTOMER, written
from test_adapter_cxml_document import bill, line

from einvoice import Attachment, get_renderer
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
    ValidationError,
)
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.basware import BaswareTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, lost, ok

API, TEST = "https://api.basware.com", "https://test-api.basware.com"
#: La forma di un ``bumId``, dal messaggio di ``Error.004.0003``.
BUM_ID = re.compile("[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
FILE_ID = "d864fc85d1704cabb23553e8"
PDF = Attachment("invoice1.pdf", b"%PDF-1.4 prova", "application/pdf")
#: Un invio preso: 201, senza un corpo descritto.
CREATED = httpx.Response(201)


def run(work: Any) -> Any:
    return asyncio.run(work)


def basware(wire: Any, **config: Any) -> BaswareTransport:
    return transport_for_provider("basware", wire=wire, **{
        "environment": "production", "username": "utente-di-sistema", "password": "parola", **config})


def sale(**changed: Any) -> tuple[Any, Any]:
    invoice = bill(**{"buyer": CUSTOMER, **changed})
    return get_renderer("ubl").render(invoice), invoice


def failed(status: int, code: str = "", message: str = "Business document rejected", **headers: str) -> httpx.Response:
    """Un errore come quello dell'esempio."""
    return ok({"error": {"id": "c842c9c3-75e5-4c32-ae3f-c1fe250fc186", "type": "VALIDATION", "message": message,
                         **({"code": code} if code else {}), "info": "Contact Basware Support"}}, status, **headers)


def queue(*words: str, bum_id: str) -> httpx.Response:
    """La coda, con gli esiti di un documento."""
    return ok({"hasMoreItems": False, "notifications": [
        {"resourceId": bum_id, "notificationType": "BusinessDocument", "resourceType": "Invoice",
         "acknowledgementId": f"78a25143-68de-5131-a4e2-56756756ee{number:02d}", "responseCode": "TechnicalAccept",
         "actionCode": word, "notificationCreated": f"13345784850{number:02d}", "description": f"It is {word}"}
        for number, word in enumerate(words)]})


# ── le richieste, per intero ───────────────────────────────────────────────


@pytest.mark.parametrize("environment, base", [("production", API), ("sandbox", TEST)])
def test_the_invoice_is_put_at_its_own_address(environment, base):
    wire = ScriptedWire(CREATED)
    file, invoice = sale()
    result = run(basware(wire, environment=environment).transmit(file, invoice))
    request, = wire.seen
    bum_id = str(request.url).rpartition("/")[2]
    assert (request.method, str(request.url)) == ("POST", f"{base}/v3/invoices/{bum_id}")
    assert BUM_ID.fullmatch(bum_id)
    assert request.headers["authorization"] == "Basic " + b64encode(b"utente-di-sistema:parola").decode()
    assert request.headers["content-type"] == request.headers["accept"] == "application/json"
    assert BUM_ID.fullmatch(request.headers["x-bw-request-id"])
    body = wire.body()
    assert list(body) == ["clientToken", "documentType", "processingPreference", "data"]
    assert BUM_ID.fullmatch(body["clientToken"]) and body["clientToken"] != bum_id
    assert json.loads(request.content, parse_float=Decimal) == {"clientToken": body["clientToken"], **written(invoice)}

    assert (result.status, result.provider_id, result.environment) == ("submitted", bum_id, environment)
    assert result.message == "Fattura presa in carico da basware" and result.raw["bum_id"] == bum_id
    assert result.transmitted == request.content, "si conserva ciò che è partito"


def test_the_files_go_first_and_the_invoice_cites_them():
    wire = ScriptedWire(ok({"version": "1.0", "fileId": FILE_ID}), ok({"version": "1.0", "fileId": "altro"}), CREATED)
    second = Attachment("foglio ore.CSV", b"a;b\r\n", "text/csv")
    result = run(basware(wire).transmit(*sale(attachments=[PDF, second])))
    assert wire.calls == ["POST /v2/files", "POST /v2/files", f"POST /v3/invoices/{result.provider_id}"]
    sent = wire.body()
    assert sent["fileRefs"] == [{"refId": FILE_ID}, {"refId": "altro"}]
    assert list(sent) == ["clientToken", "documentType", "fileRefs", "processingPreference", "data"]
    # Il corpo che scrive ``curl -H "Content-Type: multipart/mixed" -F request=… -F file=@invoice1.pdf``.
    request = wire.seen[0]
    kind, _, boundary = request.headers["content-type"].partition("; boundary=")
    told = json.dumps({"bumId": result.provider_id, "fileType": "attachmentFile"})
    assert kind == "multipart/mixed" and request.content.replace(b'": "', b'":"').replace(b'", "', b'","') == (
        f'--{boundary}\r\nContent-Disposition: attachment; name="request"\r\nContent-Type: application/json\r\n\r\n'
        f'{told}\r\n--{boundary}\r\nContent-Disposition: attachment; name="file"; filename="invoice1.pdf"\r\n'
        f"Content-Type: application/pdf\r\n\r\n%PDF-1.4 prova\r\n--{boundary}--\r\n"
    ).replace('": "', '":"').replace('", "', '","').encode()
    assert b'filename="foglio_ore.CSV"\r\nContent-Type: text/csv\r\n\r\na;b\r\n\r\n--' in wire.seen[1].content
    asked = [one.headers["x-bw-request-id"] for one in wire.seen]
    assert len(set(asked)) == 3, "ogni richiesta ha il suo identificativo"


def test_a_preview_is_what_goes_out():
    wire = ScriptedWire(CREATED)
    transport, document = basware(wire), sale()
    seen = transport.preview(*document)
    assert wire.seen == []
    run(transport.transmit(*document))
    sent = json.loads(wire.seen[0].content)
    del sent["clientToken"]
    assert json.loads(seen) == sent


def test_the_same_document_has_the_same_identifiers():
    """«retry should be executed with the same clientToken»."""
    def sent(document: tuple[Any, Any], **config: Any) -> tuple[str, str]:
        wire = ScriptedWire(CREATED, routes={"POST /v2/files": ok({"fileId": FILE_ID})})
        result = run(basware(wire, **config).transmit(*document))
        return result.provider_id, json.loads(wire.seen[-1].content)["clientToken"]

    first = sent(sale())
    assert sent(sale()) == first
    others = [sent(sale(number="FT-2")), sent(sale(lines=[line(price="33.334")])), sent(sale(attachments=[PDF])),
              sent(sale(attachments=[replace(PDF, content=b"%PDF-1.4 altro")])),
              sent(sale(), extra={"attempt": 2}), sent(sale(), username="altro-utente")]
    assert len({first[0], *(one[0] for one in others)}) == len({first[1], *(one[1] for one in others)}) == 7


def test_what_cannot_be_written_never_leaves():
    wire = ScriptedWire()
    with pytest.raises(ValidationError, match="Nessun campo dice: arrotondamento"):
        run(basware(wire).transmit(*sale(rounding=Decimal("0.01"), attachments=[PDF])))
    file, invoice = sale()
    invoice.lines = []
    with pytest.raises(ValidationError):
        run(basware(wire).transmit(file, invoice))
    assert wire.seen == []


# ── gli errori ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("status, code, kind", [
    (400, "Error.004.0002", DocumentRejected), (400, "Error.004.0013", DocumentRejected),
    (400, "Error.004.0014", DocumentRejected), (409, "Error.003.0020", DocumentRejected),
    # Lo stato HTTP di un codice non è pubblicato: vale il codice.
    (404, "Error.001.0001", DocumentRejected), (403, "Error.002.0004", DocumentRejected),
    (403, "Error.001.0012", ProviderError), (401, "", CredentialsRejected), (403, "", CredentialsRejected),
    (429, "", RateLimited), (404, "", ProviderError),
    # Un guasto della rete non dice niente della fattura.
    (500, "Error.001.0006", OutcomeUnknown), (503, "Error.001.0010", ProviderUnreachable), (502, "", OutcomeUnknown)])
def test_an_error_says_what_happened(status, code, kind):
    wire = ScriptedWire(failed(status, code))
    with pytest.raises(ProviderError) as error:
        run(basware(wire).transmit(*sale()))
    assert type(error.value) is kind
    assert error.value.code == (code or None) and len(wire.seen) == 1, "un invio non si ripete da solo"
    assert error.value.raw["request_id"] == wire.seen[0].headers["x-bw-request-id"]
    if code:
        assert f"{code}: Business document rejected" in str(error.value)


def test_a_service_to_be_enabled_is_not_a_wrong_password():
    wire = ScriptedWire(failed(403, "Error.001.0012", "Service is not enabled"))
    with pytest.raises(ProviderError, match="Basware deve abilitare su questo conto") as error:
        run(basware(wire).transmit(*sale()))
    assert not isinstance(error.value, CredentialsRejected)


def test_an_answer_that_is_not_theirs_is_not_a_yes():
    wire = ScriptedWire(httpx.Response(200, text="<html>Accesso alla rete</html>"))
    with pytest.raises(OutcomeUnknown) as error:
        run(basware(wire).transmit(*sale()))
    assert BUM_ID.fullmatch(error.value.raw["bum_id"])


@pytest.mark.parametrize("status, code", [
    (415, ""), (413, "Error.004.0012"), (400, "Error.004.0005"), (403, "Error.002.0004"), (404, "Error.003.0020")])
def test_a_file_the_network_does_not_take_stops_the_invoice(status, code):
    wire = ScriptedWire(ok({"fileId": FILE_ID}), failed(status, code))
    with pytest.raises(DocumentRejected, match="la rete non prende l'allegato 2") as error:
        run(basware(wire).transmit(*sale(attachments=[PDF, replace(PDF, filename="b.pdf")])))
    assert wire.calls == ["POST /v2/files"] * 2 and error.value.code == (code or None)


@pytest.mark.parametrize("reply, kind", [
    (ok({"version": "1.0"}), ProviderError), (httpx.Response(200, text="<html/>"), ProviderError),
    (failed(401), CredentialsRejected), (failed(500, "Error.001.0006"), ProviderError),
    (lost(), ProviderError), (lost(httpx.ConnectError), ProviderUnreachable)])
def test_until_the_files_are_up_no_invoice_has_left(reply, kind):
    """Un allegato perso non è una fattura persa: si riprova, e niente si raddoppia."""
    wire = ScriptedWire(reply)
    with pytest.raises(kind) as error:
        run(basware(wire).transmit(*sale(attachments=[PDF])))
    assert not isinstance(error.value, (OutcomeUnknown, DocumentRejected)) and wire.calls == ["POST /v2/files"]


def test_the_credentials_never_come_back():
    """Una risposta può ripetere la richiesta."""
    def echo(request: httpx.Request) -> httpx.Response:
        return failed(400, "Error.004.0002", f"bad header {request.headers['authorization']}")
    with pytest.raises(DocumentRejected, match="bad header") as error:
        run(basware(ScriptedWire(echo)).transmit(*sale()))
    assert b64encode(b"utente-di-sistema:parola").decode() not in f"{error.value} {error.value.raw}"


# ── una risposta persa, un documento ripetuto ──────────────────────────────


@pytest.mark.parametrize("reply", [lost(), lost(httpx.RemoteProtocolError), failed(500, "Error.001.0006")])
def test_a_lost_invoice_is_asked_by_its_identifier(reply):
    wire = ScriptedWire(reply, ok({"documentType": "Invoice", "data": {"issueDate": "2026-12-20"}}))
    transport, document = basware(wire), sale()
    with pytest.raises(OutcomeUnknown) as error:
        run(transport.transmit(*document))
    bum_id = error.value.raw["bum_id"]
    # Anche chi ha perso l'errore ritrova il documento: l'identificativo viene dalla fattura.
    for raw in (error.value.raw, None):
        wire.replies = [ok({"documentType": "Invoice", "data": {"issueDate": "2026-12-20"}})]
        found = run(transport.recover(*document, raw=raw))
        assert found.state == "received" and found.result.provider_id == bum_id
        assert wire.calls[-1] == f"GET /v3/invoices/{bum_id}"
    assert found.result.status == "submitted" and found.result.raw == {"bum_id": bum_id}


@pytest.mark.parametrize("reply", [failed(404, "Error.003.0001"), failed(400, "Error.003.0001"), httpx.Response(404)])
def test_an_invoice_that_is_not_there_can_be_sent_again(reply):
    wire = ScriptedWire(reply, CREATED)
    transport, document = basware(wire), sale()
    found = run(transport.recover(*document))
    assert (found.state, found.safe_to_resend) == ("unknown", True)
    result = run(transport.transmit(*document))
    assert [call.rpartition("/")[2] for call in wire.calls] == [result.provider_id] * 2


@pytest.mark.parametrize("reply", [httpx.Response(200, text="<html/>"), ok({"data": 1}), failed(500, "Error.001.0006")])
def test_a_search_that_did_not_work_is_not_a_no(reply):
    """Preso per «non c'è», farebbe credere mai arrivata una fattura che la rete ha."""
    with pytest.raises(ProviderError):
        run(basware(ScriptedWire(routes={"GET": reply})).recover(*sale()))


@pytest.mark.parametrize("words", [(), ("ReceivedForProcessing",), ("Delivered",), ("Undelivered", "DocumentAccepted")])
def test_a_document_the_network_has_already_is_not_sent_twice(words):
    wire = ScriptedWire(failed(409, "Error.003.0038"))
    transport, document = basware(wire), sale()
    bum_id = str(transport._identity(document[0], *transport._drafted(*document))[0])
    wire.routes["GET /v2/notifications"] = queue(*words, bum_id=bum_id)
    result = run(transport.transmit(*document))
    assert (result.status, result.provider_id) == ("submitted", bum_id)
    assert "aveva già questa stessa fattura" in result.message and "extra['attempt']" in result.message
    assert result.transmitted == wire.seen[0].content


@pytest.mark.parametrize("word", ["Undelivered", "InvalidContent", "DocumentRejected"])
def test_a_document_that_failed_is_not_taken_for_a_good_one(word):
    wire = ScriptedWire(failed(409, "Error.003.0038"))
    transport, document = basware(wire), sale()
    bum_id = str(transport._identity(document[0], *transport._drafted(*document))[0])
    wire.routes["GET /v2/notifications"] = queue("ReceivedForProcessing", word, bum_id=bum_id)
    with pytest.raises(DocumentRejected, match=rf"con esito {word} \(It is {word}\).*extra\['attempt'\]"):
        run(transport.transmit(*document))


def test_a_queue_that_cannot_be_read_does_not_undo_the_document():
    wire = ScriptedWire(failed(409, "Error.003.0038"), routes={
        "GET /v2/notifications": failed(403, "Error.001.0012")})
    assert run(basware(wire).transmit(*sale())).status == "submitted"


# ── ambienti e credenziali ─────────────────────────────────────────────────


def test_the_access_is_asked_without_changing_anything():
    wire = ScriptedWire(ok({"hasMoreItems": False, "notifications": []}))
    assert run(basware(wire).check()).access == "accepted"
    assert (wire.seen[0].method, str(wire.seen[0].url)) == ("GET", f"{API}/v2/notifications?page=1&pageSize=1")
    refused = run(basware(ScriptedWire(failed(401))).check())
    assert refused.access == "refused" and not refused.ready
    disabled = run(basware(ScriptedWire(failed(403, "Error.001.0012"))).check())
    assert disabled.access != "refused" and "abilitare" in str(disabled.access_error)


@pytest.mark.parametrize("missing", ["username", "password"])
def test_the_user_and_the_password_are_needed(missing):
    with pytest.raises(ProviderConfigError, match=missing):
        basware(ScriptedWire(), **{missing: ""})


@pytest.mark.parametrize("extra, said", [
    ({"processing_preference": {"sendTo": {"id": "x"}}}, "Il destinatario viene dal cliente"),
    ({"same_order_lines": "si"}, "same_order_lines")])
def test_a_wrong_option_is_said_when_the_transport_is_built(extra, said):
    with pytest.raises(ProviderConfigError, match=said):
        basware(ScriptedWire(), extra=extra)


def test_the_options_reach_the_document():
    wire = ScriptedWire(CREATED)
    run(basware(wire, extra={"processing_preference": {"printingPreference": "NoPrinting"}}).transmit(*sale()))
    assert wire.body()["processingPreference"]["printingPreference"] == "NoPrinting"


# ── la forma della 0.12 ────────────────────────────────────────────────────


def _former(wire: Any, **config: Any) -> Any:
    return get_transport("hub", TransportConfig(name="basware", wire=wire, **{"sandbox": False, **config}))


@pytest.mark.parametrize("sandbox, base", [(False, API), (True, TEST)])
def test_the_form_of_0_12_uses_the_same_adapter(sandbox, base):
    wire = ScriptedWire(CREATED)
    transport = _former(wire, sandbox=sandbox, username="utente", password="parola")
    assert isinstance(transport, BaswareTransport)
    result = run(transport.transmit(*sale()))
    assert str(wire.seen[0].url) == f"{base}/v3/invoices/{result.provider_id}"


@pytest.mark.parametrize("config, said", [
    ({"api_key": "chiave"}, "'username' e 'password'"),
    ({"username": "utente", "password": "parola", "extra": {"same_order_lines": "si"}}, "same_order_lines")])
def test_in_the_form_of_0_12_the_mistake_comes_out_later(config, said):
    wire = ScriptedWire()
    transport = _former(wire, **config)
    for call in (transport.transmit(*sale()), transport.fetch_status("x"), transport.pending_notices()):
        with pytest.raises(ProviderError, match=said):
            run(call)
    with pytest.raises(ProviderError, match=said):
        transport.preview(*sale())
    assert wire.seen == []


def test_an_address_of_the_caller_is_still_a_gateway():
    """Nella 0.12 riceveva la fattura com'è, in ``POST /invoices``."""
    wire = ScriptedWire(ok({"id": "77"}))
    file, invoice = sale()
    transport = _former(wire, base_url="https://gateway.example", api_key="chiave")
    assert run(transport.transmit(file, invoice)).provider_id == "77"
    assert str(wire.seen[0].url) == "https://gateway.example/invoices"
    assert "x-bw-request-id" not in wire.seen[0].headers

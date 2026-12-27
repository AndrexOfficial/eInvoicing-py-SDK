"""Openapi riceve: l'elenco, il file, il callback, le notifiche di SdI come file.

Richieste e risposte sono quelle di https://console.openapi.com/oas/en/sdi.openapi.json (1.2.3),
letta il 2026-12-26. L'invio e lo stato sono in ``tests/test_presets_italy.py``. In fondo,
l'adattatore di fronte al servizio simulato.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest

from einvoice.errors import CredentialsRejected, NotSupported, ProviderError, ProviderUnreachable
from einvoice.mock import MockClock
from einvoice.mock.sdi import build_receipt
from einvoice.signer import sign_cades
from einvoice.simulator import simulated_wire
from einvoice.simulator.model import SimRequest
from einvoice.simulator.server import SimulatorServer
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.adapters.openapi_it import OpenapiTransport
from einvoice.transport.generic_hub import GenericHubTransport
from test_signer import PASSPHRASE, _make_p12
from wire_tools import ScriptedWire, lost, ok, sale

KEY = "openapi_it"
LIVE = "https://sdi.openapi.it"
XML = sale()[0].content
UUID = "79d838b3-1fa1-11ed-bfb9-02a01b973a9f"
INVOICE = "cb1e9d7b-a7f5-49f4-8abb-123b467891fd"


def _entry(uuid: str = UUID, **changed: Any) -> dict[str, Any]:
    """``Invoice-read``, coi campi che ha una fattura ricevuta."""
    return {"created_at": "2026-12-20T22:50:10+00:00", "uuid": uuid, "type": 1, "payload": "",
            "sender": {"business_vat_number_country": "IT", "business_vat_number_code": "01234567897",
                       "business_fiscal_code": "01234567897", "business_name": "Trattoria da Mario"},
            "recipient": {"business_vat_number_country": "IT", "business_vat_number_code": "09876543217"},
            "notifications": [], "sdi_file_name": "IT01234567897_00007.xml", "sdi_file_id": "7712345678",
            "signed": False, "downloaded": True, "downloaded_at": "2026-12-20T22:50:12+00:00", "to_pa": False, **changed}


def _page(*entries: dict[str, Any], more: bool = False) -> httpx.Response:
    return ok({"data": list(entries), "page": 1, "itemsPerPage": 30, "hasMore": more, "success": True, "message": "",
               "error": None})


def _file(content: bytes = XML, **headers: str) -> httpx.Response:
    return httpx.Response(200, content=content, headers={k.replace("_", "-"): v for k, v in headers.items()})


def _openapi(*replies: Any, environment: str = "production", **given: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(*replies)
    return transport_for_provider(KEY, environment=environment, api_key="gettone", wire=wire, **given), wire


def _run(work: Any) -> Any:
    return asyncio.run(work)


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


def _query(request: httpx.Request) -> dict[str, str]:
    return dict(parse_qsl(request.url.query.decode(), keep_blank_values=True))


def _address(request: httpx.Request) -> tuple[str, str]:
    return request.method, str(request.url).partition("?")[0]


# ── l'elenco (GET /invoices) ───────────────────────────────────────────────


@pytest.mark.parametrize(("environment", "base"), [("production", LIVE), ("sandbox", "https://test.sdi.openapi.it")])
def test_the_list_is_asked_as_the_page_says(environment, base):
    """«If 1, invoices where the user is the recipient are returned»; «Defaults to 10, maximum 30»."""
    openapi, wire = _openapi(_page(_entry()), environment=environment)
    page = _run(openapi.list_received(since=datetime(2026, 12, 20, 9, 30, tzinfo=UTC)))
    [asked] = wire.seen
    assert type(openapi) is OpenapiTransport and _address(asked) == ("GET", f"{base}/invoices")
    assert asked.headers["authorization"] == "Bearer gettone" and asked.content == b""
    assert _query(asked) == {"type": "1", "page": "1", "itemsPerPage": "30", "createdAt[after]": "2026-12-20T09:30:00Z"}
    [found] = page.documents
    assert (found.provider_id, found.sender, found.sdi_id, found.filename, found.received_at) == (
        UUID, "01234567897", "7712345678", "IT01234567897_00007.xml", datetime(2026, 12, 20, 22, 50, 10, tzinfo=UTC))
    assert page.next is None and page.environment == environment and found.content is None


def test_who_has_only_a_fiscal_code_is_named_by_it():
    person = {"business_vat_number_country": None, "business_vat_number_code": None,
              "business_fiscal_code": "RSSMRA80A01H501U"}
    openapi, _ = _openapi(_page(_entry(sender=person), _entry("b", sender=None)))
    assert [found.sender for found in _run(openapi.list_received())] == ["RSSMRA80A01H501U", None]


def test_the_pages_end_when_the_answer_says_so():
    """Una pagina corta può avere un seguito, e una piena no: lo dice ``hasMore``."""
    openapi, wire = _openapi(_page(_entry("a"), more=True), _page(more=True), _page(*(_entry(str(n)) for n in range(30))))
    first = _run(openapi.list_received())
    second = _run(openapi.list_received(after=first.next))
    assert (first.next, second.next, len(second)) == ("2", "3", 0)
    assert _run(openapi.list_received(after=second.next)).next is None
    assert [_query(request)["page"] for request in wire.seen] == ["1", "2", "3"]


@pytest.mark.parametrize(("company", "asked"), [
    ("IT09876543217", "09876543217"), ("09876543217, rssmra80a01h501u", "09876543217,RSSMRA80A01H501U")])
def test_the_companies_of_the_account_are_named_as_the_page_says(company, asked):
    """«You can specify more values at once comma separated.» Chi ha partita IVA e codice fiscale
    diversi dà tutti e due: una fattura può portarne uno solo."""
    openapi, wire = _openapi(_page(), company_id=company)
    _run(openapi.list_received())
    assert _query(wire.seen[0]) == {"type": "1", "page": "1", "itemsPerPage": "30", "recipient": asked}
    assert b"%2C" in wire.seen[0].url.query or "," not in asked


def test_a_company_that_cannot_be_one_is_said_before_calling():
    openapi, wire = _openapi(company_id="azienda-7")
    with pytest.raises(ProviderError, match="company_id") as failed:
        _run(openapi.list_received())
    assert not wire.seen and "azienda-7" not in str(failed.value)


def test_what_went_through_the_callback_counts_as_downloaded():
    """«downloaded — The invoice was downloaded (automatically when received by webhook …)»: non dice
    che qualcuno l'ha conservata, quindi non è una conferma."""
    openapi, wire = _openapi(_page(_entry(downloaded=True), _entry("b", downloaded=False)))
    assert [found.confirmed for found in _run(openapi.list_received())] == [None, None]
    assert "downloaded" not in _query(wire.seen[0]) and "confirm" not in openapi.operations
    with pytest.raises(NotSupported):
        _run(_all(openapi.received(confirm=True)))


@pytest.mark.parametrize(("reply", "error"), [
    (ok({"success": False, "message": "Invalid value for type. It must be 0 or 1.", "error": 520, "data": None}, 400),
     ProviderError),
    (ok({"success": False, "message": "Insufficient credit", "error": 390, "data": None}), ProviderError),
    (ok({"success": False, "message": "Unauthorized", "error": 1, "data": None}, 401), CredentialsRejected),
    (lost(), ProviderUnreachable)])
def test_an_answer_without_a_list_does_not_mean_nothing_arrived(reply, error):
    with pytest.raises(error):
        _run(_openapi(reply, reply, reply)[0].list_received())


# ── il file (GET /invoices_download/{uuid}) ────────────────────────────────


def test_the_file_is_asked_as_it_arrived():
    """«application/octet-stream, get the raw file (P7M or XML format)»: l'XML di una firmata sarebbe
    un altro file. Il nome è quello di SdI, che sta nell'elenco."""
    signed = sign_cades(XML, _make_p12()[0], PASSPHRASE)
    openapi, wire = _openapi(_page(_entry(sdi_file_name="IT01234567897_00007.xml.p7m")), _file(signed))
    [found] = _run(_all(openapi.received()))
    assert _address(wire.seen[1]) == ("GET", f"{LIVE}/invoices_download/{UUID}")
    assert wire.seen[1].headers["accept"] == "application/octet-stream"
    assert found.content == signed and found.xml == XML and found.filename == "IT01234567897_00007.xml.p7m"
    assert found.received_at == datetime(2026, 12, 20, 22, 50, 10, tzinfo=UTC) and found.sdi_id == "7712345678"


def test_a_file_asked_alone_has_the_name_it_comes_with():
    openapi, _ = _openapi(_file(Content_Disposition='attachment; filename="IT01234567897_00007.xml"'), _file())
    assert _run(openapi.fetch_received(UUID)).filename == "IT01234567897_00007.xml"
    assert _run(openapi.fetch_received(UUID)).filename == f"{UUID}.xml"


def test_a_file_that_does_not_come_does_not_hide_the_others():
    wrong = ok({"success": False, "message": "An error occurred", "error": 231, "data": None}, 404)
    openapi, _ = _openapi(_page(_entry("a"), _entry("b"), _entry("c")), wrong,
                          ok({"success": False, "message": "An error occurred", "error": 1}), _file())
    first, second, third = _run(_all(openapi.received()))
    assert first.problem and second.problem and first.content is None and second.content is None
    assert third.content == XML and first.filename == "IT01234567897_00007.xml"


# ── il callback supplier-invoice ───────────────────────────────────────────


def _callback(**changed: Any) -> dict[str, Any]:
    """L'esempio di ``POST /simulate/{type}``, coi campi che si leggono."""
    seller = {"dati_anagrafici": {"id_fiscale_iva": {"id_paese": "IT", "id_codice": "12345678901"},
                                  "codice_fiscale": None, "anagrafica": {"denominazione": "Vendor Srl"}}}
    return {"event": "supplier-invoice", "data": {"invoice": {
        "uuid": "53785c3f-1a84-45ec-85b3-b1b670eda748", "created_at": "2024-02-02T11:47:44+00:00",
        "filename": "IT123456789_12345.xml", "file_id": "622",
        "payload": {"fattura_elettronica_header": {"cedente_prestatore": seller}, "fattura_elettronica_body": [
            {"dati_generali": {"dati_generali_documento": {"tipo_documento": "TD01", "divisa": "EUR",
                                                           "data": "2023-12-01", "numero": "INV123"}}}]}, **changed}}}


def test_the_callback_says_which_invoice_and_when():
    openapi, wire = _openapi(environment="sandbox")
    found = openapi.parse_received(_callback())
    assert (found.provider_id, found.filename, found.sdi_id, found.sender, found.number, found.issued_on) == (
        "53785c3f-1a84-45ec-85b3-b1b670eda748", "IT123456789_12345.xml", "622", "12345678901", "INV123",
        date(2023, 12, 1))
    assert found.received_at == datetime(2024, 2, 2, 11, 47, 44, tzinfo=UTC) and found.environment == "sandbox"
    assert found.content is None and not wire.seen


def test_the_callback_of_something_else_is_not_an_invoice():
    openapi, _ = _openapi()
    bare = openapi.parse_received(_callback(payload=None, filename=None, created_at=None))
    assert bare.provider_id.startswith("53785c3f") and bare.number is None and bare.received_at is None
    assert openapi.parse_received(_callback(uuid=None)) is None
    for event in ("customer-invoice", "customer-notification", "invoice-status-quarantena"):
        assert openapi.parse_received({**_callback(), "event": event}) is None


# ── le notifiche di SdI (GET /invoices_notifications/{uuid}) ───────────────


def _receipt(kind: str, flow: str = "b2b", **told: Any) -> bytes:
    return build_receipt(kind, flow=flow, sdi_id="7712345678", invoice_filename="IT01234567897_00007.xml", content=XML,
                         received_at=datetime(2026, 12, 20, 9, 0, tzinfo=UTC), **told).content


def _notice(kind: str, at: str = "2026-12-20T10:13:57+00:00") -> dict[str, Any]:
    return {"@type": "Notification", "uuid": f"257af4c1-{kind}", "invoice_uuid": INVOICE, "created_at": at,
            "type": kind, "message": {"identificativo_sdi": "7712345678"}, "downloaded": True,
            "file_name": f"20261220_101357_294530_{kind}.xml"}


def _notices(*told: dict[str, Any]) -> httpx.Response:
    return ok({"data": list(told), "success": True, "message": "", "error": None})


def test_the_receipt_is_the_original_with_its_name_and_date():
    """«You can have the notification message in JSON format or the original XML by sending the Accept
    HTTP header»: il JSON dice che c'è, l'XML è quello da conservare."""
    openapi, wire = _openapi(_notices(_notice("RC")), _file(_receipt("RC")))
    [proof] = _run(openapi.fetch_evidence(INVOICE))
    assert [_address(request) for request in wire.seen] == [("GET", f"{LIVE}/invoices_notifications/{INVOICE}")] * 2
    assert [request.headers["accept"] for request in wire.seen] == ["application/json", "application/xml"]
    assert (proof.kind, proof.content, proof.filename) == ("receipt", _receipt("RC"), "20261220_101357_294530_RC.xml")
    assert proof.at == datetime(2026, 12, 20, 10, 13, 57, tzinfo=UTC) and proof.sdi_receipt().kind == "RC"
    assert proof.provider_id == INVOICE and [one["type"] for one in proof.raw["notifications"]] == ["RC"]


def test_before_sdi_speaks_nothing_else_is_asked():
    openapi, wire = _openapi(_notices())
    assert _run(openapi.fetch_evidence(INVOICE)) == [] and len(wire.seen) == 1


def test_of_a_public_office_the_file_is_told_by_its_content():
    """Consegnata il 20, accettata il 28: il file che torna è uno, e la data è la sua."""
    later = _notice("NE", "2026-12-28T08:00:00+00:00")
    openapi, _ = _openapi(_notices(_notice("RC"), later), _file(_receipt("NE", "pa")),
                          _notices(_notice("RC"), later), _file(b"<collection><item/></collection>"))
    [proof] = _run(openapi.fetch_evidence(INVOICE))
    assert proof.at == datetime(2026, 12, 28, 8, 0, tzinfo=UTC) and proof.filename.endswith("_NE.xml")
    [other] = _run(openapi.fetch_evidence(INVOICE))
    assert other.at is None and other.filename == f"{INVOICE}.xml", "un altro file non prende il nome di una ricevuta"
    assert [one["type"] for one in other.raw["notifications"]] == ["RC", "NE"]


@pytest.mark.parametrize(("replies", "error"), [
    ([ok({"success": False, "message": "An error occurred: Invalid identifier value or configuration.", "error": 230,
          "data": None}, 404)], ProviderError),
    ([ok({"success": False, "message": "Unauthorized", "error": 1, "data": None}, 401)], CredentialsRejected),
    ([ok({"success": False, "message": "Boh", "error": 1, "data": None})], ProviderError),
    ([_notices(_notice("RC")), *[lost()] * 3], ProviderUnreachable), ([lost()] * 3, ProviderUnreachable)])
def test_a_refusal_is_not_an_invoice_without_receipts(replies, error):
    with pytest.raises(error):
        _run(_openapi(*replies)[0].fetch_evidence(INVOICE))


# ── chi scrive come nella 0.12, chi porta la sua forma ─────────────────────


def _old(*replies: Any, base_url: str | None = None, **extra: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(*replies)
    return get_transport("hub", TransportConfig(KEY, api_key="gettone", base_url=base_url, sandbox=False, extra=extra,
                                                wire=wire)), wire


def test_the_older_form_receives_too():
    transport, wire = _old(_page(_entry()))
    assert type(transport) is OpenapiTransport and len(_run(transport.list_received())) == 1
    assert wire.calls == ["GET /invoices"]
    assert type(_old(base_url="https://gw.example")[0]) is GenericHubTransport


def test_a_shape_of_ones_own_is_left_alone():
    transport, wire = _old(_file(_receipt("RC")), evidence={"path": "/prove/{id}"})
    [proof] = _run(transport.fetch_evidence("7"))
    assert wire.calls == ["GET /prove/7"] and proof.content == _receipt("RC")


# ── di fronte al servizio simulato ─────────────────────────────────────────

MONDAY = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
MINE = "09876543217"


def _simulated(company_id: str = "", clock: MockClock | None = None) -> tuple[Any, Any]:
    wire = simulated_wire(KEY, clock=clock or MockClock(MONDAY), company_id=company_id)
    return transport_for_provider(KEY, environment="simulator", wire=wire, company_id=company_id), wire


def test_the_whole_reading_in_the_simulator():
    openapi, wire = _simulated()
    found = _run(_all(openapi.received(since=date(2026, 12, 16))))
    assert [document.provider_id for document in found] == [
        "SIM-IN-20261216", "SIM-IN-20261217", "SIM-IN-20261218", "SIM-IN-20261221"]
    assert all(document.invoices() and document.filename.startswith("IT") for document in found)
    told = openapi.parse_received(wire.arrival_webhooks()[-1].payload)
    assert (told.number, told.received_at) == (found[-1].invoices()[0].number, found[-1].received_at)
    assert _run(openapi.fetch_received(told.provider_id)).content == found[-1].content


def test_the_simulator_keeps_the_companies_apart():
    openapi, wire = _simulated(MINE)
    wire.arrive(sale("ALTRUI/1", on=date(2026, 12, 21))[0].content.replace(b"09876543217", b"11111111115"))
    assert len(_run(_all(openapi.received()))) == 6
    assert len(_run(_all(transport_for_provider(KEY, environment="simulator", wire=wire).received()))) == 7


def test_the_receipts_in_the_simulator():
    clock = MockClock(MONDAY)
    openapi, _ = _simulated(clock=clock)
    sent = _run(openapi.transmit(*sale(on=date(2026, 12, 21))))
    clock.advance(days=20)
    [proof] = _run(openapi.fetch_evidence(sent.provider_id))
    assert proof.sdi_receipt().kind == proof.raw["notifications"][-1]["type"] and proof.at is not None
    with pytest.raises(ProviderError):
        _run(openapi.fetch_evidence("sconosciuta"))


@pytest.mark.parametrize(("path", "accept", "status", "code"), [
    ("/invoices?type=1&itemsPerPage=31", "*/*", 400, 520), ("/invoices?type=1&createdAt[after]=ieri", "*/*", 400, 520),
    ("/invoices_download/niente", "application/octet-stream", 404, 231),
    ("/invoices_download/SIM-IN-20261221", "application/json", 454, 300),
    ("/invoices_notifications/niente", "application/json", 404, 230)])
def test_the_simulator_refuses_with_their_numbers(path, accept, status, code):
    _, wire = _simulated()
    answer = wire.provider.handle(SimRequest.build("GET", f"https://sdi.openapi.it.simulator.invalid{path}", {
        "Authorization": "Bearer gettone", "Accept": accept}))
    assert (answer.status, answer.json()["error"], answer.json()["success"]) == (status, code, False)


def test_the_local_server_answers_the_same_way():
    with SimulatorServer(KEY) as server:
        openapi = transport_for_provider(KEY, environment="simulator", sandbox_base_url=server.url)
        found = _run(_all(openapi.received()))
    assert found and all(document.content for document in found)

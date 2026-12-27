"""Fatture in Cloud riceve: le fatture da registrare, quelle registrate, i loro file.

Richieste e risposte sono quelle della specifica pubblica
(https://github.com/fattureincloud/openapi-fattureincloud, 2.1.8) e delle pagine della
documentazione citate accanto, lette il 2026-12-26. In fondo, lo stesso adattatore di fronte a
Fatture in Cloud simulata.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from einvoice.enums import DocumentType
from einvoice.errors import (
    CredentialsRejected,
    NotSupported,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
)
from einvoice.mock import MockClock
from einvoice.signer import sign_cades
from einvoice.simulator import simulated_wire
from einvoice.simulator.model import SimRequest
from einvoice.simulator.server import SimulatorServer
from einvoice.transport import PROVIDER_PRESETS, TransportConfig, _http, get_transport, transport_for_provider
from einvoice.transport.fattureincloud import FattureInCloudTransport
from test_signer import PASSPHRASE, _make_p12
from wire_tools import ScriptedWire, lost, ok, sale

LIVE = "https://api-v2.fattureincloud.it"
RECEIVED = f"{LIVE}/c/2/received_documents"
XML = sale()[0].content
#: L'indirizzo di un file: la specifica dà solo un nome d'esempio, la guida dice che scade.
LINK = "https://files.example/9f2c/IT01234567897_00001.xml?expires=1798300800&signature=a%2Bb%3D"
WINTER = timezone(timedelta(hours=1))


def _registered(**changed: Any) -> dict[str, Any]:
    """La prima voce di ``ListReceivedDocumentsResponse``, per una fattura elettronica."""
    return {
        "id": 12345, "type": "expense", "description": "Soggiorno di lavoro", "amortization": 1, "rc_center": "",
        "invoice_number": "2026/0007", "is_marked": False, "is_detailed": False, "e_invoice": True,
        "created_at": "2026-12-20 14:02:02", "updated_at": "2026-12-20 14:02:02",
        "entity": {"id": 111, "name": "Hotel Rubino Palace"}, "date": "2026-11-28", "next_due_date": "2026-12-15",
        "currency": {"id": "EUR", "exchange_rate": "1.00000", "symbol": "€"}, "amount_net": 592, "amount_vat": 0,
        "amount_gross": 592, "amount_withholding_tax": 0, "amount_other_withholding_tax": 0, "tax_deductibility": 50,
        "vat_deductibility": 100, "items_list": None, "payments_list": [], "attachment_url": LINK,
        "attachment_preview_url": None, "extra_data": None, "ei_reception_date": "2026-11-30 23:50:00",
        "is_from_pending_expenses": True, **changed}


def _pending(**changed: Any) -> dict[str, Any]:
    """``PendingReceivedDocument.yaml``, coi valori dell'esempio di ``GetPendingReceivedDocumentResponse``."""
    return {
        "id": 777, "type": "agyo", "document_type": "expense", "subject": None, "filename": "fatturaHotel.xml",
        "date": "2026-11-28", "emssion_date": "2026-11-28", "supplier_name": "Hotel Rubino Palace",
        "amount_net": 592, "amount_vat": 0, "amount_gross": 592, "e_invoice": False, "import_error": None,
        "created_at": "2026-11-30 23:50:00", "updated_at": "2026-11-30 23:50:00", "attachment_url": LINK, **changed}


def _page(*rows: dict[str, Any], page: int = 1, last: int = 1) -> dict[str, Any]:
    """``Pagination.yaml``, come nell'esempio."""
    return {"current_page": page, "data": list(rows), "first_page_url": "page=1", "from": 1, "last_page": last,
            "last_page_url": f"page={last}", "next_page_url": f"page={page + 1}" if page < last else None,
            "path": "received_documents", "per_page": 50, "prev_page_url": None, "to": 50, "total": 123}


def _file(content: bytes = XML, **headers: str) -> httpx.Response:
    return httpx.Response(200, content=content, headers={k.replace("_", "-"): v for k, v in headers.items()})


def _fic(*replies: Any, environment: str = "production", **extra: Any) -> tuple[FattureInCloudTransport, ScriptedWire]:
    wire = ScriptedWire(*replies)
    options = {"confirm_test_credentials": True} if environment == "sandbox" else {}
    return transport_for_provider("fattureincloud", environment=environment, api_key="gettone-segreto", company_id="2",
                                  wire=wire, extra={**extra, **options}), wire


def _run(work: Any) -> Any:
    return asyncio.run(work)


def _query(request: httpx.Request) -> dict[str, str]:
    return dict(parse_qsl(request.url.query.decode(), keep_blank_values=True))


def _address(request: httpx.Request) -> tuple[str, str]:
    return request.method, str(request.url).partition("?")[0]


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


# ── l'elenco (listReceivedDocuments, listPendingReceivedDocuments) ─────────


def test_the_registered_ones_are_asked_as_the_page_says():
    by_hand = _registered(id=12346, e_invoice=False, description="Assicurazione RCA")
    fic, wire = _fic(ok(_page(_registered(), by_hand)), received_sections=["expense"])
    page = _run(fic.list_received(since=datetime(2026, 12, 20, 9, 30, tzinfo=UTC)))
    [asked] = wire.seen
    assert _address(asked) == ("GET", RECEIVED) and asked.content == b""
    assert asked.headers["authorization"] == "Bearer gettone-segreto" and asked.headers["accept"] == "application/json"
    assert _query(asked) == {"type": "expense", "page": "1", "per_page": "100", "sort": "id", "fieldset": "fic_view",
                             "q": "created_at >= '2026-12-20 09:30:00'"}
    [found] = page.documents
    assert (found.provider_id, found.sender, found.number, found.issued_on) == (
        "12345", "Hotel Rubino Palace", "2026/0007", date(2026, 11, 28)), "una spesa scritta a mano non è una fattura"
    assert page.next is None and page.environment == "production" and found.content is None


def test_the_day_of_reception_is_the_one_of_sdi():
    """Registrata il 20 dicembre, ricevuta il 30 novembre: l'IVA si detrae da allora."""
    fic, _ = _fic(ok(_page(_registered())), received_sections="expense")
    [found] = _run(fic.list_received(since=date(2026, 12, 20)))
    assert found.received_at == datetime(2026, 11, 30, 23, 50, tzinfo=WINTER)
    fic, _ = _fic(ok(_page(_registered(ei_reception_date=None))), received_sections="expense")
    assert _run(fic.list_received()).documents[0].received_at is None, "la data di registrazione è un'altra cosa"


def test_the_pending_ones_have_no_documented_filter():
    """https://developers.fattureincloud.it/docs/guides/pending-documents/. L'esempio della
    specifica ha ``e_invoice`` falso anche su una di tipo ``agyo``: non decide."""
    old = _pending(id=776, created_at="2026-11-10 08:00:00")
    fic, wire = _fic(ok(_page(old, _pending(), _pending(id=778, created_at=None))), received_sections=["pending/agyo"])
    page = _run(fic.list_received(since=date(2026, 12, 1), limit=20))
    assert _address(wire.seen[0]) == ("GET", f"{RECEIVED}/pending")
    assert _query(wire.seen[0]) == {"type": "agyo", "page": "1", "per_page": "20", "fieldset": "detailed"}
    assert [document.provider_id for document in page] == ["pending/777", "pending/778"]
    found = page.documents[0]
    assert (found.sender, found.filename, found.issued_on, found.received_at) == (
        "Hotel Rubino Palace", "fatturaHotel.xml", date(2026, 11, 28), datetime(2026, 11, 30, 23, 50, tzinfo=WINTER))


def test_an_hour_that_could_be_in_utc_is_not_left_out():
    """Il fuso di ``created_at`` non è scritto. Le 9:30 lette come ora italiana sono prima delle 9 UTC,
    lette in UTC sono dopo: nel dubbio la fattura c'è."""
    doubtful, earlier = _pending(id=1, created_at="2026-12-01 09:30:00"), _pending(id=2, created_at="2026-12-01 07:30:00")
    fic, _wire = _fic(ok(_page(doubtful, earlier)), received_sections=["pending/agyo"])
    page = _run(fic.list_received(since=datetime(2026, 12, 1, 9, 0, tzinfo=UTC)))
    assert [document.provider_id for document in page.documents] == ["pending/1"]


def test_the_sections_follow_one_another():
    fic, wire = _fic(ok(_page(_pending())), ok(_page(_registered(), last=2)), ok(_page(page=2, last=2)),
                     ok(_page(_registered(id=9, type="passive_credit_note"))))
    page, seen = _run(fic.list_received(since=date(2026, 12, 1), limit=30)), []
    seen += [document.provider_id for document in page]
    while page.next:
        page = _run(fic.list_received(after=page.next, since=date(2020, 1, 1), limit=7))
        seen += [document.provider_id for document in page]
    assert seen == ["pending/777", "12345", "9"], "le due sezioni, e una pagina vuota non ferma niente"
    asked = [(_address(request)[1].removeprefix(RECEIVED), _query(request)) for request in wire.seen]
    assert [(path, query["type"], query["page"]) for path, query in asked] == [
        ("/pending", "agyo", "1"), ("", "expense", "1"), ("", "expense", "2"), ("", "passive_credit_note", "1")]
    assert {query["per_page"] for _, query in asked} == {"30"}
    assert {query["q"] for _, query in asked[1:]} == {"created_at >= '2026-11-30 22:00:00'"}, "l'inizio non cambia"


def test_what_the_view_does_not_carry_is_asked_again():
    """Che cosa porta ``fic_view`` non è pubblicato; ``detailed`` ha ``e_invoice``
    (https://developers.fattureincloud.it/docs/basics/customize-response/)."""
    view = {"id": 12345, "ei_reception_date": "2026-11-30 23:50:00", "is_from_pending_expenses": True}
    whole = {name: value for name, value in _registered().items() if name not in view or name == "id"}
    fic, wire = _fic(ok(_page(view)), ok(_page(whole)), received_sections=["expense"])
    [found] = _run(fic.list_received())
    assert [_query(request)["fieldset"] for request in wire.seen] == ["fic_view", "detailed"]
    first, second = map(_query, wire.seen)
    assert {**first, "fieldset": ""} == {**second, "fieldset": ""}, "la stessa pagina"
    assert (found.number, found.received_at) == ("2026/0007", datetime(2026, 11, 30, 23, 50, tzinfo=WINTER))


def test_an_invoice_already_listed_as_pending_is_not_a_reason_to_stop():
    """Fra una lettura e l'altra una fattura si registra: chi non la trova più riceve il perché."""
    gone = ok({"error": {"message": "Risorsa non trovata"}}, 404)
    fic, _ = _fic(ok(_page(_pending())), gone, ok(_page(_registered())), ok({"data": _registered()}), _file(),
                  ok(_page()))
    first, second = _run(_all(fic.received()))
    assert first.provider_id == "pending/777" and "è stata registrata" in first.problem
    assert second.provider_id == "12345" and second.xml == XML


@pytest.mark.parametrize("mark", ["2", "expense~0~100~", "expense~1~101~", "altro~1~10~", "expense~1~10~ieri",
                                  "expense~1~10"])
def test_a_mark_of_somebody_else_is_refused_before_leaving(mark):
    fic, wire = _fic()
    with pytest.raises(ValueError, match="after"):
        _run(fic.list_received(after=mark))
    assert wire.seen == []


def test_a_section_that_does_not_exist_is_said_before_leaving():
    fic, wire = _fic(received_sections=["expense", "fatture"])
    with pytest.raises(ProviderConfigError, match="'fatture'"):
        _run(fic.list_received())
    fic, _ = _fic(received_sections=["expense"])
    with pytest.raises(ValueError, match="pending/agyo"):
        _run(fic.list_received(after="pending/agyo~1~10~"))
    assert wire.seen == []


@pytest.mark.parametrize("answer", [{}, {"data": None}, {"data": {"id": 1}}, {"data": [{"numero": 1}]}])
def test_an_answer_that_is_not_a_list_is_an_error(answer):
    for section in ("pending/agyo", "expense"):
        with pytest.raises(ProviderError):
            _run(_fic(ok(answer), ok(answer), received_sections=[section])[0].list_received())


# ── il documento e il suo file ─────────────────────────────────────────────


def test_a_registered_one_comes_with_its_file():
    fic, wire = _fic(ok({"data": _registered()}), _file())
    found = _run(fic.fetch_received("12345"))
    document, file = wire.seen
    assert _address(document) == ("GET", f"{RECEIVED}/12345") and _query(document) == {"fieldset": "fic_view"}
    assert _address(file) == ("GET", LINK.partition("?")[0])
    assert _query(file) == {"expires": "1798300800", "signature": "a+b="}, "l'indirizzo com'è, firma compresa"
    assert "authorization" not in file.headers, "l'indirizzo è di un altro servizio: il token non parte"
    assert found.content == XML and found.invoices()[0].number == sale()[1].number
    assert (found.provider_id, found.filename, found.number) == ("12345", "IT01234567897_00001.xml", "2026/0007")
    assert found.received_at == datetime(2026, 11, 30, 23, 50, tzinfo=WINTER)
    assert found.raw["e_invoice"] is True and LINK not in str(found.raw), "chi ha l'indirizzo apre il file"


@pytest.mark.parametrize("environment", ["production", "sandbox"])
@pytest.mark.parametrize("query", [
    "?X-Credential=AK%2F20261226%2Feu&disposition=attachment%3B%20filename%3D%22a%2Bb%20c.xml%22", "?9f2c1d",
    "?part=1&part=2", "?path=a/b/c.xml&signature=a-b~c_d==", ""])
def test_the_address_of_a_file_is_used_as_it_is_written(query, environment):
    """Riscritto, anche solo «%20» che diventa «+», la firma che lo apre non varrebbe più."""
    link = f"https://files.example/9f2c/fattura%20uno.xml{query}"
    fic, wire = _fic(ok({"data": _registered(attachment_url=link)}), _file(), environment=environment)
    assert _run(fic.fetch_received("12345")).content == XML
    assert str(wire.seen[1].url) == link


def test_a_pending_one_comes_with_its_file():
    signed = sign_cades(XML, _make_p12()[0], PASSPHRASE)
    fic, wire = _fic(ok({"data": _pending(filename="IT01234567897_00001.xml.p7m")}), _file(signed))
    found = _run(fic.fetch_received("pending/777"))
    assert _address(wire.seen[0]) == ("GET", f"{RECEIVED}/pending/777")
    assert _query(wire.seen[0]) == {"fieldset": "detailed"}
    assert found.provider_id == "pending/777" and found.filename == "IT01234567897_00001.xml.p7m"
    assert found.content == signed and found.signed and found.xml == XML


@pytest.mark.parametrize(("link", "headers", "name"), [
    ("https://files.example/9f2c", {}, "12345.xml"),
    ("https://files.example/9f2c", {"Content_Disposition": 'attachment; filename="IT1_2.xml"'}, "IT1_2.xml"),
    ("https://files.example/a/%2e%2e%2fx.xml", {}, None)])
def test_the_name_of_the_file(link, headers, name):
    fic, _ = _fic(ok({"data": _registered(attachment_url=link)}), _file(**headers))
    found = _run(fic.fetch_received("12345")).filename
    assert found == name if name else "/" not in found and not found.startswith("..")


def test_the_view_without_the_link_is_completed():
    fic, wire = _fic(ok({"data": {"id": 12345, "ei_reception_date": "2026-11-30 23:50:00"}}),
                     ok({"data": _registered(ei_reception_date=None)}), _file())
    found = _run(fic.fetch_received("12345"))
    assert [_query(request).get("fieldset") for request in wire.seen[:2]] == ["fic_view", "detailed"]
    assert found.received_at == datetime(2026, 11, 30, 23, 50, tzinfo=WINTER) and found.content == XML


@pytest.mark.parametrize("link", [None, "", "spesa_ger5i783t45hu6ti.pdf", "http://files.example/a.xml", "ftp://a/b"])
def test_without_an_address_nothing_leaves(link):
    """L'esempio della specifica porta solo il nome del file."""
    fic, wire = _fic(ok({"data": _registered(attachment_url=link)}))
    with pytest.raises(ProviderError, match="non ha un file") as caught:
        _run(fic.fetch_received("12345"))
    assert len(wire.seen) == 1 and caught.value.raw["id"] == 12345 and "attachment_url" not in caught.value.raw


@pytest.mark.parametrize(("reply", "error"), [
    (httpx.Response(403, text="scaduto"), ProviderError), (httpx.Response(404, text="?"), ProviderError),
    (httpx.Response(429, headers={"Retry-After": "90"}), RateLimited), (httpx.Response(302), ProviderError)])
def test_an_address_that_does_not_open_says_so_without_repeating_it(reply, error):
    """https://developers.fattureincloud.it/blog/url-expiration/: dopo sette giorni non vale più."""
    fic, _ = _fic(ok({"data": _registered()}), reply)
    with pytest.raises(ProviderError, match="indirizzo nuovo") as caught:
        _run(fic.fetch_received("12345"))
    assert type(caught.value) is error, "un indirizzo scaduto non è un token rifiutato"
    told = f"{caught.value} {caught.value.raw}"
    assert not any(piece in told for piece in ("files.example", "9f2c", "IT01234567897", "signature", "a+b="))


def test_a_file_whose_answer_is_lost():
    fic, wire = _fic(ok({"data": _registered()}), *[lost()] * 3)
    with pytest.raises(ProviderUnreachable) as caught:
        _run(fic.fetch_received("12345"))
    assert "files.example" not in f"{caught.value} {caught.value.raw}" and len(wire.seen) == 4


@pytest.mark.parametrize("content", [b"<!doctype html><html></html>", b"\xff\xd8\xff\xe0 foto", b""])
def test_a_page_or_a_picture_is_not_an_invoice(content):
    fic, _ = _fic(ok({"data": _registered()}), _file(content))
    with pytest.raises(ProviderError, match="non è una fattura"):
        _run(fic.fetch_received("12345"))


@pytest.mark.parametrize("answer", [{}, {"data": None}, {"data": []}])
def test_an_answer_without_the_document(answer):
    with pytest.raises(ProviderError, match="non porta il documento"):
        _run(_fic(ok(answer), ok(answer))[0].fetch_received("pending/1"))


# ── accesso e limiti ───────────────────────────────────────────────────────


@pytest.mark.parametrize("call", [lambda fic: fic.list_received(), lambda fic: fic.fetch_received("12345"),
                                  lambda fic: fic.fetch_received("pending/777")])
def test_refusals_and_limits_on_the_way_in(call):
    """https://developers.fattureincloud.it/docs/basics/limits-and-quotas/: la quota finita è un
    403 con ``Retry-After``."""
    with pytest.raises(CredentialsRejected):
        _run(call(_fic(ok({"error": {"message": "Token scaduto"}}, 401))[0]))
    with pytest.raises(CredentialsRejected, match="scope"):
        _run(call(_fic(ok({"error": {"message": "Missing scope"}}, 403))[0]))
    with pytest.raises(RateLimited) as caught:
        _run(call(_fic(ok({"error": {"message": "Quota"}}, 403, Retry_After="1200"))[0]))
    assert caught.value.retry_after == 1200
    with pytest.raises(ProviderUnreachable):
        _run(call(_fic(*[lost()] * 3)[0]))


def test_reading_them_all_waits_for_the_short_limit(no_waiting):
    """Le 300 richieste di cinque minuti: passati quelli la lettura riprende da dov'era."""
    fic, wire = _fic(ok(_page(_pending())), ok({"error": {"message": "Too Many Requests"}}, 429, Retry_After="240"),
                     ok({"data": _pending()}), _file(), received_sections=["pending/agyo"])
    [found] = _run(_all(fic.received()))
    assert found.content == XML and no_waiting == [240.0]
    assert _address(wire.seen[1]) == _address(wire.seen[2]), "la richiesta rifiutata, un'altra volta"


def test_reading_them_all_stops_at_the_quota_of_the_hour(no_waiting):
    fic, wire = _fic(ok(_page(_pending())), ok({"error": {"message": "Quota"}}, 403, Retry_After="1200"),
                     received_sections=["pending/agyo"])
    with pytest.raises(RateLimited) as caught:
        _run(_all(fic.received()))
    assert caught.value.retry_after == 1200 and no_waiting == [] and len(wire.seen) == 2


# ── le notifiche ───────────────────────────────────────────────────────────

#: https://developers.fattureincloud.it/docs/webhooks/notifications/, modo «structured».
_ANNOUNCED = {
    "id": "432:13f5e0a4-1a4a-4c4b-8a4c-1c1c1c1c1c1c", "source": LIVE, "specversion": "1.0",
    "type": "it.fattureincloud.webhooks.received_documents.e_invoices.receive", "subject": "company:108061",
    "time": "2026-12-04T12:54:21+01:00", "datacontenttype": "application/json", "data": {"ids": [777]}}
_REGISTERED = {**_ANNOUNCED, "type": "it.fattureincloud.webhooks.received_documents.create", "data": {"ids": [12345]}}


def test_a_new_invoice_is_announced():
    fic, wire = _fic(ok({"data": _pending()}), _file())
    found = fic.parse_received(_ANNOUNCED)
    assert (found.provider_id, found.received_at) == ("pending/777", datetime(2026, 12, 4, 12, 54, 21, tzinfo=WINTER))
    assert found.environment == "production" and found.raw == _ANNOUNCED and wire.seen == []
    assert _run(fic.fetch_received(found.provider_id)).xml == XML


def test_a_registration_does_not_say_when_the_invoice_arrived():
    found = _fic()[0].parse_received(_REGISTERED)
    assert found.provider_id == "12345" and found.received_at is None


def test_the_other_way_of_writing_a_notification():
    """Modo «binary»: gli attributi sono nelle intestazioni."""
    headers = {f"Ce-{name.title()}": value for name, value in _ANNOUNCED.items() if name not in ("data",)}
    payload = {**headers, "Authorization": "Bearer firma", "data": {"ids": [777]}}
    found = _fic()[0].parse_received(payload)
    assert (found.provider_id, found.raw) == ("pending/777", _ANNOUNCED), "senza la firma, che non serve più"


def test_a_notification_can_speak_of_more_than_one():
    """«A single event might modify more resources»."""
    fic, _ = _fic()
    several = {**_REGISTERED, "data": {"ids": [1, 2, 3]}}
    assert [document.provider_id for document in fic.parse_received_all(several)] == ["1", "2", "3"]
    assert fic.parse_received(several).provider_id == "1"


@pytest.mark.parametrize("payload", [
    {}, {"data": {"ids": [1]}}, {**_ANNOUNCED, "data": {}}, {**_ANNOUNCED, "data": {"ids": []}},
    {**_ANNOUNCED, "type": "it.fattureincloud.webhooks.received_documents.delete"},
    {**_ANNOUNCED, "type": "it.fattureincloud.webhooks.issued_documents.e_invoices.status_update"}])
def test_the_other_notifications_announce_nothing(payload):
    fic, _ = _fic()
    assert fic.parse_received(payload) is None and fic.parse_received_all(payload) == []


# ── gli ambienti, e ciò che dichiara ───────────────────────────────────────


@pytest.mark.parametrize("environment", ["production", "sandbox"])
def test_every_environment_reads_the_same_way(environment):
    """La prova è un'azienda di prova allo stesso indirizzo."""
    fic, wire = _fic(ok(_page(_pending())), ok({"data": _pending()}), _file(), ok(_page()), ok(_page()),
                     environment=environment)
    [found] = _run(_all(fic.received()))
    assert found.xml == XML and found.environment == environment and found.real is (environment == "production")
    assert {request.method for request in wire.seen} == {"GET"}


@pytest.mark.parametrize("name", ["fattureincloud", "fattureincloud_xml"])
def test_the_former_way_of_building_it_receives_too(name):
    wire = ScriptedWire(ok(_page(_pending())), ok({"data": _pending()}), _file())
    fic = get_transport(name, TransportConfig(name, api_key="t", company_id="2", wire=wire, sandbox=False))
    page = _run(fic.list_received())
    assert page.next and _run(fic.fetch_received(page.documents[0].provider_id)).xml == XML


def test_what_it_declares_is_what_it_does():
    fic, wire = _fic()
    assert "receive" in fic.operations and not {"confirm", "evidence", "respond"} & fic.operations
    assert "receive" in PROVIDER_PRESETS["fattureincloud"].supports
    for call in (fic.confirm_received("1"), fic.fetch_evidence("1"), fic.send_response("1", "accepted")):
        with pytest.raises(NotSupported):
            _run(call)
    assert wire.seen == []


# ── di fronte a Fatture in Cloud simulata ──────────────────────────────────

#: Un lunedì mattina: gli esempi vanno da quello prima a oggi.
MONDAY = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


def _simulated(**options: Any) -> tuple[FattureInCloudTransport, Any, MockClock]:
    clock = MockClock(MONDAY)
    wire = simulated_wire("fattureincloud", clock=clock, **options)
    return transport_for_provider("fattureincloud", environment="simulator", wire=wire), wire, clock


def _by_hand(wire: Any, url: str, **headers: str) -> Any:
    """Una chiamata che l'adattatore non farebbe mai."""
    return wire.provider.handle(SimRequest.build("GET", url, {"Authorization": "Bearer t", **headers}))


def test_a_week_of_invoices_in_two_sections():
    fic, wire, _ = _simulated()
    found = _run(_all(fic.received()))
    assert [document.provider_id.partition("/")[0] for document in found].count("pending") == 2
    assert {document.provider_id for document in found} == {arrival.key for arrival in wire.arrivals}
    assert all(document.xml and document.received_at for document in found)
    [monday] = _run(_all(fic.received(since=date(2026, 12, 7))))
    assert monday.provider_id == "pending/900000020261207"


def test_a_credit_note_is_in_its_own_section():
    fic, wire, _ = _simulated(samples=False)
    note = wire.arrive(sale(kind=DocumentType.CREDIT_NOTE)[0].content, filename="IT01234567897_00002.xml")
    [found] = _run(_all(fic.received()))
    assert found.provider_id == note.key and found.raw["type"] == "passive_credit_note"
    assert found.filename == "IT01234567897_00002.xml"


def test_a_year_of_invoices_is_read_under_the_limit(monkeypatch):
    fic, wire, clock = _simulated(provider_limits=True, samples=False)
    for number in range(320):
        wire.arrive(XML, filename=f"IT01234567897_{number:05}.xml")
    waited: list[float] = []

    async def pause(seconds: float) -> None:
        waited.append(seconds)
        clock.advance(seconds=seconds)

    monkeypatch.setattr(_http, "_sleep", pause)
    found = _run(_all(fic.received()))
    assert len({document.provider_id for document in found}) == 320 and not any(one.problem for one in found)
    assert waited == [300.0] * 2, "due richieste per fattura, e qui conta anche quella del file"


def test_what_cannot_be_read_stays_to_be_registered():
    fic, wire, _ = _simulated(samples=False)
    broken = wire.arrive(b"<rotto/>", filename="IT01234567897_00003.xml")
    [found] = _run(_all(fic.received()))
    assert found.provider_id == broken.key and broken.key.startswith("pending/")
    assert found.content == b"<rotto/>" and "FatturaPA" in found.raw["import_error"] and found.number is None


def test_the_same_sample_after_a_month_and_in_another_process():
    early, _, _ = _simulated()
    late, _, clock = _simulated()
    clock.advance(days=40)
    for key in ("pending/900000020261207", "900000020261204"):
        assert _run(early.fetch_received(key)).content == _run(late.fetch_received(key)).content
    for key in ("900000020261207", "pending/900000020261204", "900000020261205", "900000020269999", "1"):
        with pytest.raises(ProviderError, match="404"):
            _run(late.fetch_received(key))


def test_arrivals_are_announced_and_found():
    fic, wire, _ = _simulated()
    hooks = wire.arrival_webhooks()
    announced = [fic.parse_received(hook.payload) for hook in hooks]
    assert [document.provider_id for document in announced] == [arrival.key for arrival in wire.arrivals]
    assert all(_run(fic.fetch_received(document.provider_id)).invoices() for document in announced)
    assert hooks[0].headers["Content-Type"] == "application/cloudevents+json"


def test_faults_on_the_way_in():
    fic, _, _ = _simulated(scenario="unreadable*1@file")
    first, *others = _run(_all(fic.received()))
    assert first.problem and first.content is None and all(document.content for document in others)
    fic, _, _ = _simulated(scenario="rate_limited:30*1@inbox")
    with pytest.raises(RateLimited):
        _run(fic.list_received())


@pytest.mark.parametrize(("query", "status"), [
    ("", 422), ("?type=agyo", 422), ("?type=expense", 200), ("?type=expense&per_page=101", 422),
    ("?type=expense&page=0", 422), ("?type=expense&fieldset=intera", 422), ("?type=expense&sort=numero", 422),
    ("?type=expense&sort=-date", 200), ("?type=expense&q=stato%20%3D%20'x'", 422), ("?type=expense&q=niente", 422),
    ("?type=expense&q=amount_gross%20%3E%2010%20and%20date%20%3E%3D%20'2026-12-03'", 200), ("/pending?type=agyo", 200),
    ("/pending?type=expense", 422), ("/pending", 422)])
def test_the_simulator_refuses_what_is_not_documented(query, status):
    _, wire, _ = _simulated()
    answer = _by_hand(wire, f"{LIVE}/c/1/received_documents{query}")
    assert answer.status == status
    if status == 200:
        assert {"current_page", "data", "last_page", "total", "per_page"} <= set(answer.json())


def test_the_basic_shape_is_the_short_one():
    _, wire, _ = _simulated()
    basic, whole, view = (_by_hand(wire, f"{LIVE}/c/1/received_documents?type=expense{shape}").json()["data"][0]
                          for shape in ("", "&fieldset=detailed", "&fieldset=fic_view"))
    assert "e_invoice" not in basic and "attachment_url" not in basic, "di suo un elenco è «basic»"
    assert "e_invoice" in whole and "ei_reception_date" not in whole and "ei_reception_date" in view


def test_a_file_opens_only_with_its_address():
    _, wire, clock = _simulated()
    simulated = f"{LIVE}.simulator.invalid"
    link = _by_hand(wire, f"{simulated}/c/1/received_documents/900000020261204").json()["data"]["attachment_url"]

    def opened(url: str, **headers: str) -> int:
        return wire.provider.handle(SimRequest.build("GET", url, headers)).status

    assert opened(link) == 200 and urlsplit(link).netloc != urlsplit(simulated).netloc
    assert opened(link, Authorization="Bearer t") == 400
    assert opened(link.replace("signature=", "signature=0")) == 403
    clock.advance(days=7, minutes=1)
    assert opened(link) == 403


def test_behind_a_port_the_files_come_from_there_too():
    with SimulatorServer("fattureincloud") as server:
        fic = transport_for_provider("fattureincloud", environment="simulator", sandbox_base_url=server.url)
        found = _run(_all(fic.received()))
    assert found and all(document.xml and not document.problem for document in found)


def test_the_company_must_be_the_one_of_the_token():
    wire = simulated_wire("fattureincloud", clock=MockClock(MONDAY), credentials={"company_id": "2"})
    assert _by_hand(wire, f"{LIVE}/c/3/received_documents?type=expense").status == 403
    assert _by_hand(wire, f"{LIVE}/c/2/received_documents?type=expense").status == 200

"""Che cosa vuol dire ogni risposta: la classe dell'errore dice se il documento è
partito, se si può rimandare e quanto aspettare.

Qui sta anche ciò che un errore e un log non dicono mai: segreti, identificativi,
contenuto della fattura.
"""
import asyncio
import base64
import logging
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
)
from einvoice.transport import TransportConfig, _http, get_transport
from einvoice.transport._http import require_receipt, retry_after
from einvoice.transport.events import RequestEvent, safe_path
from wire_tools import ScriptedWire, lost, ok, sale

URL = "https://api.fornitore.example/v1/invoices"
SECRET = "chiave-segreta-1234"


@pytest.fixture(autouse=True)
def pauses(monkeypatch):
    """Le attese fra un tentativo e l'altro: annotate, non aspettate."""
    waited = []

    async def note(seconds):
        waited.append(seconds)
    monkeypatch.setattr(_http, "_sleep", note)
    return waited


def _ask(method, *replies, **options):
    wire = ScriptedWire(*replies)
    try:
        return asyncio.run(_http.request_json(method, URL, wire=wire, **options)), wire
    except ProviderError as exc:
        return exc, wire


# ── ogni risposta a un invio ────────────────────────────────────────────────

ON_A_SEND = [
    # il documento va corretto
    *((code, DocumentRejected, "document_rejected", "error", False) for code in (400, 409, 413, 415, 422)),
    # le credenziali vanno corrette
    *((code, CredentialsRejected, "credentials_rejected", "error", False) for code in (401, 403, 407)),
    # il servizio dice di non aver preso niente
    *((code, ProviderUnreachable, "unreachable", "error", True) for code in (408, 503, 521, 523, 525, 526, 530)),
    # il documento può essere arrivato
    *((code, OutcomeUnknown, "outcome_unknown", "unknown", False) for code in (500, 502, 504, 520, 522, 524)),
    (429, RateLimited, "rate_limited", "error", True),
    *((code, ProviderError, "provider_error", "error", False) for code in (402, 404, 405, 410, 501)),
]


@pytest.mark.parametrize(("code", "kind", "reason", "status", "retryable"), ON_A_SEND)
def test_the_answer_to_a_send(code, kind, reason, status, retryable):
    error, wire = _ask("POST", ok({"detail": "perché"}, code), json={"xml": "PHhtbC8+"})

    assert type(error) is kind and isinstance(error, ProviderError)
    assert (error.reason, error.status, error.retryable) == (reason, status, retryable)
    assert error.raw["status_code"] == code and str(code) in str(error)
    assert ("prima di ritrasmettere" in str(error)) is (kind is OutcomeUnknown)
    assert len(wire.seen) == 1, "un invio non si ripete mai da solo"


@pytest.mark.parametrize("code", [500, 502, 504, 520, 522, 524])
@pytest.mark.parametrize(("method", "options"), [
    ("GET", {}), ("POST", {"access": True}), ("POST", {"document": False})])
def test_only_a_document_can_have_an_unknown_outcome(method, options, code):
    """Una lettura, un accesso, una sessione che si apre: lì niente può essere nato."""
    error, _ = _ask(method, *[ok(status=code)] * 3, **options)
    assert not isinstance(error, OutcomeUnknown) and error.status == "error"


@pytest.mark.parametrize("code", [400, 401, 403])
def test_a_refused_sign_in_is_about_the_credentials(code):
    """OAuth 2.0 risponde 400 a un segreto sbagliato (RFC 6749 §5.2)."""
    assert type(_ask("POST", ok(status=code), access=True)[0]) is CredentialsRejected


def test_a_refused_read_is_not_a_refused_document():
    for options in ({"method": "GET"}, {"method": "POST", "document": False}):
        assert type(_ask(options.pop("method"), ok(status=422), **options)[0]) is ProviderError


# ── la risposta che non arriva ──────────────────────────────────────────────

AFTER_SENDING = [httpx.ReadTimeout, httpx.WriteTimeout, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError]
BEFORE_SENDING = [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout]


@pytest.mark.parametrize("kind", AFTER_SENDING)
def test_a_document_that_may_have_arrived(kind):
    error, wire = _ask("POST", lost(kind))
    assert type(error) is OutcomeUnknown and error.status == "unknown" and error.raw["outcome"] == "unknown"
    assert len(wire.seen) == 1


@pytest.mark.parametrize(("kind", "options"), [
    *((kind, {}) for kind in BEFORE_SENDING),
    *((kind, options) for kind in AFTER_SENDING for options in ({"access": True}, {"document": False}))])
def test_a_document_that_never_left(kind, options):
    error, wire = _ask("POST", lost(kind), **options)
    assert type(error) is ProviderUnreachable and error.retryable
    assert "essun documento è partito" in str(error) and len(wire.seen) == 1


def test_the_log_of_httpx_has_no_parameters_of_ours(caplog):
    """``httpx`` scrive da sé l'indirizzo di ogni richiesta: i parametri possono portare un nome
    utente o una partita IVA. Le richieste degli altri restano come le scrive lui."""
    async def both():
        await _http.request("GET", f"{URL}?username=mario&vat=01234567897", wire=ScriptedWire(ok()))
        async with ScriptedWire(ok()).http() as client:
            await client.get("https://altro.example/x?mostrato=si")

    with caplog.at_level(logging.INFO, logger="httpx"):
        asyncio.run(both())
    ours, theirs = [record.getMessage() for record in caplog.records if record.name == "httpx"]
    assert URL in ours and "200" in ours and "mario" not in ours and "01234567897" not in ours
    assert "mostrato=si" in theirs


def test_a_password_written_in_the_address_stays_out_of_errors_and_log(caplog):
    """``https://utente:password@host`` vale ancora, come fino alla 0.12: chi legge l'errore di una
    fattura, o i log, non deve trovarci dentro la password."""
    where = URL.replace("https://", "https://mario:segretissima@")
    with caplog.at_level(logging.INFO, logger="httpx"):
        for answers in ([ok(status=500)], [lost()] * 3, [ok(status=302, location="/")], [ok(status=404)]):
            for method in ("GET", "POST"):
                with pytest.raises(ProviderError) as error:
                    asyncio.run(_http.request(method, where, wire=ScriptedWire(*answers * 3)))
                said = f"{error.value} {error.value.raw}"
                assert "segretissima" not in said and "mario" not in said and "…@" in said
    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "…@" in logged and "segretissima" not in logged and "mario" not in logged


def test_a_read_is_repeated_and_then_says_it_is_unreachable(pauses):
    error, wire = _ask("GET", *[lost()] * 3)
    assert type(error) is ProviderUnreachable and "documento" not in str(error)
    assert len(wire.seen) == 3 and pauses == [0.5, 1.5]


# ── redirect ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("code", "kind"), [
    (301, ProviderError), (307, ProviderError), (308, ProviderError), (302, OutcomeUnknown), (303, OutcomeUnknown)])
def test_a_redirect_is_an_error_and_is_not_followed(code, kind):
    """Un 302 può essere la pagina che si vede dopo un invio riuscito."""
    error, wire = _ask("POST", ok(status=code, location="https://altrove.example/"))
    assert type(error) is kind and "https://altrove.example/" in str(error) and len(wire.seen) == 1
    assert type(_ask("GET", ok(status=code, location="/"))[0]) is ProviderError


# ── Retry-After ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("written", "seconds"), [
    ("120", 120.0), (" 7 ", 7.0), ("0", 0.0), ("", None), ("presto", None), ("-5", None), ("1.5", None),
    ("9" * 20, None), ("Sat, 26 Dec 2020 10:00:00 GMT", 0.0)])
def test_the_wait_is_read_as_the_standard_writes_it(written, seconds):
    assert retry_after(httpx.Response(429, headers={"Retry-After": written})) == seconds


def test_the_wait_can_be_a_date():
    when = datetime.now(UTC) + timedelta(seconds=90)
    wait = retry_after(httpx.Response(503, headers={"Retry-After": format_datetime(when, usegmt=True)}))
    assert 85 < wait <= 90
    assert retry_after(httpx.Response(503)) is None


@pytest.mark.parametrize(("answer", "waited"), [
    (ok(status=503, retry_after="3"), [3.0]), (ok(status=429, retry_after="5"), [5.0]), (ok(status=502), [0.5])])
def test_a_short_wait_happens_inside_a_read(pauses, answer, waited):
    answered, wire = _ask("GET", answer, ok({"id": 1}))
    assert answered == {"id": 1} and pauses == waited and len(wire.seen) == 2


@pytest.mark.parametrize(("answer", "wait"), [
    (ok(status=429, retry_after="3600"), 3600.0),
    (ok(status=403, retry_after="1800"), 1800.0)])  # Fatture in Cloud: la quota oraria
def test_a_long_wait_goes_back_to_the_caller(pauses, answer, wait):
    for method in ("GET", "POST"):
        error, wire = _ask(method, answer)
        assert type(error) is RateLimited and error.retry_after == wait and error.retryable
        assert len(wire.seen) == 1 and pauses == []
        assert f"riprovare fra {wait:.0f} s" in str(error)


@pytest.mark.parametrize(("insist", "calls"), [(True, 3), (False, 1)])
def test_a_limit_without_a_wait_is_tried_again_only_where_it_does_no_harm(pauses, insist, calls):
    """Una lettura si ritenta come nella 0.12; per chi allunga il blocco a ogni richiesta
    (Aruba) l'adattatore passa ``insist=False``. Un invio non si ritenta mai."""
    error, wire = _ask("GET", *[ok(status=429)] * 3, insist=insist)
    assert type(error) is RateLimited and error.retry_after is None and len(wire.seen) == calls
    error, wire = _ask("POST", *[ok(status=429)] * 3, insist=insist)
    assert type(error) is RateLimited and len(wire.seen) == 1


# ── che cosa si legge ───────────────────────────────────────────────────────


def test_the_adapter_can_read_the_error_its_own_way():
    error, _ = _ask("POST", ok({"error": {"message": "manca la partita IVA"}}, 422),
                    explain=lambda r: r.json()["error"]["message"])
    assert str(error).endswith("manca la partita IVA")


def test_a_kept_answer_is_not_an_error():
    answer = asyncio.run(_http.request("POST", URL, wire=ScriptedWire(ok({"fault": 1}, 500)),
                                       keep=lambda r: b"fault" in r.content))
    assert answer.status_code == 500


def test_a_page_instead_of_an_answer_is_not_a_receipt():
    page, _ = _ask("POST", httpx.Response(200, text="<html>manutenzione</html>"))
    with pytest.raises(OutcomeUnknown, match="non porta un identificativo"):
        require_receipt("Fornitore", page, None)
    assert require_receipt("Fornitore", page, 0) == "0", "un id c'è, anche se è zero"
    assert require_receipt("Fornitore", {"stato": "ok"}, None) is None


# ── i segreti ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("options", [
    {"headers": {"Authorization": f"Bearer {SECRET}"}},
    {"headers": {"Authorization": "Basic " + base64.b64encode(f"u:{SECRET}".encode()).decode()}},
    {"headers": {"X-Api-Key": SECRET}}, {"headers": {"Ocp-Apim-Subscription-Key": SECRET}},
    {"headers": {"cpro-account": SECRET}},
    {"json": {"password": SECRET}}, {"data": {"client_secret": SECRET}},
    {"json": {"auth": {"user": "u", "password": SECRET}}}, {"json": {"accessi": [{"apiKey": SECRET}]}},
    {"json": {"userPin": SECRET}}, {"json": {"pin_code": SECRET}}])
def test_what_the_server_repeats_back_is_masked(options):
    said = [SECRET, base64.b64encode(f"u:{SECRET}".encode()).decode()]
    for answer in (ok({"received": said}, 422), httpx.Response(302, headers={"location": f"/?k={said}"}),
                   httpx.Response(200, text=f"pagina con {said}")):
        found, _ = _ask("POST", answer, **options)
        shown = str(found) + repr(getattr(found, "raw", found))
        secret = said[1] if "Basic" in str(options) else said[0]
        assert secret not in shown and "***" in shown


def test_what_is_not_a_secret_stays_readable():
    error, _ = _ask("POST", ok({"detail": "shippingCity Lecce, content application/json"}, 422),
                    json={"shippingCity": "Lecce"}, headers={"Content-Type": "application/json"})
    assert "Lecce" in str(error) and "application/json" in str(error)


def test_a_secret_never_leaves_in_clear_text():
    for url in ("http://api.fornitore.example", "ftp://x.example", "api.fornitore.example"):
        with pytest.raises(ProviderConfigError, match="TLS"):
            asyncio.run(_http.request("GET", url, wire=ScriptedWire(), headers={"Authorization": f"Bearer {SECRET}"}))


# ── un evento per ogni richiesta ────────────────────────────────────────────


def _hub(*replies, **options):
    events = []
    transport = get_transport("hub", TransportConfig(
        name="un_hub", base_url="https://api.fornitore.example/v2", api_key=SECRET, company_id="rossi-srl",
        environment="production", wire=ScriptedWire(*replies), on_request=options.pop("on_request", events.append),
        extra={"status_path": "/companies/{company_id}/invoices/{id}?include=xml", **options}))
    return transport, events


def test_every_attempt_is_an_event():
    transport, events = _hub(ok(status=503), lost(), ok({"status": "sent"}))
    asyncio.run(transport.fetch_status("7f0c"))

    assert [(e.attempt, e.status, e.error) for e in events] == [(1, 503, None), (2, None, "ReadTimeout"), (3, 200, None)]
    first = events[0]
    assert (first.transport, first.environment, first.method, first.host) == (
        "un_hub", "production", "GET", "api.fornitore.example")
    assert first.path == "/v2/companies/{…}/invoices/{…}" and first.duration >= 0
    assert first.to_dict()["path"] == first.path


def test_an_event_and_the_log_carry_no_secret_and_no_invoice(caplog):
    transport, events = _hub(ok({"id": "D1"}))
    rendered, invoice = sale()
    with caplog.at_level(logging.INFO, logger="einvoice.transport"):
        asyncio.run(transport.transmit(rendered, invoice))

    told = repr(events) + "".join(repr(vars(r)) + r.getMessage() for r in caplog.records)
    assert len(events) == len(caplog.records) == 1
    for private in (SECRET, "rossi-srl", "ACME", "2026/0007", base64.b64encode(rendered.content).decode()[:40]):
        assert private not in told
    assert caplog.records[0].einvoice_request == events[0].to_dict()


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("reply", [lost(), lost(httpx.ConnectError), ok({}, 302), ok({}, 400), ok({}, 401), ok({}, 429),
                                   ok({}, 500), ok({}, 503)])
def test_an_error_does_not_repeat_the_parameters_of_the_address(method, reply):
    """Fra loro ci sono partite IVA, nomi di file e numeri di fattura."""
    wire = ScriptedWire(*[reply] * 3)
    with pytest.raises(ProviderError) as caught:
        asyncio.run(_http.request_json(method, f"{URL}?vat=IT01234567897&file=IT01234567897_00001.xml", wire=wire))
    assert wire.seen[0].url.query == b"vat=IT01234567897&file=IT01234567897_00001.xml", "la richiesta li ha"
    told = f"{caught.value} {caught.value.raw}"
    assert URL in told and "IT01234567897" not in told


def test_a_broken_listener_does_not_break_a_send(caplog):
    def explode(event):
        raise RuntimeError("la coda delle metriche è piena")
    transport, _ = _hub(ok({"id": "D1"}), on_request=explode)
    assert asyncio.run(transport.transmit(*sale())).provider_id == "D1"
    assert "on_request" in caplog.text


@pytest.mark.parametrize(("path", "shown"), [
    ("/api/v3/invoices", "/api/v3/invoices"), ("/ws2.0/test/fatture", "/ws2.0/test/fatture"),
    ("/invoices/123", "/invoices/{…}"), ("/c/5f0c1a2b-1111-4222-8333-444455556666/x", "/c/{…}/x"),
    ("/files/IT01234567897_00001.xml", "/files/{…}"), ("/cerca?numero=7/2026", "/cerca"), ("/a#b", "/a"),
    ("/clienti/mario%20rossi", "/clienti/{…}"), ("/" + "a" * 60, "/{…}")])
def test_a_path_is_shown_without_its_data(path, shown):
    assert safe_path(path) == shown


def test_a_value_of_the_configuration_is_data_even_if_it_looks_like_a_word():
    assert safe_path("/companies/rossi/invoices", ("rossi",)) == "/companies/{…}/invoices"


def test_an_event_can_be_made_by_hand():
    """Chi prova il suo ascoltatore non deve inventarsi una richiesta."""
    event = RequestEvent(transport="x", environment="sandbox", method="GET", host="h", path="/", status=200,
                         duration=0.1)
    assert event.attempt == 1 and event.error is None

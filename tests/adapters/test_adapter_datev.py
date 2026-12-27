"""DATEV prende la fattura e la spedisce, contro la sua specifica pubblica.

Le forme sono quelle di https://developer.datev.de/de/product-detail/traffiqx-invoice/1.0.0/, lette il
2026-12-26: ``reference`` (``traffiqx:invoice`` 1.0.2) e, sotto ``documentation``, ``interface-requirements``,
``versand-von-eminusrechnungen``, ``sandbox-details`` e ``fehlerhandling``. Lo stato, la fattura da conservare e ciò
che arriva sono in ``test_adapter_datev_after.py``.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from contract_tools import Part, parts
from einvoice import Address, Invoice, LineItem, Party, Payment, get_renderer
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    ValidationError,
)
from einvoice.formats.base import RenderedDocument
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.adapters.datev import DatevTransport
from wire_tools import ScriptedWire, lost, ok, sale

LIVE = "https://traffiqx-invoice.api.datev.de/platform/v1"
TEST = "https://traffiqx-invoice.api.datev.de/platform-sandbox/v1"
CLIENT = "/traffiqx-clients/0042000711688"
KEY, OTHER = "ea096fd8-6f98-4e19-b600-b75b7068f961", "bd0c3402-f738-4d74-9887-53872a64bfb8"
VIEW = b"%PDF-1.7\ncopia leggibile\n%%EOF\n"
HELP = "https://apps.datev.de/help-center/documents/"


def german(number: str = "RE-2026-0107", renderer: str = "ubl", **options: Any) -> tuple[RenderedDocument, Invoice]:
    """Una fattura fra due aziende tedesche, all'ID TRAFFIQX dell'esempio di DATEV."""
    invoice = Invoice(
        number=number, date=date(2026, 12, 26), buyer_reference="TX:1234567890000",
        seller=Party(name="Musterfirma GmbH", vat_number="DE136695976", country_code="DE",
                     address=Address("Hauptstr. 1", "90402", "Nürnberg", country="DE")),
        buyer=Party(name="Beispiel AG", vat_number="DE811115368", country_code="DE",
                    address=Address("Bahnhofstr. 2", "10115", "Berlin", country="DE")),
        lines=[LineItem("Beratung", Decimal(2), Decimal("100.00"), Decimal(19))],
        payments=[Payment(due_date=date(2027, 1, 25))])
    return get_renderer(renderer, **options).render(invoice), invoice


def hybrid(xml: bytes) -> bytes:
    """Un PDF con la fattura dentro, quanto basta a chi la cerca."""
    return b"%PDF-1.7\n1 0 obj\n<< /Type /EmbeddedFile >>\nstream\n" + xml + b"\nendstream\nendobj\n%%EOF\n"


def zugferd(profile: str = "en16931") -> tuple[RenderedDocument, Invoice]:
    rendered, invoice = german(renderer="zugferd", profile=profile)
    return replace(rendered, content=hybrid(rendered.content), filename="RE-107.pdf", mime="application/pdf"), invoice


def datev(*replies: Any, environment: str = "production", wire: ScriptedWire | None = None,
          base_url: str | None = None, **extra: Any) -> tuple[Any, ScriptedWire]:
    wire = wire or ScriptedWire(*replies)
    named = {"app_name": "MyAccountingSoftware", "view_pdf": lambda invoice: VIEW, **extra}
    return transport_for_provider(
        "datev", environment=environment, wire=wire, api_key="gettone", company_id="0042000711688", client_id="app",
        base_url=base_url, extra={name: value for name, value in named.items() if value is not None}), wire


def loaded(base: str = LIVE) -> httpx.Response:
    """``UploadResult``, col valore d'esempio."""
    href = f"{base}{CLIENT}/outbox-documents/{KEY}"
    return ok({"document_id": KEY, "href": href}, 201, Location=href)


def problem(status: int, title: str, detail: str, page: str = "1038619") -> httpx.Response:
    """``ProblemDetails``, coi valori della tabella degli errori."""
    return httpx.Response(status, headers={"Content-Type": "application/problem+json"}, content=json.dumps(
        {"type": "about:blank", "title": title, "status": status, "detail": detail, "instance": HELP + page}).encode())


def listed(*entries: tuple[str, str], downloaded: bool = False) -> httpx.Response:
    """``OutboxDocumentIds``: identificativo e stato."""
    return ok([{"document_id": key, "status": status, "downloaded": downloaded,
                "href": f"{LIVE}{CLIENT}/outbox-documents/{key}"} for key, status in entries])


def sent_as(number: str, day: str = "2026-12-26", channel: str = "peppol") -> httpx.Response:
    """``OutboxMetadata``."""
    return ok({"invoice_date": day, "invoice_number": number, "gross_total": 238.0, "currency_code": "EUR",
               "seller_name": "Musterfirma GmbH", "buyer_name": "Beispiel AG", "invoice_type": "380",
               "document_format": "ZUGFeRD", "send_date": "2026-12-26T10:15:00Z",
               "delivery_channel": {"name": channel, "address": "0204:991-1234512345-06"},
               "status": {"status": "sent", "downloaded": False}})


def run(work: Any) -> Any:
    return asyncio.run(work)


# ── l'invio ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("environment", "base"), [("production", LIVE), ("sandbox", TEST)])
@pytest.mark.parametrize("renderer", ["ubl", "cii"])
def test_an_xml_travels_with_its_readable_copy(environment, base, renderer):
    """``uploadStructuredData``: «data» in application/xml, «view_component» in application/pdf."""
    transport, wire = datev(loaded(base), environment=environment)
    rendered, invoice = german(renderer=renderer)
    result = run(transport.transmit(rendered, invoice))
    (asked,) = wire.seen
    assert (asked.method, str(asked.url)) == ("POST", f"{base}{CLIENT}/outbox/structured-data")
    assert {name: asked.headers[name] for name in ("authorization", "x-datev-client-id", "x-app-display-name")} == {
        "authorization": "Bearer gettone", "x-datev-client-id": "app", "x-app-display-name": "MyAccountingSoftware"}
    copy = rendered.filename.removesuffix(".xml") + ".pdf"
    assert parts(asked) == {"data": Part(rendered.filename, "application/xml", rendered.content),
                            "view_component": Part(copy, "application/pdf", VIEW)}
    assert (result.provider_id, result.status, result.environment) == (KEY, "submitted", environment)


def test_a_zugferd_travels_alone():
    """``uploadZugferdData``: solo «data», in application/pdf."""
    transport, wire = datev(loaded(), view_pdf=None)
    rendered, invoice = zugferd()
    assert run(transport.transmit(rendered, invoice)).provider_id == KEY
    assert wire.calls == [f"POST /platform/v1{CLIENT}/outbox/zugferd-data"]
    assert parts(wire.seen[0]) == {"data": Part("RE-107.pdf", "application/pdf", rendered.content)}


@pytest.mark.parametrize("wanted", ["XRechnung", "ZUGFeRD"])
@pytest.mark.parametrize("given", [german, zugferd])
def test_a_preferred_format_is_a_part_in_json(wanted, given):
    """«delivery_params: contentType: application/json», con l'esempio della specifica."""
    transport, wire = datev(loaded(), preferred_format=wanted)
    run(transport.transmit(*given()))
    asked = parts(wire.seen[0])["delivery_params"]
    assert (asked.filename, asked.kind, json.loads(asked.content)) == (
        None, "application/json", {"preferred_format": wanted})


def test_the_copy_is_written_from_the_invoice():
    """La funzione può essere asincrona, e riceve la fattura anche da chi porta solo il file."""
    given: list[Invoice] = []

    async def write(invoice: Invoice) -> bytes:
        given.append(invoice)
        return VIEW

    rendered, invoice = german()
    for one in (invoice, SimpleNamespace(validate=lambda: None)):
        transport, _ = datev(loaded(), view_pdf=write)
        run(transport.transmit(rendered, one))
    assert [one.number for one in given] == ["RE-2026-0107"] * 2


@pytest.mark.parametrize(("write", "said"), [
    (None, "view_pdf"), (lambda invoice: None, "non ha restituito"), (lambda invoice: "%PDF-1.7", "non ha restituito"),
    (lambda invoice: b"<html/>", "non ha restituito"),
    (lambda invoice: b"%PDF" + bytes(20 * 1024 * 1024), "20 MB")])
def test_without_a_readable_copy_nothing_leaves(write, said):
    """«nur in Kombination mit einer verpflichtenden PDF/A 3-Sichtkomponente (ohne Anhänge, max. 20 MB)»."""
    transport, wire = datev(view_pdf=write)
    with pytest.raises(ValidationError, match=said):
        run(transport.transmit(*german()))
    assert wire.seen == []


@pytest.mark.parametrize("content", [sale()[0].content, b"%PDF-1.7\n%%EOF\n", b"numero;data\n"],
                         ids=["fatturapa", "plain_pdf", "csv"])
def test_another_file_stops_before_any_request(content):
    transport, wire = datev()
    rendered, invoice = german()
    with pytest.raises(ValidationError, match="ZUGFeRD"):
        run(transport.transmit(replace(rendered, content=content), invoice))
    assert wire.seen == []


def test_the_extended_profile_leaves_only_from_the_other_providers():
    """«ZUGFeRD Extended wird im Postausgang der DATEV E‑Rechnungsplattform nicht unterstützt. (alle anderen
    TRAFFIQX Provider unterstützen ZUGFeRD Extended)»."""
    transport, wire = datev()
    with pytest.raises(ValidationError, match="Extended"):
        run(transport.transmit(*zugferd("extended")))
    assert wire.seen == []
    other, wire = datev(loaded(), base_url="https://portal.b4value.net/tia/prod/v1")
    assert run(other.transmit(*zugferd("extended"))).provider_id == KEY
    assert str(wire.seen[0].url) == f"https://portal.b4value.net/tia/prod/v1{CLIENT}/outbox/zugferd-data"


# ── i rifiuti ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(("refused", "kind", "said"), [
    (problem(400, "#TIA40000", "Bad Request"), DocumentRejected, "#TIA40000 Bad Request"),
    (problem(401, "#TIA10000", "Unauthorized", "1038620"), CredentialsRejected, "#TIA10000 Unauthorized"),
    (problem(403, "#TIA30000", "Forbidden", "1038621"), CredentialsRejected, "documents/1038621"),
    (problem(404, "#TIA40020", "Not Found", "1038622"), ProviderError, "#TIA40020 Not Found"),
    (problem(409, "Conflict", "Conflict"), DocumentRejected, "prima di ritrasmettere, recover"),
    (problem(413, "Payload Too Large", "Payload Too Large"), DocumentRejected, "Payload Too Large"),
    (problem(422, "Unprocessable Content", "Unprocessable Content"), DocumentRejected, "Unprocessable Content"),
    (problem(500, "#TIA10020", "Internal Server Error", "1038625"), OutcomeUnknown, ""),
    (problem(503, "#TIA10010", "Service Unavailable", "1038626"), ProviderUnreachable, ""),
    (lost(), OutcomeUnknown, ""), (httpx.Response(201, text="<html>Wartung</html>"), OutcomeUnknown, "")])
def test_a_refusal_carries_the_words_of_datev(refused, kind, said):
    """Un invio non si ripete mai da solo: né dopo un 401, né quando la risposta si perde."""
    transport, wire = datev(refused)
    with pytest.raises(kind) as told:
        run(transport.transmit(*german()))
    assert said in str(told.value) and len(wire.seen) == 1
    assert "gettone" not in f"{told.value} {told.value.raw}" and "RE-2026-0107" not in str(told.value)


# ── un invio dall'esito sconosciuto ────────────────────────────────────


def test_a_lost_upload_is_found_by_its_number():
    transport, wire = datev(lost(), listed((OTHER, "sent"), (KEY, "sent"), ("tre", "inProcess")),
                            sent_as("RE-2026-0106"), sent_as("RE-2026-0107"))
    given = german()
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(*given))
    found = run(transport.recover(*given))
    assert found.state == "received" and found.result.provider_id == KEY
    assert wire.calls[1:] == [f"GET /platform/v1{CLIENT}/outbox-documents",
                              *(f"GET /platform/v1{CLIENT}/outbox-documents/{key}/metadata" for key in (OTHER, KEY))]


def test_the_same_number_of_another_day_is_another_invoice():
    transport, _ = datev(listed((KEY, "sent")), sent_as("RE-2026-0107", "2025-12-26"))
    found = run(transport.recover(*german()))
    assert found.state == "not_received" and found.safe_to_resend


@pytest.mark.parametrize("state", ["inProcess", "userAction", "error"])
def test_one_without_a_number_leaves_the_doubt(state):
    """«Der Abruf der Metadaten darf nur dann durchgeführt werden, wenn zuvor der Status "sent" bestätigt wurde»."""
    transport, wire = datev(listed((KEY, state), ("via", "deleted")))
    found = run(transport.recover(*german()))
    assert found.state == "unknown" and not found.safe_to_resend and len(wire.seen) == 1


def test_the_search_reads_the_last_ones_and_then_doubts():
    """Prima quelle che nessuno ha scaricato, e trenta al massimo."""
    old = [{"document_id": f"vecchia-{index}", "status": "sent", "downloaded": True} for index in range(30)]
    wire = ScriptedWire(ok([*old, {"document_id": KEY, "status": "sent", "downloaded": False}]),
                        *(sent_as(f"RE-{index}") for index in range(30)))
    transport, _ = datev(wire=wire)
    found = run(transport.recover(*german()))
    assert found.state == "unknown" and not found.safe_to_resend and len(wire.seen) == 31
    assert wire.calls[1].endswith(f"/{KEY}/metadata")


def test_recover_reads_the_number_inside_a_pdf():
    transport, _ = datev(listed((KEY, "sent")), sent_as("RE-2026-0107"))
    assert run(transport.recover(zugferd()[0], SimpleNamespace())).state == "received"


# ── la configurazione ──────────────────────────────────────────────────


@pytest.mark.parametrize(("extra", "said"), [
    ({"app_name": None}, "app_name"), ({"app_name": "Büro"}, "accenti"), ({"app_name": "a" * 129}, "128"),
    ({"preferred_format": "PDF"}, "XRechnung o ZUGFeRD")])
def test_an_option_datev_would_not_take_is_said_at_once(extra, said):
    with pytest.raises(ProviderConfigError, match=said):
        datev(**extra)


@pytest.mark.parametrize("missing", ["api_key", "company_id", "client_id"])
def test_what_datev_asks_is_needed_at_once(missing):
    given = {"api_key": "gettone", "company_id": "0042000711688", "client_id": "app"}
    with pytest.raises(ProviderConfigError, match=missing):
        transport_for_provider("datev", environment="production", extra={"app_name": "App"},
                               **{name: value for name, value in given.items() if name != missing})


def test_the_connection_is_checked_as_datev_asks():
    """«Für einen neutralen Verbindungcheck ist der Status Endpunkt … inkl. einem Filter zu nutzen»."""
    transport, wire = datev(listed(), problem(403, "#TIA30000", "Forbidden", "1038621"))
    assert run(transport.check_access()) is True
    assert str(wire.seen[0].url) == f"{LIVE}{CLIENT}/outbox-documents?status=inProcess"
    with pytest.raises(CredentialsRejected, match="#TIA30000"):
        run(transport.check_access())


def test_written_as_in_0_12():
    """Il costruttore non rifiuta: lo dice la prima chiamata."""
    wire = ScriptedWire(loaded())
    extra = {"client_id": "app", "view_pdf": lambda invoice: VIEW}
    late = get_transport("hub", TransportConfig(name="datev", api_key="gettone", company_id="0042000711688",
                                                extra=extra, wire=wire))
    assert isinstance(late, DatevTransport)
    with pytest.raises(ProviderError, match="app_name"):
        run(late.transmit(*german()))
    assert wire.seen == []
    whole = get_transport("hub", TransportConfig(name="datev", api_key="gettone", company_id="0042000711688",
                                                 extra={**extra, "app_name": "App"}, wire=wire))
    assert run(whole.transmit(*german())).provider_id == KEY and str(wire.seen[0].url).startswith(TEST)

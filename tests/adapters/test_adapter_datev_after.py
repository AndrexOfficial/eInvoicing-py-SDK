"""DATEV dopo l'invio: lo stato col canale, la fattura da conservare, ciò che arriva, il simulatore.

Le pagine sono quelle di ``test_adapter_datev.py``, lette il 2026-12-26.
"""
from __future__ import annotations

import io
import zipfile
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from test_adapter_datev import (
    CLIENT,
    KEY,
    LIVE,
    OTHER,
    VIEW,
    datev,
    german,
    hybrid,
    problem,
    run,
    sent_as,
    zugferd,
)

from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    NotSupported,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
)
from einvoice.simulator import is_simulated_id, simulated_wire, simulator_of
from einvoice.transport import transport_for_provider
from wire_tools import lost, ok

OUTBOX, INBOX = f"{CLIENT}/outbox-documents", f"{CLIENT}/inbox-documents"
#: ``InboxMetadata``, coi nomi della specifica.
ARRIVED = {
    "invoice_date": "2026-12-20", "invoice_number": "L-4711", "gross_total": 119.0, "currency_code": "EUR",
    "seller_name": "Lieferant KG", "buyer_name": "Musterfirma GmbH", "invoice_type": "380",
    "document_format": "ZUGFeRD", "date_of_receipt": "2026-12-21T08:30:00Z", "en_16931_compliant": False,
    "downloaded": False}


def state(word: str, **more: Any) -> httpx.Response:
    """``DocumentStatus``."""
    return ok({"status": word, "downloaded": False, **more})


def archive(**files: bytes) -> httpx.Response:
    """«Die Bereitstellung seitens der API erfolgt immer als ZIP-Datei»."""
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as opened:
        for name, content in files.items():
            opened.writestr(name.replace("_", "."), content)
    return httpx.Response(200, content=packed.getvalue(), headers={"Content-Type": "application/zip"})


# ── lo stato ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(("answer", "status", "said"), [
    (state("inProcess"), "pending", None),
    (state("userAction"), "pending", "una persona intervenga"),
    (state("error", error_code="BT-49", error_details="Empfänger unbekannt"), "rejected",
     "BT-49: Empfänger unbekannt"),
    (state("error"), "rejected", None),
    (state("deleted"), "unknown", "cancellata")])
def test_a_state_is_read_with_one_call(answer, status, said):
    """«Die API liefert die Statuswerte inProcess, sent, error, deleted oder userAction»."""
    transport, wire = datev(answer)
    found = run(transport.fetch_status(KEY))
    assert found.status == status and (said in found.message if said else not found.message)
    assert wire.calls == [f"GET /platform/v1{OUTBOX}/{KEY}/status"]


@pytest.mark.parametrize("channel", ["email", "peppol", "traffiqx"])
def test_a_sent_invoice_is_told_with_its_channel(channel):
    """«Die Integration muss den Versandkanal überprüfen … und dem Kunden mind. Versandformat, Versanddatum,
    Versandkanal … und Versandadresse … anzeigen»."""
    transport, wire = datev(state("sent"), sent_as("RE-2026-0107", channel=channel))
    found = run(transport.fetch_status(KEY))
    assert (found.status, found.message) == ("delivered", f"Spedita da DATEV, canale {channel}")
    told = found.raw["metadata"]
    assert (told["document_format"], told["send_date"], told["delivery_channel"]["address"]) == (
        "ZUGFeRD", "2026-12-26T10:15:00Z", "0204:991-1234512345-06")
    assert wire.calls == [f"GET /platform/v1{OUTBOX}/{KEY}/{call}" for call in ("status", "metadata")]


def test_a_sent_invoice_without_a_channel_is_not_called_delivered():
    transport, _ = datev(state("sent"), sent_as("RE-2026-0107", channel="none"))
    found = run(transport.fetch_status(KEY))
    assert found.status == "unknown" and "none" in found.message


@pytest.mark.parametrize("answer", [problem(400, "#TIA40000", "Bad Request"),
                                    problem(404, "#TIA40020", "Not Found", "1038622")])
def test_without_metadata_the_state_is_still_told(answer):
    transport, _ = datev(state("sent"), answer)
    found = run(transport.fetch_status(KEY))
    assert found.status == "delivered" and "metadata" not in found.raw


@pytest.mark.parametrize(("answers", "kind"), [
    ([problem(401, "#TIA10000", "Unauthorized", "1038620")], CredentialsRejected),
    ([problem(404, "#TIA40020", "Not Found", "1038622")], ProviderError),
    ([problem(503, "#TIA10010", "Service Unavailable", "1038626")] * 3, ProviderUnreachable),
    ([lost()] * 3, ProviderUnreachable)])
def test_a_state_that_cannot_be_read_is_an_error(answers, kind):
    transport, wire = datev(*answers)
    with pytest.raises(kind):
        run(transport.fetch_status(KEY))
    assert len(wire.seen) == len(answers)


# ── la fattura da conservare ───────────────────────────────────────────


def test_the_invoice_to_keep_is_the_one_datev_wrote():
    """«Nach dem erfolgreichen Versand (state=sent) muss das Dokument … gedownloaded werden»."""
    packed = archive(Rechnung_pdf=zugferd()[0].content, Anlage_csv=b"a;b\n")
    transport, wire = datev(state("sent"), packed)
    (kept,) = run(transport.fetch_evidence(KEY))
    assert (kept.filename, kept.content, kept.kind, kept.raw) == (f"{KEY}.zip", packed.content, "original", {})
    assert wire.calls == [f"GET /platform/v1{OUTBOX}/{KEY}/status", f"GET /platform/v1{OUTBOX}/{KEY}"]
    assert wire.seen[1].headers["accept"] == "application/zip"


@pytest.mark.parametrize("word", ["inProcess", "userAction", "error", "deleted"])
def test_nothing_is_downloaded_before_the_dispatch(word):
    """«Der Download darf nur dann durchgeführt werden, wenn zuvor der Status "sent" bestätigt wurde»."""
    transport, wire = datev(state(word))
    assert run(transport.fetch_evidence(KEY)) == [] and len(wire.seen) == 1


def test_an_archive_not_ready_yet_is_no_archive():
    """``downloadSentDocumentById``: «202 Accepted», con lo stato."""
    transport, _ = datev(state("sent"), ok({"status": "sent", "downloaded": False}, 202))
    assert run(transport.fetch_evidence(KEY)) == []


# ── ciò che arriva ─────────────────────────────────────────────────────


def test_the_inbox_is_asked_from_an_instant():
    """«from_date: … equal or newer than this date and time (inclusive). Uses UTC and ISO 8601»."""
    transport, wire = datev(ok([
        {"document_id": KEY, "downloaded": False, "href": f"{LIVE}{INBOX}/{KEY}"},
        {"document_id": OTHER, "downloaded": True, "href": f"{LIVE}{INBOX}/{OTHER}"}]))
    page = run(transport.list_received(since=datetime(2024, 1, 1, 8, 30, tzinfo=UTC)))
    assert str(wire.seen[0].url) == f"{LIVE}{INBOX}?from_date=2024-01-01T08%3A30%3A00Z"
    assert [(one.provider_id, one.confirmed) for one in page.documents] == [(KEY, False), (OTHER, True)]
    assert page.next is None


def test_without_a_start_no_filter_is_sent():
    """«An empty array is returned if no documents are found»."""
    transport, wire = datev(ok([]))
    page = run(transport.list_received())
    assert page.documents == [] and str(wire.seen[0].url) == f"{LIVE}{INBOX}"


@pytest.mark.parametrize("content", [german()[0].content, hybrid(german(renderer="cii")[0].content)],
                         ids=["xml", "zugferd"])
def test_an_arrival_has_its_data_and_its_files(content):
    """Prima i metadati, poi l'archivio: scaricarlo lo segna come preso."""
    transport, wire = datev(ok(ARRIVED), archive(Rechnung_xml=content))
    document = run(transport.fetch_received(KEY))
    assert wire.calls == [f"GET /platform/v1{INBOX}/{KEY}/metadata", f"GET /platform/v1{INBOX}/{KEY}"]
    assert (document.provider_id, document.number, document.sender, document.issued_on, document.received_at) == (
        KEY, "L-4711", "Lieferant KG", date(2026, 12, 20), datetime(2026, 12, 21, 8, 30, tzinfo=UTC))
    assert document.invoices()[0].number == "RE-2026-0107"
    # «Dem Kunden muss darüber informiert werden, wenn invalide E-Rechnungen eingegangen sind».
    assert document.raw["en_16931_compliant"] is False


def test_an_arrival_whose_data_do_not_come_is_not_downloaded():
    """Scaricata, resterebbe segnata come presa."""
    transport, wire = datev(problem(404, "#TIA40020", "Not Found", "1038622"))
    with pytest.raises(ProviderError, match="#TIA40020"):
        run(transport.fetch_received(KEY))
    assert len(wire.seen) == 1


def test_what_has_no_call_never_leaves():
    """Lo scarico segna già la fattura come presa, e una risposta non c'è."""
    transport, wire = datev()
    run(transport.confirm_received(KEY))
    with pytest.raises(NotSupported):
        run(transport.send_response(KEY, "accepted"))
    assert wire.seen == []


# ── il simulatore ──────────────────────────────────────────────────────


def _simulated(scenario: str = "auto", *, clock: Any = None, **extra: Any) -> Any:
    options = {"clock": clock} if clock else {}
    return transport_for_provider("datev", environment="simulator", extra=extra,
                                  wire=simulated_wire("datev", scenario=scenario, **options))


@pytest.mark.parametrize("given", [german, zugferd])
def test_the_simulator_sends_and_then_gives_the_invoice(given):
    transport = _simulated("accepted+late_acceptance")
    result = run(transport.transmit(*given()))
    assert is_simulated_id(result.provider_id)
    assert run(transport.fetch_evidence(result.provider_id)) == []
    assert run(transport.fetch_status(result.provider_id)).status == "pending"
    found = run(transport.fetch_status(result.provider_id))
    assert found.status == "delivered" and found.message == "Spedita da DATEV, canale traffiqx"
    assert found.raw["metadata"]["invoice_number"] == "RE-2026-0107"
    (kept,) = run(transport.fetch_evidence(result.provider_id))
    with zipfile.ZipFile(io.BytesIO(kept.content)) as opened:
        assert [opened.read(name) for name in opened.namelist()] == [given()[0].content]
    assert not any(entry.status >= 400 for entry in simulator_of(transport).log)


def test_the_simulator_refuses_what_datev_would():
    """Il servizio rilegge la richiesta da sé: l'adattatore qui non c'entra."""
    transport = _simulated()
    rendered, _invoice = german()
    place, xml = f"{CLIENT}/outbox/structured-data", ("a.xml", rendered.content, "application/xml")
    view = ("a.pdf", VIEW, "application/pdf")
    asked = [
        ({"data": xml}, 400, "view_component"), ({"data": xml, "view_component": xml}, 400, "application/pdf"),
        ({"data": xml, "view_component": view, "altro": view}, 400, "altro"),
        ({"data": xml, "view_component": ("a.pdf", hybrid(b"<a/>"), "application/pdf")}, 422, "senza allegati"),
        ({"data": ("a.xml", b"<a/>", "application/xml"), "view_component": view}, 422, "fattura"),
        ({"data": xml, "view_component": view, "delivery_params": (None, b'{"preferred_format": "PDF"}',
                                                                   "application/json")}, 400, "preferred_format")]
    for parts, status, said in asked:
        with pytest.raises(ProviderError, match=said) as told:
            run(transport._call("POST", place, files=parts))
        assert told.value.raw["status_code"] == status
    pdf = ("a.pdf", zugferd("extended")[0].content, "application/pdf")
    with pytest.raises(DocumentRejected, match="Extended"):
        run(transport._call("POST", f"{CLIENT}/outbox/zugferd-data", files={"data": pdf}))


def test_the_simulator_waits_for_the_two_headers():
    transport = _simulated()
    headers = transport._access.headers

    def without(name: str) -> Any:
        return lambda token: {key: value for key, value in headers(token).items() if key != name}

    for name in ("X-Datev-Client-ID", "X-App-Display-Name"):
        transport._access.headers = without(name)
        with pytest.raises(ProviderError, match=f"(?i){name}"):
            run(transport.fetch_status(KEY))


@pytest.mark.parametrize(("scenario", "kind"), [
    ("timeout_before", OutcomeUnknown), ("gateway_timeout", OutcomeUnknown), ("unreadable", OutcomeUnknown),
    ("server_error", ProviderUnreachable), ("rate_limited", RateLimited), ("expired_token", CredentialsRejected)])
def test_a_simulated_fault_is_the_error_of_a_true_one(scenario, kind):
    transport = _simulated(scenario)
    with pytest.raises(kind):
        run(transport.transmit(*german()))


def test_a_simulated_lost_answer_is_recovered():
    transport = _simulated("accepted+timeout_after+late_acceptance:1")
    given = german()
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(*given))
    doubt = run(transport.recover(*given))
    assert doubt.state == "unknown" and not doubt.safe_to_resend
    (document,) = simulator_of(transport).documents
    run(transport.fetch_status(document.key))
    found = run(transport.recover(*given))
    assert found.state == "received" and found.result.provider_id == document.key


def test_the_simulator_gives_what_has_arrived():
    transport = _simulated()
    page = run(transport.list_received())
    assert page.documents and not any(one.confirmed for one in page.documents)
    first = page.documents[0].provider_id
    document = run(transport.fetch_received(first))
    assert document.invoices()[0].number == document.number and document.raw["en_16931_compliant"] is True
    seen = {one.provider_id: one.confirmed for one in run(transport.list_received()).documents}
    assert seen[first] is True and sum(seen.values()) == 1
    late = run(transport.list_received(since=simulator_of(transport).now() + timedelta(days=1)))
    assert late.documents == []

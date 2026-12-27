"""Avalara: gli obblighi e il formato in uscita, la risposta di chi compra, i file da conservare, un invio
ripetuto troppo presto.

Contro https://developer.avalara.com/products/e-invoicing/api/ (1.6) e, sotto
https://developer.avalara.com/products/e-invoicing/integration-guides/elr/, enf3558404166902,
getmandates_1, pse9014344707594 e xzy0852591847769, lette il 2026-12-26. L'invio sta in
``tests/test_presets_platforms.py``, la ricezione in ``test_inbox_compliance.py``.
"""
from __future__ import annotations

import asyncio
import json
import warnings
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from test_inbox_compliance import ENTRY, LIVE, SIGN_IN, _avalara, _told

from contract_tools import parts
from einvoice.enums import NotificationType
from einvoice.errors import DocumentRejected, EInvoiceWarning, OutcomeUnknown, ProviderError
from einvoice.formats import get_renderer
from einvoice.mock import MockClock
from einvoice.models import Payment
from einvoice.simulator import simulated_wire, simulator_of
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.adapters.avalara import AvalaraTransport
from wire_tools import ScriptedWire, ok, sale

KEY = ENTRY["id"]
STATUS = f"{LIVE}/documents/{KEY}/status?$include=availableMediaTypes,errorAnalysis"
MONDAY = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
PDF = b"%PDF-1.7\n%%EOF\n"
XML = b"<?xml version='1.0'?><FatturaElettronica versione='FPR12'/>"
#: L'esempio di un evento.
SENT_TO_SDI = {"eventDateTime": "2025-11-06T10:42:33Z", "message": "E-Invoice sent to SDI",
               "responseKey": "IdentificativoSdI", "responseValue": "2865701", "category": "DocumentProcessing"}
#: Un tipo scritto da Avalara: quello d'esempio di un resoconto.
CDAR = ("application/vnd.avalara+xml;documentType=cdar;documentFormat=cii-cfe;version=d22b;direction=in;"
        "documentOrigin=authority;source=authority;target=serviceprovider")


def run(work: Any) -> Any:
    return asyncio.run(work)


def _state(word: str = "Complete", *events: dict[str, Any], **more: Any) -> httpx.Response:
    return ok({"id": KEY, "status": word, "reports": [], "events": list(events), **more})


def _with_files(*kinds: tuple[str, str]) -> httpx.Response:
    return _state(availableMediaTypes=[{"context": context, "mediaType": kind} for context, kind in kinds])


def _file(content: bytes, kind: str = "application/xml") -> httpx.Response:
    return httpx.Response(200, content=content, headers={"Content-Type": kind})


# ── il formato in uscita ───────────────────────────────────────────────────

#: I campi che la specifica vuole sempre, coi valori della scheda.
CARD = {"workflowId": "partner-einvoicing", "dataFormat": "ubl-invoice", "dataFormatVersion": "2.1",
        "countryCode": "FR", "countryMandate": "FR-B2B-PEPPOL"}
CHOSEN = {"outputDataFormat": "ubl-invoice"}


def _french(extra: dict[str, Any] | None = None, *, country: str = "FR", environment: str | None = "production",
            answers: int = 1) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(SIGN_IN, *[ok({"id": KEY}, 201)] * answers)
    named = {} if environment is None else {"environment": environment}
    return transport_for_provider(
        "avalara", wire=wire, client_id="app", client_secret="segreto", country_code=country,
        country_mandate="FR-B2B-PEPPOL", extra=extra or {}, **named), wire


def _metadata(wire: ScriptedWire) -> dict[str, Any]:
    told: dict[str, Any] = json.loads(parts(wire.seen[-1])["metadata"].content)
    return told


@pytest.mark.parametrize("extra, more", [
    ({"output_data_format": "ubl-invoice"}, CHOSEN),
    ({"output_data_format": "ubl-invoice", "output_data_format_version": 2.1},
     {**CHOSEN, "outputDataFormatVersion": "2.1"}),
    # Ciò che chi chiama non dà resta quello della scheda, e ciò che dà vale di più.
    ({"extra_fields": {"metadata": CHOSEN}}, CHOSEN),
    ({"extra_fields": {"metadata": {**CHOSEN, "workflowId": "mio"}}}, {**CHOSEN, "workflowId": "mio"}),
    ({"output_data_format": "altro", "extra_fields": {"metadata": CHOSEN}}, CHOSEN)])
@pytest.mark.parametrize("environment", ["production", "simulator"])
def test_the_format_for_who_receives_travels_beside_the_card(environment, extra, more, recwarn):
    given = json.loads(json.dumps(extra))
    if environment == "simulator":
        transport = transport_for_provider("avalara", environment=environment, country_code="FR",
                                           country_mandate="FR-B2B-PEPPOL", extra=extra)
        assert run(transport.transmit(*sale(renderer="ubl"))).status == "submitted"
    else:
        transport, wire = _french(extra)
        assert run(transport.transmit(*sale(renderer="ubl"))).provider_id == KEY
        assert _metadata(wire) == {**CARD, **more}
    assert extra == given, "la configurazione di chi chiama non cambia"
    assert not [one for one in recwarn if issubclass(one.category, EInvoiceWarning)]


@pytest.mark.parametrize("country, warned", [("FR", True), ("fr", True), ("GB", False)])
def test_who_sends_to_france_is_told_to_choose(country, warned):
    """«For countries where specifying an output document format is required (e.g., France)»."""
    transport, wire = _french(country=country)
    with warnings.catch_warnings(record=True) as told:
        warnings.simplefilter("always")
        run(transport.transmit(*sale(renderer="ubl")))
    assert [("output_data_format" in str(one.message), "mandates('FR')" in str(one.message)) for one in told] == (
        [(True, True)] if warned else [])
    assert _metadata(wire) == {**CARD, "countryCode": country}, "il documento parte com'è"


def test_the_form_of_before_sends_what_was_written(recwarn):
    transport, wire = _french({"extra_fields": {"metadata": CHOSEN}, "sandbox": False}, environment=None)
    run(transport.transmit(*sale(renderer="ubl")))
    assert _metadata(wire) == CHOSEN
    transport, wire = _french({"output_data_format": "ubl-invoice"}, environment=None)
    run(transport.transmit(*sale(renderer="ubl")))
    assert _metadata(wire) == {**CARD, **CHOSEN}, "l'opzione è nuova, e chi la scrive la vuole"
    without = get_transport("hub", TransportConfig(name="avalara", sandbox=False, wire=ScriptedWire(), extra={
        "client_id": "app", "client_secret": "segreto"}))
    with pytest.raises(ProviderError, match="country_code"):
        run(without.transmit(*sale(renderer="ubl")))


# ── gli obblighi ───────────────────────────────────────────────────────────


def _mandate(name: str = "FR-B2B-PEPPOL", **more: Any) -> dict[str, Any]:
    return {"mandateId": name, "countryMandate": name, "countryCode": name[:2], "outputDataFormats": [], **more}


def _mandates(*found: Any, link: str | None = "") -> httpx.Response:
    return ok({"@recordsetCount": str(len(found)), "@nextLink": link, "value": list(found)})


def test_the_mandates_of_a_country_are_asked_as_the_guide_does():
    """https://developer.avalara.com/products/e-invoicing/integration-guides/elr/getmandates_1/"""
    french = _mandate(outputDataFormats=[{"format": "ubl-invoice", "versions": ["2.1"]}])
    transport, wire = _avalara(_mandates(french, link=None), _mandates())
    assert run(transport.mandates("fr")) == [french] and run(transport.mandates()) == []
    asked, everything = wire.seen[1:]
    assert (asked.method, asked.url.raw_path) == ("GET", b"/einvoicing/mandates?%24filter=countryCode%20eq%20FR")
    assert str(everything.url) == f"{LIVE}/mandates" and everything.headers["avalara-version"] == "1.6"


def test_the_mandates_go_on_while_there_is_a_next_link():
    one, two, three = _mandate("AU-B2G-PEPPOL"), _mandate("DE-B2G-PEPPOL"), _mandate("DE-B2G-XRECHNUNG")
    transport, wire = _avalara(_mandates(one, two, link="avanti"), _mandates(two, three, link="avanti"), _mandates())
    assert run(transport.mandates()) == [one, two, three]
    assert [str(asked.url).rpartition("/")[2] for asked in wire.seen[1:]] == [
        "mandates", "mandates?%24skip=2", "mandates?%24skip=3"]


@pytest.mark.parametrize("answers, said", [
    ((ok({}),), "elenco degli obblighi"), ((ok({"value": {"mandateId": "x"}}),), "elenco degli obblighi"),
    ((_mandates(_mandate(), link="avanti"), _mandates(_mandate(), link="avanti")), "si ripete"),
    ((_mandates(5, link="avanti"),), "si ripete"), ((ok({"Message": "Forbidden"}, 403),), "403"),
    ((httpx.Response(200, content=b"<!doctype html><html><body>Login</body></html>"),), "pagina web")])
def test_a_list_of_mandates_is_whole_or_an_error(answers, said):
    transport, wire = _avalara(*answers)
    with pytest.raises(ProviderError, match=said):
        run(transport.mandates("FR"))
    assert len(wire.seen) == 1 + len(answers)


def test_the_simulator_lists_its_mandates():
    transport = transport_for_provider("avalara", environment="simulator", country_code="pl",
                                       country_mandate="PL-B2B-EINVOICE")
    everything, (polish,), (french,) = (run(transport.mandates(country)) for country in ("", "PL", "FR"))
    assert polish in everything and french in everything and len(everything) == 5
    assert (polish["mandateId"], polish["outputDataFormats"]) == ("PL-B2B-EINVOICE", [])
    assert [one["format"] for one in french["outputDataFormats"]] == ["ubl-invoice", "ubl-creditnote"]
    assert run(transport.mandates("XX")) == [] and run(transport.check_access()) is True
    for query, names in (("$filter=mandateId contains B2G", ["AU-B2G-PEPPOL"]), ("$skip=4", ["PL-B2B-EINVOICE"]),
                         ("$filter=mandateId eq B2G", []),
                         ("$filter=countryMandate eq 'GB-B2B-PEPPOL'", ["GB-B2B-PEPPOL"]), ("$skip=x&$top=9", [
                             one["mandateId"] for one in everything])):
        found = run(transport._call("GET", f"/mandates?{query}"))["value"]
        assert [one["mandateId"] for one in found] == names
    for wrong in ("country gt 5", "nome eq x"):
        with pytest.raises(ProviderError, match="400"):
            run(transport._call("GET", f"/mandates?$filter={wrong}"))


# ── un invio ripetuto ──────────────────────────────────────────────────────


def test_a_submission_still_in_the_making_is_not_a_refusal():
    """409: «A submission with this Idempotency-Key is still being processed. Retry after a short delay.»"""
    busy = ok({"type": "https://developer.avalara.com/errors/idempotency-key-in-use", "status": 409,
               "title": "Idempotency-Key is already being processed"}, 409)
    transport, wire = _avalara(busy, ok({"id": KEY}, 201, **{"Idempotent-Replayed": "true"}))
    with pytest.raises(OutcomeUnknown, match="già in lavorazione") as unknown:
        run(transport.transmit(*sale(renderer="ubl")))
    assert not isinstance(unknown.value, DocumentRejected) and unknown.value.raw["status_code"] == 409
    assert run(transport.transmit(*sale(renderer="ubl"))).provider_id == KEY
    keys = {request.headers["idempotency-key"] for request in wire.seen[1:]}
    assert len(keys) == 1, "lo stesso documento ha la stessa chiave"


@pytest.mark.parametrize("status, told", [
    (400, {"StatusCode": "400", "Message": "Failed to parse document"}),
    (422, {"title": "Idempotency-Key reused with a different document", "status": 422})])
def test_a_refusal_stays_a_refusal(status, told):
    transport, _wire = _avalara(ok(told, status))
    with pytest.raises(DocumentRejected):
        run(transport.transmit(*sale(renderer="ubl")))


# ── lo stato ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("word, answer, status, shown", [
    ("Complete", "Approved", "accepted", "Approved"), ("Complete", "Fully Paid", "accepted", "Fully Paid"),
    ("Complete", "Rejected", "rejected", "Rejected"), ("Complete", "Taken Charge", "delivered", "Complete"),
    # Può dirlo l'autorità, e una fattura accettata lo è da chi compra.
    ("Complete", "Accepted", "delivered", "Complete"), ("Complete", "Validated", "delivered", "Complete"),
    ("Complete", None, "delivered", "Complete"), ("Complete", {"a": 1}, "delivered", "Complete"),
    ("Pending", "Approved", "pending", "Pending"), ("Error", "Approved", "rejected", "Error"),
    # Le parole d'esempio di ``supportedDocumentStatuses``, al posto dello stato.
    ("Fully Paid", "Approved", "accepted", "Fully Paid"), ("Approved", None, "accepted", "Approved"),
    ("Taken Charge", None, "delivered", "Taken Charge"), ("Archived", "Approved", "unknown", "Archived"),
])
def test_who_buys_has_the_last_word(word, answer, status, shown):
    transport, _wire = _avalara(_state(word, businessStatus=answer))
    found = run(transport.fetch_status(KEY))
    assert (found.status, found.sdi_status) == (status, shown)


@pytest.mark.parametrize("events, sdi_id, message", [
    ((SENT_TO_SDI, {"message": "Delivered", "responseKey": None, "responseValue": None}), "2865701",
     "E-Invoice sent to SDI; Delivered"),
    (({"message": "Sent", "responseKey": "UUID", "responseValue": "9f"},), None, "Sent"), ((), None, None),
    ((5, {"responseKey": "IdentificativoSdI"}, {"responseKey": "IdentificativoSdI", "responseValue": 77}), "77", None),
])
def test_the_events_carry_the_identifier_of_sdi(events, sdi_id, message):
    """«Store all events[].responseKey and responseValue values.»"""
    transport, wire = _avalara(_state("Complete", *events))
    found = run(transport.fetch_status(KEY))
    assert (found.sdi_id, found.message) == (sdi_id, message) and found.raw["events"] == list(events)
    assert str(wire.seen[-1].url) == STATUS


@pytest.mark.parametrize("events, analysis, message", [
    (({"message": "BR-CO-15"},), {"summary": "Totali sbagliati"}, "BR-CO-15"),
    ((), {"summary": "Totali sbagliati"}, "Totali sbagliati"), ((), None, None), ((), {}, None), ((), "x", None)])
def test_the_analysis_speaks_when_the_events_are_silent(events, analysis, message):
    """«Present but returned as null when analysis has been requested but is not yet available»."""
    transport, _wire = _avalara(_state("Error", *events, errorAnalysis=analysis))
    found = run(transport.fetch_status(KEY))
    assert (found.status, found.message, found.raw["errorAnalysis"]) == ("rejected", message, analysis)


@pytest.mark.parametrize("answer, kind, positive", [
    ("Rejected", NotificationType.CUSTOMER_OUTCOME, False), ("Approved", NotificationType.DELIVERED, True),
    (None, NotificationType.DELIVERED, True)])
def test_a_notice_of_a_refusal_is_not_a_delivery(answer, kind, positive):
    """L'avviso porta gli stessi campi dell'elenco, ``businessStatus`` compreso."""
    transport, _wire = _avalara()
    payload = _told(flow="out")
    payload["items"][0]["message"]["businessStatus"] = answer
    told = transport.parse_notification(payload)
    assert (told.type, told.positive) == (kind, positive)
    payload["items"][0]["message"]["status"] = "Error"
    assert transport.parse_notification(payload).type == NotificationType.REJECTED, "non è mai arrivata a chi compra"


# ── i file da conservare ───────────────────────────────────────────────────


def test_every_written_file_is_asked_with_its_type():
    """«Download all available media types, except UBL.»"""
    transport, wire = _avalara(
        _with_files(("INPUT", "application/vnd.oasis.ubl+xml"), ("OUTPUT", "application/xml"),
                    ("OUTPUT", "application/pdf"), ("OUTPUT", CDAR), ("OUTPUT", "application/pdf")),
        _file(XML), _file(PDF, "application/pdf"), _file(b"<rsm:CrossDomainAcknowledgementAndResponse/>"))
    proofs = run(transport.fetch_evidence(KEY))
    asked, *files = wire.seen[1:]
    assert str(asked.url) == STATUS
    assert [str(one.url) for one in files] == [f"{LIVE}/documents/{KEY}/$download"] * 3
    assert [one.headers["accept"] for one in files] == ["application/xml", "application/pdf", CDAR]
    assert {one.headers["avalara-version"] for one in wire.seen[1:]} == {"1.6"}
    assert [(one.filename, one.raw["mediaType"]) for one in proofs] == [
        (f"{KEY}_1.xml", "application/xml"), (f"{KEY}_2.pdf", "application/pdf"), (f"{KEY}_3.xml", CDAR)]
    assert [one.content for one in proofs[:2]] == [XML, PDF]
    assert {(one.kind, one.provider_id, one.environment) for one in proofs} == {("original", KEY, "production")}


@pytest.mark.parametrize("kind, content, suffix", [
    ("application/json", b'{"irn": "35054cc"}', ".json"), ("image/png", b"\x89PNG\r\n\x1a\n", ".png"),
    ("application/zip", b"PK\x03\x04", ".zip"), ("text/html; charset=utf-8", b"<html><body>Fatura</body></html>", ".html")])
def test_a_file_is_not_always_an_xml(kind, content, suffix):
    """«Retrieve formats such as XML, JSON, PDF, or ZIP, depending on the mandate.»"""
    transport, _wire = _avalara(_with_files(("OUTPUT", kind)), _file(content, kind))
    (proof,) = run(transport.fetch_evidence(KEY))
    assert proof.content == content and proof.filename == f"{KEY}_1{suffix}"


@pytest.mark.parametrize("told", [_with_files(), _with_files(("INPUT", "application/vnd.oasis.ubl+xml"))])
def test_nothing_is_written_yet(told):
    transport, wire = _avalara(told)
    assert run(transport.fetch_evidence(KEY)) == [] and len(wire.seen) == 2


@pytest.mark.parametrize("told, said", [
    (_state(), "elenco dei file"), (_state(availableMediaTypes="application/xml"), "elenco dei file"),
    (_state(availableMediaTypes=[5]), "elenco dei file"), (_state(availableMediaTypes=[{}]), "elenco dei file"),
    (_with_files(("OUTPUT", "application/xml\r\nX-Altro: 1")), "elenco dei file"),
    (_with_files(("OUTPUT", "application/però")), "elenco dei file"),
    (_file(b"<!doctype html><html><body>Maintenance</body></html>", "text/html"), "pagina web")])
def test_a_list_that_cannot_be_read_is_not_an_empty_one(told, said):
    transport, wire = _avalara(told)
    with pytest.raises(ProviderError, match=said):
        run(transport.fetch_evidence(KEY))
    assert len(wire.seen) == 2, "nessun file chiesto"


@pytest.mark.parametrize("answer, said", [
    (_file(b"<!doctype html><html><body>Maintenance</body></html>", "text/html"), "pagina web"),
    (ok({"error": "404", "message": "The requested media type has not been generated yet or is unavailable."}, 404),
     "404"),
    (ok({"error": "406", "message": "Incorrect Accept header."}, 406), "406")])
def test_a_missing_file_does_not_pass_in_silence(answer, said):
    """Chi conserva la prima metà crederebbe di avere tutto."""
    transport, _wire = _avalara(
        _with_files(("OUTPUT", "application/xml"), ("OUTPUT", "application/pdf")), _file(XML), answer)
    with pytest.raises(ProviderError, match=said):
        run(transport.fetch_evidence(KEY))


# ── la forma della 0.12, e il simulatore ───────────────────────────────────


def test_who_wrote_it_before_has_the_same_adapter():
    wire = ScriptedWire(SIGN_IN, ok({}), _state(businessStatus="Approved"))
    transport = get_transport("hub", TransportConfig(
        name="avalara", sandbox=False, wire=wire, extra={
            "client_id": "app", "client_secret": "segreto", "country_code": "GB", "country_mandate": "GB-B2B-PEPPOL"}))
    assert isinstance(transport, AvalaraTransport)
    sent = run(transport.transmit(*sale(renderer="ubl")))
    assert (sent.status, sent.provider_id) == ("submitted", None), "come allora"
    assert run(transport.fetch_status(KEY)).status == "accepted"


def _simulated(scenario: str = "auto") -> tuple[Any, Any, MockClock]:
    """L'adattatore, una fattura già mandata e l'orologio della rete."""
    invoice = replace(sale(renderer="ubl")[1], payments=[Payment(due_date=date(2027, 1, 25))])
    clock = MockClock(MONDAY)
    wire = simulated_wire("avalara", scenario=scenario, clock=clock)
    transport = transport_for_provider("avalara", environment="simulator", wire=wire, country_code="IT",
                                       country_mandate="IT-B2B-SDI")
    return transport, run(transport.transmit(get_renderer("ubl").render(invoice), invoice)), clock


@pytest.mark.parametrize("scenario, status, word, files", [
    ("delivered", "delivered", "Complete", 2), ("accepted", "accepted", "Approved", 2),
    ("refused", "rejected", "Rejected", 2), ("rejected", "rejected", "Error", 0)])
def test_every_outcome_in_the_simulator(scenario, status, word, files):
    transport, sent, clock = _simulated(scenario)
    clock.advance(timedelta(days=30))
    found = run(transport.fetch_status(sent.provider_id))
    assert (found.status, found.sdi_status) == (status, word)
    proofs = run(transport.fetch_evidence(sent.provider_id))
    assert [one.raw["mediaType"] for one in proofs] == ["application/xml", "application/pdf"][:files]
    analysis = found.raw.get("errorAnalysis")
    assert (analysis["summary"] in found.message) if word == "Error" else analysis is None
    hooks = simulator_of(transport).webhooks()
    assert {hook.payload["items"][0]["eventName"] for hook in hooks} == {"statusChange"}
    told = [transport.parse_notification(hook.payload) for hook in hooks]
    assert told[-1].positive is (status != "rejected")
    assert (told[-1].type == NotificationType.CUSTOMER_OUTCOME) is (scenario == "refused")


def test_a_received_invoice_has_its_files_too():
    transport, _sent, _clock = _simulated()
    arrival = simulator_of(transport).arrivals[0]
    proofs = run(transport.fetch_evidence(arrival.key))
    assert [one.raw["mediaType"] for one in proofs] == [
        "application/vnd.oasis.ubl+xml", "application/xml", "application/pdf"]
    assert run(transport.fetch_received(arrival.key)).content == proofs[0].content == arrival.content


def test_the_simulator_refuses_a_type_it_does_not_have():
    transport, sent, _clock = _simulated("late_acceptance")
    for kind, status in (("application/xml", 404), ("text/csv", 406)):
        with pytest.raises(ProviderError) as told:
            run(transport._file(f"/documents/{sent.provider_id}/$download", "", kind))
        assert told.value.raw["status_code"] == status
    with pytest.raises(ProviderError, match="404"):
        run(transport.fetch_evidence("sconosciuto"))


def test_the_state_carries_only_the_fields_that_are_asked():
    """«Each requested field is added to the response only when present in this parameter»."""
    transport, sent, _clock = _simulated("rejected")
    for query, more in (("", set()), ("?$include=errorAnalysis", {"errorAnalysis"}),
                        ("?$include=availableMediaTypes,altro", {"availableMediaTypes"})):
        told = run(transport._call("GET", f"/documents/{sent.provider_id}/status{query}"))
        assert set(told) == {"id", "status", "reports", "events", *more}


def test_the_files_arrive_with_the_state():
    transport, sent, _clock = _simulated("late_acceptance")
    assert run(transport.fetch_evidence(sent.provider_id)) == []
    # Chiedere l'elenco dei file è già una lettura dello stato, e lo scenario ne fa aspettare due.
    states = [run(transport.fetch_status(sent.provider_id)).status for _ in range(2)]
    assert states == ["pending", "delivered"]
    assert len(run(transport.fetch_evidence(sent.provider_id))) == 2


def test_the_ubl_that_left_is_kept_by_who_sent_it():
    transport, sent, _clock = _simulated()
    answer = run(transport._file(f"/documents/{sent.provider_id}/$download", "", "application/vnd.oasis.ubl+xml"))
    assert answer["_content"] == simulator_of(transport).documents[0].content

"""Exact Online dopo la creazione: il confronto, la stampa, gli errori, le risposte perse, lo stato, il documento.

Fonte: https://start.exactonline.nl/docs/HlpRestAPIResources.aspx, letta il 2026-12-26 (``SalesInvoiceSalesInvoices``,
``SalesInvoicePrintedSalesInvoices``, ``DocumentsDocuments``, ``DocumentsDocumentAttachments``). La richiesta che crea la
fattura è in ``test_adapter_exact.py``.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from test_adapter_exact import (
    ATTACHMENTS,
    BOOK,
    BOOKED,
    CARD,
    CREATE,
    CUSTOMERS,
    DIVISIONS,
    DOCUMENTS,
    FIND,
    HOST,
    INVOICE,
    INVOICES,
    LINES,
    OPENED,
    PRINT,
    SENT,
    VAT_CODES,
    WRITTEN,
    WRITTEN_LINES,
    XML,
    account,
    bill,
    exact,
    invoices,
    listed,
    questions,
    run,
    sent,
)

from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderError,
    RateLimited,
    SandboxUnavailable,
)
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.adapters.exact import ExactTransport
from wire_tools import ScriptedWire, lost, ok

ONE = f"{INVOICES}(guid'{INVOICE}')"
CHANGE, REMOVE = f"PUT {ONE}", f"DELETE {ONE}"


#: Ciò che risponde un sito in manutenzione, col codice di un sì.
PAGE = httpx.Response(200, text="<!DOCTYPE html><html><body>Onderhoud</body></html>",
                      headers={"Content-Type": "text/html"})


def _error(message: str, status: int = 500) -> httpx.Response:
    """La forma di OData v2: ``error.message.value``."""
    return ok({"error": {"code": "", "message": {"lang": "", "value": message}}}, status)


def _found(*searches: Any, states: tuple[Any, ...] = (OPENED, BOOKED)) -> Callable[[httpx.Request], httpx.Response]:
    """Ogni ricerca per numero e data trova il prossimo di ``searches``; per identificativo, il prossimo di ``states``."""
    left, known = list(searches), invoices(*states)

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.params["$filter"].startswith("InvoiceID eq "):
            return known(request)
        answer = left.pop(0) if len(left) > 1 else left[0]
        return listed(*answer) if isinstance(answer, list) else answer(request) if callable(answer) else answer
    return reply


def _transmit(changed: dict[str, Any], **extra: Any) -> tuple[Any, ScriptedWire]:
    transport, wire = exact(changed, **extra)
    return run(transport.transmit(*bill())), wire


# ── il confronto ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(("changed", "named"), [
    ({"AmountFC": 1258.5}, "il totale (1258.50 invece di 1258.49)"), ({"AmountFC": None}, "il totale (illeggibile"),
    ({"AmountFCExclVat": 1050}, "l'imponibile (1050.00 invece di 1049.99)"), ({"VATAmountFC": 208.51}, "l'IVA (208.51"),
    ({"Currency": "USD"}, "la valuta"), ({"DueDate": "/Date(1798761600000)/"}, "la scadenza"),
    ({"DueDate": None}, "la scadenza"), ({"Description": "Ref. 14700003 (2026"}, "la descrizione"),
    ({"YourRef": None}, "il riferimento del cliente"), ({"InvoiceTo": BOOK}, "il cliente"),
    ({"InvoiceNumber": 14700004}, "il numero"), ({"InvoiceNumber": None}, "il numero")])
def test_an_open_invoice_that_is_another_one_is_never_printed(changed, named):
    result, wire = _transmit({FIND: invoices({**OPENED, **changed})})
    assert PRINT not in wire.calls and wire.calls.count(CREATE) == 1 and not {CHANGE, REMOVE} & set(wire.calls)
    assert len(result.raw["differences"]) == 1 and result.raw["differences"][0].startswith(named)
    assert (result.status, result.provider_id, result.resumable) == ("error", INVOICE, True)
    assert "resend" in result.message


@pytest.mark.parametrize(("changed", "named"), [
    ({"AmountFC": 99.98}, "l'importo della riga 2 (99.98 invece di 99.99)"),
    ({"VATAmountFC": 8.99}, "l'IVA della riga 2 (8.99 invece di 9.00)"), ({"Quantity": 4}, "la quantità della riga 2"),
    ({"UnitPrice": 33.34}, "il prezzo della riga 2"), ({"Description": "Hand"}, "la descrizione della riga 2")])
def test_every_line_is_compared(changed, named):
    result, wire = _transmit({LINES: [WRITTEN_LINES[0], {**WRITTEN_LINES[1], **changed}]})
    assert result.raw["differences"] == [named] and PRINT not in wire.calls


def test_a_missing_line_is_seen_and_their_order_does_not_count():
    result, _wire = _transmit({LINES: WRITTEN_LINES[:1]})
    assert result.raw["differences"] == ["le righe (1 invece di 2)"]
    noisy = {**WRITTEN_LINES[0], "Quantity": 10.00000000001}
    assert _transmit({LINES: [WRITTEN_LINES[1], noisy]})[0].status == "submitted"


@pytest.mark.parametrize("answer", [lost(), httpx.Response(500), ok({}), httpx.Response(401)])
def test_an_invoice_that_cannot_be_compared_stays_open_and_keeps_its_identifier(answer):
    for changed in ({LINES: answer}, {FIND: invoices(answer)}):
        result, wire = _transmit(changed)
        assert (result.status, result.provider_id, result.resumable) == ("error", INVOICE, True)
        assert "non si è potuta confrontare" in result.message and ".." not in result.message.replace("...", "")
        assert PRINT not in wire.calls and result.raw["compare_error"]


# ── la creazione che non riesce ────────────────────────────────────────────


@pytest.mark.parametrize("answer", [
    lost(), lost(httpx.RemoteProtocolError), httpx.Response(504), httpx.Response(500), ok({}, 201),
    httpx.Response(200, text="<html>")])
def test_a_lost_invoice_is_looked_for_and_never_created_twice(answer, no_waiting):
    transport, wire = exact({CREATE: answer, FIND: _found([], [OPENED])})
    with pytest.raises(OutcomeUnknown) as stopped:
        run(transport.transmit(*bill()))
    assert wire.calls.count(CREATE) == 1 and no_waiting == []
    result = run(transport.resend(*bill(), raw=stopped.value.raw))
    assert (result.status, result.provider_id, result.transmitted) == ("submitted", INVOICE, XML)
    assert wire.calls.count(CREATE) == wire.calls.count(PRINT) == 1


def test_an_answer_without_an_identifier_is_not_a_yes():
    transport, _wire = exact({CREATE: ok({"d": {"InvoiceNumber": 14700003}}, 201)})
    with pytest.raises(OutcomeUnknown, match="non porta l'identificativo della fattura"):
        run(transport.transmit(*bill()))


def test_what_exact_refuses_is_told_with_its_words():
    """Un 500 col motivo è un rifiuto. Prima di dirlo si guarda se la fattura c'è."""
    transport, wire = exact({CREATE: _error("Verplicht: Kostenplaats"), FIND: _found([])})
    with pytest.raises(DocumentRejected, match="Verplicht: Kostenplaats"):
        run(transport.transmit(*bill()))
    assert wire.calls[-2:] == [CREATE, FIND] and wire.calls.count(CREATE) == 1


def test_an_error_after_which_the_invoice_is_there_is_not_a_refusal():
    result, wire = _transmit({CREATE: _error("Time-out"), FIND: _found([], [OPENED])})
    assert result.status == "submitted" and wire.calls.count(CREATE) == wire.calls.count(PRINT) == 1


@pytest.mark.parametrize(("second", "told"), [
    (lost(), "non si è potuto guardare"), (ok({}), "non si è potuto guardare"),
    ([OPENED, {**OPENED, "InvoiceID": BOOK}], "più d'una"), ([{**OPENED, "InvoiceID": None}], "non si è potuto guardare")])
def test_an_error_nobody_can_explain_is_an_unknown_outcome(second, told):
    transport, wire = exact({CREATE: _error("Time-out"), FIND: _found([], second)})
    with pytest.raises(OutcomeUnknown, match=told):
        run(transport.transmit(*bill()))
    assert wire.calls.count(CREATE) == 1 and PRINT not in wire.calls


def test_an_expired_token_is_told_and_its_value_is_not():
    """Vale dieci minuti, e lo rinnova chi chiama: qui non si riprova."""
    transport, wire = exact({DIVISIONS: _error("The token gettone is expired", 401)})
    with pytest.raises(CredentialsRejected) as stopped:
        run(transport.transmit(*bill()))
    assert "gettone" not in f"{stopped.value} {stopped.value.raw}" and len(wire.calls) == 1


@pytest.mark.parametrize(("headers", "wait"), [
    ({"X_RateLimit_Minutely_Remaining": "0"}, 60), ({"Retry_After": "7"}, 7), ({"X_RateLimit_Remaining": "0"}, None)])
@pytest.mark.parametrize("path", [VAT_CODES, CREATE])
def test_who_is_told_to_wait_does_not_insist(path, headers, wait, no_waiting):
    """Il limite è al minuto; quello del giorno non dice quando finisce."""
    transport, wire = exact({path: ok({}, 429, **headers)})
    with pytest.raises(RateLimited) as stopped:
        run(transport.transmit(*bill()))
    assert stopped.value.retry_after == wait and wire.calls.count(path) == 1 and no_waiting == []


# ── la stampa ──────────────────────────────────────────────────────────────

STILL_OPEN = {FIND: invoices(OPENED)}


@pytest.mark.parametrize(("answer", "status", "told"), [
    (lost(), "unknown", "non si sa se è registrata"), (httpx.Response(504), "unknown", "non si sa se è registrata"),
    (httpx.Response(500), "unknown", "non si sa se è registrata"),
    (_error("Geen lay-out."), "error", "non è registrata: Geen lay-out. Riprenderla"),
    (_error("Forbidden", 403), "error", "non è registrata"), (ok({}, 429), "error", "non è registrata"),
    (ok({"d": {"DocumentCreationError": "Lay-out"}}, 201), "error", "non è registrata: Lay-out. Riprenderla"),
    (httpx.Response(200, text="<html>"), "error", "la risposta non si legge")])
def test_an_invoice_that_is_not_printed_stays_open_and_keeps_its_identifier(answer, status, told):
    result, wire = _transmit({PRINT: answer, **STILL_OPEN})
    assert (result.status, result.provider_id, result.resumable) == (status, INVOICE, True)
    assert told in result.message and "resend" in result.message and result.transmitted is None
    assert wire.calls.count(CREATE) == wire.calls.count(PRINT) == 1


def test_nobody_knows_what_happened_when_the_answer_and_the_state_are_both_lost():
    result, _wire = _transmit({PRINT: httpx.Response(200, text="<html>"), FIND: invoices(OPENED, lost())})
    assert (result.status, result.resumable) == ("unknown", True) and "non si sa se è registrata" in result.message


def _printed(answer: dict[str, Any], **extra: Any) -> Any:
    result, wire = _transmit({PRINT: ok({"d": {"InvoiceID": INVOICE, "Document": SENT["Document"], **answer}}, 201)}, **extra)
    assert wire.calls.count(PRINT) == 1 and result.resumable is False and result.transmitted == XML
    return result


DONE = {"DocumentCreationSuccess": SENT["DocumentCreationSuccess"]}


@pytest.mark.parametrize(("answer", "told"), [
    ({**DONE, "PeppolCreationError": "Ontvanger onbekend."}, "non è partita: Ontvanger onbekend. Una fattura registrata"),
    (DONE, "non conferma di averla mandata"), ({**DONE, "EmailCreationSuccess": "Verzonden"}, "non conferma")])
def test_a_booked_invoice_that_did_not_leave_is_an_error(answer, told):
    """È registrata, e da qui non si può rimandare: il documento da conservare c'è lo stesso."""
    result = _printed(answer)
    assert result.status == "error" and told in result.message and "rimediare in Exact" in result.message


@pytest.mark.parametrize(("way", "answer", "told"), [
    ("email", {"EmailCreationSuccess": "Verzonden"}, "mandata per email"),
    ("postbox", {"PostboxMessageCreationSuccess": "Verzonden"}, "alla casella del cliente"),
    ("account", {"EmailCreationSuccess": "Verzonden"}, "nel modo scritto nella scheda del cliente"),
    ("account", {}, "non è stata mandata: consegnarla al cliente"), ("none", {}, "consegnarla al cliente")])
def test_every_way_has_its_confirmation(way, answer, told):
    result = _printed({**DONE, **answer}, send_via=way)
    assert result.status == "submitted" and told in result.message


def test_an_error_with_the_invoice_booked_is_told_and_is_not_repeated():
    result, wire = _transmit({PRINT: _error("Peppol: time-out"), DOCUMENTS: [{"ID": SENT["Document"]}]})
    assert (result.status, result.resumable) == ("error", False) and "Exact dice: Peppol: time-out" in result.message
    assert wire.calls.count(PRINT) == 1 and result.transmitted == XML


def test_an_answer_that_says_nothing_of_peppol_is_not_a_lost_one():
    result, _wire = _transmit({PRINT: ok({"d": {"InvoiceID": INVOICE}}, 201), DOCUMENTS: [{"ID": SENT["Document"]}]})
    assert (result.status, result.resumable) == ("error", False) and "non conferma" in result.message


@pytest.mark.parametrize("answer", [httpx.Response(200, text="<html>"), ok({}, 201)])
def test_a_lost_confirmation_is_told_as_recover_tells_it(answer):
    changed = {PRINT: answer, DOCUMENTS: [{"ID": SENT["Document"]}]}
    result, wire = _transmit(changed)
    assert (result.status, result.resumable, result.transmitted) == ("submitted", False, XML)
    assert "si è persa" in result.message
    assert questions(wire, DOCUMENTS) == [f"FinancialTransactionEntryID eq guid'{INVOICE}'"]
    transport, _wire = exact({**changed, FIND: _found([BOOKED])})
    found = run(transport.recover(*bill())).result
    assert (found.status, found.message) == (result.status, result.message)


@pytest.mark.parametrize(("changed", "named"), [
    ({"InvoiceNumber": 14700009}, "il numero"), ({"InvoiceDate": "/Date(1798329600000)/"}, "la data"),
    ({"AmountFC": 1258.5}, "il totale"), ({"DueDate": "/Date(1800921600000)/"}, "la scadenza")])
def test_an_invoice_booked_otherwise_is_told(changed, named):
    result, _wire = _transmit({FIND: invoices(OPENED, {**BOOKED, **changed})})
    assert (result.status, result.resumable) == ("error", False)
    assert "l'ha registrata diversa" in result.message and result.raw["differences"][0].startswith(named)


def test_a_booked_invoice_that_cannot_be_read_again_is_not_a_failure():
    result, _wire = _transmit({FIND: invoices(OPENED, lost())})
    assert (result.status, result.resumable, result.transmitted) == ("submitted", False, XML)
    assert "Non si è potuta rileggere" in result.message


# ── il numero che arriva dopo ──────────────────────────────────────────────


def test_where_the_number_comes_with_the_print_it_has_to_be_accepted():
    """«Assigned at entry or at printing depending on setting»."""
    unnumbered = {FIND: invoices({**OPENED, "InvoiceNumber": None}, {**BOOKED, "InvoiceNumber": 14700008})}
    result, wire = _transmit(unnumbered)
    assert "le darà il numero solo quando la registra" in result.message and PRINT not in wire.calls
    unnumbered = {FIND: invoices({**OPENED, "InvoiceNumber": None}, {**BOOKED, "InvoiceNumber": 14700008})}
    result, _wire = _transmit(unnumbered, accept_number=True)
    assert (result.status, result.raw["InvoiceNumber"]) == ("submitted", 14700008)


def test_an_invoice_is_given_the_number_of_exact_and_goes_on():
    """Il numero nuovo va anche nella descrizione, da cui la fattura si ritrova."""
    other = {**OPENED, "InvoiceNumber": 14700004}
    renamed = {**other, "Description": "Ref. 14700004 (2026-12-01)"}
    transport, wire = exact({FIND: invoices(other, other, other, renamed, {**renamed, "Status": 50}),
                             CHANGE: httpx.Response(204)})
    result = run(transport.transmit(*bill()))
    assert "le ha dato un altro numero" in result.message and result.raw["InvoiceNumber"] == 14700004
    result = run(transport.resend(*bill(number="14700004"), raw=result.raw))
    assert sent(wire, CHANGE) == {"Description": "Ref. 14700004 (2026-12-01)"}
    assert (result.status, result.raw["InvoiceNumber"], result.transmitted) == ("submitted", 14700004, XML)
    assert [wire.calls.count(call) for call in (CREATE, CHANGE, PRINT)] == [1, 1, 1]


def test_the_description_is_not_changed_on_an_invoice_that_is_another():
    other = {**OPENED, "Description": "Ref. 14700009 (2026-12-01)", "AmountFC": 1}
    transport, wire = exact({FIND: invoices(other)})
    result = run(transport.resend(*bill(), raw={"InvoiceID": INVOICE}))
    assert len(result.raw["differences"]) == 2 and not {CHANGE, PRINT, CREATE} & set(wire.calls)


@pytest.mark.parametrize("answer", [lost(), _error("Description"), httpx.Response(404)])
def test_a_description_that_does_not_change_leaves_the_invoice_open(answer):
    transport, wire = exact({FIND: invoices({**OPENED, "Description": "Ref. 1 (2026-12-01)"}), CHANGE: answer})
    result = run(transport.resend(*bill(), raw={"InvoiceID": INVOICE}))
    assert (result.status, result.provider_id, result.resumable) == ("error", INVOICE, True) and PRINT not in wire.calls


# ── cercare una fattura, riprenderla, eliminarla ───────────────────────────


@pytest.mark.parametrize(("found", "state", "resumable"), [
    ([], "not_received", None), ([OPENED], "received", True), ([{**OPENED, "Status": 10}], "received", True),
    ([BOOKED], "received", False), ([OPENED, {**OPENED, "InvoiceID": BOOK}], "unknown", None),
    ([{**OPENED, "Type": 8021}], "not_received", None),
    ([{**OPENED, "Description": "Ref. 14700003 (2025-12-01)"}], "not_received", None)])
def test_an_invoice_is_found_by_the_reference_written_on_it(found, state, resumable):
    transport, wire = exact({FIND: _found(found), DOCUMENTS: [{"ID": SENT["Document"]}]})
    recovery = run(transport.recover(*bill()))
    assert recovery.state == state and (recovery.result.resumable if recovery.result else None) is resumable
    assert (WRITTEN in wire.calls) is (resumable is False)            # il documento c'è solo quando è registrata


def test_what_the_print_said_is_kept_when_the_result_is_given_back():
    transport, wire = exact({FIND: invoices(BOOKED)})
    raw = {**BOOKED, **SENT, "PeppolCreationSuccess": None, "PeppolCreationError": "Ontvanger onbekend"}
    found = run(transport.recover(*bill(), raw=raw)).result
    assert found.status == "error" and "Ontvanger onbekend" in found.message
    assert questions(wire, FIND) == [f"InvoiceID eq guid'{INVOICE}'"] and DOCUMENTS not in wire.calls


@pytest.mark.parametrize(("found", "calls"), [([], (1, 1)), ([OPENED], (0, 1)), ([BOOKED], (0, 0))])
def test_resend_goes_on_from_where_it_stopped(found, calls):
    transport, wire = exact({FIND: _found(found), DOCUMENTS: [{"ID": SENT["Document"]}]})
    result = run(transport.resend(*bill()))
    assert (result.status, result.provider_id, result.transmitted) == ("submitted", INVOICE, XML)
    assert (wire.calls.count(CREATE), wire.calls.count(PRINT)) == calls


def test_resend_looks_at_whose_invoice_it_is():
    """In Exact la si può essere intestata a un altro."""
    transport, wire = exact({FIND: _found([OPENED]), CUSTOMERS: [{**CARD, "VATNumber": "NL123456782B12", "Name": "Altro"}]})
    result = run(transport.resend(*bill()))
    assert result.raw["differences"] == ["il cliente"] and PRINT not in wire.calls


def test_two_open_invoices_are_left_to_a_person():
    transport, wire = exact({FIND: _found([OPENED, {**OPENED, "InvoiceID": BOOK}])})
    with pytest.raises(ProviderError, match="2 fatture"):
        run(transport.resend(*bill()))
    assert wire.calls == [FIND]


def test_an_open_invoice_is_discarded_and_a_booked_one_is_not():
    transport, wire = exact({FIND: invoices(OPENED, BOOKED), REMOVE: httpx.Response(204)})
    run(transport.discard(INVOICE))
    with pytest.raises(ProviderError, match="nota di credito"):
        run(transport.discard(INVOICE))
    assert wire.calls == [FIND, REMOVE, FIND]


def test_a_web_page_is_not_a_yes():
    """Né a chi elimina una fattura, né a chi ne cambia la descrizione prima di registrarla."""
    transport, _wire = exact({FIND: invoices(OPENED), REMOVE: PAGE})
    with pytest.raises(ProviderError, match="pagina web"):
        run(transport.discard(INVOICE))
    other = {**OPENED, "InvoiceNumber": 14700004}
    transport, wire = exact({FIND: invoices(other), CHANGE: PAGE})
    result = run(transport.resend(*bill(number="14700004"), raw={"InvoiceID": INVOICE}))
    assert (result.status, result.resumable) == ("error", True) and "pagina web" in result.message
    assert PRINT not in wire.calls


# ── lo stato, il documento ─────────────────────────────────────────────────


@pytest.mark.parametrize(("state", "text", "status", "word", "told"), [
    (10, None, "pending", "10", "usare resend"), (20, None, "pending", "20", "usare resend"),
    (50, None, "submitted", "50", "è registrata"), (50, "Afgeleverd", "delivered", "Afgeleverd", "Exact dice: Afgeleverd"),
    (50, "In behandeling", "unknown", None, "Exact dice: In behandeling"), (30, None, "unknown", None, "")])
def test_the_status_says_what_to_do(state, text, status, word, told):
    """I testi di ``InvoiceStatusInformation`` non sono pubblicati: valgono se li spiega ``status_map``."""
    changed = {**OPENED, "Status": state, "InvoiceStatusInformation": text}
    transport, _wire = exact({FIND: invoices(changed)}, status_map={"Afgeleverd": "delivered"})
    found = run(transport.fetch_status(INVOICE))
    assert (found.status, found.sdi_status, found.resumable) == (status, word, state in (10, 20)) and told in found.message


def test_an_invoice_that_is_not_there_is_told():
    transport, _wire = exact({FIND: listed()})
    with pytest.raises(ProviderError, match="non c'è"):
        run(transport.fetch_status(INVOICE))
    assert run(transport.recover(*bill())).safe_to_resend


def _attached(*files: tuple[str, str]) -> dict[str, Any]:
    return {DOCUMENTS: [{"ID": SENT["Document"]}, {"ID": BOOK}],
            ATTACHMENTS: [{"FileName": name, "Url": url} for name, url in files]}


@pytest.mark.parametrize("host", [HOST, "https://altrove.example", ".."])
def test_the_document_is_asked_only_to_our_host(host):
    """Il token non va a un altro host, qualunque indirizzo dica l'allegato."""
    transport, wire = exact(_attached(("a.pdf", f"{host}/docs/SysAttachment.aspx?ID=1"),
                                      ("Factuur.XML", f"{host}/docs/SysAttachment.aspx?ID=2")))
    assert run(transport.written_file(INVOICE)) == XML
    assert str(wire.seen[-1].url) == f"{HOST}/docs/SysAttachment.aspx?ID=2&Download=1"
    assert questions(wire, ATTACHMENTS) == [f"Document eq guid'{SENT['Document']}' or Document eq guid'{BOOK}'"]


@pytest.mark.parametrize("files", [
    [], [("logo.png", f"{HOST}/docs/SysAttachment.aspx?ID=1")], [("a.xml", "https://altrove.example/a.xml")],
    [("a.pdf", "")]])
def test_a_document_without_a_file_is_told(files):
    transport, wire = exact(_attached(*files))
    with pytest.raises(ProviderError, match="non c'è un file"):
        run(transport.written_file(INVOICE))
    assert WRITTEN not in wire.calls


@pytest.mark.parametrize("answer", [
    lost(), httpx.Response(200, text="<html><body>Aanmelden</body></html>"), httpx.Response(200), httpx.Response(403)])
def test_a_document_that_does_not_arrive_does_not_undo_the_invoice(answer):
    """La fattura è registrata: rimandarla ne creerebbe un'altra. Una pagina di accesso non è il documento."""
    result, wire = _transmit({WRITTEN: answer})
    assert (result.status, result.resumable, result.transmitted) == ("submitted", False, None)
    assert "written_file" in result.message and wire.calls.count(CREATE) == wire.calls.count(PRINT) == 1


# ── gli ambienti ───────────────────────────────────────────────────────────


def test_a_test_company_has_to_be_declared():
    """Lo stesso indirizzo, e il token della prova non ha un segno."""
    with pytest.raises(SandboxUnavailable, match="confirm_test_credentials"):
        transport_for_provider("exact", wire=ScriptedWire(), environment="sandbox", api_key="gettone", company_id="1")


@pytest.mark.parametrize(("typed", "host"), [
    ("https://start.exactonline.be", "https://start.exactonline.be"), (f"{HOST}/api/v1/", HOST)])
def test_every_country_has_its_address(typed, host):
    """Anche scritto come nella documentazione, con la versione in fondo."""
    wire = ScriptedWire(routes=account())
    transport = transport_for_provider("exact", wire=wire, environment="production", api_key="gettone",
                                       company_id="123456", base_url=typed)
    assert run(transport.transmit(*bill())).status == "submitted"
    assert {f"https://{request.url.host}" for request in wire.seen} == {host}
    wire.routes[FIND] = invoices(OPENED)
    assert run(transport.fetch_status(INVOICE)).status == "pending"


def _before(**given: Any) -> tuple[Any, ScriptedWire]:
    """La forma della 0.12, senza ``environment``."""
    wire = ScriptedWire(routes=account())
    return get_transport("hub", TransportConfig(name="exact", api_key="gettone", wire=wire, **given)), wire


def test_the_form_of_0_12_books_too():
    transport, wire = _before(company_id="123456")
    assert isinstance(transport, ExactTransport)
    assert run(transport.transmit(*bill())).transmitted == XML and wire.calls.count(PRINT) == 1


@pytest.mark.parametrize(("given", "named"), [({}, "company_id"), ({"extra": {"vat_codes": [1]}}, "vat_codes")])
def test_the_form_of_0_12_says_what_is_wrong_at_the_first_call(given, named):
    transport, wire = _before(**({"company_id": "123456"} if given else {}), **given)
    with pytest.raises(ProviderError, match=named):
        run(transport.transmit(*bill()))
    assert wire.seen == []

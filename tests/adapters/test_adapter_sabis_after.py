"""SABIS dopo l'invio: le correzioni, gli stati, le fatture ricevute e le risposte dell'ente.

Le pagine sono in ``test_adapter_sabis.py``, lette il 2026-12-26.
"""
from __future__ import annotations

from datetime import UTC, date, datetime

import httpx
import pytest
from test_adapter_sabis import API, UID, _asked, _entry, _no, _sent, _state, _wire, bill, run, sabis

from einvoice.errors import DocumentRejected, NotSupported, OutcomeUnknown, ProviderError
from wire_tools import lost, ok

# ── una fattura da correggere ──────────────────────────────────────────────


def test_a_returned_invoice_is_corrected_and_stays_the_same():
    """``Invoice`` (§2.3): con ``invoiceUID`` è la versione corretta di quella."""
    rendered, invoice = bill()
    transport = sabis(ok({"invoiceUID": UID}))
    result = run(transport.send_corrected(rendered, invoice, UID))
    assert _sent(transport) == {"eInvoice": rendered.content.decode(), "invoiceUID": UID}
    assert (result.provider_id, result.status) == (UID, "submitted")


@pytest.mark.parametrize("state, calls", [
    ("RETURNED_TO_SUPPLIER", [f"GET /api/invoices/{UID}", "POST /api/invoices"]), ("PROVIDED", [
        f"GET /api/invoices/{UID}"])])
def test_a_lost_correction_is_looked_for_by_its_identifier(state, calls):
    transport = sabis(lost(), ok(_entry(_state("PROVIDED"), _state("RETURNED_TO_SUPPLIER", "2024-07-03T10:00:00+03:00"),
                                        _state(state, "2024-07-04T10:00:00+03:00"))), ok({"invoiceUID": UID}))
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.send_corrected(*bill(), UID))
    assert unknown.value.raw["provider_id"] == UID
    assert run(transport.resend(*bill(), raw=unknown.value.raw)).provider_id == UID
    assert _wire(transport).calls[2:] == calls
    if len(calls) > 1:
        assert _sent(transport)["invoiceUID"] == UID


@pytest.mark.parametrize("code, why", [
    ("SB103BR031036B", "non è in SABIS"), ("SB103BR031093B", "non è stata restituita"),
    ("SB103BR031100B", "genere")])
def test_a_correction_can_be_refused(code, why):
    with pytest.raises(DocumentRejected, match=why) as refused:
        run(sabis(_no((code, "…"))).send_corrected(*bill(), UID))
    assert refused.value.code == code


def test_the_seller_withdraws_an_invoice():
    """``postInvoiceSupplierStates`` (§2.2.2.7): solo ``REJECTED``, con la nota. Risponde con un corpo vuoto."""
    transport = sabis(httpx.Response(200))
    run(transport.cancel(UID, "Klaidinga suma"))
    assert _asked(transport) == f"POST {API}/invoice-supplier-states"
    assert _sent(transport) == {"items": [{"invoiceUID": UID, "dataStates": [
        {"state": "REJECTED", "date": "2026-12-26T13:00:00.000+02:00", "note": "Klaidinga suma"}]}]}


@pytest.mark.parametrize("why", ["", "  ", "x" * 501])
def test_a_withdrawal_wants_a_reason_that_fits(why):
    """«Maksimalus lauko ilgis – 500 simbolių», obbligatoria con ``REJECTED``."""
    transport = sabis()
    with pytest.raises(ValueError):
        run(transport.cancel(UID, why))
    assert _wire(transport).seen == []


# ── lo stato ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("word, status", [
    ("PROVIDED", "delivered"), ("CHECKED", "delivered"), ("RETURNED_TO_BUYER", "delivered"), ("APPROVED", "accepted"),
    ("ACCEPTED", "accepted"), ("PAYDED", "accepted"), ("REJECTED", "rejected"), ("RETURNED_TO_SUPPLIER", "rejected"),
    ("NUOVA", "unknown")])
def test_the_state_is_the_last_one_by_date(word, status):
    """``getInvoiceByUID`` (§2.2.2.1). La storia può stare in un ordine qualunque."""
    history = [_state(word, "2024-07-03T10:00:00.000001+03:00"), _state("PROVIDED"),
               _state("CHECKED", "2024-07-03T10:00:00+03:00")]
    transport = sabis(ok(_entry(*history)))
    found = run(transport.fetch_status(UID))
    assert _asked(transport) == f"GET {API}/invoices/{UID}"
    assert (found.status, found.sdi_status) == (status, word)
    assert "dataInvoice" not in found.raw and found.raw["dataStates"] == history


def test_an_invoice_to_correct_says_what_to_do():
    note = "Patikslinti sutarties numerį"
    found = run(sabis(ok(_entry(_state("RETURNED_TO_SUPPLIER", note=note)))).fetch_status(UID))
    assert found.message.startswith(f"{note}. ") and "send_corrected" in found.message


def test_two_states_of_the_same_moment_are_in_the_order_given():
    same = [_state("CHECKED"), _state("ACCEPTED")]
    assert run(sabis(ok(_entry(*same))).fetch_status(UID)).sdi_status == "ACCEPTED"


@pytest.mark.parametrize("answer", [ok({}), ok([]), httpx.Response(200, text="<html>Prisijungimas</html>")])
def test_an_answer_without_a_history_is_not_a_state(answer):
    with pytest.raises(ProviderError):
        run(sabis(answer).fetch_status(UID))


def test_the_states_of_every_invoice_in_one_call():
    """``getInvoiceStatesChanges`` (§2.2.2.4): «iš Lietuvos dienos», fino a una volta ogni 5 minuti."""
    transport = sabis(ok([{"invoiceUID": UID, "dataStates": [_state("ACCEPTED")]},
                          {"invoiceUID": "2", "dataStates": [_state("REJECTED", note="Neteisinga suma")]}]))
    found = run(transport.fetch_statuses(since=datetime(2026, 12, 25, 22, 30, tzinfo=UTC)))
    assert _asked(transport) == f"GET {API}/invoice-states?date=2026-12-26&partyType=SUPPLIER"
    assert [(one.provider_id, one.status, one.message) for one in found] == [
        (UID, "accepted", None), ("2", "rejected", "Neteisinga suma")]


# ── ciò che arriva ─────────────────────────────────────────────────────────


def test_what_was_presented_to_the_institution():
    """``getInvoicesChanges`` dal lato di chi compra: ogni voce porta già la fattura."""
    first, second = bill(), bill(number="A-2024/125")
    transport = sabis(ok([
        _entry(_state("PROVIDED", "2026-12-22T09:00:00+02:00"), uid="2", document=second),
        _entry(_state("PROVIDED", "2026-12-21T09:00:00+02:00"), _state("CHECKED", "2026-12-23T09:00:00+02:00"),
               document=first)]))
    page = run(transport.list_received(since=date(2026, 12, 20)))
    assert _asked(transport) == (f"GET {API}/invoices/changes?date=2026-12-20&state=PROVIDED&partyType=BUYER"
                                 "&noDimensions=true&noSteps=true")
    assert [(one.provider_id, one.number, one.issued_on, one.sender) for one in page.documents] == [
        (UID, "A-2024/124", date(2024, 7, 1), "300064148"), ("2", "A-2024/125", date(2024, 7, 1), "300064148")]
    assert page.documents[0].content == first[0].content
    assert page.documents[0].received_at == datetime(2026, 12, 21, 7, 0, tzinfo=UTC)
    assert page.documents[0].invoices()[0].number == "A-2024/124"
    assert (page.next, page.message, page.complete_until) == (None, "", None)


def test_without_a_day_the_last_thirty():
    transport = sabis(ok([]))
    page = run(transport.list_received())
    assert "date=2026-11-26&" in _asked(transport)
    assert page.documents == [] and "30 giorni" in page.message


def test_a_corrected_invoice_comes_back_with_its_identifier():
    """«Naudojantis su sąskaita pateikiamu unikaliu sąskaitos ID» si lega a quella già presa: conta l'ultima
    presentazione."""
    again = _entry(_state("PROVIDED", "2026-12-21T09:00:00+02:00"), _state("RETURNED_TO_SUPPLIER",
                   "2026-12-21T10:00:00+02:00", note="?"), _state("PROVIDED", "2026-12-22T09:00:00+02:00"))
    document, = run(sabis(ok([again])).list_received(since=date(2026, 12, 20))).documents
    assert (document.provider_id, document.received_at) == (UID, datetime(2026, 12, 22, 7, 0, tzinfo=UTC))


def test_an_unreadable_file_does_not_hide_the_others():
    broken = {**_entry(uid="rotta"), "dataInvoice": {"eInvoice": "<Invoice", "invoiceUID": "rotta"}}
    page = run(sabis(ok([broken, _entry()])).list_received(since=date(2024, 7, 1)))
    assert [(one.provider_id, one.number, one.content is not None) for one in page.documents] == [
        ("rotta", None, True), (UID, "A-2024/124", True)]


def test_one_invoice_by_its_identifier():
    document = run(sabis(ok(_entry())).fetch_received(UID))
    assert document.content == bill()[0].content and document.number == "A-2024/124"
    with pytest.raises(ProviderError, match="non porta un documento"):
        run(sabis(ok({"invoiceUID": UID, "dataStates": []})).fetch_received(UID))


@pytest.mark.parametrize("answer", [ok({}), ok({"data": "?"}), httpx.Response(200, text="<html></html>"),
                                    ok([{"dataStates": []}])])
def test_an_answer_that_is_not_a_list(answer):
    with pytest.raises(ProviderError):
        run(sabis(answer).list_received(since=date(2026, 12, 20)))


@pytest.mark.parametrize("word, state", [
    ("under_query", "RETURNED_TO_SUPPLIER"), ("refused", "REJECTED"), ("accepted", "ACCEPTED"), ("paid", "PAYDED")])
def test_the_institution_gives_a_state(word, state):
    """``postInvoiceStates`` (§2.2.2.6), con la data come nell'esempio di ``State``."""
    transport = sabis(httpx.Response(200))
    run(transport.send_response(UID, word, reason="Trūksta priedo", note="Pridėti aktą"))
    assert _asked(transport) == f"POST {API}/invoice-states"
    assert _sent(transport) == {"items": [{"invoiceUID": UID, "dataStates": [
        {"state": state, "date": "2026-12-26T13:00:00.000+02:00", "note": "Trūksta priedo; Pridėti aktą"}]}]}


def test_a_state_without_a_note_when_it_is_not_needed():
    transport = sabis(httpx.Response(200))
    run(transport.send_response(UID, "accepted"))
    assert "note" not in _sent(transport)["items"][0]["dataStates"][0]


@pytest.mark.parametrize("word, options, kind", [
    ("refused", {}, ValueError), ("under_query", {"note": " "}, ValueError), ("accepted", {"note": "x" * 501}, ValueError),
    ("boh", {}, ValueError), ("disputed", {"note": "?"}, NotSupported), ("acknowledged", {}, NotSupported)])
def test_what_sabis_would_not_take_does_not_leave(word, options, kind):
    transport = sabis()
    with pytest.raises(kind):
        run(transport.send_response(UID, word, **options))
    assert _wire(transport).seen == []


def test_a_refused_state_is_not_a_success():
    with pytest.raises(ProviderError, match="būsena"):
        run(sabis(_no(("", "Netinkama būsena"))).send_response(UID, "accepted"))
    with pytest.raises(ProviderError):
        run(sabis(httpx.Response(200, text="<html>Prisijungimas</html>")).send_response(UID, "accepted"))

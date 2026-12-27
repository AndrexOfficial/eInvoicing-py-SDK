"""Maileva (Docaposte): le prove, le fatture ricevute, le risposte, e il giro intero col simulatore.

Le pagine, lette il 2026-12-26, sotto https://www.maileva.com/catalogue-api/ con le specifiche che
linkano: reception-et-suivi-de-factures-fournisseurs e cycle-de-vie-des-factures.
"""
from __future__ import annotations

import io
import json
import zipfile
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from test_adapter_docaposte import (
    INVOICE,
    LIVE,
    ONE,
    RECIPIENT,
    SENDING,
    WHEN,
    _errors,
    _maileva,
    _recipient,
    _recipients,
    _step,
    run,
)

from contract_tools import parts
from einvoice import LineItem, Payment, get_renderer
from einvoice.errors import DocumentRejected, NotSupported, OutcomeUnknown, ProviderError, ValidationError
from einvoice.simulator import simulated_wire
from einvoice.transport import transport_for_provider
from wire_tools import ScriptedWire, ok

CDAR = "59e081d8-20ee-4336-9a1b-fd37ad9a76c1"
RECEIVED, MESSAGE = "d905a65e-aa46-4f37-8480-260c4600c810", "6dfe84bc-3428-43db-90b5-ff9ac3b68ac2"
LIFECYCLE = "/invoices_lifecycle/v1/cdar_files"


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


# ── le prove ───────────────────────────────────────────────────────────────


def test_the_archive_and_every_lifecycle_message():
    steps = [_step("DEPOSITED"), _step("ACKNOWLEDGE", "2018-03-15T09:00:00Z", cdar_file_id=CDAR)]
    archive = {"archive_date": WHEN, "archive_url": f"/sendings/{SENDING}/recipients/{RECIPIENT}/download_archive"}
    transport, wire = _maileva(_recipients(_recipient(*steps, **archive)), httpx.Response(200, content=b"PK\x03\x04uno"),
                               httpx.Response(200, content=b"PK\x03\x04due"))
    original, message = run(transport.fetch_evidence(SENDING))
    assert [str(request.url) for request in wire.seen[2:]] == [
        f"{LIVE}{ONE}/recipients/{RECIPIENT}/download_archive", f"{LIVE}{LIFECYCLE}/{CDAR}/download_archive"]
    assert {request.headers["accept"] for request in wire.seen[2:]} == {"application/zip"}
    assert (original.kind, original.content) == ("original", b"PK\x03\x04uno") and original.filename.endswith(".zip")
    assert (message.kind, message.content) == ("receipt", b"PK\x03\x04due") and "ACKNOWLEDGE" in message.filename
    assert message.at == datetime(2018, 3, 15, 9, tzinfo=UTC) and message.raw["cdar_file_id"] == CDAR


def test_no_archive_yet():
    transport, _wire = _maileva(_recipients(_recipient(status="ACCEPTED")))
    assert run(transport.fetch_evidence(SENDING)) == []


# ── ciò che arriva ─────────────────────────────────────────────────────────


def _incoming(key: str = RECEIVED, created: str = WHEN) -> dict[str, Any]:
    return {"id": key, "reference": "4020110013K00001", "status": "PROCESSED", "creation_date": created,
            "sender": {"company_name": "Société DURAND", "siren": "424335693"},
            "invoice": {"invoice_number": "FAC_1234", "invoice_date": "2018-03-14", "invoice_currency": "EUR",
                        "invoice_total_amount": 120.50},
            "archive_url": f"/incoming_invoices/{key}/download_archive"}


def _listed(*entries: dict[str, Any]) -> httpx.Response:
    return ok({"incoming_invoices": list(entries), "paging": {"total_results": 99}})


def test_the_received_invoices_page_after_page():
    """«start_index: default 1, minimum 1», «count: maximum 500»."""
    transport, wire = _maileva(_listed(_incoming("a"), _incoming("b")), _listed(_incoming("c")))
    first = run(transport.list_received(limit=2))
    assert dict(wire.seen[1].url.params) == {"sort": "creation_date", "desc": "creation_date", "start_index": "1",
                                             "count": "2"}
    assert wire.calls[1] == "GET /incoming_invoices/v1/incoming_invoices"
    document = first.documents[0]
    assert (document.sender, document.number, document.issued_on) == ("Société DURAND", "FAC_1234", date(2018, 3, 14))
    assert document.received_at == datetime(2018, 3, 14, 7, 21, 40, 757000, UTC) and document.confirmed is None
    second = run(transport.list_received(after=first.next, limit=2))
    assert wire.seen[2].url.params["start_index"] == "3" and second.next is None


def test_from_a_day_on_it_stops_at_the_first_older_one():
    transport, wire = _maileva(
        _listed(_incoming("a", "2018-03-16T08:00:00Z"), _incoming("b", "2018-03-15T08:00:00Z")),
        _listed(_incoming("c", "2018-03-14T08:00:00Z"), _incoming("d", "2018-03-02T08:00:00Z")))
    first = run(transport.list_received(since=date(2018, 3, 14), limit=2))
    second = run(transport.list_received(after=first.next, since=date(2018, 3, 14), limit=2))
    assert [d.provider_id for page in (first, second) for d in page] == ["a", "b", "c"]
    assert first.next == "3" and second.next is None and len(wire.seen) == 3


def test_a_received_invoice_is_a_pdf():
    """«GET /incoming_invoices/{id}/download_archive: application/pdf»."""
    pdf = b"%PDF-1.7\n%%EOF"
    transport, wire = _maileva(httpx.Response(200, content=pdf, headers={"Content-Type": "application/pdf"}))
    document = run(transport.fetch_received(RECEIVED))
    assert str(wire.seen[1].url) == f"{LIVE}/incoming_invoices/v1/incoming_invoices/{RECEIVED}/download_archive"
    assert wire.seen[1].headers["accept"] == "application/pdf"
    assert document.content == pdf and document.filename.endswith(".pdf")
    assert "confirm" not in transport.operations and "notify" not in transport.operations


# ── le risposte ────────────────────────────────────────────────────────────

CREATED = ok({"id": MESSAGE, "message_id": MESSAGE, "status": "DRAFT", "flow_type": "EMISSION"}, 201)
TOLD = httpx.Response(200)


def _answered(response: str, *before: Any, target: str = RECEIVED, **given: Any) -> tuple[dict[str, Any], ScriptedWire]:
    """I metadati del messaggio che parte."""
    transport, wire = _maileva(*before, CREATED, TOLD)
    run(transport.send_response(target, response, **given))
    assert wire.calls[-1] == f"POST {LIFECYCLE}/{MESSAGE}/submit" and wire.seen[-1].content == b""
    metadata = parts(wire.seen[-2])["metadata"]
    assert metadata.kind == "application/json" and metadata.filename is None
    return json.loads(metadata.content), wire


@pytest.mark.parametrize(("response", "word"), [
    ("acknowledged", "IN_PROCESS"), ("in_process", "IN_PROCESS"), ("accepted", "ACCEPTED")])
def test_an_answer_is_a_message_that_leaves(response, word):
    about, wire = _answered(response)
    assert wire.calls[-2] == f"POST {LIFECYCLE}/import_from_incoming_invoice"
    assert about == {"name": f"{word} {RECEIVED}", "incoming_invoice_id": RECEIVED, "role": "BY",
                     "lifecycle_status": word}


@pytest.mark.parametrize(("response", "word", "given", "expected"), [
    ("refused", "REFUSED", {"reason": "DOUBLON", "note": "Déjà reçue"},
     {"rejection_details": {"code": "DOUBLON"}, "note": "Déjà reçue"}),
    ("refused", "REFUSED", {"reason": "TADR_ERR"}, {"rejection_details": {"code": "TADR_ERR"}}),
    ("under_query", "ON_HOLD", {"reason": "JUSTIF_ABS"},
     {"rejection_details": {"code": "JUSTIF_ABS"}, "note": "Justificatif absent ou insuffisant"}),
    ("disputed", "UNDER_QUERY", {"reason": "Dix, pas douze", "note": "Voir le bon"},
     {"rejection_details": {"code": "AUTRE"}, "note": "Dix, pas douze. Voir le bon"}),
    ("partly_accepted", "CONDITIONNALY_ACCEPTED", {"reason": "QTE_ERR"}, {"rejection_details": {"code": "QTE_ERR"}}),
    ("accepted", "ACCEPTED", {"reason": "Bon à payer", "note": "Merci"}, {"note": "Bon à payer. Merci"})])
def test_the_reason_is_a_code_and_the_rest_a_note(response, word, given, expected):
    """``note`` è MDT-126: chi rifiuta o sospende la deve scrivere (regola G7.25), e senza vale il motivo per esteso."""
    about, _wire = _answered(response, **given)
    assert about["lifecycle_status"] == word
    assert {name: about[name] for name in ("rejection_details", "note") if name in about} == expected


@pytest.mark.parametrize(("response", "given", "why"), [
    ("refused", {}, "DOUBLON"), ("under_query", {}, "JUSTIF_ABS"), ("disputed", {}, "AUTRE"),
    ("partly_accepted", {}, "QTE_ERR"), ("refused", {"reason": "JUSTIF_ABS"}, "DOUBLON"),
    ("refused", {"reason": "Pas la nôtre"}, "DOUBLON"), ("disputed", {"reason": "AUTRE"}, "note"),
    ("boh", {}, "sconosciuta")])
def test_an_answer_without_its_reason_does_not_leave(response, given, why):
    """«Le MOTIF de statut est obligatoire» (BR-FR-CDV-15), e ``AUTRE`` «nécessite une explication». La tabella di
    ``rejection_details.code`` dice quali motivi vanno con quale stato."""
    transport, wire = _maileva()
    with pytest.raises(ValueError, match=why):
        run(transport.send_response(RECEIVED, response, **given))
    assert wire.seen == []


def _billed(**totals: Any) -> httpx.Response:
    told = _incoming()
    return ok({**told, "invoice": {**told["invoice"], **totals}})


@pytest.mark.parametrize(("invoice", "amount", "expected"), [
    (_billed(), None, 120.5), (_billed(), Decimal("60.25"), 60.25),
    (_billed(invoice_net_payable_amount=20.5), None, 20.5), (_billed(invoice_net_payable_amount=0), None, 120.5)])
def test_a_payment_says_how_much_and_when(invoice, amount, expected):
    """«MPA: montant payé»; «invoice_net_payable_amount: Montant net à payer». Senza un importo vale ciò che resta
    da pagare, e se era già tutto pagato il totale."""
    about, wire = _answered("paid", invoice, amount=amount, on=date(2026, 12, 20))
    assert wire.calls[1] == f"GET /incoming_invoices/v1/incoming_invoices/{RECEIVED}"
    assert about["status_complements"] == [{"code": "MPA", "amounts": {
        "amount": expected, "amount_currency": "EUR", "date": "2026-12-20"}}]


@pytest.mark.parametrize(("invoice", "amount"), [
    (_billed(invoice_total_amount=None), None), (_billed(invoice_total_amount=0), None), (_billed(), Decimal(0))])
def test_a_payment_of_nothing(invoice, amount):
    transport, wire = _maileva(invoice)
    with pytest.raises(ValidationError, match="va in amount"):
        run(transport.send_response(RECEIVED, "paid", amount=amount))
    assert len(wire.seen) == 2


def test_a_part_that_is_approved():
    about, _wire = _answered("partly_accepted", ok(_incoming()), amount=Decimal("100.00"), reason="QTE_ERR")
    assert about["status_complements"] == [{"code": "MAPTTC", "amounts": {"amount": 100.0, "amount_currency": "EUR"}}]
    assert about["rejection_details"] == {"code": "QTE_ERR"}


BREAKDOWNS = [{"amount_without_tax": 100, "tax_amount": 20, "tax_rate": "20.00"},
              {"amount_without_tax": "10.00", "tax_amount": "0.55", "tax_rate": "5.5"}]


def test_the_money_that_came_in_is_told_rate_by_rate():
    """``import_from_invoice`` vuole l'invio e il destinatario; ``tva_rate`` è uno dei valori ammessi."""
    billed = {"invoice_currency": "EUR", "tax_breakdowns": BREAKDOWNS}
    about, wire = _answered("collected", _recipients(_recipient(invoice=billed)), target=SENDING, on=date(2026, 12, 20))
    assert wire.calls[-2] == f"POST {LIFECYCLE}/import_from_invoice"
    assert (about["sending_id"], about["recipient_id"], about["role"], about["lifecycle_status"]) == (
        SENDING, RECIPIENT, "SE", "PAID")
    assert "incoming_invoice_id" not in about
    assert about["status_complements"] == [
        {"code": "MEN", "amounts": {"amount": 10.55, "amount_currency": "EUR", "tva_rate": 5.5, "date": "2026-12-20"}},
        {"code": "MEN", "amounts": {"amount": 120, "amount_currency": "EUR", "tva_rate": 20, "date": "2026-12-20"}}]


@pytest.mark.parametrize(("payable", "collected"), [(20.5, 20.5), (0, 120), (None, 120)])
def test_what_was_paid_before_was_told_before(payable, collected):
    """``invoice_net_payable_amount`` è ciò che resta dopo un acconto, che ha avuto il suo incasso."""
    billed = {"invoice_currency": "EUR", "tax_breakdowns": BREAKDOWNS[:1], "invoice_net_payable_amount": payable}
    about, _wire = _answered("collected", _recipients(_recipient(invoice=billed)), target=SENDING)
    assert [one["amounts"]["amount"] for one in about["status_complements"]] == [collected]


@pytest.mark.parametrize(("recipients", "amount"), [
    ([], None), ([_recipient()], None), ([_recipient(invoice={"tax_breakdowns": BREAKDOWNS})], Decimal("10")),
    ([_recipient(invoice={"tax_breakdowns": BREAKDOWNS})], Decimal(0))])
def test_money_that_cannot_be_divided(recipients, amount):
    transport, wire = _maileva(_recipients(*recipients))
    with pytest.raises(ValidationError):
        run(transport.send_response(SENDING, "collected", amount=amount))
    assert len(wire.seen) == 2


def test_an_answer_they_do_not_take():
    transport, wire = _maileva(_errors("LIFECYCLE_IS_COMPLETE", "Le cycle de vie est terminé"))
    with pytest.raises(ProviderError, match="LIFECYCLE_IS_COMPLETE: Le cycle de vie est terminé"):
        run(transport.send_response(RECEIVED, "accepted"))
    assert len(wire.seen) == 2
    transport, _wire = _maileva(ok({"status": "DRAFT"}, 201))
    with pytest.raises(ProviderError, match="non è partito"):
        run(transport.send_response(RECEIVED, "accepted"))
    transport, _wire = _maileva(extra={"responses": {"path": "/x", "words": {"accepted": "ACCEPTED"}}})
    with pytest.raises(NotSupported):
        run(transport.send_response(RECEIVED, "refused"))


# ── col simulatore ─────────────────────────────────────────────────────────


def _simulated(scenario: str = "auto") -> tuple[Any, Any, Any]:
    wire = simulated_wire("docaposte", scenario=scenario)
    invoice = replace(INVOICE[1], payments=[Payment(due_date=date(2027, 1, 25))],
                      lines=[LineItem.from_gross("Abonnement", 1, Decimal("120.00"), 20)])
    return transport_for_provider("docaposte", environment="simulator", wire=wire), wire, (
        get_renderer("ubl").render(invoice), invoice)


def test_the_whole_life_of_an_invoice():
    transport, wire, document = _simulated("paid")
    sent = run(transport.transmit(*document))
    told = run(transport.fetch_status(sent.provider_id))
    assert told.status == "accepted" and wire.documents[0].notes["custom_id"] == transport._idempotency_key(document[0])
    proofs = run(transport.fetch_evidence(sent.provider_id))
    with zipfile.ZipFile(io.BytesIO(proofs[0].content)) as archive:
        assert archive.read(archive.namelist()[0]) == document[0].content
    assert [proof.kind for proof in proofs[:2]] == ["original", "receipt"]


def test_a_sending_left_halfway_is_sent_again():
    transport, wire, document = _simulated("timeout_before")
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*document))
    assert run(transport.fetch_status(unknown.value.raw["id"])).status == "pending"
    found = run(transport.recover(*document, raw=unknown.value.raw))
    assert found.safe_to_resend and wire.documents == []
    run(transport.transmit(*document))
    assert len(wire.documents) == 1


def test_the_simulator_refuses_what_maileva_refuses():
    transport, _wire, document = _simulated()
    with pytest.raises(DocumentRejected, match="DOCUMENT_FORMAT_NOT_ACCEPTED"):
        run(transport.transmit(replace(document[0], content=b"<altro/>"), document[1]))
    sent = run(transport.transmit(*document))
    with pytest.raises(ProviderError, match="SENDING_STATUS_NOT_DRAFT"):
        run(transport._submit(sent.provider_id))
    received = run(_all(transport.received()))
    run(transport.send_response(received[0].provider_id, "refused", reason="DOUBLON"))
    with pytest.raises(ProviderError, match="LIFECYCLE_IS_COMPLETE"):
        run(transport.send_response(received[0].provider_id, "accepted"))
    with pytest.raises(ProviderError, match="404"):
        run(transport.fetch_received("SIM-IN-NIENTE"))


def test_the_money_of_a_simulated_invoice():
    transport, wire, document = _simulated("accepted")
    sent = run(transport.transmit(*document))
    run(transport.send_response(sent.provider_id, "collected"))
    told, = wire.documents[0].notes["responses"]
    assert told["word"] == "PAID" and told["status_complements"][0]["amounts"]["amount"] == 120
    with pytest.raises(ProviderError, match="LIFECYCLE_IS_COMPLETE"):
        run(transport.send_response(sent.provider_id, "collected"))

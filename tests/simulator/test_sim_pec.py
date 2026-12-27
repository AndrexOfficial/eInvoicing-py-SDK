"""La PEC simulata: ``smtplib`` e ``imaplib`` veri, messaggi come li vuole l'RFC 6109."""
from __future__ import annotations

import email
import email.policy
import io
import locale
import smtplib
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from lxml import etree
from sim_tools import START, adapter, run, sale_for, send, simulated

from einvoice.errors import CredentialsRejected, OutcomeUnknown, ProviderError, ProviderUnreachable
from einvoice.formats.base import RenderedDocument
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.simulator.services.pec import SIMULATED_SDI_ADDRESS

KEY = "sdi_pec"
SENDER = "simulator@pec.simulator.invalid"
FIRST_ADDRESS = "sdi01@pec.fatturapa.it"
CERTDATA = etree.DTD(str(Path(__file__).parent / "daticert.dtd"))


def _messages(wire):
    return [email.message_from_bytes(m.content, policy=email.policy.default) for m in wire.mailbox.messages]


def _parts(message) -> dict[str, bytes]:
    return {part.get_filename(): part.get_payload(decode=True) for part in message.iter_attachments()}


def _read(transport, **options):
    return run(transport.read_mailbox(**options))


# ── i messaggi ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("scenario", "kinds", "error"), [
    ("auto", ["accettazione", "avvenuta-consegna", "posta-certificata"], "nessuno"),
    ("unreachable@accept", ["non-accettazione"], "altro"),
    ("unreachable@deliver", ["accettazione", "errore-consegna"], "no-dest"),
])
def test_the_mailbox_fills_as_a_certified_provider_fills_it(scenario, kinds, error):
    transport, wire = simulated(KEY, scenario)
    send(transport, KEY)
    _read(transport)
    messages = _messages(wire)
    assert [m["X-Ricevuta"] or m["X-Trasporto"] for m in messages] == kinds
    for message, kind in zip(messages, kinds, strict=True):
        data = etree.fromstring(_parts(message)["daticert.xml"])
        CERTDATA.assertValid(data)
        assert data.get("tipo") == kind
        assert data.findtext("dati/identificativo") == message["Message-ID"].strip("<>")
        assert data.findtext("dati/msgid") == message["X-Riferimento-Message-ID"]
    assert etree.fromstring(_parts(messages[-1])["daticert.xml"]).get("errore") == error


def test_the_delivery_receipt_carries_the_message_byte_for_byte():
    """RFC 6109 §3.1.5: il messaggio originale non si tocca."""
    transport, wire = simulated(KEY)
    send(transport, KEY)
    sent = wire.log.exchanges[-1]
    delivery = next(m.content for m in wire.mailbox.messages if b"X-Ricevuta: avvenuta-consegna" in m.content)
    assert (sent.operation, sent.request_body in delivery) == ("send", True)
    assert _messages(wire)[1]["X-Riferimento-Message-ID"] == email.message_from_bytes(
        sent.request_body)["Message-ID"]


def test_everybody_in_the_headers_is_in_the_certificate():
    wire = simulated_wire(KEY)
    message = (f"From: {SENDER}\r\nTo: {FIRST_ADDRESS}\r\nCc: {SIMULATED_SDI_ADDRESS}\r\n"
               "Subject: prova\r\nMessage-ID: <1@x>\r\n\r\ncorpo\r\n").encode()
    with wire.smtp("smtp.example", 465) as smtp:
        smtp.login(SENDER, "x")
        smtp.sendmail(SENDER, [FIRST_ADDRESS, SIMULATED_SDI_ADDRESS], message)
    data = etree.fromstring(_parts(_messages(wire)[0])["daticert.xml"])
    CERTDATA.assertValid(data)
    assert [found.text for found in data.iter("destinatari")] == [FIRST_ADDRESS, SIMULATED_SDI_ADDRESS]


@pytest.mark.parametrize(("headers", "recipients", "why"), [
    (f"From: altro@pec.simulator.invalid\r\nTo: {FIRST_ADDRESS}\r\n", [FIRST_ADDRESS], "mittente"),
    (f"From: {SENDER}\r\nTo: {FIRST_ADDRESS}\r\n", [SIMULATED_SDI_ADDRESS], "destinatari"),
    (f"From: {SENDER}\r\nTo: {FIRST_ADDRESS}\r\nBcc: {FIRST_ADDRESS}\r\n", [FIRST_ADDRESS], "Bcc"),
])
def test_a_message_with_formal_defects_is_not_accepted(headers, recipients, why):
    """RFC 6109 §3.1.1: i controlli del punto di accesso."""
    wire = simulated_wire(KEY)
    with wire.smtp("smtp.example", 465) as smtp:
        smtp.login(SENDER, "x")
        smtp.sendmail(SENDER, recipients, headers.encode() + b"Message-ID: <1@x>\r\n\r\ncorpo\r\n")
    message, = _messages(wire)
    assert message["X-Ricevuta"] == "non-accettazione"
    assert why in etree.fromstring(_parts(message)["daticert.xml"]).findtext("dati/errore-esteso")


# ── ciò che l'adattatore ne capisce ────────────────────────────────────────


def test_a_whole_exchange_reads_back():
    transport, wire = simulated(KEY)
    sent = send(transport, KEY)
    read = _read(transport)
    assert [receipt.kind for receipt in read.receipts_for(sent.provider_id)] == ["RC"]
    assert read.certified(sent.provider_id) == {"accettazione", "avvenuta-consegna"}
    assert (read.assigned_address, read.invoices, read.problems) == (SIMULATED_SDI_ADDRESS, [], [])
    assert run(transport.fetch_status(sent.provider_id)).status == "delivered"
    assert wire.document(sent.provider_id).network_id == read.receipts[0].receipt.sdi_id


def test_the_assigned_address_is_the_one_to_use_next():
    wire = simulated_wire(KEY)
    first = adapter(KEY, wire=wire, extra={"smtp_host": "s.example", "imap_host": "i.example"})
    send(first, KEY)
    assigned = _read(first).assigned_address
    again = adapter(KEY, wire=wire, extra={"smtp_host": "s.example", "imap_host": "i.example",
                                           "sdi_address": assigned})
    send(again, KEY, number="108/A")
    assert wire.log.exchanges[-1].request_headers["to"] == assigned == SIMULATED_SDI_ADDRESS


def test_a_received_invoice_comes_with_its_metadata():
    transport, wire = simulated(KEY)
    rendered, _ = sale_for(KEY)
    wire.mailbox.deliver_invoice(rendered.content, rendered.filename)
    read = _read(transport)
    invoice, = read.invoices
    assert (invoice.filename, invoice.content) == (rendered.filename, rendered.content)
    assert invoice.metadata.kind == "MT" and invoice.sdi_id


def test_a_message_of_a_stranger_is_not_a_receipt():
    """La casella è di chi la riceve: chiunque ci può scrivere."""
    transport, wire = simulated(KEY)
    send(transport, KEY)
    _read(transport)
    genuine = next(m.content for m in wire.mailbox.messages if b"X-Trasporto" in m.content)
    wire.mailbox.deliver(genuine.replace(b"pec.fatturapa.it", b"pec.fatturapa.xx"))
    read = _read(transport)
    assert len(read.receipts) == 1
    assert "non viene da un indirizzo di SdI" in read.problems[0]


def test_files_travel_together_and_are_judged_one_by_one():
    transport, wire = simulated(KEY)
    documents = [sale_for(KEY, number=number)[0] for number in ("201/A", "202/A")]
    run(transport.send_files(documents))
    read = _read(transport)
    assert [receipt.receipt.filename for receipt in read.receipts] == [d.filename for d in documents]
    assert len(wire.documents) == 2


def test_an_archive_counts_for_the_files_inside():
    transport, wire = simulated(KEY)
    documents = [sale_for(KEY, number=number)[0] for number in ("203/A", "204/A")]
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        for document in documents:
            archive.writestr(document.filename, document.content)
    run(transport.send_files([RenderedDocument("fatturapa", packed.getvalue(), "application/zip",
                                               documents[0].filename.replace(".xml", ".zip"))]))
    assert [document.key for document in wire.documents] == [d.filename for d in documents]


def test_two_transports_share_the_mailbox_of_their_wire():
    wire = simulated_wire(KEY)
    sent = send(adapter(KEY, wire=wire), KEY)
    assert run(adapter(KEY, wire=wire).fetch_status(sent.provider_id)).status == "delivered"
    assert run(adapter(KEY, wire=simulated_wire(KEY)).fetch_status(sent.provider_id)).status == "pending"


# ── i tempi ────────────────────────────────────────────────────────────────


def test_sdi_answers_when_the_network_does():
    wire = simulated_wire(KEY, clock=MockClock(START), step="nominal")
    transport = adapter(KEY, wire=wire)
    sent = send(transport, KEY)
    waiting = run(transport.fetch_status(sent.provider_id))
    assert waiting.status == "pending" and "consegnato a SdI" in waiting.message
    wire.advance(minutes=30)
    assert run(transport.fetch_status(sent.provider_id)).status == "delivered"


def test_a_late_answer_comes_after_some_readings():
    transport, _ = simulated(KEY, "late_acceptance:2")
    sent = send(transport, KEY)
    seen = [run(transport.fetch_status(sent.provider_id)).status for _ in range(3)]
    assert seen == ["pending", "pending", "delivered"]


@pytest.mark.parametrize(("modifier", "kinds"), [
    ("out_of_order", ["DT", "RC"]), ("repeated", ["RC", "RC", "DT", "DT"]),
])
def test_receipts_out_of_order_or_twice_do_not_change_the_outcome(modifier, kinds):
    transport, _ = simulated(KEY, f"deadline_passed+{modifier}")
    sent = send(transport, KEY, public=True)
    assert [receipt.receipt.kind for receipt in _read(transport).receipts] == kinds
    assert run(transport.fetch_status(sent.provider_id)).sdi_status == "DT"


def test_reading_in_steps_never_reads_a_message_twice():
    transport, _ = simulated(KEY)
    send(transport, KEY)
    first = _read(transport)
    # ``n:*`` comprende sempre l'ultimo messaggio (RFC 3501 §6.4.8).
    assert _read(transport, after_uid=first.last_uid).receipts == []
    send(transport, KEY, number="108/A")
    assert len(_read(transport, after_uid=first.last_uid).receipts) == 1


@pytest.mark.parametrize(("days", "found"), [(0, True), (1, False)])
def test_the_search_by_date_counts_the_days(days, found):
    transport, _ = simulated(KEY)
    send(transport, KEY)
    since = datetime.now(UTC).date() + timedelta(days=days)
    assert bool(_read(transport, since=since).receipts) is found


# ── i guasti ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("scenario", "status"), [
    ("unreachable@accept", "error"), ("unreachable@deliver", "error"),
])
def test_what_the_provider_does_not_deliver_can_be_sent_again(scenario, status):
    transport, wire = simulated(KEY, scenario)
    sent = send(transport, KEY)
    found = run(transport.fetch_status(sent.provider_id))
    assert found.status == status and "ritrasmettere" in found.message
    assert not wire.documents


def test_a_lost_answer_is_found_in_the_mailbox():
    transport, wire = simulated(KEY, "timeout_after")
    with pytest.raises(OutcomeUnknown) as lost:
        send(transport, KEY)
    found = run(transport.recover(*sale_for(KEY), raw=lost.value.raw))
    assert found.state == "received"
    assert run(transport.fetch_status(found.result.provider_id)).status == "delivered"
    assert len(wire.documents) == 1


def test_the_same_file_sent_twice_is_one_invoice():
    """Lo scarto 00002 parla del secondo invio, anche quando porta altri codici."""
    transport, wire = simulated(KEY)
    sent = send(transport, KEY)
    send(transport, KEY)
    codes = [[error.code for error in receipt.errors]
             for receipt in _read(transport).receipts_for(sent.provider_id) if receipt.kind == "NS"]
    assert codes == [["00002", "00404"]]
    assert run(transport.fetch_status(sent.provider_id)).status == "delivered"
    assert [document.rejected for document in wire.documents] == [False, True]


@pytest.mark.parametrize("scenario", ["unreachable@status", "timeout_before@status", "server_error@status"])
def test_a_mailbox_that_fails_while_read_is_a_passing_problem(scenario):
    transport, _ = simulated(KEY, scenario)
    with pytest.raises(ProviderUnreachable) as caught:
        _read(transport)
    assert caught.value.retryable


@pytest.mark.parametrize("scenario", ["bad_credentials@status", "bad_credentials"])
def test_a_refused_password_is_said_as_such(scenario):
    transport, _ = simulated(KEY, scenario)
    with pytest.raises(CredentialsRejected):
        _read(transport)


def test_a_message_that_could_not_be_read_is_read_the_next_time():
    """Il segno di lettura si ferma prima: poteva essere uno scarto."""
    transport, wire = simulated(KEY, "rejected+unreadable*1@status")
    send(transport, KEY)
    broken = _read(transport)
    assert broken.problems and broken.last_uid == 0
    again = _read(transport, after_uid=broken.last_uid)
    assert (again.problems, again.last_uid) == ([], wire.mailbox.messages[-1].uid)
    assert [receipt.receipt.kind for receipt in again.receipts] == ["NS"]


# ── ciò che il protocollo pretende ─────────────────────────────────────────


@pytest.mark.parametrize("password", ["perché1!", 'con "virgolette" e \\', "due parole"])
def test_a_password_with_any_character_opens_the_mailbox(password):
    wire = simulated_wire(KEY, credentials={"username": SENDER, "password": password})
    hosts = {"smtp_host": "s.example", "imap_host": "i.example"}
    transport = adapter(KEY, wire=wire, username=SENDER, password=password, extra=hosts)
    sent = send(transport, KEY)
    assert run(transport.fetch_status(sent.provider_id)).status == "delivered"
    wrong = adapter(KEY, wire=wire, username=SENDER, password=password + "x", extra=hosts)
    for attempt in (lambda: send(wrong, KEY), lambda: _read(wrong)):
        with pytest.raises(CredentialsRejected):
            attempt()


@pytest.mark.parametrize("folder", ["Ricevute SdI", "Fatture/È", "R&D", 'La "mia"', "請求書"])
def test_a_folder_with_any_name_is_opened(folder):
    options = {"extra": {"smtp_host": "s.example", "imap_host": "i.example", "mailbox": folder}}
    wire = simulated_wire(KEY, extra={"mailbox": folder})
    transport = adapter(KEY, wire=wire, **options)
    sent = send(transport, KEY)
    assert run(transport.fetch_status(sent.provider_id)).status == "delivered"
    with pytest.raises(ProviderError, match="non aperta"):
        _read(adapter(KEY, wire=simulated_wire(KEY), **options))


def test_the_months_are_in_english_whatever_the_system_speaks():
    current = locale.setlocale(locale.LC_TIME)
    for name in ("it_IT.UTF-8", "it_IT.utf8", "it_IT"):
        try:
            locale.setlocale(locale.LC_TIME, name)
            break
        except locale.Error:
            continue
    else:
        pytest.skip("il sistema non ha l'italiano")
    try:
        transport, _ = simulated(KEY)
        sent = send(transport, KEY)
        assert run(transport.fetch_status(sent.provider_id)).status == "delivered"
    finally:
        locale.setlocale(locale.LC_TIME, current)


def test_the_server_refuses_what_a_real_one_refuses():
    wire = simulated_wire(KEY)
    smtp = wire.smtp("s.example", 465)
    assert smtp.docmd("MAIL", f"FROM:<{SENDER}>")[0] == 530  # prima dell'accesso
    smtp.login(SENDER, "x")
    with pytest.raises(smtplib.SMTPRecipientsRefused):
        smtp.sendmail(SENDER, ["cliente@example.com"], b"From: x\r\n\r\n")
    imap = wire.imap("i.example", 993)
    with pytest.raises(imap.error):
        imap.select("INBOX")
    imap.login(SENDER, "x")
    imap.select("INBOX", readonly=True)
    with pytest.raises(imap.error):
        imap.uid("SEARCH", "SINCE", "26-dic-2026")


def test_a_line_that_starts_with_a_dot_arrives_as_it_was():
    """Il punto in testa a una riga si raddoppia nel protocollo (RFC 5321 §4.5.2)."""
    wire = simulated_wire(KEY)
    message = (f"From: {SENDER}\r\nTo: {FIRST_ADDRESS}\r\nMessage-ID: <1@x>\r\n\r\n"
               ".\r\n..due\r\n.uno\r\n").encode()
    with wire.smtp("s.example", 465) as smtp:
        smtp.login(SENDER, "x")
        smtp.sendmail(SENDER, [FIRST_ADDRESS], message)
    assert message in wire.mailbox.messages[-1].content

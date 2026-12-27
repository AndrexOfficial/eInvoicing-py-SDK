"""La PEC quando qualcosa va storto: che cosa è partito, che cosa si può rifare,
quale ricevuta va riletta.

Il server è :mod:`mail_tools`: ``smtplib`` e ``imaplib`` sono quelli veri.
"""
import asyncio
import datetime as dt
import locale
import smtplib

import pytest

from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
)
from einvoice.formats.base import RenderedDocument
from einvoice.mock.model import Finding
from einvoice.mock.sdi import build_receipt
from mail_tools import (
    FILENAME,
    PASSWORD,
    USER,
    MailWire,
    mailbox_transport,
    provider_receipt,
    sdi_message,
)

XML = b"<?xml version='1.0'?><p:FatturaElettronica xmlns:p='x'/>"
FILE = RenderedDocument(standard="fatturapa", content=XML, mime="application/xml", filename=FILENAME)


class _Invoice:
    def validate(self):
        return None


def _send(wire, **options):
    return asyncio.run(mailbox_transport(wire, **options).transmit(FILE, _Invoice()))


def _read(wire, **options):
    return asyncio.run(mailbox_transport(wire).read_mailbox(**options))


def _sdi(kind, *codes, findings=None, content=XML, flow="b2b"):
    findings = findings or [Finding(code=code, message=f"errore {code}") for code in codes]
    receipt = build_receipt(kind, flow=flow, sdi_id="123456789", invoice_filename=FILENAME, content=content,
                            received_at=dt.datetime(2026, 12, 1, 10, tzinfo=dt.UTC), event_at=None,
                            findings=findings)
    return sdi_message([(receipt.name, receipt.content)])


# ── l'invio: che cosa è partito ─────────────────────────────────────────────


@pytest.mark.parametrize("answer", [
    "<html>Manutenzione</html>",           # smtplib la legge come codice −1
    "200 fatto",                           # un codice che dopo il contenuto non esiste
    ConnectionResetError(54, "reset"),
    TimeoutError("timed out"),
])
def test_a_reply_to_the_content_that_says_nothing_is_an_unknown_outcome(answer):
    """Il gestore ha il messaggio: «niente è partito» farebbe nascere una seconda fattura."""
    wire = MailWire(smtp={".": answer})

    with pytest.raises(OutcomeUnknown, match="STESSO nome file") as caught:
        _send(wire)

    assert len(wire.messages) == 1, "il contenuto è uscito"
    assert caught.value.status == "unknown" and caught.value.raw["message_id"]


@pytest.mark.parametrize("answer, error", [
    ("554 5.6.0 rifiutato", DocumentRejected),
    ("451 4.3.0 riprovare", ProviderUnreachable),
])
def test_a_refused_content_did_not_leave(answer, error):
    with pytest.raises(error, match="niente è partito") as caught:
        _send(MailWire(smtp={".": answer}))
    assert caught.value.status == "error" and caught.value.code == int(answer[:3])


@pytest.mark.parametrize("answer, error", [
    ("<html>", ProviderUnreachable), ("421 4.3.2 chiuso", ProviderUnreachable), ("503 5.5.1 no", DocumentRejected),
])
def test_a_refused_data_command_never_sent_the_content(answer, error):
    wire = MailWire(smtp={"DATA": answer})

    with pytest.raises(error, match="niente è partito"):
        _send(wire)
    assert wire.messages == []


@pytest.mark.parametrize("verb", ["MAIL", "RCPT"])
@pytest.mark.parametrize("answer, retry, code", [
    ("550 5.1.1 no", False, 550), ("451 4.7.1 dopo", True, 451), ("<html>", True, None),
    (ConnectionResetError(54, "reset"), True, None)])
def test_before_the_content_nothing_has_left(verb, answer, retry, code):
    wire = MailWire(smtp={verb: answer})

    with pytest.raises(ProviderError, match="Niente è partito") as caught:
        _send(wire)
    assert (caught.value.retryable, caught.value.code) == (retry, code)
    assert wire.messages == []


# ── l'accesso ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("answer, error", [
    ("535 5.7.8 credenziali errate", CredentialsRejected),
    ("454 4.7.0 Temporary authentication failure", ProviderUnreachable),
    ("<html>", ProviderUnreachable),
])
def test_a_smtp_login_that_fails_for_now_is_not_a_wrong_password(answer, error):
    with pytest.raises(error):
        _send(MailWire(smtp={"AUTH": answer}))


@pytest.mark.parametrize("answer, error", [
    ("NO [AUTHENTICATIONFAILED] Invalid credentials", CredentialsRejected),
    ("NO accesso negato", CredentialsRejected),
    ("NO [UNAVAILABLE] Temporary authentication failure", ProviderUnreachable),
    (ConnectionResetError(54, "reset"), ProviderUnreachable),
])
def test_an_imap_login_that_fails_for_now_is_not_a_wrong_password(answer, error):
    with pytest.raises(error):
        _read(MailWire(imap={"LOGIN": answer}))


def test_a_password_with_accents_is_sent_in_utf_8():
    """``smtplib`` e ``imaplib`` scrivono in ASCII: usciva un UnicodeEncodeError."""
    import base64

    password = "perché1!"
    wire = MailWire()
    transport = mailbox_transport(wire, password=password)

    asyncio.run(transport.transmit(FILE, _Invoice()))
    asyncio.run(transport.read_mailbox())

    [auth] = wire.said("AUTH")
    assert base64.b64decode(auth.split(" ")[2]).decode("utf-8") == f"\0{USER}\0{password}"
    assert wire.said("AUTHENTICATE") and not wire.said("LOGIN")


@pytest.mark.parametrize("wire", [
    MailWire(smtp={"EHLO": "250-pec.example\r\n250 AUTH LOGIN"}), MailWire(imap={"capability": "IMAP4rev1"})])
def test_a_server_that_cannot_take_accents_is_said_in_words(wire):
    transport = mailbox_transport(wire, password="perché1!")

    with pytest.raises(ProviderConfigError, match="lettere accentate") as caught:
        asyncio.run(transport.check_access())
    assert "perché1!" not in str(caught.value)


# ── la lettura ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("command", ["EXAMINE", "SEARCH", "FETCH 1"])
@pytest.mark.parametrize("fault", [ConnectionResetError(54, "reset"), TimeoutError("timed out")])
def test_a_connection_lost_while_reading_is_a_provider_error(command, fault):
    """Un lavoro periodico prende ``ProviderError``: un errore di Python lo fermava."""
    with pytest.raises(ProviderUnreachable) as caught:
        _read(MailWire(imap={command: fault}, mailbox={1: _sdi("RC")}))
    assert caught.value.retryable


def test_a_command_the_server_does_not_understand_is_a_provider_error():
    with pytest.raises(ProviderError, match="BAD") as caught:
        _read(MailWire(imap={"SEARCH": "BAD Could not parse command"}))
    assert not isinstance(caught.value, ProviderUnreachable)


@pytest.mark.parametrize("reply, error", [
    ("NO [UNAVAILABLE] Temporary failure", ProviderUnreachable),
    ("NO [EXPIRED] Password expired", CredentialsRejected),
    ("NO [NONEXISTENT] Unknown mailbox", ProviderError),
])
def test_a_folder_that_does_not_open_says_why(reply, error):
    with pytest.raises(error, match=r"'INBOX'.*" + reply.split("] ")[1]):
        _read(MailWire(imap={"EXAMINE": reply}))


@pytest.mark.parametrize("folder, wire_name", [
    ("INBOX", '"INBOX"'),
    ("Ricevute SdI", '"Ricevute SdI"'),
    ('Dette "vere"', '"Dette \\"vere\\""'),
    ("Attività", '"Attivit&AOA-"'),                 # RFC 3501 §5.1.3
    ("Ricevute & Fatture", '"Ricevute &- Fatture"'),
    ("台北", '"&U,BTFw-"'),                          # il primo esempio della RFC, senza il resto
    ('"INBOX.SdI"', '"INBOX.SdI"'),                 # già fra virgolette: com'è
])
def test_a_folder_name_travels_as_imap_wants_it(folder, wire_name):
    wire = MailWire()

    asyncio.run(mailbox_transport(wire, mailbox=folder).read_mailbox())

    [line] = [talk_line for talk_line in wire.talks[0].lines if "EXAMINE" in talk_line]
    assert line.split(" ", 2)[2] == wire_name


def test_the_search_date_does_not_follow_the_system_language():
    """Con ``LC_TIME`` in italiano ``%b`` è «dic», e IMAP risponde BAD."""
    before = locale.setlocale(locale.LC_TIME)
    try:
        locale.setlocale(locale.LC_TIME, "it_IT.UTF-8")
    except locale.Error:
        pytest.skip("il sistema non ha la lingua italiana")
    try:
        wire = MailWire()
        _read(wire, since=dt.date(2026, 12, 6))
    finally:
        locale.setlocale(locale.LC_TIME, before)
    [search] = wire.said("SEARCH")
    assert search.endswith("SINCE 06-Dec-2026")


@pytest.mark.parametrize("answer", ["NO [SERVERBUG] Internal error", "OK fatto"])
def test_a_receipt_that_was_not_read_is_read_again_next_time(answer):
    """``last_uid`` si salva: se passava oltre, quello scarto era perso."""
    refused = _sdi("NS", findings=[Finding(code="00404", message="Fattura duplicata")])
    wire = MailWire(imap={"FETCH 2": answer}, mailbox={1: _sdi("RC"), 2: refused, 3: _sdi("RC")})

    first = _read(wire)

    assert [r.uid for r in first.receipts] == [1, 3], "le altre si leggono lo stesso"
    assert first.last_uid == 1
    assert any("UID 2" in problem for problem in first.problems)
    again = _read(MailWire(mailbox=wire.mailbox), after_uid=first.last_uid)
    assert [r.receipt.kind for r in again.receipts] == ["NS", "RC"] and again.last_uid == 3


# ── le ricevute del gestore, e la ripresa ───────────────────────────────────


def _original():
    from email import policy
    from email.message import EmailMessage

    message = EmailMessage(policy=policy.SMTP)
    message["From"], message["To"], message["Subject"] = USER, "sdi01@pec.fatturapa.it", f"Invio file {FILENAME}"
    message.set_content("Trasmissione")
    message.add_attachment(XML, maintype="application", subtype="xml", filename=FILENAME)
    return message


def test_our_own_invoice_quoted_by_a_receipt_is_not_a_received_one():
    """La ricevuta di consegna riporta il messaggio mandato, fattura compresa."""
    read = _read(MailWire(mailbox={1: provider_receipt("avvenuta-consegna", original=_original())}))

    assert read.invoices == [] and read.receipts == []
    assert read.assigned_address is None, "«posta-certificata@…» non è l'indirizzo di SdI"
    assert [c.kind for c in read.certifications] == ["avvenuta-consegna"]


@pytest.mark.parametrize("sender", ["chiunque@pec.example.it", "sdi01@pec.fatturapa.it.example.com",
                                    "sdi01@finto-pec.fatturapa.it", '"sdi01@pec.fatturapa.it" <x@pec.example.it>'])
def test_a_file_named_like_a_receipt_counts_only_from_sdi(sender):
    """Una «consegnata» contraffatta chiuderebbe una fattura che SdI ha scartato."""
    receipt = build_receipt("RC", flow="b2b", sdi_id="1", invoice_filename=FILENAME, content=XML,
                            received_at=dt.datetime(2026, 12, 1, 10, tzinfo=dt.UTC), event_at=None, findings=[])
    files = [(receipt.name, receipt.content), ("IT09876543217_00009.xml", XML)]
    read = _read(MailWire(mailbox={1: sdi_message(files, sdi=sender)}))

    assert (read.receipts, read.invoices, read.assigned_address) == ([], [], None)
    assert len(read.problems) == 2 and all("non viene da un indirizzo di SdI" in said for said in read.problems)
    genuine = _read(MailWire(mailbox={1: sdi_message(files)}))
    assert len(genuine.receipts) == len(genuine.invoices) == 1 and genuine.problems == []


def _recover(mailbox, raw=None, **extra):
    transport = mailbox_transport(MailWire(mailbox=mailbox), **extra)
    return asyncio.run(transport.recover(FILE, _Invoice(), raw=raw))


@pytest.mark.parametrize("mailbox, state, resend", [
    ({1: provider_receipt("accettazione")}, "received", False),
    ({1: _sdi("RC")}, "received", False),
    ({1: provider_receipt("non-accettazione")}, "not_received", True),
    ({}, "unknown", True),
    ({1: provider_receipt("accettazione", about="IT01234567897_00002.xml")}, "unknown", True),
])
def test_recover_reads_what_became_of_the_message(mailbox, state, resend):
    found = _recover(mailbox)

    assert found.state == state
    assert found.safe_to_resend is resend
    assert (found.result is not None) is (state == "received")


def test_recover_recognises_the_message_by_its_id():
    receipt = provider_receipt("accettazione", about="un altro oggetto", message_id="<1@pec.trattoria.it>")

    assert _recover({1: receipt}, {"message_id": "<1@pec.trattoria.it>"}).state == "received"
    assert _recover({1: receipt}, {"message_id": "<2@pec.trattoria.it>"}).state == "unknown"


def test_without_imap_recover_says_what_it_cannot_know():
    found = _recover({}, imap_host="")

    assert found.state == "unknown" and "imap_host" in found.message


# ── lo stesso nome due volte (00002) ────────────────────────────────────────

#: Un'altra fattura uscita con lo stesso progressivo: succede a chi lascia al
#: renderer il ``00001`` di serie.
OTHER = XML.replace(b"'x'", b"'y'")


def _status(*messages):
    transport = mailbox_transport(MailWire(mailbox=dict(enumerate(messages, start=1))))
    return asyncio.run(transport.fetch_status(FILENAME))


@pytest.mark.parametrize("messages", [
    [_sdi("RC"), _sdi("NS", "00002")],             # la stessa impronta
    [_sdi("RC"), _sdi("NS", "00002", "00404")],    # SdI ha anche lo stesso numero
    [_sdi("NS", "00002", "00404", flow="pa"), _sdi("RC", flow="pa")],
])
def test_the_same_document_sent_twice_keeps_the_outcome_of_the_first(messages):
    status = _status(*messages)
    assert status.status == "delivered" and status.raw["repeated_name"] == "same"


def test_the_same_document_sent_twice_waits_for_the_first():
    status = _status(_sdi("NS", "00002", "00404"))
    assert status.status == "pending" and "primo invio" in status.message


def test_another_document_with_the_same_name_is_not_delivered():
    """Il primo è consegnato, il secondo SdI non l'ha preso: «consegnata» sarebbe falso per uno dei due."""
    status = _status(_sdi("RC"), _sdi("NS", "00002", content=OTHER))
    assert status.status == "unknown" and status.raw["repeated_name"] == "other"
    assert "non è stato preso" in status.message and "nome nuovo" in status.message


def test_a_corrected_file_sent_with_the_old_name_is_still_rejected():
    """Dopo uno scarto si rimanda «rinominando il file»: chi non lo fa legge perché."""
    status = _status(_sdi("NS", "00423"), _sdi("NS", "00002", content=OTHER))
    assert status.status == "rejected"
    assert "00423" in status.message and "00002" in status.message and "nome nuovo" in status.message


def test_a_name_already_used_long_ago_is_not_a_wait():
    """Senza le ricevute del primo non si sa di chi è il nome, e lo si dice."""
    status = _status(_sdi("NS", "00002"))
    assert status.status == "unknown" and "altra fattura" in status.message


def test_without_the_hash_the_outcome_of_the_first_carries_a_warning():
    """Le ricevute della pubblica amministrazione non portano l'impronta."""
    status = _status(_sdi("RC", flow="pa"), _sdi("NS", "00002", flow="pa"))
    assert status.status == "delivered" and status.raw["repeated_name"] == "unknown"
    assert "altra fattura" in status.message


def test_recover_does_not_mistake_another_document_for_this_one():
    found = _recover({1: _sdi("RC", content=OTHER)})
    assert found.state == "unknown" and found.result is None and not found.safe_to_resend
    assert "progressivo nuovo" in found.message

    assert _recover({1: _sdi("RC", content=OTHER), 2: _sdi("RC")}).state == "received", "la sua impronta c'è"
    assert _recover({1: _sdi("NS", "00002", content=OTHER)}).state == "received", "è l'altro a essere stato scartato"


def test_a_notification_says_which_invoice_it_is_about():
    notification = _read(MailWire(mailbox={1: _sdi("RC")})).receipts[0].to_notification()
    assert notification.provider_id == FILENAME
    xml = build_receipt("NS", flow="b2b", sdi_id="1", invoice_filename=FILENAME, content=XML,
                        received_at=dt.datetime(2026, 12, 1, 10, tzinfo=dt.UTC), event_at=None,
                        findings=[Finding(code="00404", message="x")]).content
    assert mailbox_transport(MailWire()).parse_notification({"xml": xml}).provider_id == FILENAME


# ── la diagnosi e i log ─────────────────────────────────────────────────────


def test_the_access_check_opens_both_servers_and_sends_nothing():
    wire = MailWire()
    transport = mailbox_transport(wire)

    report = asyncio.run(transport.check())

    assert report.access == "accepted" and report.ready
    assert report.addresses == ("smtp://smtps.pec.example", "imap://imaps.pec.example")
    assert wire.said("AUTH") and wire.said("LOGIN")
    assert wire.messages == [] and not wire.said("MAIL") and not wire.said("EXAMINE")


def test_every_connection_leaves_an_event_without_secrets():
    events = []
    transport = mailbox_transport(MailWire(), on_request=events.append)

    asyncio.run(transport.check_access())
    asyncio.run(transport.transmit(FILE, _Invoice()))
    asyncio.run(transport.read_mailbox())

    assert [(e.method, e.host) for e in events] == [
        ("SMTP", "smtps.pec.example"), ("IMAP", "imaps.pec.example"),
        ("SMTP", "smtps.pec.example"), ("IMAP", "imaps.pec.example")]
    assert events[2].status == 250 and all(e.environment == "production" for e in events)
    assert not any(secret in str(event) for event in events for secret in (PASSWORD, USER, FILENAME))


def test_a_failed_connection_leaves_its_event_too():
    events = []

    with pytest.raises(CredentialsRejected):
        _send(MailWire(smtp={"AUTH": "535 no"}), on_request=events.append)
    [event] = events
    assert event.status is None and event.error == "CredentialsRejected"


def test_smtplib_still_returns_minus_one_for_a_line_it_cannot_read():
    """Se cambiasse, la difesa di ``_data`` andrebbe rivista."""
    smtp = MailWire(smtp={"NOOP": "<html>"}).smtp("h", 1, timeout=1, security="ssl", context=None)

    assert isinstance(smtp, smtplib.SMTP) and smtp.noop()[0] == -1

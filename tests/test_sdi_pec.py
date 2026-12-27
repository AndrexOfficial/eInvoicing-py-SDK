"""SdI via PEC, automated: real SMTP and IMAP on the wire, against servers in
this file (standard library, TLS with a certificate made for the test).

A mocked ``smtplib`` would have proved the transport against the author's own
idea of SMTP. These servers speak the protocol over a real TLS socket, so the
certificate check, the login, the envelope, the DATA phase and the way the
connection can die are the library's, not the test's.
"""
import asyncio
import base64
import datetime as dt
import ipaddress
import socket
import socketserver
import ssl
import threading
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

from einvoice.errors import ProviderConfigError, ProviderError, ValidationError
from einvoice.formats.base import RenderedDocument
from einvoice.mock.model import Finding
from einvoice.mock.sdi import build_receipt
from einvoice.onboarding import setup_caveats, setup_guide
from einvoice.signer import sign_cades
from einvoice.transport import TransportConfig, get_transport, preset_for, transport_for_provider
from einvoice.transport.pec import SDI_FIRST_ADDRESS, PecTransport

USER, PASSWORD = "fatture@pec.trattoria.it", "s3greta-della-casella"
FILENAME = "IT01234567897_00001.xml"
XML = b"<?xml version='1.0'?><p:FatturaElettronica xmlns:p='x'/>"


# ── TLS for the test servers ───────────────────────────────────────────────


@pytest.fixture(scope="module")
def tls(tmp_path_factory):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = dt.datetime.now(dt.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([
                x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .sign(key, hashes.SHA256()))
    folder = tmp_path_factory.mktemp("tls")
    cert_file, key_file = folder / "cert.pem", folder / "key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert_file, key_file)
    return {"ca_file": str(cert_file), "server": server, "key": key, "cert": cert}


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _serve(handler_cls, ctx, state):
    server = _Server(("127.0.0.1", 0), handler_cls)
    server.ctx, server.state = ctx, state
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    return server


class _Line:
    def __init__(self, sock):
        self.sock, self.buf = sock, b""

    def readline(self) -> bytes:
        while b"\r\n" not in self.buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError
            self.buf += chunk
        line, _, self.buf = self.buf.partition(b"\r\n")
        return line

    def read_until(self, marker: bytes) -> bytes:
        while marker not in self.buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError
            self.buf += chunk
        data, _, self.buf = self.buf.partition(marker)
        return data


class _Smtp(socketserver.BaseRequestHandler):
    """Implicit-TLS SMTP: EHLO, AUTH PLAIN, MAIL, RCPT, DATA, QUIT."""

    def handle(self):
        st = self.server.state
        try:
            sock = self.server.ctx.wrap_socket(self.request, server_side=True)
        except (ssl.SSLError, OSError):
            return
        io = _Line(sock)

        def say(text: str):
            sock.sendall(text.encode() + b"\r\n")
        try:
            say("220 pec.example ESMTP")
            while True:
                line = io.readline().decode()
                verb = line.split(" ", 1)[0].upper()
                if verb in ("EHLO", "HELO"):
                    say("250-pec.example\r\n250-AUTH PLAIN LOGIN\r\n250 8BITMIME")
                elif verb == "AUTH":
                    raw = base64.b64decode(line.split()[2]).split(b"\0")
                    ok = raw[1].decode() == USER and raw[2].decode() == st.get("password", PASSWORD)
                    say("235 2.7.0 ok" if ok else "535 5.7.8 credenziali errate")
                elif verb == "MAIL":
                    say("250 ok")
                elif verb == "RCPT":
                    st["rcpt"] = line
                    say(st.get("rcpt_reply", "250 ok"))
                elif verb == "DATA":
                    say("354 go")
                    data = io.read_until(b"\r\n.\r\n")
                    if st.get("drop_after_data"):
                        st.setdefault("messages", []).append(data)
                        sock.close()
                        return
                    if st.get("data_reply"):
                        say(st["data_reply"])
                        continue
                    st.setdefault("messages", []).append(data)
                    say("250 ok queued")
                elif verb == "QUIT":
                    say("221 bye")
                    return
                else:
                    say("250 ok")
        except (ConnectionError, OSError):
            return


class _Imap(socketserver.BaseRequestHandler):
    """Implicit-TLS IMAP4rev1, the commands imaplib sends for a read-only pass."""

    def handle(self):
        st = self.server.state
        try:
            sock = self.server.ctx.wrap_socket(self.request, server_side=True)
        except (ssl.SSLError, OSError):
            return
        io = _Line(sock)

        def say(text: str | bytes):
            sock.sendall((text if isinstance(text, bytes) else text.encode()) + b"\r\n")
        mailbox: dict[int, bytes] = st["mailbox"]
        try:
            say("* OK fake IMAP ready")
            while True:
                tag, _, rest = io.readline().decode().partition(" ")
                command, _, args = rest.partition(" ")
                command = command.upper()
                if command == "CAPABILITY":
                    say("* CAPABILITY IMAP4rev1 AUTH=PLAIN")
                    say(f"{tag} OK done")
                elif command == "LOGIN":
                    user, _, password = args.partition(" ")
                    ok = user.strip('"') == USER and password.strip('"') == PASSWORD
                    say(f"{tag} OK logged in" if ok else f"{tag} NO [AUTHENTICATIONFAILED] no")
                elif command in ("SELECT", "EXAMINE"):
                    st["select"] = command
                    say(f"* {len(mailbox)} EXISTS")
                    say(f"{tag} OK [READ-ONLY] done")
                elif command == "UID":
                    sub, _, crit = args.partition(" ")
                    if sub.upper() == "SEARCH":
                        st.setdefault("searches", []).append(crit)
                        low = 1
                        parts = crit.split()
                        if "UID" in parts:
                            low = int(parts[parts.index("UID") + 1].split(":")[0])
                        found = " ".join(str(u) for u in sorted(mailbox) if u >= low)
                        say(f"* SEARCH {found}".rstrip())
                        say(f"{tag} OK done")
                    else:  # FETCH
                        uid = int(crit.split()[0])
                        st.setdefault("fetches", []).append(crit)
                        data = mailbox[uid]
                        say(f"* {uid} FETCH (UID {uid} BODY[] {{{len(data)}}}".encode() + b"\r\n" + data + b")")
                        say(f"{tag} OK done")
                elif command == "LOGOUT":
                    say("* BYE")
                    say(f"{tag} OK bye")
                    return
                else:
                    say(f"{tag} OK")
        except (ConnectionError, OSError):
            return


@pytest.fixture
def smtp(tls):
    state: dict = {}
    server = _serve(_Smtp, tls["server"], state)
    yield server.server_address[1], state
    server.shutdown()
    server.server_close()


def _pec(port_smtp, tls, *, imap_port=None, **extra) -> PecTransport:
    return get_transport("pec", TransportConfig(
        name="pec", username=USER, password=PASSWORD, timeout=5, environment="production",
        extra={"smtp_host": "localhost", "smtp_port": port_smtp, "ca_file": tls["ca_file"],
               "imap_host": "localhost", "imap_port": imap_port, **extra}))


def _rendered(filename=FILENAME, content=XML):
    return RenderedDocument(standard="fatturapa", content=content, mime="application/xml", filename=filename)


class _NoInvoice:
    def validate(self):
        return None


def _parsed(raw: bytes) -> EmailMessage:
    return BytesParser(policy=policy.default).parsebytes(raw)


# ── sending ────────────────────────────────────────────────────────────────


def test_the_invoice_leaves_as_an_attachment_to_the_first_sdi_address(smtp, tls):
    port, state = smtp

    result = asyncio.run(_pec(port, tls).transmit(_rendered(), _NoInvoice()))

    assert result.status == "submitted"
    assert result.provider_id == FILENAME, "the file name is what every receipt quotes back"
    assert f"<{SDI_FIRST_ADDRESS}>" in state["rcpt"]
    sent = _parsed(state["messages"][0])
    assert sent["To"] == SDI_FIRST_ADDRESS and sent["From"] == USER
    [attachment] = list(sent.iter_attachments())
    assert attachment.get_filename() == FILENAME
    assert attachment.get_content_type() == "application/xml"
    assert attachment.get_payload(decode=True) == XML


def test_the_assigned_address_is_used_once_known(smtp, tls):
    port, state = smtp

    asyncio.run(_pec(port, tls, sdi_address="sdi07@pec.fatturapa.it").transmit(_rendered(), _NoInvoice()))

    assert "<sdi07@pec.fatturapa.it>" in state["rcpt"]


def test_several_files_travel_in_one_message(smtp, tls):
    port, state = smtp
    second = _rendered(filename="IT01234567897_00002.xml.p7m", content=b"\x30\x80signed")

    result = asyncio.run(_pec(port, tls).send_files([_rendered(), second]))

    sent = _parsed(state["messages"][0])
    names = [a.get_filename() for a in sent.iter_attachments()]
    assert names == [FILENAME, "IT01234567897_00002.xml.p7m"]
    assert [a.get_content_type() for a in sent.iter_attachments()][1] == "application/pkcs7-mime"
    assert result.raw["files"] == names


@pytest.mark.parametrize("name", ["fattura.xml", "IT123_00001.xml", "IT01234567897_000001.xml",
                                  "IT01234567897_00001.pdf"])
def test_a_name_sdi_would_reject_never_leaves(smtp, tls, name):
    port, state = smtp

    with pytest.raises(ValidationError, match=r"§2\.2"):
        asyncio.run(_pec(port, tls).transmit(_rendered(filename=name), _NoInvoice()))
    assert "messages" not in state


def test_a_message_over_30_mb_is_refused_before_connecting(smtp, tls):
    port, state = smtp

    with pytest.raises(ValidationError, match="30 MB"):
        asyncio.run(_pec(port, tls).transmit(_rendered(content=b"x" * 23_000_000), _NoInvoice()))
    assert "messages" not in state


def test_a_refused_recipient_is_an_error_and_nothing_left(smtp, tls):
    port, state = smtp
    state["rcpt_reply"] = "550 5.1.1 destinatario sconosciuto"

    with pytest.raises(ProviderError) as caught:
        asyncio.run(_pec(port, tls).transmit(_rendered(), _NoInvoice()))

    assert caught.value.status == "error"
    assert "messages" not in state


def test_a_rejected_message_is_an_error(smtp, tls):
    port, state = smtp
    state["data_reply"] = "554 5.6.0 messaggio rifiutato"

    with pytest.raises(ProviderError) as caught:
        asyncio.run(_pec(port, tls).transmit(_rendered(), _NoInvoice()))

    assert caught.value.status == "error"


def test_a_connection_lost_after_the_content_is_an_unknown_outcome(smtp, tls):
    """The provider may have it: retrying under a new name is a second invoice."""
    port, state = smtp
    state["drop_after_data"] = True

    with pytest.raises(ProviderError) as caught:
        asyncio.run(_pec(port, tls).transmit(_rendered(), _NoInvoice()))

    assert caught.value.status == "unknown"
    assert "STESSO nome file" in str(caught.value)
    assert state["messages"], "the content had been handed over"


def test_a_wrong_password_is_refused_without_repeating_it(smtp, tls):
    port, state = smtp
    state["password"] = "un'altra"

    with pytest.raises(ProviderError) as caught:
        asyncio.run(_pec(port, tls).transmit(_rendered(), _NoInvoice()))

    assert PASSWORD not in str(caught.value) and PASSWORD not in str(caught.value.raw)


def test_a_silent_port_says_the_host_may_block_outbound_mail(tls):
    """Railway on its entry plans: the packets vanish, nothing refuses."""
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(1)
    try:
        transport = get_transport("pec", TransportConfig(
            name="pec", username=USER, password=PASSWORD, timeout=0.5, environment="production",
            extra={"smtp_host": "127.0.0.1", "smtp_port": silent.getsockname()[1], "ca_file": tls["ca_file"]}))
        with pytest.raises(ProviderError, match="bloccano la posta in uscita"):
            asyncio.run(transport.transmit(_rendered(), _NoInvoice()))
    finally:
        silent.close()


def test_the_server_certificate_is_checked(smtp, tls):
    port, _ = smtp
    transport = get_transport("pec", TransportConfig(
        name="pec", username=USER, password=PASSWORD, timeout=5, environment="production",
        extra={"smtp_host": "localhost", "smtp_port": port}))   # no ca_file: not trusted

    with pytest.raises(ProviderError):
        asyncio.run(transport.transmit(_rendered(), _NoInvoice()))


def test_plain_text_and_foreign_sdi_addresses_are_refused():
    with pytest.raises(ProviderConfigError):
        get_transport("pec", TransportConfig(name="pec", username=USER, password=PASSWORD,
                                             environment="production",
                                             extra={"smtp_host": "h", "smtp_security": "plain"}))
    with pytest.raises(ProviderConfigError):
        get_transport("pec", TransportConfig(name="pec", username=USER, password=PASSWORD,
                                             environment="production",
                                             extra={"smtp_host": "h", "sdi_address": "x@evil.example"}))
    with pytest.raises(ProviderConfigError):
        get_transport("pec", TransportConfig(name="pec", username=USER, password=PASSWORD,
                                             environment="production"))


def test_plain_imap_is_refused_too():
    with pytest.raises(ProviderConfigError):
        get_transport("pec", TransportConfig(name="pec", username=USER, password=PASSWORD,
                                             environment="production",
                                             extra={"smtp_host": "h", "imap_security": "none"}))


# ── reading the mailbox ─────────────────────────────────────────────────────

SDI_ID = "123456789"


def _receipt(kind, *, flow="b2b", findings=None, at=None):
    return build_receipt(kind, flow=flow, sdi_id=SDI_ID, invoice_filename=FILENAME, content=XML,
                         received_at=dt.datetime(2026, 12, 1, 10, tzinfo=dt.UTC), event_at=at,
                         findings=findings)


def _pec_envelope(inner: EmailMessage, sdi: str = "sdi07@pec.fatturapa.it") -> bytes:
    """A certified message as a PEC provider wraps it: the original travels as
    ``postacert.eml``, the envelope speaks «per conto di» SdI."""
    outer = EmailMessage(policy=policy.SMTP)
    outer["From"] = f'"Per conto di: {sdi}" <posta-certificata@pec.example>'
    outer["Reply-To"] = sdi
    outer["To"] = USER
    outer["Subject"] = "POSTA CERTIFICATA: " + (inner["Subject"] or "")
    outer.set_content("Messaggio di posta certificata")
    outer.add_attachment(b"<postacert tipo='posta-certificata'/>", maintype="application", subtype="xml",
                         filename="daticert.xml")
    outer.add_attachment(inner)
    return outer.as_bytes()


def _sdi_message(attachments: list[tuple[str, bytes]], sdi="sdi07@pec.fatturapa.it") -> bytes:
    inner = EmailMessage(policy=policy.SMTP)
    inner["From"] = sdi
    inner["To"] = USER
    inner["Subject"] = "Messaggio SdI"
    inner.set_content("Notifica")
    for name, data in attachments:
        inner.add_attachment(data, maintype="application", subtype="xml", filename=name)
    return _pec_envelope(inner, sdi)


@pytest.fixture
def imap(tls):
    state: dict = {"mailbox": {}}
    server = _serve(_Imap, tls["server"], state)
    yield server.server_address[1], state
    server.shutdown()
    server.server_close()


def _signed_invoice(tls) -> bytes:
    p12 = pkcs12.serialize_key_and_certificates(b"t", tls["key"], tls["cert"], None,
                                                serialization.NoEncryption())
    return sign_cades(XML, p12)


def test_receipts_invoices_and_the_assigned_address_come_out_of_the_mailbox(imap, tls):
    port, state = imap
    ns = _receipt("NS", findings=[Finding(code="00404", message="Fattura duplicata")])
    state["mailbox"].update({
        3: _sdi_message([(ns.name, ns.content)], sdi="sdi03@pec.fatturapa.it"),
        5: _sdi_message([("IT09876543217_0000A.xml.p7m", _signed_invoice(tls)),
                         ("IT09876543217_0000A_MT_001.xml", _receipt("MT").content)],
                        sdi="sdi05@pec.fatturapa.it"),
        8: _sdi_message([("IT01234567897_00009_RC_001.xml", b"<rotto")]),
    })

    read = asyncio.run(_pec(None, tls, imap_port=port).read_mailbox())

    [receipt] = read.receipts
    assert receipt.receipt.kind == "NS"
    assert receipt.receipt.errors[0].code == "00404"
    assert receipt.attachment == ns.name and receipt.uid == 3
    [invoice] = read.invoices
    assert invoice.content == XML and invoice.signed, "the .p7m is opened, not verified"
    assert invoice.metadata is not None and invoice.sdi_id == SDI_ID
    assert read.assigned_address == "sdi05@pec.fatturapa.it", "the latest SdI address wins"
    assert read.last_uid == 8
    assert len(read.problems) == 1 and "UID 8" in read.problems[0]
    assert state["select"] == "EXAMINE", "read-only: nothing is marked or moved"
    assert all("BODY.PEEK[]" in f for f in state["fetches"])


def test_a_second_pass_reads_only_what_arrived_since(imap, tls):
    port, state = imap
    rc = _receipt("RC")
    state["mailbox"].update({4: _sdi_message([(rc.name, rc.content)]), 9: _sdi_message([(rc.name, rc.content)])})

    read = asyncio.run(_pec(None, tls, imap_port=port).read_mailbox(after_uid=4))

    assert [r.uid for r in read.receipts] == [9]
    assert any("UID 5:*" in s for s in state["searches"])


def test_fetch_status_answers_with_the_furthest_receipt(imap, tls):
    """Receipts arrive out of order: an RC read after the DT must not win."""
    port, state = imap
    dt_ = _receipt("DT", flow="pa", at=dt.datetime(2026, 12, 16, tzinfo=dt.UTC))
    rc = _receipt("RC", flow="pa", at=dt.datetime(2026, 12, 1, 11, tzinfo=dt.UTC))
    state["mailbox"].update({1: _sdi_message([(dt_.name, dt_.content)]), 2: _sdi_message([(rc.name, rc.content)])})

    status = asyncio.run(_pec(None, tls, imap_port=port).fetch_status(FILENAME))

    assert status.status == "accepted" and status.sdi_status == "DT"
    assert status.raw["receipts"] == ["DT", "RC"]


def test_no_receipt_yet_is_pending(imap, tls):
    port, _ = imap

    status = asyncio.run(_pec(None, tls, imap_port=port).fetch_status(FILENAME))

    assert status.status == "pending"


def test_a_wrong_imap_password_is_a_provider_error(imap, tls):
    port, _ = imap
    transport = get_transport("pec", TransportConfig(
        name="pec", username=USER, password="altra", timeout=5, environment="production",
        extra={"smtp_host": "localhost", "imap_host": "localhost", "imap_port": port, "ca_file": tls["ca_file"]}))

    with pytest.raises(ProviderError) as caught:
        asyncio.run(transport.read_mailbox())
    assert "altra" not in str(caught.value)


# ── the preset ─────────────────────────────────────────────────────────────


def test_the_preset_builds_the_transport_with_the_servers_in_extra():
    transport = transport_for_provider("sdi_pec", username=USER, password=PASSWORD, environment="production",
                                       smtp_host="smtps.pec.example", imap_host="imaps.pec.example")

    assert isinstance(transport, PecTransport)
    assert transport.config.extra["smtp_host"] == "smtps.pec.example"
    assert transport.config.extra["imap_host"] == "imaps.pec.example"
    assert transport.environment == "production", "SdI has no test environment for PEC"


def test_the_guide_asks_for_a_mailbox_not_for_a_base_url():
    guide = setup_guide("sdi_pec", "it")

    keys = [f["key"] for f in guide["credentials"]]
    assert keys == ["username", "password", "smtp_host", "imap_host"]
    assert guide["verification_label"] is None, "no HTTP paths to confirm on a mailbox"
    steps = [s["key"] for s in guide["steps"]]
    assert steps[:2] == ["step.pec_mailbox", "step.pec_assigned_address"]
    assert "step.sandbox_none" in steps and "step.test_before_live" not in steps
    assert not {"step.ask_base_url", "step.known_base_url"} & set(steps)
    for named, switch in ((False, "step.sandbox_switch_inert"), (True, "step.sandbox_switch_stops")):
        caveats = {c.key for c in setup_caveats(preset_for("sdi_pec"), named_environment=named)}
        assert {"step.smtp_may_be_blocked", switch} <= caveats
        assert "step.confirm_paths" not in caveats

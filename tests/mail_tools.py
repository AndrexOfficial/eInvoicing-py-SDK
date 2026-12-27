"""Un gestore PEC in memoria: ``smtplib`` e ``imaplib`` veri, server scritto qui.

Il filo della prova consegna oggetti delle librerie standard collegati a una
conversazione, senza rete e senza TLS: ciò che si prova è come il pacchetto
legge le loro risposte, comprese quelle che non hanno senso.
"""
from __future__ import annotations

import imaplib
import smtplib
from email import policy
from email.message import EmailMessage
from typing import Any

from einvoice.transport import TransportConfig
from einvoice.transport.pec import PecTransport

USER, PASSWORD = "fatture@pec.trattoria.it", "s3greta-della-casella"
FILENAME = "IT01234567897_00001.xml"

#: Una risposta: il testo, oppure il guasto che la impedisce.
Reply = str | Exception


class _Talk:
    """Il capo del server: legge righe intere, prepara ciò che il client leggerà."""

    def __init__(self, greeting: str, replies: dict[str, Reply]):
        self.replies = replies
        self.received = b""
        self.outgoing = greeting.encode() + b"\r\n"
        self.failure: Exception | None = None
        self.lines: list[str] = []

    def say(self, reply: Reply) -> None:
        if isinstance(reply, Exception):
            self.failure = reply
        else:
            self.outgoing += reply.encode() + b"\r\n"

    def sendall(self, data: bytes) -> None:
        self.received += data
        while self.take():
            pass

    send = sendall

    def take(self) -> bool:
        line, found, rest = self.received.partition(b"\r\n")
        if not found:
            return False
        self.received = rest
        self.lines.append(line.decode("utf-8"))
        self.answer(line.decode("utf-8"))
        return True

    def answer(self, line: str) -> None:
        raise NotImplementedError

    def readline(self, _limit: int = -1) -> bytes:
        if not self.outgoing and self.failure is not None:
            raise self.failure
        line, found, self.outgoing = self.outgoing.partition(b"\n")
        return line + found

    def read(self, size: int) -> bytes:
        data, self.outgoing = self.outgoing[:size], self.outgoing[size:]
        return data

    def makefile(self, _mode: str = "rb") -> _Talk:
        return self

    def close(self) -> None:
        """Niente da chiudere: la conversazione è in memoria."""


class SmtpTalk(_Talk):
    """``replies``: per verbo (``AUTH``, ``MAIL``…); ``.`` è la fine del contenuto."""

    def __init__(self, replies: dict[str, Reply]):
        super().__init__("220 pec.example ESMTP", replies)
        self.messages: list[bytes] = []
        self._content = False

    def take(self) -> bool:
        if not self._content:
            return super().take()
        body, found, rest = self.received.partition(b"\r\n.\r\n")
        if not found:
            return False
        self.received, self._content = rest, False
        self.messages.append(body)
        self.say(self.replies.get(".", "250 ok"))
        return True

    def answer(self, line: str) -> None:
        verb = line.split(" ", 1)[0].upper()
        usual = {"EHLO": "250-pec.example\r\n250 AUTH PLAIN LOGIN", "AUTH": "235 2.7.0 ok",
                 "DATA": "354 go", "QUIT": "221 bye"}.get(verb, "250 ok")
        reply = self.replies.get(verb, usual)
        self._content = verb == "DATA" and reply == "354 go"
        self.say(reply)


class ImapTalk(_Talk):
    """``replies``: per comando (``LOGIN``, ``EXAMINE``, ``SEARCH``, ``FETCH 3``)."""

    def __init__(self, replies: dict[str, Reply], mailbox: dict[int, bytes]):
        super().__init__("* OK pronto", replies)
        self.mailbox = mailbox
        self._challenged = ""

    def answer(self, line: str) -> None:
        if self._challenged:
            tag, self._challenged = self._challenged, ""
            self.say(f"{tag} OK entrato")
            return
        tag, _, rest = line.partition(" ")
        words = rest.split(" ")
        command = words[1] if words[0] == "UID" else words[0]
        name = f"FETCH {words[2]}" if command == "FETCH" else command
        given = self.replies.get(name)
        if given is not None:
            self.say(given if isinstance(given, Exception) else f"{tag} {given}")
            return
        if command == "AUTHENTICATE":
            self._challenged = tag
            self.outgoing += b"+ \r\n"
            return
        if command == "CAPABILITY":
            self.say(f"* CAPABILITY {self.replies.get('capability', 'IMAP4rev1 AUTH=PLAIN')}")
        elif command == "SEARCH":
            self.say("* SEARCH " + " ".join(map(str, sorted(self.mailbox))))
        elif command == "FETCH":
            body = self.mailbox[int(words[2])]
            self.outgoing += f"* 1 FETCH (UID {words[2]} BODY[] {{{len(body)}}}\r\n".encode() + body + b")\r\n"
        self.say(f"{tag} OK fatto")


class _Smtp(smtplib.SMTP):
    def __init__(self, talk: SmtpTalk):
        self._talk = talk
        super().__init__("pec.example", 465)

    def _get_socket(self, host: str, port: int, timeout: float) -> Any:
        return self._talk


class _Imap(imaplib.IMAP4):
    def __init__(self, talk: ImapTalk):
        self._talk = talk
        super().__init__("pec.example", 993)

    def open(self, host: str = "", port: int = 993, timeout: float | None = None) -> None:
        self.sock = self._talk  # type: ignore[assignment]

    def read(self, size: int) -> bytes:
        return self._talk.read(size)

    def readline(self) -> bytes:
        return self._talk.readline()

    def send(self, data: bytes) -> None:  # type: ignore[override]
        self._talk.sendall(data)

    def shutdown(self) -> None:
        """Niente da chiudere."""


class MailWire:
    """Il filo di una casella: ``smtp`` e ``imap`` sono le risposte da dare al
    posto di quelle solite; ``mailbox`` i messaggi, per UID."""

    simulated = False

    def __init__(self, *, smtp: dict[str, Reply] | None = None, imap: dict[str, Reply] | None = None,
                 mailbox: dict[int, bytes] | None = None):
        self._smtp, self._imap, self.mailbox = smtp or {}, imap or {}, mailbox or {}
        self.talks: list[_Talk] = []

    def smtp(self, host: str, port: int, *, timeout: float, security: str, context: Any) -> smtplib.SMTP:
        talk = SmtpTalk(self._smtp)
        self.talks.append(talk)
        return _Smtp(talk)

    def imap(self, host: str, port: int, *, timeout: float, security: str, context: Any) -> imaplib.IMAP4:
        talk = ImapTalk(self._imap, self.mailbox)
        self.talks.append(talk)
        return _Imap(talk)

    def http(self, *, timeout: float = 30.0, verify: Any = True) -> Any:
        raise AssertionError("la PEC non apre connessioni HTTP")

    def said(self, verb: str) -> list[str]:
        """Le righe mandate dal client che cominciano con questo comando."""
        return [line for talk in self.talks for line in talk.lines
                if verb in (line.split(" ")[:1] + line.split(" ")[1:2] + line.split(" ")[2:3])]

    @property
    def messages(self) -> list[bytes]:
        return [m for talk in self.talks if isinstance(talk, SmtpTalk) for m in talk.messages]


def mailbox_transport(wire: MailWire, *, password: str = PASSWORD, on_request: Any = None,
                      **extra: Any) -> PecTransport:
    """Il trasporto PEC sulla casella di prova. L'ambiente è la produzione: la
    PEC non ne ha un altro, e il filo non esce dalla memoria."""
    return PecTransport(TransportConfig(
        name="sdi_pec", username=USER, password=password, environment="production", wire=wire,
        on_request=on_request,
        extra={"smtp_host": "smtps.pec.example", "imap_host": "imaps.pec.example", **extra}))


def provider_receipt(kind: str, *, about: str = FILENAME, message_id: str | None = None,
                     original: EmailMessage | None = None) -> bytes:
    """Una ricevuta del gestore PEC (``X-Ricevuta``, RFC 6109 §8.1.2) su un
    messaggio mandato da questa casella."""
    receipt = EmailMessage(policy=policy.SMTP)
    receipt["X-Ricevuta"] = kind
    receipt["From"] = "posta-certificata@pec.fatturapa.it"
    receipt["To"] = USER
    receipt["Subject"] = f"{kind.upper()}: Invio file {about}"
    if message_id:
        receipt["X-Riferimento-Message-ID"] = message_id
    receipt.set_content("Ricevuta")
    if original is not None:
        receipt.add_attachment(original, filename="postacert.eml")
    return receipt.as_bytes()


def sdi_message(attachments: list[tuple[str, bytes]], *, sdi: str = "sdi07@pec.fatturapa.it") -> bytes:
    """Un messaggio di SdI come arriva nella casella."""
    message = EmailMessage(policy=policy.SMTP)
    message["From"], message["To"], message["Subject"] = sdi, USER, "Messaggio SdI"
    message.set_content("Notifica")
    for name, data in attachments:
        message.add_attachment(data, maintype="application", subtype="xml", filename=name)
    return message.as_bytes()

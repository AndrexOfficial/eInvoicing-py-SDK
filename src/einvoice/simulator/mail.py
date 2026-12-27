"""La posta in memoria: SMTP e IMAP senza una rete di mezzo.

A spedire e a leggere sono ``smtplib`` e ``imaplib`` veri: cambia solo il
collegamento, che al posto di un socket ha un server che risponde riga per riga.
Un tempo scaduto, una risposta strana, un nome di cartella che il protocollo non
ammette passano dalla libreria standard come in produzione.

Cosa arriva nella casella lo decide il servizio
(:mod:`einvoice.simulator.services.pec`).
"""
from __future__ import annotations

import base64
import binascii
import errno
import imaplib
import re
import smtplib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, ClassVar

from .model import AnswerLost, SimRequest, SimResponse

if TYPE_CHECKING:
    from .provider import SimulatedProvider
    from .scenarios import Fault
    from .services.pec import PecService

__all__ = ["Mailbox", "MailServer", "StoredMessage"]

_HOST = "mail.simulator.invalid"
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_IMAP_DATE = re.compile(rf"(\d{{1,2}})-({'|'.join(_MONTHS)})-(\d{{4}})")
_UID_RANGE = re.compile(r"(\d+|\*)(?::(\d+|\*))?")
_ADDRESS = re.compile(rb"^[A-Z]+ (?:FROM|TO):\s*<([^>]*)>", re.IGNORECASE)
_IMAP_WORD = re.compile(rb'"((?:[^"\\]|\\.)*)"|(\([^)]*\))|(\S+)')
_WHOLE_MESSAGE = frozenset({"BODY.PEEK[]", "BODY[]", "RFC822"})
#: Che cos'altro si può chiedere di un messaggio.
_FACTS = frozenset({"UID", "INTERNALDATE"})
_CAPABILITIES = "IMAP4rev1 AUTH=PLAIN"


@dataclass(frozen=True)
class StoredMessage:
    """Un messaggio arrivato: il numero e il contenuto non cambiano più."""

    uid: int
    at: datetime
    content: bytes


class Mailbox:
    """I messaggi di una casella, nell'ordine in cui sono arrivati."""

    def __init__(self, now: Callable[[], datetime]) -> None:
        self._now = now
        self.messages: list[StoredMessage] = []

    def deliver(self, content: bytes, at: datetime | None = None) -> StoredMessage:
        """Fa arrivare un messaggio qualunque, anche uno che nessun fornitore manderebbe."""
        uid = self.messages[-1].uid + 1 if self.messages else 1
        message = StoredMessage(uid, at or self._now(), bytes(content))
        self.messages.append(message)
        return message


class MailServer:
    """I collegamenti verso la posta di un fornitore simulato."""

    def __init__(self, provider: SimulatedProvider, service: PecService) -> None:
        self._provider = provider
        self._service = service

    def smtp(self) -> smtplib.SMTP:
        """:raises OSError: il collegamento non si è aperto, come con ``smtplib``."""
        return _Smtp(_SmtpServer(self._provider, self._service))

    def imap(self) -> imaplib.IMAP4:
        """:raises OSError: il collegamento non si è aperto, come con ``imaplib``."""
        return _Imap(_ImapServer(self._provider, self._service))


# ── i due client della libreria standard, senza socket ─────────────────────


class _Smtp(smtplib.SMTP):
    def __init__(self, server: _SmtpServer) -> None:
        self._server = server
        # Il nome locale è dato: senza, smtplib lo chiederebbe al DNS.
        super().__init__(_HOST, 465, local_hostname=_HOST)

    def _get_socket(self, host: str, port: int, timeout: float) -> _SmtpServer:
        self._server.connect()
        return self._server


class _Imap(imaplib.IMAP4):
    def __init__(self, server: _ImapServer) -> None:
        self._server = server
        super().__init__(_HOST, 993)

    def open(self, host: str = "", port: int = 993, timeout: float | None = None) -> None:
        self.host, self.port = host, port
        self._server.connect()

    def read(self, size: int) -> bytes:
        return self._server.read(size)

    def readline(self) -> bytes:
        return self._server.readline()

    def send(self, data: bytes) -> None:  # type: ignore[override]
        self._server.sendall(data)

    def shutdown(self) -> None:
        self._server.close()


# ── i due server ───────────────────────────────────────────────────────────


class _Conversation:
    """Un server che parla a righe; ciò che scrive aspetta di essere letto."""

    protocol: ClassVar[str] = ""

    def __init__(self, provider: SimulatedProvider, service: PecService) -> None:
        self._provider = provider
        self._service = service
        self._received = bytearray()
        self._answers = bytearray()
        self._open = False
        self._lost: OSError | None = None
        self._fault: Fault | None = None

    # ── come lo vede il programma ─────────────────────────────────────
    def connect(self) -> None:
        raise NotImplementedError

    def sendall(self, data: bytes) -> None:
        if not self._open:
            raise BrokenPipeError(errno.EPIPE, "Broken pipe")
        self._received += data
        while self._open and self._lost is None and self._take():
            pass

    def makefile(self, _mode: str = "rb") -> _Conversation:
        return self

    def readline(self, limit: int = -1) -> bytes:
        end = self._answers.find(b"\n") + 1 or len(self._answers)
        return self.read(end if limit < 0 else min(end, limit))

    def read(self, size: int) -> bytes:
        if self._answers:
            taken = bytes(self._answers[:size])
            del self._answers[:size]
            return taken
        if self._lost is not None:
            raise self._lost
        if self._open:
            raise TimeoutError("timed out")  # un server che non dice niente
        return b""

    def close(self) -> None:
        self._open = False

    # ── come risponde il server ───────────────────────────────────────
    def _take(self) -> bool:
        """Elabora la prossima riga arrivata; ``False`` se non è ancora intera."""
        end = self._received.find(b"\r\n")
        if end < 0:
            return False
        line = bytes(self._received[:end])
        del self._received[:end + 2]
        self._line(line)
        return True

    def _line(self, line: bytes) -> None:
        raise NotImplementedError

    def _say(self, text: str) -> None:
        self._answers += text.encode("utf-8") + b"\r\n"

    def _draw(self, operation: str, *, begins: bool = False) -> Fault | None:
        return self._provider.draw(operation, begins=begins)[1]

    def _record(self, operation: str, command: str, status: int | str | None, reply: str = "", *,
                headers: dict[str, str] | None = None, body: bytes = b"",
                answer: bytes = b"", outcome: str = "answered") -> None:
        """Uno scambio nel registro. Le credenziali non ci arrivano nemmeno."""
        request = SimRequest(method=self.protocol, path=command, headers=headers or {}, body=body)
        kind = "message/rfc822" if answer else "text/plain"
        response = SimResponse(0, {"Content-Type": kind}, answer or reply.encode("utf-8"))
        self._provider.log.add(
            self._provider.network.now(), operation, request,
            response if outcome == "answered" else None, status=status, outcome=outcome,
            fault=self._fault.name if self._fault else None)


def _connection_error(fault: Fault) -> OSError | None:
    """L'errore di un collegamento che non si apre; ``None`` se si apre."""
    if fault.kind.phase == "connect":
        return ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
    return TimeoutError("timed out") if fault.kind.phase == "lost" else None


class _SmtpServer(_Conversation):
    protocol = "SMTP"
    #: La risposta a ``MAIL FROM`` quando un guasto ferma l'invio prima del contenuto.
    _REFUSALS: ClassVar[dict[str, str]] = {
        "bad_credentials": "530 5.7.0 Authentication required",
        "expired_token": "530 5.7.0 Authentication required",
        "forbidden": "553 5.7.1 Sender address rejected: not owned by user",
        "rate_limited": "450 4.7.1 Error: too much mail",
        "server_error": "451 4.3.0 Temporary failure",
        "outage": "451 4.3.0 Temporary failure",
    }

    def __init__(self, provider: SimulatedProvider, service: PecService) -> None:
        super().__init__(provider, service)
        self._entered = False
        self._sender = ""
        self._recipients: list[str] = []
        self._in_message = False

    def connect(self) -> None:
        # Un collegamento SMTP è un invio: lo scenario comincia qui.
        self._fault = self._draw("auth", begins=True)
        if self._fault is not None:
            error = _connection_error(self._fault)
            if error is not None:
                self._record("auth", "CONNECT", None, outcome="not_sent")
                raise error
            if self._fault.name not in ("bad_credentials", "expired_token", "forbidden"):
                broken = self._fault.name == "unreadable"
                reply = "<html>Manutenzione</html>" if broken else "421 4.3.2 Service not available"
                self._record("auth", "CONNECT", None if broken else 421, reply)
                self._say(reply)
                return
        self._open = True
        self._say(f"220 {_HOST} ESMTP einvoice simulator")

    def _take(self) -> bool:
        if not self._in_message:
            return super()._take()
        # Il contenuto finisce con un punto solo su una riga.
        end = (b"\r\n" + self._received).find(b"\r\n.\r\n")
        if end < 0:
            return False
        content = bytes(self._received[:end])
        del self._received[:end + 3]
        self._in_message = False
        self._message(re.sub(rb"(?m)^\.\.", b".", content))
        return True

    def _line(self, line: bytes) -> None:
        verb = line.split(b" ", 1)[0].upper().decode("ascii", "replace")
        if verb in ("EHLO", "HELO"):
            self._say(f"250-{_HOST}\r\n250-AUTH PLAIN\r\n250 8BITMIME")
        elif verb == "AUTH":
            self._login(line)
        elif verb == "MAIL":
            self._mail(_address(line))
        elif verb == "RCPT":
            self._rcpt(_address(line))
        elif verb == "DATA":
            self._in_message = bool(self._recipients)
            self._say("354 End data with <CR><LF>.<CR><LF>" if self._in_message
                      else "503 5.5.1 Bad sequence of commands")
        elif verb == "QUIT":
            self._say("221 2.0.0 Bye")
            self.close()
        else:
            self._say("250 2.0.0 Ok" if verb in ("RSET", "NOOP") else "502 5.5.2 Not implemented")

    def _login(self, line: bytes) -> None:
        user, password = _plain_credentials(line)
        good = self._fault is None and self._service.accepts_login(user, password)
        reply = "235 2.7.0 Authentication successful" if good else (
            "535 5.7.8 Authentication credentials invalid")
        self._entered = good
        self._record("auth", "AUTH", int(reply[:3]), reply)
        self._say(reply)

    def _mail(self, sender: str) -> None:
        if not self._entered:
            self._say("530 5.7.0 Authentication required")
            return
        self._sender, self._recipients = sender, []
        self._fault = self._draw("send")
        if self._fault is not None and self._fault.kind.phase == "connect":
            self._record("send", "MAIL", None, outcome="not_sent")
            self.close()
            return
        refusal = self._REFUSALS.get(self._fault.name) if self._fault else None
        if refusal:
            self._record("send", "MAIL", int(refusal[:3]), refusal, headers={"from": sender})
        self._say(refusal or "250 2.1.0 Ok")

    def _rcpt(self, recipient: str) -> None:
        if not self._service.reaches(recipient):
            self._say("550 5.1.1 Recipient address rejected: unknown in the simulator")
            return
        self._recipients.append(recipient)
        self._say("250 2.1.5 Ok")

    def _message(self, content: bytes) -> None:
        name = self._fault.name if self._fault else ""
        headers = {"from": self._sender, "to": ", ".join(self._recipients),
                   "content-type": "message/rfc822"}
        lost = name if name.startswith("timeout") else ""
        if name != "timeout_before":
            plan = self._provider.script.current
            try:
                self._service.take(content, self._sender, self._recipients, plan,
                                   accepted=self._draw("accept") is None,
                                   delivered=self._draw("deliver") is None)
            except AnswerLost as exc:  # il segno [mock:timeout] dentro la fattura
                lost = str(exc)
        if lost or name == "gateway_timeout":
            self._record("send", "DATA", None, headers=headers, body=content, outcome="answer_lost")
            self._lost = TimeoutError("timed out") if lost else None
            self.close()
            return
        reply = "<html>Manutenzione</html>" if name == "unreadable" else "250 2.0.0 Ok: queued"
        self._record("send", "DATA", None if name == "unreadable" else 250, reply,
                     headers=headers, body=content)
        self._say(reply)


def _address(line: bytes) -> str:
    found = _ADDRESS.match(line)
    return found.group(1).decode("utf-8", "replace").strip() if found else ""


def _plain_credentials(line: bytes) -> tuple[str, str]:
    """Utente e password di ``AUTH PLAIN <base64>``."""
    try:
        parts = base64.b64decode(line.split()[-1], validate=True).decode("utf-8").split("\0")
    except (binascii.Error, ValueError):
        return "", ""
    return (parts[1], parts[2]) if len(parts) == 3 else ("", "")


class _ImapServer(_Conversation):
    """IMAP4rev1, per quello che serve a leggere una casella."""

    protocol = "IMAP"

    def __init__(self, provider: SimulatedProvider, service: PecService) -> None:
        super().__init__(provider, service)
        self._entered = False
        self._selected = False
        #: Il comando che aspetta le credenziali di ``AUTHENTICATE PLAIN``.
        self._challenged = ""
        #: Con ``unreadable`` il messaggio che non si legge: il primo chiesto.
        self._broken = 0

    def connect(self) -> None:
        self._fault = self._draw("auth")
        self._open = True
        if self._fault is not None:
            error = _connection_error(self._fault)
            if error is not None:
                self._record("auth", "CONNECT", None, outcome="not_sent")
                raise error
            if self._fault.name not in ("bad_credentials", "expired_token", "forbidden"):
                self._record("auth", "CONNECT", "BYE")
                self._say("* BYE Service not available")
                return
        self._say(f"* OK [CAPABILITY {_CAPABILITIES}] einvoice simulator")

    def _line(self, line: bytes) -> None:
        if self._challenged:
            tag, self._challenged = self._challenged, ""
            self._say(f"{tag} {self._enter(*_plain_credentials(line))}")
            return
        words = [(quoted.replace(b'\\"', b'"').replace(b"\\\\", b"\\") or group or atom).decode(
            "utf-8", "replace") for quoted, group, atom in _IMAP_WORD.findall(line)]
        tag, command, arguments = (*words, "", "")[0], (*words, "", "")[1].upper(), words[2:]
        if command == "UID" and arguments:
            command, arguments = f"UID {arguments[0].upper()}", arguments[1:]
        if command == "AUTHENTICATE" and arguments == ["PLAIN"]:
            self._challenged = tag
            self._say("+ ")
            return
        handler = {"CAPABILITY": self._capability, "NOOP": self._noop, "LOGIN": self._login,
                   "SELECT": self._select, "EXAMINE": self._select, "UID SEARCH": self._search,
                   "UID FETCH": self._fetch, "LOGOUT": self._logout}.get(command)
        reply = handler(arguments) if handler else f"BAD Unknown command {command}"
        if reply is not None:
            self._say(f"{tag} {reply}")
        if command == "LOGOUT":
            self.close()

    # Ogni comando scrive le righe con «*» e restituisce l'esito; ``None`` se la
    # risposta non arriverà.
    def _capability(self, _arguments: list[str]) -> str:
        self._say(f"* CAPABILITY {_CAPABILITIES}")
        return "OK CAPABILITY completed"

    def _noop(self, _arguments: list[str]) -> str:
        return "OK NOOP completed"

    def _logout(self, _arguments: list[str]) -> str:
        self._say("* BYE Logging out")
        return "OK LOGOUT completed"

    def _login(self, arguments: list[str]) -> str:
        return self._enter(*arguments) if len(arguments) == 2 else "BAD Expected user and password"

    def _enter(self, user: str, password: str) -> str:
        self._entered = self._fault is None and self._service.accepts_login(user, password)
        self._record("auth", "LOGIN", "OK" if self._entered else "NO")
        return "OK LOGIN completed" if self._entered else "NO [AUTHENTICATIONFAILED] Invalid credentials"

    def _select(self, arguments: list[str]) -> str | None:
        if not self._entered:
            return "BAD Command not allowed before LOGIN"
        if len(arguments) != 1:
            return "BAD Expected one mailbox name"
        self._fault = self._draw("status")
        name = self._fault.name if self._fault else ""
        if self._fault is not None and self._fault.kind.phase in ("connect", "lost"):
            self._record("status", "EXAMINE", None, outcome="answer_lost")
            self._lost = TimeoutError("timed out") if name.startswith("timeout") else (
                ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"))
            return None
        reply = {"forbidden": "NO [NOPERM] Permission denied",
                 "bad_credentials": "NO [EXPIRED] Password expired",
                 "expired_token": "NO [EXPIRED] Password expired"}.get(name)
        if reply is None and self._fault is not None and self._fault.kind.phase == "refuse":
            reply = "NO [UNAVAILABLE] Temporary failure"
        folder = _folder_name(arguments[0])
        if reply is None and folder.upper() != "INBOX" and folder not in self._service.folders:
            reply = f"NO [NONEXISTENT] Unknown mailbox {arguments[0]}"
        self._record("status", "EXAMINE", reply.split()[0] if reply else "OK", reply or "")
        if reply:
            return reply
        self._service.arrive()
        self._selected = True
        self._say(f"* {len(self._service.mailbox.messages)} EXISTS")
        self._say("* OK [UIDVALIDITY 1] UIDs valid")
        return "OK [READ-ONLY] EXAMINE completed"

    def _search(self, arguments: list[str]) -> str:
        if not self._selected:
            return "BAD No mailbox selected"
        found = self._matching(arguments)
        if found is None:
            return "BAD Error in search criteria"
        numbers = "".join(f" {message.uid}" for message in found)
        self._record("status", "SEARCH", "OK", numbers.strip(),
                     headers={"criteria": " ".join(arguments)})
        self._say(f"* SEARCH{numbers}")
        return "OK SEARCH completed"

    def _matching(self, criteria: list[str]) -> list[StoredMessage] | None:
        """I messaggi che soddisfano i criteri; ``None`` se uno non si legge."""
        found, words = list(self._service.mailbox.messages), list(criteria)
        while words:
            word = words.pop(0).upper()
            if word == "ALL":
                continue
            uids = self._chosen(word, words.pop(0) if words else "")
            if uids is None:
                return None
            found = [message for message in found if message.uid in uids]
        return found

    def _chosen(self, word: str, value: str) -> set[int] | None:
        """I numeri dei messaggi che un criterio sceglie."""
        if word == "UID":
            return self._uids(value)
        since = _imap_date(value) if word == "SINCE" else None
        if since is None:
            return None
        return {m.uid for m in self._service.mailbox.messages if m.at.date() >= since}

    def _uids(self, text: str) -> set[int] | None:
        """``7``, ``7:*``: l'asterisco è l'ultimo messaggio, e ``9:*`` con l'ultimo
        a 5 comprende il 5 (RFC 3501 §6.4.8)."""
        uids = {m.uid for m in self._service.mailbox.messages}
        last, chosen = max(uids, default=0), set()
        for piece in text.split(","):
            limits = _UID_RANGE.fullmatch(piece)
            if limits is None:
                return None
            ends = [last if end == "*" else int(end) for end in limits.groups() if end]
            chosen |= {uid for uid in uids if min(ends) <= uid <= max(ends)}
        return chosen

    def _fetch(self, arguments: list[str]) -> str:
        wanted = self._uids(arguments[0]) if self._selected and len(arguments) == 2 else None
        items = arguments[1].strip("()").upper().split() if wanted is not None else []
        if wanted is None or not _WHOLE_MESSAGE.intersection(items) or set(items) - _WHOLE_MESSAGE - _FACTS:
            return "BAD Error in FETCH command"
        self._broken = self._broken or min(wanted, default=0)
        failed = False
        for number, message in enumerate(self._service.mailbox.messages, 1):
            if message.uid not in wanted:
                continue
            # Ciò che resta di un guasto dopo l'apertura della cartella: un messaggio
            # che non si legge, o nessuno con ``gateway_timeout``.
            broken = self._fault is not None and (
                self._fault.name != "unreadable" or message.uid == self._broken)
            failed = failed or broken
            self._record("status", "FETCH", "NO" if broken else "OK",
                         headers={"uid": str(message.uid)}, answer=b"" if broken else message.content)
            if not broken:
                arrived = f'INTERNALDATE "{_imap_moment(message.at)}" ' if "INTERNALDATE" in items else ""
                self._answers += (b"* %d FETCH (UID %d %bBODY[] {%d}\r\n%b)\r\n" % (
                    number, message.uid, arrived.encode("ascii"), len(message.content), message.content))
        return "NO [SERVERBUG] Message not readable" if failed else "OK FETCH completed"


def _folder_name(wire: str) -> str:
    """Il nome di una cartella scritto in UTF-7 modificato (RFC 3501 §5.1.3).

    Uno che non si legge resta com'è, e non sarà di nessuna cartella.
    """
    def unpacked(found: re.Match[str]) -> str:
        code = found[1].replace(",", "/")
        return base64.b64decode(code + "=" * (-len(code) % 4)).decode("utf-16-be") if code else "&"

    try:
        return re.sub(r"&([^-]*)-", unpacked, wire)
    except (binascii.Error, ValueError):
        return wire


def _imap_moment(at: datetime) -> str:
    """``07-Dec-2026 09:00:00 +0000``: il ``date-time`` di IMAP (RFC 3501 §9)."""
    at = at.astimezone(UTC)
    return f"{at:%d}-{_MONTHS[at.month - 1]}-{at:%Y %H:%M:%S} +0000"


def _imap_date(text: str) -> date | None:
    """``26-Dec-2026``: i mesi sono in inglese in ogni lingua del sistema."""
    found = _IMAP_DATE.fullmatch(text)
    if found is None:
        return None
    try:
        return date(int(found[3]), _MONTHS.index(found[2]) + 1, int(found[1]))
    except ValueError:
        return None

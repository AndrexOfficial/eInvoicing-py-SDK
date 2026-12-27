"""Le due connessioni di una casella PEC: SMTP per spedire, IMAP per leggere.

Sempre cifrate (TLS implicito o STARTTLS), con certificato e nome verificati. Da
qui esce un errore del pacchetto, mai quello di ``smtplib`` o ``imaplib``: il
lavoro periodico che legge le ricevute prende ``ProviderError`` e riprova.
"""
from __future__ import annotations

import base64
import contextlib
import email
import email.policy
import imaplib
import re
import smtplib
import ssl
import time
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

from ..errors import CredentialsRejected, ProviderConfigError, ProviderError, ProviderUnreachable
from ._http import ODD_ANSWER
from ._pec_mailbox import PecMailboxRead, collect

if TYPE_CHECKING:
    from ._gate import Gate

__all__ = ["check_security", "open_smtp", "open_imap", "read_folder"]

#: I mesi di una data IMAP sono in inglese in ogni lingua (RFC 3501, ``date-month``).
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
#: Il motivo di un ``NO``, fra quadre (RFC 5530 §3).
_REASON = re.compile(r"\[([A-Z-]+)[^\]]*\]")
_PASSING = frozenset({"UNAVAILABLE", "INUSE"})
_LOGIN = frozenset({"AUTHENTICATIONFAILED", "AUTHORIZATIONFAILED", "EXPIRED"})


def check_security(key: str, value: str) -> None:
    """Only encrypted connections: a PEC password in clear text on the wire is
    a password given away."""
    if value not in ("ssl", "starttls"):
        raise ProviderConfigError(f"PEC: {key} {value!r} non ammesso: 'ssl' o 'starttls'")


def _tls(gate: Gate) -> ssl.SSLContext | None:
    if gate.inner.simulated:
        return None
    context = ssl.create_default_context(cafile=gate.config.extra.get("ca_file"))
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _server(gate: Gate, kind: str, ports: tuple[int, int]) -> tuple[str, int, str]:
    """Host, porta e cifratura di ``smtp`` o ``imap``; ``ports`` sono quelle di
    serie con TLS implicito e con STARTTLS."""
    extra = gate.config.extra
    security = str(extra.get(f"{kind}_security", "ssl")).lower()
    check_security(f"{kind}_security", security)
    port = int(extra.get(f"{kind}_port") or ports[security != "ssl"])
    return gate.mail_host(str(extra[f"{kind}_host"])), port, security


def _plain(user: str, password: str) -> bytes:
    """Le credenziali per ``AUTH PLAIN``, in UTF-8 (RFC 4616 §2)."""
    return f"\0{user}\0{password}".encode()


def _no_accents(host: str) -> ProviderConfigError:
    return ProviderConfigError(
        f"PEC: le credenziali della casella hanno lettere accentate e il server {host} non ammette AUTH "
        "PLAIN, il solo modo di mandarle. Cambiare la password con una senza accenti.")


# ── SMTP ───────────────────────────────────────────────────────────────


def open_smtp(gate: Gate) -> smtplib.SMTP:
    """Una connessione SMTP con l'accesso già fatto."""
    host, port, security = _server(gate, "smtp", (465, 587))
    timeout = gate.config.timeout
    raw = {"smtp_host": host, "smtp_port": port, "phase": "connect"}
    try:
        smtp: smtplib.SMTP = gate.wire.smtp(host, port, timeout=timeout, security=security,
                                            context=_tls(gate))
    except TimeoutError:
        raise ProviderUnreachable(
            f"PEC: il server SMTP {host}:{port} non risponde nemmeno al collegamento "
            f"(attesa di {timeout:g} s). Alcuni hosting bloccano la posta in uscita "
            "(porte 25, 465, 587) e il collegamento resta muto invece di essere "
            "rifiutato: verificare che il server possa aprire connessioni SMTP.", raw=raw) from None
    except (OSError, smtplib.SMTPException) as exc:
        raise ProviderUnreachable(f"PEC: collegamento SMTP a {host}:{port} non riuscito: "
                                  f"{type(exc).__name__}: {exc}", raw=raw) from None
    try:
        _login_smtp(smtp, host, str(gate.config.username), str(gate.config.password))
    except Exception as exc:
        smtp.close()
        raise _smtp_login_error(exc, host) from None
    return smtp


def _login_smtp(smtp: smtplib.SMTP, host: str, user: str, password: str) -> None:
    if (user + password).isascii():
        smtp.login(user, password)
        return
    # ``smtplib`` scrive le credenziali in ASCII e si romperebbe su un accento.
    smtp.ehlo_or_helo_if_needed()
    if "PLAIN" not in smtp.esmtp_features.get("auth", "").upper().split():
        raise _no_accents(host)
    code, reply = smtp.docmd("AUTH", "PLAIN " + base64.b64encode(_plain(user, password)).decode("ascii"))
    if code != 235:
        raise smtplib.SMTPAuthenticationError(code, reply)


def _smtp_login_error(exc: Exception, host: str) -> Exception:
    raw: dict[str, Any] = {"smtp_host": host, "phase": "login"}
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        raw["code"] = exc.smtp_code
        if 500 <= exc.smtp_code < 600:
            return CredentialsRejected(
                f"PEC: credenziali della casella rifiutate dal server SMTP ({exc.smtp_code})", raw=raw,
                code=exc.smtp_code)
        # Un 454 è un guasto del server, non un no alla password (RFC 4954 §6).
        return ProviderUnreachable(f"PEC: accesso SMTP non riuscito ({exc.smtp_code}): si può ritentare",
                                   raw=raw, code=exc.smtp_code)
    if isinstance(exc, OSError | smtplib.SMTPException):
        return ProviderUnreachable(f"PEC: accesso SMTP non riuscito: {type(exc).__name__}", raw=raw)
    return exc


# ── IMAP ───────────────────────────────────────────────────────────────


def open_imap(gate: Gate) -> imaplib.IMAP4:
    """Una connessione IMAP con l'accesso già fatto."""
    if not gate.config.extra.get("imap_host"):
        raise ProviderConfigError("PEC: 'imap_host' (in extra) richiesto per leggere le ricevute")
    host, port, security = _server(gate, "imap", (993, 143))
    try:
        imap: imaplib.IMAP4 = gate.wire.imap(host, port, timeout=gate.config.timeout, security=security,
                                             context=_tls(gate))
    except (OSError, imaplib.IMAP4.error) as exc:
        raise ProviderUnreachable(f"PEC: collegamento IMAP a {host}:{port} non riuscito: "
                                  f"{type(exc).__name__}", raw={"imap_host": host}) from None
    try:
        _login_imap(imap, host, str(gate.config.username), str(gate.config.password))
    except Exception as exc:
        with contextlib.suppress(OSError, imaplib.IMAP4.error):
            imap.logout()  # senza, la connessione resterebbe aperta
        if isinstance(exc, OSError | imaplib.IMAP4.error):
            raise _imap_error(exc, f"accesso IMAP a {host} non riuscito", {"imap_host": host, "phase": "login"},
                              refused=CredentialsRejected) from None
        raise
    return imap


def _login_imap(imap: imaplib.IMAP4, host: str, user: str, password: str) -> None:
    if (user + password).isascii():
        imap.login(user, password)
        return
    if "AUTH=PLAIN" not in imap.capabilities:
        raise _no_accents(host)
    imap.authenticate("PLAIN", lambda _challenge: _plain(user, password))


def _said(answer: Any) -> str:
    """Il testo del server, da una risposta o da un errore di ``imaplib``."""
    parts = answer.args if isinstance(answer, Exception) else answer or ()
    return " ".join(p.decode("utf-8", "replace") if isinstance(p, bytes) else str(p) for p in parts if p)[:300]


def _imap_error(answer: Any, what: str, raw: dict[str, Any], *,
                refused: type[ProviderError] = ProviderError) -> ProviderError:
    """L'errore giusto per un ``NO``, un ``BAD`` o una connessione persa."""
    if isinstance(answer, OSError | imaplib.IMAP4.abort):
        return ProviderUnreachable(f"PEC: {what}, connessione persa: {type(answer).__name__}", raw=raw)
    text = _said(answer)
    reasons = set(_REASON.findall(text))
    kind = ProviderUnreachable if reasons & _PASSING else CredentialsRejected if reasons & _LOGIN else refused
    return kind(f"PEC: {what}: {text or 'il server non dice perché'}", raw=raw)


def _folder(name: str) -> str:
    """Il nome di una cartella come lo vuole IMAP: fra virgolette, i caratteri
    fuori dall'ASCII in UTF-7 modificato (RFC 3501 §5.1.3). Con le virgolette già
    scritte da chi chiama parte com'è."""
    if len(name) > 1 and name[0] == name[-1] == '"':
        return name

    def packed(found: re.Match[str]) -> str:
        code = base64.b64encode(found[0].encode("utf-16-be")).decode("ascii")
        return f"&{code.rstrip('=').replace('/', ',')}-"

    wire = re.sub(r"[^\x20-\x7e]+", packed, name.replace("&", "&-"))
    return '"' + wire.replace("\\", "\\\\").replace('"', '\\"') + '"'


def read_folder(imap: imaplib.IMAP4, folder: str, since: date | None, after_uid: int,
                limit: int | None = None) -> PecMailboxRead:
    """I messaggi arrivati dopo ``after_uid``, o da ``since``. La cartella si
    apre in sola lettura. ``limit`` si ferma al messaggio che porta l'ultima
    fattura chiesta."""
    try:
        return _read(imap, folder, since, after_uid, limit)
    except (OSError, imaplib.IMAP4.error) as exc:
        raise _imap_error(exc, f"cartella {folder!r} non letta", {"phase": "read"}) from None


def _arrival(fetched: list[Any]) -> datetime | None:
    """Quando il messaggio è arrivato nella casella (``INTERNALDATE``, RFC 3501 §2.3.3);
    ``None`` se il server non lo dice."""
    said = b" ".join(part for item in fetched for part in (item[:1] if isinstance(item, tuple) else (item,))
                     if isinstance(part, bytes))
    found = imaplib.Internaldate2tuple(said)
    return datetime.fromtimestamp(time.mktime(found), UTC) if found else None


def _collect(body: bytes, uid: int, out: PecMailboxRead, at: datetime | None) -> None:
    """Un messaggio della casella. Chiunque può scriverne uno che ``email`` non
    sa leggere: si segna, e le ricevute degli altri si leggono lo stesso."""
    try:
        collect(email.message_from_bytes(body, policy=email.policy.default), uid, out, at)
    except ODD_ANSWER as exc:
        out.problems.append(f"UID {uid}: messaggio non leggibile ({type(exc).__name__}): ignorato")


def _read(imap: imaplib.IMAP4, folder: str, since: date | None, after_uid: int,
          limit: int | None) -> PecMailboxRead:
    raw = {"phase": "read", "mailbox": folder}
    status, answer = imap.select(_folder(folder), readonly=True)
    if status != "OK":
        raise _imap_error(answer, f"cartella {folder!r} non aperta", raw)
    criteria = ["UID", f"{after_uid + 1}:*"] if after_uid else []
    if since:
        criteria += ["SINCE", f"{since.day:02d}-{_MONTHS[since.month - 1]}-{since.year}"]
    status, found = imap.uid("SEARCH", *(criteria or ["ALL"]))
    if status != "OK":
        raise _imap_error(found, "ricerca nella casella non riuscita", raw)
    out, complete = PecMailboxRead(last_uid=after_uid), True
    uids = sorted(int(u) for u in (found[0] or b"").split() if int(u) > after_uid)
    for uid in uids:
        if limit is not None and len(out.invoices) >= limit:
            out.next_uid = uid - 1
            break
        status, fetched = imap.uid("FETCH", str(uid), "(INTERNALDATE BODY.PEEK[])")
        bodies = [item[1] for item in fetched if isinstance(item, tuple)]
        if status != "OK" or not bodies:
            # Può essere uno scarto: ``last_uid`` si ferma prima, e il prossimo
            # passaggio lo rilegge.
            out.problems.append(f"UID {uid}: lettura non riuscita, da rileggere")
            complete = False
            continue
        for body in bodies:
            _collect(body, uid, out, _arrival(fetched))
        if complete:
            out.last_uid = uid
    return out

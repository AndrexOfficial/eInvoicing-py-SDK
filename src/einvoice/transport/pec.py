"""SdI via PEC, automated: send with SMTP, read the receipts with IMAP.

PEC is the free official channel to the Sistema di Interscambio and needs no
accreditation: the invoice is an attachment of a certified e-mail. Until now
the package only *named* it (the manual ``sdipec`` preset). This transport
does the two halves a person used to do by hand, with the standard library
alone (``smtplib``, ``imaplib``, ``email``, ``ssl``):

* :meth:`PecTransport.transmit` sends the FatturaPA from the customer's own
  PEC mailbox to SdI;
* :meth:`PecTransport.read_mailbox` reads that mailbox back and returns the SdI
  receipts (as :class:`~einvoice.notifications.SdiReceipt`, the same objects
  every other channel produces), the invoices received (``.p7m`` opened), and
  the PEC address SdI has assigned.

The rules, from the *Specifiche tecniche relative al Sistema di Interscambio*
versione 1.8.4 (in force from 15/05/2026, §3.1.1 and §3.2.1, read 08/12/2026):

* the first transmission goes to ``sdi01@pec.fatturapa.it``; SdI's first
  answer comes from the address to use from then on, and «l'utilizzo di un
  indirizzo di PEC diverso da quello assegnato dal SdI non garantisce il buon
  fine». :attr:`PecMailboxRead.assigned_address` finds it, the caller stores it
  and passes it back as ``extra["sdi_address"]``;
* the message with its attachments must not exceed 30 MB; within that limit a
  message may carry more than one file (:meth:`PecTransport.send_files`);
* when SdI delivers an invoice by PEC, every message carries one invoice file
  and one metadata file.

What it does NOT do, on purpose:

* **resend.** A message whose fate is unknown (the connection dropped after
  the content was handed over) raises with ``status="unknown"``: SdI may have
  it, and a second message with a new file name is a second invoice. Resending
  the *same file name* is safe — SdI discards a repeated name (00002) — and
  that is what :class:`ProviderError` tells the caller.
* **plain-text connections.** Implicit TLS (465/993) or STARTTLS, always with
  certificate and host name verified.
* **verify signatures** of received ``.p7m`` files (see
  :func:`einvoice.signer.extract_p7m`).

**Hosting that blocks outbound mail.** Several platforms close SMTP ports
(25, 465, 587) on their entry plans — Railway does on Free, Trial and Hobby —
and the connection does not fail: it hangs until the timeout. The error raised
on a connection that never answers says so, because "server unreachable"
sends people looking for the wrong problem.
"""
from __future__ import annotations

import contextlib
import email
import email.policy
import imaplib
import re
import smtplib
import ssl
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid

from ..errors import ProviderConfigError, ProviderError, ValidationError
from ..formats.base import RenderedDocument
from ..lifecycle import Notification
from ..models import Invoice
from ..notifications import SdiReceipt, parse_sdi_receipt
from ..signer import extract_p7m
from ._sdi import (
    PEC_MAX_MESSAGE_BYTES,
    check_sdi_filename,
    furthest_receipt,
    is_invoice_filename,
    is_receipt_filename,
    status_of_receipt,
)
from .base import (
    STATUS_PENDING,
    STATUS_SUBMITTED,
    SubmissionResult,
    Transport,
    TransportConfig,
    TransportStatus,
)

__all__ = [
    "SDI_FIRST_ADDRESS",
    "SDI_PEC_DOMAIN",
    "PecTransport",
    "PecMailboxRead",
    "PecReceipt",
    "PecInvoice",
    "sdi_address_in",
]

#: §3.1.1: the address of the first transmission.
SDI_FIRST_ADDRESS = "sdi01@pec.fatturapa.it"
#: The domain SdI's PEC addresses live on (``sdi01@pec.fatturapa.it``).
SDI_PEC_DOMAIN = "pec.fatturapa.it"

_MIME_FOR = {".p7m": ("application", "pkcs7-mime"), ".zip": ("application", "zip"),
             ".xml": ("application", "xml")}


@dataclass
class PecReceipt:
    """An SdI message found in the mailbox."""

    receipt: SdiReceipt
    #: Name of the receipt file (``IT01234567890_00001_RC_001.xml``).
    attachment: str
    #: IMAP UID of the PEC message it came in.
    uid: int
    #: The SdI address it came from: the one to transmit to from now on.
    sdi_address: str | None = None

    def to_notification(self) -> Notification:
        return self.receipt.to_notification()


@dataclass
class PecInvoice:
    """An invoice SdI delivered to this mailbox (ciclo passivo)."""

    #: File name as SdI forwarded it (``….xml`` or ``….xml.p7m``).
    filename: str
    #: The FatturaPA XML, out of its envelope when it was signed.
    content: bytes
    #: True when it arrived as a CAdES ``.p7m``. The signature is NOT verified.
    signed: bool
    uid: int
    #: The metadata file (``MT``) that travels with it, read.
    metadata: SdiReceipt | None = None

    @property
    def sdi_id(self) -> str | None:
        return self.metadata.sdi_id if self.metadata else None


@dataclass
class PecMailboxRead:
    """What one pass over the mailbox found."""

    receipts: list[PecReceipt] = field(default_factory=list)
    invoices: list[PecInvoice] = field(default_factory=list)
    #: The latest SdI address seen: store it and transmit there next time.
    assigned_address: str | None = None
    #: Highest IMAP UID read: pass it back as ``after_uid`` to read only what
    #: arrived since.
    last_uid: int = 0
    #: Attachments that could not be read, with the reason. Never raised: one
    #: broken message must not hide the receipts in the others.
    problems: list[str] = field(default_factory=list)

    def receipts_for(self, filename: str) -> list[SdiReceipt]:
        """The receipts about one transmitted file, matched on ``NomeFile``."""
        return [r.receipt for r in self.receipts if r.receipt.filename == filename]


def sdi_address_in(message: email.message.Message) -> str | None:
    """The SdI PEC address a message (or the certified message inside it)
    comes from, read from ``Reply-To``, ``From`` and ``Sender``.

    A PEC provider re-wraps the message: the envelope says «Per conto di:
    sdi07@pec.fatturapa.it» and the original is attached as ``postacert.eml``.
    Both layers are looked at, the first address on SdI's domain wins.
    """
    for part in message.walk():
        headers = [part.get_all(h, []) for h in ("Reply-To", "From", "Sender")]
        for _name, address in getaddresses([str(v) for group in headers for v in group]):
            if address.lower().endswith("@" + SDI_PEC_DOMAIN):
                return address.lower()
    return None


def _uid_of(fetch_header: bytes) -> int:
    found = re.search(rb"UID (\d+)", fetch_header)
    return int(found.group(1)) if found else 0


class PecTransport(Transport):
    """FatturaPA to SdI from the customer's PEC mailbox.

    ``config``: ``username`` / ``password`` of the mailbox. ``extra``:

    ====================  =========================  ==================================
    key                   default                    meaning
    ====================  =========================  ==================================
    ``smtp_host``         — (required)               SMTP server of the PEC provider
    ``smtp_port``         465 (993 for IMAP)         port
    ``smtp_security``     ``ssl``                    ``ssl`` (implicit TLS) | ``starttls``
    ``imap_host``         — (required to read)       IMAP server of the PEC provider
    ``imap_port``         993                        port
    ``imap_security``     ``ssl``                    ``ssl`` | ``starttls``
    ``sender``            ``username``               the PEC address sending
    ``sdi_address``       ``sdi01@pec.fatturapa.it`` where to send (the assigned one)
    ``mailbox``           ``INBOX``                  folder holding the receipts
    ``lookback_days``     30                         window for :meth:`fetch_status`
    ``ca_file``           system store               extra CA bundle (tests, proxies)
    ====================  =========================  ==================================

    ``timeout`` is the config's, per connection attempt.
    """

    name = "pec"

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        extra = config.extra
        if not (config.username and config.password):
            raise ProviderConfigError("PEC: 'username' e 'password' della casella richiesti")
        if not extra.get("smtp_host"):
            raise ProviderConfigError(
                "PEC: 'smtp_host' (in extra) richiesto: il server SMTP del gestore PEC")
        self.sender = str(extra.get("sender") or config.username)
        if "@" not in self.sender:
            raise ProviderConfigError("PEC: 'sender' deve essere l'indirizzo PEC che spedisce")
        self.sdi_address = str(extra.get("sdi_address") or SDI_FIRST_ADDRESS).lower()
        if not self.sdi_address.endswith("@" + SDI_PEC_DOMAIN):
            raise ProviderConfigError(
                f"PEC: l'indirizzo di SdI deve essere su {SDI_PEC_DOMAIN}, non {self.sdi_address!r}")
        for key in ("smtp_security", "imap_security"):
            # Only encrypted connections: a PEC password in clear text on the
            # wire is a password given away. Refused here, at configuration.
            if str(extra.get(key, "ssl")).lower() not in ("ssl", "starttls"):
                raise ProviderConfigError(f"PEC: {key} {extra.get(key)!r} non ammesso: 'ssl' o 'starttls'")

    # ── TLS ────────────────────────────────────────────────────────────
    def _tls(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=self.config.extra.get("ca_file"))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx

    @property
    def environment(self) -> str:
        """Always production: SdI has no test environment for PEC."""
        return "production"

    # ── sending ────────────────────────────────────────────────────────
    def build_message(self, documents: list[RenderedDocument]) -> EmailMessage:
        """The certified e-mail carrying ``documents``, ready to send.

        Checks the file names against SdI's rule and the 30 MB limit before
        anything is built for the network.
        """
        if not documents:
            raise ValidationError("PEC: nessun file da trasmettere")
        msg = EmailMessage(policy=email.policy.SMTP)
        msg["From"] = self.sender
        msg["To"] = self.sdi_address
        names = [check_sdi_filename(d.filename) for d in documents]
        if len(set(names)) != len(names):
            raise ValidationError("PEC: due allegati con lo stesso nome nello stesso messaggio")
        msg["Subject"] = "Invio file " + ", ".join(names)
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid(domain=self.sender.rsplit("@", 1)[1])
        msg.set_content("Trasmissione al Sistema di Interscambio: " + ", ".join(names) + "\n")
        for doc, filename in zip(documents, names, strict=True):
            suffix = ".p7m" if filename.lower().endswith(".p7m") else (
                ".zip" if filename.lower().endswith(".zip") else ".xml")
            maintype, subtype = _MIME_FOR[suffix]
            msg.add_attachment(doc.content, maintype=maintype, subtype=subtype, filename=filename)
        size = len(msg.as_bytes())
        if size > PEC_MAX_MESSAGE_BYTES:
            raise ValidationError(
                f"PEC: il messaggio pesa {size} byte, oltre i 30 MB che SdI ammette per "
                "messaggio (specifiche tecniche SdI §3.1.1): dividere gli allegati.")
        return msg

    def _connect_smtp(self) -> smtplib.SMTP:
        extra = self.config.extra
        host = str(extra["smtp_host"])
        security = str(extra.get("smtp_security", "ssl")).lower()
        port = int(extra.get("smtp_port") or (465 if security == "ssl" else 587))
        timeout = self.config.timeout
        try:
            if security == "ssl":
                smtp: smtplib.SMTP = smtplib.SMTP_SSL(host, port, timeout=timeout, context=self._tls())
            elif security == "starttls":
                smtp = smtplib.SMTP(host, port, timeout=timeout)
                smtp.starttls(context=self._tls())
            else:
                raise ProviderConfigError(
                    f"PEC: smtp_security {security!r} non ammesso: 'ssl' o 'starttls'")
        except TimeoutError:
            raise ProviderError(
                f"PEC: il server SMTP {host}:{port} non risponde nemmeno al collegamento "
                f"(attesa di {timeout:g} s). Alcuni hosting bloccano la posta in uscita "
                "(porte 25, 465, 587) e il collegamento resta muto invece di essere "
                "rifiutato: verificare che il server possa aprire connessioni SMTP.",
                raw={"smtp_host": host, "smtp_port": port, "phase": "connect"},
            ) from None
        except (OSError, smtplib.SMTPException) as exc:
            raise ProviderError(
                f"PEC: collegamento SMTP a {host}:{port} non riuscito: {type(exc).__name__}: {exc}",
                raw={"smtp_host": host, "smtp_port": port, "phase": "connect"},
            ) from None
        try:
            smtp.login(str(self.config.username), str(self.config.password))
        except smtplib.SMTPAuthenticationError as exc:
            smtp.close()
            raise ProviderError(
                f"PEC: credenziali della casella rifiutate dal server SMTP ({exc.smtp_code})",
                raw={"smtp_host": host, "phase": "login", "code": exc.smtp_code},
            ) from None
        except (OSError, smtplib.SMTPException) as exc:
            smtp.close()
            raise ProviderError(f"PEC: accesso SMTP non riuscito: {type(exc).__name__}",
                                raw={"smtp_host": host, "phase": "login"}) from None
        return smtp

    def _send(self, msg: EmailMessage) -> dict:
        """Hand ``msg`` to the PEC provider, telling apart "not sent" from
        "maybe sent"."""
        payload = msg.as_bytes()
        smtp = self._connect_smtp()
        try:
            try:
                code, reply = smtp.mail(self.sender)
                if code != 250:
                    raise smtplib.SMTPSenderRefused(code, reply, self.sender)
                code, reply = smtp.rcpt(self.sdi_address)
                if code not in (250, 251):
                    raise smtplib.SMTPRecipientsRefused({self.sdi_address: (code, reply)})
            except (OSError, smtplib.SMTPException) as exc:
                raise ProviderError(
                    f"PEC: il server ha rifiutato l'invio prima del contenuto: {type(exc).__name__}. "
                    "Niente è partito: si può ritentare.",
                    raw={"phase": "envelope"},
                ) from None
            try:
                code, reply = smtp.data(payload)
            except smtplib.SMTPDataError as exc:
                raise ProviderError(
                    f"PEC: il server ha rifiutato il messaggio ({exc.smtp_code}): niente è partito.",
                    raw={"phase": "data", "code": exc.smtp_code},
                ) from None
            except (OSError, smtplib.SMTPException):
                raise ProviderError(
                    "PEC: collegamento perso mentre si consegnava il messaggio. L'esito è "
                    "sconosciuto: SdI potrebbe averlo ricevuto. Controllare la casella (ricevuta "
                    "di accettazione e ricevute SdI) prima di ritrasmettere; se si ritrasmette, "
                    "farlo con lo STESSO nome file, che SdI scarta come duplicato (00002).",
                    status="unknown",
                    raw={"phase": "data", "outcome": "unknown", "message_id": msg["Message-ID"]},
                ) from None
            if code != 250:
                # smtplib raises only when DATA itself is refused; a refusal of
                # the content comes back as a return value, and reading it as
                # success reported «inviato» for a message the provider dropped.
                raise ProviderError(
                    f"PEC: il server ha rifiutato il messaggio ({code}): niente è partito.",
                    raw={"phase": "data", "code": code},
                )
            return {"code": code, "message_id": msg["Message-ID"], "size": len(payload)}
        finally:
            try:
                smtp.quit()
            except (OSError, smtplib.SMTPException):
                smtp.close()

    async def send_files(self, documents: list[RenderedDocument]) -> SubmissionResult:
        """Several files in one certified message (§3.1.1 allows it within 30 MB)."""
        import asyncio

        msg = self.build_message(documents)
        sent = await asyncio.to_thread(self._send, msg)
        names = [d.filename for d in documents]
        return SubmissionResult(
            transport=self.name,
            status=STATUS_SUBMITTED,
            # The file name is what every SdI receipt quotes back (NomeFile),
            # and it is unique per transmitter by SdI's own rule.
            provider_id=names[0] if len(names) == 1 else ",".join(names),
            filename=names[0],
            message=f"Inviato via PEC a {self.sdi_address}",
            raw={"message_id": sent["message_id"], "to": self.sdi_address,
                 "from": self.sender, "size": sent["size"], "files": names},
        )

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        invoice.validate()
        return await self.send_files([rendered])

    # ── reading ────────────────────────────────────────────────────────
    def _connect_imap(self) -> imaplib.IMAP4:
        extra = self.config.extra
        host = extra.get("imap_host")
        if not host:
            raise ProviderConfigError("PEC: 'imap_host' (in extra) richiesto per leggere le ricevute")
        security = str(extra.get("imap_security", "ssl")).lower()
        port = int(extra.get("imap_port") or (993 if security == "ssl" else 143))
        try:
            if security == "ssl":
                imap: imaplib.IMAP4 = imaplib.IMAP4_SSL(str(host), port, ssl_context=self._tls(),
                                                        timeout=self.config.timeout)
            elif security == "starttls":
                imap = imaplib.IMAP4(str(host), port, timeout=self.config.timeout)
                imap.starttls(ssl_context=self._tls())
            else:
                raise ProviderConfigError(
                    f"PEC: imap_security {security!r} non ammesso: 'ssl' o 'starttls'")
            imap.login(str(self.config.username), str(self.config.password))
        except imaplib.IMAP4.error as exc:
            raise ProviderError(f"PEC: accesso IMAP rifiutato da {host}: {exc}",
                                raw={"imap_host": host, "phase": "login"}) from None
        except (OSError, ssl.SSLError) as exc:
            raise ProviderError(f"PEC: collegamento IMAP a {host}:{port} non riuscito: "
                                f"{type(exc).__name__}", raw={"imap_host": host}) from None
        return imap

    def _read(self, since: date | None, after_uid: int) -> PecMailboxRead:
        imap = self._connect_imap()
        out = PecMailboxRead(last_uid=after_uid)
        try:
            status, _ = imap.select(str(self.config.extra.get("mailbox", "INBOX")), readonly=True)
            if status != "OK":
                raise ProviderError("PEC: cartella delle ricevute non trovata")
            criteria: list[str] = []
            if after_uid:
                criteria += ["UID", f"{after_uid + 1}:*"]
            if since:
                criteria += ["SINCE", since.strftime("%d-%b-%Y")]
            status, data = imap.uid("SEARCH", *(criteria or ["ALL"]))
            if status != "OK":
                raise ProviderError("PEC: ricerca nella casella non riuscita")
            uids = [int(u) for u in (data[0] or b"").split() if int(u) > after_uid]
            for uid in sorted(uids):
                status, fetched = imap.uid("FETCH", str(uid), "(BODY.PEEK[])")
                if status != "OK":
                    out.problems.append(f"UID {uid}: lettura non riuscita")
                    continue
                for item in fetched:
                    if isinstance(item, tuple):
                        self._collect(email.message_from_bytes(item[1], policy=email.policy.default),
                                      uid, out)
                out.last_uid = max(out.last_uid, uid)
        finally:
            with contextlib.suppress(OSError, imaplib.IMAP4.error):
                imap.logout()
        return out

    @staticmethod
    def _collect(message: email.message.Message, uid: int, out: PecMailboxRead) -> None:
        sdi = sdi_address_in(message)
        metadata: SdiReceipt | None = None
        invoices: list[PecInvoice] = []
        found_receipt = False
        for part in message.walk():
            name = part.get_filename()
            if not name or part.is_multipart():
                continue
            if sdi is None and (is_receipt_filename(name) or is_invoice_filename(name)):
                # Anyone can write to a PEC mailbox, and a file named like a
                # receipt is not a receipt: a forged «consegnata» would close
                # an invoice SdI refused, a forged «scarto» would get it issued
                # twice, a forged invoice would enter the purchase register.
                # SdI writes from its own domain (§3.1.1); nothing else counts.
                out.problems.append(
                    f"UID {uid} {name}: il messaggio non viene da un indirizzo di SdI "
                    f"(@{SDI_PEC_DOMAIN}): ignorato")
                continue
            raw = part.get_payload(decode=True) or b""
            if not isinstance(raw, bytes):
                continue
            if is_receipt_filename(name):
                try:
                    receipt = parse_sdi_receipt(raw)
                except Exception as exc:  # one bad file must not hide the others
                    out.problems.append(f"UID {uid} {name}: {exc}")
                    continue
                if receipt.kind == "MT":
                    metadata = receipt
                    continue
                out.receipts.append(PecReceipt(receipt=receipt, attachment=name, uid=uid,
                                               sdi_address=sdi))
                found_receipt = True
            elif is_invoice_filename(name):
                signed = name.lower().endswith(".p7m")
                try:
                    content = extract_p7m(raw) if signed else raw
                except ValueError as exc:
                    out.problems.append(f"UID {uid} {name}: {exc}")
                    continue
                invoices.append(PecInvoice(filename=name, content=content, signed=signed, uid=uid))
        for invoice in invoices:
            invoice.metadata = metadata
        out.invoices.extend(invoices)
        if sdi and (found_receipt or invoices):
            # Messages are read in UID order: the last one SdI wrote from is
            # the address it is using now.
            out.assigned_address = sdi

    async def read_mailbox(self, *, since: date | None = None, after_uid: int = 0) -> PecMailboxRead:
        """Read the mailbox (read-only: nothing is marked, moved or deleted).

        ``after_uid`` reads only what arrived after a previous pass
        (:attr:`PecMailboxRead.last_uid`); ``since`` limits by date.
        """
        import asyncio

        return await asyncio.to_thread(self._read, since, after_uid)

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Where a transmitted file stands, from the receipts in the mailbox.

        ``provider_id`` is the file name returned by :meth:`transmit`. The
        furthest receipt wins (see :func:`~einvoice.transport._sdi.furthest_receipt`).
        """
        days = int(self.config.extra.get("lookback_days", 30))
        since = (datetime.now(UTC) - timedelta(days=days)).date()
        read = await self.read_mailbox(since=since)
        names = provider_id.split(",")
        receipts = [r for name in names for r in read.receipts_for(name)]
        best = furthest_receipt(receipts)
        if best is None:
            return TransportStatus(
                transport=self.name, provider_id=provider_id, status=STATUS_PENDING,
                message=f"Nessuna ricevuta SdI nella casella negli ultimi {days} giorni",
                raw={"assigned_address": read.assigned_address, "problems": read.problems},
            )
        return TransportStatus(
            transport=self.name, provider_id=provider_id,
            status=status_of_receipt(best), sdi_id=best.sdi_id, sdi_status=best.kind,
            message=best.note or (str(best.errors[0]) if best.errors else None),
            raw={"receipts": [r.kind for r in receipts],
                 "errors": [{"code": e.code, "description": e.description} for e in best.errors],
                 "assigned_address": read.assigned_address},
        )

    def parse_notification(self, payload: dict) -> Notification | None:
        """A receipt handed over by the host (``{"xml": bytes | str}``)."""
        xml = payload.get("xml")
        if not xml:
            return None
        return parse_sdi_receipt(xml).to_notification()

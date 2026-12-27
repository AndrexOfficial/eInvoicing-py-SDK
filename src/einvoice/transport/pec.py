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
  the content was handed over) raises :class:`~einvoice.errors.OutcomeUnknown`:
  SdI may have it, and a second message with a new file name is a second
  invoice. :meth:`PecTransport.recover` looks for its receipts in the mailbox;
  resending the *same file name* is safe, because SdI discards a repeated name
  (00002).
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

import asyncio
import contextlib
import email.policy
import hashlib
import imaplib
import smtplib
from contextlib import AbstractContextManager
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Any, ClassVar

from .._clock import start_of
from ..errors import (
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    ValidationError,
)
from ..formats.base import RenderedDocument
from ..lifecycle import Notification
from ..models import Invoice
from ..naming import storable_name
from ..notifications import SdiReceipt as SdiReceipt
from ..notifications import parse_sdi_receipt
from ..signer import extract_p7m as extract_p7m
from ._guard import Departure
from ._pec_mailbox import (
    SDI_PEC_DOMAIN,
    PecCertification,
    PecInvoice,
    PecMailboxRead,
    PecReceipt,
    collect,
    sdi_address_in,
)
from ._pec_session import check_security, open_imap, open_smtp, read_folder
from ._sdi import (
    PEC_MAX_MESSAGE_BYTES,
    check_sdi_filename,
    furthest_receipt,
    is_repeated_name,
    receipt_notification,
    status_of_receipt,
)
from ._sdi import is_invoice_filename as is_invoice_filename
from ._sdi import is_receipt_filename as is_receipt_filename
from .base import (
    STATUS_ERROR,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    STATUS_UNKNOWN,
    Recovery,
    SubmissionResult,
    Transport,
    TransportConfig,
    TransportStatus,
)
from .events import observed
from .inbound import ReceivedDocument, ReceivedPage

__all__ = [
    "SDI_FIRST_ADDRESS",
    "SDI_PEC_DOMAIN",
    "PecTransport",
    "PecMailboxRead",
    "PecReceipt",
    "PecInvoice",
    "PecCertification",
    "sdi_address_in",
]

#: §3.1.1: the address of the first transmission.
SDI_FIRST_ADDRESS = "sdi01@pec.fatturapa.it"

#: Le ricevute del gestore PEC (``X-Ricevuta``, RFC 6109 §8.1.2) che dicono che
#: il messaggio è partito, e quelle che dicono di no.
_TAKEN = frozenset({"accettazione", "presa-in-carico", "avvenuta-consegna"})
_NOT_TAKEN = frozenset({"non-accettazione", "rilevazione-virus", "errore-consegna"})

#: Due file con lo stesso nome (00002): che cosa vuol dire, secondo di chi era
#: il secondo (:meth:`PecMailboxRead.repeated_name`).
_NAME_TAKEN = {
    "same": "SdI aveva già questo file (00002): si aspetta l'esito del primo invio",
    "other": "SdI ha scartato un altro file con lo stesso nome (00002): quel documento non è stato preso e "
             "va rimandato con un nome nuovo",
    "unknown": "SdI aveva già un file con questo nome (00002). Se è lo stesso documento mandato due volte, vale "
               "il primo. Se è un'altra fattura non è stata presa: va rimandata con un nome nuovo",
}

_MIME_FOR = {".p7m": ("application", "pkcs7-mime"), ".zip": ("application", "zip"),
             ".xml": ("application", "xml")}


#: Quanti messaggi illeggibili si raccontano in un elenco.
_MAX_TOLD = 5


def _written(code: int | None) -> int | None:
    """Il codice del server. ``smtplib`` dà −1 a una risposta che non si legge."""
    return code if code and code > 0 else None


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
    ``mailbox``           ``INBOX``                  folder holding the receipts, as the mail
                                                     client shows it (``Ricevute SdI``)
    ``lookback_days``     30                         window for :meth:`fetch_status`
    ``ca_file``           system store               extra CA bundle (tests, proxies)
    ====================  =========================  ==================================

    ``timeout`` is the config's, per connection attempt.
    """

    name = "pec"
    preset_transports = ("pec",)
    default_preset = "sdi_pec"
    #: SdI non ha un ambiente di prova per la PEC: ogni messaggio è vero.
    can_reach_sandbox = False
    simulator_defaults: ClassVar[dict[str, Any]] = {
        "username": "simulator@pec.simulator.invalid", "password": "simulator",
        "smtp_host": "smtp.simulator.invalid", "imap_host": "imap.simulator.invalid"}

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        config = self.config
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
            check_security(key, str(extra.get(key, "ssl")).lower())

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

    def _send(self, msg: EmailMessage, departure: Departure) -> dict:
        """Hand ``msg`` to the PEC provider, telling apart "not sent" from
        "maybe sent"."""
        payload = msg.as_bytes()
        with self._observed("SMTP") as outcome:
            smtp = open_smtp(self._gate)
            try:
                self._envelope(smtp)
                departure.leave()
                code = outcome.status = self._data(smtp, payload, str(msg["Message-ID"]))
            finally:
                try:
                    smtp.quit()
                except (OSError, smtplib.SMTPException):
                    smtp.close()
        return {"code": code, "message_id": msg["Message-ID"], "size": len(payload)}

    def _envelope(self, smtp: smtplib.SMTP) -> None:
        """Sender and recipient. Until the content goes, nothing has left."""
        try:
            code, reply = smtp.mail(self.sender)
            if code != 250:
                raise smtplib.SMTPSenderRefused(code, reply, self.sender)
            code, reply = smtp.rcpt(self.sdi_address)
            if code not in (250, 251):
                raise smtplib.SMTPRecipientsRefused({self.sdi_address: (code, reply)})
        except (smtplib.SMTPSenderRefused, smtplib.SMTPRecipientsRefused) as exc:
            # Un 5xx è un no: l'indirizzo non va. Il resto è temporaneo.
            raise (ProviderError if 500 <= code < 600 else ProviderUnreachable)(
                f"PEC: il server ha rifiutato l'invio prima del contenuto: {type(exc).__name__} "
                f"({code}). Niente è partito.", raw={"phase": "envelope", "code": code},
                code=_written(code)) from None
        except (OSError, smtplib.SMTPException) as exc:
            raise ProviderUnreachable(
                f"PEC: collegamento perso prima del contenuto: {type(exc).__name__}. "
                "Niente è partito: si può ritentare.", raw={"phase": "envelope"}) from None

    @staticmethod
    def _data(smtp: smtplib.SMTP, payload: bytes, message_id: str) -> int:
        """The content. After this the message may have left.

        smtplib raises only when DATA itself is refused; a refusal of the
        content comes back as a return value, and an answer it cannot read
        comes back as −1: there the provider has the message.
        """
        refused, code = False, None
        try:
            code = int(smtp.data(payload)[0])
        except smtplib.SMTPDataError as exc:
            refused, code = True, exc.smtp_code
        except (OSError, smtplib.SMTPException):
            pass  # nessuna risposta
        if code == 250:
            return code
        if code is not None and (refused or 400 <= code < 600):
            raise (DocumentRejected if 500 <= code < 600 else ProviderUnreachable)(
                f"PEC: il server ha rifiutato il messaggio ({code}): niente è partito.",
                raw={"phase": "data", "code": code}, code=_written(code))
        raise OutcomeUnknown(
            "PEC: il messaggio è stato consegnato al server e la sua risposta non è arrivata, o non "
            "si legge. L'esito è sconosciuto: SdI potrebbe averlo ricevuto. Controllare la casella "
            "(ricevuta di accettazione e ricevute SdI) prima di ritrasmettere; se si ritrasmette, "
            "farlo con lo STESSO nome file, che SdI scarta come duplicato (00002).",
            raw={"phase": "data", "message_id": message_id, "code": code})

    async def send_files(self, documents: list[RenderedDocument]) -> SubmissionResult:
        """Several files in one certified message (§3.1.1 allows it within 30 MB)."""
        msg, departure = self.build_message(documents), Departure()
        try:
            sent = await asyncio.to_thread(self._send, msg, departure)
        except asyncio.CancelledError:
            departure.stop()
            raise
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

    # ── la diagnosi ────────────────────────────────────────────────────
    def addresses(self) -> tuple[str, ...]:
        extra = self.config.extra
        hosts = (("smtp", extra.get("smtp_host")), ("imap", extra.get("imap_host")))
        return tuple(f"{kind}://{self._gate.mail_host(str(host))}" for kind, host in hosts if host)

    async def check_access(self) -> bool:
        """L'accesso alla casella, SMTP e IMAP. Nessun messaggio parte."""
        await asyncio.to_thread(self._sign_in)
        return True

    def _sign_in(self) -> None:
        with self._observed("SMTP"):
            smtp = open_smtp(self._gate)
            with contextlib.suppress(OSError, smtplib.SMTPException):
                smtp.quit()
        if self.config.extra.get("imap_host"):
            with self._observed("IMAP"):
                imap = open_imap(self._gate)
                with contextlib.suppress(OSError, imaplib.IMAP4.error):
                    imap.logout()

    def _observed(self, method: str) -> AbstractContextManager[Any]:
        """L'evento di una connessione, per i log."""
        host = self._gate.mail_host(str(self.config.extra.get(f"{method.lower()}_host") or ""))
        return observed(self._gate.emit, transport=self.name, environment=str(self._stamp()),
                        method=method, host=host)

    # ── reading ────────────────────────────────────────────────────────
    _collect = staticmethod(collect)

    def _read(self, since: date | None, after_uid: int, limit: int | None = None) -> PecMailboxRead:
        with self._observed("IMAP"):
            imap = open_imap(self._gate)
            try:
                return read_folder(imap, str(self.config.extra.get("mailbox") or "INBOX"), since, after_uid, limit)
            finally:
                with contextlib.suppress(OSError, imaplib.IMAP4.error):
                    imap.logout()

    async def read_mailbox(self, *, since: date | None = None, after_uid: int = 0) -> PecMailboxRead:
        """Read the mailbox (read-only: nothing is marked, moved or deleted).

        ``after_uid`` reads only what arrived after a previous pass
        (:attr:`PecMailboxRead.last_uid`); ``since`` limits by date.

        :raises ProviderError: the mailbox could not be opened or read.
        """
        return await asyncio.to_thread(self._read, since, after_uid)

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Where a transmitted file stands, from the receipts in the mailbox.

        ``provider_id`` is the file name returned by :meth:`transmit`. The
        furthest receipt wins (see :func:`~einvoice.transport._sdi.furthest_receipt`).
        Due documenti mandati con lo stesso nome non si distinguono: lo stato è
        ``unknown`` e il messaggio lo dice.
        """
        read = await self.read_mailbox(since=self._since())
        names = provider_id.split(",")
        receipts = [r for name in names for r in read.receipts_for(name)]
        whose = [found for name in names if (found := read.repeated_name(name))]
        repeated = next((w for w in ("other", "unknown", "same") if w in whose), None)
        best = furthest_receipt(receipts)
        if best is None:
            return self._without_receipts(provider_id, read, repeated)
        status = status_of_receipt(best)
        message = best.note or (str(best.errors[0]) if best.errors else None)
        if repeated in ("other", "unknown"):
            message = f"{message or f'Ricevuta {best.kind}'}. {_NAME_TAKEN[repeated]}"
            if repeated == "other" and status != STATUS_REJECTED:
                status = STATUS_UNKNOWN  # vera per un documento, falsa per l'altro
        return TransportStatus(
            transport=self.name, provider_id=provider_id,
            status=status, sdi_id=best.sdi_id, sdi_status=best.kind, message=message,
            raw={"receipts": [r.kind for r in receipts],
                 "errors": [{"code": e.code, "description": e.description} for e in best.errors],
                 "assigned_address": read.assigned_address, "repeated_name": repeated},
        )

    # ── le fatture ricevute ────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """The invoices SdI delivered to this mailbox, with their files: reading a message
        already brings them down. ``after`` is the UID to start from.

        Without ``since`` it looks back ``lookback_days``. The mailbox is only read: which
        ones have been taken is up to the caller, by ``provider_id``.
        """
        if after is not None and not after.isdigit():
            raise ValueError(f"PEC: after è l'UID di un messaggio, non {after!r}")
        told = [] if since is not None or after else [
            f"PEC: gli ultimi {self._lookback} giorni. Per andare più indietro, since."]
        day = since.astimezone(UTC).date() if isinstance(since, datetime) else since
        # IMAP conta i giorni sull'orologio del server: uno in più, e si toglie dopo.
        first = None if after and day is None else (day - timedelta(days=1) if day else self._since())
        read = await asyncio.to_thread(self._read, first, int(after or 0), max(1, limit))
        documents = [self._arrived(invoice) for invoice in read.invoices]
        if since is not None:
            start = start_of(since)
            documents = [d for d in documents if d.received_at is None or d.received_at >= start]
        return ReceivedPage(self.name, documents, message=" ".join([*told, *read.problems[:_MAX_TOLD]]),
                            next=str(read.next_uid) if read.next_uid is not None else None)

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        uid, _, _name = provider_id.partition("/")
        if uid.isdigit() and int(uid):
            read = await asyncio.to_thread(self._read, None, int(uid) - 1, 1)
            for invoice in read.invoices:
                if invoice.key == provider_id:
                    return self._arrived(invoice)
        raise ProviderError(f"PEC: nella casella non c'è più {provider_id}.")

    def _arrived(self, invoice: PecInvoice) -> ReceivedDocument:
        told = invoice.metadata
        return ReceivedDocument(
            self.name, invoice.key, content=invoice.original or invoice.content, sdi_id=invoice.sdi_id,
            filename=storable_name(invoice.filename), received_at=invoice.received_at,
            raw={"uid": invoice.uid, "metadata": dict(told.raw) if told else None})

    @property
    def _lookback(self) -> int:
        return int(self.config.extra.get("lookback_days", 30))

    def _since(self) -> date:
        return (self._now() - timedelta(days=self._lookback)).date()

    def _without_receipts(self, provider_id: str, read: PecMailboxRead, repeated: str | None) -> TransportStatus:
        """SdI non ha ancora risposto: resta ciò che dice il gestore PEC."""
        certified = read.certified(provider_id.split(",")[0])
        status, message = STATUS_PENDING, (
            "Nessuna ricevuta SdI nella casella negli ultimi "
            f"{int(self.config.extra.get('lookback_days', 30))} giorni")
        if repeated:
            status, message = STATUS_PENDING if repeated == "same" else STATUS_UNKNOWN, _NAME_TAKEN[repeated]
        elif certified & _NOT_TAKEN and "avvenuta-consegna" not in certified:
            status, message = STATUS_ERROR, (
                f"Il gestore PEC non ha consegnato il messaggio ({', '.join(sorted(certified & _NOT_TAKEN))}): "
                "SdI non lo ha ricevuto, si può ritrasmettere")
        elif "avvenuta-consegna" in certified:
            message = "Messaggio consegnato a SdI: si aspetta la sua ricevuta"
        return TransportStatus(
            transport=self.name, provider_id=provider_id, status=status, message=message,
            raw={"assigned_address": read.assigned_address, "problems": read.problems,
                 "certified": sorted(certified), "repeated_name": repeated})

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Cerca nella casella le ricevute del messaggio: quelle di SdI, per
        nome del file, e quelle del gestore PEC."""
        name = rendered.filename
        same_name = ("Ritrasmettere lo stesso file, con lo stesso nome, non crea una seconda fattura: SdI "
                     "scarta un nome ripetuto (00002).")
        if not self.config.extra.get("imap_host"):
            return Recovery.unknown("PEC: senza 'imap_host' le ricevute non si leggono da qui. " + same_name,
                                    safe_to_resend=True)
        read = await self.read_mailbox(since=self._since())
        if self._name_of_another(read, rendered):
            return Recovery.unknown(
                f"PEC: SdI ha già un altro documento col nome {name}. Se questo è arrivato, lo ha scartato "
                "(00002); se non è arrivato, lo scarterebbe. Rifarlo con un progressivo nuovo e mandare quello.")
        certified = read.certified(name, (raw or {}).get("message_id"))
        if read.receipts_for(name) or certified & _TAKEN:
            return Recovery.received(SubmissionResult(
                transport=self.name, status=STATUS_SUBMITTED, provider_id=name, filename=name,
                message="Il messaggio è partito: le sue ricevute sono nella casella",
                raw={"certified": sorted(certified), "message_id": (raw or {}).get("message_id")}))
        if certified & _NOT_TAKEN:
            return Recovery.not_received("PEC: il gestore non ha accettato il messaggio. Si può ritrasmettere.")
        return Recovery.unknown("PEC: nella casella non c'è ancora nessuna ricevuta del messaggio. Aspettare "
                                "qualche minuto e richiedere. " + same_name, safe_to_resend=True)

    @staticmethod
    def _name_of_another(read: PecMailboxRead, rendered: RenderedDocument) -> bool:
        """Il nome del file è già di un documento diverso, secondo l'impronta
        nelle sue ricevute (SHA-256)."""
        ours = hashlib.sha256(rendered.content).hexdigest()
        owners = [r.file_hash or "" for r in read.about(rendered.filename) if not is_repeated_name(r.receipt)]
        return bool(owners) and all(len(found) == len(ours) and found != ours for found in owners)

    def parse_notification(self, payload: dict) -> Notification | None:
        """A receipt handed over by the host (``{"xml": bytes | str}``)."""
        xml = payload.get("xml")
        return receipt_notification(parse_sdi_receipt(xml)) if xml else None

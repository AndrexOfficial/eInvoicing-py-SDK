"""Che cosa c'è in una casella PEC: ricevute di SdI, fatture ricevute, ricevute
del gestore.

Tre specie di messaggi, che si riconoscono dalle intestazioni (RFC 6109):

* con ``X-Ricevuta`` è il gestore PEC che parla di un messaggio mandato da qui;
* da un indirizzo di SdI è una ricevuta o una fattura;
* tutto il resto è posta di chiunque, e un allegato col nome giusto non basta a
  farne una ricevuta.
"""
from __future__ import annotations

import email.message
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import getaddresses, parsedate_to_datetime

from ..lifecycle import Notification
from ..notifications import SdiReceipt, parse_sdi_receipt
from ..signer import extract_p7m
from ._sdi import is_invoice_filename, is_receipt_filename, is_repeated_name, receipt_notification

__all__ = ["SDI_PEC_DOMAIN", "PecCertification", "PecInvoice", "PecMailboxRead", "PecReceipt", "collect",
           "sdi_address_in"]

#: The domain SdI's PEC addresses live on (``sdi01@pec.fatturapa.it``).
SDI_PEC_DOMAIN = "pec.fatturapa.it"
#: Fra un nome di file e l'altro, nell'oggetto di un messaggio.
_BETWEEN_NAMES = re.compile(r"[\s,;]+")
#: L'impronta del file dentro una ricevuta (``MessaggiFatturaTypes``).
_HASH = re.compile(rb"<(?:[\w.-]+:)?Hash\s*>\s*([^<\s]+)\s*</")
#: «Fattura duplicata»: SdI ha già anche questo numero (controlli SdI).
_REPEATED_INVOICE = "00404"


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
    #: L'impronta del file di cui parla (``Hash``). C'è nelle ricevute delle
    #: fatture fra privati, non in quelle verso la pubblica amministrazione.
    file_hash: str | None = None

    def to_notification(self) -> Notification:
        return receipt_notification(self.receipt)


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
    #: The file as it arrived, envelope included: the original to keep.
    original: bytes = field(default=b"", repr=False)
    #: When the message reached the mailbox. SdI's metadata carry no date.
    received_at: datetime | None = None

    @property
    def sdi_id(self) -> str | None:
        return self.metadata.sdi_id if self.metadata else None

    @property
    def key(self) -> str:
        """What :meth:`~einvoice.transport.pec.PecTransport.fetch_received` finds it by:
        the message and the file."""
        return f"{self.uid}/{self.filename}"


@dataclass
class PecCertification:
    """Una ricevuta del gestore PEC su un messaggio mandato da questa casella.

    Parla del messaggio, non della fattura: «consegnato» vuol dire nella
    casella di SdI, che poi risponde con le sue ricevute.
    """

    #: ``accettazione``, ``avvenuta-consegna``, ``errore-consegna``… come
    #: scritto in ``X-Ricevuta``.
    kind: str
    subject: str
    #: Il ``Message-ID`` del messaggio a cui si riferisce.
    message_id: str | None
    uid: int


@dataclass
class PecMailboxRead:
    """What one pass over the mailbox found."""

    receipts: list[PecReceipt] = field(default_factory=list)
    invoices: list[PecInvoice] = field(default_factory=list)
    #: The latest SdI address seen: store it and transmit there next time.
    assigned_address: str | None = None
    #: Pass it back as ``after_uid`` to read only what arrived since. It stops
    #: before the first message the server did not hand over: the next pass
    #: reads that one again, and the ones after it with it.
    last_uid: int = 0
    #: Messages and attachments that could not be read, with the reason. Never
    #: raised: one broken message must not hide the receipts in the others.
    problems: list[str] = field(default_factory=list)
    #: Le ricevute del gestore PEC sui messaggi mandati.
    certifications: list[PecCertification] = field(default_factory=list)
    #: Dove la lettura si è fermata, se si era chiesto un massimo di fatture e ci sono
    #: altri messaggi: da ripassare come ``after_uid``.
    next_uid: int | None = None

    def about(self, filename: str) -> list[PecReceipt]:
        """The SdI messages about one transmitted file, matched on ``NomeFile``."""
        return [r for r in self.receipts if r.receipt.filename == filename]

    def receipts_for(self, filename: str) -> list[SdiReceipt]:
        """The receipts about one transmitted file, matched on ``NomeFile``."""
        return [r.receipt for r in self.about(filename)]

    def repeated_name(self, filename: str) -> str | None:
        """Di chi era un file scartato perché il nome era già usato (00002).

        ``"same"``: lo stesso documento mandato due volte, e vale il primo.
        ``"other"``: un documento diverso, che SdI non ha preso. ``"unknown"``:
        le ricevute non lo dicono. ``None``: nessuno scarto di questo tipo.
        """
        about = self.about(filename)
        first = {r.file_hash for r in about if r.file_hash and not is_repeated_name(r.receipt)}
        answers = {_whose(r, first) for r in about if is_repeated_name(r.receipt)}
        return next((a for a in ("other", "unknown", "same") if a in answers), None)

    def certified(self, filename: str, message_id: str | None = None) -> set[str]:
        """Che cosa dice il gestore PEC del messaggio con questo file: i tipi
        delle sue ricevute. L'oggetto del messaggio porta il nome del file."""
        return {c.kind for c in self.certifications if filename in _BETWEEN_NAMES.split(c.subject)
                or (message_id and c.message_id == message_id)}


def _whose(refused: PecReceipt, first: set[str]) -> str:
    if any(str(error.code) == _REPEATED_INVOICE for error in refused.receipt.errors):
        return "same"  # anche il numero della fattura è già suo
    if not refused.file_hash or not first:
        return "unknown"
    return "same" if refused.file_hash in first else "other"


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


def _written_at(message: email.message.Message) -> datetime | None:
    """La data scritta sul messaggio; ``None`` se manca o non si legge."""
    try:
        at = parsedate_to_datetime(str(message.get("Date") or ""))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def collect(message: email.message.Message, uid: int, out: PecMailboxRead, at: datetime | None = None) -> None:
    """Aggiunge a ``out`` ciò che porta un messaggio della casella, arrivato ``at``."""
    kind = str(message.get("X-Ricevuta") or "").strip().lower()
    if kind:
        # La ricevuta di avvenuta consegna riporta in allegato il messaggio
        # mandato, fattura compresa, e la firma il gestore di SdI: letta
        # come le altre, la fattura emessa finiva fra quelle ricevute.
        out.certifications.append(PecCertification(
            kind=kind, subject=str(message.get("Subject") or ""), uid=uid,
            message_id=str(message.get("X-Riferimento-Message-ID") or "").strip() or None))
        return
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
            stamp = _HASH.search(raw)
            out.receipts.append(PecReceipt(
                receipt=receipt, attachment=name, uid=uid, sdi_address=sdi,
                file_hash=stamp.group(1).decode("ascii", "replace").lower() if stamp else None))
            found_receipt = True
        elif is_invoice_filename(name):
            signed = name.lower().endswith(".p7m")
            try:
                content = extract_p7m(raw) if signed else raw
            except ValueError as exc:
                out.problems.append(f"UID {uid} {name}: {exc}")
                continue
            invoices.append(PecInvoice(filename=name, content=content, signed=signed, uid=uid, original=raw))
    for invoice in invoices:
        invoice.metadata = metadata
        invoice.received_at = at or _written_at(message)
    out.invoices.extend(invoices)
    if sdi and (found_receipt or invoices):
        # Messages are read in UID order: the last one SdI wrote from is
        # the address it is using now.
        out.assigned_address = sdi

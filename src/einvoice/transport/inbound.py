"""Ciò che arriva: le fatture dei fornitori e le prove dell'autorità.

    async for document in transport.received(since=date(2026, 12, 1)):
        if document.problem:
            warn(document.provider_id, document.problem)
            continue
        archive(document.filename, document.content)   # l'originale, com'è arrivato
        for invoice in document.invoices():
            register(invoice)

:attr:`ReceivedDocument.content` è il file com'è arrivato, busta di firma compresa: è
l'originale, ed è quello da conservare. :attr:`ReceivedDocument.xml` è la fattura che
c'è dentro: fuori dalla firma, da un archivio, dalla busta di Peppol o da un PDF ibrido
(Factur-X, ZUGFeRD).

**La stessa fattura può arrivare due volte**: a chi riprende dopo un'interruzione e a
chi non conferma. Prima di registrarla si guarda se ``provider_id`` c'è già.

**Riprendere da dove si era rimasti**: dal :attr:`ReceivedPage.complete_until` dell'ultima
lettura dove c'è, altrimenti da un giorno prima dell'ultima lettura. Una fattura può
comparire nell'elenco un po' dopo essere arrivata.
"""
from __future__ import annotations

import io
import re
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree as ET

from ..errors import ValidationError
from .environment import is_real

if TYPE_CHECKING:
    from ..models import Invoice
    from ..notifications import SdiReceipt

__all__ = ["EVIDENCE_KINDS", "OPERATIONS", "RESPONSES", "Evidence", "ReceivedDocument", "ReceivedPage",
           "invoices_in"]

#: Ciò che un canale può saper fare (:attr:`~einvoice.transport.base.Transport.operations`).
OPERATIONS = {
    "send": "Manda un documento",
    "status": "Rilegge lo stato di un documento inviato",
    "notify": "Legge le notifiche del fornitore",
    "recover": "Cerca un invio dall'esito sconosciuto",
    "access": "Prova le credenziali senza mandare niente",
    "receive": "Elenca e scarica i documenti ricevuti",
    "confirm": "Segna come preso un documento ricevuto",
    "evidence": "Scarica le ricevute e gli originali dell'autorità",
    "respond": "Risponde a una fattura: accettata, rifiutata, pagata",
}

#: Le prove di un documento inviato.
EVIDENCE_KINDS = {
    "receipt": "La ricevuta dell'autorità (SdI, l'UPO di KSeF)",
    "original": "L'originale col sigillo dell'autorità: è il documento da conservare (e-Factura)",
    "delivery": "La prova di consegna della rete (Peppol)",
}

#: Le risposte a una fattura, con le parole di Peppol (Invoice Response) e della
#: riforma francese. Le manda chi compra; ``collected`` chi vende.
RESPONSES = {
    "acknowledged": "Presa in carico",
    "in_process": "In lavorazione",
    "under_query": "Sospesa: serve un chiarimento",
    "disputed": "Contestata",
    "accepted": "Approvata",
    "partly_accepted": "Approvata in parte",
    "refused": "Rifiutata",
    "paid": "Pagamento disposto",
    "collected": "Incassata",
}

#: Quanti file si aprono di un archivio, e quanto possono pesare aperti: chiunque può
#: mandare una fattura, anche un archivio fatto per riempire il disco.
_MAX_FILES = 1000
_MAX_UNPACKED = 100 * 1024 * 1024
#: Un archivio dentro un altro si apre, il terzo no.
_MAX_DEPTH = 2
_SBDH = "StandardBusinessDocument"
_STREAM = re.compile(rb"stream\r?\n")
_XML_START = re.compile(rb"^(?:\xef\xbb\xbf)?\s*<")


@dataclass
class ReceivedDocument:
    """Un documento ricevuto. In un elenco non porta il file: lo scarica
    :meth:`~einvoice.transport.base.Transport.fetch_received`."""

    transport: str
    #: L'identificativo con cui il fornitore lo conosce.
    provider_id: str
    #: Il file com'è arrivato: l'originale da conservare. ``None`` in un elenco.
    content: bytes | None = field(default=None, repr=False)
    #: Il nome del file, senza cartelle né caratteri che un disco non ammette.
    filename: str = ""
    #: Quando il fornitore lo ha ricevuto.
    received_at: datetime | None = None
    sdi_id: str | None = None
    #: Chi l'ha emessa, il numero e la data, per quanto li dice l'elenco. Quelli che
    #: valgono sono nel file (:meth:`invoices`).
    sender: str | None = None
    number: str | None = None
    issued_on: date | None = None
    #: Il fornitore lo ha già segnato come preso. ``None`` = non lo dice.
    confirmed: bool | None = None
    #: Perché non si è potuto scaricare; vuoto se è andato tutto bene.
    problem: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)
    #: Da dove arriva: ``production``, ``sandbox``, ``simulator``.
    environment: str | None = None

    @property
    def real(self) -> bool | None:
        """Il documento è vero: arriva dalla produzione. ``None`` = non si sa."""
        return is_real(self.environment)

    @property
    def signed(self) -> bool:
        """Il file è in una busta di firma (``.p7m``). La firma non è verificata."""
        from ..signer import is_p7m

        return self.content is not None and is_p7m(self.content)

    def invoice_files(self) -> list[tuple[str, bytes]]:
        """I file di fattura che contiene, col loro nome (:func:`invoices_in`).

        :raises ValidationError: il file non c'è, o non è una fattura.
        """
        if self.content is None:
            raise ValidationError(f"{self.provider_id}: il file non è stato scaricato" + (
                f": {self.problem}" if self.problem else " (fetch_received)"))
        return invoices_in(self.content, self.filename)

    @property
    def xml(self) -> bytes:
        """La fattura, fuori da ciò che la avvolge; di un archivio, la prima.

        :raises ValidationError: il file non c'è, o non è una fattura.
        """
        return self.invoice_files()[0][1]

    def invoices(self) -> list[Invoice]:
        """Le fatture lette: un file può portarne più d'una.

        :raises ValidationError: il file non c'è, o non è una fattura.
        """
        from ..parsing import parse_invoices

        return [invoice for _name, xml in self.invoice_files() for invoice in parse_invoices(xml)]


@dataclass
class ReceivedPage:
    """Una pagina dell'elenco dei documenti ricevuti."""

    transport: str
    documents: list[ReceivedDocument] = field(default_factory=list)
    #: Da ripassare come ``after`` per la pagina seguente. ``None`` = è l'ultima.
    next: str | None = None
    #: Ciò che l'elenco non dice, per esempio perché il fornitore va indietro solo di
    #: un certo numero di giorni.
    message: str = ""
    #: Fino a quando l'elenco è completo, dove il fornitore lo dice (KSeF): la lettura
    #: seguente riparte da qui, con ``since``. ``None`` = non lo dice.
    complete_until: datetime | None = None
    environment: str | None = None

    def __iter__(self) -> Iterator[ReceivedDocument]:
        return iter(self.documents)

    def __len__(self) -> int:
        return len(self.documents)


@dataclass
class Evidence:
    """Una prova di un documento inviato, da conservare insieme a lui."""

    transport: str
    #: L'identificativo del documento a cui si riferisce.
    provider_id: str
    #: Una di :data:`EVIDENCE_KINDS`.
    kind: str
    content: bytes = field(repr=False)
    filename: str = ""
    at: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)
    environment: str | None = None

    @property
    def real(self) -> bool | None:
        """La prova è di un documento vero. ``None`` = non si sa."""
        return is_real(self.environment)

    def sdi_receipt(self) -> SdiReceipt:
        """La ricevuta di SdI, letta.

        :raises ValidationError: non è una ricevuta di SdI.
        """
        from ..notifications import parse_sdi_receipt

        return parse_sdi_receipt(self.content)


# ── la fattura dentro ciò che è arrivato ───────────────────────────────


def invoices_in(content: bytes, filename: str = "") -> list[tuple[str, bytes]]:
    """I file di fattura dentro ciò che è arrivato, col loro nome.

    Uno per un XML, firmato o no; tutti quelli di un archivio ZIP; l'allegato di un PDF
    ibrido; il documento dentro la busta di Peppol (SBDH). La firma non è verificata.

    :raises ValidationError: non c'è nessuna fattura che si legga.
    """
    found = _found_in(content, filename or "documento.xml", 0)
    if not found:
        raise ValidationError("Il documento ricevuto non contiene una fattura elettronica")
    return found


def _found_in(content: bytes, name: str, depth: int) -> list[tuple[str, bytes]]:
    from ..signer import is_p7m, unwrap_signed_file

    if is_p7m(content):
        name, content = unwrap_signed_file(name, content)
    if content.startswith(b"PK"):
        return _in_archive(content, depth)
    if content.startswith(b"%PDF"):
        attached = _in_pdf(content)
        return [(name.rpartition(".")[0] + ".xml", attached)] if attached is not None else []
    xml = _invoice_xml(content)
    return [(name, xml)] if xml is not None else []


def _in_archive(content: bytes, depth: int) -> list[tuple[str, bytes]]:
    if depth >= _MAX_DEPTH:
        return []
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            entries = [entry for entry in archive.infolist() if not entry.is_dir()]
            if len(entries) > _MAX_FILES or sum(entry.file_size for entry in entries) > _MAX_UNPACKED:
                raise ValidationError(f"L'archivio ricevuto è troppo grande per aprirlo ({len(entries)} file)")
            files = [(entry.filename.rpartition("/")[2], archive.read(entry)) for entry in entries]
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError) as exc:
        raise ValidationError(f"L'archivio ricevuto non si apre ({type(exc).__name__})") from exc
    return [found for inner, data in files for found in _found_in(data, inner, depth + 1)]


def _invoice_xml(content: bytes) -> bytes | None:
    """``content`` se è una fattura, o quella dentro la busta di Peppol."""
    from .._xml import parse_untrusted
    from ..parsing import detect_standard

    if not _XML_START.match(content[:200]):
        return None
    try:
        root = parse_untrusted(content)
    except (ET.ParseError, ValueError):
        return None
    if root.tag.rpartition("}")[2] == _SBDH:
        inner = next((child for child in root if not child.tag.endswith("Header")), None)
        if inner is None:
            return None
        content = ET.tostring(inner, encoding="utf-8", xml_declaration=True)
    try:
        detect_standard(content)
    except ValidationError:
        return None
    return content


def _in_pdf(content: bytes) -> bytes | None:
    """L'XML allegato a un PDF ibrido. Un allegato è sempre un flusso a sé, compresso o
    no: si guardano tutti, e quello che si legge come una fattura è lei."""
    for number, start in enumerate(_STREAM.finditer(content)):
        if number >= _MAX_FILES:
            break
        end = content.find(b"endstream", start.end())
        if end < 0:
            break
        data = _unpacked(content[start.end():end])
        xml = _invoice_xml(data) if data is not None else None
        if xml is not None:
            return xml
    return None


def _unpacked(stream: bytes) -> bytes | None:
    """Un flusso del PDF, se è un XML; ``None`` per le immagini e i caratteri."""
    if _XML_START.match(stream[:200]):
        return stream
    opened = zlib.decompressobj()
    try:
        head = opened.decompress(stream, 512)
        if not _XML_START.match(head):
            return None
        return head + opened.decompress(opened.unconsumed_tail, _MAX_UNPACKED)
    except zlib.error:
        return None

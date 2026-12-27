"""Il pivot di Chorus Pro: una fattura ricevuta, coi suoi allegati.

Chi riceve non scarica il file del fornitore. Chorus Pro lo mette in un XML suo, il «fichier
pivot» (FEN0036A), con ciò che sa della fattura e con ogni allegato, compresso e in base64. La
forma è quella di ``CPPFacturePivot_V2_02.xsd`` e degli esempi ufficiali, negli articoli KB0011491
e KB0011583 di https://portail.chorus-pro.gouv.fr/aife_documentation, letti il 2026-12-26.

Ogni fattura ha un originale (``TypePJ`` 01), nel formato in cui è stata depositata. Se è un PDF
senza dati, o un XML che qui non si legge, vale la copia Factur-X che Chorus Pro ne fa dal
18/10/2023: il suo nome comincia per ``PJ00``, quello degli allegati del fornitore per ``PJ01``,
``PJ02``… Un allegato può essere la fattura di un altro, e non si legge mai come questa.
"""
from __future__ import annotations

import base64
import binascii
import io
import re
import zipfile
import zlib
from dataclasses import dataclass
from xml.etree import ElementTree as ET

from ..._xml import parse_untrusted
from ...errors import ValidationError
from ...models import Attachment
from ..inbound import ReceivedDocument, invoices_in

__all__ = ["PivotDocument", "padded_base64"]

_ROOT = "CPPFacturePivot"
_ORIGINAL = "01"
#: La copia di Chorus Pro: ``PJ00FAC…`` negli esempi, ``PJ 00X FAC…`` nell'articolo.
_COPY = re.compile(r"PJ\s*00")
#: Quanto può pesare un allegato fuori dal suo ZIP: una fattura arriva a 120 MB in tutto.
_MAX_UNPACKED = 120 * 1024 * 1024


class PivotDocument(ReceivedDocument):
    """Una fattura ricevuta su Chorus Pro: ``content`` è il pivot, com'è arrivato."""

    def invoice_files(self) -> list[tuple[str, bytes]]:
        """La fattura del fornitore; se non si legge, la copia Factur-X di Chorus Pro.

        :raises ValidationError: il pivot non c'è, o non porta una fattura che si legga.
        """
        enclosed = _enclosed(self.content)
        if not enclosed:  # manca il file, o è un documento com'è: vale la lettura di tutti
            return super().invoice_files()
        for wanted in ([one for one in enclosed if one.kind == _ORIGINAL],
                       [one for one in enclosed if one.kind != _ORIGINAL and _COPY.match(one.name)]):
            found = [file for one in wanted for file in one.invoices()]
            if found:
                return found
        raise ValidationError("Il pivot di Chorus Pro non porta una fattura che si legga: l'originale non ha dati "
                              "strutturati e la copia Factur-X non c'è")

    def attachments(self) -> list[Attachment]:
        """Tutti i file del pivot: l'originale, la copia di Chorus Pro, gli allegati. In
        ``description`` c'è la categoria che ha scelto il fornitore.

        :raises ValidationError: il pivot non c'è, o un allegato non si apre.
        """
        enclosed = _enclosed(self.content)
        if not enclosed:
            raise ValidationError("Il documento non è un pivot di Chorus Pro: non porta allegati")
        return [Attachment(one.given or one.name, one.content(), one.mime, one.category or None) for one in enclosed]


@dataclass(frozen=True)
class _Enclosed:
    """Un allegato (``PJ``) com'è scritto nel pivot."""

    kind: str
    #: Il nome che gli dà Chorus Pro, e quello che aveva per il fornitore.
    name: str
    given: str
    category: str
    mime: str
    packed: str

    def content(self) -> bytes:
        """Il file. :raises ValidationError: non si apre."""
        try:
            return _unzipped(padded_base64(self.packed), self.name)
        except (ValueError, zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError) as exc:
            raise ValidationError(f"Un allegato del pivot di Chorus Pro non si apre ({type(exc).__name__})") from exc

    def invoices(self) -> list[tuple[str, bytes]]:
        """Le fatture che si leggono in questo file, o niente."""
        try:
            return invoices_in(self.content(), self.name)
        except ValidationError:
            return []


def _enclosed(content: bytes | None) -> list[_Enclosed]:
    """Gli allegati di un pivot; vuoto se il documento è altro."""
    try:
        root = parse_untrusted(content or b"")
    except (ET.ParseError, ValueError):
        return []
    if root.tag != _ROOT:
        return []

    def told(part: ET.Element, name: str) -> str:
        return (part.findtext(name) or "").strip()

    return [_Enclosed(told(part, "TypePJ"), told(part, "NomPJ"), told(part, "NomPJOrigine"),
                      told(part, "CategoriePJ"), told(part, "MimeTypePJ") or "application/octet-stream",
                      part.findtext("Contenu") or "") for part in root.iter("PJ")]


def padded_base64(text: str) -> bytes:
    """I byte dietro un testo in base64, anche andato a capo o senza il riempimento finale.

    :raises ValueError: non è base64.
    """
    written = "".join(text.split())
    try:
        return base64.b64decode(written + "=" * (-len(written) % 4), validate=True)
    except binascii.Error as exc:
        raise ValueError("non è base64") from exc


def _unzipped(packed: bytes, name: str) -> bytes:
    """Il file fuori dallo ZIP di Chorus Pro, che ne porta uno solo. Un archivio diverso l'ha
    allegato il fornitore, e resta com'è."""
    if not packed.startswith(b"PK"):
        return packed
    with zipfile.ZipFile(io.BytesIO(packed)) as archive:
        entries = archive.infolist()
        if len(entries) != 1 or (_is_archive(name) and not _is_archive(entries[0].filename)):
            return packed
        if entries[0].file_size > _MAX_UNPACKED:
            raise ValidationError("Un allegato del pivot di Chorus Pro è troppo grande per aprirlo")
        return archive.read(entries[0])


def _is_archive(name: str) -> bool:
    return name.lower().endswith(".zip")

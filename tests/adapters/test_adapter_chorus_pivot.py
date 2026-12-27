"""Il pivot di Chorus Pro, con gli allegati come li scrivono gli esempi ufficiali.

La forma è quella di ``CPPFacturePivot_V2_02.xsd`` (articolo KB0011491 di
https://portail.chorus-pro.gouv.fr/aife_documentation) e degli esempi FEN0036A (KB0011583), letti il
2026-12-26: 114 pivot, 128 fatture con un originale ciascuna, 195 allegati, ognuno in uno ZIP a una
voce; sei di quelle voci hanno un nome diverso da ``NomPJ``.
"""
from __future__ import annotations

import base64
import io
import textwrap
import zipfile
from typing import Any

import pytest
from test_adapter_chorus_pro import bill, in_pdf

from einvoice.errors import ValidationError
from einvoice.transport.adapters import _chorus_pivot
from einvoice.transport.adapters._chorus_pivot import PivotDocument

#: Un PDF senza dati, come 87 dei 128 originali.
PLAIN = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"
THIS = bill()[0]
ANOTHER = bill(number="ALTRUI-1")[0]


def _zip(name: str, content: bytes, *more: tuple[str, bytes]) -> bytes:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        for entry, inside in ((name, content), *more):
            archive.writestr(entry, inside)
    return packed.getvalue()


def _pj(name: str, packed: bytes | str, kind: str = "02", *, given: str = "", category: str = "",
        mime: str = "application/pdf") -> str:
    """Un allegato, coi campi nell'ordine dello schema."""
    text = packed if isinstance(packed, str) else base64.b64encode(packed).decode()
    return (f"<PJ><Contenu>{text}</Contenu><NomPJ>{name}</NomPJ>"
            + (f"<NomPJOrigine>{given}</NomPJOrigine>" if given else "")
            + (f"<CategoriePJ>{category}</CategoriePJ>" if category else "")
            + f"<TypePJ>{kind}</TypePJ><MimeTypePJ>{mime}</MimeTypePJ></PJ>")


def _pivot(*enclosed: str) -> PivotDocument:
    return PivotDocument("chorus_pro", "141", content=(
        '<?xml version="1.0" encoding="UTF-8"?><CPPFacturePivot><Enveloppe/><CPPFactures Compteur="1">'
        '<CPPFacturePivotUnitaire NumOrdre="1">' + "".join(enclosed)
        + "</CPPFacturePivotUnitaire></CPPFactures></CPPFacturePivot>").encode())


def _numbers(document: PivotDocument) -> list[Any]:
    return [invoice.number for invoice in document.invoices()]


ORIGINAL = _pj("FAC0001.xml", _zip("FAC0001.xml", THIS.content), "01", mime="application/xml")


def test_the_invoice_is_the_original_and_not_an_attachment():
    pivot = _pivot(_pj("PJ01FAC0001.xml", _zip("PJ01FAC0001.xml", ANOTHER.content)), ORIGINAL)
    assert pivot.invoice_files() == [("FAC0001.xml", THIS.content)] and _numbers(pivot) == ["F2026-107"]


@pytest.mark.parametrize("copy", ["PJ00FAC0001.pdf", "PJ 00X FAC0001.pdf"])
def test_an_original_without_data_leaves_room_to_the_copy_of_chorus_pro(copy):
    """Dal 18/10/2023 Chorus Pro ne fa una Factur-X; ``PJ01`` è il primo allegato del fornitore."""
    plain = _pj("FAC0001.pdf", _zip("FAC0001.pdf", PLAIN), "01")
    theirs = _pj("PJ01FAC0001.pdf", _zip("PJ01FAC0001.pdf", in_pdf(ANOTHER).content))
    assert _numbers(_pivot(plain, theirs, _pj(copy, _zip(copy, in_pdf(THIS).content)))) == ["F2026-107"]
    with pytest.raises(ValidationError, match="la copia Factur-X non c'è"):
        _pivot(plain, theirs).invoices()


def test_every_file_with_its_names():
    pivot = _pivot(ORIGINAL, _pj("PJ01FAC0001.pdf", _zip("altro_nome.pdf", PLAIN), given="devis signé.pdf",
                                 category="Devis"))
    original, quote = pivot.attachments()
    assert (original.filename, original.content, original.mime) == ("FAC0001.xml", THIS.content, "application/xml")
    assert (quote.filename, quote.content, quote.description) == ("devis signé.pdf", PLAIN, "Devis")


def test_an_archive_of_the_supplier_stays_whole():
    """Lo ZIP di Chorus Pro porta una voce sola. Uno del fornitore ci sta dentro, o arriva com'è."""
    theirs = _zip("plan.dwg", b"disegno")
    pivot = _pivot(_pj("PJ01.zip", _zip("PJ01.zip", theirs)), _pj("PJ02.zip", theirs),
                   _pj("PJ03.bin", _zip("a.txt", b"a", ("b.txt", b"b"))), _pj("PJ04.txt", b"testo"))
    inner, alone, several, bare = pivot.attachments()
    assert inner.content == theirs == alone.content and bare.content == b"testo"
    assert zipfile.is_zipfile(io.BytesIO(several.content))


def test_base64_broken_in_lines_and_without_its_end():
    packed = next(one for spaces in range(9)
                  if len(one := _zip("FAC0001.xml", THIS.content + b" " * spaces)) % 3)
    text = base64.b64encode(packed).decode()
    assert text.endswith("=")
    lines = "\n".join(textwrap.wrap(text.rstrip("="), 76))
    assert _numbers(_pivot(_pj("FAC0001.xml", lines, "01"))) == ["F2026-107"]


@pytest.mark.parametrize("broken", ["non è base64", base64.b64encode(b"PK\x03\x04rotto").decode()])
def test_a_broken_attachment_does_not_hide_the_invoice(broken):
    pivot = _pivot(ORIGINAL, _pj("PJ01.pdf", broken))
    assert _numbers(pivot) == ["F2026-107"]
    with pytest.raises(ValidationError, match="non si apre"):
        pivot.attachments()


def test_an_attachment_that_fills_the_memory(monkeypatch):
    monkeypatch.setattr(_chorus_pivot, "_MAX_UNPACKED", 1000)
    with pytest.raises(ValidationError, match="troppo grande"):
        _pivot(_pj("PJ01.txt", _zip("PJ01.txt", b"\0" * 1001))).attachments()


def test_a_document_that_is_not_a_pivot():
    """Vale la lettura di tutti i documenti ricevuti."""
    assert _numbers(PivotDocument("chorus_pro", "141", content=THIS.content)) == ["F2026-107"]
    with pytest.raises(ValidationError, match="fetch_received"):
        PivotDocument("chorus_pro", "141").invoices()
    for other in (None, THIS.content, b"<CPPFacturePivot/>", b'<!DOCTYPE a [<!ENTITY b "c">]><CPPFacturePivot/>'):
        with pytest.raises(ValidationError, match="non porta allegati"):
            PivotDocument("chorus_pro", "141", content=other).attachments()

"""Le regole francesi sul contenuto di una fattura: il tipo, le note, le date, gli allegati, le righe.

Chi la manda e chi la riceve li guarda ``_french_invoice.py``. I fogli sono gli stessi (FNFE-MPE, versione
1.4.0.4, letti il 2026-12-26), e qui ci sono le regole che una fattura scritta con questo pacchetto può non
rispettare. Una UBL e una CII scrivono le stesse cose in posti diversi: li dice :class:`Places`.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from ...formats.cii import RAM, RSM
from ...formats.ubl import CAC, CBC
from .._hub_inbound import on_day

if TYPE_CHECKING:
    from ._french_invoice import FrenchInvoice, FrenchParty

__all__ = ["CII_PLACES", "FRENCH_ADDRESS", "NAMES", "NUMBER", "SIREN", "UBL_PLACES", "VAT_RATES", "Places",
           "coded_notes", "flaws_of", "told"]

NAMES = {"cac": CAC, "cbc": CBC, "rsm": RSM, "ram": RAM,
         "udt": "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100",
         "qdt": "urn:un:unece:uncefact:data:standard:QualifiedDataType:100"}
#: Lo schema degli indirizzi elettronici francesi, che cominciano col SIREN.
FRENCH_ADDRESS = "0225"
#: Come sono fatti il numero di una fattura (BR-FR-01, BR-FR-02) e un SIREN.
NUMBER, SIREN = re.compile(r"[A-Za-z0-9+\-_/]{1,35}"), re.compile(r"\d{9}")
#: Le aliquote IVA ammesse (BR-FR-16).
VAT_RATES = frozenset(Decimal(rate) for rate in (
    "0", "10", "13", "20", "8.5", "19.6", "2.1", "5.5", "7", "20.6", "1.05", "0.9", "1.75", "9.2", "9.6"))

#: I tipi di documento ammessi (BR-FR-04), e fra questi gli acconti, le rettifiche e le note di credito.
_KINDS = frozenset({"380", "389", "393", "501", "386", "500", "384", "471", "472", "473", "261", "262", "381",
                    "396", "502", "503"})
_ADVANCES, _CORRECTIONS = frozenset({"386", "500", "503"}), frozenset({"384", "471", "472", "473"})
_CREDITS = frozenset({"261", "381", "396", "502", "503"})
#: I cadre di una fattura già pagata, di quella che chiude degli acconti, e di quelle a righe raggruppate: con più
#: venditori, o con vendite nei due versi.
_PAID, _AFTER_ADVANCES = frozenset({"B2", "S2", "M2"}), frozenset({"B4", "S4", "M4"})
_MANY_SELLERS, _TWO_WAY = frozenset({"B8", "S8", "M8"}), frozenset({"B9", "S9", "M9"})
#: Le note che ci sono una volta sola (BR-FR-06), e i valori di quella che dice di che operazione si tratta.
_ONCE = ("PMT", "PMD", "AAB", "TXD")
_TREATMENTS = frozenset({"B2B", "B2BINT", "B2C", "B2CINT", "OUTOFSCOPE", "ARCHIVEONLY"})
#: Che cosa può dire la descrizione di un allegato (BR-FR-17).
_ATTACHMENTS = frozenset({
    "RIB", "LISIBLE", "FEUILLE_DE_STYLE", "PJA", "BORDEREAU_SUIVI", "DOCUMENT_ANNEXE", "BON_LIVRAISON",
    "BON_COMMANDE", "BORDEREAU_SUIVI_VALIDATION", "ETAT_ACOMPTE", "FACTURE_PAIEMENT_DIRECT",
    "RECAPITULATIF_COTRAITANCE"})
_ADDRESS, _LONGEST_ADDRESS = re.compile(r"[A-Za-z0-9+\-_.]+"), 125
_QUANTITY = re.compile(r"-?\d{1,19}(\.\d{1,4})?")
_PRICE = re.compile(r"\d{1,19}(\.\d{1,6})?")
#: In una UBL codice e testo di una nota stanno insieme: ``#PMT#…``.
_CODED = re.compile(r"#([A-Z]{3})#([^#]*)")

#: Ciò che una regola vuole, e che cosa si dice se manca.
_Checks = tuple[tuple[object, str], ...]


@dataclass(frozen=True)
class Places:
    """Dove una sintassi scrive ciò che le regole guardano. I percorsi partono dalla radice."""

    note: str
    #: Dentro una nota. Vuoto dove codice e testo stanno insieme.
    note_code: str
    due: tuple[str, ...]
    #: Le fatture che questa corregge: il gruppo che si conta, e ciascuna coi suoi numero e data.
    corrected: str
    named: str
    number: str
    day: str
    tax_currency: str
    tax_in_euro: str
    attached: str
    lines: tuple[str, ...]
    #: Da qui in poi i percorsi partono dalla riga.
    line_named: str
    line_kind: str
    quantity: tuple[str, ...]
    price: str


_EARLIER = "cac:BillingReference/cac:InvoiceDocumentReference"
UBL_PLACES = Places(
    note="cbc:Note", note_code="", due=("cbc:DueDate", "cac:PaymentMeans/cbc:PaymentDueDate"),
    corrected="cac:BillingReference", named=_EARLIER, number="cbc:ID", day="cbc:IssueDate",
    tax_currency="cbc:TaxCurrencyCode", tax_in_euro="cac:TaxTotal/cbc:TaxAmount[@currencyID='EUR']",
    attached="cac:AdditionalDocumentReference/cbc:DocumentDescription",
    lines=("cac:InvoiceLine", "cac:CreditNoteLine"), line_named=_EARLIER,
    line_kind=f"{_EARLIER}/cbc:DocumentStatusCode", quantity=("cbc:InvoicedQuantity", "cbc:CreditedQuantity"),
    price="cac:Price/cbc:PriceAmount")

_TRADE = "rsm:SupplyChainTradeTransaction"
_SETTLED, _REFERENCE = f"{_TRADE}/ram:ApplicableHeaderTradeSettlement", "ram:InvoiceReferencedDocument"
CII_PLACES = Places(
    note="rsm:ExchangedDocument/ram:IncludedNote", note_code="ram:SubjectCode",
    due=(f"{_SETTLED}/ram:SpecifiedTradePaymentTerms/ram:DueDateDateTime/udt:DateTimeString",),
    corrected=f"{_SETTLED}/{_REFERENCE}", named=f"{_SETTLED}/{_REFERENCE}", number="ram:IssuerAssignedID",
    day="ram:FormattedIssueDateTime/qdt:DateTimeString", tax_currency=f"{_SETTLED}/ram:TaxCurrencyCode",
    tax_in_euro=f"{_SETTLED}/ram:SpecifiedTradeSettlementHeaderMonetarySummation/ram:TaxTotalAmount"
                "[@currencyID='EUR']",
    attached=f"{_TRADE}/ram:ApplicableHeaderTradeAgreement/ram:AdditionalReferencedDocument[ram:TypeCode='916']"
             "/ram:Name",
    lines=(f"{_TRADE}/ram:IncludedSupplyChainTradeLineItem",),
    line_named=f"ram:SpecifiedLineTradeSettlement/{_REFERENCE}",
    line_kind="ram:AssociatedDocumentLineDocument/ram:LineStatusReasonCode",
    quantity=("ram:SpecifiedLineTradeDelivery/ram:BilledQuantity",),
    price="ram:SpecifiedLineTradeAgreement/ram:NetPriceProductTradePrice/ram:ChargeAmount")


def told(parent: ET.Element | None, path: str) -> str:
    """Il primo testo di un percorso, o niente."""
    return (parent.findtext(path, "", NAMES) if parent is not None else "").strip()


def coded_notes(root: ET.Element, places: Places) -> list[tuple[str, str]]:
    """Le note che hanno un codice (BT-21), col loro testo."""
    notes = root.findall(places.note, NAMES)
    if places.note_code:
        return [(told(note, places.note_code), told(note, "ram:Content"))
                for note in notes if told(note, places.note_code)]
    return [(code, text.strip()) for code, text in _CODED.findall("#".join(note.text or "" for note in notes))]


def flaws_of(root: ET.Element, places: Places, invoice: FrenchInvoice) -> tuple[str, ...]:
    """Perché una piattaforma francese respinge il contenuto di questa fattura. Vuoto se non si vede niente."""
    checks = (*_kind(invoice), *_notes(root, places, invoice), *_address(invoice.seller, "chi vende"),
              *_address(invoice.buyer, "chi compra"), *_money(root, places, invoice),
              *_corrections(root, places, invoice), *_attachments(root, places), *_lines(root, places, invoice))
    return tuple(why for kept, why in checks if not kept)


# ── le regole ──────────────────────────────────────────────────────────


def _texts(parent: ET.Element, *paths: str) -> list[str]:
    return [text for path in paths for one in parent.findall(path, NAMES) if (text := (one.text or "").strip())]


def _found(root: ET.Element, *paths: str) -> list[ET.Element]:
    return [one for path in paths for one in root.findall(path, NAMES)]


def _kind(invoice: FrenchInvoice) -> _Checks:
    return (
        (invoice.kind in _KINDS, "il tipo di documento (BT-3) non è fra quelli ammessi in Francia, dove la nota di "
                                 "debito (383) non c'è (BR-FR-04)"),
        (invoice.mode not in _AFTER_ADVANCES or invoice.kind not in _ADVANCES,
         "i cadre B4, S4 e M4 chiudono degli acconti, e questa è una fattura d'acconto (BR-FR-CO-08)"))


def _notes(root: ET.Element, places: Places, invoice: FrenchInvoice) -> _Checks:
    coded, to = coded_notes(root, places), invoice.recipient
    codes = [code for code, _text in coded]
    treatment = next((text for code, text in coded if code == "BAR"), "")
    domestic = treatment == "B2B"
    return (
        (all(codes.count(code) < 2 for code in _ONCE), "una delle note PMT, PMD, AAB e TXD c'è due volte (BR-FR-06)"),
        (not treatment or treatment in _TREATMENTS,
         "la nota BAR non dice B2B, B2BINT, B2C, B2CINT, OUTOFSCOPE o ARCHIVEONLY (BR-FR-20)"),
        (not domestic or SIREN.fullmatch(invoice.buyer.registered),
         "con la nota BAR «B2B» ci vuole il SIREN di chi compra, con lo schema 0002 (BR-FR-11)"),
        (not domestic or (to.scheme == FRENCH_ADDRESS and to.address.startswith(to.registered)),
         f"con la nota BAR «B2B» l'indirizzo elettronico di chi riceve ha lo schema {FRENCH_ADDRESS} e comincia col "
         "suo SIREN (BR-FR-21, BR-FR-22)"))


def _address(party: FrenchParty, who: str) -> _Checks:
    return (
        (party.scheme != FRENCH_ADDRESS or not party.address or _ADDRESS.fullmatch(party.address),
         f"l'indirizzo elettronico di {who} ha altri segni oltre a lettere, cifre e «+-_.» (BR-FR-23)"),
        (len(party.address) <= _LONGEST_ADDRESS,
         f"l'indirizzo elettronico di {who} ha più di {_LONGEST_ADDRESS} caratteri (BR-FR-25)"))


def _money(root: ET.Element, places: Places, invoice: FrenchInvoice) -> _Checks:
    due = [day for text in _texts(root, *places.due) if (day := on_day(text))]
    issued, paid = invoice.issued_on, invoice.mode in _PAID
    in_euro = "EUR" in _texts(root, places.tax_currency) and _texts(root, places.tax_in_euro)
    return (
        (paid or invoice.kind in _ADVANCES or issued is None or all(day >= issued for day in due),
         "la scadenza viene prima della data della fattura (BR-FR-CO-07)"),
        (not paid or (due and not invoice.payable),
         "i cadre B2, S2 e M2 sono di una fattura già pagata: niente resta da pagare, e la scadenza è il giorno del "
         "pagamento (BR-FR-CO-09)"),
        (invoice.currency in ("", "EUR") or in_euro,
         "la valuta non è l'euro, e mancano la valuta dell'IVA e il suo totale in euro (BR-FR-CO-12)"),
        (set(invoice.totals) <= VAT_RATES, "un'aliquota IVA non è fra quelle ammesse in Francia (BR-FR-16)"))


def _earlier(parent: ET.Element, path: str, places: Places) -> list[tuple[str, str]]:
    """Il numero e la data delle fatture nominate qui."""
    return [(told(one, places.number), told(one, places.day)) for one in parent.findall(path, NAMES)]


def _corrections(root: ET.Element, places: Places, invoice: FrenchInvoice) -> _Checks:
    """La fattura corretta sta in testa o su ogni riga. Ne fa a meno una riga che raggruppa le altre, o che informa
    e basta: una UBL lo dice con un riferimento alla fattura in cui la riga sta."""
    itself = invoice.number if places is UBL_PLACES else None
    above = _earlier(root, places.named, places)
    below = [(told(line, places.line_kind), _earlier(line, places.line_named, places))
             for line in _found(root, *places.lines)]
    numbers = [number for number, _day in (*above, *(one for _kind, found in below for one in found)) if number]
    dated = any(map(all, above)) or all(
        any(number and day and number != itself for number, day in found)
        for kind, found in below if kind == "DETAIL" or not (kind or itself in dict(found)))
    return (
        (invoice.kind not in _CORRECTIONS or len(_found(root, places.corrected)) == 1,
         "una rettifica nomina la fattura che corregge, e una sola (BR-FR-CO-04)"),
        (invoice.kind not in _CREDITS or dated,
         "una nota di credito nomina la fattura che corregge, con numero e data (BR-FR-CO-05)"),
        (all(map(NUMBER.fullmatch, numbers)),
         "il numero di una fattura collegata ha più di 35 caratteri, o altri oltre a lettere, cifre e «+-_/» "
         "(BR-FR-01, BR-FR-02)"))


def _attachments(root: ET.Element, places: Places) -> _Checks:
    described = _texts(root, places.attached)
    return (
        (_ATTACHMENTS.issuperset(described), "la descrizione di un allegato è una parola di un elenco chiuso, come "
                                             "RIB, LISIBLE o DOCUMENT_ANNEXE (BR-FR-17)"),
        (described.count("LISIBLE") < 2, "gli allegati «LISIBLE» sono più di uno (BR-FR-18)"))


def _lines(root: ET.Element, places: Places, invoice: FrenchInvoice) -> _Checks:
    lines = _found(root, *places.lines)
    prices = [text for line in lines for text in _texts(line, places.price)]
    if invoice.mode in _TWO_WAY:
        prices = [text.removeprefix("-") for text in prices]
    return (
        (all(_QUANTITY.fullmatch(text) for line in lines for text in _texts(line, *places.quantity)),
         "una quantità ha più di quattro decimali (BR-FR-DEC-02)"),
        (all(map(_PRICE.fullmatch, prices)), "un prezzo è negativo, o ha più di sei decimali (BR-FR-DEC-03)"),
        (invoice.mode not in _MANY_SELLERS | _TWO_WAY or any(told(line, places.line_kind) == "GROUP" for line in lines),
         "i cadre che finiscono in 8 e in 9 vogliono le righe raggruppate per venditore (BR-FR-MV-02, BR-FR-BD-02)"))

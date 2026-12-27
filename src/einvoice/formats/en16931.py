"""What UBL and CII write the same way: the EN 16931 VAT breakdown (BG-23), the
codes of an article (BT-155 to BT-158), the discounts of a line (BG-27, BG-28), its
unit of measure (BT-130) and its attributes (BG-32).

Both syntaxes carry one semantic model, and an Italian invoice reaches it through
one table: the Agenzia delle Entrate's mapping of each ``Natura`` onto an EN
16931 VAT category (BT-118), a VATEX exemption reason code (BT-121) and an
exemption reason text (BT-120) that starts with the ``Natura`` itself («Regole
tecniche relative alla gestione delle fatture europee» v2.7 del 20 novembre
2026, Appendice 5.1 and Appendice 4.2, campo 32.2.3.4: «BT-120 (Prima parte) =
2.2.2.2 BT-120 (Seconda parte) = 2.2.2.8»; read on 8 December 2026). The
category and the code live on :class:`~einvoice.enums.VatNature`; this module
builds the breakdown out of them.

**One breakdown per category.** EN 16931 wants exactly one breakdown for each
exempt category (BR-E-01, BR-G-01, BR-IC-01, BR-AE-01, BR-Z-01), with the
taxable amount of *every* line of that category (BR-E-08 and siblings). The
riepiloghi of a FatturaPA are per nature instead, and since several natures
share a category (N2.1, N2.2, N4 and N5 are all "E") the zero-rate riepiloghi
of one category become one breakdown here. Its text names every nature, in
order («N2.2 …; N4 …»), and the VATEX code is written only when the natures
agree on it: N3.2 and N7 are both "K" with two different codes, and a code
that is right for one of them is wrong for the other.

**"Z" carries no reason** (BR-Z-10): N1, the only nature in it, travels on the
line as the item attribute «Natura» (BG-32), as the AgID mapping reads it back
(campo 2.2.1.14), and so does every other nature: the category alone cannot
tell N2.2 from N4.

**The codes of an article.** FatturaPA repeats ``CodiceArticolo`` with a free
``CodiceTipo``; EN 16931 has one field per role instead, and
:func:`item_codes` puts each code in its own:

==========================  ======================================================
Code                        EN 16931
==========================  ======================================================
the main one                BT-155, the seller's identifier, whatever its type
``CLIENTE``                 BT-156, the buyer's identifier
``EAN``, ``GTIN``, ``UPC``  BT-157, the standard identifier, scheme 0160 (ICD:
                            GTIN), when the check digit is right
``OE``                      BT-158 with list ``BZ``, «original equipment number»
``PRODUTTORE``              BT-158 with list ``MF``, «manufacturer's article
                            number»
``CPV``                     BT-158 with list ``STI``
a code of UNTDID 7143       BT-158 with that list
anything else               BG-32, an item attribute with the type as its name
==========================  ======================================================

BT-156 and BT-157 exist once: a second code of the same kind goes to BT-158 (GTIN:
list ``SRV``; the buyer's: ``IN``; the seller's: ``SA``). The Agenzia's rules read
BT-155, BT-157 and BT-158 back into ``CodiceArticolo`` (Regole tecniche v2.7,
Appendice 4.1), so a code in its field arrives in Italy as a code. Code lists:
UNTDID 7143 and ISO 6523 ICD as published with Peppol BIS Billing 3.0, May 2026
release, read on 25 December 2026.

**The discounts of a line.** A discount or a surcharge has to say why, with a
text or with a code (BR-42 and BR-44 on a line, BR-33 and BR-38 on the document):
one without a reason gets the code that says no more than what it is, ``95``
«discount» (UNTDID 5189) or ``ZZZ`` «mutually defined» (UNTDID 7161). A percentage
goes with the amount it was taken on, always the two together (Peppol R041 and
R042), and the amounts have to agree within two cents (R040).

**The unit of measure.** BT-130 is a code (BR-CL-23) and the model holds what the
document says, «PZ»: :mod:`einvoice.units` translates. A unit that no list has goes
out as ``ZZ``, «mutually defined», with its words in an item attribute, and comes
back from there.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal

from ..enums import VatNature
from ..models import ArticleCode, Invoice, LineItem
from ..money import q2
from ..units import UNIT_ATTRIBUTE, UNKNOWN_UNIT, unit_code
from .fatturapa import legal_reference_on

__all__ = ["NATURE_ATTRIBUTE", "Breakdown", "tax_category", "vat_breakdown",
           "CODICE_FISCALE_SCHEME", "GTIN_SCHEME", "ItemCodes", "item_codes", "article_codes_from", "is_gtin",
           "LineAllowance", "line_allowances", "allowance_reason_code",
           "line_unit", "item_attributes"]

#: BT-160 of the item attribute that carries a line's ``Natura`` (BT-161 is the
#: code), as the AgID mapping reads it (Appendice 4.1, campo 2.2.1.14).
NATURE_ATTRIBUTE = "Natura"

#: ISO 6523 ICD of the Italian codice fiscale, of persons and of companies: the
#: scheme of a buyer's one in CII (BT-46-1).
CODICE_FISCALE_SCHEME = "0210"


def tax_category(rate: Decimal, nature: VatNature | None) -> str:
    """EN 16931 VAT category (UNCL 5305): "S" for a positive rate, "Z" for a
    zero rate without a nature, otherwise the nature's (AgID Appendice 5.1)."""
    if rate > 0:
        return "S"
    if nature is None:
        return "Z"
    return nature.en16931_category


@dataclass
class Breakdown:
    """One VAT breakdown (BG-23) as both syntaxes write it."""

    category: str
    rate: Decimal
    taxable: Decimal = Decimal("0")
    tax: Decimal = Decimal("0")
    #: ``(nature, legal reference)`` of each riepilogo folded into this one.
    parts: list[tuple[VatNature, str | None]] = field(default_factory=list)

    @property
    def reason(self) -> str | None:
        """BT-120: «Natura riferimento» per nature, joined by «; ». None for
        "S" and "Z", which admit no exemption reason (BR-S-10, BR-Z-10)."""
        if self.category in ("S", "Z") or not self.parts:
            return None
        return "; ".join(f"{nature.value} {text}" if text else nature.value
                         for nature, text in self.parts)

    @property
    def code(self) -> str | None:
        """BT-121, when every nature in the breakdown has the same VATEX code."""
        if self.category in ("S", "Z"):
            return None
        codes = {nature.vatex_code for nature, _text in self.parts}
        return codes.pop() if len(codes) == 1 else None


def vat_breakdown(invoice: Invoice, *, zero_rated_mark: bool = False) -> list[Breakdown]:
    """The breakdowns of ``invoice``, in the order of its VAT summary.

    ``zero_rated_mark``: the document carries a zero-amount charge in "Z" (the
    bollo mark of :func:`einvoice.stamp_duty.en16931_stamp_duty_mark`), so a
    "Z" breakdown must exist (BR-Z-01): one of zero is added if no line is "Z".
    """
    out: list[Breakdown] = []
    for vs in invoice.vat_summary():
        category = tax_category(vs.vat_rate, vs.nature)
        target = None
        if vs.vat_rate == 0:
            # Rates above zero never meet here: a positive rate is "S", one
            # breakdown per rate, and its tax is computed per riepilogo.
            target = next((b for b in out if b.rate == 0 and b.category == category), None)
        if target is None:
            target = Breakdown(category, vs.vat_rate)
            out.append(target)
        target.taxable = q2(target.taxable + vs.taxable)
        target.tax = q2(target.tax + vs.tax)
        if vs.nature is not None:
            target.parts.append(
                (vs.nature, legal_reference_on(vs.exemption_reason, vs.nature, invoice.date)))
    if zero_rated_mark and not any(b.category == "Z" for b in out):
        out.append(Breakdown("Z", Decimal("0")))
    return out


# ── the codes of an article (BT-155 … BT-158) ─────────────────────────────

#: ISO 6523 ICD of a GTIN (BT-157-1).
GTIN_SCHEME = "0160"

#: UNTDID 7143, the lists BT-158-1 may name (BR-CL-13). In full, because a code
#: read from a received invoice keeps the list it came with, and goes back into
#: the same field when the document is written again.
_UNTDID_7143_CODES = """
AA AB AC AD AE AF AG AH AI AJ AK AL AM AN AO AP AQ AR AS AT AU AV AW AX AY AZ BA BB BC BD BE BF BG
BH BI BJ BK BL BM BN BO BP BQ BR BS BT BU BV BW BX BY BZ CC CG CL CR CV DR DW EC EF EMD EN FS GB GMN
GN GS HS IB IN IS IT IZ MA MF MN MP NB ON PD PL PO PPI PV QS RC RN RU RY SA SG SK SN SRS SRT SRU SRV
SRW SRX SRY SRZ SS SSA SSB SSC SSD SSE SSF SSG SSH SSI SSJ SSK SSL SSM SSN SSO SSP SSQ SSR SSS SST
SSU SSV SSW SSX SSY SSZ ST STA STB STC STD STE STF STG STH STI STJ STK STL STM STN STO STP STQ STR
STS STT STU STV STW STX STY STZ SUA SUB SUC SUD SUE SUF SUG SUH SUI SUJ SUK SUL SUM TG TSN TSO TSP
TSQ TSR TSS TST TSU UA UP VN VP VS VX ZZZ
"""
UNTDID_7143 = frozenset(_UNTDID_7143_CODES.split())

_GTIN_KINDS = frozenset({"EAN", "EAN8", "EAN13", "GTIN", "GTIN8", "GTIN12", "GTIN13", "GTIN14",
                         "UPC", "UPCA", "BARCODE"})
_SELLER_KINDS = frozenset({"INTERNO", "SKU", "FORNITORE", "VENDITORE", "CEDENTE",
                           "IDENTIFICATIVODELPRODOTTO"})
_BUYER_KINDS = frozenset({"CLIENTE", "ACQUIRENTE", "COMMITTENTE", "CESSIONARIO", "BUYER"})
#: Type of a code → its list in BT-158.
_LIST_OF_KIND = {
    "OE": "BZ", "OEM": "BZ", "OEN": "BZ", "ORIGINALE": "BZ",
    "PRODUTTORE": "MF", "COSTRUTTORE": "MF", "MANUFACTURER": "MF", "MPN": "MF",
    "CPV": "STI",
    **dict.fromkeys(_GTIN_KINDS, "SRV"),
    **dict.fromkeys(_SELLER_KINDS, "SA"),
    **dict.fromkeys(_BUYER_KINDS, "IN"),
}
#: The way back: list in BT-158 → type of the code.
_KIND_OF_LIST = {"BZ": "OE", "MF": "PRODUTTORE", "STI": "CPV", "SA": "INTERNO",
                 "IN": "CLIENTE", "BP": "CLIENTE"}


def is_gtin(value: str) -> bool:
    """Whether ``value`` is a GTIN: 8, 12, 13 or 14 digits with a right check digit."""
    if not (value.isascii() and value.isdigit() and len(value) in (8, 12, 13, 14)):
        return False
    digits = [int(ch) for ch in value]
    # Weights 3 and 1 alternate from the digit beside the check digit leftwards.
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(digits[:-1])))
    return (10 - total % 10) % 10 == digits[-1]


def _gtin_kind(value: str) -> str:
    return {8: "EAN", 13: "EAN", 12: "UPC"}.get(len(value), "GTIN")


@dataclass
class ItemCodes:
    """The codes of one line, each in the EN 16931 field that is its own."""

    #: BT-155 «Item Seller's identifier».
    seller: str | None = None
    #: BT-156 «Item Buyer's identifier».
    buyer: str | None = None
    #: BT-157 «Item standard identifier»: ``(scheme, value)``.
    standard: tuple[str, str] | None = None
    #: BT-158 «Item classification identifier»: ``(list, value)``, any number.
    classifications: list[tuple[str, str]] = field(default_factory=list)
    #: BG-32: codes of a type no list knows, as ``(name, value)``.
    attributes: list[tuple[str, str]] = field(default_factory=list)

    @property
    def gtin(self) -> str | None:
        """The standard identifier when it is a GTIN."""
        if self.standard is None or self.standard[0] != GTIN_SCHEME:
            return None
        return self.standard[1]


def item_codes(line: LineItem) -> ItemCodes:
    """Where each code of ``line`` goes: see the table at the top of the module."""
    out = ItemCodes()
    codes = line.all_article_codes()
    if (line.article_code or "").strip():
        out.seller = codes.pop(0).value
    for code in codes:
        kind = "".join(ch for ch in code.kind.upper() if ch.isalnum())
        gtin = kind in _GTIN_KINDS and is_gtin(code.value)
        if kind in _SELLER_KINDS and out.seller is None:
            out.seller = code.value
        elif kind in _BUYER_KINDS and out.buyer is None:
            out.buyer = code.value
        elif gtin and out.standard is None:
            out.standard = (GTIN_SCHEME, code.value)
        elif len(kind) == 4 and kind.isascii() and kind.isdigit() and out.standard is None:
            # A type that is itself an ICD number: a standard identifier read
            # from a received document, with a scheme that is not the GTIN's.
            out.standard = (kind, code.value)
        elif kind in _GTIN_KINDS and not gtin:
            # Declared an EAN, and it is not one: a receiver looking it up in a
            # catalogue finds nothing, or finds something else.
            out.attributes.append((code.kind, code.value))
        elif kind in _LIST_OF_KIND:
            out.classifications.append((_LIST_OF_KIND[kind], code.value))
        elif kind in UNTDID_7143:
            out.classifications.append((kind, code.value))
        else:
            out.attributes.append((code.kind, code.value))
    return out


def article_codes_from(*, buyer: str | None = None,
                       standard: tuple[str | None, str | None] = (None, None),
                       classifications: Iterable[tuple[str | None, str | None]] = (),
                       ) -> list[ArticleCode]:
    """The codes a received line has beside the seller's: :func:`item_codes` backwards.

    A GTIN comes back as ``EAN``, ``UPC`` or ``GTIN`` by its length; a scheme or a
    list the package has no name for is itself the type of the code, so writing
    the document again puts the code back where it was.
    """
    out: list[ArticleCode] = []
    scheme, value = standard
    if value and value.strip():
        value = value.strip()
        gtin = scheme == GTIN_SCHEME or (not scheme and is_gtin(value))
        out.append(ArticleCode(_gtin_kind(value) if gtin else scheme or "GTIN", value))
    # BT-156 before the lists: a line with two buyer codes writes the second in a
    # list ("IN"), and read after it the two would swap places at every rewrite.
    if buyer and buyer.strip():
        out.append(ArticleCode("CLIENTE", buyer))
    for listed, code in classifications:
        if not (code and code.strip()):
            continue
        listed = (listed or "").strip().upper()
        kind = _gtin_kind(code.strip()) if listed == "SRV" else _KIND_OF_LIST.get(listed, listed)
        out.append(ArticleCode(kind or "ZZZ", code))
    return out


def line_unit(line: LineItem, issuer_country: str | None) -> tuple[str, str | None]:
    """BT-130 of ``line``, and its unit in words when they are not the code itself.

    The code is for the receiver's software. The words («PZ» beside ``H87``) are what
    the line says on the document, and what reading the file gives back.
    """
    words = (line.unit_of_measure or "").strip()
    code = unit_code(words, issuer_country) or UNKNOWN_UNIT
    return code, words if words and words != code else None


def item_attributes(line: LineItem, codes: ItemCodes,
                    unit_words: str | None = None) -> list[tuple[str, str]]:
    """The attributes of a line (BG-32), as ``(name, value)``, in the order they go out.

    First its ``Natura`` (AgID mapping, campo 2.2.1.14: the category alone cannot
    tell N2.2 from N4), then its unit in words (:func:`line_unit`), the article codes
    of a type no list knows, and FatturaPA's ``AltriDatiGestionali``, one attribute
    per reference.
    """
    out: list[tuple[str, str]] = []
    if line.vat_rate == 0 and line.nature is not None:
        out.append((NATURE_ATTRIBUTE, line.nature.value))
    if unit_words:
        out.append((UNIT_ATTRIBUTE, unit_words))
    out += codes.attributes
    out += [pair for data in line.management_data for pair in data.as_attributes()]
    return out


def billed(line: LineItem) -> tuple[Decimal, Decimal]:
    """Quantità (BT-129) e prezzo netto (BT-146) di una riga.

    Il prezzo non può essere negativo (BR-27). In uno storno il segno passa alla quantità, e l'importo
    della riga resta lo stesso.
    """
    if line.unit_price < 0:
        return -line.quantity, -line.unit_price
    return line.quantity, line.unit_price


def allowance_reason_code(is_charge: bool, reason: str | None) -> str | None:
    """The code of a discount (or surcharge) that has no reason in words.

    With neither, a receiver refuses the document: BR-33, BR-38, BR-42, BR-44.
    """
    if reason and reason.strip():
        return None
    return "ZZZ" if is_charge else "95"


@dataclass(frozen=True)
class LineAllowance:
    """One discount or surcharge of a line (BG-27, BG-28), ready to be written."""

    is_charge: bool
    amount: Decimal
    reason: str | None
    reason_code: str | None
    #: BT-138 and BT-137: the percentage and what it is taken on. Both or neither.
    percent: str | None = None
    base: Decimal | None = None


def line_allowances(line: LineItem) -> list[LineAllowance]:
    """The discounts of ``line`` in order, each on what the ones before it left."""
    out: list[LineAllowance] = []
    base = line.unit_price * line.quantity
    for discount, percent in zip(line.discounts, line.discount_percentages(), strict=True):
        out.append(LineAllowance(
            discount.is_charge, discount.amount, discount.reason,
            allowance_reason_code(discount.is_charge, discount.reason),
            percent=None if percent is None else f"{percent.normalize():f}",
            base=None if percent is None else q2(base)))
        base += discount.signed
    return out

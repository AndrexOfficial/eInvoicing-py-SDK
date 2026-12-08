"""What UBL and CII write the same way: the EN 16931 VAT breakdown (BG-23).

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
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from ..enums import VatNature
from ..models import Invoice
from ..money import q2
from .fatturapa import legal_reference_on

__all__ = ["NATURE_ATTRIBUTE", "Breakdown", "tax_category", "vat_breakdown"]

#: BT-160 of the item attribute that carries a line's ``Natura`` (BT-161 is the
#: code), as the AgID mapping reads it (Appendice 4.1, campo 2.2.1.14).
NATURE_ATTRIBUTE = "Natura"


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

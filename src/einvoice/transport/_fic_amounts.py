"""Le righe e i contributi, nella forma che in Fatture in Cloud dà gli stessi centesimi.

Fatture in Cloud ricalcola tutto da sé e non dice come arrotonda. Dove il suo conto può dare un centesimo
diverso si manda un'altra forma, che non lascia niente da arrotondare:

* uno **sconto di riga** è una percentuale (``discount``) quando ogni modo di arrotondare dà il nostro
  importo. Altrimenti, come una maggiorazione o uno sconto di documento, è una riga a sé con il suo segno:
  è la strada che indica la loro guida agli sconti in valore;
* i **prezzi con più di due decimali** li arrotondano loro prima di fare i conti. Quando il totale non
  torna si mandano prezzi con due decimali, e una riga «Arrotondamento» porta la differenza;
* l'**arrotondamento del documento** non ha un campo, ed è una riga esclusa dall'IVA: la stessa che la loro
  guida dice di aggiungere a mano;
* **ritenute e casse** partono con l'imponibile in euro, non con la sua percentuale.

Fonti, lette il 2026-12-27: ``models/schemas/IssuedDocument.yaml`` e ``IssuedDocumentItemsListItem.yaml`` in
https://github.com/fattureincloud/openapi-fattureincloud; gli arrotondamenti in
https://developers.fattureincloud.it/docs/guides/invoice-totals/; gli sconti in
https://help-center.fattureincloud.it/help/articolo/196, le righe di arrotondamento in 306 e 372, le casse e
le ritenute in 218, 394, 457, 458, 609 e 610.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_DOWN, ROUND_HALF_UP, Decimal
from math import prod
from typing import Any

from ..enums import VatNature, WithholdingType
from ..models import AllowanceCharge, Invoice, LineItem, SocialSecurityFund, WithholdingTax
from ..money import D, q2
from ..payments import _split_cents, amount_due
from ._fic_attributes import Attributes

__all__ = ["Row", "amount_text", "fund_fields", "item_rows", "largest_rounding", "payment_amounts", "percent_text",
           "rounding_line", "swaps_cents", "withholding_fields"]

_ZERO, _ONE, _HUNDRED, _CENT = Decimal("0"), Decimal("1"), Decimal("100"), Decimal("0.01")
#: Con quanti decimali Fatture in Cloud può arrotondare un prezzo scontato, prima della quantità.
_STEPS = tuple(_ONE.scaleb(-places) for places in range(2, 6))
#: Quanto del nome di una riga entra in quello del suo sconto.
_NAME_MAX = 60
#: Le quote dell'imponibile su cui si calcola una ritenuta: tutto, metà o un quinto (agenti e mediatori).
_SHARES = (_ONE, Decimal("0.5"), Decimal("0.2"))
#: Rivalsa INPS: ha un campo suo.
_RIVALSA = "TC22"
_INCOME_TAX = (WithholdingType.NATURAL_PERSON, WithholdingType.LEGAL_PERSON)
#: Un'aliquota, o una natura: ogni riga del riepilogo IVA.
_Bucket = tuple[str, VatNature | None]


def percent_text(value: Decimal) -> str:
    """``22.00`` → ``22%``, ``33.33`` → ``33,33%``."""
    return f"{format(value.normalize() + 0, 'f').replace('.', ',')}%"


def amount_text(value: Decimal) -> str:
    """``1234.5`` → ``1234,50``."""
    return f"{q2(value):.2f}".replace(".", ",")


@dataclass(frozen=True)
class Row:
    """Una riga di ``items_list``: quella della fattura, uno sconto o un arrotondamento."""

    line: LineItem
    #: Lo sconto in percentuale, quando dà per certo l'importo della riga.
    discount: Decimal | None = None
    #: Il contenuto di ``ei_raw.DettaglioLinee``.
    attributes: Mapping[str, Any] = field(default_factory=dict)
    #: Porta solo la differenza lasciata dagli arrotondamenti delle altre.
    rounding: bool = False
    #: L'arrotondamento del documento: sta nel totale, non fra gli imponibili e nemmeno fra i ricavi.
    not_taxable: bool = False

    @property
    def total(self) -> Decimal:
        """Quanto vale per Fatture in Cloud."""
        return self.line.total if self.discount is not None else q2(self.line.unit_price * self.line.quantity)


def item_rows(invoice: Invoice, attributes: Attributes, *, plain: bool = False) -> list[Row]:
    """Le righe da mandare. La somma, aliquota per aliquota, è l'imponibile della fattura.

    Prima quelle della fattura, con lo stesso numero, poi gli sconti di documento, poi quelli di riga che
    non sono una percentuale, e in fondo gli arrotondamenti. ``plain`` è la forma senza niente da arrotondare:
    prezzi con due decimali e nessuna percentuale.
    """
    rows: list[Row] = []
    reductions: list[Row] = []
    for index, line in enumerate(invoice.lines):
        percent = None if plain else _certain_percentage(line)
        sent = replace(line, unit_price=q2(line.unit_price)) if plain else line
        rows.append(Row(sent, percent, attributes.of_line(index)))
        if percent is None:
            reductions += _reductions(line)
    rows += [_allowance(invoice, ac, attributes.of_allowance(n)) for n, ac in enumerate(invoice.allowances_charges)]
    rows += reductions
    rows += _roundings(invoice, rows)
    whole = rounding_line(invoice)
    return rows if whole is None else [*rows, Row(whole, not_taxable=True)]


def rounding_line(invoice: Invoice) -> LineItem | None:
    """L'arrotondamento del documento come riga; ``None`` se non c'è."""
    if not invoice.rounding:
        return None
    return LineItem("Arrotondamento", _ONE, q2(invoice.rounding), _ZERO, nature=VatNature.EXCLUDED)


def largest_rounding(rows: Iterable[Row]) -> Decimal:
    """La riga di arrotondamento più grande, in valore assoluto; zero se non ce n'è."""
    return max((abs(row.total) for row in rows if row.rounding), default=_ZERO)


def swaps_cents(invoice: Invoice, rows: Iterable[Row]) -> bool:
    """Se, arrotondati i prezzi a due decimali, il totale resta e gli imponibili no: due aliquote si scambiano
    un centesimo. Fatture in Cloud accetterebbe il documento, e la fattura sarebbe un'altra."""
    sent = [replace(row, line=replace(row.line, unit_price=q2(row.line.unit_price))) for row in rows
            if not row.not_taxable]
    left = _left_over(invoice, sent)
    if not any(left.values()):
        return False
    split = invoice.resolved_exigibility() == "S"
    moved = sum((s.taxable + (_ZERO if split else s.tax) for s in invoice.vat_summary()), _ZERO)
    for s in invoice.vat_summary():
        taxable = s.taxable - left[_bucket(s.vat_rate, s.nature)]
        moved -= taxable + (_ZERO if split else q2(taxable * s.vat_rate / _HUNDRED))
    return not moved


# ── pagamenti ───────────────────────────────────────────────────────────────


def payment_amounts(invoice: Invoice) -> list[Decimal]:
    """Quanto si paga a ogni scadenza.

    Con la scissione dei pagamenti il cliente non paga l'IVA al fornitore, ma la FatturaPA spesso scrive le
    rate con l'IVA: allora ognuna perde la sua parte, perché Fatture in Cloud vuole la somma di ciò che è
    dovuto.
    """
    due = amount_due(invoice)
    amounts = [due if p.amount is None else D(p.amount) for p in invoice.payments]
    if due != invoice.total_payable() == sum(amounts, _ZERO) and all(amount * due > 0 for amount in amounts):
        return _split_cents(due, [abs(amount) for amount in amounts])
    return amounts


# ── sconti e maggiorazioni ──────────────────────────────────────────────────


def _certain_percentage(line: LineItem) -> Decimal | None:
    """Gli sconti della riga come una percentuale sola: «40+5» è il 43%.

    ``None`` quando sono importi, quando c'è una maggiorazione, o quando il risultato dipende da come
    Fatture in Cloud arrotonda.
    """
    percents = [None if discount.is_charge else percent
                for discount, percent in zip(line.discounts, line.discount_percentages(), strict=True)]
    known = [percent for percent in percents if percent is not None]
    if not known or len(known) < len(percents):
        return None
    percent = _HUNDRED * (_ONE - prod((_ONE - p / _HUNDRED for p in known), start=_ONE))
    if not _ZERO < percent <= _HUNDRED or percent != q2(percent) or line.unit_price != q2(line.unit_price):
        return None
    return percent if _agreed(line, percent) else None


def _agreed(line: LineItem, percent: Decimal) -> bool:
    """Se la riga viene uguale in qualunque punto si arrotondi (il prezzo scontato, il lordo o lo sconto) e
    da qualunque parte vada mezzo centesimo."""
    gross, off = line.unit_price * line.quantity, percent / _HUNDRED
    for mode in (ROUND_HALF_UP, ROUND_HALF_DOWN):
        def cents(value: Decimal, step: Decimal = _CENT, mode: str = mode) -> Decimal:
            return value.quantize(step, mode)

        ways = [cents(gross * (_ONE - off)), cents(cents(gross) * (_ONE - off)), cents(gross) - cents(gross * off),
                *(cents(cents(line.unit_price * (_ONE - off), step) * line.quantity) for step in _STEPS)]
        if any(way != line.total for way in ways):
            return False
    return True


def _reductions(line: LineItem) -> list[Row]:
    """Gli sconti e le maggiorazioni della riga, ognuno come riga a sé."""
    rows = []
    for discount, percent in zip(line.discounts, line.discount_percentages(), strict=True):
        what = "Maggiorazione" if discount.is_charge else "Sconto"
        rate = f" {percent_text(percent)}" if percent else ""
        reason = " ".join((discount.reason or "").split())
        rows.append(_extra(line, f"{what}{rate} su {_short(line.description)}{f' ({reason})' if reason else ''}",
                           discount.signed, _kind(discount)))
    return [row for row in rows if row.total]


def _allowance(invoice: Invoice, ac: AllowanceCharge, attributes: Mapping[str, Any]) -> Row:
    """Uno sconto o una maggiorazione di documento, all'aliquota che gli dà il totale."""
    rate, nature = invoice.allowance_bucket(ac)
    like = next((line for line in invoice.lines if (line.vat_rate, line.nature) == (rate, nature)),
                LineItem("", _ONE, _ZERO, rate, nature=nature))
    name = ac.reason or ("Maggiorazione" if ac.is_charge else "Sconto")
    return _extra(like, name, ac.signed, {**_kind(ac), **attributes})


def _kind(ac: AllowanceCharge) -> dict[str, str]:
    """``TipoCessionePrestazione``: sconto o spesa accessoria. Niente per uno sconto col segno di un
    aumento, come quello di un reso."""
    if (ac.signed > 0) != ac.is_charge:
        return {}
    return {"TipoCessionePrestazione": "AC" if ac.is_charge else "SC"}


def _extra(like: LineItem, name: str, amount: Decimal, attributes: Mapping[str, Any]) -> Row:
    """Una riga in più, con l'IVA di ``like``."""
    return Row(LineItem(name, _ONE, q2(amount), like.vat_rate, nature=like.nature,
                        exemption_reason=like.exemption_reason), attributes=attributes)


def _short(text: str) -> str:
    text = " ".join(text.split())
    if len(text) <= _NAME_MAX:
        return text
    return f"{text[:_NAME_MAX].rsplit(' ', 1)[0].rstrip(' ,;:.-')}..."


# ── arrotondamenti ──────────────────────────────────────────────────────────


def _roundings(invoice: Invoice, rows: list[Row]) -> list[Row]:
    """Le righe che portano la differenza, una per ogni aliquota in cui c'è."""
    left = _left_over(invoice, rows)
    first: dict[_Bucket, LineItem] = {}
    for row in rows:
        first.setdefault(_bucket(row.line.vat_rate, row.line.nature), row.line)
    return [replace(_extra(line, "Arrotondamento", left[bucket], {}), rounding=True)
            for bucket, line in first.items() if left[bucket]]


def _left_over(invoice: Invoice, rows: Iterable[Row]) -> dict[_Bucket, Decimal]:
    """Per ogni aliquota, l'imponibile della fattura meno le casse e la somma delle righe."""
    left = {_bucket(s.vat_rate, s.nature): s.taxable for s in invoice.vat_summary()}
    for fund in invoice.funds:
        left[_bucket(fund.vat_rate, fund.nature)] -= fund.amount
    for row in rows:
        left[_bucket(row.line.vat_rate, row.line.nature)] -= row.total
    return {bucket: q2(value) for bucket, value in left.items()}


def _bucket(rate: Decimal, nature: VatNature | None) -> _Bucket:
    return f"{rate:.2f}", nature


# ── casse e ritenute ────────────────────────────────────────────────────────


def fund_fields(invoice: Invoice) -> dict[str, Any] | None:
    """La rivalsa INPS e le casse; ``None`` se sono più di quante l'API ne riceve, o se l'importo di una
    non è la sua percentuale dell'imponibile."""
    pension = [fund for fund in invoice.funds if fund.kind == _RIVALSA]
    others = [fund for fund in invoice.funds if fund.kind != _RIVALSA]
    if len(pension) > 1 or len(others) > 2:
        return None
    out: dict[str, Any] = {}
    for prefix, fund in [*(("rivalsa", fund) for fund in pension), *zip(("cassa", "cassa2"), others, strict=False)]:
        taxable = _fund_base(invoice, fund)
        if taxable is None:
            return None
        out |= {prefix: fund.rate, f"amount_{prefix}_taxable": taxable}
        if fund.kind != _RIVALSA:
            out[f"ei_{prefix}_type"] = fund.kind
    return out


def _fund_base(invoice: Invoice, fund: SocialSecurityFund) -> Decimal | None:
    """L'imponibile della cassa: quello scritto, oppure le righe, oppure quello che dà l'importo."""
    if fund.taxable is not None:
        return fund.taxable if _gives(fund.taxable, fund.rate, fund.amount) else None
    return _base(fund.rate, fund.amount, (_goods(invoice),))


def withholding_fields(invoice: Invoice) -> dict[str, Any] | None:
    """La ritenuta d'acconto e l'altra ritenuta; ``None`` se sono di più, o se c'è l'Enasarco, per cui la
    documentazione non dice come scriverla."""
    income = [tax for tax in invoice.withholdings if tax.kind in _INCOME_TAX]
    others = [tax for tax in invoice.withholdings if tax.kind not in _INCOME_TAX]
    if len(income) > 1 or len(others) > 1 or any(tax.kind is WithholdingType.ENASARCO for tax in others):
        return None
    out: dict[str, Any] = {}
    for prefix, tax in [*(("withholding_tax", tax) for tax in income),
                        *(("other_withholding_tax", tax) for tax in others)]:
        taxable = _withholding_base(invoice, tax)
        if taxable is None:
            return None
        out |= {prefix: tax.rate, f"amount_{prefix}_taxable": taxable, f"ei_{prefix}_causal": tax.reason}
        if tax.kind not in _INCOME_TAX:
            out[f"ei_{prefix}_type"] = tax.kind.value
    return out


def _withholding_base(invoice: Invoice, tax: WithholdingTax) -> Decimal | None:
    """L'imponibile di una ritenuta. La FatturaPA non lo porta: si prende quello consueto che dà
    l'importo (con o senza le casse, intero o in parte), altrimenti quello che si ricava dall'importo."""
    goods = _goods(invoice)
    subject = goods + sum((fund.amount for fund in invoice.funds if fund.withheld), _ZERO)
    return _base(tax.rate, tax.amount, [q2(base * share) for share in _SHARES
                                        for base in (subject, invoice.taxable_total(), goods)])


def _goods(invoice: Invoice) -> Decimal:
    """L'imponibile delle righe, senza le casse."""
    return q2(invoice.taxable_total() - sum((fund.amount for fund in invoice.funds), _ZERO))


def _base(rate: Decimal, amount: Decimal, usual: Iterable[Decimal]) -> Decimal | None:
    """Il primo degli imponibili ``usual`` che dà ``amount``, o quello che si ricava da lì."""
    if not _ZERO < rate <= _HUNDRED:
        return None
    return next((base for base in (*usual, q2(amount * _HUNDRED / rate)) if _gives(base, rate, amount)), None)


def _gives(base: Decimal, rate: Decimal, amount: Decimal) -> bool:
    """Se ``rate`` per cento di ``base`` è ``amount``. Il mezzo centesimo si arrotonda come fa il pacchetto: se
    Fatture in Cloud facesse in un altro modo rifiuterebbe il documento, perché i pagamenti non tornerebbero."""
    return (base == q2(base) and rate == q2(rate) and _ZERO < rate <= _HUNDRED
            and q2(base * rate / _HUNDRED) == amount)

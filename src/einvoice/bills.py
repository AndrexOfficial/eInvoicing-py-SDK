"""Il conto diviso: alla romana, per importi, per piatti, o un po' e un po'.

Al tavolo il conto è uno; i documenti commerciali possono essere tanti quanti
i commensali che pagano. Ognuno è uno scontrino vero, con le sue aliquote e il
suo scorporo: chi prende la pizza al 10% non paga il vino al 22% di un altro,
e chi divide alla romana paga la sua parte di ogni aliquota.

Le regole che il pacchetto tiene, al centesimo:

* **la somma delle parti è il conto**, aliquota per aliquota: nessun
  centesimo nasce o si perde nella divisione;
* **ogni parte quadra con il suo scorporo**: è uno scontrino, e la sua IVA è
  quella che si ricava dal suo lordo per aliquota, non una fetta dell'IVA del
  conto;
* **il resto ha un posto dichiarato**: diviso 100,00 in tre, una parte paga
  33,34 e le altre 33,33 — la prima o l'ultima, come dice ``remainder``.

Perché le IVA delle parti, sommate, possono scostarsi di un centesimo da
quella del conto intero: ogni scorporo arrotonda per conto suo. Nessuno dei due
numeri è sbagliato — ai corrispettivi va la somma degli scontrini emessi —
e :attr:`BillSplit.tax_drift` dice di quanto, aliquota per aliquota, invece di
lasciarlo scoprire alla chiusura.

Se il conto si divide solo nei pagamenti (uno scontrino, più carte),
:meth:`BillSplit.payments` dà le tranche di un documento solo.
"""
from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date as _date
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Literal

from .documents import _allocate_cents
from .enums import VatNature
from .errors import ValidationError
from .i18n import translate
from .models import LineItem
from .money import CENTS, D, q2
from .pos import PosPaymentMethod
from .receipt import CommercialDocument, ReceiptKind, ReceiptPayment

__all__ = ["SplitPart", "BillShare", "BillSplit", "split_bill"]

_Key = tuple[Decimal, VatNature | None]


@dataclass
class SplitPart:
    """Una parte del conto.

    * ``items`` — i piatti di questa parte: ``{indice riga: quantità}``, indici da
      zero; quantità frazionarie ammesse (la pizza divisa in due: ``0.5``).
    * ``amount`` — un importo, IVA inclusa, preso da ciò che nessuno ha
      ordinato per sé, in proporzione alle sue aliquote.
    * ``share_rest`` — se partecipa, in parti uguali, a ciò che resta dopo piatti
      e importi. Predefinito: sì per una parte senza piatti né importo, no per
      le altre.
    """

    items: Mapping[int, Decimal | int | str] = field(default_factory=dict)
    amount: Decimal | int | str | None = None
    share_rest: bool | None = None
    label: str | None = None

    def shares_rest(self) -> bool:
        if self.share_rest is not None:
            return self.share_rest
        return not self.items and self.amount is None


@dataclass
class BillShare:
    """La parte di un commensale: le sue righe e il suo totale."""

    index: int
    parts: int
    lines: list[LineItem]
    label: str | None = None
    currency: str = "EUR"

    def _document(self) -> CommercialDocument:
        return CommercialDocument(number="-", date=_date.min, lines=self.lines,
                                  currency=self.currency)

    def total(self) -> Decimal:
        return self._document().total()

    def gross_by_rate(self) -> dict[_Key, Decimal]:
        return self._document().gross_by_rate()

    def vat_summary(self) -> list[Any]:
        """Lo scorporo di questa parte, come lo stamperà il suo scontrino."""
        return self._document().vat_summary()

    def to_receipt(self, *, number: str, date: _date, payments: Sequence[ReceiptPayment] = (),
                   tips: Sequence[ReceiptPayment] = (), template: CommercialDocument | None = None,
                   **fields: Any) -> CommercialDocument:
        """Lo scontrino di questa parte. ``template`` (il conto) dà intestazione e paese."""
        base: dict[str, Any] = {}
        if template is not None:
            base = {"merchant": template.merchant,
                    "merchant_details": list(template.merchant_details),
                    "rt_serial": template.rt_serial, "fiscal": template.fiscal,
                    "currency": template.currency, "footer": list(template.footer),
                    "country": template.country, "locale": template.locale}
        base.update(fields)
        return CommercialDocument(number=number, date=date, lines=copy.deepcopy(self.lines),
                                  payments=list(payments), tips=list(tips), **base)


@dataclass
class BillSplit:
    """Il conto diviso, e la prova che torna."""

    bill_number: str
    shares: list[BillShare]
    #: Il lordo del conto per aliquota, che le parti ridanno esattamente.
    gross: dict[_Key, Decimal]
    #: IVA delle parti meno IVA del conto, per aliquota: lo scarto dei
    #: diversi scorpori, dichiarato.
    tax_drift: dict[_Key, Decimal]
    #: La parte (da 1) che ha preso i centesimi della divisione in parti uguali.
    remainder_share: int | None = None

    @property
    def total(self) -> Decimal:
        return q2(sum((s.total() for s in self.shares), Decimal("0")))

    def payments(self, methods: Sequence[PosPaymentMethod | str]) -> list[ReceiptPayment]:
        """Le tranche di **un** documento solo: una per parte, col suo mezzo."""
        if len(methods) != len(self.shares):
            raise ValidationError(
                f"Conto diviso: {len(methods)} mezzi di pagamento per {len(self.shares)} parti")
        return [ReceiptPayment(PosPaymentMethod(m), share.total())
                for m, share in zip(methods, self.shares, strict=True)]


def _equal(total: Decimal, count: int, remainder: str) -> list[Decimal]:
    base = (total / count).quantize(CENTS, rounding=ROUND_FLOOR)
    cents = int(((total - base * count) / CENTS).to_integral_value())
    out = [base] * count
    order = range(cents) if remainder == "first" else range(count - cents, count)
    for i in order:
        out[i] += CENTS
    return out


def _take(pool: dict[_Key, Decimal], amount: Decimal) -> dict[_Key, Decimal]:
    """``amount`` preso da ``pool`` in proporzione alle aliquote, mai oltre."""
    keys = [k for k, v in pool.items() if v > 0]
    if amount <= 0 or not keys:
        return {}
    shares = _allocate_cents(amount, [pool[k] for k in keys])
    taken = {k: min(s, pool[k]) for k, s in zip(keys, shares, strict=True)}
    for k, s in taken.items():
        pool[k] -= s
    return taken


def split_bill(bill: CommercialDocument, parts: int | Sequence[SplitPart], *,
               remainder: Literal["first", "last"] = "last",
               locale: str | None = None) -> BillSplit:
    """Divide ``bill`` in parti, ognuna uno scontrino che quadra.

    ``parts`` è un numero (alla romana) o una lista di :class:`SplitPart`: piatti,
    importi, quota del resto, anche insieme. Prima si assegnano i piatti — una
    riga divisa fra più parti è ripartita al centesimo in proporzione alle
    quantità — poi gli importi, presi da ciò che resta in proporzione alle
    aliquote, poi il resto in parti uguali fra chi lo condivide; i centesimi
    della divisione vanno alla prima o all'ultima di queste parti
    (``remainder``).

    :raises ValidationError: un piatto assegnato oltre la quantità ordinata,
        importi che superano ciò che resta, o un resto che nessuno paga.
    """
    if bill.kind is not ReceiptKind.SALE:
        raise ValidationError("Si divide un conto, non un reso o un annullo")
    if isinstance(parts, int):
        if parts < 1:
            raise ValidationError("Conto diviso: almeno una parte")
        parts = [SplitPart() for _ in range(parts)]
    parts = list(parts)
    if not parts:
        raise ValidationError("Conto diviso: almeno una parte")
    if remainder not in ("first", "last"):
        raise ValidationError("Conto diviso: remainder è 'first' o 'last'")
    lang = locale or bill.resolved_locale()
    count = len(parts)
    gross = bill.gross_by_rate()
    pool: dict[_Key, Decimal] = dict(gross)
    share_lines: list[list[LineItem]] = [[] for _ in parts]

    # 1. i piatti
    claims: dict[int, list[tuple[int, Decimal]]] = {}
    for p, part in enumerate(parts):
        for index, qty in part.items.items():
            index, quantity = int(index), D(qty)
            if not 0 <= index < len(bill.lines):
                raise ValidationError(f"Conto diviso: la riga {index + 1} non esiste")
            if quantity <= 0:
                raise ValidationError(f"Conto diviso: quantità {quantity} per la riga {index + 1}")
            claims.setdefault(index, []).append((p, quantity))
    for index, claimants in sorted(claims.items()):
        line = bill.lines[index]
        claimed = sum((q for _, q in claimants), Decimal("0"))
        if claimed > line.quantity:
            raise ValidationError(
                f"Conto diviso: della riga {index + 1} sono state assegnate {claimed} unità "
                f"su {line.quantity}")
        line_gross = bill.line_gross(line)
        weights = [q for _, q in claimants] + [line.quantity - claimed]
        cut = _allocate_cents(line_gross, weights) if line_gross > 0 else [Decimal("0")] * len(weights)
        key = (q2(line.vat_rate), line.nature)
        key = next((k for k in gross if q2(k[0]) == key[0] and k[1] == key[1]), key)
        for (p, quantity), share in zip(claimants, cut, strict=False):
            if share <= 0:
                continue
            priced = LineItem.from_gross(line.description, quantity, share / quantity,
                                         line.vat_rate)
            # The share already has the line's discount inside.
            share_lines[p].append(line.with_changes(
                quantity=quantity, unit_price=priced.unit_price, discounts=[]))
            pool[key] -= share

    # 2. gli importi
    label_text = translate("bill.share_line", lang, number=bill.number)
    takes: list[dict[_Key, Decimal]] = [{} for _ in parts]
    for p, part in enumerate(parts):
        if part.amount is None:
            continue
        amount = q2(D(part.amount))
        left = q2(sum(pool.values(), Decimal("0")))
        if amount <= 0:
            raise ValidationError(f"Conto diviso: importo {amount} per la parte {p + 1}")
        if amount > left:
            raise ValidationError(
                f"Conto diviso: la parte {p + 1} paga {amount}, ma restano {left}")
        takes[p] = _take(pool, amount)

    # 3. il resto, in parti uguali
    sharing = [p for p, part in enumerate(parts) if part.shares_rest()]
    rest = q2(sum(pool.values(), Decimal("0")))
    remainder_share: int | None = None
    if rest > 0:
        if not sharing:
            raise ValidationError(
                f"Conto diviso: restano {rest} che nessuna parte paga: assegnare le righe "
                "rimaste o indicare chi divide il resto (share_rest=True)")
        quotas = _equal(rest, len(sharing), remainder)
        if len(set(quotas)) > 1:
            remainder_share = (sharing[0] if remainder == "first" else sharing[-1]) + 1
        for p, quota in zip(sharing[:-1], quotas[:-1], strict=True):
            for k, v in _take(pool, quota).items():
                takes[p][k] = takes[p].get(k, Decimal("0")) + v
        last = sharing[-1]
        for k, v in pool.items():
            if v > 0:
                takes[last][k] = takes[last].get(k, Decimal("0")) + v
                pool[k] = Decimal("0")
    elif rest < 0:
        raise ValidationError("Conto diviso: le parti assegnate superano il conto")

    for p, taken in enumerate(takes):
        text = f"{label_text} ({p + 1}/{count})"
        for (rate, nature), amount in taken.items():
            if amount <= 0:
                continue
            label = text if len(gross) == 1 else f"{text} {rate.normalize():f}%"
            share_lines[p].append(LineItem.from_gross(label, Decimal("1"), amount, rate,
                                                      nature=nature))

    shares = [BillShare(index=p + 1, parts=count, lines=lines, label=parts[p].label,
                        currency=bill.currency) for p, lines in enumerate(share_lines)]
    # La prova: le parti ridanno il conto, aliquota per aliquota.
    back: dict[_Key, Decimal] = {}
    for piece in shares:
        for k, v in piece.gross_by_rate().items():
            back[k] = back.get(k, Decimal("0")) + v
    if any(q2(back.get(k, Decimal("0"))) != v for k, v in gross.items()):
        raise ValidationError(  # pragma: no cover - una garanzia, non un caso d'uso
            "Conto diviso: le parti non ridanno il conto aliquota per aliquota")
    bill_tax = {(s.vat_rate, s.nature): s.tax for s in bill.vat_summary()}
    parts_tax: dict[_Key, Decimal] = {}
    for piece in shares:
        for summary in piece.vat_summary():
            key = (summary.vat_rate, summary.nature)
            parts_tax[key] = parts_tax.get(key, Decimal("0")) + summary.tax
    drift = {k: q2(parts_tax.get(k, Decimal("0")) - v) for k, v in bill_tax.items()}
    return BillSplit(bill_number=bill.number, shares=shares, gross=dict(gross),
                     tax_drift={k: v for k, v in drift.items() if v},
                     remainder_share=remainder_share)

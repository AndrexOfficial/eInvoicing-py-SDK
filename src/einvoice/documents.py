"""Preventivi, pro forma e DDT: i documenti intorno alla fattura.

Five documents follow a sale, and only two of them are fiscal::

    Quote ──► ProForma ──► Invoice ──► credit_note_for(invoice)
      │                      ▲
      └──► DeliveryNote ─────┘  deferred_invoice([ddt, ddt, …])   (TD24)

* :class:`Quote` (*preventivo*) — an offer with a validity date.
* :class:`ProForma` (*fattura pro forma*) — a request for payment that is **not**
  an invoice: no tax point, no number in the invoice sequence, never sent to
  SdI or Peppol.
* :class:`DeliveryNote` (*documento di trasporto*, DPR 472/1996) — the paper
  that travels with the goods and lets them be invoiced later, together, with
  a deferred invoice.
* :class:`~einvoice.models.Invoice` and its credit note are the fiscal pair,
  unchanged.

The commercial documents are separate types on purpose, not an ``Invoice`` with
a flag. Every renderer refuses them (:func:`~einvoice.formats.base.require_invoice`):
a pro forma transmitted by mistake *is* an invoice, and undoing it takes a
credit note. The conversions are explicit, carry the lines and the fiscal
blocks across unchanged, and — because :class:`Quote` and :class:`ProForma`
total with the very same code as :class:`~einvoice.models.Invoice` — the invoice
a quote becomes adds up to exactly what the quote said.

Which DDTs go on which invoice is :func:`group_for_deferred`: one group per
customer and calendar month, with the day the law gives to issue it.

What is *not* here: numbering (a sequence is the host's database, with its
locks) and persistence. :func:`initial_status` / :func:`can_transition` state
which status changes make sense, so two products embedding this package refuse
the same things.
"""
from __future__ import annotations

import copy
import datetime as _dt
import re
from calendar import monthrange
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_FLOOR, Decimal
from typing import Any, ClassVar

from ._fields import member, optional_member
from .deadlines import (
    deferred_invoice_deadline,
    immediate_invoice_deadline,
    triangular_invoice_deadline,
)
from .enums import DocumentKind, DocumentStatus, DocumentType, TransportBy, VatNature
from .errors import IllegalTransition, ValidationError
from .models import (
    Advisory,
    AllowanceCharge,
    ArticleCode,
    DocumentReference,
    Invoice,
    LineItem,
    ManagementData,
    Party,
    Payment,
    SocialSecurityFund,
    TransportDetails,
    WithholdingTax,
    _LineMixin,
    _TotalsMixin,
)
from .money import CENTS, D, q2
from .rates import ProductCategory

__all__ = [
    "Quote", "ProForma", "DeliveryNote", "DeliveryLine",
    "deferred_invoice", "credit_note_for",
    "DeferredGroup", "group_for_deferred",
    "deferred_invoice_deadline", "immediate_invoice_deadline", "triangular_invoice_deadline",
    "CreditBalance", "RateBalance", "LineBalance", "credit_balance",
    "initial_status", "can_transition", "next_statuses", "transition",
    "document_kind",
]


# ── shared checks ────────────────────────────────────────────────────────


def _require_number(number: str, what: str) -> None:
    if not (number or "").strip():
        raise ValidationError(f"{what}: numero documento mancante")


def _require_name(party: Party, role: str) -> None:
    if not (party.name or (party.first_name and party.last_name)):
        raise ValidationError(f"{role}: serve Denominazione oppure Nome + Cognome")


def _require_lines(lines: Sequence[Any], what: str) -> None:
    if not lines:
        raise ValidationError(f"{what}: serve almeno una riga")


def _source_note(kind: DocumentKind, number: str, issued: date, seller_country: str) -> str:
    """«Preventivo N. 12 — 03/09/2026», in the seller's language."""
    from .i18n import locale_for_country, translate

    locale = locale_for_country(seller_country)
    title = translate(f"doc.kind.{kind.value}", locale)
    title = title[:1].upper() + title[1:].lower() if title.isupper() else title
    return f"{title} {translate('doc.number', locale)} {number} — {issued:%d/%m/%Y}"


def _join(*parts: str | None) -> str | None:
    text = " — ".join(p.strip() for p in parts if p and p.strip())
    return text or None


def _preview_advisories(doc: _PricedDocument) -> list[Advisory]:
    """The invoice checks that already make sense on a quote or a pro forma.

    The rate a quote proposes is the rate the invoice will charge: telling the
    operator it looks wrong *before* the customer signs is the cheap moment.
    Checks about things only an invoice has (due dates, corrections, deferred
    deadlines) are left out.
    """
    relevant = {"country", "intra_eu_vat", "intra_eu_no_vat_id", "export_vat",
                "currency", "rate_category"}
    preview = Invoice(number=doc.number or "0", date=doc.date, seller=doc.seller,
                      buyer=doc.buyer, lines=doc.lines, currency=doc.currency,
                      allowances_charges=doc.allowances_charges, funds=doc.funds,
                      withholdings=doc.withholdings)
    return [a for a in preview.check() if a.code in relevant]


# ── quote and pro forma ──────────────────────────────────────────────────


@dataclass
class _PricedDocument(_TotalsMixin):
    """Fields and conversions shared by the two priced commercial documents."""

    number: str
    date: date
    seller: Party
    buyer: Party
    lines: list[LineItem]
    currency: str = "EUR"
    #: Printed text: terms, conditions, what is and is not included.
    notes: str | None = None
    payments: list[Payment] = field(default_factory=list)
    payment_terms_note: str | None = None
    allowances_charges: list[AllowanceCharge] = field(default_factory=list)
    withholdings: list[WithholdingTax] = field(default_factory=list)
    funds: list[SocialSecurityFund] = field(default_factory=list)
    stamp_duty: Decimal | None = None
    rounding: Decimal | None = None
    references: list[DocumentReference] = field(default_factory=list)

    kind: ClassVar[DocumentKind]

    def _validate_common(self, what: str) -> None:
        _require_number(self.number, what)
        self.seller.validate(role=f"{what}: fornitore")
        _require_name(self.buyer, f"{what}: cliente")
        _require_lines(self.lines, what)

    def check(self) -> list[Advisory]:
        """Non-fatal findings, like :meth:`Invoice.check`. Never raises."""
        try:
            return _preview_advisories(self)
        except Exception:
            return []

    def to_invoice(self, *, number: str, date: _dt.date,
                   document_type: DocumentType | None = None,
                   mention_source: bool = True, **overrides: Any) -> Invoice:
        """The invoice this document becomes — same lines, same fiscal blocks.

        ``number`` and ``date`` are the invoice's own: an invoice is numbered in
        the invoice sequence and dated when it is issued, never inherited from
        the quote or the pro forma. With ``mention_source`` the causale names the
        document it came from («Preventivo N. 12 — 03/09/2026»), so the customer
        can match the two. Anything else can be overridden by keyword, e.g.
        ``payments=[…]`` or ``recipient_code="ABCDEFG"``.

        The result is **not** validated here: an offer made to a prospect may
        lack the fiscal data an invoice requires, and the place to say so is
        :meth:`Invoice.validate`, at issue time.
        """
        own: DocumentType = getattr(self, "document_type", DocumentType.INVOICE)
        doc_type = document_type if document_type is not None else own
        if doc_type.is_credit_note:
            raise ValidationError("Un preventivo o una pro forma non diventano una nota di credito")
        causale = overrides.pop("causale", getattr(self, "causale", None))
        if mention_source:
            causale = _join(causale, _source_note(self.kind, self.number, self.date,
                                                  self.seller.country_code))
        fields: dict[str, Any] = {
            "number": number, "date": date,
            "seller": copy.deepcopy(self.seller), "buyer": copy.deepcopy(self.buyer),
            "lines": copy.deepcopy(self.lines), "document_type": doc_type,
            "currency": self.currency, "causale": causale,
            "payments": copy.deepcopy(self.payments),
            "allowances_charges": copy.deepcopy(self.allowances_charges),
            "withholdings": copy.deepcopy(self.withholdings),
            "funds": copy.deepcopy(self.funds),
            "stamp_duty": self.stamp_duty, "rounding": self.rounding,
            "references": copy.deepcopy(self.references),
            "payment_terms_note": self.payment_terms_note,
        }
        fields.update(overrides)
        return Invoice(**fields)


@dataclass
class Quote(_PricedDocument):
    """Un preventivo: un'offerta, con una scadenza.

    It totals exactly like the invoice it may become (same code), and it can
    carry the same fiscal blocks — a professional's estimate shows the cassa
    previdenziale and the ritenuta so the client sees the net amount.
    """

    valid_until: date | None = None

    kind: ClassVar[DocumentKind] = DocumentKind.QUOTE

    def validate(self) -> None:
        self._validate_common("Preventivo")
        if self.valid_until is not None and self.valid_until < self.date:
            raise ValidationError(
                f"Preventivo: validità ({self.valid_until:%d/%m/%Y}) anteriore alla "
                f"data del documento ({self.date:%d/%m/%Y})")

    def is_expired(self, on: _dt.date) -> bool:
        """Whether the offer has lapsed on ``on``. The last valid day is valid."""
        return self.valid_until is not None and on > self.valid_until

    def to_proforma(self, *, number: str, date: _dt.date, mention_source: bool = True,
                    **overrides: Any) -> ProForma:
        """The accepted quote as a pro forma — typically to collect a deposit."""
        notes = overrides.pop("notes", self.notes)
        fields: dict[str, Any] = {
            "number": number, "date": date,
            "seller": copy.deepcopy(self.seller), "buyer": copy.deepcopy(self.buyer),
            "lines": copy.deepcopy(self.lines), "currency": self.currency, "notes": notes,
            "payments": copy.deepcopy(self.payments),
            "payment_terms_note": self.payment_terms_note,
            "allowances_charges": copy.deepcopy(self.allowances_charges),
            "withholdings": copy.deepcopy(self.withholdings),
            "funds": copy.deepcopy(self.funds),
            "stamp_duty": self.stamp_duty, "rounding": self.rounding,
            "references": copy.deepcopy(self.references),
            "causale": _source_note(self.kind, self.number, self.date,
                                    self.seller.country_code) if mention_source else None,
        }
        fields.update(overrides)
        return ProForma(**fields)

    def to_delivery_note(self, *, number: str, date: _dt.date,
                         transport: TransportDetails | None = None,
                         include_prices: bool = True, **overrides: Any) -> DeliveryNote:
        """The goods of the quote, on their way.

        With ``include_prices`` the DDT is *valorizzato*: it carries price and
        rate per line, so it can later be invoiced without asking again. A line
        discount travels with its line — dropping it here would re-appear as an
        overcharge on the deferred invoice. Everything else a line says about
        the article travels in both cases: its codes, its unit, its category.
        """
        fields: dict[str, Any] = {
            "number": number, "date": date,
            "seller": copy.deepcopy(self.seller), "buyer": copy.deepcopy(self.buyer),
            "lines": [DeliveryLine.from_line(ln, include_prices=include_prices)
                      for ln in self.lines],
            "transport": copy.deepcopy(transport) or TransportDetails(),
            "currency": self.currency,
            "references": copy.deepcopy(self.references),
        }
        fields.update(overrides)
        return DeliveryNote(**fields)


@dataclass
class ProForma(_PricedDocument):
    """Una fattura pro forma: una richiesta di pagamento che non è una fattura.

    ``document_type`` is what the real invoice will be (TD01, or TD06 for a
    professional's *parcella*). ``causale`` goes onto that invoice.
    """

    document_type: DocumentType = DocumentType.INVOICE
    causale: str | None = None

    kind: ClassVar[DocumentKind] = DocumentKind.PROFORMA

    def __post_init__(self) -> None:
        self.document_type = member(DocumentType, self.document_type, "Tipo di documento")

    def validate(self) -> None:
        self._validate_common("Pro forma")
        if self.document_type.corrects_an_earlier_document:
            raise ValidationError(
                "Pro forma: una nota di credito o di debito non ha una pro forma")


# ── delivery note ────────────────────────────────────────────────────────


@dataclass
class DeliveryLine(_LineMixin):
    """A line of a DDT. The price is optional: a DDT describes goods, and one
    that also carries prices (*DDT valorizzato*) can be invoiced as it is.

    Every field has the name and the meaning it has on
    :class:`~einvoice.models.LineItem`, and that is what makes the conversions
    lossless: :meth:`from_line` and :func:`deferred_invoice` copy by name, so a
    field the two lines share cannot be forgotten on the way. The one thing an
    invoice line has and this has not is the period, which belongs to services.
    """

    description: str
    quantity: Decimal
    unit_of_measure: str | None = None
    article_code: str | None = None
    unit_price: Decimal | None = None        # NET, like LineItem.unit_price
    vat_rate: Decimal | None = None
    nature: VatNature | None = None
    discounts: list[AllowanceCharge] = field(default_factory=list)
    article_code_type: str = "INTERNO"
    #: The codes beside :attr:`article_code` (manufacturer's, EAN…).
    article_codes: list[ArticleCode] = field(default_factory=list)
    exemption_reason: str | None = None
    category: ProductCategory | None = None
    management_data: list[ManagementData] = field(default_factory=list)

    @classmethod
    def from_line(cls, line: LineItem, *, include_prices: bool = True) -> DeliveryLine:
        """The goods of ``line``, with its price or without."""
        values = {name: copy.deepcopy(getattr(line, name)) for name in _shared_line_fields()}
        if not include_prices:
            values.update(unit_price=None, vat_rate=None, nature=None, discounts=[],
                          exemption_reason=None)
        return cls(**values)

    def to_line(self, unit_price: Decimal, vat_rate: Decimal,
                nature: VatNature | None = None) -> LineItem:
        """The invoice line for these goods, at the price given."""
        values = {name: copy.deepcopy(getattr(self, name)) for name in _shared_line_fields()}
        values.update(unit_price=unit_price, vat_rate=vat_rate, nature=nature)
        return LineItem(**values)

    def __post_init__(self) -> None:
        self.quantity = D(self.quantity)
        if self.unit_price is not None:
            self.unit_price = D(self.unit_price)
        if self.vat_rate is not None:
            self.vat_rate = D(self.vat_rate)
        self.nature = optional_member(VatNature, self.nature, "Natura IVA della riga")
        self.category = optional_member(ProductCategory, self.category, "Categoria della riga")

    @property
    def priced(self) -> bool:
        return self.unit_price is not None and self.vat_rate is not None

    @property
    def total(self) -> Decimal | None:
        """Line total net of discounts, when the line is priced."""
        if self.unit_price is None:
            return None
        adj = sum((d.signed for d in self.discounts), Decimal("0"))
        return q2(self.unit_price * self.quantity + adj)


def _shared_line_fields() -> tuple[str, ...]:
    """The fields a DDT line and an invoice line have in common, by name."""
    return tuple(name for name in DeliveryLine.__dataclass_fields__
                 if name in LineItem.__dataclass_fields__)


@dataclass
class DeliveryNote:
    """Il documento di trasporto (DDT), DPR 472/1996.

    What the law asks it to carry (art. 1 c.3) — and what :meth:`validate`
    insists on — is the date, who sells and who receives, what the goods are and
    how many; who carries them when it is a third party. The number is not in
    that list, but the deferred invoice has to cite it (``DatiDDT/NumeroDDT`` is
    mandatory), so a DDT without one is refused too. The rest of
    :class:`~einvoice.models.TransportDetails` is what every printed DDT has
    anyway: reason, packages, weight, appearance, freight terms.

    The decree is still in force: from 2027 the testo unico IVA cites it at
    art. 72 c.4 lett. a), where art. 21 c.4 of the DPR 633/72 used to.

    On an Italian seller the number is also checked against FatturaPA: a DDT
    numbered in a way the invoice cannot cite is found out a month too late.
    """

    number: str
    date: date
    seller: Party                     # cedente (mittente)
    buyer: Party                      # cessionario (destinatario)
    lines: list[DeliveryLine]
    transport: TransportDetails = field(default_factory=TransportDetails)
    currency: str = "EUR"
    notes: str | None = None
    #: The customer's order, a contract — carried onto the deferred invoice.
    references: list[DocumentReference] = field(default_factory=list)

    kind: ClassVar[DocumentKind] = DocumentKind.DELIVERY_NOTE

    def validate(self) -> None:
        _require_number(self.number, "DDT")
        if self.seller.country_code == "IT" and (
                len(self.number) > 20 or not all(" " <= ch <= "~" for ch in self.number)):
            raise ValidationError(
                f"DDT '{self.number}': al massimo 20 caratteri ASCII — è il valore "
                "che la fattura differita scriverà in DatiDDT/NumeroDDT")
        self.seller.validate(role="DDT: cedente")
        _require_name(self.buyer, "DDT: cessionario")
        if self.buyer.address is None and self.transport.delivery_address is None:
            raise ValidationError("DDT: manca l'indirizzo del cessionario o del luogo di destinazione")
        _require_lines(self.lines, "DDT")
        for i, ln in enumerate(self.lines, start=1):
            if not (ln.description or "").strip():
                raise ValidationError(f"DDT, riga {i}: descrizione dei beni mancante")
            if ln.quantity <= 0:
                raise ValidationError(
                    f"DDT, riga {i}: quantità {ln.quantity} non valida — un reso è un "
                    "DDT con causale «reso», non una quantità negativa")
            if (ln.unit_price is None) != (ln.vat_rate is None):
                raise ValidationError(
                    f"DDT, riga {i}: prezzo e aliquota si indicano insieme (o nessuno dei due)")
        self.transport.validate()

    def check(self) -> list[Advisory]:
        """Non-fatal findings. Never raises."""
        out: list[Advisory] = []
        start = self.transport.start
        if start is not None and start.date() < self.date:
            out.append(Advisory(
                "delivery_note_after_start",
                f"Trasporto iniziato il {start:%d/%m/%Y}, prima della data del DDT "
                f"({self.date:%d/%m/%Y}): il DDT va emesso prima dell'inizio del "
                "trasporto o della consegna (DPR 472/1996).",
            ))
        if not (self.buyer.vat_number or self.buyer.tax_code):
            out.append(Advisory(
                "delivery_note_buyer_id",
                "Cessionario senza partita IVA né codice fiscale: le generalità "
                "del cessionario sul DDT ne comprendono di norma uno.",
            ))
        carrier = self.transport.carrier
        if self.transport.by is TransportBy.CARRIER and carrier is not None \
                and not carrier.vat_number:
            out.append(Advisory(
                "carrier_no_vat",
                "Vettore senza partita IVA: un'impresa di trasporto la indica sempre.",
            ))
        return out

    @property
    def priced(self) -> bool:
        return all(ln.priced for ln in self.lines)

    def to_invoice(self, *, number: str, date: _dt.date, **kwargs: Any) -> Invoice:
        """This DDT alone as a deferred invoice. See :func:`deferred_invoice`."""
        return deferred_invoice([self], number=number, date=date, **kwargs)


Pricing = Callable[[DeliveryLine], tuple]


def _note_order(note: DeliveryNote) -> tuple[Any, ...]:
    """By date, then by number as a person reads it: DDT 9 before DDT 10."""
    pieces: list[tuple[int, int, str]] = []
    for piece in re.findall(r"[0-9]+|[^0-9]+", note.number):
        figures = piece[0] in "0123456789"
        shown = piece.lstrip("0") if figures else piece
        # More figures means a larger number: no int(), which has a limit.
        pieces.append((0, len(shown), shown) if figures else (1, 0, shown))
    return note.date, pieces, note.number


def _party_key(party: Party) -> tuple[str, str]:
    ident = party.normalized_vat() or party.normalized_tax_code() or party.display_name()
    return party.country_code, ident


def deferred_invoice(notes: Sequence[DeliveryNote], *, number: str, date: date,
                     pricing: Pricing | None = None,
                     document_type: DocumentType = DocumentType.DEFERRED_INVOICE,
                     **overrides: Any) -> Invoice:
    """One invoice for the deliveries documented by ``notes`` (TD24).

    Art. 72 c.4 lett. a) of the testo unico IVA (D.Lgs. 10/2026; up to 2026
    art. 21 c.4 lett. a) DPR 633/72) lets the deliveries of a calendar month to
    one customer, each with its DDT, be billed by a single invoice issued by the
    15th of the following month (:func:`deferred_invoice_deadline`). Which DDTs
    go together is what :func:`group_for_deferred` answers. The invoice:

    * lists every DDT line, in DDT date order, with everything the DDT line says
      (codes, discounts, unit), and cites each DDT in
      ``DatiDDT`` with its number, date and — when there is more than one — the
      invoice lines it covers (``RiferimentoNumeroLinea``);
    * carries the DDTs' own references (the customer's order) along, each on the
      lines of the DDT that names it: the customer matches order by order;
    * is refused when the DDTs belong to different sellers or buyers, or when
      one appears twice. Mixing months or missing the deadline is left to
      :meth:`Invoice.check` (``deferred_mixed_months``, ``deferred_late``):
      they are mistakes, but the law has exceptions and the invoice may still
      have to be issued.

    A line without a price needs ``pricing``: a callable that receives the
    :class:`DeliveryLine` and returns ``(unit_price, vat_rate)`` or
    ``(unit_price, vat_rate, nature)``. Without it, the unpriced lines are named
    in the error.
    """
    if not notes:
        raise ValidationError("Fattura differita: serve almeno un DDT")
    first = notes[0]
    if len({_party_key(n.seller) for n in notes}) > 1:
        raise ValidationError("Fattura differita: i DDT hanno cedenti diversi")
    if len({_party_key(n.buyer) for n in notes}) > 1:
        raise ValidationError(
            "Fattura differita: i DDT sono intestati a cessionari diversi — la "
            "fattura differita riguarda le consegne a UN cliente")
    if len({n.currency for n in notes}) > 1:
        raise ValidationError("Fattura differita: i DDT sono in valute diverse")
    keys = [(n.number, n.date) for n in notes]
    if len(set(keys)) != len(keys):
        raise ValidationError("Fattura differita: lo stesso DDT compare due volte")

    ordered = sorted(notes, key=_note_order)
    lines: list[LineItem] = []
    references: list[DocumentReference] = []
    #: What the DDTs cite in turn, and the invoice lines each one covers.
    cited: dict[tuple[str, str], tuple[DocumentReference, set[int]]] = {}
    unpriced: list[str] = []
    for note in ordered:
        start = len(lines) + 1
        for position, dl in enumerate(note.lines, start=1):
            if dl.priced:
                price, rate, nature = dl.unit_price, dl.vat_rate, dl.nature
            elif pricing is not None:
                resolved = tuple(pricing(dl))
                price, rate = resolved[0], resolved[1]
                nature = resolved[2] if len(resolved) > 2 else None
            else:
                unpriced.append(f"DDT {note.number}, riga {position}: {dl.description}")
                continue
            lines.append(dl.to_line(D(price), D(rate), nature))
        own = range(start, len(lines) + 1)
        references.append(DocumentReference("ddt", note.number, note.date,
                                            list(own) if len(ordered) > 1 else []))
        for ref in note.references:
            if ref.kind == "ddt":
                continue
            # The numbers on a DDT's reference are lines of the DDT.
            named = [own[n - 1] for n in ref.line_numbers if 1 <= n <= len(own)]
            entry = cited.setdefault((ref.kind, ref.doc_id), (
                DocumentReference(ref.kind, ref.doc_id, ref.date), set()))
            entry[0].date = entry[0].date or ref.date
            entry[1].update(named or own)
    if unpriced:
        raise ValidationError(
            "Fattura differita: righe senza prezzo — " + "; ".join(unpriced[:10])
            + (" …" if len(unpriced) > 10 else "")
            + ". Indicare prezzo e aliquota sul DDT oppure passare pricing=")
    for reference, numbers in cited.values():
        # No number means the whole document (FatturaPA RiferimentoNumeroLinea).
        reference.line_numbers = sorted(numbers) if len(numbers) < len(lines) else []
        references.append(reference)

    fields: dict[str, Any] = {
        "number": number, "date": date,
        "seller": copy.deepcopy(first.seller), "buyer": copy.deepcopy(first.buyer),
        "lines": lines, "document_type": document_type, "currency": first.currency,
        "references": references,
    }
    fields.update(overrides)
    return Invoice(**fields)


@dataclass(frozen=True)
class DeferredGroup:
    """I DDT di un cliente e di un mese: ciò che va su una sola fattura differita.

    ``notes`` va passato così com'è a :func:`deferred_invoice` (o a
    :meth:`to_invoice`). ``buyer`` è il cessionario del primo DDT, quello che la
    fattura riporta: chi tiene l'anagrafica aggiornata altrove la passa con
    ``buyer=``.
    """

    buyer: Party
    #: Il primo e l'ultimo giorno del mese solare delle consegne.
    period_start: date
    period_end: date
    #: I DDT del gruppo, per data e numero.
    notes: tuple[DeliveryNote, ...]
    #: L'ultimo giorno utile per emettere la fattura: il 15 del mese dopo.
    issue_by: date

    @property
    def seller(self) -> Party:
        return self.notes[0].seller

    @property
    def currency(self) -> str:
        return self.notes[0].currency

    @property
    def priced(self) -> bool:
        """Se ogni riga ha già prezzo e aliquota: altrimenti serve ``pricing=``."""
        return all(note.priced for note in self.notes)

    def to_invoice(self, *, number: str, date: _dt.date, **kwargs: Any) -> Invoice:
        """La fattura differita del gruppo. Gli argomenti sono quelli di
        :func:`deferred_invoice`."""
        return deferred_invoice(self.notes, number=number, date=date, **kwargs)


def group_for_deferred(notes: Iterable[DeliveryNote], *, by: str = "month") -> list[DeferredGroup]:
    """Quali DDT vanno sulla stessa fattura differita, ed entro quando emetterla.

    Un gruppo per cedente, cessionario, valuta e mese solare di consegna: è
    ciò che l'art. 72 c.4 lett. a) del testo unico IVA (fino al 2026 l'art. 21
    c.4 lett. a) DPR 633/72) ammette su una fattura sola, ed è ciò che
    :func:`deferred_invoice` accetta senza obiezioni. L'ordine è sempre lo
    stesso, qualunque sia quello in cui arrivano i DDT: prima il mese più
    vecchio, poi il cliente per nome, cioè l'ordine in cui conviene fatturare.

    Il cessionario è lo stesso quando ha la stessa partita IVA (o, senza, lo
    stesso codice fiscale; senza nemmeno quello, lo stesso nome). Il mese è
    quello della **data del DDT**, la stessa che la fattura cita e che
    :meth:`Invoice.check` controlla.

    Si raggruppa ciò che si riceve: scegliere i DDT da fatturare è di chi
    chiama. Un DDT già fatturato, un reso, un trasferimento fra magazzini o
    una merce in conto visione non ancora accettata non vanno passati.

    :raises ValidationError: ``by`` diverso da ``"month"`` (la legge non
        prevede altri periodi), o lo stesso DDT due volte.
    """
    if by != "month":
        raise ValidationError(
            f"DDT da fatturare: raggruppamento '{by}' non previsto. La fattura differita "
            "riunisce le consegne di un mese solare: by='month'")
    groups: dict[tuple[Any, ...], list[DeliveryNote]] = {}
    for note in notes:
        key = (note.date.year, note.date.month, _party_key(note.seller), _party_key(note.buyer),
               note.currency)
        groups.setdefault(key, []).append(note)
    out: list[DeferredGroup] = []
    for (year, month, *_), members in groups.items():
        seen: set[tuple[str, date]] = set()
        for note in members:
            if (note.number, note.date) in seen:
                raise ValidationError(
                    f"DDT da fatturare: il DDT {note.number} del {note.date:%d/%m/%Y} compare "
                    "due volte")
            seen.add((note.number, note.date))
        ordered = tuple(sorted(members, key=_note_order))
        start = date(year, month, 1)
        out.append(DeferredGroup(
            buyer=ordered[0].buyer, period_start=start,
            period_end=start.replace(day=monthrange(year, month)[1]), notes=ordered,
            issue_by=deferred_invoice_deadline(start)))
    out.sort(key=lambda g: (g.period_start, g.buyer.display_name().casefold(),
                            _party_key(g.buyer), _party_key(g.seller), g.currency))
    return out


# ── credit note ──────────────────────────────────────────────────────────


def _allocate_cents(amount: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Split ``amount`` in proportion to ``weights``, to the cent, exactly.

    Largest remainder: floor every share, then hand out the leftover cents to
    the largest fractions. The shares always add up to ``amount`` — rounding
    each share on its own does not, and the missing cent is how a credit note
    stops matching the refund it documents.
    """
    total = sum(weights, Decimal("0"))
    raw = [amount * w / total for w in weights]
    floors = [r.quantize(CENTS, rounding=ROUND_FLOOR) for r in raw]
    leftover = int(((amount - sum(floors, Decimal("0"))) / CENTS).to_integral_value())
    order = sorted(range(len(raw)), key=lambda i: raw[i] - floors[i], reverse=True)
    for i in order[:leftover]:
        floors[i] += CENTS
    return floors


def _net_for_gross(gross: Decimal, rate: Decimal) -> Decimal:
    """The net amount whose VAT, computed the way ``vat_summary`` does, adds
    back up to ``gross`` — or the closest one when no net amount does (at 22%
    some gross amounts are unreachable to the cent)."""
    start = q2(gross / (Decimal("1") + rate / Decimal("100")))
    best, best_gap = start, None
    for step in (0, 1, -1, 2, -2):
        net = start + CENTS * step
        gap = abs(net + q2(net * rate / Decimal("100")) - gross)
        if best_gap is None or gap < best_gap:
            best, best_gap = net, gap
        if gap == 0:
            break
    return best


def _settle(invoice: Invoice, gross: Decimal) -> Invoice:
    """Fa dire al documento esattamente ``gross``.

    A certe aliquote un importo IVA inclusa non ha una scomposizione esatta in
    netto più imposta: 500,00 al 22% e al 10% insieme può uscire 499,99. Chi
    versa (o riceve indietro) cinquecento euro deve leggere cinquecento euro,
    quindi il centesimo va nell'arrotondamento del documento
    (``Arrotondamento``, 2.1.1.10) invece di cambiare la cifra che è passata di
    mano.
    """
    drift = gross - invoice.total_document()
    if drift:
        invoice.rounding = (invoice.rounding or Decimal("0")) + drift
    return invoice


# ── what is left to credit ───────────────────────────────────────────────

_ZERO = Decimal("0.00")


def _money(document: Invoice) -> Decimal:
    """The money a document moves: its total.

    The bollo virtuale is not in it: it was due on the invoice and paid by the
    issuer, so it is neither creditable nor credited. Up to 0.12.0 the total
    carried it and this subtracted it; now the total is already the money.
    A bollo charged on to the buyer is a line, and is credited like any line.
    """
    return q2(document.total_document())


def _bucket_key(rate: Decimal, nature: VatNature | None) -> tuple[Decimal, VatNature | None]:
    return q2(rate), nature


def _line_key(line: LineItem) -> tuple[Any, ...]:
    """What a credited line has in common with the invoice line it comes from.

    A credit note does not carry the index of the invoice line it credits —
    FatturaPA has no field for it — so a credited line is recognised the way
    :func:`~einvoice.receipt.returned_quantities` recognises a returned one:
    same description, article (its first code), net price, rate and nature. The
    other codes are left out on purpose: a note issued before the host stored
    the EAN of an article still credits the line that now has it.
    """
    return (line.description, line.main_article_code(), line.unit_price, q2(line.vat_rate),
            line.nature)


@dataclass(frozen=True)
class RateBalance:
    """Una aliquota della fattura: quanto è stato fatturato e quanto stornato.

    ``invoiced_*`` comprende le note di debito, ``credited_*`` le note di
    credito. ``taxable``, ``tax`` e ``gross`` sono ciò che resta, mai sotto zero.
    """

    vat_rate: Decimal
    nature: VatNature | None
    invoiced_taxable: Decimal
    invoiced_tax: Decimal
    credited_taxable: Decimal
    credited_tax: Decimal

    @property
    def taxable(self) -> Decimal:
        return max(_ZERO, q2(self.invoiced_taxable - self.credited_taxable))

    @property
    def tax(self) -> Decimal:
        return max(_ZERO, q2(self.invoiced_tax - self.credited_tax))

    @property
    def gross(self) -> Decimal:
        return q2(self.taxable + self.tax)


@dataclass(frozen=True)
class LineBalance:
    """Una riga della fattura: la quantità e il netto ancora stornabili.

    ``index`` parte da zero, come le chiavi di ``credit_note_for(lines=…)``.
    Una riga a quantità zero o negativa (uno storno d'acconto, un reso già in
    fattura) non si storna per righe: ``remaining_quantity`` è zero.
    """

    index: int
    description: str
    vat_rate: Decimal
    nature: VatNature | None
    quantity: Decimal
    credited_quantity: Decimal
    net: Decimal
    credited_net: Decimal

    @property
    def remaining_quantity(self) -> Decimal:
        if self.quantity <= 0:
            return Decimal("0")
        return max(Decimal("0"), self.quantity - self.credited_quantity)

    @property
    def remaining_net(self) -> Decimal:
        if self.quantity <= 0:
            return _ZERO
        return max(_ZERO, q2(self.net - self.credited_net))


@dataclass(frozen=True)
class CreditBalance:
    """Quanto resta stornabile di una fattura, in soldi, per aliquota e per riga.

    ``total`` è la somma che una nota di credito può ancora restituire: il
    totale della fattura e delle sue note di debito, bollo escluso, meno le note
    di credito già emesse. ``rates`` dice lo stesso aliquota per aliquota e
    ``lines`` riga per riga: le tre misure servono insieme, perché una nota per
    importo consuma le aliquote senza toccare una riga, e una per righe consuma
    entrambe.
    """

    invoice_number: str
    invoice_date: date
    invoiced: Decimal
    credited: Decimal
    rates: tuple[RateBalance, ...]
    lines: tuple[LineBalance, ...]
    notes: int = 0

    @property
    def total(self) -> Decimal:
        return max(_ZERO, q2(self.invoiced - self.credited))

    @property
    def fully_credited(self) -> bool:
        return self.total <= 0

    def rate(self, vat_rate: Decimal | int | str,
             nature: VatNature | None = None) -> RateBalance | None:
        """The balance of one rate (and nature), or ``None`` if the invoice has none."""
        key = _bucket_key(D(vat_rate), nature)
        return next((r for r in self.rates if _bucket_key(r.vat_rate, r.nature) == key), None)

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe: amounts and quantities as strings, never floats."""
        return {
            "invoice_number": self.invoice_number,
            "invoice_date": self.invoice_date.isoformat(),
            "invoiced": f"{self.invoiced:.2f}", "credited": f"{self.credited:.2f}",
            "total": f"{self.total:.2f}", "fully_credited": self.fully_credited,
            "notes": self.notes,
            "rates": [{
                "vat_rate": f"{r.vat_rate:.2f}", "nature": r.nature.value if r.nature else None,
                "taxable": f"{r.taxable:.2f}", "tax": f"{r.tax:.2f}", "gross": f"{r.gross:.2f}",
                "invoiced_taxable": f"{r.invoiced_taxable:.2f}",
                "invoiced_tax": f"{r.invoiced_tax:.2f}",
                "credited_taxable": f"{r.credited_taxable:.2f}",
                "credited_tax": f"{r.credited_tax:.2f}",
            } for r in self.rates],
            "lines": [{
                "index": ln.index, "description": ln.description,
                "vat_rate": f"{ln.vat_rate:.2f}", "nature": ln.nature.value if ln.nature else None,
                "quantity": f"{ln.quantity.normalize():f}",
                "credited_quantity": f"{ln.credited_quantity.normalize():f}",
                "remaining_quantity": f"{ln.remaining_quantity.normalize():f}",
                "net": f"{ln.net:.2f}", "credited_net": f"{ln.credited_net:.2f}",
                "remaining_net": f"{ln.remaining_net:.2f}",
            } for ln in self.lines],
        }


def _cites(note: Invoice, invoice: Invoice) -> bool:
    return any(ref.kind == "invoice" and ref.doc_id == invoice.number
               and (ref.date is None or ref.date == invoice.date)
               for ref in note.references)


def _check_history(invoice: Invoice, notes: Sequence[Invoice]) -> None:
    """Le note passate come storia devono essere note, di questa fattura, una volta sola.

    Una nota di un'altra fattura abbassa il residuo di questa, e la stessa nota
    passata due volte lo abbassa due volte: in entrambi i casi il residuo è
    sbagliato, e un residuo sbagliato è un rimborso rifiutato o uno di troppo.
    """
    if invoice.document_type.corrects_an_earlier_document:
        raise ValidationError(
            "Si storna una fattura, non una nota di credito o di debito: per "
            "annullare una nota di credito si emette una nuova fattura")
    seen: set[tuple[str, date, str]] = set()
    for note in notes:
        if not isinstance(note, Invoice) or not note.document_type.corrects_an_earlier_document:
            number = getattr(note, "number", "?")
            raise ValidationError(
                f"Storno: il documento {number} non è una nota di credito o di debito")
        if not _cites(note, invoice):
            raise ValidationError(
                f"Storno: la nota {note.number} del {note.date:%d/%m/%Y} non cita la fattura "
                f"{invoice.number} del {invoice.date:%d/%m/%Y}")
        key = (note.number, note.date, note.document_type.value)
        if key in seen:
            raise ValidationError(
                f"Storno: la nota {note.number} del {note.date:%d/%m/%Y} compare due volte")
        seen.add(key)


def _match_lines(invoice: Invoice,
                 credit_notes: Sequence[Invoice]) -> tuple[list[Decimal], list[Decimal], bool]:
    """Quantities and net amounts already credited, invoice line by invoice line.

    The third value says whether every credited line was recognised as an
    invoice line — that is, whether the history is made of credits *by lines*
    only, so that "the rest" can be credited by lines too.
    """
    quantities = [Decimal("0")] * len(invoice.lines)
    nets = [Decimal("0")] * len(invoice.lines)
    #: The invoice lines still to credit, by what makes them recognisable.
    waiting: dict[tuple[Any, ...], deque[int]] = {}
    for index, line in enumerate(invoice.lines):
        if line.quantity > 0:
            waiting.setdefault(_line_key(line), deque()).append(index)
    all_matched = True
    for note in credit_notes:
        if note.allowances_charges or note.funds or note.withholdings:
            all_matched = False
        for credited in note.lines:
            left = credited.quantity
            if left <= 0:
                all_matched = False
                continue
            candidates = waiting.get(_line_key(credited), deque())
            while candidates and left > 0:
                index = candidates[0]
                room = invoice.lines[index].quantity - quantities[index]
                taken = min(room, left)
                quantities[index] += taken
                nets[index] += credited.total * taken / credited.quantity
                left -= taken
                if taken == room:
                    candidates.popleft()
            if left > 0:
                all_matched = False
    return quantities, nets, all_matched


def credit_balance(invoice: Invoice, notes: Sequence[Invoice] = ()) -> CreditBalance:
    """Quanto resta stornabile di ``invoice``, date le sue note di credito e di debito.

    ``notes`` sono le note già emesse su questa fattura (scartate da SdI
    escluse: per SdI non esistono). Le note di debito aumentano ciò che si può
    stornare — per importo, non per righe: le loro righe non sono righe della
    fattura. Le note di credito lo riducono, in soldi, per aliquota e, quando
    stornano righe della fattura, per riga.

    È il conto che :func:`credit_note_for` fa prima di emettere: chi mostra
    all'operatore «resta da stornare» deve mostrare lo stesso numero che la
    nota poi rispetterà.

    :raises ValidationError: ``invoice`` è a sua volta una nota, o una delle
        ``notes`` non è una nota, non cita la fattura o compare due volte.
    """
    _check_history(invoice, notes)
    credits = [n for n in notes if n.document_type.is_credit_note]
    debits = [n for n in notes if n.document_type.is_debit_note]

    buckets: dict[tuple[Decimal, VatNature | None], list[Decimal]] = {}
    order: list[tuple[Decimal, VatNature | None]] = []

    def add(document: Invoice, offset: int) -> None:
        for summary in document.vat_summary():
            key = _bucket_key(summary.vat_rate, summary.nature)
            if key not in buckets:
                buckets[key] = [Decimal("0")] * 4
                order.append(key)
            buckets[key][offset] += summary.taxable
            buckets[key][offset + 1] += summary.tax

    add(invoice, 0)
    for debit in debits:
        add(debit, 0)
    for credit in credits:
        add(credit, 2)
    rates = tuple(RateBalance(rate, nature, q2(b[0]), q2(b[1]), q2(b[2]), q2(b[3]))
                  for (rate, nature), b in ((key, buckets[key]) for key in order))

    quantities, nets, _ = _match_lines(invoice, credits)
    lines = tuple(LineBalance(
        index=index, description=line.description, vat_rate=line.vat_rate,
        nature=line.nature, quantity=line.quantity, credited_quantity=quantities[index],
        net=line.total, credited_net=q2(nets[index]),
    ) for index, line in enumerate(invoice.lines))

    invoiced = _money(invoice) + sum((_money(d) for d in debits), Decimal("0"))
    credited = sum((_money(c) for c in credits), Decimal("0"))
    return CreditBalance(invoice.number, invoice.date, q2(invoiced), q2(credited),
                         rates, lines, len(notes))


def _net_within(share: Decimal, balance: RateBalance) -> Decimal:
    """The net amount for ``share`` (VAT included) at one rate, never past what is left.

    Closest to ``share`` among the nets whose taxable *and* tax both stay
    within the rate's residual. Each document computes its own VAT, so the
    last credit of a rate can find its residual taxable carrying one cent of
    VAT more than is left: crediting a cent of VAT that was never charged is
    the one thing a credit note must not do, so the net goes down instead and
    the difference ends up in the note's rounding (:func:`_settle`).
    """
    rate = balance.vat_rate
    factor = rate / Decimal("100")
    cap_taxable, cap_tax = balance.taxable, balance.tax

    def tax_of(net: Decimal) -> Decimal:
        return q2(net * factor)

    if rate == 0:
        return min(share, cap_taxable)
    start = q2(share / (Decimal("1") + factor))
    best: Decimal | None = None
    best_gap: Decimal | None = None
    for step in (0, -1, 1, -2, 2):
        net = start + CENTS * step
        if net <= 0 or net > cap_taxable or tax_of(net) > cap_tax:
            continue
        gap = abs(net + tax_of(net) - share)
        if best_gap is None or gap < best_gap:
            best, best_gap = net, gap
    if best is not None:
        return best
    # The tax ceiling bites harder than two cents (low rates: at 4% one cent
    # of VAT is twenty-five cents of taxable): the largest net it allows.
    net = min(start, cap_taxable,
              ((cap_tax + Decimal("0.005")) / factor).quantize(CENTS, rounding=ROUND_FLOOR))
    while net > 0 and tax_of(net) > cap_tax:
        net -= CENTS
    return max(net, _ZERO)


def _within(note: Invoice, balance: CreditBalance) -> None:
    """Refuse a note that credits more than is left — in money, or at any rate."""
    for summary in note.vat_summary():
        if summary.taxable <= 0 and summary.tax <= 0:
            continue
        left = balance.rate(summary.vat_rate, summary.nature)
        label = f"{summary.vat_rate.normalize():f}%"
        if summary.nature is not None:
            label += f" {summary.nature.value}"
        if left is None:
            raise ValidationError(
                f"Nota di credito: la fattura {balance.invoice_number} non ha importi "
                f"all'aliquota {label}")
        if summary.taxable > left.taxable or summary.tax > left.tax:
            raise ValidationError(
                f"Nota di credito: all'aliquota {label} restano stornabili {left.taxable} di "
                f"imponibile e {left.tax} di imposta, la nota ne storna {summary.taxable} e "
                f"{summary.tax}")
    if _money(note) > balance.total:
        raise ValidationError(
            f"Nota di credito: {_money(note)} supera il residuo stornabile della fattura "
            f"{balance.invoice_number} ({balance.total})")


def _rest_by_lines(invoice: Invoice, history: Sequence[Invoice]) -> bool:
    """Whether "the rest" of a partly credited invoice can be credited line by line.

    Only when the invoice is made of lines alone (no document discount, cassa,
    ritenuta or rounding the lines would not carry) and every earlier note
    credited invoice lines — one credit by amount and the lines no longer say
    what is left.
    """
    if invoice.allowances_charges or invoice.funds or invoice.withholdings or invoice.rounding:
        return False
    if any(note.document_type.is_debit_note for note in history):
        return False
    _, _, all_matched = _match_lines(invoice, [n for n in history if n.document_type.is_credit_note])
    return all_matched


def credit_note_for(invoice: Invoice, *, number: str, date: date,
                    amount: Decimal | int | str | None = None,
                    lines: Mapping[int, Decimal | int | str] | None = None,
                    reason: str | None = None,
                    document_type: DocumentType | None = None,
                    already_credited: Sequence[Invoice] = ()) -> Invoice:
    """A credit note for ``invoice`` — whole, by lines, or by amount.

    * **Whole** (no ``amount``, no ``lines``): the invoice's lines, document
      discounts, cassa, ritenuta and rounding, mirrored. The VAT summary of the
      note is the invoice's own. After earlier partial credits it credits
      **what is left**: by lines when every earlier note credited lines, by
      rate otherwise.
    * **By lines** — ``lines={index: quantity}`` with 0-based indexes: the goods
      that came back. Line discounts are scaled to the credited quantity, and
      the last credit of a line takes exactly what the line has left, so the
      credits of a line never add up to more than the line.
    * **By amount** — ``amount`` is the gross sum to give back, and the note
      **says that sum to the cent**: it is split across the rates in
      proportion to what each still has to credit, one line per rate, and the
      cent that some gross amounts cannot be decomposed into (at 22%, for one
      amount in four on a two-rate bill) goes into the note's rounding
      (``Arrotondamento``), as for advances and debit notes.

    ``already_credited`` are the notes already issued on this invoice — credit
    and debit notes, discarded ones excluded. With them the note never takes
    the sum of the notes past the invoice: not in money, not at any rate (in
    taxable or in VAT), not on any line (see :func:`credit_balance`). Without
    them it is measured against the invoice alone, as before 0.12.0.

    ``document_type`` defaults to the invoice's family: TD08 for a simplified
    invoice (TD07), TD04 otherwise. Amounts on the note are positive — the
    type makes it a credit — and the note cites the invoice
    (``DatiFattureCollegate``), dated not before it. The bollo is not copied:
    it was due on the invoice and is not refunded by the note.

    :raises ValidationError: a note to credit, a non-credit type, both
        ``amount`` and ``lines``, a line or quantity that is not there, an
        amount over what is left, a partial amount on an invoice with ritenuta
        or cassa, or a history that does not belong to the invoice.
    """
    if invoice.document_type.corrects_an_earlier_document:
        raise ValidationError(
            "Si storna una fattura, non una nota di credito o di debito: per "
            "annullare una nota di credito si emette una nuova fattura")
    if document_type is None:
        document_type = (DocumentType.SIMPLIFIED_CREDIT_NOTE if invoice.document_type.is_simplified
                         else DocumentType.CREDIT_NOTE)
    if not document_type.is_credit_note:
        raise ValidationError(f"{document_type.value} non è un tipo di nota di credito")
    if amount is not None and lines is not None:
        raise ValidationError("Nota di credito: indicare l'importo OPPURE le righe, non entrambi")

    history = list(already_credited)
    balance = credit_balance(invoice, history)
    if history and balance.fully_credited:
        raise ValidationError(
            f"Nota di credito: la fattura {invoice.number} è già stornata per intero")

    from .i18n import locale_for_country, translate

    locale = locale_for_country(invoice.seller.country_code)
    causale = (reason or "").strip() or translate(
        "doc.credit_note_causale", locale, number=invoice.number,
        date=f"{invoice.date:%d/%m/%Y}")
    base: dict[str, Any] = {
        "number": number, "date": date,
        "seller": copy.deepcopy(invoice.seller), "buyer": copy.deepcopy(invoice.buyer),
        "document_type": document_type, "currency": invoice.currency,
        "transmission_format": invoice.transmission_format,
        "recipient_code": invoice.recipient_code, "recipient_pec": invoice.recipient_pec,
        "split_payment": invoice.split_payment, "exigibility": invoice.exigibility,
        "buyer_reference": invoice.buyer_reference, "causale": causale,
        "references": [DocumentReference("invoice", invoice.number, invoice.date)],
    }

    if lines is None and amount is None:
        if not history:
            return Invoice(
                lines=copy.deepcopy(invoice.lines),
                allowances_charges=copy.deepcopy(invoice.allowances_charges),
                funds=copy.deepcopy(invoice.funds),
                withholdings=copy.deepcopy(invoice.withholdings),
                rounding=invoice.rounding,
                **base,
            )
        if _rest_by_lines(invoice, history):
            lines = {lb.index: lb.remaining_quantity for lb in balance.lines
                     if lb.remaining_quantity > 0}
        else:
            amount = balance.total

    if lines is not None:
        wanted = {int(i): D(q) for i, q in lines.items()}
        if not wanted:
            raise ValidationError("Nota di credito: nessuna riga indicata")
        credited: list[LineItem] = []
        for index, qty in sorted(wanted.items()):
            if not 0 <= index < len(invoice.lines):
                raise ValidationError(f"Nota di credito: la riga {index + 1} non esiste")
            original = invoice.lines[index]
            if original.quantity <= 0:
                raise ValidationError(
                    f"Nota di credito: la riga {index + 1} è già una riga di reso")
            left = balance.lines[index]
            if not Decimal("0") < qty <= left.remaining_quantity:
                raise ValidationError(
                    f"Nota di credito: quantità {qty} per la riga {index + 1} "
                    f"fuori da (0, {left.remaining_quantity}]")
            credited.append(_credited_line(original, qty, left, locale))
        everything = _rest_by_lines(invoice, history) and all(
            wanted.get(lb.index, Decimal("0")) == lb.remaining_quantity
            for lb in balance.lines if lb.remaining_quantity > 0)
        note = _fit_lines(Invoice(lines=credited, **base), balance, everything, locale)
        _within(note, balance)
        return note

    gross = q2(D(amount))
    if invoice.withholdings or invoice.funds:
        raise ValidationError(
            "Storno parziale per importo di una fattura con ritenuta o cassa "
            "previdenziale: l'importo da solo non dice come ripartirle — indicare "
            "le righe da stornare (lines=)")
    if any(s.taxable + s.tax < 0 for s in invoice.vat_summary()):
        raise ValidationError(
            "Nota di credito: la fattura ha un riepilogo IVA negativo — indicare "
            "le righe da stornare (lines=)")
    if gross <= 0:
        raise ValidationError("Nota di credito: l'importo deve essere positivo")
    if gross > balance.total:
        what = "il residuo stornabile" if history else "il totale IVA inclusa"
        raise ValidationError(
            f"Nota di credito: {gross} supera {what} della fattura ({balance.total})")
    buckets = [r for r in balance.rates if r.gross > 0]
    if not buckets:
        raise ValidationError("Nota di credito: la fattura non ha importi da stornare")
    shares = _allocate_cents(gross, [r.gross for r in buckets])
    note_lines = []
    for bucket, share in zip(buckets, shares, strict=True):
        if share <= 0:
            continue
        net = _net_within(share, bucket)
        if net <= 0:
            continue
        rate = f"{bucket.vat_rate.normalize():f}"
        label = causale if len(buckets) == 1 else f"{causale} — {rate}%"
        reason_text = next((s.exemption_reason for s in invoice.vat_summary()
                            if _bucket_key(s.vat_rate, s.nature)
                            == _bucket_key(bucket.vat_rate, bucket.nature)), None)
        note_lines.append(LineItem(
            description=label, quantity=Decimal("1"), unit_price=net,
            vat_rate=bucket.vat_rate, nature=bucket.nature,
            exemption_reason=reason_text if bucket.nature else None,
        ))
    if not note_lines:
        raise ValidationError(
            f"Nota di credito: {gross} è troppo poco per stornare imponibile a qualunque aliquota")
    note = _settle(Invoice(lines=note_lines, **base), gross)
    _within(note, balance)
    return note


def _fit_lines(note: Invoice, balance: CreditBalance, everything: bool, locale: str) -> Invoice:
    """Una nota per righe che non storna un centesimo di IVA mai addebitato.

    Ogni documento calcola la sua IVA sul suo imponibile, e le note parziali di
    una stessa aliquota, arrotondate ciascuna per conto suo, possono arrivare
    all'ultima con un centesimo d'imposta in più di quello che resta. Allora
    l'imponibile dell'ultima riga di quell'aliquota scende dei centesimi che
    servono (uno sconto di riga) e i soldi restano quelli: la differenza va
    nell'arrotondamento. La nota restituisce ciò che le righe valgono — mai
    oltre il residuo — e, quando storna tutto ciò che resta, esattamente il
    residuo.
    """
    from .i18n import translate

    natural = note.total_document()
    for summary in note.vat_summary():
        left = balance.rate(summary.vat_rate, summary.nature)
        if left is None or summary.nature is not None or summary.tax <= left.tax:
            continue
        factor = summary.vat_rate / Decimal("100")
        allowed = min(summary.taxable, ((left.tax + Decimal("0.005")) / factor)
                      .quantize(CENTS, rounding=ROUND_FLOOR))
        while allowed > 0 and q2(allowed * factor) > left.tax:
            allowed -= CENTS
        cut = summary.taxable - allowed
        line = next(ln for ln in reversed(note.lines)
                    if _bucket_key(ln.vat_rate, ln.nature) == _bucket_key(summary.vat_rate,
                                                                          summary.nature))
        line.discounts.append(AllowanceCharge(cut, reason=translate("doc.discount", locale)))
    target = balance.total if everything else min(natural, balance.total)
    return _settle(note, target)


def _credited_line(original: LineItem, quantity: Decimal, left: LineBalance,
                   locale: str) -> LineItem:
    """``quantity`` of ``original``, priced so that the line's credits add up to the line.

    Each credit takes the line's net in proportion to the *cumulative*
    quantity credited, minus what earlier credits already took. Scaling the
    discount of every partial credit on its own drifts: 3 × 0,335 is 1,01 on
    the invoice and 0,34 + 0,34 + 0,34 = 1,02 on the notes. The cent of
    difference becomes a line discount (or surcharge) on this credit, so price
    and quantity stay the invoice's own and the next credit still recognises
    the line.
    """
    from .i18n import translate

    line = copy.deepcopy(original)
    line.quantity = quantity
    ratio = quantity / original.quantity
    for discount in line.discounts:
        discount.amount = q2(discount.amount * ratio)
    target = q2(original.total * (left.credited_quantity + quantity) / original.quantity) \
        - left.credited_net
    if target < 0:
        raise ValidationError(
            f"Nota di credito: la riga {left.index + 1} è già stornata oltre la sua parte: "
            "stornarla per importo")
    drift = line.total - target
    if drift > 0:
        line.discounts.append(AllowanceCharge(drift, reason=translate("doc.discount", locale)))
    elif drift < 0:
        line.discounts.append(AllowanceCharge(-drift, is_charge=True,
                                              reason=translate("doc.surcharge", locale)))
    return line


# ── status ───────────────────────────────────────────────────────────────

S = DocumentStatus
_TRANSITIONS: dict[DocumentKind, dict[DocumentStatus, frozenset[DocumentStatus]]] = {
    DocumentKind.QUOTE: {
        S.DRAFT: frozenset({S.SENT, S.ACCEPTED, S.REJECTED, S.CONVERTED, S.CANCELLED}),
        S.SENT: frozenset({S.DRAFT, S.ACCEPTED, S.REJECTED, S.EXPIRED, S.CONVERTED, S.CANCELLED}),
        S.ACCEPTED: frozenset({S.CONVERTED, S.CANCELLED}),
        S.EXPIRED: frozenset({S.SENT, S.CANCELLED}),
        S.REJECTED: frozenset(),
        S.CONVERTED: frozenset(),
        S.CANCELLED: frozenset(),
    },
    DocumentKind.PROFORMA: {
        S.ISSUED: frozenset({S.CONVERTED, S.CANCELLED}),
        S.CONVERTED: frozenset(),
        S.CANCELLED: frozenset(),
    },
    DocumentKind.DELIVERY_NOTE: {
        S.ISSUED: frozenset({S.INVOICED, S.CANCELLED}),
        S.INVOICED: frozenset(),
        S.CANCELLED: frozenset(),
    },
}
del S


def _kind(kind: DocumentKind | str) -> DocumentKind:
    return member(DocumentKind, kind, "Documento")


def _status(status: DocumentStatus | str) -> DocumentStatus:
    return member(DocumentStatus, status, "Stato del documento")


def initial_status(kind: DocumentKind | str) -> DocumentStatus:
    """The status a new commercial document starts in.

    A quote starts as a draft (it can still change); a pro forma and a DDT are
    issued the moment they exist — a DDT that travelled with goods cannot go
    back to being a draft.
    """
    kind = _kind(kind)
    if kind.is_fiscal:
        raise ValueError(f"{kind.value}: lo stato di un documento fiscale lo dà SdI")
    return DocumentStatus.DRAFT if kind is DocumentKind.QUOTE else DocumentStatus.ISSUED


def next_statuses(kind: DocumentKind | str, current: DocumentStatus | str) -> frozenset[DocumentStatus]:
    """Where a document of ``kind`` can go from ``current``. Empty = final."""
    table = _TRANSITIONS.get(_kind(kind), {})
    return table.get(_status(current), frozenset())


def can_transition(kind: DocumentKind | str, current: DocumentStatus | str,
                   target: DocumentStatus | str) -> bool:
    """Il documento può passare da ``current`` a ``target``."""

    return _status(target) in next_statuses(kind, current)


def transition(kind: DocumentKind | str, current: DocumentStatus | str,
               target: DocumentStatus | str) -> DocumentStatus:
    """``target``, or :class:`~einvoice.errors.IllegalTransition` saying why not."""
    if not can_transition(kind, current, target):
        allowed = ", ".join(sorted(s.value for s in next_statuses(kind, current))) or "nessuno"
        raise IllegalTransition(
            f"{_kind(kind).value}: da '{_status(current).value}' non si passa a "
            f"'{_status(target).value}' (ammessi: {allowed})")
    return _status(target)


def document_kind(document: object) -> DocumentKind:
    """The :class:`DocumentKind` of any document this package models."""
    if isinstance(document, Invoice):
        if document.document_type.is_credit_note:
            return DocumentKind.CREDIT_NOTE
        if document.document_type.is_debit_note:
            return DocumentKind.DEBIT_NOTE
        return DocumentKind.INVOICE
    kind = getattr(document, "kind", None)
    if isinstance(kind, DocumentKind):
        return kind
    raise TypeError(f"{type(document).__name__} non è un documento di einvoice")

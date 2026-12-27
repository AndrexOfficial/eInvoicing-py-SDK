"""Una fattura scritta in cXML (``InvoiceDetailRequest``): ciò che è uguale per ogni rete.

Fonti, lette il 2026-12-26: https://xml.cxml.org/current/cXMLReferenceGuide.pdf (1.2.072, capitolo 15) e le
DTD 1.2.020 e 1.2.046 in https://xml.cxml.org/schemas/cXML/. Ciò che cambia fra SAP e Coupa sta in
``_cxml_networks``, gli ordini e gli importi delle righe in ``_cxml_rows``.

* Ciò che ha un campo va nel suo campo. Ciò che si legge soltanto va nei commenti, in inglese.
* Ciò che cambia quanto si deve, e un campo non ce l'ha, ferma il documento: un solo errore elenca tutto.
* Il telefono non si manda: cXML lo vuole diviso in paese, prefisso e numero.
* Ogni riga è un ``InvoiceDetailItem``: il modello non distingue un servizio da un bene.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from ...countries import profile_for
from ...enums import VatNature
from ...errors import ValidationError
from ...formats.fatturapa import legal_reference_on
from ...models import BankAccount, DocumentReference, Invoice, LineItem, Party, Payment
from ...money import fmt2, fmt_price, fmt_quantity
from ...units import unit_code
from ._cxml_envelope import Part, child
from ._cxml_rows import Group, InvoiceOptions, Row, attached, midnight, numbered, placed, rows_of
from ._invoice_rows import account_number, cited, payment_note, pays_everything, pointed, stamp_note, unsaid

__all__ = ["LANGUAGE", "InvoiceWriter", "TaxLine"]

#: La lingua dichiarata per i testi: cXML la pretende e il modello non la dice.
LANGUAGE = "en"
#: Il nome della tassa e la sua ``category``, per il sistema d'imposta di chi emette.
_TAXES = {"VAT": ("VAT", "vat"), "GST": ("GST", "gst"), "STT": ("Sales tax", "sales")}


@dataclass(frozen=True)
class TaxLine:
    """Un imponibile e la sua imposta."""

    taxable: Decimal
    tax: Decimal
    rate: Decimal
    nature: VatNature | None = None
    #: Perché l'imposta non c'è.
    reason: str = ""
    #: Quando è avvenuta l'operazione, se non è la data della fattura.
    supplied: str = ""


def _listed(numbers: Sequence[int]) -> str:
    return f"{'Riga' if len(numbers) == 1 else 'Righe'} {', '.join(map(str, numbers))}"


class InvoiceWriter:
    """Scrive una fattura. Una rete riscrive i metodi di ciò che vuole in un altro modo."""

    #: Il nome della rete, nei messaggi, e la versione della DTD.
    name = ""
    version = ""
    #: Ciò che segue il nome di un file nel suo ``Content-ID``.
    cid_suffix = ""
    #: Ciò che dice in più chi non ha un ordine né un contratto da citare.
    orphan_hint = ""

    def __init__(self, invoice: Invoice, options: InvoiceOptions) -> None:
        self.invoice, self.options = invoice, options
        self.country = invoice.seller.country_code.upper()
        self.sign = -1 if invoice.document_type.is_credit_note else 1
        self.rows = rows_of(invoice)
        self.placed = placed(invoice, self.rows, options)
        self.originals = cited(invoice, "invoice")
        self.files: tuple[Part, ...] = attached(invoice.attachments, self.cid_suffix)
        self.tax_name, self.tax_category = _TAXES.get(profile_for(self.country).tax_scheme, _TAXES["VAT"])
        self._units = {unit.strip().casefold(): code for unit, code in options.units.items()}

    # ── la richiesta ───────────────────────────────────────────────────

    def request(self) -> ET.Element:
        """L'``InvoiceDetailRequest``.

        :raises ValidationError: ciò che manca al documento e ciò che cXML non sa dire, tutto insieme.
        """
        problems = self.problems()
        if problems:
            raise ValidationError(f"{self.name}: questo documento non si può scrivere in cXML. {' '.join(problems)}")
        request = ET.Element("InvoiceDetailRequest")
        self._header(request)
        for group in self.placed.groups:
            order = child(request, "InvoiceDetailOrder")
            self._order_info(child(order, "InvoiceDetailOrderInfo"), group)
            for row in group.rows:
                self._item(order, row)
        self._summary(child(request, "InvoiceDetailSummary"))
        return request

    # ── ciò che ferma il documento ─────────────────────────────────────

    def problems(self) -> list[str]:
        """Perché il documento non si scrive: una frase per motivo."""
        lost = ", ".join(label for label, present in self.unsaid() if present)
        return [*self._type_problems(), *([f"Nessuna pagina dice come si scrivono: {lost}."] if lost else []),
                *self._order_problems(), *self._unit_problems()]

    def unsaid(self) -> list[tuple[str, bool]]:
        """Ciò che cambia quanto si deve, o chi lo deve, e che non ha un campo pubblicato."""
        return [*unsaid(self.invoice), ("cassa previdenziale", bool(self.invoice.funds))]

    def _type_problems(self) -> list[str]:
        kind = self.invoice.document_type
        if self.invoice.issued_by_buyer:
            return ["Lo emette il cliente, e sulla rete scrive il fornitore."]
        if kind.is_simplified:
            return ["Una fattura semplificata non porta i dati del cliente che servono qui."]
        if kind.uncl1001 == "386":
            return ["cXML non ha un tipo per un acconto: arriverebbe come la fattura dell'ordine."]
        if not kind.corrects_an_earlier_document:
            return []
        found = []
        if len(self.originals) != 1:
            found.append("Serve la fattura che rettifica, una sola: "
                         "DocumentReference(kind=\"invoice\", doc_id=…, date=…).")
        if self.invoice.total_document() < 0:
            found.append("Gli importi di una nota si scrivono positivi: il verso lo dà il tipo di documento.")
        return found

    def _order_problems(self) -> list[str]:
        found, spot, knob = [], self.placed, self.options.order_line_data
        if spot.orphans:
            found.append(f"{_listed(spot.orphans)}: manca l'ordine o il contratto del cliente, "
                         "DocumentReference(kind=\"order\", doc_id=…). Un contratto che vale sempre si scrive in "
                         f"extra['contract'].{self.orphan_hint}")
        if spot.crowded:
            found.append(f"{_listed(spot.crowded)}: rispondono a più di un ordine o contratto. In ogni "
                         "DocumentReference line_numbers dice quali righe riguarda.")
        if spot.unmatched:
            found.append(f"{_listed(spot.unmatched)}: manca il numero della riga dell'ordine. Si scrive in "
                         f"LineItem.management_data, ManagementData(\"{knob}\", text=\"10\"); se la fattura ha le "
                         "stesse righe dell'ordine basta extra['same_order_lines']=True.")
        return found

    def _unit_problems(self) -> list[str]:
        unknown = [row.number for row in self.rows if not self._unit(row.line)]
        return [f"{_listed(unknown)}: l'unità di misura non ha un codice UN/ECE. Quella dell'ordine si indica in "
                "extra['units'], per esempio {\"pz\": \"EA\"}."] if unknown else []

    def _unit(self, line: LineItem) -> str | None:
        words = (line.unit_of_measure or "").strip()
        return self._units.get(words.casefold()) or unit_code(words, self.country)

    # ── testata ────────────────────────────────────────────────────────

    def _header(self, request: ET.Element) -> None:
        header = child(request, "InvoiceDetailRequestHeader", invoiceID=self.invoice.number, purpose=self.purpose(),
                       operation="new", invoiceDate=self.midnight(self.invoice.date), invoiceOrigin="supplier")
        child(header, "InvoiceDetailHeaderIndicator")
        child(header, "InvoiceDetailLineIndicator", **self.line_indicators())
        self._partners(header)
        if self.invoice.document_type.corrects_an_earlier_document:
            self._original(header, self.originals[0])
        if (days := self.days_to_pay()) is not None:
            child(header, "PaymentTerm", payInNumberOfDays=days)
        if (period := self.period()) is not None:
            child(header, "Period", startDate=self.midnight(period[0]), endDate=self.midnight(period[1]))
        self._comments(header, self._notes(), self.files)
        for name, value in {**self.own_extrinsics(), **self.options.extrinsics}.items():
            if value:
                child(header, "Extrinsic", value, name=name)

    def purpose(self) -> str:
        """Che documento è."""
        return "standard"

    def line_indicators(self) -> dict[str, str]:
        """Che cosa dicono le righe da sole."""
        return {"isTaxInLine": "yes"}

    def own_extrinsics(self) -> dict[str, str]:
        """I dati in più che la rete vuole sempre."""
        return {}

    def period(self) -> tuple[date, date] | None:
        """Il periodo di tutta la fattura, dove la rete ha un campo per dirlo."""
        return None

    def midnight(self, day: date) -> str:
        return midnight(day, self.country)

    def _partners(self, header: ET.Element) -> None:
        raise NotImplementedError

    def _original(self, header: ET.Element, original: DocumentReference) -> None:
        raise NotImplementedError

    def _order_info(self, info: ET.Element, group: Group) -> None:
        raise NotImplementedError

    def _partner(self, header: ET.Element, role: str, party: Party, ids: Mapping[str, str | None], *,
                 address_id: str = "") -> None:
        """Una parte, col suo ruolo e i suoi identificativi."""
        partner = child(header, "InvoicePartner")
        contact = child(partner, "Contact", role=role, addressID=address_id)
        child(contact, "Name", party.display_name(), lang=LANGUAGE)
        address, postal = party.postal_address, child(contact, "PostalAddress")
        country = profile_for(address.country)
        for name, value in (("DeliverTo", party.contact_name), ("Street", address.street), ("City", address.city),
                            ("State", address.province), ("PostalCode", address.postcode)):
            if value or name in ("Street", "City"):
                child(postal, name, value or "")
        child(postal, "Country", country.name if country.code else address.country,
              isoCountryCode=address.country.upper())
        if party.email:
            child(contact, "Email", party.email, name="default")
        for domain, identifier in ids.items():
            if identifier:
                child(partner, "IdReference", identifier=identifier, domain=domain)

    # ── ciò che si legge e basta ───────────────────────────────────────

    def _comments(self, parent: ET.Element, notes: Iterable[str], files: Iterable[Part] = ()) -> None:
        said, files = "\n".join(note.strip() for note in notes if note.strip()), tuple(files)
        if said or files:
            comments = child(parent, "Comments", said or None, lang=LANGUAGE)
            for file in files:
                child(child(comments, "Attachment"), "URL", f"cid:{file.content_id}")

    def _notes(self) -> list[str]:
        invoice = self.invoice
        notes = [invoice.causale or ""]
        if invoice.buyer_reference:
            notes.append(f"Buyer reference: {invoice.buyer_reference}")
        if not invoice.document_type.corrects_an_earlier_document:
            notes += [pointed("Related invoice", ref) for ref in invoice.references if ref.kind == "invoice"]
        notes += [pointed("Delivery note", reference) for reference in self.loose_delivery_notes()]
        payments = invoice.payments
        notes += [self._payment_note(payment, f"Payment {n}" if len(payments) > 1 else "Payment")
                  for n, payment in enumerate(payments, start=1)]
        return [*notes, self.stamp_note()]

    def stamp_note(self) -> str:
        """Il bollo, dove la rete non ha un campo per dirlo."""
        return stamp_note(self.invoice)

    def loose_delivery_notes(self) -> list[DocumentReference]:
        """I DDT che non hanno un campo."""
        return [reference for reference in self.invoice.references if reference.kind == "ddt"]

    def _payment_note(self, payment: Payment, label: str) -> str:
        """Ciò che un pagamento dice e che non sta in un campo."""
        written = {"amount"} if pays_everything(self.invoice, payment) else set()
        if self.days_to_pay() is not None:
            written.add("due")
        account, field = payment.account, self.account()
        if account is not None and field is not None and account_number(field) == account_number(account):
            written |= {"account", "bic", "holder", "bank"}
        return payment_note(label, payment, self.invoice.currency, written)

    def account(self) -> BankAccount | None:
        """Il conto su cui si paga, dove la rete ha un campo per dirlo."""
        return None

    def days_to_pay(self) -> int | None:
        """Entro quanti giorni si paga, se la scadenza è una sola, vale per tutto e non è già passata."""
        payments = self.invoice.payments
        due = payments[0].due_date if payments and pays_everything(self.invoice, payments[0]) else None
        days = (due - self.invoice.date).days if due is not None else -1
        return days if days >= 0 else None

    # ── righe ──────────────────────────────────────────────────────────

    def _item(self, order: ET.Element, row: Row) -> None:
        line = row.line
        item = child(order, "InvoiceDetailItem", invoiceLineNumber=row.number,
                     quantity=fmt_quantity(row.quantity, minimum=0))
        child(item, "UnitOfMeasure", self._unit(line))
        self._money(child(item, "UnitPrice"), row.price, unit=True)
        article = child(item, "InvoiceDetailItemReference", lineNumber=numbered(row, self.options) or row.number)
        written = self._article(article, line)
        self._amount(item, "SubtotalAmount", row.subtotal)
        if self.line_indicators().get("isTaxInLine"):
            reason = self._reason(line.nature, line.exemption_reason) if not line.vat_rate else ""
            self._tax(item, row.tax, [TaxLine(row.total, row.tax, line.vat_rate, line.nature, reason,
                                              self.supply_day(row.number))])
        self._row_totals(item, row)
        self._comments(item, self._row_notes(line, written))

    def _article(self, article: ET.Element, line: LineItem) -> set[str]:
        """L'articolo. Restituisce i codici che hanno trovato un campo."""
        raise NotImplementedError

    def _row_totals(self, item: ET.Element, row: Row) -> None:
        """Ciò che una riga dice dopo l'imposta."""

    def _row_notes(self, line: LineItem, written: set[str]) -> list[str]:
        notes = [f"{code.kind}: {code.value}" for code in line.all_article_codes() if code.value not in written]
        knob = self.options.order_line_data.casefold()
        for data in line.management_data:
            if data.kind.strip().casefold() != knob:
                notes += [value if value == name else f"{name}: {value}" for name, value in data.as_attributes()]
        if self.period() is None and (line.period_start or line.period_end):
            notes.append("Period:" + "".join(f" {word} {day.isoformat()}" for word, day in (
                ("from", line.period_start), ("to", line.period_end)) if day))
        return notes

    def supply_day(self, number: int) -> str:
        """Quando è avvenuta l'operazione di una riga: la data del suo DDT, se è uno e non è quella della
        fattura."""
        days = {reference.date for reference in cited(self.invoice, "ddt", number)}
        day = days.pop() if len(days) == 1 else None
        return self.midnight(day) if day is not None and day != self.invoice.date else ""

    def common_supply_day(self) -> str:
        """La data dell'operazione, se è la stessa per tutte le righe."""
        days = {self.supply_day(row.number) for row in self.rows}
        return days.pop() if len(days) == 1 else ""

    # ── importi ────────────────────────────────────────────────────────

    def _summary(self, summary: ET.Element) -> None:
        invoice = self.invoice
        subtotal = sum((row.subtotal for row in self.rows), Decimal("0"))
        tax = self.sign * invoice.tax_total() + 0
        self._amount(summary, "SubtotalAmount", subtotal)
        self._tax(summary, tax, self.breakdown())
        self._amount(summary, "GrossAmount", subtotal + tax)
        self._document_adjustments(summary)
        self._amount(summary, "NetAmount", self.sign * invoice.total_document() + 0)
        self._amount(summary, "DueAmount", self.sign * invoice.total_payable() + 0)

    def breakdown(self) -> list[TaxLine]:
        """L'imposta del riepilogo divisa per aliquota, dove la rete la vuole."""
        return []

    def _document_adjustments(self, summary: ET.Element) -> None:
        """Gli sconti e le maggiorazioni della testata, e i totali che ne seguono."""

    def tax_attributes(self, tax: TaxLine) -> dict[str, str]:
        """Che imposta è."""
        return {"purpose": "tax", "category": self.tax_category, "percentageRate": f"{tax.rate.normalize():f}"}

    def _reason(self, nature: VatNature | None, reason: str | None) -> str:
        """Il motivo di un'aliquota a zero, con la legge in vigore alla data della fattura."""
        words = reason or (nature.default_exemption_reason if nature else None)
        return legal_reference_on(words, nature, self.invoice.date) or ""

    def _tax(self, parent: ET.Element, amount: Decimal, lines: Iterable[TaxLine]) -> None:
        tax = child(parent, "Tax")
        self._money(tax, amount)
        child(tax, "Description", self.tax_name, lang=LANGUAGE)
        for line in lines:
            detail = child(tax, "TaxDetail", **self.tax_attributes(line))
            self._amount(detail, "TaxableAmount", line.taxable)
            self._amount(detail, "TaxAmount", line.tax)
            if line.reason:
                child(detail, "Description", line.reason, lang=LANGUAGE)

    def _amount(self, parent: ET.Element, name: str, amount: Decimal) -> None:
        self._money(child(parent, name), amount)

    def _money(self, parent: ET.Element, amount: Decimal, *, unit: bool = False) -> None:
        """Un importo. Il prezzo di un'unità tiene i decimali che ha."""
        child(parent, "Money", fmt_price(amount) if unit else fmt2(amount), currency=self.invoice.currency)

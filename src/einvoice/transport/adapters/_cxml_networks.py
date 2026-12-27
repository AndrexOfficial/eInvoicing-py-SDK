"""La fattura cXML come la vogliono SAP Business Network e Coupa.

**SAP** (DTD 1.2.046), da
https://help.sap.com/doc/225179e7ec894118bc1d97cc28b66d15/2608/en-US/cxmlSolutions.pdf, letto il 2026-12-26:

* L'ordine e il contratto si citano col loro numero (``OrderIDInfo``, ``MasterAgreementIDInfo``).
* Note di credito e di debito sono a righe. Una nota di debito è sempre una variazione di prezzo; una di credito
  lo è se ``variation`` è uno sconto contrattuale, altrimenti varia le quantità. Le note di credito con
  termini di pagamento sono respinte.
* La partita IVA del fornitore è obbligatoria, quella del cliente negli scambi intracomunitari
  (``Extrinsic``).
* ``taxPointDate`` serve se l'operazione non è del giorno della fattura: è la data del DDT.
* Il bollo sta in ``stampDuty``. Ritenute, esigibilità dell'IVA e scissione dei pagamenti hanno un campo nella
  pagina di SAP, e il loro nome in cXML non è pubblicato
  (https://help.sap.com/doc/f7c0cc0c04ec41dab2828da0f3766dfc/2605/en-US/ANInvoicingGuide_2.pdf, «Tax Invoicing in
  Italy»).

**Coupa** (DTD 1.2.020), dalle pagine sotto
https://docs.coupa.com/en/supplier-documentation/coupa-for-suppliers/supplier-integration-resources/, lette il
2026-12-26:

* Il numero dell'ordine e quello del contratto stanno in ``DocumentReference/@payloadID``.
* Una nota di credito cita la fattura originale nello stesso modo, e in due campi ``CustomFields``.
* Il prezzo negativo con la quantità positiva è di
  https://docs.coupa.com/en/supplier-documentation/coupa-for-suppliers/the-coupa-supplier-portal-or-csp/features-and-processes-in-the-coupa-supplier-portal/invoices/create-or-edit-an-invoice-in-the-csp.
* Sconti e maggiorazioni non hanno un campo in questa versione: si manda il prezzo già scontato.
* Un'aliquota a zero è ``VAT Exempt``, col motivo.
* ™, ® e © non sono ammessi: la pagina sui caratteri speciali dice come si scrivono.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import replace
from datetime import date
from decimal import Decimal

from ...countries import profile_for
from ...formats.en16931 import item_codes, tax_category
from ...models import AllowanceCharge, BankAccount, DocumentReference, Invoice, LineItem, Party
from ...money import fmt2, q2
from ...variations import VariationReason
from ._cxml_document import LANGUAGE, InvoiceWriter, TaxLine
from ._cxml_envelope import child
from ._cxml_rows import Group, InvoiceOptions, Row
from ._invoice_rows import account_number, cited, common_period, is_iban

__all__ = ["CoupaWriter", "SapWriter"]

#: Il dominio con cui SAP chiama l'identificativo fiscale, per sistema d'imposta.
_TAX_DOMAINS = {"VAT": "vatID", "GST": "gstID", "STT": "federalTaxID"}
#: Le categorie EN 16931 di ciò che è esente. Le altre a zero sono imponibili ad aliquota zero.
_EXEMPT = ("E", "G", "K")
#: ``Description``: «1000 characters».
_LONGEST_DESCRIPTION = 1000
_PLAIN = str.maketrans({"™": "(TM)", "®": "(R)", "©": "(C)"})


class SapWriter(InvoiceWriter):
    """SAP Business Network (Ariba)."""

    name = "SAP Business Network"
    version = "1.2.046"
    cid_suffix = "@einvoice"
    orphan_hint = " Se il cliente accetta fatture senza un ordine: extra['without_order']=True."

    def problems(self) -> list[str]:
        found = super().problems()
        if self.invoice.allowances_charges and len(self.invoice.vat_summary()) > 1:
            found.append("Con sconti o maggiorazioni di testata e più aliquote non si vede quale riga paga quale "
                         "imposta: vanno portati sulle righe.")
        if any(len(row.line.description) > _LONGEST_DESCRIPTION for row in self.rows):
            found.append(f"La descrizione di una riga supera i {_LONGEST_DESCRIPTION} caratteri.")
        return found

    def purpose(self) -> str:
        kind = self.invoice.document_type
        return ("lineLevelCreditMemo" if kind.is_credit_note
                else "lineLevelDebitMemo" if kind.is_debit_note else "standard")

    def line_indicators(self) -> dict[str, str]:
        kind = self.invoice.document_type
        price = kind.is_debit_note or (
            kind.is_credit_note and self.invoice.variation is VariationReason.CONTRACTUAL_DISCOUNT)
        # Uno sconto di testata cambia l'imposta di tutte le righe: l'imposta sta allora in testata.
        return {"isTaxInLine": "" if self.invoice.allowances_charges else "yes",
                "isPriceAdjustmentInLine": "yes" if price else ""}

    def own_extrinsics(self) -> dict[str, str]:
        seller, groups = self.invoice.seller, self.placed.groups
        source = ("PurchaseOrder" if any(group.order for group in groups)
                  else "Contract" if any(group.contract for group in groups) else "NoOrderInformation")
        return {"supplierVatID": self._vat_id(seller), "buyerVatID": self._vat_id(self.invoice.buyer),
                "supplierCommercialIdentifier": seller.registration_number or "",
                "invoiceSourceDocument": source,
                "netTermInformation": self.invoice.payment_terms_note or ""}

    def period(self) -> tuple[date, date] | None:
        return common_period(self.invoice)

    def days_to_pay(self) -> int | None:
        return None if self.invoice.document_type.is_credit_note else super().days_to_pay()

    def account(self) -> BankAccount | None:
        accounts = {account_number(payment.account): payment.account
                    for payment in self.invoice.payments if payment.account}
        return next(iter(accounts.values())) if len(accounts) == 1 else None

    def stamp_note(self) -> str:
        return ""

    def _header(self, request: ET.Element) -> None:
        super()._header(request)
        if self.invoice.stamp_duty:
            duty = child(request[0], "Extrinsic", name="stampDuty")
            child(duty, "Money", fmt2(self.invoice.stamp_duty), currency="EUR")

    # ── le parti e i documenti citati ──────────────────────────────────

    @staticmethod
    def _tax_domain(party: Party) -> str:
        return _TAX_DOMAINS.get(profile_for(party.country_code).tax_scheme, "vatID")

    def _vat_id(self, party: Party) -> str:
        return (party.tax_company_id() or "") if self._tax_domain(party) == "vatID" else ""

    def _partners(self, header: ET.Element) -> None:
        seller, buyer = self.invoice.seller, self.invoice.buyer
        self._partner(header, "from", seller, {self._tax_domain(seller): seller.tax_company_id()})
        self._partner(header, "soldTo", buyer, {self._tax_domain(buyer): buyer.tax_company_id()})
        self._partner(header, "billTo", buyer, {}, address_id=self.options.bill_to)
        self._partner(header, "remitTo", seller, {}, address_id=self.options.remit_to)
        account = self.account()
        if account is not None:
            bank, number = child(header, "InvoicePartner"), account_number(account)
            contact = child(bank, "Contact", role="wireReceivingBank")
            child(contact, "Name", account.bank_name or account.bic or "Bank", lang=LANGUAGE)
            for domain, value in (("swiftID", account.bic),
                                  ("ibanID" if is_iban(number) else "accountID", number),
                                  ("accountName", account.holder)):
                if value:
                    child(bank, "IdReference", identifier=value, domain=domain)

    def _day(self, reference: DocumentReference) -> str:
        return self.midnight(reference.date) if reference.date else ""

    def _original(self, header: ET.Element, original: DocumentReference) -> None:
        child(header, "InvoiceIDInfo", invoiceID=original.doc_id, invoiceDate=self._day(original))

    def _order_info(self, info: ET.Element, group: Group) -> None:
        contract, order = group.contract, group.order
        if contract is not None:
            child(info, "MasterAgreementIDInfo", agreementID=contract.doc_id, agreementDate=self._day(contract))
        if order is not None:
            child(info, "OrderIDInfo", orderID=order.doc_id, orderDate=self._day(order))
        if contract is None and order is None:
            child(info, "OrderIDInfo").set("orderID", "")

    def loose_delivery_notes(self) -> list[DocumentReference]:
        """Una riga ha posto per un DDT: con più d'uno si leggono tutti nei commenti."""
        several = any(len(cited(self.invoice, "ddt", row.number)) > 1 for row in self.rows)
        return super().loose_delivery_notes() if several else []

    # ── righe e importi ────────────────────────────────────────────────

    def _article(self, article: ET.Element, line: LineItem) -> set[str]:
        codes = item_codes(line)
        if codes.seller or codes.buyer:
            item = child(article, "ItemID")
            child(item, "SupplierPartID", codes.seller or "")
            if codes.buyer:
                child(item, "BuyerPartID", codes.buyer)
        child(article, "Description", line.description, lang=LANGUAGE)
        if codes.gtin:
            industry = child(article, "InvoiceDetailItemReferenceIndustry")
            child(child(industry, "InvoiceDetailItemReferenceRetail"), "EANID", codes.gtin)
        return {code for code in (codes.seller, codes.buyer, codes.gtin) if code}

    def _row_totals(self, item: ET.Element, row: Row) -> None:
        notes = cited(self.invoice, "ddt", row.number)
        if len(notes) == 1:
            child(item, "ShipNoticeIDInfo", shipNoticeID=notes[0].doc_id, shipNoticeDate=self._day(notes[0]))
        # Con l'imposta in testata gli importi della riga restano senza.
        tax = row.tax if self.line_indicators()["isTaxInLine"] else Decimal("0")
        self._amount(item, "GrossAmount", row.subtotal + tax)
        percents = row.line.discount_percentages()
        self._modifications(item, "InvoiceItemModifications", zip(row.line.discounts, percents, strict=True))
        self._changes(item, row.charges, row.allowances, row.total)
        self._amount(item, "NetAmount", row.total + tax)

    def breakdown(self) -> list[TaxLine]:
        return [TaxLine(self.sign * part.taxable + 0, self.sign * part.tax + 0, part.vat_rate, part.nature,
                        "" if part.vat_rate else self._reason(part.nature, part.exemption_reason),
                        self.common_supply_day()) for part in self.invoice.vat_summary()]

    def _document_adjustments(self, summary: ET.Element) -> None:
        changes = self.invoice.allowances_charges
        self._modifications(summary, "InvoiceHeaderModifications", ((change, None) for change in changes))
        charges = sum((row.charges for row in self.rows), Decimal("0")) + self.sign * self.invoice.charge_total()
        allowances = (sum((row.allowances for row in self.rows), Decimal("0"))
                      + self.sign * self.invoice.allowance_total())
        self._changes(summary, charges, allowances, self.sign * self.invoice.taxable_total() + 0)

    def _changes(self, parent: ET.Element, charges: Decimal, allowances: Decimal, total: Decimal) -> None:
        if charges:
            self._amount(parent, "TotalCharges", charges)
        if allowances:
            self._amount(parent, "TotalAllowances", allowances)
        self._amount(parent, "TotalAmountWithoutTax", total)

    def _modifications(self, parent: ET.Element, name: str,
                       changes: Iterable[tuple[AllowanceCharge, Decimal | None]]) -> None:
        """Gli sconti e le maggiorazioni, uno per uno, col motivo o la percentuale."""
        found = list(changes)
        modifications = child(parent, name) if found else parent
        for change, percent in found:
            modification, kind = child(modifications, "Modification"), "Charge" if change.is_charge else "Allowance"
            amount = self.sign * q2(change.amount) + 0
            if change.is_charge:
                self._money(child(modification, "AdditionalCost"), amount)
            else:
                self._amount(child(modification, "AdditionalDeduction"), "DeductionAmount", amount)
            words = change.reason or (f"{percent.normalize():f}%" if percent is not None else kind)
            child(child(modification, "ModificationDetail", name=kind), "Description", words, lang=LANGUAGE)

    def tax_attributes(self, tax: TaxLine) -> dict[str, str]:
        zero = "exempt" if tax_category(tax.rate, tax.nature) in _EXEMPT else "zeroRated"
        return {**super().tax_attributes(tax), "taxPointDate": tax.supplied, "exemptDetail": "" if tax.rate else zero}


class CoupaWriter(InvoiceWriter):
    """Coupa, sull'istanza di un cliente."""

    name = "Coupa"
    version = "1.2.020"

    def __init__(self, invoice: Invoice, options: InvoiceOptions) -> None:
        # «Each invoice must be backed by a purchase order or a contract.»
        super().__init__(invoice, replace(options, without_order=False))
        profile = profile_for(self.country)
        #: Coupa vuole gli importi anche nella valuta del paese di chi emette, dove il paese è noto.
        self.home_currency = profile.currency_hint if profile.code else ""

    def request(self) -> ET.Element:
        request = super().request()
        for element in request.iter():
            if element.text:
                element.text = element.text.translate(_PLAIN)
        return request

    def unsaid(self) -> list[tuple[str, bool]]:
        return [*super().unsaid(),
                ("sconti o maggiorazioni di riga (va messo il prezzo già scontato)",
                 any(row.line.discounts for row in self.rows)),
                ("sconti o maggiorazioni di testata", bool(self.invoice.allowances_charges))]

    def problems(self) -> list[str]:
        invoice, found = self.invoice, super().problems()
        kind = invoice.document_type
        if kind.is_debit_note:
            found.append("Coupa non descrive una nota di debito: serve una fattura.")
        if kind.is_credit_note and len(self.originals) == 1 and self.originals[0].date is None:
            found.append("Della fattura rettificata serve anche la data: DocumentReference(…, date=…).")
        if kind.is_credit_note and not (invoice.causale or "").strip():
            found.append("Serve il motivo della nota di credito: Invoice.causale.")
        if self.home_currency not in ("", invoice.currency) and invoice.tax_total():
            found.append("La valuta non è quella del paese di chi emette: Coupa vuole l'imposta anche in quella, e il "
                         "cambio il documento non lo dice.")
        return found

    def purpose(self) -> str:
        return "creditMemo" if self.invoice.document_type.is_credit_note else "standard"

    def own_extrinsics(self) -> dict[str, str]:
        invoice, days = self.invoice, self.days_to_pay()
        due = invoice.payments[0].due_date if days is not None else None
        return {"DueDate": self.midnight(due) if due else "", "DateOfSupply": self.common_supply_day(),
                "ExchangeRate": "1.00" if self.home_currency == invoice.currency else "",
                "CreditReason": (invoice.causale or "") if invoice.document_type.is_credit_note else ""}

    def _notes(self) -> list[str]:
        return [*super()._notes(), self.invoice.payment_terms_note or ""]

    def _header(self, request: ET.Element) -> None:
        super()._header(request)
        header = request[0]
        if self.invoice.document_type.is_credit_note:
            original = self.originals[0]
            day = self.midnight(original.date) if original.date else ""
            for field, value in (("original_invoice_date", day), ("original_invoice", original.doc_id)):
                custom = child(header, "Extrinsic", name="CustomFields")
                reference = child(custom, "IdReference", identifier=field, domain="CustomField")
                child(reference, "Description", value, lang=LANGUAGE)

    def _tax_ids(self, party: Party) -> dict[str, str | None]:
        """Prefisso e numero, come negli esempi: ``IT`` e ``IT10987654321``."""
        number = party.tax_company_id()
        prefix = number[:2] if number and number[:2].isalpha() else party.country_code.upper()
        return {"taxPrefix": prefix, "taxNumber": number} if number else {}

    def _partners(self, header: ET.Element) -> None:
        seller, buyer = self.invoice.seller, self.invoice.buyer
        self._partner(header, "soldTo", buyer, {})
        self._partner(header, "billTo", buyer, self._tax_ids(buyer), address_id=self.options.bill_to)
        self._partner(header, "remitTo", seller, self._tax_ids(seller), address_id=self.options.remit_to)

    def _original(self, header: ET.Element, original: DocumentReference) -> None:
        child(header, "DocumentReference", payloadID=original.doc_id)

    def _order_info(self, info: ET.Element, group: Group) -> None:
        for name, reference, attribute in (("OrderReference", group.order, "orderDate"),
                                           ("MasterAgreementReference", group.contract, "agreementDate")):
            if reference is not None:
                day = self.midnight(reference.date) if reference.date else ""
                cites = child(info, name, **{attribute: day})
                child(cites, "DocumentReference", payloadID=reference.doc_id)

    def _article(self, article: ET.Element, line: LineItem) -> set[str]:
        seller = item_codes(line).seller
        if seller:
            child(child(article, "ItemID"), "SupplierPartID", seller)
        child(article, "Description", line.description, lang=LANGUAGE)
        return {seller} if seller else set()

    def _summary(self, summary: ET.Element) -> None:
        super()._summary(summary)
        if self.home_currency == self.invoice.currency:
            for money in summary.iter("Money"):
                money.set("alternateAmount", money.text or "")
                money.set("alternateCurrency", self.home_currency)

    def tax_attributes(self, tax: TaxLine) -> dict[str, str]:
        attributes = super().tax_attributes(tax)
        return attributes if tax.rate else {**attributes, "category": "VAT Exempt"}

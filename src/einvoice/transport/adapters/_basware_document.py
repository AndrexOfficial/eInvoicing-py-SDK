"""Una fattura nel «Basware Invoice JSON», versione 3 della Network API.

Fonte, letta il 2026-12-26 nella copia della pagina ufficiale:
https://web.archive.org/web/20250117085442/https://network-developer.basware.com/api/ («API for Invoices v3»,
«Topics», «Release notes»).

* Ciò che ha un campo va nel suo campo. Ciò che si legge soltanto va nelle note, in inglese.
* Ciò che cambia quanto si deve, e un campo non ce l'ha, ferma il documento: un solo errore elenca tutto.
* Gli importi di una nota di credito sono positivi, come nell'esempio pubblicato: il verso lo dà
  ``documentType``.
* Il destinatario è l'indirizzo che il cliente ha dichiarato. Senza, vale la sua partita IVA europea.
* Un identificativo porta il suo ``schemeId`` solo quando si sa qual è: con uno sbagliato la rete rifiuta
  (``Error.004.0013``). Ogni parte ne vuole almeno uno: chi non ha numeri si identifica con l'indirizzo.
* La percentuale di uno sconto si legge nel motivo: la pagina non dice se il campo vuole 10 o 0,10.
* La fattura che una nota rettifica sta nel suo campo e anche nella nota: di quel campo la pagina dice «i.e.
  bumid», e chi riceve conosce il numero.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from ...countries import EU_COUNTRIES
from ...enums import VatNature
from ...errors import ProviderConfigError, ValidationError
from ...formats.base import xml_text
from ...formats.en16931 import (
    CODICE_FISCALE_SCHEME,
    item_attributes,
    item_codes,
    line_allowances,
    line_unit,
    tax_category,
    vat_breakdown,
)
from ...formats.fatturapa import legal_reference_on
from ...models import BankAccount, Invoice, LineItem, Party
from ...money import D, fmt_price, q2
from ._cxml_envelope import Part
from ._cxml_rows import attached
from ._invoice_rows import (
    account_number,
    cited,
    common_period,
    is_iban,
    line_taxes,
    order_line,
    payment_note,
    pays_everything,
    pointed,
    stamp_note,
    unsaid,
)

__all__ = ["ISO6523", "DocumentOptions", "address_of", "document_of", "files_of"]

#: Lo schema degli indirizzi ISO 6523, quelli di Peppol compresi: ``0088:5060407170008``.
ISO6523 = "ISO6523-ACTORID-UPIS"
_ICD = re.compile(r"[0-9]{4}")
_PEPPOL_ID = re.compile(r"[0-9]{4}:.+")
#: I file che la rete prende (``Error.004.0005``).
_FILES = ("csv", "doc", "docx", "htm", "html", "jpeg", "jpg", "odt", "pdf", "png", "ppt", "pptx", "rtf", "tif",
          "tiff", "txt", "xls", "xlsx", "xml", "zip")
#: Il tipo di un documento che per Basware è una fattura come le altre: si legge nella nota (UNCL 1001).
_KINDS = {"383": "Debit note", "386": "Advance payment invoice"}
#: UNCL 4461, «Instrument not defined».
_NO_MEANS = "1"

_ENDPOINTS = ("receiveFrom", "replyTo")
_CHOICES = {
    "printingPreference": ("PrintingAllowed", "PrintingAlways", "NoPrinting"),
    "recipientNotificationPreference": ("EmailWithLoginLink", "EmailWithSecuredLink", "EmailWithContent",
                                        "NotificationViaThirdParty"),
}
_PREFERENCES = (*_ENDPOINTS, "sendToServiceProvider", *_CHOICES, "isConsumerRecipient")


# ── ciò che la fattura non dice ────────────────────────────────────────────


def _preferences(given: Any, name: str) -> dict[str, Any]:
    """``processingPreference`` come la scrive chi integra, controllata campo per campo."""
    where = f"{name}: extra['processing_preference']"
    if not isinstance(given, Mapping):
        raise ProviderConfigError(f"{where} vuole un dizionario")
    for knob, value in given.items():
        if knob not in _PREFERENCES:
            raise ProviderConfigError(f"{where} non ha '{knob}'. Campi: {', '.join(_PREFERENCES)}. Il destinatario "
                                      "viene dal cliente: Party.endpoint_id")
        if knob in _ENDPOINTS:
            good = isinstance(value, Mapping) and bool(value.get("id")) and set(value) <= {"id", "schemeId"}
            wanted = "{'id': …, 'schemeId': …}"
        elif knob in _CHOICES:
            good, wanted = value in _CHOICES[knob], f"uno fra {', '.join(_CHOICES[knob])}"
        elif knob == "isConsumerRecipient":
            good, wanted = isinstance(value, bool), "True o False"
        else:
            good, wanted = isinstance(value, str) and bool(value.strip()), "un testo"
        if not good:
            raise ProviderConfigError(f"{where}['{knob}'] vuole {wanted}")
    if {"printingPreference", "sendToServiceProvider"} <= set(given):
        raise ProviderConfigError(f"{where}: Basware ammette uno solo fra printingPreference e sendToServiceProvider")
    return dict(given)


@dataclass(frozen=True)
class DocumentOptions:
    """Ciò che il cliente o la rete vuole e che una fattura non dice: chi integra lo scrive in ``extra``."""

    #: ``processingPreference`` oltre al destinatario, coi nomi dei campi di Basware.
    preferences: Mapping[str, Any] = field(default_factory=dict)
    #: Il ``ManagementData`` che porta il numero della riga dell'ordine.
    order_line_data: str = "ORDER-LINE"
    #: Le righe della fattura hanno gli stessi numeri di quelle dell'ordine.
    same_order_lines: bool = False

    @classmethod
    def read(cls, extra: Mapping[str, Any], name: str) -> DocumentOptions:
        """Le opzioni scritte in ``extra``.

        :raises ProviderConfigError: una ha la forma sbagliata.
        """
        same = extra.get("same_order_lines") or False
        if not isinstance(same, bool):
            raise ProviderConfigError(f"{name}: extra['same_order_lines'] vuole True o False")
        return cls(_preferences(extra.get("processing_preference") or {}, name),
                   str(extra.get("order_line_data") or cls.order_line_data).strip(), same)


# ── indirizzi e identificativi ─────────────────────────────────────────────


def _vat_id(party: Party) -> dict[str, str] | None:
    """La partita IVA, dove ha uno schema suo: quella europea e quella norvegese."""
    country, number = party.country_code.upper(), party.vat_number or ""
    if number and country in EU_COUNTRIES:
        return {"id": party.tax_company_id() or "", "schemeId": "VAT"}
    digits = "".join(filter(str.isdigit, number))
    return {"id": f"NO{digits}MVA", "schemeId": "NO:VAT"} if country == "NO" and len(digits) == 9 else None


def address_of(party: Party) -> dict[str, str] | None:
    """L'indirizzo elettronico di una parte: quello che ha dichiarato, o la sua partita IVA."""
    declared, scheme = (party.endpoint_id or "").strip(), (party.endpoint_scheme or "").strip()
    if not declared:
        return _vat_id(party)
    if _ICD.fullmatch(scheme):
        return {"id": declared if declared.startswith(f"{scheme}:") else f"{scheme}:{declared}", "schemeId": ISO6523}
    if not scheme:
        return {"id": declared, "schemeId": ISO6523} if _PEPPOL_ID.fullmatch(declared) else {"id": declared}
    return {"id": declared, "schemeId": "EMAIL-RFC2822" if scheme.upper() == "EM" else scheme}


def _identifications(party: Party) -> list[dict[str, str]]:
    """I numeri di una parte: partita IVA, codice fiscale, registro delle imprese."""
    vat, code, register = _vat_id(party), party.normalized_tax_code(), party.legal_id_scheme()
    found = [vat] if vat else [{"id": party.tax_company_id() or ""}] if party.vat_number else []
    if code:
        found.append({"id": f"{CODICE_FISCALE_SCHEME}:{code}", "schemeId": ISO6523}
                     if party.country_code.upper() == "IT" else {"id": code})
    if register:
        found.append({"id": f"{register}:{''.join((party.registration_number or '').split())}", "schemeId": ISO6523})
    return found


# ── il documento ───────────────────────────────────────────────────────────


def files_of(invoice: Invoice) -> tuple[Part, ...]:
    """Gli allegati, coi nomi che le intestazioni di Basware ammettono."""
    return attached(invoice.attachments)


def document_of(invoice: Invoice, options: DocumentOptions) -> dict[str, Any]:
    """La fattura nel JSON di Basware, senza ``clientToken`` e ``fileRefs``.

    :raises ValidationError: ciò che manca al documento e ciò che quel JSON non sa dire, tutto insieme.
    """
    return _Writer(invoice, options).document()


def _filled(value: Any) -> Any:
    """``value`` senza i campi vuoti: lo schema non ha un valore nullo."""
    if isinstance(value, Mapping):
        return {name: inner for name, raw in value.items() if (inner := _filled(raw)) not in (None, "", {}, [])}
    if isinstance(value, (list, tuple)):
        return [inner for raw in value if (inner := _filled(raw)) not in (None, "", {}, [])]
    return xml_text(value).strip() if isinstance(value, str) else value


def _day(value: date | None) -> str:
    return value.isoformat() if value else ""


def _why(is_charge: bool, reason: str | None, percent: str | None = None) -> str:
    words = (reason or "").strip() or ("Charge" if is_charge else "Discount")
    return f"{words} {percent}%" if percent and "%" not in words else words


class _Writer:
    """Scrive una fattura."""

    def __init__(self, invoice: Invoice, options: DocumentOptions) -> None:
        self.invoice, self.options, self.currency = invoice, options, invoice.currency
        self.sender = options.preferences.get("receiveFrom") or address_of(invoice.seller)
        self.recipient = address_of(invoice.buyer)
        self.orders, self.deliveries = cited(invoice, "order"), cited(invoice, "ddt")
        self.period = common_period(invoice)
        self.breakdown = vat_breakdown(invoice)

    def document(self) -> dict[str, Any]:
        problems = self._problems()
        if problems:
            raise ValidationError(f"basware: questo documento non si può scrivere nel loro JSON. {' '.join(problems)}")
        found: dict[str, Any] = _filled({
            "documentType": "CreditNote" if self.invoice.document_type.is_credit_note else "Invoice",
            "processingPreference": {"sendTo": self.recipient, "receiveFrom": self.sender, **self.options.preferences},
            "data": self._data(),
        })
        return found

    # ── ciò che ferma il documento ─────────────────────────────────────

    def _problems(self) -> list[str]:
        """Perché il documento non si scrive: una frase per motivo."""
        invoice, kind, found = self.invoice, self.invoice.document_type, []
        if invoice.issued_by_buyer:
            found.append("Lo emette il cliente, e sulla rete scrive il fornitore.")
        if kind.is_simplified:
            found.append("Una fattura semplificata non porta i dati del cliente che servono qui.")
        elif kind.is_credit_note and invoice.total_document() < 0:
            found.append("Gli importi di una nota si scrivono positivi: il verso lo dà il tipo di documento.")
        if lost := ", ".join(label for label, present in unsaid(invoice) if present):
            found.append(f"Nessun campo dice: {lost}.")
        if self.recipient is None:
            found.append("Manca l'indirizzo elettronico del cliente: Party.endpoint_id ed endpoint_scheme, come li ha "
                         "dati lui («0088», «GLN», «DUNS»…).")
        if self.sender is None:
            found.append("Manca l'indirizzo elettronico di chi emette: Party.endpoint_id ed endpoint_scheme, o "
                         "'receiveFrom' in extra['processing_preference'].")
        strange = [str(number) for number, file in enumerate(files_of(invoice), start=1)
                   if file.filename.rpartition(".")[2].lower() not in _FILES]
        if strange:
            found.append(f"La rete non prende il formato degli allegati {', '.join(strange)}. Ammessi: "
                         f"{', '.join(_FILES)}.")
        return found

    # ── testata ────────────────────────────────────────────────────────

    def _data(self) -> dict[str, Any]:
        invoice = self.invoice
        originals = cited(invoice, "invoice")
        order, original, delivery = (found[0] if len(found) == 1 else None
                                     for found in (self.orders, originals, self.deliveries))
        start, end = self.period or (None, None)
        return {
            "externalDocumentIdentifier": {"id": invoice.number},
            "issueDate": _day(invoice.date),
            "documentCurrencyCode": self.currency,
            "note": self._note(),
            "allowanceCharges": self._document_changes(),
            "isIssuedAgainstOrder": True if self.orders else None,
            "orderReference": order and {"id": order.doc_id, "issueDate": _day(order.date)},
            "contractDocumentReferences": [{"id": one.doc_id} for one in cited(invoice, "contract")],
            "additionalDocumentReference": original and {
                "id": original.doc_id, "issueDate": _day(original.date), "typeCode": "380"},
            "accountingSupplierParty": self._party(invoice.seller, self.sender),
            "accountingCustomerParty": self._party(invoice.buyer, self.recipient),
            "delivery": delivery and {
                "actualDeliveryDate": _day(delivery.date), "deliveryNoteReference": {"id": delivery.doc_id}},
            "paymentMeans": self._payment_means(),
            "paymentTerms": {"note": self._payment_terms()},
            "taxTotal": self._tax(invoice.tax_total(), [
                self._subtotal(part.taxable, part.tax, part.rate, part.category, part.reason)
                for part in self.breakdown]),
            "invoicePeriod": {"startDate": _day(start), "endDate": _day(end)},
            "legalMonetaryTotal": {"lineExtensionAmount": self._money(invoice.lines_total()),
                                   "payableAmount": self._money(invoice.total_payable())},
            "buyerReference": {"id": self._buyer_reference()},
            "documentLines": [self._line(number, line, tax) for number, (line, tax) in enumerate(
                zip(invoice.lines, line_taxes(invoice), strict=True), start=1)],
        }

    def _note(self) -> str:
        """Ciò che non ha un campo: di un documento citato, anche le righe che riguarda."""
        invoice = self.invoice
        notes = [invoice.causale or "", _KINDS.get(invoice.document_type.uncl1001, "")]
        notes += [pointed("Related invoice", one) for one in invoice.references if one.kind == "invoice"]
        for label, kind in (("Order", "order"), ("Delivery note", "ddt")):
            several = len(cited(invoice, kind)) > 1
            notes += [pointed(label, one) for one in invoice.references
                      if one.kind == kind and (several or one.line_numbers)]
        notes += [pointed("Contract", one) for one in invoice.references
                  if one.kind == "contract" and (one.date or one.line_numbers)]
        notes += [f"Attachment {number}: {file.description}" for number, file in enumerate(invoice.attachments, start=1)
                  if file.description]
        return "\n".join(note for note in (*notes, stamp_note(invoice)) if note.strip())

    def _buyer_reference(self) -> str:
        """Il riferimento del cliente. Su Peppol uno fra riferimento e ordine è obbligatorio
        (PEPPOL-EN16931-R003): senza, il numero della fattura, come nell'UBL del pacchetto."""
        given = self.invoice.buyer_reference or ""
        on_peppol = _PEPPOL_ID.fullmatch((self.recipient or {}).get("id", "")) is not None
        return self.invoice.number if on_peppol and not given and not self.orders else given

    def _party(self, party: Party, endpoint: Mapping[str, str] | None) -> dict[str, Any]:
        address, register = party.postal_address, party.legal_id_scheme()
        registered = "".join((party.registration_number or "").split()) if register else party.registration_number
        return {
            "endpoint": endpoint,
            "partyIdentifications": _identifications(party) or [endpoint],
            "partyName": party.display_name(),
            "postalAddress": {"addressLine": address.street, "cityName": address.city, "postalZone": address.postcode,
                              "countrySubentity": address.province, "countryId": address.country.upper()},
            "partyTaxScheme": {"company": {"id": party.tax_company_id()}},
            "partyLegalEntities": [{"registrationName": party.display_name(), "companyIdentifier": {
                "id": f"{register}:{registered}" if register else registered,
                "schemeId": ISO6523 if register else ""}}] if registered else [],
            "contact": {"name": party.contact_name, "telephone": party.phone,
                        "electronicMail": party.email or party.pec},
        }

    # ── pagamento ──────────────────────────────────────────────────────

    def _payment_means(self) -> dict[str, Any] | None:
        """Il primo pagamento: la rete ne ha uno solo."""
        if not self.invoice.payments:
            return None
        payment = self.invoice.payments[0]
        return {"paymentMeansCode": payment.means.uncl4461 if payment.means else _NO_MEANS,
                "paymentDueDate": _day(payment.due_date), "paymentReferenceMessage": self.invoice.number,
                "financialAccounts": [self._account(payment.account)] if payment.account else []}

    @staticmethod
    def _account(account: BankAccount) -> dict[str, Any]:
        number = account_number(account)
        return {"financialInstitutionName": account.bank_name, "financialInstitutionId": account.bic,
                "ids": [{"id": number, "schemeId": "IBAN" if is_iban(number) else ""}] if number else []}

    def _payment_terms(self) -> str:
        """Le condizioni, e ciò che ``paymentMeans`` non porta: le altre rate, l'intestatario, un acconto."""
        payments, notes = self.invoice.payments, [self.invoice.payment_terms_note or ""]
        for number, payment in enumerate(payments, start=1):
            written = {"due", "means", "account", "bic", "bank"} if number == 1 else set()
            if pays_everything(self.invoice, payment):
                written.add("amount")
            label = f"Payment {number}" if len(payments) > 1 else "Payment"
            notes.append(payment_note(label, payment, self.currency, written))
        return "\n".join(note for note in notes if note)

    # ── righe ──────────────────────────────────────────────────────────

    def _line(self, number: int, line: LineItem, tax: Decimal) -> dict[str, Any]:
        codes, (unit, unit_words) = item_codes(line), line_unit(line, self.invoice.issuer().country_code)
        category, wanted = tax_category(line.vat_rate, line.nature), self._order_line(number, line)
        reason = "" if line.vat_rate else legal_reference_on(line.exemption_reason, line.nature, self.invoice.date)
        delivered = {one.date for one in cited(self.invoice, "ddt", number)} if len(self.deliveries) > 1 else set()
        placed = {codes.seller, codes.buyer, *(value for _kind, value in codes.attributes)}
        facts = [*item_attributes(line, codes, unit_words),
                 *((code.kind, code.value) for code in line.all_article_codes() if code.value not in placed)]
        return {
            "id": str(number),
            "note": self._period_note(line),
            "quantity": {"amount": line.quantity, "unitCode": unit},
            "lineExtension": self._money(line.total),
            "item": {"descriptions": [{"description": line.description}], "name": " ".join(line.description.split()),
                     "taxPercent": line.vat_rate,
                     "sellersItem": {"id": codes.seller}, "buyersItem": {"id": codes.buyer}},
            "taxTotals": [self._tax(tax, [self._subtotal(line.total, tax, line.vat_rate, category, reason)])],
            "price": self._money(D(fmt_price(line.unit_price))),
            "delivery": {"actualDeliveryDate": _day(delivered.pop()) if len(delivered) == 1 else ""},
            "orderLineReference": wanted,
            "allowanceCharges": [
                {"chargeIndicator": change.is_charge, "allowanceChargeReason": _why(
                    change.is_charge, change.reason, change.percent), "amount": q2(change.amount)}
                for change in line_allowances(line)],
            "additionalItemProperties": [
                {"name": name, "value": value} for name, value in facts
                if not (wanted and name.strip().casefold() == self.options.order_line_data.casefold())],
        }

    def _order_line(self, number: int, line: LineItem) -> dict[str, str] | None:
        """La riga dell'ordine a cui risponde, se la fattura la dice e l'ordine è uno."""
        orders = cited(self.invoice, "order", number)
        wanted = order_line(line, self.options.order_line_data, number if self.options.same_order_lines else None)
        return {"lineId": str(wanted), "orderReference": orders[0].doc_id} if wanted and len(orders) == 1 else None

    def _period_note(self, line: LineItem) -> str:
        if self.period is not None or not (line.period_start or line.period_end):
            return ""
        return "Period:" + "".join(f" {word} {day.isoformat()}" for word, day in (
            ("from", line.period_start), ("to", line.period_end)) if day)

    # ── importi ────────────────────────────────────────────────────────

    def _money(self, amount: Decimal) -> dict[str, Any]:
        return {"currencyId": self.currency, "amount": amount}

    def _tax(self, amount: Decimal, parts: list[dict[str, Any]]) -> dict[str, Any]:
        return {**self._money(amount), "taxSubtotals": parts}

    def _subtotal(self, taxable: Decimal, tax: Decimal, rate: Decimal, category: str,
                  reason: str | None) -> dict[str, Any]:
        return {**self._money(tax), "percent": rate, "taxableAmount": q2(taxable),
                "taxCategory": {"id": category, "taxExemptionReason": reason}}

    def _document_changes(self) -> list[dict[str, Any]]:
        """Sconti e maggiorazioni di testata, casse previdenziali comprese, ognuno con la sua aliquota."""
        invoice = self.invoice
        natures: dict[Decimal, VatNature | None] = {}
        for part in invoice.vat_summary():
            natures.setdefault(part.vat_rate, part.nature)
        found = []
        for change in invoice.allowances_charges:
            rate = D(invoice.lines[0].vat_rate if change.vat_rate is None else change.vat_rate)
            found.append(self._change(change.is_charge, change.amount, _why(change.is_charge, change.reason), rate,
                                      tax_category(rate, natures.get(rate))))
        return found + [self._change(True, fund.amount, f"Cassa previdenziale {fund.kind}", fund.vat_rate,
                                     tax_category(fund.vat_rate, fund.nature)) for fund in invoice.funds]

    def _change(self, is_charge: bool, amount: Decimal, reason: str, rate: Decimal, category: str) -> dict[str, Any]:
        exempt = next((part.reason for part in self.breakdown if part.category == category and part.rate == rate), None)
        return {"chargeIndicator": is_charge, "allowanceChargeReason": reason, "amount": q2(amount),
                "taxCategories": [{"id": category, "percent": rate, "taxExemptionReason": exempt}]}

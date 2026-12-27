"""La fattura come la vuole Fatture in Cloud, e il confronto con quella che ne esce.

Fatture in Cloud non riceve una FatturaPA già pronta: riceve i dati e scrive lui
il file («Fatture in Cloud doesn't let you send your XML as-is to the SDI»,
https://developers.fattureincloud.it/docs/guides/externally-generated-xml/). Il
documento fiscale è il suo, quindi qui:

* ciò che la loro API non sa portare è rifiutato per nome, con che cosa fare
  (:func:`dropped`, :func:`require_portable`);
* il file scritto da Fatture in Cloud è confrontato con la fattura prima di
  mandarlo a SdI (:func:`differences`).

Il resto è diviso per argomento: le righe, gli sconti e i contributi in
:mod:`._fic_amounts`, gli elementi della FatturaPA che non hanno un campo loro in
:mod:`._fic_attributes`, le aliquote in :mod:`._fic_vat`.

Fonti, lette il 2026-12-27:
https://github.com/fattureincloud/openapi-fattureincloud (``models/schemas``),
https://developers.fattureincloud.it/docs/guides/invoice-creation/ e
https://developers.fattureincloud.it/docs/guides/e-invoice-management/; nel centro
assistenza (https://help-center.fattureincloud.it/help/articolo/) le pagine 306, 158,
221, 87, 224, 222 e 545 per i tipi di documento, 142 e 429 per il bollo, 88 per la
valuta, 94 per la numerazione, 159 per l'allegato.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import time
from pathlib import PurePosixPath
from typing import Any

from ..enums import DocumentType, WithholdingType
from ..errors import EInvoiceError, ValidationError
from ..models import Attachment, Invoice, SocialSecurityFund, TransportDetails, WithholdingTax
from ..money import q2
from ..parsing import compare_declared_totals, parse_fattura_xml
from ._fic_amounts import (
    Row,
    amount_text,
    fund_fields,
    item_rows,
    payment_amounts,
    percent_text,
    rounding_line,
    withholding_fields,
)
from ._fic_attributes import Attributes, attributes_of, missing
from ._fic_vat import id_for, pick_vat_type, vat_key

__all__ = ["DOCUMENT_TYPES", "country_of", "differences", "dropped", "issued_document", "pick_vat_type",
           "require_portable", "split_number", "vat_key"]

#: ``type`` di Fatture in Cloud per ``TipoDocumento``. Quelli diversi da TD01 e TD04 sono fatture, e il
#: codice va fra gli attributi avanzati. Gli altri non hanno un valore documentato.
DOCUMENT_TYPES = {DocumentType.CREDIT_NOTE: "credit_note", **{
    DocumentType(code): "invoice" for code in ("TD01", "TD02", "TD03", "TD05", "TD06", "TD24", "TD25", "TD26")}}
#: Il numero è un intero e il sezionale una stringa («eg. 107», «eg. "/FPA"»).
_NUMBER = re.compile(r"([1-9][0-9]{0,8})([^0-9].*)?", re.DOTALL)
#: ``original_document_type``: un solo riferimento, e di questi tipi.
_ORIGINALS = {"order": "ordine", "contract": "contratto"}
#: I riferimenti che si scrivono; ``ddt`` vuole la data.
_REFERENCES = frozenset({*_ORIGINALS, "invoice", "ddt"})
#: I file che si possono allegare.
_ATTACHABLE = frozenset(("pdf", "png", "gif", "jpg", "jpeg", "zip", "doc", "docx", "docm", "xls", "xlsx", "xlsm",
                         "xml"))
#: La fattura elettronica, allegato compreso, non può superare 5 MB, e nel file l'allegato cresce di un terzo.
_ATTACHMENT_MAX = 3_750_000
_ABSENT = "assente"


def split_number(number: str) -> tuple[int, str]:
    """``"107/FPA"`` → ``(107, "/FPA")``.

    :raises ValidationError: un numero che non comincia per un intero:
        Fatture in Cloud ne scriverebbe un altro.
    """
    found = _NUMBER.fullmatch(str(number).strip())
    if found is None:
        raise ValidationError(
            "Fatture in Cloud numera con un intero seguito da un sezionale, per esempio 107 oppure 107/FPA. Il numero "
            "di questa fattura è scritto in un altro modo e uscirebbe un altro numero: va cambiata la numerazione, "
            "oppure la fattura si invia con un altro intermediario.")
    return int(found[1]), found[2] or ""


# ── ciò che non si può portare ──────────────────────────────────────────────


def dropped(invoice: Invoice) -> list[str]:
    """Ciò che la fattura porta e che da qui non arriverebbe, per nome."""
    return [name for name, _ in _refusals(invoice)]


def _refusals(invoice: Invoice) -> list[tuple[str, str]]:
    """Che cosa non passa, e che cosa fare."""
    found = (
        (f"tipo documento {invoice.document_type.value}", _type_advice(invoice.document_type)),
        (f"valuta {invoice.currency}", "" if invoice.currency == "EUR" else
         "gli importi vanno in euro, e quello nell'altra valuta si può scrivere nella descrizione delle righe"),
        ("ritenuta", "" if withholding_fields(invoice) is not None else
         "passano una ritenuta d'acconto (RT01, RT02) e un'altra ritenuta (RT03, RT05, RT06), non l'Enasarco"),
        ("cassa previdenziale", "" if fund_fields(invoice) is not None else
         "passano una rivalsa INPS (TC22) e due casse, ognuna con l'importo che dà la sua percentuale"),
        ("allegati", _attachment_advice(invoice.attachments)),
        ("dati di trasporto", _transport_advice(invoice.transport)),
        ("documenti collegati", _reference_advice(invoice)),
        ("pagamenti con modalità diverse", "va indicata una sola modalità di pagamento per tutta la fattura"
         if len({p.means for p in invoice.payments}) > 1 else ""),
    )
    return [(name, advice) for name, advice in found if advice]


def _type_advice(kind: DocumentType) -> str:
    if kind in DOCUMENT_TYPES:
        return ""
    if kind.is_simplified:
        return "la fattura semplificata non è gestita, e va emessa in forma ordinaria"
    return "autofatture e integrazioni si preparano nel pannello di Fatture in Cloud, alla voce Autofatture"


def _attachment_advice(attachments: list[Attachment]) -> str:
    if len(attachments) > 1:
        return "se ne può mandare uno solo: più file si uniscono in un PDF o in uno ZIP"
    for attachment in attachments:
        if PurePosixPath(attachment.filename).suffix.lstrip(".").lower() not in _ATTACHABLE:
            return "il file deve essere un PDF, un'immagine PNG, GIF o JPG, uno ZIP, un XML o un documento Word o Excel"
        if len(attachment.content) > _ATTACHMENT_MAX:
            return "il file può arrivare a 3,7 MB, perché la fattura con il suo allegato non può superare 5 MB"
    return ""


def _transport_advice(transport: TransportDetails | None) -> str:
    """Gli attributi avanzati hanno il vettore, i colli, la causale, la resa e il giorno, non il resto."""
    if transport is None or not (
            transport.goods_appearance or transport.gross_weight is not None or transport.net_weight is not None
            or (transport.start is not None and transport.start.time().replace(microsecond=0) != time())):
        return ""
    return "aspetto dei beni, peso e ora di partenza non hanno un campo: vanno tolti, o scritti nella causale"


def _reference_advice(invoice: Invoice) -> str:
    if any(r.kind not in _REFERENCES for r in invoice.references):
        return "passano ordini, contratti, fatture e documenti di trasporto: gli altri vanno citati nella causale"
    if any(r.kind == "ddt" and r.date is None for r in invoice.references):
        return "ogni documento di trasporto deve avere la sua data"
    return ""


def require_portable(invoice: Invoice) -> None:
    """Ciò che si può dire della fattura senza chiedere niente a nessuno.

    :raises ValidationError: porta qualcosa che da qui si perderebbe, non dice
        come si paga, o ha un numero che Fatture in Cloud cambierebbe. I nomi di
        ciò che non passa sono quelli di :func:`dropped`.
    """
    lost = _refusals(invoice)
    if lost:
        advice = " ".join(f"{name[0].upper()}{name[1:]}: {what}." for name, what in lost)
        raise ValidationError(
            "Fatture in Cloud non riceve tutto ciò che questa fattura porta: la fattura emessa sarebbe un'altra. "
            f"{advice} In alternativa si invia con un intermediario che riceve il file già pronto, per esempio Aruba.")
    if not invoice.payments:
        raise ValidationError(
            "Fatture in Cloud chiede la modalità di pagamento per ogni fattura elettronica: "
            "indicarne una, per esempio il bonifico (MP05).")
    split_number(invoice.number)


# ── ciò che parte ───────────────────────────────────────────────────────────


def country_of(invoice: Invoice) -> str:
    """Il paese del cliente, in due lettere."""
    buyer = invoice.buyer
    return (buyer.address.country if buyer.address else buyer.country_code).upper()


def _entity(invoice: Invoice, country: str) -> dict[str, Any]:
    buyer, address = invoice.buyer, invoice.buyer.address
    code, pec = invoice.resolved_recipient()
    vat = f"{buyer.country_code}{buyer.normalized_vat()}" if buyer.vat_number else None
    entity: dict[str, Any] = {
        "name": buyer.display_name(), "vat_number": vat, "tax_code": buyer.tax_code,
        "address_street": address.street if address else None,
        "address_postal_code": address.postcode if address else None,
        "address_city": address.city if address else None,
        "address_province": address.province if address else None,
        "country": country, "certified_email": pec, "ei_code": code, "e_invoice": True}
    if buyer.first_name and buyer.last_name:
        entity.update(type="person", first_name=buyer.first_name, last_name=buyer.last_name)
    return entity


def _einvoice_data(invoice: Invoice, attributes: Attributes) -> dict[str, Any]:
    """``ei_data``: ciò che serve solo alla fattura elettronica. I riferimenti
    ci vanno quando non sono fra gli attributi avanzati, che li nasconderebbero."""
    first = invoice.payments[0]
    data: dict[str, Any] = {"payment_method": first.means.value, "vat_kind": invoice.resolved_exigibility()}
    if first.account is not None:
        data.update(bank_iban=first.account.iban, bank_name=first.account.bank_name,
                    bank_beneficiary=first.account.holder)
    for reference in () if attributes.body else invoice.references:
        day = reference.date.isoformat() if reference.date else None
        if reference.kind in _ORIGINALS:
            data.update(original_document_type=_ORIGINALS[reference.kind], od_number=reference.doc_id, od_date=day)
        else:
            data.update(invoice_number=reference.doc_id, invoice_date=day)
    return data


def _item(row: Row, vat_ids: Mapping[str, int]) -> dict[str, Any]:
    """Una voce di ``items_list``. ``discount``, ``not_taxable`` ed ``ei_raw`` ci sono solo quando servono."""
    line = row.line
    code = line.article_code if (line.article_code_type or "INTERNO") == "INTERNO" else None
    item: dict[str, Any] = {
        "name": line.description, "code": code, "qty": line.quantity, "measure": line.unit_of_measure,
        "net_price": line.unit_price, "vat": {"id": id_for(line, vat_ids), "value": line.vat_rate}}
    if row.discount is not None:
        item["discount"] = row.discount
    if row.not_taxable:
        item["not_taxable"] = True
    if row.attributes:
        item["ei_raw"] = {"DettaglioLinee": row.attributes}
    return item


def _extras(invoice: Invoice, attributes: Attributes, attachment_token: str | None) -> dict[str, Any]:
    """I campi che un documento senza bollo, ritenute, casse, attributi avanzati e allegati non porta."""
    extras: dict[str, Any] = {}
    if invoice.stamp_duty:
        extras["stamp_duty"] = q2(invoice.stamp_duty)
    extras |= {**(fund_fields(invoice) or {}), **(withholding_fields(invoice) or {})}
    if attributes.body:
        extras["ei_raw"] = {"FatturaElettronicaBody": attributes.body}
    if attachment_token is not None:
        extras["attachment_token"] = attachment_token
    return extras


def issued_document(invoice: Invoice, vat_ids: Mapping[str, int], country: str,
                    attributes: Attributes | None = None, *, plain: bool = False,
                    attachment_token: str | None = None) -> dict[str, Any]:
    """Il corpo di ``POST /c/{company_id}/issued_documents``.

    Gli importi sono :class:`~decimal.Decimal` e partono come numeri esatti
    (:func:`~einvoice.transport._http.json_bytes`). La somma dei pagamenti è ciò che il
    cliente deve: Fatture in Cloud rifiuta il documento quando il suo conto è un altro.

    ``attributes`` sono gli attributi avanzati (quelli della fattura, se mancano);
    ``plain`` è la forma senza niente da arrotondare di
    :func:`~einvoice.transport._fic_amounts.item_rows`; ``attachment_token`` è ciò
    che risponde il caricamento dell'allegato.

    :raises ValidationError: la fattura non passa da qui (:func:`require_portable`).
    """
    require_portable(invoice)
    number, numeration = split_number(invoice.number)
    if attributes is None:
        attributes = attributes_of(invoice)
    causali = attributes.causali
    return {"data": {
        "type": DOCUMENT_TYPES[invoice.document_type],
        "entity": _entity(invoice, country),
        "date": invoice.date.isoformat(), "number": number, "numeration": numeration,
        "visible_subject": causali[0] if causali else invoice.causale,
        "currency": {"id": invoice.currency},
        "items_list": [_item(row, vat_ids) for row in item_rows(invoice, attributes, plain=plain)],
        "payments_list": [
            {"amount": amount, "due_date": (p.due_date or invoice.date).isoformat(), "status": "not_paid"}
            for p, amount in zip(invoice.payments, payment_amounts(invoice), strict=True)],
        "use_split_payment": invoice.resolved_exigibility() == "S",
        "e_invoice": True,
        "ei_data": _einvoice_data(invoice, attributes),
        **_extras(invoice, attributes, attachment_token),
    }}


# ── il confronto con il file scritto ────────────────────────────────────────


def differences(invoice: Invoice, xml: bytes | str, *, seller: bool = True,
                attributes: Attributes | None = None) -> list[str]:
    """In che cosa la FatturaPA scritta da Fatture in Cloud non è questa fattura.

    Il cedente è l'azienda di ``company_id``: con quello di un'altra azienda la
    fattura uscirebbe a suo nome. ``seller=False`` non lo guarda. ``attributes``
    sono gli attributi avanzati mandati; quando mancano, quelli della fattura.

    Il riferimento normativo non si confronta: è quello dell'aliquota scelta.
    """
    wanted = attributes_of(invoice) if attributes is None else attributes
    try:
        written = parse_fattura_xml(xml)
        facts = [
            ("data", f"{invoice.date:%d/%m/%Y}", f"{written.date:%d/%m/%Y}"),
            ("totale", amount_text(invoice.total_document()), amount_text(written.total_document())),
            *_vat_facts(invoice, written), *_other_facts(invoice, written, seller=seller)]
        if _has_other_amounts(invoice):
            declared = compare_declared_totals(xml)["declared"]
            facts.append(("totale dichiarato", amount_text(invoice.total_document()),
                          amount_text(invoice.total_document() if declared is None else declared)))
        found = _type_difference(invoice, written)
        found += [f"{what} {there} invece di {ours}" for what, ours, there in facts if ours != there]
        if invoice.number.strip() != written.number.strip():
            found.append("numero diverso")
        if seller and invoice.seller.normalized_vat() != written.seller.normalized_vat():
            found.append("partita IVA del cedente di un'altra azienda")
        return found + _attachment_difference(invoice, written) + missing(wanted, xml)
    except (EInvoiceError, ValueError, ArithmeticError) as exc:
        return [f"il file non si legge ({exc})"]


def _type_difference(invoice: Invoice, written: Invoice) -> list[str]:
    """A una fattura (TD01) Fatture in Cloud dà il tipo predefinito nelle impostazioni dell'account, che può
    essere un altro: chi legge deve sapere dove guardare."""
    ours, there = invoice.document_type, written.document_type
    if ours is there:
        return []
    default = ours is DocumentType.INVOICE and DOCUMENT_TYPES.get(there) == "invoice"
    return [f"tipo documento {there.value} invece di {ours.value}" + (
        " (controllare la tipologia fattura predefinita nelle impostazioni di Fatture in Cloud)" if default else "")]


def _vat_facts(invoice: Invoice, written: Invoice) -> list[tuple[str, str, str]]:
    """Imponibile e imposta di ogni aliquota o natura, da una parte e dall'altra. L'arrotondamento del documento
    nel file è una riga."""
    line = rounding_line(invoice)
    ours = _vat_table(invoice if line is None else replace(invoice, lines=[*invoice.lines, line]))
    theirs = _vat_table(written)
    return [(f"riepilogo IVA {key}:", ours.get(key, "niente"), theirs.get(key, "niente"))
            for key in dict.fromkeys((*ours, *theirs))]


def _vat_table(invoice: Invoice) -> dict[str, str]:
    return {(s.nature.value if s.nature is not None else percent_text(s.vat_rate)):
            f"imponibile {amount_text(s.taxable)} e imposta {amount_text(s.tax)}" for s in invoice.vat_summary()}


def _has_other_amounts(invoice: Invoice) -> bool:
    """Se la fattura ha importi che non sono righe e IVA: allora si guarda anche il totale che il file dichiara."""
    return bool(invoice.stamp_duty or invoice.withholdings or invoice.funds or invoice.allowances_charges
                or invoice.rounding or any(line.discounts for line in invoice.lines))


def _other_facts(invoice: Invoice, written: Invoice, *, seller: bool) -> list[tuple[str, str, str]]:
    """Bollo, ritenute e casse, quando la fattura li porta. Ciò che il file ha in
    più non ferma l'invio: il bollo del regime forfettario lo aggiunge Fatture in
    Cloud."""
    facts: list[tuple[str, str, str]] = []
    if invoice.stamp_duty:
        facts.append(("bollo", amount_text(invoice.stamp_duty),
                      amount_text(written.stamp_duty) if written.stamp_duty else _ABSENT))
    if invoice.withholdings:
        facts.append(("ritenuta", _listed(_withholding_text(tax, seller=seller) for tax in invoice.withholdings),
                      _listed(_withholding_text(tax, seller=seller) for tax in written.withholdings)))
    if invoice.funds:
        based = all(fund.taxable is not None for fund in invoice.funds)
        facts.append(("cassa previdenziale", _listed(_fund_text(fund, based=based) for fund in invoice.funds),
                      _listed(_fund_text(fund, based=based) for fund in written.funds)))
    return facts


def _attachment_difference(invoice: Invoice, written: Invoice) -> list[str]:
    there = [attachment.content for attachment in written.attachments]
    if all(attachment.content in there for attachment in invoice.attachments):
        return []
    return ["l'allegato non è quello della fattura" if there else "senza l'allegato"]


def _listed(texts: Iterable[str]) -> str:
    return ", ".join(sorted(texts)) or _ABSENT


def _withholding_text(tax: WithholdingTax, *, seller: bool) -> str:
    """RT01 o RT02 lo decide chi emette: con un'azienda di prova non è quello della fattura."""
    income = tax.kind in (WithholdingType.NATURAL_PERSON, WithholdingType.LEGAL_PERSON)
    kind = "RT01 o RT02" if income and not seller else tax.kind.value
    return f"{kind} {percent_text(tax.rate)} di {amount_text(tax.amount)} con causale {tax.reason}"


def _fund_text(fund: SocialSecurityFund, *, based: bool) -> str:
    """Se il contributo è soggetto a ritenuta non è qui: lo scrive Fatture in Cloud, e l'importo della ritenuta si
    confronta già."""
    taxable = f" su {amount_text(fund.taxable)}" if based and fund.taxable is not None else ""
    vat = fund.nature.value if fund.nature is not None else percent_text(fund.vat_rate)
    return f"{fund.kind} {percent_text(fund.rate)} di {amount_text(fund.amount)}{taxable} con IVA {vat}"

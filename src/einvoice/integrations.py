"""Integrazioni e autofatture del ciclo passivo: i documenti che scrive chi compra.

Quando il debitore dell'IVA è il **cessionario** — reverse charge interno,
servizi o beni da un fornitore estero — la fattura ricevuta non porta l'imposta,
e chi l'ha ricevuta la «integra» trasmettendo a SdI un documento suo, che SdI
recapita solo a lui. Il cedente resta il fornitore; il cessionario è chi
trasmette. Qui quei documenti si costruiscono **dalla fattura ricevuta**, già
letta con :func:`~einvoice.parsing.parse_invoice`:

    from einvoice import parse_invoice
    from einvoice.integrations import integration_for, integration_deadline

    ricevuta = parse_invoice(xml_del_fornitore_tedesco)
    td17 = integration_for(ricevuta, "TD17", number="INT-7/2026",
                           received_on=date(2026, 3, 4), vat_rate="22")
    integration_deadline(td17)       # 15 aprile 2026

**Fonti** (rilette l'8 dicembre 2026): Agenzia delle Entrate, *Guida alla
compilazione delle fatture elettroniche e dell'esterometro*, versione 1.10 del
1° aprile 2025, schede TD16–TD20 e TD27; *Specifiche tecniche* FatturaPA
1.9.1, capitolo 3.2 e Appendice 1.

========  ============================  ==================================  ============
Tipo      Cedente                       ``Data`` del documento              Termine
========  ============================  ==================================  ============
TD16      italiano, fattura con N6.x    ricezione (o un giorno del mese)    —
TD17      estero (servizi)              ricezione se UE, effettuazione se   15 del mese
                                        extra UE, San Marino, Vaticano      successivo
TD18      UE (beni intracomunitari)     ricezione                           idem
TD19      estero (beni già in Italia)   ricezione se UE o San Marino,       idem
                                        effettuazione altrimenti
TD20      chi doveva fatturare          effettuazione dell'operazione       —
TD27      sé stesso                     effettuazione                       —
========  ============================  ==================================  ============

In ogni integrazione: le righe con l'**imponibile della fattura ricevuta** e
l'aliquota italiana che il cessionario applica (o la natura, se l'operazione
non è imponibile: N3.4, N3.5, N3.6, N4, N2.2); in ``DatiFattureCollegate`` gli
estremi della fattura ricevuta e, quando c'è, il suo identificativo SdI. Nel
TD16 la riga ripete la natura N6 della fattura ricevuta accanto all'aliquota —
l'unico tipo in cui SdI le accetta insieme (controllo 00401). Il termine del 15
del mese successivo è quello delle specifiche (3.2) per la comunicazione delle
operazioni con l'estero; per il TD16 la guida consiglia solo di trasmettere
entro la fine del mese della ``Data``, e :func:`integration_deadline` non
inventa un termine.

**Cosa resta al chiamante**: l'aliquota (o la categoria della riga, da cui
:func:`~einvoice.rates.rate_for` ricava quella italiana); la conversione in euro
di una fattura in valuta (``exchange_rate``: il pacchetto non sceglie il
cambio); la cassa previdenziale di una fattura ricevuta, che solleva invece di
sparire.
"""
from __future__ import annotations

import copy
from collections.abc import Iterable
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from .countries import EU_COUNTRIES
from .enums import DocumentType, VatNature
from .models import AllowanceCharge, DocumentReference, Invoice, LineItem, Party
from .money import D, q6
from .rates import rate_for

if TYPE_CHECKING:  # pragma: no cover
    from .models import Advisory

__all__ = [
    "INTEGRATION_TYPES", "INTEGRATIONS_VERIFIED_AS_OF", "integration_for",
    "regularization_self_invoice", "self_consumption_invoice", "integration_deadline",
    "integration_advisories",
]

#: Quando le regole sono state rilette sulla guida e sulle specifiche.
INTEGRATIONS_VERIFIED_AS_OF = date(2026, 12, 8)
#: I tipi che :func:`integration_for` costruisce.
INTEGRATION_TYPES = frozenset({"TD16", "TD17", "TD18", "TD19"})
#: I tipi che citano la fattura ricevuta in ``DatiFattureCollegate``.
_REFERENCING_TYPES = frozenset({"TD16", "TD17", "TD18", "TD19", "TD28"})
#: I tipi con il termine del 15 del mese successivo (specifiche 1.9.1, 3.2).
_FIFTEENTH_TYPES = frozenset({"TD17", "TD18", "TD19", "TD28"})
#: Le nature ammesse in un'autofattura TD20, per le due ipotesi della guida.
_TD20_FOREIGN_NATURES = frozenset({VatNature.NOT_SUBJECT_ART7, VatNature.NOT_TAXABLE})


def _is_eu_foreign(country: str) -> bool:
    return country in EU_COUNTRIES and country != "IT"


def _document_date(kind: str, seller_country: str, received_on: date | None,
                   operation_date: date | None) -> date:
    """La ``Data`` che la guida chiede per il tipo e il paese del cedente."""
    eu = _is_eu_foreign(seller_country)
    if kind in ("TD16", "TD18"):
        by_receipt = True
    elif kind == "TD17":
        by_receipt = eu
    else:  # TD19: anche San Marino integra la fattura ricevuta
        by_receipt = eu or seller_country == "SM"
    if by_receipt:
        if received_on is None:
            raise ValueError(
                f"{kind}: la Data è quella di ricezione della fattura (o un giorno del mese "
                "di ricezione): indicare received_on")
        return received_on
    if operation_date is None:
        raise ValueError(
            f"{kind} da un cedente {seller_country or '?'} è un'autofattura: la Data è "
            "quella di effettuazione dell'operazione, indicare operation_date")
    return operation_date


def _reference_id(value: str, what: str) -> str:
    text = (value or "").strip()
    if not text or len(text) > 20 or not all(" " <= ch <= "~" for ch in text):
        raise ValueError(
            f"{what} '{value}': IdDocumento ammette 1–20 caratteri ASCII stampabili; "
            "indicare reference_number")
    return text


def integration_for(
    received: Invoice,
    kind: DocumentType | str,
    *,
    number: str,
    received_on: date | None = None,
    operation_date: date | None = None,
    vat_rate: Decimal | int | str | None = None,
    nature: VatNature | None = None,
    buyer: Party | None = None,
    sdi_id: str | None = None,
    reference_number: str | None = None,
    exchange_rate: Decimal | int | str | None = None,
    causale: str | None = None,
) -> Invoice:
    """Il documento integrativo (TD16) o l'integrazione/autofattura (TD17,
    TD18, TD19) per una fattura ricevuta.

    ``vat_rate`` è l'aliquota italiana per tutte le righe; senza, si usa la
    categoria di ogni riga (``LineItem.category``). ``nature`` rende le righe
    non imponibili o esenti (aliquota 0): per esempio N3.5 per un esportatore
    abituale che usa il plafond. ``buyer`` sostituisce il cessionario letto dal
    file (di solito siamo noi, con il nostro codice destinatario).
    ``exchange_rate`` converte in euro una fattura in valuta: prezzi, sconti e
    maggiorazioni moltiplicati per il cambio.

    Solleva ``ValueError`` per ciò che renderebbe il documento sbagliato: il
    tipo che non corrisponde al paese del cedente (00473), il cessionario
    senza partita IVA italiana (00475), la data mancante, l'aliquota che non
    si sa, la cassa previdenziale (da comporre a mano: concorre all'imponibile
    e non ha una riga da copiare).
    """
    doc_type = DocumentType(kind)
    code = doc_type.value
    if code not in INTEGRATION_TYPES:
        raise ValueError(f"{code}: integration_for costruisce TD16, TD17, TD18 o TD19")
    seller = copy.deepcopy(received.seller)
    customer = copy.deepcopy(buyer if buyer is not None else received.buyer)
    seller_country = (seller.country_code or "").upper()
    if code == "TD16" and seller_country != "IT":
        raise ValueError("TD16 integra il reverse charge interno: il cedente è italiano. "
                         "Per un fornitore estero usare TD17, TD18 o TD19")
    if code != "TD16" and seller_country == "IT":
        raise ValueError(f"{code}: il cedente deve essere estero (SdI scarta con codice "
                         "00473). Per il reverse charge interno usare TD16")
    if code == "TD18" and not _is_eu_foreign(seller_country):
        raise ValueError(f"TD18 è l'acquisto intracomunitario di beni: il cedente deve "
                         f"essere di un altro paese UE, non {seller_country or '?'}")
    if (customer.country_code or "").upper() != "IT" or not customer.vat_number:
        raise ValueError(f"{code}: il cessionario che integra è italiano e con partita IVA "
                         "(SdI scarta con codice 00475)")
    if not seller.vat_number:
        raise ValueError(
            f"{code}: il cedente non ha un identificativo IVA. IdFiscaleIVA è obbligatorio: "
            "per un fornitore estero senza partita IVA indicare in vat_number un suo "
            "identificativo, che SdI non verifica")
    if received.funds:
        raise ValueError(f"{code}: la fattura ricevuta ha una cassa previdenziale, che "
                         "concorre all'imponibile: comporre l'integrazione a mano")
    if code == "TD16":
        if nature is not None:
            raise ValueError("TD16 integra l'IVA: le righe hanno un'aliquota, non una natura")
        if not any(ln.nature is not None and ln.nature.value.startswith("N6")
                   for ln in received.lines):
            raise ValueError("TD16: la fattura ricevuta non ha righe in inversione contabile "
                             "(natura N6.x)")
    if nature is not None and vat_rate is not None:
        raise ValueError("indicare vat_rate oppure nature, non entrambi")

    doc_date = _document_date(code, seller_country, received_on, operation_date)
    factor = D(exchange_rate) if exchange_rate is not None else None
    if factor is not None and factor <= 0:
        raise ValueError(f"exchange_rate {factor} non positivo")

    def convert(amount: Decimal) -> Decimal:
        return q6(amount * factor) if factor is not None else amount

    def italian(line: LineItem) -> tuple[Decimal, VatNature | None]:
        if nature is not None:
            return Decimal("0"), nature
        if vat_rate is not None:
            rate = D(vat_rate)
        elif line.category is not None and rate_for("IT", line.category) is not None:
            rate = D(rate_for("IT", line.category))
        else:
            raise ValueError(
                f"Riga '{line.description}': aliquota italiana non nota. Indicare vat_rate, "
                "la categoria della riga, oppure nature se non è imponibile")
        if rate <= 0:
            raise ValueError(f"aliquota {rate}: per un'operazione non imponibile o esente "
                             "indicare nature")
        # Only TD16 repeats the supplier's N6 code beside the rate.
        keep = (code == "TD16" and line.nature is not None
                and line.nature.value.startswith("N6"))
        return rate, (line.nature if keep else None)

    lines: list[LineItem] = []
    for line in received.lines:
        rate, line_nature = italian(line)
        lines.append(LineItem(
            description=line.description,
            quantity=line.quantity,
            unit_price=convert(line.unit_price),
            vat_rate=rate,
            unit_of_measure=line.unit_of_measure,
            nature=line_nature,
            discounts=[AllowanceCharge(convert(d.amount), d.is_charge, None, d.reason)
                       for d in line.discounts],
            article_code=line.article_code,
            article_code_type=line.article_code_type,
            period_start=line.period_start,
            period_end=line.period_end,
            category=line.category,
        ))
    allowances: list[AllowanceCharge] = []
    if received.allowances_charges:
        buckets = {(ln.vat_rate, ln.nature) for ln in lines}
        if len(buckets) > 1:
            raise ValueError(
                f"{code}: la fattura ricevuta ha sconti o maggiorazioni di documento e le "
                "righe hanno più aliquote: ripartirli sulle righe")
        (rate, _nature), = buckets
        allowances = [AllowanceCharge(convert(ac.amount), ac.is_charge, rate, ac.reason)
                      for ac in received.allowances_charges]

    ref_id = _reference_id(reference_number or received.number, "Numero della fattura ricevuta")
    # 00418: a document may not be dated before an invoice it links to. An
    # autofattura dated at the operation can precede the supplier's invoice:
    # then the reference goes without its date (Data is optional there).
    ref_date = received.date if doc_date >= received.date else None
    references = [DocumentReference("invoice", ref_id, ref_date)]
    if sdi_id:
        # «gli estremi della fattura ... e il relativo IdSdI», indicati
        # separatamente (Guida v1.10, TD16 e TD17): a second linked invoice.
        references.append(DocumentReference("invoice", _reference_id(sdi_id, "IdSdI"),
                                            ref_date))
    return Invoice(
        number=number,
        date=doc_date,
        seller=seller,
        buyer=customer,
        lines=lines,
        document_type=doc_type,
        currency="EUR" if factor is not None else received.currency,
        causale=causale,
        allowances_charges=allowances,
        references=references,
    )


def regularization_self_invoice(
    supplier: Party,
    buyer: Party,
    lines: Iterable[LineItem],
    *,
    number: str,
    operation_date: date,
    nature: VatNature,
    irregular_invoice: DocumentReference | None = None,
    currency: str = "EUR",
) -> Invoice:
    """L'autofattura TD20 del cessionario che non ha ricevuto la fattura in
    reverse charge, o l'ha ricevuta irregolare.

    Le due ipotesi della guida (v1.10, TD20): l'art. 6 c.9-bis D.Lgs. 471/97 —
    reverse charge interno, natura N6.x, poi un TD16 con l'imposta — e l'art. 46
    c.5 DL 331/93 — fornitore UE, natura N2.1 (servizi o beni già in Italia) o
    N3.2 (acquisto intracomunitario), poi un TD17, TD18 o TD19 con l'imposta.
    Le righe escono ad aliquota 0 con ``nature``; il documento con l'imposta lo
    costruisce poi :func:`integration_for` partendo da questo.

    ``irregular_invoice`` si indica solo quando una fattura c'è ma è irregolare.
    Per l'omessa fatturazione di un cedente italiano senza reverse charge il
    documento è un altro: la comunicazione TD29.
    """
    country = (supplier.country_code or "").upper()
    if nature.value.startswith("N6"):
        if country != "IT":
            raise ValueError("TD20 con natura N6.x (art. 6 c.9-bis D.Lgs. 471/97) riguarda "
                             "un cedente italiano")
    elif nature in _TD20_FOREIGN_NATURES:
        if not _is_eu_foreign(country):
            raise ValueError(f"TD20 con natura {nature.value} (art. 46 c.5 DL 331/93) "
                             "riguarda un cedente di un altro paese UE")
    else:
        raise ValueError(f"TD20: natura {nature.value} non prevista. La guida indica N6.x "
                         "(reverse charge interno), N2.1 o N3.2 (fornitore UE)")
    if not buyer.vat_number or (buyer.country_code or "").upper() != "IT":
        raise ValueError("TD20: il cessionario che regolarizza è italiano e con partita IVA "
                         "(SdI scarta con codice 00475)")
    rows = [LineItem(ln.description, ln.quantity, ln.unit_price, Decimal("0"),
                     ln.unit_of_measure, nature,
                     discounts=[copy.copy(d) for d in ln.discounts],
                     article_code=ln.article_code, article_code_type=ln.article_code_type,
                     period_start=ln.period_start, period_end=ln.period_end,
                     category=ln.category)
            for ln in lines]
    if not rows:
        raise ValueError("TD20 senza righe")
    return Invoice(
        number=number,
        date=operation_date,
        seller=copy.deepcopy(supplier),
        buyer=copy.deepcopy(buyer),
        lines=rows,
        document_type=DocumentType.SELF_INVOICE_REGULARIZATION,
        currency=currency,
        references=[irregular_invoice] if irregular_invoice is not None else [],
    )


def self_consumption_invoice(
    seller: Party,
    lines: Iterable[LineItem],
    *,
    number: str,
    operation_date: date,
    causale: str | None = None,
) -> Invoice:
    """La fattura TD27: autoconsumo o cessione gratuita senza rivalsa.

    Cedente e cessionario sono lo stesso soggetto (SdI lo pretende: 00472), la
    numerazione è quella delle fatture emesse, la data quella dell'operazione
    (in un'autofattura riepilogativa, l'ultima operazione o un giorno del mese).
    Le righe portano imponibile e imposta: il valore lo sceglie il chiamante.
    Una cessione gratuita **con** rivalsa è una fattura ordinaria (TD01, o TD24
    con il DDT), non questa (Guida v1.10, TD27, nota 7).
    """
    rows = [copy.deepcopy(ln) for ln in lines]
    if not rows:
        raise ValueError("TD27 senza righe")
    if not seller.vat_number:
        raise ValueError("TD27: il cedente deve avere la partita IVA")
    return Invoice(
        number=number,
        date=operation_date,
        seller=copy.deepcopy(seller),
        buyer=copy.deepcopy(seller),
        lines=rows,
        document_type=DocumentType.SELF_CONSUMPTION,
        causale=causale,
    )


def integration_deadline(document: Invoice) -> date | None:
    """Entro quando trasmettere il documento, dove una fonte lo dice.

    TD17, TD18, TD19 e TD28: entro il 15 del mese successivo a quello della
    ``Data`` — che per questi tipi è la ricezione della fattura o l'effettuazione
    dell'operazione (specifiche tecniche 1.9.1, 3.2). Per gli altri tipi
    ``None``: il TD16 ha solo il consiglio della guida di trasmetterlo entro la
    fine del mese, e un termine inventato è peggio di nessuno.
    """
    if document.document_type.value not in _FIFTEENTH_TYPES:
        return None
    day = document.date
    if day.month == 12:
        return date(day.year + 1, 1, 15)
    return date(day.year, day.month + 1, 15)


def integration_advisories(invoice: Invoice) -> list[Advisory]:
    """I rilievi sulle integrazioni e autofatture di un documento italiano."""
    from .models import Advisory

    code = invoice.document_type.value
    out: list[Advisory] = []
    if code == "TD16":
        for number, line in enumerate(invoice.lines, start=1):
            where = f"Riga {number} '{line.description}'"
            if line.vat_rate > 0 and line.nature is not None \
                    and not line.nature.value.startswith("N6"):
                out.append(Advisory(
                    "td16_nature",
                    f"{where}: TD16 con natura {line.nature.value}. Il TD16 ripete la natura "
                    "N6.x della fattura in reverse charge che integra."))
            if line.vat_rate == 0:
                out.append(Advisory(
                    "td16_no_vat",
                    f"{where}: TD16 ad aliquota 0. Il documento integrativo esiste per "
                    "aggiungere l'imposta: indicare l'aliquota applicata."))
    if code in _REFERENCING_TYPES and not any(r.kind == "invoice" for r in invoice.references):
        out.append(Advisory(
            "integration_no_reference",
            f"{code} senza gli estremi della fattura ricevuta in DatiFattureCollegate, che "
            "la guida alla compilazione chiede (con l'identificativo SdI, se c'è)."))
    return out

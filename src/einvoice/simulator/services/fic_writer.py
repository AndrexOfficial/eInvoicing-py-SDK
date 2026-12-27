"""La FatturaPA che Fatture in Cloud ricava da un documento: importi, contributi, attributi avanzati, allegato.

La fattura di base la legge :mod:`.fic_account`. Qui c'è il resto, e il rifiuto di ciò che l'API non accetta. Il
codice e le tabelle dell'adattatore non si usano: sono due letture della stessa documentazione, e si controllano
a vicenda.

Fonti, lette il 2026-12-27 (i numeri sono le pagine di https://help-center.fattureincloud.it/help/articolo/):

* https://github.com/fattureincloud/openapi-fattureincloud, ``models/schemas/IssuedDocument.yaml`` e
  ``IssuedDocumentTotals.yaml``: i campi, e quali non si mandano insieme;
* https://developers.fattureincloud.it/docs/guides/invoice-totals/: gli importi con più di due decimali sono
  arrotondati prima di ogni calcolo, e che cosa risponde quando i pagamenti non tornano;
* https://developers.fattureincloud.it/docs/guides/e-invoice-xml-customisation/ e 181: come si scrivono gli
  attributi avanzati, e quali sono;
* 134, 160 e 271: un attributo avanzato nasconde lo stesso dato scritto nei campi, e una causale di più di 200
  caratteri non passa la verifica formale;
* 218, 457, 458 e 609: ritenute, casse, rivalsa INPS (TC22) e i loro imponibili, in percentuale o in euro;
* https://developers.fattureincloud.it/docs/basics/errors/: la forma di un rifiuto.

La documentazione non dice come si arrotonda una riga scontata, che IVA prendono casse e rivalsa, e quale
contributo è soggetto a ritenuta. Qui la riga si arrotonda una volta, l'IVA è quella della prima riga, ed è
soggetta a ritenuta la rivalsa. Sono scelte nostre, come le parole dei rifiuti.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any

from ..._xml import read_root, serialize
from ...enums import DocumentType, WithholdingType
from ...formats.fatturapa import FATTURAPA_NS
from ...models import Attachment, Invoice, LineItem, SocialSecurityFund, WithholdingTax, percent_discounts
from ...money import D, q2
from .fic_account import invoice_from, totals_of

__all__ = ["Refused", "formal_errors", "invoice_of", "said_totals", "with_attributes", "without_attachments"]

_Json = Mapping[str, Any]

#: Gli elementi che si possono mandare in ``ei_raw`` (181). ``None`` è un testo, una lista un elemento che si ripete.
_RELATED = {"RiferimentoNumeroLinea": [None], "IdDocumento": None, "Data": None, "NumItem": None,
            "CodiceCommessaConvenzione": None, "CodiceCUP": None, "CodiceCIG": None}
_CARRIER = {
    "IdFiscaleIVA": {"IdPaese": None, "IdCodice": None}, "CodiceFiscale": None,
    "Anagrafica": {"Denominazione": None, "Nome": None, "Cognome": None, "Titolo": None, "CodEORI": None},
    "NumeroLicenzaGuida": None}
_PLACE = {"Indirizzo": None, "NumeroCivico": None, "CAP": None, "Comune": None, "Provincia": None, "Nazione": None}
_DOCUMENT = {"TipoDocumento": None, "Arrotondamento": None, "Causale": [None], "Art73": None}
_LINKED = {
    "DatiOrdineAcquisto": [_RELATED], "DatiContratto": [_RELATED], "DatiConvenzione": [_RELATED],
    "DatiRicezione": [_RELATED], "DatiFattureCollegate": [_RELATED], "DatiSAL": [{"RiferimentoFase": None}],
    "DatiDDT": [{"NumeroDDT": None, "DataDDT": None, "RiferimentoNumeroLinea": [None]}]}
_GENERAL = {"DatiGeneraliDocumento": _DOCUMENT, **_LINKED, "DatiTrasporto": {
    "DatiAnagraficiVettore": _CARRIER, "MezzoTrasporto": None, "CausaleTrasporto": None, "NumeroColli": None,
    "DataInizioTrasporto": None, "TipoResa": None, "IndirizzoResa": _PLACE}}
_CONDITIONS = {"CondizioniPagamento": None}
_BODY = {"DatiGenerali": _GENERAL, "DatiPagamento": [_CONDITIONS]}
_LINE = {"TipoCessionePrestazione": None, "CodiceArticolo": [{"CodiceTipo": None, "CodiceValore": None}],
         "DataInizioPeriodo": None, "DataFinePeriodo": None, "RiferimentoAmministrazione": None,
         "AltriDatiGestionali": [{"TipoDato": None, "RiferimentoTesto": None, "RiferimentoNumero": None,
                                  "RiferimentoData": None}]}
_PAYMENT = dict.fromkeys(("DataRiferimentoTerminiPagamento", "GiorniTerminiPagamento", "DataScadenzaPagamento", "ABI",
                          "CAB", "BIC", "DataDecorrenzaPenale", "CodicePagamento"))
#: L'ordine dello schema, per gli elementi che hanno anche altro oltre agli attributi.
_ORDER = {
    "DatiGenerali": tuple(_GENERAL),
    "DatiGeneraliDocumento": (
        "TipoDocumento", "Divisa", "Data", "Numero", "DatiRitenuta", "DatiBollo", "DatiCassaPrevidenziale",
        "ScontoMaggiorazione", "ImportoTotaleDocumento", "Arrotondamento", "Causale", "Art73"),
    "DettaglioLinee": (
        "NumeroLinea", "TipoCessionePrestazione", "CodiceArticolo", "Descrizione", "Quantita", "UnitaMisura",
        "DataInizioPeriodo", "DataFinePeriodo", "PrezzoUnitario", "ScontoMaggiorazione", "PrezzoTotale", "AliquotaIVA",
        "Ritenuta", "Natura", "RiferimentoAmministrazione", "AltriDatiGestionali"),
    "DatiPagamento": ("CondizioniPagamento", "DettaglioPagamento"),
    "DettaglioPagamento": (
        "Beneficiario", "ModalitaPagamento", "DataRiferimentoTerminiPagamento", "GiorniTerminiPagamento",
        "DataScadenzaPagamento", "ImportoPagamento", "IstitutoFinanziario", "IBAN", "ABI", "CAB", "BIC",
        "DataDecorrenzaPenale", "CodicePagamento")}
#: I tipi che si scelgono per una fattura (181 e 306). Una nota di credito è sempre TD04.
_TYPES = {"invoice": ("TD01", "TD02", "TD03", "TD05", "TD06", "TD24", "TD25", "TD26"), "credit_note": ("TD04",)}
#: Campi che cambierebbero gli importi o il file, e che qui non si calcolano.
_NOT_SIMULATED = ("amount_due_discount", "use_gross_prices", "global_cassa_taxable", "amount_global_cassa_taxable",
                  "amount_enasarco_taxable", "ei_data.cig", "ei_data.cup")
_CAUSALE_MAX = 200
_HUNDRED = Decimal(100)


class Refused(ValueError):
    """Un documento che l'API non accetta: quale campo, e perché."""

    def __init__(self, field: str, reason: str) -> None:
        super().__init__(reason)
        self.field = field


# ── gli attributi avanzati ──────────────────────────────────────────────────


def _attributes(entry: _Json, root: str, spec: _Json, where: str) -> _Json:
    """Il contenuto di ``ei_raw`` sotto ``root``, controllato."""
    raw = entry.get("ei_raw")
    if raw is None:
        return {}
    _check(raw, {root: spec}, f"{where}.ei_raw")
    found: _Json = raw.get(root, {})
    return found


def _check(value: Any, spec: Any, where: str) -> None:
    """«Every field in ei_raw is always managed as a String», un elemento che si ripete è una lista, e gli
    altri elementi della FatturaPA non si possono mandare."""
    if spec is None:
        if not isinstance(value, str):
            raise Refused(where, f"The {where} must be a string.")
    elif isinstance(spec, list):
        if not isinstance(value, list):
            raise Refused(where, f"The {where} must be an array.")
        for position, item in enumerate(value):
            _check(item, spec[0], f"{where}.{position}")
    elif not isinstance(value, dict):
        raise Refused(where, f"The {where} must be an object.")
    else:
        for name, inner in value.items():
            if name not in spec:
                raise Refused(f"{where}.{name}", f"{name} non è fra gli attributi avanzati.")
            _check(inner, spec[name], f"{where}.{name}")


def _of_body(data: _Json) -> _Json:
    return _attributes(data, "FatturaElettronicaBody", _BODY, "data")


def _of_document(data: _Json) -> _Json:
    found: _Json = _of_body(data).get("DatiGenerali", {}).get("DatiGeneraliDocumento", {})
    return found


def with_attributes(content: bytes, data: _Json) -> bytes:
    """La FatturaPA ``content`` con gli attributi avanzati di ``data``, al posto di ciò che nascondono.

    :raises Refused: un attributo che non si può mandare, o scritto in un'altra forma.
    """
    body, lines, payments = _of_body(data), data.get("items_list") or [], data.get("payments_list") or []
    of_lines = [_attributes(item, "DettaglioLinee", _LINE, f"data.items_list.{n}") for n, item in enumerate(lines)]
    of_payments = [_attributes(item, "DettaglioPagamento", _PAYMENT, f"data.payments_list.{n}")
                   for n, item in enumerate(payments)]
    if not (body or any(of_lines) or any(of_payments)):
        return content
    root = read_root(content)
    written, given = root.find("FatturaElettronicaBody"), dict(body.get("DatiGenerali", {}))
    general = written.find("DatiGenerali") if written is not None else None
    document = general.find("DatiGeneraliDocumento") if general is not None else None
    assert written is not None and general is not None and document is not None  # il file è appena stato scritto
    _fill(document, given.pop("DatiGeneraliDocumento", {}), _DOCUMENT)
    if _LINKED.keys() & given.keys():  # 160: tutto il riquadro «Fatturazione elettronica» non si mostra più
        for element in [child for child in general if child.tag in _LINKED]:
            general.remove(element)
    _fill(general, given, _GENERAL)
    _fill_each(written.findall("DatiPagamento"), body.get("DatiPagamento", []), _CONDITIONS)
    _fill_each(written.findall("DatiBeniServizi/DettaglioLinee"), of_lines, _LINE)
    _fill_each(written.findall("DatiPagamento/DettaglioPagamento"), of_payments, _PAYMENT)
    root.tag = "p:FatturaElettronica"
    return serialize(root, {"p": FATTURAPA_NS})


def _fill_each(elements: list[ET.Element], values: list[_Json], spec: _Json) -> None:
    for element, given in zip(elements, values, strict=False):
        _fill(element, given, spec)


def _fill(element: ET.Element, values: _Json, spec: _Json) -> None:
    """Scrive ``values`` in ``element``, al posto degli elementi con lo stesso nome e nell'ordine dello schema."""
    for name, value in values.items():
        inner = spec[name][0] if isinstance(spec[name], list) else spec[name]
        for old in element.findall(name):
            element.remove(old)
        for item in value if isinstance(value, list) else [value]:
            child = ET.SubElement(element, name)
            if inner is None:
                child.text = item
            else:
                _fill(child, item, inner)
    order = _ORDER.get(element.tag, tuple(spec))
    element[:] = sorted(element, key=lambda child: order.index(child.tag))


def formal_errors(data: _Json) -> list[str]:
    """Ciò che la verifica formale trova prima dell'invio, con le parole della pagina 271."""
    texts = _of_document(data).get("Causale") or [str(data.get("visible_subject") or "")]
    return ["Nei dati generali del documento, il campo Causale (Oggetto) non è nel formato valido."
            ] if any(len(text) > _CAUSALE_MAX for text in texts) else []


# ── la fattura e i suoi importi ─────────────────────────────────────────────


def invoice_of(data: _Json, number: int, today: date, vat_types: Iterable[_Json],
               uploads: Mapping[str, Attachment]) -> Invoice:
    """La fattura che Fatture in Cloud ricava dal corpo di ``createIssuedDocument``, coi suoi importi.

    ``uploads`` sono gli allegati già caricati, per gettone.

    :raises Refused: un campo che l'API non accetta.
    :raises ValueError: un valore che non si legge.
    """
    for name in _NOT_SIMULATED:
        inside, _, last = name.rpartition(".")
        if ((data.get(inside) or {}) if inside else data).get(last):
            raise Refused(f"data.{name}", "Il simulatore non calcola questo campo.")
    items = [{**item, "net_price": q2(D(item.get("net_price")))} for item in data.get("items_list") or []]
    payments = [{**item, "amount": q2(D(item["amount"]))} for item in data.get("payments_list") or []]
    base = invoice_from({**data, "items_list": items, "payments_list": payments}, number, today, vat_types)
    lines = [replace(line, discounts=_discounts(item, line)) for item, line in zip(items, base.lines, strict=True)]
    goods = q2(sum((line.total for line in lines), Decimal(0)))
    funds = _funds(data, goods, lines[0]) if lines else []
    return replace(base, lines=lines, document_type=_type_of(data, base.document_type), funds=funds,
                   withholdings=_withholdings(data, goods + sum(fund.amount for fund in funds if fund.withheld)),
                   stamp_duty=q2(D(data["stamp_duty"])) if data.get("stamp_duty") else None,
                   attachments=_attached(data, uploads))


def _discounts(item: _Json, line: LineItem) -> list[Any]:
    """``discount`` è una percentuale con due decimali al massimo (415)."""
    return percent_discounts(line.unit_price, line.quantity, q2(D(item["discount"]))) if item.get("discount") else []


def _type_of(data: _Json, usual: DocumentType) -> DocumentType:
    code = _of_document(data).get("TipoDocumento", usual.value)
    if code not in _TYPES[str(data["type"])]:
        raise Refused("data.ei_raw.FatturaElettronicaBody.DatiGenerali.DatiGeneraliDocumento.TipoDocumento",
                      f"Un documento di tipo {data['type']} non può essere {code}.")
    return DocumentType(code)


def _attached(data: _Json, uploads: Mapping[str, Attachment]) -> list[Attachment]:
    token = data.get("attachment_token")
    if token is None:
        return []
    if token not in uploads:
        raise Refused("data.attachment_token", "L'allegato non c'è: va caricato prima di creare il documento.")
    return [uploads[token]]


def _funds(data: _Json, goods: Decimal, like: LineItem) -> list[SocialSecurityFund]:
    found = []
    for name in ("rivalsa", "cassa", "cassa2"):
        rate = _percentage(data, name)
        if rate is None:
            continue
        kind = "TC22" if name == "rivalsa" else data.get(f"ei_{name}_type")
        if not kind:
            raise Refused(f"data.ei_{name}_type", "L'account di prova non ha un tipo di cassa predefinito.")
        taxable = _base(data, name, goods)
        found.append(SocialSecurityFund(
            str(kind), rate, q2(taxable * rate / _HUNDRED), taxable, like.vat_rate, like.nature,
            withheld=name == "rivalsa" and bool(data.get("withholding_tax"))))
    return found


def _withholdings(data: _Json, subject: Decimal) -> list[WithholdingTax]:
    """La ritenuta d'acconto è quella di una società: l'azienda di prova lo è."""
    found = []
    for name, kind in (("withholding_tax", WithholdingType.LEGAL_PERSON.value),
                       ("other_withholding_tax", data.get("ei_other_withholding_tax_type"))):
        rate = _percentage(data, name)
        if rate is None:
            continue
        reason = data.get(f"ei_{name}_causal")
        if not kind or not reason:
            raise Refused(f"data.ei_{name}_{'causal' if kind else 'type'}",
                          "L'account di prova non ha un valore predefinito per questo campo.")
        found.append(WithholdingTax(q2(_base(data, name, subject) * rate / _HUNDRED), rate,
                                    WithholdingType(kind), str(reason)))
    return found


def _percentage(data: _Json, name: str) -> Decimal | None:
    """Una percentuale, da 0,01 a 100; ``None`` quando non c'è."""
    value = D(data.get(name) or 0)
    if value and not 0 < value <= _HUNDRED:
        raise Refused(f"data.{name}", "I valori ammessi sono da 0,01% a 100%.")
    return value or None


def _base(data: _Json, name: str, whole: Decimal) -> Decimal:
    """L'imponibile di un contributo: in euro, o una percentuale del documento (tutto, se non è detta)."""
    fixed, share = data.get(f"amount_{name}_taxable"), data.get(f"{name}_taxable")
    if fixed is None:
        return q2(whole * D(_HUNDRED if share is None else share) / _HUNDRED)
    if share is not None:
        raise Refused(f"data.amount_{name}_taxable", f"Can be set only if {name}_taxable is NULL.")
    return q2(D(fixed))


def said_totals(invoice: Invoice) -> dict[str, Any]:
    """``IssuedDocumentTotals``: i conti di Fatture in Cloud, coi nomi dell'esempio nella guida ai totali."""
    rates: dict[str, dict[str, Decimal]] = {}
    for row in invoice.vat_summary():
        rate = rates.setdefault(f"{row.vat_rate.normalize():f}", {"amount_net": Decimal(0), "amount_vat": Decimal(0)})
        rate["amount_net"] += row.taxable
        rate["amount_vat"] += row.tax
    funds = {fund.kind: fund.amount for fund in invoice.funds}
    return {
        **totals_of(invoice), "amount_net": float(invoice.lines_total()),
        "amount_rivalsa": float(funds.pop("TC22", 0)), "amount_cassa": float(sum(funds.values())),
        "taxable_amount": float(invoice.taxable_total()),
        "amount_withholding_tax": float(sum(tax.amount for tax in invoice.withholdings)),
        "stamp_duty": float(invoice.stamp_duty or 0), "amount_due_discount": None,
        "vat_list": {name: {key: float(value) for key, value in rate.items()} for name, rate in rates.items()}}


def without_attachments(content: bytes) -> bytes:
    """Il file senza gli allegati, come si scarica quando non si chiedono (``include_attachment``)."""
    if b"<Allegati>" not in content:
        return content
    root = read_root(content)
    for body in root.findall("FatturaElettronicaBody"):
        for attachment in body.findall("Allegati"):
            body.remove(attachment)
    root.tag = "p:FatturaElettronica"
    return serialize(root, {"p": FATTURAPA_NS})

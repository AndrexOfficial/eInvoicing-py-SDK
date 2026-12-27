"""Gli «attributi avanzati» di Fatture in Cloud: elementi della FatturaPA mandati come sono (``ei_raw``).

L'API ha un campo per le cose di ogni giorno. Per il resto (tipo documento, ordini, DDT, trasporto,
periodi, codici, altri dati gestionali) prende gli elementi del tracciato, su tre livelli: il documento,
la riga e il pagamento. Qui non si riscrivono: si copiano da una FatturaPA, quella di chi chiama o quella
che il pacchetto scriverebbe per la stessa fattura, così i testi e le date sono già quelli che lo schema
ammette.

Fonti, lette il 2026-12-27:

* https://developers.fattureincloud.it/docs/guides/e-invoice-xml-customisation/: come si scrivono. I
  valori sono stringhe, e un elemento che si può ripetere è una lista anche quando è uno solo.
* https://help-center.fattureincloud.it/help/articolo/181: quali elementi ammettono. :data:`_BODY` e
  :data:`_LINE` ripetono quelli che qui servono. Ci sono anche l'arrotondamento (2.1.1.10) e la condizione di
  pagamento (2.4.1): il primo sta solo nel file, e i pagamenti non tornerebbero con il totale che Fatture in
  Cloud calcola; la seconda non si manda, e vale quella che scrive lei.
* https://help-center.fattureincloud.it/help/articolo/160 e 134: ciò che si scrive fra gli attributi
  avanzati nasconde lo stesso dato scritto nei campi dell'API. Per questo un documento manda i suoi
  riferimenti tutti da una parte.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .._xml import read_root
from ..enums import DocumentType
from ..errors import ValidationError
from ..formats.fatturapa import build_fattura_xml
from ..models import DocumentReference, Invoice, LineItem
from ..parsing import _fpa_allowance_line

__all__ = ["Attributes", "attributes_of", "missing"]

#: Un documento collegato (2.1.2-2.1.6). ``None`` è un testo, una lista un elemento che si ripete.
_RELATED = {"RiferimentoNumeroLinea": [None], "IdDocumento": None, "Data": None, "NumItem": None,
            "CodiceCommessaConvenzione": None, "CodiceCUP": None, "CodiceCIG": None}
_PERSON = {"Denominazione": None, "Nome": None, "Cognome": None, "Titolo": None, "CodEORI": None}
_TRANSPORT = {
    "DatiAnagraficiVettore": {"IdFiscaleIVA": {"IdPaese": None, "IdCodice": None}, "CodiceFiscale": None,
                              "Anagrafica": _PERSON, "NumeroLicenzaGuida": None},
    "MezzoTrasporto": None, "CausaleTrasporto": None, "NumeroColli": None, "DataInizioTrasporto": None,
    "TipoResa": None, "IndirizzoResa": {"Indirizzo": None, "NumeroCivico": None, "CAP": None, "Comune": None,
                                        "Provincia": None, "Nazione": None}}
#: Gli elementi del documento, nell'ordine dello schema.
_BODY = {"DatiGenerali": {
    "DatiGeneraliDocumento": {"TipoDocumento": None, "Causale": [None], "Art73": None},
    "DatiOrdineAcquisto": [_RELATED], "DatiContratto": [_RELATED], "DatiConvenzione": [_RELATED],
    "DatiRicezione": [_RELATED], "DatiFattureCollegate": [_RELATED], "DatiSAL": [{"RiferimentoFase": None}],
    "DatiDDT": [{"NumeroDDT": None, "DataDDT": None, "RiferimentoNumeroLinea": [None]}],
    "DatiTrasporto": _TRANSPORT}}
#: Gli elementi di una riga. ``NumeroLinea`` lo scrive Fatture in Cloud.
_LINE = {"TipoCessionePrestazione": None, "CodiceArticolo": [{"CodiceTipo": None, "CodiceValore": None}],
         "DataInizioPeriodo": None, "DataFinePeriodo": None, "RiferimentoAmministrazione": None,
         "AltriDatiGestionali": [{"TipoDato": None, "RiferimentoTesto": None, "RiferimentoNumero": None,
                                  "RiferimentoData": None}]}
#: I riferimenti ad altri documenti: nei campi dell'API o qui, mai metà e metà.
_REFERENCES = ("DatiOrdineAcquisto", "DatiContratto", "DatiConvenzione", "DatiRicezione", "DatiFattureCollegate",
               "DatiSAL", "DatiDDT")
#: Numeri che Fatture in Cloud può riscrivere in un'altra forma: ``1`` e ``01`` sono la stessa riga.
_NUMBERS = frozenset({"RiferimentoNumeroLinea", "RiferimentoNumero", "NumeroColli"})
#: I tipi che dice già il campo ``type``.
_PLAIN_TYPES = frozenset({DocumentType.INVOICE.value, DocumentType.CREDIT_NOTE.value})
_CAUSALE_MAX = 200
#: Ciò che un file può portare e il modello non ha. La consegna non ha un campo; per la cassa la documentazione
#: non dice come si unisce a quella che Fatture in Cloud scrive da sé.
_LEFT_OUT = {
    "DatiGenerali/DatiTrasporto/DataOraConsegna": "la data e l'ora di consegna della merce",
    "DatiGenerali/DatiGeneraliDocumento/DatiCassaPrevidenziale/RiferimentoAmministrazione":
        "il riferimento dell'amministrazione sulla cassa previdenziale"}
#: Come si chiama, per chi legge, ciò che nel file non c'è.
_NAMES = {
    "Causale": "la causale", "Art73": "l'indicazione dell'articolo 73",
    "DatiOrdineAcquisto": "i riferimenti all'ordine", "DatiContratto": "i riferimenti al contratto",
    "DatiConvenzione": "i riferimenti alla convenzione", "DatiRicezione": "i riferimenti alla ricezione",
    "DatiFattureCollegate": "i riferimenti alle fatture collegate",
    "DatiSAL": "lo stato di avanzamento dei lavori", "DatiDDT": "i riferimenti ai documenti di trasporto",
    "DatiTrasporto": "i dati di trasporto", "TipoCessionePrestazione": "il tipo di cessione",
    "CodiceArticolo": "i codici articolo", "DataInizioPeriodo": "il periodo", "DataFinePeriodo": "il periodo",
    "RiferimentoAmministrazione": "il riferimento dell'amministrazione",
    "AltriDatiGestionali": "gli altri dati gestionali"}


@dataclass(frozen=True)
class Attributes:
    """Gli attributi avanzati di una fattura, senza ciò che passa già dai campi dell'API."""

    #: Il contenuto di ``FatturaElettronicaBody``; vuoto quando non serve.
    body: Mapping[str, Any] = field(default_factory=dict)
    #: Il contenuto di ``DettaglioLinee``, uno per riga della fattura.
    lines: tuple[Mapping[str, Any], ...] = ()
    #: Lo stesso per gli sconti e le maggiorazioni di documento, che nella FatturaPA sono righe.
    allowances: tuple[Mapping[str, Any], ...] = ()

    def of_line(self, index: int) -> Mapping[str, Any]:
        return self.lines[index] if index < len(self.lines) else {}

    def of_allowance(self, index: int) -> Mapping[str, Any]:
        return self.allowances[index] if index < len(self.allowances) else {}

    @property
    def causali(self) -> list[str]:
        """La causale divisa in pezzi, quando non sta nell'oggetto visibile."""
        pieces: list[str] = self.body.get("DatiGenerali", {}).get("DatiGeneraliDocumento", {}).get("Causale", [])
        return pieces


def attributes_of(invoice: Invoice, source: bytes | str | None = None) -> Attributes:
    """Ciò che la fattura porta e che l'API riceve solo come elemento della FatturaPA.

    ``source`` è la FatturaPA da cui viene la fattura, se c'è: porta anche ciò che il modello non ha
    (CIG, CUP, convenzioni, SAL). Senza, se serve, la scrive il pacchetto. Un documento a cui bastano i
    campi dell'API non ha attributi avanzati, e parte com'è sempre partito.

    :raises ValidationError: ``source`` porta qualcosa che l'API non riceve in nessun modo.
    """
    body = _body_of(source) if source is not None else None
    if body is None:
        if not _needed(invoice):
            return Attributes()
        body = _body_of(build_fattura_xml(invoice))
        assert body is not None
    left_out = [name for path, name in _LEFT_OUT.items() if body.find(path) is not None]
    if left_out:
        raise ValidationError(f"Fatture in Cloud non riceve {' e '.join(left_out)}, che la fattura porta: ciò che non "
                              "passa va tolto, oppure scritto nella causale.")
    lines, allowances = _line_elements(body)
    general = _picked(body, _BODY).get("DatiGenerali", {})
    _renumber(general, [*lines, *allowances])
    credit = invoice.document_type is DocumentType.CREDIT_NOTE
    return Attributes(_without_api_fields(general, credit=credit), tuple(_line_attributes(el) for el in lines),
                      tuple(_picked(el, _LINE) for el in allowances))


def _body_of(xml: bytes | str) -> ET.Element | None:
    """Il corpo della FatturaPA; ``None`` per un file di un altro formato."""
    return next((el for el in read_root(xml) if el.tag.rsplit("}", 1)[-1] == "FatturaElettronicaBody"), None)


def _line_elements(body: ET.Element) -> tuple[list[ET.Element], list[ET.Element]]:
    """Le righe del file, e quelle che sono sconti di documento: come le divide chi lo rilegge."""
    lines: list[ET.Element] = []
    allowances: list[ET.Element] = []
    for element in body.findall("DatiBeniServizi/DettaglioLinee"):
        (lines if _fpa_allowance_line(element) is None else allowances).append(element)
    return lines, allowances


def _picked(element: ET.Element, spec: Mapping[str, Any]) -> dict[str, Any]:
    """Gli elementi di ``spec`` che ci sono, nella forma di ``ei_raw``."""
    out: dict[str, Any] = {}
    for tag, inner in spec.items():
        many = isinstance(inner, list)
        shape = inner[0] if many else inner
        found = [_picked(child, shape) if shape else " ".join((child.text or "").split())
                 for child in element.findall(tag)]
        values = [value for value in found if value]
        if values:
            out[tag] = values if many else values[0]
    return out


def _renumber(general: dict[str, Any], elements: Iterable[ET.Element]) -> None:
    """Fatture in Cloud numera le righe da uno, nell'ordine in cui le riceve: i riferimenti seguono."""
    position = {(el.findtext("NumeroLinea") or "").strip(): str(index) for index, el in enumerate(elements, start=1)}
    for tag in _REFERENCES:
        for reference in general.get(tag, ()):
            numbers = reference.get("RiferimentoNumeroLinea")
            if numbers:
                reference["RiferimentoNumeroLinea"] = [position.get(number, number) for number in numbers]


def _without_api_fields(general: dict[str, Any], *, credit: bool) -> dict[str, Any]:
    """Il corpo degli attributi avanzati, senza ciò che va nei campi dell'API."""
    document = general.pop("DatiGeneraliDocumento", {})
    if document.get("TipoDocumento") in _PLAIN_TYPES:
        del document["TipoDocumento"]
    if len(" ".join(document.get("Causale", ()))) <= _CAUSALE_MAX:
        document.pop("Causale", None)
    if document:
        general = {"DatiGeneraliDocumento": document, **general}
    if set(general) <= set(_REFERENCES) and _fit_the_api_fields(general, credit=credit):
        return {}
    return {"DatiGenerali": general} if general else {}


def _fit_the_api_fields(general: Mapping[str, Any], *, credit: bool) -> bool:
    """``ei_data`` ha posto per un ordine o un contratto, e per la fattura che una nota corregge."""
    originals = [*general.get("DatiOrdineAcquisto", ()), *general.get("DatiContratto", ())]
    linked = general.get("DatiFattureCollegate", ())
    return (set(general) <= {"DatiOrdineAcquisto", "DatiContratto", "DatiFattureCollegate"}
            and len(originals) <= 1 and len(linked) <= int(credit)
            and all(set(reference) <= {"IdDocumento", "Data"} for reference in (*originals, *linked)))


def _line_attributes(element: ET.Element) -> dict[str, Any]:
    """Un solo codice, quello interno, va nel campo ``code``."""
    found = _picked(element, _LINE)
    codes = found.get("CodiceArticolo", ())
    if len(codes) == 1 and codes[0].get("CodiceTipo", "INTERNO") == "INTERNO":
        del found["CodiceArticolo"]
    return found


# ── quando servono ──────────────────────────────────────────────────────────


def _needed(invoice: Invoice) -> bool:
    """Se qualcosa non sta nei campi dell'API: solo allora si scrive una FatturaPA da cui copiarlo."""
    return (invoice.document_type.value not in _PLAIN_TYPES or invoice.art73 or invoice.transport is not None
            or len(" ".join((invoice.causale or "").split())) > _CAUSALE_MAX
            or _needs_references(invoice.references, invoice)
            or any(_line_needs(line) for line in invoice.lines))


def _needs_references(references: list[DocumentReference], invoice: Invoice) -> bool:
    originals = [r for r in references if r.kind in ("order", "contract")]
    linked = [r for r in references if r.kind == "invoice"]
    return (len(originals) > 1 or len(linked) > int(invoice.document_type is DocumentType.CREDIT_NOTE)
            or any(r.kind == "ddt" or r.line_numbers for r in references)
            or (bool(invoice.buyer_reference) and any(r.kind == "order" for r in originals)))


def _line_needs(line: LineItem) -> bool:
    return bool(line.period_start or line.period_end or line.management_data or line.article_codes
                or (line.article_code and line.article_code_type != "INTERNO"))


# ── il confronto ────────────────────────────────────────────────────────────


def missing(wanted: Attributes, xml: bytes | str) -> list[str]:
    """Gli attributi mandati che nella FatturaPA scritta da Fatture in Cloud non ci sono.

    Ciò che il file ha in più non conta: Fatture in Cloud può aggiungere del suo. Il tipo documento lo
    confronta già chi chiama; quello delle righe di sconto è un'etichetta, e l'importo sta nel totale.
    """
    if not wanted.body and not any(wanted.lines):
        return []
    body = _body_of(xml)
    if body is None:
        return ["il file non è una FatturaPA"]
    general = dict(wanted.body.get("DatiGenerali", {}))
    document = {tag: value for tag, value in general.pop("DatiGeneraliDocumento", {}).items() if tag != "TipoDocumento"}
    written = _picked(body, _BODY).get("DatiGenerali", {})
    out = [f"senza {name}" for name in (*_absent(document, written.get("DatiGeneraliDocumento", {})),
                                        *_absent(general, written))]
    rows = body.findall("DatiBeniServizi/DettaglioLinee")
    for number, line in enumerate(wanted.lines, start=1):
        found = _picked(rows[number - 1], _LINE) if number <= len(rows) else {}
        out += [f"riga {number} senza {name}" for name in _absent(line, found)]
    return out


def _absent(wanted: Mapping[str, Any], written: Mapping[str, Any]) -> list[str]:
    """I nomi, una volta sola, di ciò che ``written`` non porta."""
    return list(dict.fromkeys(_NAMES[tag] for tag, value in wanted.items()
                              if not _covers(written.get(tag), value, tag)))


def _covers(written: Any, wanted: Any, tag: str) -> bool:
    """Se ``written`` porta tutto ciò che c'è in ``wanted``."""
    if isinstance(wanted, Mapping):
        return isinstance(written, Mapping) and all(
            _covers(written.get(name), value, name) for name, value in wanted.items())
    if isinstance(wanted, list):
        left = list(written or ())
        for value in wanted:
            match = next((item for item in left if _covers(item, value, tag)), None)
            if match is None:
                return False
            left.remove(match)
        return True
    return written is not None and _plain(written, tag) == _plain(wanted, tag)


def _plain(value: str, tag: str) -> str:
    """Un testo, o un numero senza gli zeri che non contano."""
    text = " ".join(str(value).split())
    if tag not in _NUMBERS:
        return text
    whole, _, decimals = text.partition(".")
    sign, digits = ("-", whole[1:]) if whole.startswith("-") else ("", whole)
    return f"{sign}{digits.lstrip('0') or '0'}.{decimals.rstrip('0')}"

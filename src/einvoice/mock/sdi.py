"""Il Sistema di Interscambio, simulato: i controlli sul file e le ricevute.

**I controlli.** :func:`check_sdi_file` rifà sul file — non sul modello — i
controlli dell'Appendice 1 delle specifiche tecniche 1.9, con i codici e le
tolleranze ufficiali (le specifiche 1.10, dall'11 gennaio 2027, hanno gli
stessi 69 codici: cambia lo schema, che ammette il regime RF21 — il mock lo
accetta solo nei file ricevuti da quel giorno, ``received_on``). Sul file, perché è il file che SdI riceve: un modello
corretto reso in un XML sbagliato è una fattura scartata, e l'unico modo di
accorgersene prima è rifare i conti sulle stringhe scritte.

Non tutti i controlli si possono rifare da fuori, e qui si dice quali:

* quelli sulla **firma** (001xx) guardano un certificato che il mock non ha;
* quelli sull'**anagrafe tributaria** (003xx) chiedono a un archivio che solo
  l'Agenzia possiede. Il mock verifica ciò che si può sapere dal dato — la
  cifra di controllo di una partita IVA o di un codice fiscale — e lascia a
  :class:`SdiRegistry` l'elenco degli identificativi che il chiamante vuole
  far risultare inesistenti o non attivi, e i gruppi IVA con i loro
  partecipanti (00321, 00322, 00325, 00326, 00327);
* quello sulle **dichiarazioni d'intento invalidate** (00477) chiede
  all'archivio delle dichiarazioni: il mock scarta i protocolli che il
  chiamante mette in ``SdiRegistry.invalidated_intents``;
* quelli di **unicità** (00002, 00404) hanno bisogno di memoria: la tiene il
  registro, per la durata dell'ambiente.

Tutti gli altri sono qui per intero. Un controllo che il mock non può fare si
può comunque *far scattare* a comando, scegliendo lo scenario di scarto col
suo codice: serve a provare come reagisce l'integrazione, non a sapere se il
file è giusto.

**Le ricevute.** :func:`build_receipt` produce i messaggi nella forma degli
schemi ufficiali — ``MessaggiFatturaTypes_v1.0`` per le fatture fra privati,
``MessaggiTypes_v1.1`` per la pubblica amministrazione — così il codice che
legge le ricevute in produzione si prova su file della stessa forma. La firma
che gli schemi pretendono c'è, ha la struttura giusta e **non vale niente**:
lo dice l'``Id`` della firma e lo ripete il campo ``Note``.
"""
from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree as ET

from .._xml import parse_untrusted, serialize
from ..enums import FatturaPASchema
from ..sdi_codes import describe_sdi_error
from ..taxid import validate_codice_fiscale, validate_tax_id_full
from .days import fiscal_day
from .model import Finding, MockArtifact

__all__ = [
    "SdiFile",
    "SdiRegistry",
    "check_sdi_file",
    "build_receipt",
    "receipt_filename",
    "sdi_identifier",
    "MOCK_NOTE",
    "RECEIPT_ROOTS",
]

#: Il testo che ogni ricevuta simulata porta nel campo ``Note``.
MOCK_NOTE = ("RICEVUTA SIMULATA dall'ambiente di mock einvoice: non proviene dal "
             "Sistema di Interscambio e non ha alcun valore fiscale.")

_NS_B2B = "http://ivaservizi.agenziaentrate.gov.it/docs/xsd/fattura/messaggi/v1.0"
_NS_PA = "http://www.fatturapa.gov.it/sdi/messaggi/v1.0"
_NS_DS = "http://www.w3.org/2000/09/xmldsig#"

#: ``IT`` + identificativo + ``_`` + progressivo di al massimo 5 caratteri.
_FILENAME = re.compile(r"^[A-Z]{2}[A-Za-z0-9]{2,28}_[A-Za-z0-9]{1,5}\.(xml|xml\.p7m|zip)$",
                       re.IGNORECASE)
#: Il limite del canale più stretto (servizio web); via PEC sono 30 MB.
MAX_FILE_SIZE = 5 * 1024 * 1024

_SELF_BILLING_FORBIDDEN = frozenset({
    "TD01", "TD02", "TD03", "TD06", "TD16", "TD17", "TD18", "TD19", "TD20",
    "TD24", "TD25", "TD28", "TD29", "TD07"})
_SELF_BILLING_REQUIRED = frozenset({"TD21", "TD27"})
_FOREIGN_SELLER_ONLY = frozenset({"TD17", "TD18", "TD19", "TD28"})
_BUYER_VAT_REQUIRED = frozenset({
    "TD16", "TD17", "TD18", "TD19", "TD20", "TD22", "TD23", "TD28", "TD29"})
#: I tipi la cui numerazione è del cessionario: l'unicità si controlla su di lui.
_NUMBERED_BY_BUYER = _BUYER_VAT_REQUIRED
_ORDINARY_TYPES = frozenset(
    {f"TD{n:02d}" for n in (1, 2, 3, 4, 5, 6)} | {f"TD{n}" for n in range(16, 30)})
_SIMPLIFIED_TYPES = frozenset({"TD07", "TD08", "TD09"})
_GENERIC_NATURES = {"ordinary": frozenset({"N2", "N3", "N6"}),
                    "simplified": frozenset({"N2", "N3"})}
_SIMPLIFIED_LIMIT = Decimal("400")
#: 00460 in the specifiche 1.10 still names these two only: RF21 is capped.
_SIMPLIFIED_LIMIT_EXEMPT_REGIMES = frozenset({"RF19", "RF20"})
_CENT = Decimal("0.01")
#: Le caselle del Sistema di Interscambio: non possono essere il destinatario.
_SDI_PEC_DOMAIN = "pec.fatturapa.it"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el: ET.Element | None, name: str) -> ET.Element | None:
    if el is None:
        return None
    return next((c for c in el if _local(c.tag) == name), None)


def _find(el: ET.Element | None, path: str) -> ET.Element | None:
    for name in path.split("/"):
        el = _child(el, name)
        if el is None:
            return None
    return el


def _findall(el: ET.Element | None, path: str) -> list[ET.Element]:
    *parents, last = path.split("/")
    for name in parents:
        el = _child(el, name)
    if el is None:
        return []
    return [c for c in el if _local(c.tag) == last]


def _text(el: ET.Element | None, path: str) -> str | None:
    found = _find(el, path)
    if found is None or found.text is None:
        return None
    return found.text.strip() or None


#: The widest number any FatturaPA amount type allows: 11 integer digits.
_WIDEST = Decimal("1e12")


def _dec(value: str | None) -> Decimal | None:
    """The number in ``value``, or ``None`` when it is not one SdI could read.

    «NaN», «Infinity» and «1e999» are valid ``Decimal`` literals: the first two
    made every comparison raise, the third every rounding, and the simulator
    stopped with ``InvalidOperation`` instead of answering with its code.
    """
    if value is None:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    return number if number.is_finite() and abs(number) < _WIDEST else None


def _round2(value: Decimal) -> Decimal:
    """«Per difetto se la terza cifra è inferiore a 5, per eccesso se uguale o
    superiore»: l'arrotondamento che le specifiche descrivono."""
    from decimal import ROUND_HALF_UP
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _iso_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def unwrap_p7m(content: bytes) -> bytes:
    """Il file XML dentro una busta CAdES, quando c'è una busta.

    Non verifica la firma: la cerca soltanto per poter leggere ciò che è stato
    firmato. Una busta scritta a blocchi (BER indefinito) spezza il contenuto e
    qui non si ricompone: in quel caso torna i byte com'erano, e il controllo
    di formato dirà che il file non si legge.
    """
    start = content.find(b"<?xml")
    if start < 0:
        for marker in (b"<p:FatturaElettronica", b"<FatturaElettronica", b"<ns"):
            start = content.find(marker)
            if start >= 0:
                break
    if start < 0:
        return content
    end = -1
    for closing in (b"FatturaElettronicaSemplificata>", b"FatturaElettronica>"):
        end = content.rfind(closing)
        if end >= 0:
            end += len(closing)
            break
    return content[start:end] if end > start else content[start:]


@dataclass
class SdiRegistry:
    """La memoria del Sistema di Interscambio simulato.

    Due cose che SdI sa e un file non dice: cosa è già stato trasmesso, e quali
    identificativi esistono. La prima si riempie da sola a ogni file ricevuto;
    la seconda la riempie chi prova, per far scattare i controlli d'anagrafe.
    """

    #: I nomi file già ricevuti, anche dei file scartati (controllo 00002).
    filenames: set[str] = field(default_factory=set)
    #: Le fatture già accettate (controllo 00404).
    documents: set[tuple] = field(default_factory=set)
    #: Codici destinatario che devono risultare inesistenti (00311) o non
    #: attivi (00312).
    unknown_recipient_codes: set[str] = field(default_factory=set)
    inactive_recipient_codes: set[str] = field(default_factory=set)
    #: Identificativi fiscali che devono risultare assenti dall'anagrafe
    #: tributaria (00301 per il cedente, 00305/00306 per il cessionario).
    unknown_tax_ids: set[str] = field(default_factory=set)
    #: Codici destinatario il cui canale è irraggiungibile: il file supera i
    #: controlli e la consegna fallisce (mancata consegna).
    unreachable_recipient_codes: set[str] = field(default_factory=set)
    #: Protocolli di dichiarazioni d'intento invalidate dall'Agenzia (00477),
    #: nella forma ``protocollo-progressivo``: «/» o «-» valgono uguale.
    invalidated_intents: set[str] = field(default_factory=set)
    #: Gruppi IVA: partita IVA del gruppo → codici fiscali dei partecipanti
    #: (00321, 00322 per il cedente; 00325, 00326, 00327 per il cessionario).
    vat_groups: dict[str, set[str]] = field(default_factory=dict)

    def reset(self) -> None:
        self.filenames.clear()
        self.documents.clear()


@dataclass
class SdiFile:
    """Ciò che SdI legge in un file, più l'esito dei suoi controlli."""

    #: ``FPR12`` | ``FPA12`` | ``FSM10``; ``None`` se il file non si legge.
    format: str | None = None
    simplified: bool = False
    recipient_code: str = ""
    recipient_pec: str | None = None
    recipient_name: str = ""
    seller_country: str = ""
    seller_id: str = ""
    buyer_country: str | None = None
    buyer_vat: str | None = None
    buyer_tax_code: str | None = None
    #: Un elemento per ogni fattura del file: ``(tipo, data, numero)``.
    documents: list[tuple[str, date | None, str]] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    #: Le chiavi di unicità da registrare se il file viene accettato.
    keys: list[tuple] = field(default_factory=list)

    @property
    def public_administration(self) -> bool:
        return self.format == "FPA12"

    @property
    def accepted(self) -> bool:
        return not any(f.blocking for f in self.findings)

    @property
    def has_delivery_channel(self) -> bool:
        """SdI sa dove recapitare: un codice destinatario vero, o una PEC.

        ``0000000`` senza PEC (un consumatore, o chi non ha comunicato un
        canale) e ``XXXXXXX`` (un cliente estero) non hanno recapito: il file è
        accettato, la fattura è emessa, e al trasmittente arriva una ricevuta
        di impossibilità di recapito.
        """
        if self.public_administration:
            return True
        if self.recipient_code in ("0000000", "XXXXXXX", ""):
            return bool(self.recipient_pec)
        return True


def _finding(code: str, detail: str = "", *, location: str | None = None) -> Finding:
    info = describe_sdi_error(code)
    message = info.description if info else code
    if detail:
        message = f"{message}: {detail}"
    return Finding(code=code, message=message, rule_set="sdi", location=location,
                   hint=info.hint if info else "")


def _rate_key(rate: Decimal) -> str:
    return f"{rate:.2f}"


def _italian_id_ok(value: str) -> bool:
    return validate_tax_id_full("IT", value, pattern=r"\d{11}")


class _Checker:
    """Un file, i suoi controlli. Tiene insieme il risultato mentre si riempie."""

    def __init__(self, registry: SdiRegistry, received_on: date) -> None:
        self.registry = registry
        self.received_on = received_on
        self.result = SdiFile()

    def add(self, code: str, detail: str = "", *, location: str | None = None) -> None:
        self.result.findings.append(_finding(code, detail, location=location))

    # ── intestazione ──────────────────────────────────────────────────
    def header(self, root: ET.Element, header: ET.Element) -> None:
        r = self.result
        versione = root.get("versione") or ""
        formato = _text(header, "DatiTrasmissione/FormatoTrasmissione") or ""
        r.format = formato or versione or None
        if versione != formato:
            self.add("00428", f"versione «{versione}», FormatoTrasmissione «{formato}»",
                     location="1.1.3 FormatoTrasmissione")
        expected = {"FSM10"} if r.simplified else {"FPR12", "FPA12"}
        if formato and formato not in expected:
            self.add("00200", f"FormatoTrasmissione «{formato}» non ammesso per questo schema",
                     location="1.1.3 FormatoTrasmissione")

        code = _text(header, "DatiTrasmissione/CodiceDestinatario") or ""
        r.recipient_code = code
        r.recipient_pec = _text(header, "DatiTrasmissione/PECDestinatario")
        if not r.simplified and (
                (formato == "FPA12" and len(code) == 7) or (formato == "FPR12" and len(code) == 6)):
            self.add("00427", f"«{code}» con formato {formato}", location="1.1.4 CodiceDestinatario")
        elif not re.fullmatch(r"[A-Z0-9]{6,7}", code):
            self.add("00311", f"«{code}»", location="1.1.4 CodiceDestinatario")
        elif code in self.registry.unknown_recipient_codes:
            self.add("00311", f"«{code}» non esiste", location="1.1.4 CodiceDestinatario")
        elif code in self.registry.inactive_recipient_codes:
            self.add("00312", f"«{code}»", location="1.1.4 CodiceDestinatario")
        if r.recipient_pec and r.recipient_pec.lower().rsplit("@", 1)[-1] == _SDI_PEC_DOMAIN:
            self.add("00330", f"«{r.recipient_pec}» è una casella del Sistema di Interscambio",
                     location="PECDestinatario")

        # Trasmittente.
        tx_country = _text(header, "DatiTrasmissione/IdTrasmittente/IdPaese") or ""
        tx_code = _text(header, "DatiTrasmissione/IdTrasmittente/IdCodice") or ""
        if tx_country == "IT" and not (
                _italian_id_ok(tx_code) or validate_codice_fiscale(tx_code)):
            self.add("00300", f"«{tx_code}»", location="1.1.1.2 IdCodice")

        # Cedente.
        seller = _child(header, "CedentePrestatore")
        seller_data = seller if r.simplified else _child(seller, "DatiAnagrafici")
        r.seller_country = _text(seller_data, "IdFiscaleIVA/IdPaese") or ""
        r.seller_id = _text(seller_data, "IdFiscaleIVA/IdCodice") or ""
        if r.seller_country == "IT" and (
                not _italian_id_ok(r.seller_id) or r.seller_id in self.registry.unknown_tax_ids):
            self.add("00301", f"«{r.seller_id}»", location="CedentePrestatore/IdFiscaleIVA")
        self.seller_regime = _text(seller_data, "RegimeFiscale") or ""
        self.seller_tax_code = _text(seller_data, "CodiceFiscale")
        # The schema of the day the file arrives: RF21 exists from schema 1.2.4
        # (specifiche 1.10), which SdI accepts from 11 January 2027. A file is
        # checked on arrival, so the date that counts is `received_on`.
        schema = FatturaPASchema.for_transmission(self.received_on)
        if self.seller_regime not in schema.tax_regimes:
            self.add("00200", f"RegimeFiscale «{self.seller_regime}» non ammesso dallo schema "
                     f"{schema.value} in vigore il {self.received_on:%d/%m/%Y}",
                     location="CedentePrestatore RegimeFiscale")

        # Cessionario.
        buyer = _child(header, "CessionarioCommittente")
        buyer_data = _child(buyer, "IdentificativiFiscali" if r.simplified else "DatiAnagrafici")
        r.buyer_country = _text(buyer_data, "IdFiscaleIVA/IdPaese")
        r.buyer_vat = _text(buyer_data, "IdFiscaleIVA/IdCodice")
        r.buyer_tax_code = _text(buyer_data, "CodiceFiscale")
        names = _child(buyer, "AltriDatiIdentificativi") if r.simplified else \
            _child(buyer_data, "Anagrafica")
        r.recipient_name = _text(names, "Denominazione") or " ".join(
            part for part in (_text(names, "Nome"), _text(names, "Cognome")) if part)
        if not r.buyer_vat and not r.buyer_tax_code:
            self.add("00417", location="CessionarioCommittente")
        if r.buyer_vat and r.buyer_country == "IT" and (
                not _italian_id_ok(r.buyer_vat) or r.buyer_vat in self.registry.unknown_tax_ids):
            self.add("00305", f"«{r.buyer_vat}»", location="CessionarioCommittente/IdFiscaleIVA")
        if r.buyer_tax_code and not r.buyer_vat and (
                not validate_codice_fiscale(r.buyer_tax_code)
                or r.buyer_tax_code in self.registry.unknown_tax_ids):
            self.add("00306", f"«{r.buyer_tax_code}»",
                     location="CessionarioCommittente/CodiceFiscale")
        if code == "XXXXXXX" and not (r.buyer_vat and (r.buyer_country or "IT") != "IT"):
            self.add("00313", location="1.1.4 CodiceDestinatario")
        self._vat_groups()
        if r.seller_country and r.buyer_country and "IT" not in (r.seller_country, r.buyer_country):
            self.add("00476", f"cedente {r.seller_country}, cessionario {r.buyer_country}")

        # Rappresentante fiscale e terzo intermediario.
        for path in ("RappresentanteFiscale/DatiAnagrafici/IdFiscaleIVA",
                     "TerzoIntermediarioOSoggettoEmittente/DatiAnagrafici/IdFiscaleIVA"):
            other = _find(header, path)
            if other is not None and _text(other, "IdPaese") == "IT" and not _italian_id_ok(
                    _text(other, "IdCodice") or ""):
                self.add("00303", f"«{_text(other, 'IdCodice')}»", location=path.split("/")[0])

    def _vat_groups(self) -> None:
        """I gruppi IVA (specifiche 1.9.1, 1.2.1 e 1.4.1): con la partita IVA del
        gruppo serve il codice fiscale di un partecipante; il codice fiscale del
        gruppo, da solo, non identifica il cessionario (00327, dal 15 maggio 2026)."""
        r = self.result
        groups = self.registry.vat_groups
        if not groups:
            return
        if r.seller_country == "IT" and r.seller_id in groups:
            members = groups[r.seller_id]
            if not self.seller_tax_code:
                self.add("00322", f"«{r.seller_id}»", location="CedentePrestatore/CodiceFiscale")
            elif self.seller_tax_code not in members:
                self.add("00321", f"«{self.seller_tax_code}»",
                         location="CedentePrestatore/CodiceFiscale")
        if r.buyer_vat and (r.buyer_country or "IT") == "IT" and r.buyer_vat in groups:
            members = groups[r.buyer_vat]
            if not r.buyer_tax_code:
                self.add("00326", f"«{r.buyer_vat}»",
                         location="CessionarioCommittente/CodiceFiscale")
            elif r.buyer_tax_code not in members:
                self.add("00325", f"«{r.buyer_tax_code}»",
                         location="CessionarioCommittente/CodiceFiscale")
        elif not r.buyer_vat and r.buyer_tax_code in groups:
            self.add("00327", f"«{r.buyer_tax_code}»",
                     location="CessionarioCommittente/CodiceFiscale")

    def _same_party(self) -> bool:
        r = self.result
        if r.buyer_vat:
            return (r.seller_country, r.seller_id) == (r.buyer_country or "IT", r.buyer_vat)
        return bool(self.seller_tax_code) and self.seller_tax_code == r.buyer_tax_code

    # ── corpo: comune ─────────────────────────────────────────────────
    def body_common(self, doc_type: str, issued: date | None, number: str,
                    linked: list[date], art73: bool, where: str) -> None:
        r = self.result
        allowed = _SIMPLIFIED_TYPES if r.simplified else _ORDINARY_TYPES
        if doc_type not in allowed:
            self.add("00200", f"TipoDocumento «{doc_type}» non ammesso per questo schema",
                     location=f"{where} TipoDocumento")
        if issued is None:
            self.add("00200", "Data mancante o non leggibile", location=f"{where} Data")
        elif issued > self.received_on:
            self.add("00403", f"{issued.isoformat()} dopo il {self.received_on.isoformat()}",
                     location=f"{where} Data")
        if not any(ch.isdigit() for ch in number):
            self.add("00425", f"«{number}»", location=f"{where} Numero")
        for other in linked:
            if issued is not None and issued < other:
                self.add("00418", f"{issued.isoformat()} prima del {other.isoformat()}",
                         location=f"{where} Data")
                break

        same = self._same_party()
        if doc_type in _SELF_BILLING_FORBIDDEN and same:
            self.add("00471", doc_type, location=f"{where} TipoDocumento")
        if doc_type in _SELF_BILLING_REQUIRED and not same:
            self.add("00472", doc_type, location=f"{where} TipoDocumento")
        if doc_type in _FOREIGN_SELLER_ONLY and r.seller_country == "IT":
            self.add("00473", f"{doc_type} con cedente italiano", location=f"{where} TipoDocumento")
        if doc_type == "TD29" and r.seller_country != "IT":
            self.add("00473", f"TD29 con cedente {r.seller_country}",
                     location=f"{where} TipoDocumento")
        if doc_type in _BUYER_VAT_REQUIRED and not r.buyer_vat:
            self.add("00475", doc_type, location="CessionarioCommittente/IdFiscaleIVA")

        # Unicità: emittente, anno, numero — e la nota di credito a parte.
        issuer = (r.buyer_country or "IT", r.buyer_vat or r.buyer_tax_code or "") \
            if doc_type in _NUMBERED_BY_BUYER else (r.seller_country, r.seller_id)
        period: object = issued if art73 else (issued.year if issued else None)
        key = (issuer, period, number.strip().upper(), doc_type in ("TD04", "TD08"))
        if key in r.keys:
            self.add("00409", f"numero «{number}»", location=f"{where} Numero")
        elif key in self.registry.documents:
            self.add("00404", f"numero «{number}» del {period}", location=f"{where} Numero")
        r.keys.append(key)
        r.documents.append((doc_type, issued, number))

    # ── corpo: fattura ordinaria ──────────────────────────────────────
    def ordinary_body(self, body: ET.Element, index: int) -> None:
        where = f"fattura {index}:" if index else ""
        doc = _find(body, "DatiGenerali/DatiGeneraliDocumento")
        if doc is None:
            self.add("00200", "DatiGeneraliDocumento mancante")
            return
        doc_type = _text(doc, "TipoDocumento") or ""
        issued = _iso_date(_text(doc, "Data"))
        linked = [d for d in (_iso_date(_text(ref, "Data")) for ref in
                              _findall(body, "DatiGenerali/DatiFattureCollegate")) if d]
        self.body_common(doc_type, issued, _text(doc, "Numero") or "", linked,
                         _text(doc, "Art73") == "SI", where)

        lines = _findall(body, "DatiBeniServizi/DettaglioLinee")
        funds = _findall(doc, "DatiCassaPrevidenziale")
        summaries = _findall(body, "DatiBeniServizi/DatiRiepilogo")
        has_withholding = bool(_findall(doc, "DatiRitenuta"))
        if not lines:
            self.add("00200", "DettaglioLinee mancante", location=f"{where} DatiBeniServizi")
        if not summaries:
            self.add("00200", "DatiRiepilogo mancante", location=f"{where} DatiBeniServizi")

        rates: dict[str, Decimal] = {}          # aliquota → Σ righe + cassa
        natures: set[str] = set()
        generic = _GENERIC_NATURES["ordinary"]
        after_2021 = issued is None or issued >= date(2021, 1, 1)

        for sm in _findall(doc, "ScontoMaggiorazione"):
            if _text(sm, "Percentuale") is None and _text(sm, "Importo") is None:
                self.add("00437", location=f"{where} 2.1.1.8 ScontoMaggiorazione")

        for line in lines:
            n = _text(line, "NumeroLinea") or "?"
            at = f"{where} riga {n}"
            rate = _dec(_text(line, "AliquotaIVA"))
            nature = _text(line, "Natura")
            price = _dec(_text(line, "PrezzoUnitario"))
            total = _dec(_text(line, "PrezzoTotale"))
            if rate is None or price is None or total is None:
                self.add("00200", "AliquotaIVA, PrezzoUnitario o PrezzoTotale non leggibili",
                         location=at)
                continue
            if Decimal("0") < rate < Decimal("1"):
                self.add("00424", f"«{_text(line, 'AliquotaIVA')}»", location=at)
            if rate == 0 and not nature:
                self.add("00400", location=at)
            if rate != 0 and nature and doc_type != "TD16":
                self.add("00401", f"natura {nature} con aliquota {rate}", location=at)
            if nature and nature in generic and after_2021:
                self.add("00445", f"«{nature}»", location=at)
            if _text(line, "Ritenuta") == "SI" and not has_withholding:
                self.add("00411", location=at)
            if doc_type == "TD21" and rate == 0:
                self.add("00474", location=at)
            for data in _findall(line, "AltriDatiGestionali"):
                if (_text(data, "TipoDato") or "").upper() != "INTENTO":
                    continue
                protocol = "".join((_text(data, "RiferimentoTesto") or "").split()).replace("/", "-")
                invalid = {p.replace("/", "-") for p in self.registry.invalidated_intents}
                if protocol in invalid:
                    self.add("00477", f"dichiarazione «{protocol}»", location=at)

            unit = price
            for sm in _findall(line, "ScontoMaggiorazione"):
                kind = _text(sm, "Tipo")
                amount = _dec(_text(sm, "Importo"))
                percent = _dec(_text(sm, "Percentuale"))
                if amount is None and percent is None:
                    self.add("00438", location=at)
                    continue
                step = amount if amount is not None else unit * (percent or 0) / Decimal("100")
                unit = unit + step if kind == "MG" else unit - step
            quantity = _dec(_text(line, "Quantita"))
            expected = unit * (quantity if quantity is not None else Decimal("1"))
            if abs(expected - total) > _CENT:
                self.add("00423", f"PrezzoTotale {total}, atteso {expected:.8f}", location=at)

            key = _rate_key(rate)
            rates[key] = rates.get(key, Decimal("0")) + total
            if nature:
                natures.add(nature)

        for fund in funds:
            rate = _dec(_text(fund, "AliquotaIVA"))
            amount = _dec(_text(fund, "ImportoContributoCassa"))
            nature = _text(fund, "Natura")
            at = f"{where} cassa {_text(fund, 'TipoCassa') or ''}".rstrip()
            if rate is None or amount is None:
                self.add("00200", "DatiCassaPrevidenziale non leggibile", location=at)
                continue
            if Decimal("0") < rate < Decimal("1"):
                self.add("00424", f"«{_text(fund, 'AliquotaIVA')}»", location=at)
            if rate == 0 and not nature:
                self.add("00413", location=at)
            if rate != 0 and nature:
                self.add("00414", location=at)
            if nature and nature in generic and after_2021:
                self.add("00445", f"«{nature}»", location=at)
            if _text(fund, "Ritenuta") == "SI" and not has_withholding:
                self.add("00415", location=at)
            key = _rate_key(rate)
            rates[key] = rates.get(key, Decimal("0")) + amount
            if nature:
                natures.add(nature)

        declared: dict[str, Decimal] = {}
        rounding: dict[str, Decimal] = {}
        summary_natures: set[str] = set()
        for summary in summaries:
            rate = _dec(_text(summary, "AliquotaIVA"))
            taxable = _dec(_text(summary, "ImponibileImporto"))
            tax = _dec(_text(summary, "Imposta"))
            nature = _text(summary, "Natura")
            if rate is None or taxable is None or tax is None:
                self.add("00200", "DatiRiepilogo non leggibile", location=f"{where} riepilogo")
                continue
            at = f"{where} riepilogo {rate:.2f}%"
            if Decimal("0") < rate < Decimal("1"):
                self.add("00424", f"«{_text(summary, 'AliquotaIVA')}»", location=at)
            if rate == 0 and not nature:
                self.add("00429", location=at)
            if rate != 0 and nature and doc_type != "TD16":
                self.add("00430", f"natura {nature}", location=at)
            if nature and nature in generic and after_2021:
                self.add("00445", f"«{nature}»", location=at)
            if nature and nature.startswith("N6") and _text(summary, "EsigibilitaIVA") == "S":
                self.add("00420", location=at)
            expected_tax = _round2(rate * taxable / Decimal("100"))
            if abs(expected_tax - tax) > _CENT:
                self.add("00421", f"Imposta {tax}, attesa {expected_tax}", location=at)
            key = _rate_key(rate)
            declared[key] = declared.get(key, Decimal("0")) + taxable
            rounding[key] = rounding.get(key, Decimal("0")) + (
                _dec(_text(summary, "Arrotondamento")) or Decimal("0"))
            if nature:
                summary_natures.add(nature)

        missing = sorted(set(rates) - set(declared))
        if missing and summaries:
            detail = ", ".join(f"{m}%" for m in missing)
            self.add("00419", detail, location=f"{where} DatiRiepilogo")
            self.add("00443", detail, location=f"{where} DatiRiepilogo")
        if natures - summary_natures and summaries:
            self.add("00444", ", ".join(sorted(natures - summary_natures)),
                     location=f"{where} DatiRiepilogo")
        for key, taxable in declared.items():
            expected = rates.get(key, Decimal("0")) + rounding.get(key, Decimal("0"))
            if abs(expected - taxable) > Decimal("1"):
                self.add("00422", f"ImponibileImporto {taxable}, atteso {expected:.2f}",
                         location=f"{where} riepilogo {key}%")

    # ── corpo: fattura semplificata ───────────────────────────────────
    def simplified_body(self, body: ET.Element, index: int) -> None:
        where = f"fattura {index}:" if index else ""
        doc = _find(body, "DatiGenerali/DatiGeneraliDocumento")
        if doc is None:
            self.add("00200", "DatiGeneraliDocumento mancante")
            return
        doc_type = _text(doc, "TipoDocumento") or ""
        issued = _iso_date(_text(doc, "Data"))
        rectified = _find(body, "DatiGenerali/DatiFatturaRettificata")
        linked = [d for d in [_iso_date(_text(rectified, "DataFR"))] if d]
        self.body_common(doc_type, issued, _text(doc, "Numero") or "", linked, False, where)

        blocks = _findall(body, "DatiBeniServizi")
        if not blocks:
            self.add("00200", "DatiBeniServizi mancante", location=where or None)
        total = Decimal("0")
        after_2021 = issued is None or issued >= date(2021, 1, 1)
        for position, block in enumerate(blocks, start=1):
            at = f"{where} voce {position}"
            amount = _dec(_text(block, "Importo"))
            rate = _dec(_text(block, "DatiIVA/Aliquota"))
            tax = _dec(_text(block, "DatiIVA/Imposta"))
            nature = _text(block, "Natura")
            if amount is None:
                self.add("00200", "Importo non leggibile", location=at)
                continue
            total += amount
            if rate is None and tax is None:
                self.add("00200", "DatiIVA senza Imposta e senza Aliquota", location=at)
            if rate is not None and Decimal("0") < rate < Decimal("1"):
                self.add("00424", f"«{_text(block, 'DatiIVA/Aliquota')}»", location=at)
            zero = (rate == 0) if rate is not None else (tax == 0)
            if zero and not nature:
                self.add("00400", location=at)
            if not zero and nature:
                self.add("00401", f"natura {nature}", location=at)
            if nature and nature in _GENERIC_NATURES["simplified"] and after_2021:
                self.add("00445", f"«{nature}»", location=at)
        if (total > _SIMPLIFIED_LIMIT and rectified is None
                and self.seller_regime not in _SIMPLIFIED_LIMIT_EXEMPT_REGIMES):
            self.add("00460", f"{total:.2f} euro", location=f"{where} Importo")


def check_sdi_file(content: bytes, *, filename: str | None = None,
                   received_on: date | None = None, registry: SdiRegistry | None = None,
                   max_size: int = MAX_FILE_SIZE, record: bool = True) -> SdiFile:
    """I controlli di SdI su un file, con i codici dell'Appendice 1.

    ``registry`` è la memoria fra un file e l'altro: senza, i controlli di
    unicità valgono solo dentro il file (un lotto con due numeri uguali). Con
    ``record=True`` il file viene ricordato, come fa SdI: il secondo invio dello
    stesso è un duplicato. Di un file scartato si ricorda solo il nome: la fattura
    corretta riparte con lo stesso numero e un nome nuovo (FAQ di fatturapa.gov.it,
    «Errori frequenti», codice 00002).

    Non solleva mai: un file illeggibile è un esito (``00200``), non
    un'eccezione — esattamente come per chi lo trasmette davvero.
    """
    registry = registry if registry is not None else SdiRegistry()
    checker = _Checker(registry, received_on or fiscal_day(datetime.now(UTC)))
    result = checker.result

    if filename is not None:
        if not _FILENAME.fullmatch(filename):
            checker.add("00001", f"«{filename}»")
        elif filename.lower() in registry.filenames:
            checker.add("00002", f"«{filename}»")
        elif record:
            registry.filenames.add(filename.lower())
    if len(content) > max_size:
        checker.add("00003", f"{len(content)} byte, limite {max_size}")

    payload = unwrap_p7m(content) if not content.lstrip().startswith(b"<") else content
    try:
        root = parse_untrusted(payload)
    except ET.ParseError as exc:
        checker.add("00200", f"XML non leggibile ({exc})")
        return result

    name = _local(root.tag)
    if name not in ("FatturaElettronica", "FatturaElettronicaSemplificata"):
        checker.add("00200", f"radice «{name}» non prevista")
        return result
    result.simplified = name == "FatturaElettronicaSemplificata"
    header = _child(root, "FatturaElettronicaHeader")
    bodies = _findall(root, "FatturaElettronicaBody")
    if header is None or not bodies:
        checker.add("00200", "FatturaElettronicaHeader o FatturaElettronicaBody mancante")
        return result

    checker.header(root, header)
    for index, body in enumerate(bodies, start=1):
        position = index if len(bodies) > 1 else 0
        if result.simplified:
            checker.simplified_body(body, position)
        else:
            checker.ordinary_body(body, position)

    if record and result.accepted:
        registry.documents.update(result.keys)
    return result


# ── le ricevute ───────────────────────────────────────────────────────────

#: Sigla → nome della radice, per i due flussi.
RECEIPT_ROOTS: dict[str, dict[str, str]] = {
    "b2b": {
        "RC": "RicevutaConsegna",
        "NS": "RicevutaScarto",
        "MC": "RicevutaImpossibilitaRecapito",
        "MT": "FileMetadati",
    },
    "pa": {
        "RC": "RicevutaConsegna",
        "NS": "NotificaScarto",
        "MC": "NotificaMancataConsegna",
        "NE": "NotificaEsito",
        "DT": "NotificaDecorrenzaTermini",
        "AT": "AttestazioneTrasmissioneFattura",
        "MT": "MetadatiInvioFile",
    },
}


def sdi_identifier(content: bytes, filename: str = "") -> str:
    """Un ``IdentificativoSdI`` stabile per questo file.

    Dodici cifre che cominciano per 9: lo schema della pubblica amministrazione
    ne ammette al massimo dodici, e gli identificativi veri sono progressivi
    che a quella cifra iniziale non sono arrivati — un numero così, visto in un
    archivio, si riconosce come simulato. È ricavato dal contenuto, quindi lo
    stesso file dà lo stesso identificativo in qualunque processo.
    """
    digest = hashlib.sha256(filename.encode("utf-8") + b"\0" + content).digest()
    # Sei byte: gli stessi da cui l'ambiente ricava il seme del suo
    # identificativo, così i due numeri coincidono anche quando il secondo è
    # ricostruito in un altro processo.
    return "9" + str(int.from_bytes(digest[:6], "big") % 10 ** 11).zfill(11)


def receipt_filename(invoice_filename: str, kind: str, progressive: int = 1) -> str:
    """``IT01234567890_00001_RC_001.xml``: il nome del file fattura senza
    estensione, la sigla del messaggio, un progressivo di tre caratteri."""
    stem = invoice_filename
    for suffix in (".xml.p7m", ".xml", ".zip"):
        if stem.lower().endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    return f"{stem}_{kind}_{progressive:03d}.xml"


def _timestamp(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat()


def _mock_signature(parent: ET.Element, digest_of: bytes) -> None:
    """Una ``ds:Signature`` con la struttura che lo schema pretende.

    Non è una firma: non c'è una chiave, e il valore è la scritta che lo dice.
    C'è perché senza di essa la ricevuta non rispetterebbe lo schema, e chi la
    legge in produzione la trova sempre.
    """
    signature = ET.SubElement(parent, "ds:Signature", {"Id": "MOCK-NON-VALIDA"})
    info = ET.SubElement(signature, "ds:SignedInfo")
    ET.SubElement(info, "ds:CanonicalizationMethod",
                  {"Algorithm": "http://www.w3.org/TR/2001/REC-xml-c14n-20010315"})
    ET.SubElement(info, "ds:SignatureMethod",
                  {"Algorithm": "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"})
    reference = ET.SubElement(info, "ds:Reference", {"URI": ""})
    ET.SubElement(reference, "ds:DigestMethod",
                  {"Algorithm": "http://www.w3.org/2001/04/xmlenc#sha256"})
    ET.SubElement(reference, "ds:DigestValue").text = base64.b64encode(
        hashlib.sha256(digest_of).digest()).decode("ascii")
    ET.SubElement(signature, "ds:SignatureValue").text = base64.b64encode(
        b"FIRMA SIMULATA - NESSUN VALORE").decode("ascii")


def build_receipt(
    kind: str,
    *,
    flow: str,
    sdi_id: str,
    invoice_filename: str,
    content: bytes,
    received_at: datetime,
    event_at: datetime | None = None,
    recipient_code: str = "0000000",
    recipient_name: str = "",
    findings: list[Finding] | None = None,
    positive: bool = True,
    reason: str | None = None,
    document: tuple[str, int] | None = None,
    progressive: int = 1,
    transmission_format: str | None = None,
) -> MockArtifact:
    """Una ricevuta SdI nella forma dello schema ufficiale.

    ``flow`` è ``"b2b"`` (fatture fra privati, ``MessaggiFatturaTypes_v1.0``) o
    ``"pa"`` (pubblica amministrazione, ``MessaggiTypes_v1.1``): i due schemi
    non usano gli stessi nomi né lo stesso namespace, ed è su questa differenza
    che un lettore di ricevute sbaglia.

    ``event_at`` è il momento che la ricevuta attesta (la consegna per una RC,
    la messa a disposizione per una MC); ``received_at`` è T0, quando SdI ha
    ricevuto il file.
    """
    roots = RECEIPT_ROOTS.get(flow)
    if roots is None or kind not in roots:
        raise ValueError(f"ricevuta {kind!r} non prevista per il flusso {flow!r}")
    ns = _NS_B2B if flow == "b2b" else _NS_PA
    root = ET.Element(f"types:{roots[kind]}", {"versione": "1.0"})
    event_at = event_at or received_at
    digest = hashlib.sha256(content).hexdigest()
    message_id = str(int(sdi_id[-9:]) + progressive)

    def el(name: str, text: str | None = None, parent: ET.Element = root) -> ET.Element:
        node = ET.SubElement(parent, name)
        if text is not None:
            node.text = text
        return node

    def recipient() -> None:
        dest = el("Destinatario")
        el("Codice", recipient_code if re.fullmatch(r"[A-Z0-9]{6,7}", recipient_code)
           else "0000000", dest)
        el("Descrizione", recipient_name or "Destinatario", dest)

    def reference() -> None:
        if document is not None:
            ref = el("RiferimentoFattura")
            el("NumeroFattura", document[0][:20], ref)
            el("AnnoFattura", str(document[1]), ref)

    el("IdentificativoSdI", sdi_id)
    if kind == "MT":
        el("NomeFile", invoice_filename)
        if flow == "b2b":
            el("Hash", digest)
        el("CodiceDestinatario", recipient_code)
        el("Formato", transmission_format or ("FPA12" if flow == "pa" else "FPR12"))
        el("TentativiInvio", "1")
        el("MessageId", message_id)
        el("Note", MOCK_NOTE)
    elif kind == "NE":
        el("NomeFile", invoice_filename)
        outcome = el("EsitoCommittente", None)
        outcome.set("versione", "1.0")
        el("IdentificativoSdI", sdi_id, outcome)
        if document is not None:
            ref = el("RiferimentoFattura", None, outcome)
            el("NumeroFattura", document[0][:20], ref)
            el("AnnoFattura", str(document[1]), ref)
        el("Esito", "EC01" if positive else "EC02", outcome)
        if reason:
            el("Descrizione", reason[:255], outcome)
        el("MessageIdCommittente", message_id, outcome)
        el("MessageId", message_id)
        el("Note", MOCK_NOTE)
        _mock_signature(root, content)
    elif kind == "DT":
        reference()
        el("NomeFile", invoice_filename)
        el("Descrizione", (reason or "Decorsi i termini per la notifica di esito da parte "
                                     "del destinatario.")[:255])
        el("MessageId", message_id)
        el("Note", MOCK_NOTE)
        _mock_signature(root, content)
    else:
        el("NomeFile", invoice_filename)
        if flow == "b2b":
            el("Hash", digest)
        el("DataOraRicezione", _timestamp(received_at))
        if kind == "RC":
            el("DataOraConsegna", _timestamp(event_at))
            recipient()
        elif kind == "MC" and flow == "b2b":
            el("DataMessaADisposizione", fiscal_day(event_at).isoformat())
        if kind == "NS":
            errors = el("ListaErrori")
            for finding in (findings or [])[:200]:
                error = el("Errore", None, errors)
                el("Codice", finding.code[:5].rjust(5, "0"), error)
                el("Descrizione", finding.message[:1000 if flow == "b2b" else 255], error)
                if flow == "b2b":
                    el("Suggerimento", finding.hint[:2000], error)
        if kind == "MC":
            el("Descrizione", (reason or (
                "Non è stato possibile recapitare la fattura: è stata messa a disposizione "
                "nell'area riservata del cessionario/committente." if flow == "b2b" else
                "Non è stato possibile recapitare la fattura al destinatario."))[:255])
        if kind == "AT":
            recipient()
        el("MessageId", message_id)
        el("Note", MOCK_NOTE)
        if kind == "AT":
            el("HashFileOriginale", digest)
        _mock_signature(root, content)

    xml = serialize(root, {"types": ns, "ds": _NS_DS})
    return MockArtifact(name=receipt_filename(invoice_filename, kind, progressive),
                        kind=kind, mime="application/xml", content=xml)


def deadline(received_at: datetime, days: int) -> datetime:
    """T0 più i giorni di un termine (15 per l'esito della PA, 10 per l'attestazione)."""
    return received_at + timedelta(days=days)

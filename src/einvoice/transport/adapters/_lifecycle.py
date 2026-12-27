"""I messaggi di ciclo di vita della riforma francese (CDAR): leggerli e scriverli.

I codici, i motivi e gli elementi sono quelli dell'allegato A della norma XP Z12-012, delle regole
(``BR-FR-CDV-Schematron-CDAR.sch``) e degli esempi che FNFE-MPE pubblica in
https://github.com/fnfempe/France_RFE, sotto ``FNFE_RFE_INVOICE``; letti il 2026-12-26.

* Uno stato è un codice di tre cifre: ``205`` è «Approuvée». Quelli sulla consegna li scrivono le
  piattaforme, gli altri chi compra; ``212``, «Encaissée», chi vende.
* Un messaggio nomina la fattura col numero, la data e il SIREN di chi vende. Un ``501`` parla di un file che
  la piattaforma non ha aperto, e al posto del numero ne porta il nome.
* Le ore non dicono il fuso, e la norma nemmeno: qui sono quelle di Parigi.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

from ..._clock import european_clock
from ..._xml import read_root, serialize
from ...errors import ValidationError
from .._hub_inbound import moment, on_day
from ..inbound import RESPONSES
from ._by_rate import divided_by_rate
from ._french_invoice import FRENCH_ADDRESS, FrenchInvoice, FrenchParty
from ._french_rules import VAT_RATES

__all__ = ["LABELS", "REASONS", "Amount", "Step", "amounts_of", "deciding", "justified", "lifecycle_message",
           "message_name", "read_lifecycle"]

_STANDARD = "urn:un:unece:uncefact:data:standard:"
_NAMES = {"rsm": f"{_STANDARD}CrossDomainAcknowledgementAndResponse:100",
          "ram": f"{_STANDARD}ReusableAggregateBusinessInformationEntity:100",
          "udt": f"{_STANDARD}UnqualifiedDataType:100", "qdt": f"{_STANDARD}QualifiedDataType:100"}
_ROOT = f"{{{_NAMES['rsm']}}}CrossDomainAcknowledgementAndResponse"
_INSTANT, _DAY, _PARIS = "%Y%m%d%H%M%S", "%Y%m%d", 1

LABELS = {
    "200": "Déposée", "201": "Emise par la plateforme", "202": "Reçue de la plateforme", "203": "Mise à disposition",
    "204": "Prise en charge", "205": "Approuvée", "206": "Approuvée partiellement", "207": "En litige",
    "208": "Suspendue", "209": "Complétée", "210": "Refusée", "211": "Paiement transmis", "212": "Encaissée",
    "213": "Rejetée", "214": "Visée", "220": "Annulée", "221": "Erreur de routage", "501": "Irrecevable",
}
#: Gli stessi stati che chi compra e chi vende possono scrivere, coi numeri di UNTDID 1373 (``StatusCode``).
_STANDARD_CODES = {"204": "45", "205": "1", "206": "49", "207": "46", "208": "39", "210": "50", "211": "47",
                   "212": "47"}
#: Gli stati di cui il messaggio va anche al portale pubblico.
_TOLD_TO_THE_STATE = frozenset({"210", "212"})

#: I motivi, col nome che hanno nella norma.
_REASON_LABELS = {
    "JUSTIF_ABS": "Justificatif absent ou insuffisant", "AUTRE": "Autre",
    "COORD_BANC_ERR": "Erreur de coordonnées bancaires", "TX_TVA_ERR": "Taux de TVA erroné",
    "MONTANTTOTAL_ERR": "Montant Total Erroné", "CALCUL_ERR": "Erreur de calcul de la facture",
    "NON_CONFORME": "Mention légale manquante", "DOUBLON": "Facture en doublon (déjà émise / reçue)",
    "DEST_INC": "Destinataire inconnu", "DEST_ERR": "Erreur de destinataire", "TRANSAC_INC": "Transaction inconnue",
    "EMMET_INC": "Emetteur inconnu", "CONTRAT_TERM": "Contrat terminé", "DOUBLE_FACT": "Double facture",
    "CMD_ERR": "N° de commande incorrect ou manquant",
    "ADR_ERR": "L'adresse de facturation électronique erronée", "SIRET_ERR": "SIRET erroné ou absent",
    "CODE_ROUTAGE_ERR": "Code routage absent ou erroné", "REF_ERR": "Référence incorrecte",
    "REF_CT_ABSENT": "Référence contractuelle nécessaire pour le traitement de la facture manquante",
    "PU_ERR": "Prix unitaires incorrects", "REM_ERR": "Remise erronée", "QTE_ERR": "Quantité facturée incorrecte",
    "ART_ERR": "Article facturé incorrect", "MODPAI_ERR": "Modalités de paiement incorrectes",
    "QUALITE_ERR": "Qualité d'article livré incorrecte", "LIVR_INCOMP": "Problème de livraison",
}
_ON_LINES = "PU_ERR REM_ERR QTE_ERR ART_ERR MODPAI_ERR QUALITE_ERR LIVR_INCOMP"
_ON_REFERENCES = "CMD_ERR SIRET_ERR CODE_ROUTAGE_ERR REF_CT_ABSENT REF_ERR"
_ON_THE_WHOLE = ("TX_TVA_ERR MONTANTTOTAL_ERR CALCUL_ERR NON_CONFORME DOUBLON DEST_ERR TRANSAC_INC EMMET_INC "
                 "CONTRAT_TERM DOUBLE_FACT ADR_ERR")
#: I motivi di ogni stato che ne vuole uno (BR-FR-CDV-15 e CL-09). ``AUTRE`` vuole una nota.
REASONS = {step: tuple(codes.split()) for step, codes in {
    "206": f"{_ON_REFERENCES} {_ON_LINES} AUTRE",
    "207": f"{_ON_THE_WHOLE} DEST_INC COORD_BANC_ERR {_ON_REFERENCES} {_ON_LINES} AUTRE",
    "208": f"JUSTIF_ABS COORD_BANC_ERR {_ON_REFERENCES}",
    "210": f"{_ON_THE_WHOLE} CMD_ERR REF_CT_ABSENT",
}.items()}
#: Gli stati che vogliono anche un commento (regola G7.25).
_COMMENTED = frozenset({"208", "210"})
#: Le note di credito fra i tipi di documento.
_CREDIT_NOTES = frozenset({"381", "261", "262", "396", "502", "503"})
_TOO_LONG = {"id": 50, "note": 2000}

# ── leggere ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Step:
    """Uno stato di una fattura, detto da un messaggio."""

    code: str
    #: Il numero della fattura; di un ``501``, il nome del file.
    number: str
    issued_on: date | None
    sellers: frozenset[str]
    at: datetime | None
    #: I codici dei motivi, e i motivi scritti per esteso.
    reasons: tuple[str, ...] = ()
    explained: str = ""
    #: Il messaggio è anche per chi riceve la fattura: a lui è arrivata, o alla sua piattaforma.
    both_told: bool = True

    @property
    def of_a_copy(self) -> bool:
        """Il rifiuto di una fattura mandata due volte, alla partenza. Nomina la prima, che resta valida: la
        piattaforma l'aveva già presa."""
        return self.duplicate and not self.both_told

    @property
    def duplicate(self) -> bool:
        return self.code == "213" and bool(self.reasons) and _DUPLICATE.issuperset(self.reasons)

    @property
    def word(self) -> str:
        """Il codice. Una fattura depositata che nessuno ha ricevuto si distingue solo dal motivo."""
        return f"{self.code}/{_NOT_SENT}" if self.code == "200" and _NOT_SENT in self.reasons else self.code

    @property
    def message(self) -> str:
        return self.explained or f"{self.code}: {LABELS.get(self.code, 'stato francese senza nome')}"

    def concerns(self, invoice: FrenchInvoice, filename: str) -> bool:
        """Parla di questa fattura. Ciò che il messaggio non dice non la esclude."""
        if self.code == "501":
            return bool(filename) and self.number == filename
        seller = invoice.seller.siren
        return (self.number == invoice.number and self.issued_on in (None, invoice.issued_on)
                and (not self.sellers or any(one.startswith(seller) for one in self.sellers)))


_NOT_SENT = "NON_TRANSMISE"
#: I motivi di un rifiuto che dicono: questa fattura c'è già.
_DUPLICATE = frozenset({"DOUBLON", "REJ_UNI"})


def read_lifecycle(content: bytes) -> list[Step]:
    """Gli stati in un messaggio: di solito uno.

    :raises ValidationError: non è un messaggio di ciclo di vita.
    """
    root = read_root(content)
    if root.tag != _ROOT:
        raise ValidationError("Il file non è un messaggio di ciclo di vita (CrossDomainAcknowledgementAndResponse)")
    told_to = {_told(one, "ram:RoleCode") for one in root.findall(
        "rsm:ExchangedDocument/ram:RecipientTradeParty", _NAMES)}
    return [_step(told, about, told_to >= {"SE", "BY"})
            for told in root.findall("rsm:AcknowledgementDocument", _NAMES)
            for about in told.findall("ram:ReferenceReferencedDocument", _NAMES)]


def _step(told: ET.Element, about: ET.Element, both_told: bool) -> Step:
    details = about.findall("ram:SpecifiedDocumentStatus", _NAMES)
    seller = (one.text or "" for one in about.findall("ram:IssuerTradeParty/ram:GlobalID", _NAMES))
    return Step(
        _told(about, "ram:ProcessConditionCode"), _told(about, "ram:IssuerAssignedID"),
        on_day(_told(about, "ram:FormattedIssueDateTime/qdt:DateTimeString")[:8]),
        frozenset(filter(None, (one.strip() for one in seller))),
        moment(_told(told, "ram:IssueDateTime/udt:DateTimeString"), _INSTANT, _PARIS),
        tuple(filter(None, (_told(one, "ram:ReasonCode") for one in details))),
        "; ".join(filter(None, map(_explained, details))), both_told)


def _explained(detail: ET.Element) -> str:
    """Un motivo col suo codice, il suo nome e la nota di chi l'ha scritto."""
    code = _told(detail, "ram:ReasonCode")
    told = [": ".join(filter(None, (code, _told(detail, "ram:Reason") or _REASON_LABELS.get(code, "")))),
            *(_plain(note.text) for note in detail.findall("ram:IncludedNote/ram:Content", _NAMES))]
    return ". ".join(filter(None, told))


def _plain(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _told(parent: ET.Element, path: str) -> str:
    return _plain(parent.findtext(path, "", _NAMES))


#: Quanto pesa uno stato. Un rifiuto chiude la fattura, ciò che dice chi compra vale più della consegna, e la
#: consegna più del viaggio. A pari peso vale l'ultimo, e nello stesso istante il codice più alto. Gli altri (il
#: visto, il factoring) non dicono com'è andata.
_CLOSED, _ANSWERED, _AVAILABLE, _UNDERWAY = 4, 3, 2, 1
_WEIGHTS = {**dict.fromkeys(("210", "213", "501"), _CLOSED), "203": _AVAILABLE,
            **dict.fromkeys(("204", "205", "206", "207", "208", "209", "211", "212"), _ANSWERED),
            **dict.fromkeys(("200", "201", "202"), _UNDERWAY)}


def deciding(steps: Iterable[Step]) -> Step | None:
    """Lo stato che dice com'è andata, fra quelli di una fattura che la sua piattaforma ha preso.

    Chi manda due volte la stessa fattura riceve per la seconda un rifiuto che nomina la prima, e la prima
    resta valida. Quel rifiuto non è suo se è dato alla partenza, o se lei era già arrivata a chi compra.
    """
    known = [step for step in steps if step.code in _WEIGHTS and not step.of_a_copy]
    if any(_WEIGHTS[step.code] in (_ANSWERED, _AVAILABLE) for step in known):
        known = [step for step in known if not step.duplicate]
    return max(known, default=None, key=lambda step: (
        _WEIGHTS[step.code], step.at or datetime.min.replace(tzinfo=UTC), step.code))


# ── scrivere ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Amount:
    """Un importo di uno stato: incassato (``MEN``), pagato (``MPA``), approvato (``MAPTTC``). IVA compresa."""

    kind: str
    value: Decimal
    rate: Decimal | None = None
    on: date | None = None


def amounts_of(invoice: FrenchInvoice, code: str, amount: Decimal | None, on: date) -> tuple[Amount, ...]:
    """Gli importi di uno stato. Per un pagamento e un incasso, senza ``amount`` vale ciò che resta da pagare, e
    se era già tutto pagato il totale.

    :raises ValidationError: l'importo non si può dividere fra le aliquote, un'aliquota non è francese, o non c'è
        un importo; o è una nota di credito, di cui la norma non dice come si scrive un pagamento.
    """
    if code == "206" and amount is not None:
        return (Amount("MAPTTC", amount),)
    if code not in ("211", "212"):
        return ()
    if invoice.kind in _CREDIT_NOTES:
        raise ValidationError("Il documento è una nota di credito, e la norma non dice con quali importi se ne "
                              "dichiara il pagamento.")
    paid = amount if amount is not None else invoice.payable or sum(invoice.totals.values(), Decimal(0))
    if code == "211":
        if not paid:
            raise ValidationError("La fattura non dice quanto c'è da pagare, e chi dichiara un pagamento ne scrive "
                                  "l'importo: va in amount.")
        return (Amount("MPA", paid, on=on),)
    parts = divided_by_rate(invoice.totals, paid)
    if not {rate for rate, _part in parts} <= VAT_RATES:
        raise ValidationError("La fattura ha un'aliquota che in Francia non c'è, e un messaggio di incasso non la "
                              "ammette.")
    return tuple(Amount("MEN", part, rate, on) for rate, part in parts)


def justified(name: str, response: str, code: str, reason: str, note: str, explained: Collection[str] = (),
              among: Mapping[str, Collection[str]] = REASONS) -> tuple[str, str]:
    """Il codice del motivo e la nota di uno stato. Un testo al posto del codice diventa la nota di ``AUTRE``,
    dove lo stato lo ammette. A chi rifiuta o sospende la norma chiede un commento: se manca, è il motivo per
    esteso.

    :param explained: gli stati per cui la piattaforma vuole una nota di chi risponde.
    :param among: i motivi di ogni stato, dove la piattaforma ne pubblica un elenco suo.
    :raises ValueError: il motivo manca, o non va con questo stato; o manca la nota.
    """
    allowed = among.get(code, ())
    if not allowed:
        return "", ". ".join(filter(None, (reason, note)))
    known = any(reason in codes for codes in among.values())
    if reason and not known and "AUTRE" in allowed:
        return "AUTRE", ". ".join(filter(None, (reason, note)))
    if reason not in allowed:
        raise ValueError(f"{name}: «{RESPONSES[response]}» vuole un motivo (reason) fra questi: "
                         f"{', '.join(allowed)}")
    if not note and (reason == "AUTRE" or code in explained):
        what = "il motivo AUTRE" if reason == "AUTRE" else f"«{RESPONSES[response]}»"
        raise ValueError(f"{name}: {what} vuole una spiegazione (note)")
    return reason, note or (_REASON_LABELS.get(reason, "") if code in _COMMENTED else "")


def message_name(invoice: FrenchInvoice, code: str, at: datetime) -> str:
    """L'identificativo di un messaggio: il numero della fattura, lo stato e l'istante."""
    tail = f"_{code}_{_written(at)}"
    return f"{invoice.number[-(_TOO_LONG['id'] - len(tail)):]}{tail}"


def lifecycle_message(invoice: FrenchInvoice, code: str, *, from_buyer: bool, at: datetime,
                      received_at: datetime | None = None, reason: str = "", note: str = "",
                      amounts: Iterable[Amount] = ()) -> bytes:
    """Il messaggio con cui chi compra, o chi vende, dà uno stato a una fattura.

    :param reason: uno dei :data:`REASONS` dello stato.
    :raises ValidationError: alla fattura manca un dato che il messaggio deve portare.
    """
    issuer, other = (invoice.buyer, invoice.seller) if from_buyer else (invoice.seller, invoice.buyer)
    _check(invoice, issuer, other, at_seller=from_buyer)
    root = ET.Element("rsm:CrossDomainAcknowledgementAndResponse")
    context = _add(root, "rsm:ExchangedDocumentContext")
    _add(_add(context, "ram:BusinessProcessSpecifiedDocumentContextParameter"), "ram:ID", "REGULATED")
    _add(_add(context, "ram:GuidelineSpecifiedDocumentContextParameter"), "ram:ID", "urn.cpro.gouv.fr:1p0:CDV:invoice")
    header = _add(root, "rsm:ExchangedDocument")
    _add(header, "ram:ID", message_name(invoice, code, at))
    _add(header, "ram:Name", f"{invoice.number} {LABELS[code]}")
    _instant(header, "ram:IssueDateTime", at)
    _add(_add(header, "ram:SenderTradeParty"), "ram:RoleCode", "WK")
    _party(header, "ram:IssuerTradeParty", issuer, "BY" if from_buyer else "SE")
    recipient = _party(header, "ram:RecipientTradeParty", other, "SE" if from_buyer else "BY")
    _add(_add(recipient, "ram:URIUniversalCommunication"), "ram:URIID", other.address, schemeID=other.scheme)
    if code in _TOLD_TO_THE_STATE:
        state = _add(header, "ram:RecipientTradeParty")
        _add(state, "ram:GlobalID", "0000", schemeID="0238")
        _add(state, "ram:Name", "PPF")
        _add(state, "ram:RoleCode", "DFH")
    told = _add(root, "rsm:AcknowledgementDocument")
    _add(_add(told, "ram:MultipleReferencesIndicator"), "udt:Indicator", "false")
    _add(told, "ram:TypeCode", "23")
    _instant(told, "ram:IssueDateTime", at)
    about = _reference(told, invoice, code, received_at)
    amounts = tuple(amounts)
    if reason or note or amounts:
        _detail(about, reason, note, amounts, invoice.currency)
    return serialize(root, _NAMES)


def _check(invoice: FrenchInvoice, issuer: FrenchParty, other: FrenchParty, *, at_seller: bool) -> None:
    missing = [what for kept, what in (
        (invoice.number and invoice.issued_on, "il numero o la data"),
        (invoice.seller.siren, "il SIREN di chi vende"), (issuer.siren, "il SIREN di chi risponde"),
        (other.siren and other.address and other.scheme,
         f"l'indirizzo elettronico di chi {'vende' if at_seller else 'compra'}")) if not kept]
    if missing:
        raise ValidationError(f"La fattura non porta {', né '.join(missing)}: un messaggio di ciclo di vita li deve "
                              f"scrivere. Gli indirizzi francesi hanno lo schema {FRENCH_ADDRESS}.")


def _reference(told: ET.Element, invoice: FrenchInvoice, code: str, received_at: datetime | None) -> ET.Element:
    """La fattura di cui si parla, e il suo stato."""
    about = _add(told, "ram:ReferenceReferencedDocument")
    _add(about, "ram:IssuerAssignedID", invoice.number)
    _add(about, "ram:StatusCode", _STANDARD_CODES[code])
    _add(about, "ram:TypeCode", invoice.kind)
    if received_at is not None:
        _instant(about, "ram:ReceiptDateTime", received_at)
    if invoice.issued_on is not None:
        _add(_add(about, "ram:FormattedIssueDateTime"), "qdt:DateTimeString", f"{invoice.issued_on:{_DAY}}",
             format="102")
    _add(about, "ram:ProcessConditionCode", code)
    _add(about, "ram:ProcessCondition", LABELS[code])
    _add(_add(about, "ram:IssuerTradeParty"), "ram:GlobalID", invoice.seller.siren, schemeID="0002")
    return about


def _detail(about: ET.Element, reason: str, note: str, amounts: Iterable[Amount], currency: str) -> None:
    detail = _add(about, "ram:SpecifiedDocumentStatus")
    if reason:
        _add(detail, "ram:ReasonCode", reason)
        _add(detail, "ram:Reason", _REASON_LABELS[reason])
    _add(detail, "ram:SequenceNumeric", "1")
    if note:
        _add(_add(detail, "ram:IncludedNote"), "ram:Content", note[:_TOO_LONG["note"]])
    for amount in amounts:
        part = _add(detail, "ram:SpecifiedDocumentCharacteristic")
        _add(part, "ram:TypeCode", amount.kind)
        _add(_add(part, "ram:ValueChangedIndicator"), "udt:IndicatorString", "false")
        _add(part, "ram:ValueAmount", format(amount.value, "f"), currencyID=currency)
        if amount.on is not None:
            _add(_add(part, "ram:ValueDateTime"), "udt:DateTimeString", f"{amount.on:{_DAY}}", format="102")
        if amount.rate is not None:
            _add(part, "ram:ValuePercent", f"{amount.rate:.2f}")


def _party(header: ET.Element, name: str, party: FrenchParty, role: str) -> ET.Element:
    found = _add(header, name)
    _add(found, "ram:GlobalID", party.siren, schemeID="0002")
    if party.name:
        _add(found, "ram:Name", party.name)
    _add(found, "ram:RoleCode", role)
    return found


def _written(at: datetime) -> str:
    """Un istante sull'orologio di Parigi."""
    return f"{european_clock(at, _PARIS):{_INSTANT}}"


def _instant(parent: ET.Element, name: str, at: datetime) -> None:
    _add(_add(parent, name), "udt:DateTimeString", _written(at), format="204")


def _add(parent: ET.Element, name: str, text: str | None = None, **attributes: str) -> ET.Element:
    child = ET.SubElement(parent, name, attributes)
    child.text = text
    return child

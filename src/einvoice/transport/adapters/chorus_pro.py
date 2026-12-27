"""Chorus Pro: le fatture al settore pubblico francese, da mandare e da ricevere.

L'accesso è nell'articolo KB0011554 di AIFE (7/9/2026); percorsi e campi sono nello swagger «AIFE -
Chorus Pro - Factures», che AIFE pubblica su data.gouv.fr, e nell'allegato «Services API» V6.2 del
18/12/2026 (articolo KB0011471). Tutto letto il 2026-12-26.

* **Ogni chiamata è una POST in JSON**, anche una lettura: quelle si ripetono qui, un deposito mai.
  Chorus Pro dice di no con un 200 e il motivo in ``codeRetour``.
* **L'invio** deposita il file e dà il numero del flusso, che è ``provider_id``. I controlli
  vengono dopo: una fattura rifiutata lì non compare fra quelle inviate, e il motivo è nel
  resoconto del flusso (``consulterCRDetaille``). Quel servizio sta in un'altra API di PISTE,
  «Transverses», il cui percorso si legge solo dopo l'accesso: chi l'ha letto lo passa in
  ``extra["report_path"]``.
* **Ciò che arriva** si elenca dalla data dell'ultimo cambio di stato, così una fattura messa a
  disposizione tardi non sfugge. Una già presa ricompare quando il suo stato cambia. Le fatture
  dei lavori pubblici hanno una ricerca loro, e qui non ci sono. Lo scarico dà un pivot
  (:class:`~._chorus_pivot.PivotDocument`) e segna la fattura come scaricata: è il segno che
  lascia anche una persona dal portale, quindi ``confirm`` non c'è.
* **La risposta** è lo stato che chi riceve dà alla fattura. ``accepted`` diventa «Mandatée»:
  Chorus Pro non ha un «approvata», e quello stato dice che l'ordine di pagamento è fatto.
"""
from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from ..._clock import european_clock, start_of
from ...errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
    ValidationError,
)
from ...formats.base import RenderedDocument
from ...models import Invoice
from ...naming import safe_filename
from ...parsing import detect_standard, parse_invoice
from .._fields import identifier
from .._http import require_receipt
from .._hub_inbound import document_bytes, moment
from ..base import STATUS_PENDING, STATUS_UNKNOWN, Recovery, SubmissionResult, TransportConfig, TransportStatus
from ..generic_hub import GenericHubTransport
from ..inbound import RESPONSES, ReceivedDocument, ReceivedPage, invoices_in
from ._chorus_pivot import PivotDocument, padded_base64
from ._reading import read_again

if TYPE_CHECKING:
    from ..presets.model import ProviderPreset

__all__ = ["ChorusProTransport"]


@dataclass(frozen=True)
class _Service:
    """Una chiamata: dove sta, e come dice di no."""

    path: str
    #: Codice → che cosa vuol dire. ``libelle`` può portarne solo la sigla (``GDP_MSG_11.021``).
    codes: Mapping[str, str]
    #: I codici che non parlano della richiesta.
    kinds: Mapping[str, type[ProviderError]] = field(default_factory=dict)
    #: Il codice di una ricerca che non trova niente.
    nothing: str = ""


# I codici sono quelli dell'allegato «Vue détaillée des services API B2G» V1.1 (dicembre 2026).
_DEPOSIT = _Service("/cpro/factures/v1/deposer/flux", {
    "20000": "l'antivirus ha fermato il file", "20001": "il file è troppo grande",
    "20002": "l'estensione del file non è ammessa",
    "20004": "l'account tecnico non è abilitato a depositare fatture",
    "20005": "il file non è nel formato dichiarato", "20006": "il file non si è caricato, e non è stato preso",
    "20007": "il file non è in base64",
}, {"20004": CredentialsRejected, "20006": ProviderUnreachable})
_SENT = _Service("/cpro/factures/v1/rechercher/fournisseur", {
    "20000": "un parametro della ricerca è sbagliato",
    "20001": "l'account tecnico non è attivo, o non è collegato all'azienda che emette",
}, {"20001": CredentialsRejected}, nothing="20002")
_RECEIVED = _Service("/cpro/factures/v1/rechercher/recipiendaire", {
    "20001": "il periodo comincia dopo la fine"}, nothing="20000")
_DOWNLOAD = _Service("/cpro/factures/v1/telecharger/groupe", {
    "20003": "la fattura non c'è",
    "20004": "l'account tecnico non è attivo, o non è collegato al servizio che riceve la fattura",
    "20005": "la fattura è una bozza, o è stata cancellata", "20006": "l'archivio non è disponibile"})
_TREATED = _Service("/cpro/factures/v1/traiter/recue", {
    "20000": "la fattura non c'è",
    "20001": "l'account tecnico non è attivo, o non è collegato al servizio che riceve la fattura",
    "20003": "manca il motivo", "20004": "manca un'informazione",
    "20005": "lo stato non è ammesso per questo tipo di fattura",
}, {"20001": CredentialsRejected})
# Questo è nell'allegato «Raccordement API» V5.01, p. 355: il percorso non è pubblicato.
_REPORT = _Service("", {
    "20000": "l'account tecnico non può seguire i flussi di questa azienda", "20001": "il flusso non c'è",
}, {"20000": CredentialsRejected})
#: Il percorso del resoconto nel simulatore: è nostro.
_SIMULATED_REPORT = "/simulator/consulterCRDetaille"

#: Il file è un PDF, il formato dei dati → ``syntaxeFlux``.
_SYNTAXES = {(False, "cii"): "IN_DP_E1_CII_16B", (False, "ubl"): "IN_DP_E1_UBL_INVOICE",
             (True, "cii"): "IN_DP_E2_CII_FACTURX"}
#: Regola G1.05 dell'allegato EDI V5.1.
_NUMBER = re.compile(r"[\w \-+/]{1,20}")
#: La radice di una nota di credito in UBL.
_CREDIT_NOTE = re.compile(rb"<(?:[\w.\-]+:)?CreditNote[\s>]")
#: La parola del pacchetto → lo stato, e quelli che vogliono un motivo.
_ANSWERS = {"under_query": "SUSPENDUE", "refused": "REJETEE", "accepted": "MANDATEE", "paid": "MISE_EN_PAIEMENT"}
_EXPLAINED = ("under_query", "refused")
#: Quanti caratteri tengono ``motif`` e ``numeroDPMandat``.
_REASON_LENGTH, _ORDER_LENGTH = 255, 31
#: Che cosa fare, quando Chorus Pro non lascia un commento.
_ADVICE = {
    "A_RECYCLER": "Il destinatario o il suo servizio non è giusto, e la fattura non arriva. Si corregge sul portale "
                  "di Chorus Pro; quando AIFE avrà tolto il «recyclage» ne servirà una nuova.",
    "SUSPENDUE": "Chi riceve aspetta un chiarimento o un allegato: si aggiunge sul portale di Chorus Pro.",
}
_DAYS, _PAGE_SIZE = 30, 50
#: Quanto prima dell'invio si cerca una fattura, se i due orologi non vanno insieme.
_SLACK = timedelta(minutes=10)


@dataclass(frozen=True)
class _Place:
    """A che punto è un elenco: da quando, quante voci per pagina, quale pagina."""

    start: datetime
    size: int
    page: int = 1

    def __str__(self) -> str:
        return f"{int(self.start.timestamp())}-{self.size}-{self.page}"

    @classmethod
    def read(cls, mark: str) -> _Place:
        """:raises ValueError: non è il ``next`` di una pagina di Chorus Pro."""
        found = re.fullmatch(r"(\d{1,11})-(\d{1,9})-(\d{1,9})", mark, re.ASCII)
        if found is None:
            raise ValueError(f"Chorus Pro: after non è il next di una pagina: {mark!r}")
        return cls(datetime.fromtimestamp(int(found[1]), UTC), int(found[2]), int(found[3]))


class ChorusProTransport(GenericHubTransport):
    """L'API «Factures» di Chorus Pro, su PISTE."""

    @classmethod
    def simulator_credentials(cls, config: TransportConfig, preset: ProviderPreset | None) -> dict[str, Any]:
        return {**super().simulator_credentials(config, preset), "report_path": _SIMULATED_REPORT}

    # ── le chiamate ────────────────────────────────────────────────────
    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        return await super()._send(method, path, token, {"explain": _said, **sent})

    async def _ask(self, service: _Service, asked: dict[str, Any]) -> dict[str, Any] | None:
        """La risposta a una lettura; ``None`` se Chorus Pro dice che non c'è niente."""
        answer = await read_again(lambda: self._call("POST", service.path, json=asked, document=False))
        if service.nothing and identifier(answer.get("codeRetour")) == service.nothing:
            return None
        return self._checked(service, answer)

    def _checked(self, service: _Service, answer: dict[str, Any],
                 otherwise: type[ProviderError] = ProviderError) -> dict[str, Any]:
        """La risposta, se è un sì.

        :raises ProviderError: è un no, o non è di Chorus Pro. ``otherwise`` è la classe di un no
            che parla della richiesta.
        """
        code = identifier(answer.get("codeRetour"))
        if code == "0":
            return answer
        if code is None:
            raise ProviderError(f"{self.name}: la risposta non è quella dell'API. Controllare l'indirizzo e le "
                                "credenziali.", raw=answer)
        why, label = service.codes.get(code, "la richiesta non è stata accettata"), identifier(answer.get("libelle"))
        raise service.kinds.get(code, otherwise)(
            f"{self.name}: {why} ({label + ', ' if label else ''}codice {code})", raw=answer, code=code)

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Deposita la fattura. ``message`` avverte di ciò che Chorus Pro scarterà nei controlli.

        :raises ValidationError: Chorus Pro non prende questo formato, o un numero così.
        :raises DocumentRejected: il file non è stato preso.
        """
        invoice.validate()
        self._late.tell()
        sale, sent_at = self._accepted(rendered), self._now()
        try:
            answer = await self._call("POST", self._path("upload_path", _DEPOSIT.path),
                                      **self._upload(rendered, invoice))
            if identifier(answer.get("codeRetour")) not in (None, "0"):
                self._checked(_DEPOSIT, answer, DocumentRejected)
            flow = require_receipt(self.name, answer, self._words.provider_id(answer))
            if flow is None:
                raise OutcomeUnknown(f"{self.name}: la risposta non porta il numero del flusso. Il documento potrebbe "
                                     "essere arrivato: usare recover prima di ritrasmettere.", raw=answer)
        except OutcomeUnknown as exc:
            exc.raw.setdefault("sent_at", sent_at.isoformat())
            raise
        doubts = "; ".join(_doubts(sale, rendered))
        return self._submitted(rendered, flow, answer, f"XML caricato su {self.name}" + (
            f". Attenzione, può essere scartata: {doubts}" if doubts else ""))

    def _accepted(self, rendered: RenderedDocument) -> Invoice:
        """La fattura scritta nel file, se Chorus Pro ne prende il formato e il numero."""
        try:
            sale = _invoice_in(rendered)
            if not _NUMBER.fullmatch(sale.number or ""):
                raise ValidationError(f"{self.name}: il numero della fattura ha al massimo 20 caratteri, fra "
                                      "lettere, cifre, spazio e - + _ /")
        except ValidationError as exc:
            if self._former is None:
                raise
            # Chi scrive come nella 0.12 si aspetta un errore del fornitore.
            raise ProviderError(f"{exc}. Il documento non è partito.") from exc
        return sale

    def _fields(self, rendered: RenderedDocument, invoice: Invoice, content: str | None) -> dict[str, Any]:
        """``syntaxeFlux`` segue il file, se chi chiama non ha scritto lui i campi fissi."""
        fields = super()._fields(rendered, invoice, content)
        ours = self.preset.extra.get("extra_fields") if self.preset else None
        if self.config.extra.get("extra_fields") != ours:
            return fields
        return {**fields, "syntaxeFlux": _read(rendered)[0]}

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Cerca la fattura fra quelle inviate, dal numero e dalla data. Una più vecchia con lo stesso
        numero può esserci: chi corregge una fattura scartata lo riusa."""
        sale, sent_at = _invoice_in(rendered), moment((raw or {}).get("sent_at"))
        for item in await self._sent({"numeroFacture": sale.number}):
            flow, at = identifier(item.get("numeroFluxDepot")), moment(item.get("dateHeureEtatCourant"), utc_offset=1)
            if (flow and item.get("numeroFacture") == sale.number and _day(item.get("dateFacture")) == sale.date
                    and not (sent_at and at and at < sent_at - _SLACK)):
                return Recovery.received(self._submitted(
                    rendered, flow, item, f"Trovata fra le fatture inviate su {self.name}"))
        return Recovery.unknown(
            f"{self.name}: la fattura non è fra quelle inviate. Ci arriva quando Chorus Pro ha elaborato il flusso, e "
            "se i controlli la scartano non ci arriva: riprovare più tardi, e guardare i flussi sul portale prima di "
            "ritrasmettere.")

    # ── lo stato ───────────────────────────────────────────────────────
    async def _sent(self, wanted: dict[str, Any], size: int = _PAGE_SIZE) -> list[dict[str, Any]]:
        """Le fatture inviate che corrispondono, dall'ultimo deposito."""
        return _listed(await self._ask(_SENT, {**wanted, "rechercheFactureParFournisseur": {
            "pageResultatDemandee": 1, "nbResultatsParPage": size, "triSens": "Descendant",
            "triColonne": "DateDepot"}}))

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Lo stato della fattura depositata con quel flusso. Finché la ricerca non la trova vale il
        resoconto del flusso, se c'è ``extra["report_path"]``, altrimenti ``pending``."""
        found = [item for item in await self._sent({"numeroFluxDepot": provider_id})
                 if item.get("numeroFluxDepot") in (None, "", provider_id)]
        if found:
            word = str(found[0].get("statut") or "")
            return self._told(provider_id, word, found[0],
                              identifier(found[0].get("commentaireEtatCourant")) or _ADVICE.get(word))
        path = str(self.config.extra.get("report_path") or "")
        if not path:
            return TransportStatus(self.name, provider_id, STATUS_PENDING, message=(
                f"{self.name} non mostra ancora la fattura: la sta elaborando, o l'ha scartata nei controlli. Il "
                "motivo è nel resoconto del flusso: sul portale, o qui con extra['report_path']."))
        report = await self._ask(replace(_REPORT, path=path), {"numeroFluxDepot": provider_id}) or {}
        return self._told(provider_id, str(report.get("etatCourantDepotFlux") or ""), report,
                          "; ".join(_errors_in(report)) or None)

    def _told(self, provider_id: str, word: str, raw: dict[str, Any], message: str | None) -> TransportStatus:
        return TransportStatus(self.name, provider_id, self._normalize(word) or STATUS_UNKNOWN,
                               sdi_status=word or None, message=message, raw=raw)

    async def check_access(self) -> bool:
        """Cerca una fattura inviata o, per chi riceve soltanto, una ricevuta."""
        self._late.tell()
        try:
            await self._sent({}, 1)
        except CredentialsRejected as exc:
            if exc.code is None or not (await self._arrived(_Place(self._now() - timedelta(days=_DAYS), 1)))[1]:
                raise
        return True

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture ricevute il cui stato è cambiato da ``since``, dal deposito più vecchio. Quante
        ne stanno al massimo in una pagina non è pubblicato."""
        if self.config.extra.get("inbox") is not None:  # l'elenco lo descrive chi chiama
            return await super().list_received(after=after, since=since, limit=limit)
        start = start_of(since) if since is not None else self._now() - timedelta(days=_DAYS)
        place, items = await self._arrived(_Place.read(after) if after else _Place(start, max(1, limit)))
        return ReceivedPage(
            self.name, [self._received(item) for item in items], next=str(place) if place else None,
            message="" if since is not None or after else
            f"{self.name}: gli ultimi {_DAYS} giorni. Per andare più indietro, since.")

    async def _arrived(self, place: _Place) -> tuple[_Place | None, list[dict[str, Any]]]:
        """Dov'è la pagina seguente, e le fatture di questa.

        La fine del periodo non si chiede: una fattura che cambia stato durante la lettura ne
        uscirebbe, e quelle dopo scalerebbero di una pagina.
        """
        answer = await self._ask(_RECEIVED, {
            "typeDemandePaiement": "FACTURE",
            "periodeDateHeureEtatCourantDu": place.start.isoformat(timespec="seconds"),
            "paramRecherche": {"pageResultatDemandee": place.page, "nbResultatsParPage": place.size,
                               "triSens": "Ascendant", "triColonne": "DateDepot"}})
        items, pages = _listed(answer), (answer or {}).get("pages")
        # Le pagine possono mancare, e una può portarne meno di quante chieste: allora si va avanti
        # fino a una vuota.
        more = place.page < pages if isinstance(pages, int) else bool(items)
        return replace(place, page=place.page + 1) if more else None, items

    def _received(self, item: dict[str, Any]) -> ReceivedDocument:
        key, taken = identifier(item.get("idFacture")), item.get("factureTelechargeeParDestinataire")
        if key is None:
            raise ProviderError(f"{self.name}: una fattura ricevuta è senza identificativo (idFacture).", raw=item)
        return ReceivedDocument(
            self.name, key, received_at=moment(item.get("dateDepot"), utc_offset=1),
            sender=identifier(item.get("codeFournisseur")), number=identifier(item.get("numeroFacture")),
            issued_on=_day(item.get("dateFacture")), confirmed=taken if isinstance(taken, bool) else None, raw=item)

    async def fetch_received(self, provider_id: str) -> PivotDocument | ReceivedDocument:
        """Il pivot di una fattura: :meth:`~._chorus_pivot.PivotDocument.invoices` ne legge la fattura,
        ``attachments()`` ne dà tutti i file. Lo scarico la segna come scaricata."""
        if self.config.extra.get("inbox") is not None:
            return await super().fetch_received(provider_id)
        answer = await self._ask(_DOWNLOAD, {
            "format": "PIVOT", "listeFacture": [{"idFacture": self._number(provider_id)}]}) or {}
        try:
            content = document_bytes(padded_base64(str(answer.get("fichierResultat") or "")))
        except ValueError:
            content = None
        if content is None:
            raise ProviderError(f"{self.name}: la risposta non porta un documento.",
                                raw={key: value for key, value in answer.items() if key != "fichierResultat"})
        return PivotDocument(self.name, provider_id, content=content,
                             filename=safe_filename(provider_id, suffix=".xml", fallback="pivot"))

    def _number(self, provider_id: str) -> int:
        """``idFacture`` come lo vuole Chorus Pro. :raises ProviderError: non è un numero."""
        if not re.fullmatch(r"\d{1,19}", provider_id, re.ASCII):
            raise ProviderError(f"{self.name}: una fattura ricevuta ha un numero per identificativo, quello di "
                                "list_received. La richiesta non è partita.")
        return int(provider_id)

    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Dà uno stato a una fattura ricevuta: sospesa, rifiutata, mandata in pagamento, pagata.

        A chi l'ha emessa arrivano ``reason`` e ``note``, obbligatori per le prime due. Per le altre
        ``reason`` è il numero della richiesta di pagamento in Chorus o in Helios. L'importo e la
        data non viaggiano.
        """
        if response not in RESPONSES:
            raise ValueError(f"risposta {response!r} sconosciuta: {', '.join(RESPONSES)}")
        if response not in _ANSWERS:
            raise self._not_supported("respond", f"{RESPONSES[response]}» non c'è fra le risposte che manda: «"
                                      + "», «".join(RESPONSES[known] for known in _ANSWERS))
        order, told = "" if response in _EXPLAINED else reason.strip(), note.strip()
        if response in _EXPLAINED:
            told = "; ".join(filter(None, (reason.strip(), told)))
            if not told:
                raise ValueError(f"{self.name}: la risposta {response!r} vuole un motivo (reason o note)")
        if len(told) > _REASON_LENGTH or len(order) > _ORDER_LENGTH:
            raise ValueError(f"{self.name}: il motivo ha al massimo {_REASON_LENGTH} caratteri, il numero della "
                             f"richiesta di pagamento {_ORDER_LENGTH}")
        asked = {"idFacture": self._number(provider_id), "nouveauStatut": _ANSWERS[response],
                 **({"motif": told} if told else {}), **({"numeroDPMandat": order} if order else {})}
        self._checked(_TREATED, await self._call("POST", _TREATED.path, json=asked, document=False))


# ── leggere ────────────────────────────────────────────────────────────────


def _said(resp: Any) -> str:
    return str(resp.json()["libelle"])


def _listed(answer: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Le fatture di una ricerca. Lo swagger ne fa un elenco, un esempio di AIFE una sola."""
    listed = (answer or {}).get("listeFactures")
    return [item for item in (listed if isinstance(listed, list) else [listed]) if isinstance(item, dict)]


def _day(value: Any) -> date | None:
    """Un giorno francese, scritto da solo o come istante."""
    when = moment(value, utc_offset=1)
    return european_clock(when, 1).date() if when else None


def _errors_in(report: dict[str, Any]) -> Iterator[str]:
    """I motivi di uno scarto: quelli del file, poi quelli di ogni fattura."""
    for where, name in (("listeErreurTechnique", "libelleErreur"), ("listeErreurDP", "libelleErreurDP")):
        listed = report.get(where)
        for item in listed if isinstance(listed, list) else [listed]:
            if isinstance(item, dict) and item.get(name):
                yield str(item[name])


def _read(rendered: RenderedDocument) -> tuple[str, bytes]:
    """La parola di Chorus Pro per il formato del file, e l'XML che porta.

    :raises ValidationError: non è un formato che prende.
    """
    in_pdf = rendered.content.startswith(b"%PDF")
    try:
        xml = invoices_in(rendered.content, rendered.filename)[0][1]
        syntax = _SYNTAXES.get((in_pdf, detect_standard(xml))) if in_pdf or xml == rendered.content else None
    except ValidationError:
        syntax = None
    if syntax is None:
        raise ValidationError("Chorus Pro prende una fattura in CII, in UBL o in Factur-X, senza altri involucri")
    return syntax, xml


def _invoice_in(rendered: RenderedDocument) -> Invoice:
    """La fattura com'è scritta nel file: è quella che legge Chorus Pro."""
    return parse_invoice(_read(rendered)[1])


def _doubts(sale: Invoice, rendered: RenderedDocument) -> Iterator[str]:
    """Ciò che i controlli di Chorus Pro scarteranno (allegato EDI V5.1, regole G2.14, S2.19, G1.06.1
    e S1.04). È un avviso: gli stessi file vanno bene nelle prove, con aziende finte."""
    siret = "".join((sale.buyer.registration_number or "").split())
    if not re.fullmatch(r"\d{14}", siret, re.ASCII):
        yield "chi compra è senza SIRET (14 cifre in registration_number)"
    if sale.buyer_reference and sale.buyer_reference == sale.number:
        yield ("il riferimento di chi compra è il numero della fattura, e Chorus Pro lo legge come codice del "
               "servizio: scrivere quello in buyer_reference")
    if sale.document_type.is_credit_note:
        if not any(reference.kind == "invoice" for reference in sale.references):
            yield "la nota di credito non dice quale fattura corregge"
        if _CREDIT_NOTE.search(rendered.content[:4000]):
            yield "una nota di credito in UBL è descritta solo come Invoice di tipo 381: mandarla in CII"

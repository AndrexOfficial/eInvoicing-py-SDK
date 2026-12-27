"""Chorus Pro: l'API «Factures» di PISTE, coi suoi codici.

Percorsi, campi, codici e stati sono quelli dello swagger «AIFE - Chorus Pro - Factures» e degli
allegati alle specifiche (``consulterCRDetaille`` nella V5.01), letti il 2026-12-26. Un no è un 200
col motivo in ``codeRetour``. Il pivot di una fattura ricevuta segue ``CPPFacturePivot_V2_02.xsd``.

Nostro è ciò che lì non c'è: il corpo di un errore HTTP, il percorso del resoconto di un flusso, i
testi di uno scarto. Una fattura scartata nei controlli non compare mai fra quelle inviate, e nel
pivot non c'è la copia Factur-X che Chorus Pro aggiunge.
"""
from __future__ import annotations

import base64
import hashlib
import io
import math
import re
import zipfile
from collections.abc import Callable
from datetime import datetime
from typing import Any
from xml.etree import ElementTree as ET

from ..._clock import european_clock
from ...errors import ValidationError
from ...transport.inbound import invoices_in
from ..arrivals import ARRIVAL_MARK, Arrivals, SimulatedArrival
from ..model import SimRequest, SimResponse, decode_base64, json_response
from ..network import SimulatedDocument, SimulatedNetwork, standard_of
from ..scenarios import Plan
from .base import Settings
from .hub import HubService

__all__ = ["ChorusProService"]

_ROOT = "/cpro/factures/v1/"
#: L'ultimo pezzo del percorso del resoconto: quello prima non è pubblicato.
_REPORT = "/consulterCRDetaille"
#: ``syntaxeFlux`` → il formato, se viaggia in un PDF, il codice dell'interfaccia (allegato EDI V5.1, §11).
_SYNTAXES = {"IN_DP_E1_UBL_INVOICE": ("ubl", False, "FSO1100A"), "IN_DP_E1_CII_16B": ("cii", False, "FSO1106A"),
             "IN_DP_E2_CII_FACTURX": ("cii", True, "FSO1117A")}
_MAX_BYTES, _USUAL_PAGE = 10 * 1024 * 1024, 10
#: I passi di un flusso che i controlli fermano.
_STOPS = ("FLUX-REJETE", "ERR")
#: Passo della rete → stato della fattura.
_STATES = {"DEPOSEE": "DEPOSEE", "ACHEMINEMENT": "EN_COURS_ACHEMINEMENT", "A-RECYCLER": "A_RECYCLER",
           "MISE-A-DISPOSITION": "MISE_A_DISPOSITION", "REJETEE": "REJETEE", "SERVICE-FAIT": "SERVICE_FAIT",
           "MANDATEE": "MANDATEE", "MISE-EN-PAIEMENT": "MISE_EN_PAIEMENT"}
#: Gli stati che può dare chi riceve, e quelli che vogliono un motivo.
_TREATED = ("MISE_A_DISPOSITION", "SUSPENDUE", "REJETEE", "MANDATEE", "MISE_EN_PAIEMENT", "COMPTABILISEE",
            "MISE_A_DISPOSITION_COMPTABLE")
_EXPLAINED = ("SUSPENDUE", "REJETEE")
#: Come comincia il numero di una fattura d'esempio: poi c'è il giorno.
_SAMPLE = "9000000"


def _yes(**fields: Any) -> SimResponse:
    return json_response({"codeRetour": 0, "libelle": "TRA_MSG_00.000", **fields})


def _no(code: int, label: str) -> SimResponse:
    return json_response({"codeRetour": code, "libelle": label})


class ChorusProService(HubService):
    """Il deposito, le due ricerche, lo scarico, lo stato di chi riceve, il resoconto di un flusso."""

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._arrivals = Arrivals(settings, network, _number_of)

    def route(self, request: SimRequest) -> str | None:
        if request.method != "POST":
            return None
        path, asked = request.path.rstrip("/"), request.json_object()
        if path.endswith(_REPORT):
            return "status"
        if path == f"{_ROOT}rechercher/fournisseur":
            return "status" if asked.get("numeroFluxDepot") else "lookup" if asked.get("numeroFacture") else "access"
        return self.access.operation(request) or {
            "deposer/flux": "send", "rechercher/recipiendaire": "inbox", "telecharger/groupe": "file",
            "traiter/recue": "respond"}.get(path.removeprefix(_ROOT))

    @property
    def arrivals(self) -> Arrivals:
        return self._arrivals

    def authorized(self, request: SimRequest) -> bool:
        """Il token e, in ``cpro-account``, l'account tecnico."""
        return super().authorized(request) and not self.access.missing_header(request)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        if operation in self.open_operations:
            return self.access.error(status, message)
        if status == 401:
            self.access.expired = True
        return json_response({"codeRetour": status, "libelle": message}, status)

    def account(self, request: SimRequest) -> SimResponse:
        return self._sent(request)

    def search(self, request: SimRequest) -> SimResponse:
        return self._sent(request)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation in ("auth", "refresh"):
            return self.access.sign_in(request)
        if not request.header("Content-Type").lower().startswith("application/json"):
            return self.error(415, "Content-Type: application/json")
        if operation == "send":
            return self._deposit(request.json_object(), plan)
        if operation == "status":
            return self._report(request) if request.path.rstrip("/").endswith(_REPORT) else self._sent(request)
        reply: Callable[[dict[str, Any]], SimResponse] = {
            "inbox": self._listing, "file": self._pivot, "respond": self._treat}[operation]
        return reply(request.json_object())

    # ── il deposito ───────────────────────────────────────────────────
    def _deposit(self, asked: dict[str, Any], plan: Plan) -> SimResponse:
        name, syntax = str(asked.get("nomFichier") or ""), str(asked.get("syntaxeFlux") or "")
        if syntax not in _SYNTAXES or not name or not isinstance(asked.get("avecSignature"), bool):
            return self.error(400, "Requête mal formulée")
        content, (standard, in_pdf, interface) = decode_base64(asked.get("fichierFlux")), _SYNTAXES[syntax]
        if not content:
            return _no(20007, "TRA_MSG_00.020")
        if len(content) > _MAX_BYTES:
            return _no(20001, "GDP_MSG_11.022")
        if not name.lower().endswith(".pdf" if in_pdf else ".xml"):
            return _no(20002, "GDP_MSG_11.025")
        try:
            xml = invoices_in(content)[0][1]
        except ValidationError:
            return _no(20005, "GDP_MSG_11.020")
        if standard_of(xml) != standard or in_pdf != content.startswith(b"%PDF"):
            return _no(20005, "GDP_MSG_11.020")
        document = self.remember(xml, name, plan, standard=standard, country="FR", b2g=True, interface=interface)
        return _yes(numeroFluxDepot=document.key, dateDepot=self._written(self.network.now()), syntaxeFlux=syntax)

    # ── le fatture inviate ────────────────────────────────────────────
    def _sent(self, request: SimRequest) -> SimResponse:
        """La ricerca di chi emette, per flusso, per numero o senza niente."""
        asked = request.json_object()
        flow, number = asked.get("numeroFluxDepot"), asked.get("numeroFacture")
        one = self.find(str(flow)) if flow else None
        known = ([one] if one else []) if flow else list(self.network.documents.values())
        found = [entry for document in known if (entry := self._invoice(document, read=bool(flow)))
                 and number in (None, entry["numeroFacture"])]
        paging = asked.get("rechercheFactureParFournisseur") or {}
        size = int(paging.get("nbResultatsParPage") or _USUAL_PAGE)
        if not found:
            return _no(20002, "GDP_MSG_11.046")
        return _yes(listeFactures=found[::-1][:size], parametresRetour={
            "pageCourante": 1, "pages": math.ceil(len(found) / size), "nbResultatsParPage": size, "total": len(found)})

    def _invoice(self, document: SimulatedDocument, *, read: bool) -> dict[str, Any] | None:
        """Una fattura inviata come la racconta la ricerca; ``None`` se non ha passato i controlli."""
        if _stopped(document):
            return None
        event = (self.network.read if read else self.network.events)(document)[-1]
        number, day = document.number_and_date()
        # Il numero viene dal file: due giri uguali danno lo stesso.
        known = hashlib.sha256(document.content).hexdigest() if document.content else document.key
        return {"identifiantFactureCPP": int(_number_of(known)), "numeroFacture": number or None,
                "typeFacture": "FACTURE", "dateFacture": day or None, "statut": _STATES.get(event.key, "DEPOSEE"),
                "dateDepot": self._written(self.network.events(document)[0].at),
                "dateHeureEtatCourant": self._written(event.at), "numeroFluxDepot": document.key,
                "commentaireEtatCourant": event.message if event.key in ("REJETEE", "A-RECYCLER") else None}

    def _report(self, request: SimRequest) -> SimResponse:
        """Il resoconto di un flusso (``consulterCRDetaille``)."""
        document = self.find(str(request.json_object().get("numeroFluxDepot") or ""))
        if document is None:
            return _no(20001, "POQ_MSG_01.003")
        event = self.network.read(document)[-1]
        state = {"FLUX-REJETE": "IN_REJETE", "ERR": "IN_INCIDENTE"}.get(
            event.key, "IN_EN_COURS_TRAITEMENT_CPP" if _stopped(document) else "IN_INTEGRE")
        told = [f"{one.code}: {one.message}" for one in document.submission.blocking] or [event.message]
        return _yes(
            nomFichier=document.submission.filename, dateDepotFlux=self._written(self.network.events(document)[0].at),
            codeInterfaceDepotFlux=document.notes.get("interface"), etatCourantDepotFlux=state,
            dateHeureEtatCourantFlux=self._written(event.at), listeErreurTechnique=[],
            listeErreurDP=[{"libelleErreurDP": one} for one in told] if state == "IN_REJETE" else [])

    # ── ciò che arriva ────────────────────────────────────────────────
    def _listing(self, asked: dict[str, Any]) -> SimResponse:
        """La ricerca di chi riceve. Una fattura d'esempio cambia stato solo quando arriva."""
        paging, start = asked.get("paramRecherche") or {}, asked.get("periodeDateHeureEtatCourantDu")
        try:
            since = datetime.fromisoformat(str(start)) if start else None
            size, page = int(paging.get("nbResultatsParPage") or _USUAL_PAGE), int(
                paging.get("pageResultatDemandee") or 1)
        except ValueError:
            return self.error(400, "Requête mal formulée")
        if size < 1 or page < 1 or (since is not None and since.tzinfo is None):
            return self.error(400, "Requête mal formulée")
        found = [self._arrived(one) for one in self.arrivals.all() if since is None or one.at >= since]
        if paging.get("triSens") != "Ascendant":
            found.reverse()
        here = found[(page - 1) * size:page * size]
        if not here:
            return _no(20000, "GDP_MSG_11.046")
        return _yes(listeFactures=here, pageCourante=page, pages=math.ceil(len(found) / size),
                    nbResultatsParPage=size, total=len(found))

    def _arrived(self, arrival: SimulatedArrival) -> dict[str, Any]:
        facts = arrival.facts()
        return {"idFacture": int(arrival.key), "typeDemandePaiement": "FACTURE", "typeFacture": "FACTURE",
                "numeroFacture": facts.get("number"), "codeFournisseur": facts.get("sender"),
                "dateFacture": facts.get("date"), "dateDepot": self._written(arrival.at),
                "statut": arrival.responses[-1]["word"] if arrival.responses else "MISE_A_DISPOSITION",
                "dateHeureEtatCourant": self._written(arrival.at),
                "factureTelechargeeParDestinataire": arrival.confirmed}

    def _arrival(self, given: Any) -> SimulatedArrival | None:
        """Una fattura ricevuta dal suo numero, anche d'esempio e anche di un altro processo."""
        key = str(given)
        sample = key.removeprefix(_SAMPLE)
        return self.arrivals.find(ARRIVAL_MARK + sample if len(sample) == 8 else key)

    def _pivot(self, asked: dict[str, Any]) -> SimResponse:
        wanted = asked.get("listeFacture")
        if not isinstance(wanted, list) or not wanted:
            return _no(20000, "GDP-CU-01-RGD-148")
        if asked.get("format") != "PIVOT" or len(wanted) > 1:
            return self.error(400, "Simulatore: qui si scarica una fattura per volta, in PIVOT")
        arrival = self._arrival(wanted[0].get("idFacture"))
        if arrival is None:
            return _no(20003, "GDP_MSG_11.008")
        arrival.confirmed = True
        return _yes(fichierResultat=base64.b64encode(_written_pivot(arrival)).decode("ascii"))

    def _treat(self, asked: dict[str, Any]) -> SimResponse:
        arrival, word = self._arrival(asked.get("idFacture")), asked.get("nouveauStatut")
        reason, order = str(asked.get("motif") or ""), str(asked.get("numeroDPMandat") or "")
        if word not in _TREATED or len(reason) > 255 or len(order) > 31:
            return self.error(400, "Requête mal formulée")
        if arrival is None:
            return _no(20000, "GDP_MSG_11.008")
        if word in _EXPLAINED and not reason:
            return _no(20003, "GDP_MSG_11.013")
        arrival.responses.append({"word": word, **({"reason": reason} if reason else {}),
                                  **({"order": order} if order else {})})
        return _yes(idFacture=int(arrival.key), numeroFacture=arrival.facts().get("number"), nouveauStatut=word,
                    dateTraitement=self._written(self.network.now()))

    @staticmethod
    def _written(at: datetime) -> str:
        """Un istante come negli esempi di AIFE, sull'orologio francese."""
        return european_clock(at, 1).isoformat(timespec="milliseconds")


def _stopped(document: SimulatedDocument) -> bool:
    """I controlli la scartano: la ricerca non la mostra mai, nemmeno prima dell'esito."""
    return any(step.key in _STOPS for step, _at in document.submission.timeline())


def _number_of(key: str, _content: bytes = b"", _at: datetime | None = None) -> str:
    """Il numero di una fattura in Chorus Pro: 15 cifre che cominciano per 9."""
    sample = re.fullmatch(rf"{ARRIVAL_MARK}(\d{{8}})", key)
    if sample:
        return _SAMPLE + sample[1]
    drawn = int.from_bytes(hashlib.sha256(key.encode()).digest(), "big")
    return f"9{1 + drawn % 9}{drawn // 9 % 10 ** 13:013d}"


def _written_pivot(arrival: SimulatedArrival) -> bytes:
    """Il pivot di una fattura: l'intestazione, i suoi dati, il file com'è stato depositato."""
    invoice = arrival.invoice
    if invoice is None:
        raise ValueError("una fattura che non si legge non ha un pivot")
    root = ET.Element("CPPFacturePivot", Version="1")
    unit = _filled(ET.SubElement(root, "Enveloppe"), {"EnveloppeUnitaire": {}})[0]
    parameters = ET.SubElement(unit, "Parametres")
    for order, (code, value) in enumerate((("IdFlx", arrival.key), ("DtPrd", f"{arrival.at:%Y%m%d}")), 1):
        _filled(ET.SubElement(parameters, "ParametreIndiv", NumOrdre=f"{order:04d}"),
                {"Code": code, "Valeurparametre": value})
    _filled(ET.SubElement(unit, "Partenaires"), {"Recepteur": {"Id": "SIM001"}, "Emetteur": {"Id": "CPP001"}})
    one = ET.SubElement(ET.SubElement(root, "CPPFactures", Compteur="1"), "CPPFacturePivotUnitaire", NumOrdre="1")
    seller, day, name = invoice.seller, invoice.date.isoformat(), f"FAC{arrival.key}.xml"
    totals = {"MontantHT": invoice.taxable_total(), "MontantTTC": invoice.total_document(),
              "MontantNetAPayer": invoice.total_payable()}
    _filled(one, {
        "Fournisseur": {"TypeIdentifiant": "2", "Identifiant": seller.normalized_vat(),
                        "RaisonSociale": seller.display_name(), "CodePays": seller.country_code,
                        "ModeEmission": "flux"},
        "Debiteur": {"TypeIdentifiant": "1", "Identifiant": "00000000000000"},
        "DonneesFacture": {
            "Id": (invoice.number or "")[:20], "IdCPRO": arrival.key,
            "Type": "381" if invoice.document_type.is_credit_note else "380", "Cadre": "A1",
            "DateEmissionFacture": day, "ModePaiement": {"Code": "30"}, "DateReception": f"{arrival.at:%Y-%m-%d}",
            "Devise": invoice.currency, "Montants": {key: f"{value:.2f}" for key, value in totals.items()}}})
    _filled(ET.SubElement(one, "PJ", NumOrdre="1"), {
        "Contenu": base64.b64encode(_zipped(name, arrival.content)).decode("ascii"), "NomPJ": name, "TypePJ": "01",
        "MimeTypePJ": "application/xml"})
    return ET.tostring(root, "UTF-8", xml_declaration=True)


def _filled(element: ET.Element, fields: dict[str, Any]) -> ET.Element:
    for name, value in fields.items():
        child = ET.SubElement(element, name)
        if isinstance(value, dict):
            _filled(child, value)
        else:
            child.text = str(value)
    return element


def _zipped(name: str, content: bytes) -> bytes:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), content)
    return packed.getvalue()

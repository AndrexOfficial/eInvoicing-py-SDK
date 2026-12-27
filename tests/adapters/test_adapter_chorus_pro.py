"""Chorus Pro, contro lo swagger e gli allegati di AIFE.

* L'accesso: https://portail.chorus-pro.gouv.fr/aife_documentation?id=kb_article_view&sysparm_article=KB0011554
* Percorsi e campi: lo swagger «AIFE - Chorus Pro - Factures» 1.0.0, che AIFE elenca su
  https://www.data.gouv.fr/dataservices/api-chorus-pro.
* I codici: «Vue détaillée des services API B2G» V1.1 e «Services API» V6.2, nell'articolo KB0011471; il
  resoconto di un flusso nell'allegato «Raccordement API» V5.01, p. 355.
* Le risposte qui sotto sono gli esempi che AIFE teneva su https://communaute.chorus-pro.gouv.fr/, nelle
  copie del maggio 2022 di web.archive.org (``deposer-flux-facture``, ``rechercher-facture-par-…``,
  ``traiter-facture-recue``): lì l'accesso è quello di prima, i corpi sono gli stessi.

Tutto letto il 2026-12-26. Il pivot ha le sue prove in ``test_adapter_chorus_pivot.py``.
"""
from __future__ import annotations

import asyncio
import base64
import json
import zlib
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from einvoice import Address, DocumentReference, DocumentType, Invoice, LineItem, Party, Payment, get_renderer
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    NotSupported,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
    ValidationError,
)
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.chorus_pro import ChorusProTransport
from wire_tools import ScriptedWire, lost, ok, sale

API = "https://sandbox-api.piste.gouv.fr"
NOON = datetime(2026, 12, 26, 11, 0, tzinfo=UTC)
TOKEN = ok({"access_token": "jeton", "token_type": "Bearer", "expires_in": 3600, "scope": "openid"})
CREDENTIALS = {"client_id": "app", "client_secret": "segreto", "username": "login", "password": "password"}
AT = Address("1 rue de la Paix", "75002", "Paris", country="FR")
SELLER = Party(name="Fournisseur SAS", vat_number="40303265045", country_code="FR", address=AT,
               registration_number="42668006200012")
BUYER = Party(name="Département fictif", country_code="FR", address=AT, registration_number="22460001500511")

# ── gli esempi di AIFE, con i campi che si leggono ─────────────────────────
FLOW = "CPP0021100000000000000023"
DEPOSITED = {"codeRetour": 0, "libelle": "CODE PAR DEFAUT", "numeroFluxDepot": FLOW}
SENT = {"codeDestinataire": "22460001500511", "codeFournisseur": "42668006200012", "codeServiceExecutant": "DIRINFRA",
        "commentaireEtatCourant": "Manque informations", "dateFacture": "2015-04-19",
        "dateHeureEtatCourant": "2018-11-14T15:32:07.189+01:00", "devise": "EUR", "identifiantFactureCPP": 236,
        "modeDepot": "SAISIE_PORTAIL", "montantTTC": 508989.53, "numeroFacture": "VABF-FE-001",
        "statut": "A_RECYCLER", "typeDemandePaiement": "FACTURE", "typeFacture": "FACTURE"}
#: ``listeFactures`` qui è una fattura sola, e nello swagger un elenco.
SEARCHED = {"codeRetour": 0, "libelle": "CODE PAR DEFAUT", "listeFactures": SENT,
            "parametresRetour": {"nbResultatsParPage": 1, "pageCourante": 1, "pages": 1, "total": 1}}
RECEIVED = [
    {"codeDestinataire": "18201423258055", "codeFournisseur": "20160640202871", "dateDepot": "2018-11-13",
     "dateFacture": "2018-11-13", "dateHeureEtatCourant": "2018-11-13T11:02:54.073+02:00",
     "factureTelechargeeParDestinataire": False, "idFacture": 251, "numeroFacture": "REC060116SXP",
     "statut": "DEPOSEE", "typeDemandePaiement": "FACTURE", "typeFacture": "FACTURE"},
    {"codeDestinataire": "18201423258055", "codeFournisseur": "22751423258035", "dateDepot": "2015-12-28",
     "dateFacture": "2015-12-28", "dateHeureEtatCourant": "2018-11-12T15:31:32.516+01:00",
     "factureTelechargeeParDestinataire": False, "idFacture": 161, "numeroFacture": "DEP00081499",
     "statut": "DEPOSEE", "typeDemandePaiement": "FACTURE_TRAVAUX", "typeFacture": None}]
LISTED = {"codeRetour": 0, "libelle": "CODE PAR DEFAUT", "pageCourante": None, "pages": None,
          "nbResultatsParPage": None, "total": None, "listeFactures": RECEIVED}
TREATED = {"codeRetour": 0, "dateTraitement": "2016-03-18", "idFacture": 215, "nouveauStatut": "SUSPENDUE",
           "numeroFacture": "REC20121204"}


class _Wire(ScriptedWire):
    """Un filo con l'orologio fermo."""

    @staticmethod
    def now() -> datetime:
        return NOON


def run(work: Any) -> Any:
    return asyncio.run(work)


def bill(renderer: str = "cii", *, buyer: Party = BUYER, **changes: Any) -> Any:
    """Una fattura a un ente francese e il suo file: gli argomenti di ``transmit``."""
    invoice = Invoice(**{"number": "F2026-107", "date": date(2026, 12, 26), "seller": SELLER, "buyer": buyer,
                         "buyer_reference": "DIRINFRA", "lines": [LineItem("Prestation", 1, 100, 20)],
                         "payments": [Payment(due_date=date(2027, 1, 25))], **changes})
    return get_renderer(renderer).render(invoice), invoice


def chorus(*replies: Any, environment: str | None = "sandbox", token: bool = True, **given: Any) -> Any:
    return transport_for_provider("chorus_pro", wire=_Wire(*([TOKEN] if token else []), *replies),
                                  environment=environment, **{**CREDENTIALS, **given})


def _wire(transport: Any) -> ScriptedWire:
    """Il filo con le risposte scritte, sotto i controlli del pacchetto."""
    return transport._gate.inner


def _asked(transport: Any, index: int = -1) -> Any:
    return json.loads(_wire(transport).seen[index].content)


def _no(code: int, label: str = "GDP_MSG_11.021") -> httpx.Response:
    return ok({"codeRetour": code, "libelle": label})


# ── l'invio ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment, host", [("sandbox", "sandbox-"), ("production", "")])
def test_a_deposit(environment, host):
    """``deposerFluxFacture``. ``cpro-account``: «'login:password' encodé en base 64. Exemple :
    'bG9naW46cGFzc3dvcmQ='»."""
    document = bill()
    transport = chorus(ok(DEPOSITED), environment=environment)
    result = run(transport.transmit(*document))
    access, request = _wire(transport).seen
    assert str(access.url) == f"https://{host}oauth.piste.gouv.fr/api/oauth/token"
    assert parse_qs(access.content.decode()) == {
        "grant_type": ["client_credentials"], "client_id": ["app"], "client_secret": ["segreto"], "scope": ["openid"]}
    assert (request.method, str(request.url)) == (
        "POST", f"https://{host}api.piste.gouv.fr/cpro/factures/v1/deposer/flux")
    assert request.headers["authorization"] == "Bearer jeton"
    assert request.headers["cpro-account"] == "bG9naW46cGFzc3dvcmQ="
    assert request.headers["content-type"] == "application/json"
    assert _asked(transport) == {
        "fichierFlux": base64.b64encode(document[0].content).decode(), "nomFichier": document[0].filename,
        "syntaxeFlux": "IN_DP_E1_CII_16B", "avecSignature": False}
    assert isinstance(transport, ChorusProTransport) and "scartata" not in result.message
    assert (result.status, result.provider_id, result.environment) == ("submitted", FLOW, environment)


def in_pdf(rendered: Any) -> Any:
    """Il file dentro un PDF, come in una Factur-X."""
    attached = zlib.compress(rendered.content)
    return replace(rendered, filename="F2026-107.pdf", mime="application/pdf", content=(
        b"%PDF-1.7\n1 0 obj\n<< /Type /EmbeddedFile /Filter /FlateDecode /Length " + str(len(attached)).encode()
        + b" >>\nstream\n" + attached + b"\nendstream\nendobj\n%%EOF"))


@pytest.mark.parametrize("renderer, enclosed, syntax", [
    ("cii", False, "IN_DP_E1_CII_16B"), ("ubl", False, "IN_DP_E1_UBL_INVOICE"), ("facturx", True, "IN_DP_E2_CII_FACTURX")])
def test_the_syntax_is_the_one_of_the_file(renderer, enclosed, syntax):
    """Swagger, ``syntaxeFlux``: E1 è un XML, E2 un PDF con l'XML dentro."""
    rendered, invoice = bill(renderer)
    rendered, transport = in_pdf(rendered) if enclosed else rendered, chorus(ok(DEPOSITED))
    run(transport.transmit(rendered, invoice))
    assert (_asked(transport)["syntaxeFlux"], _asked(transport)["nomFichier"]) == (syntax, rendered.filename)
    own = chorus(ok(DEPOSITED), extra={"extra_fields": {"syntaxeFlux": "IN_DP_E2_CII_MIN_16B", "avecSignature": True}})
    run(own.transmit(rendered, invoice))
    assert (_asked(own)["syntaxeFlux"], _asked(own)["avecSignature"]) == ("IN_DP_E2_CII_MIN_16B", True)


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
@pytest.mark.parametrize("document, why", [
    (sale(renderer="fatturapa"), "CII, in UBL o in Factur-X"),
    # G1.05: «limité à 20 caractères», lettere, cifre, spazio, «-», «+», «_», «/».
    (bill(number="F2026-107-000000000021"), "al massimo 20 caratteri"), (bill(number="F.107"), "al massimo 20")])
def test_what_chorus_pro_does_not_take_never_leaves(document, why):
    transport = chorus(token=False)
    with pytest.raises(ValidationError, match=why):
        run(transport.transmit(*document))
    former = chorus(token=False, environment=None)  # la forma della 0.12 conosce gli errori del fornitore
    with pytest.raises(ProviderError, match=f"{why}.*non è partito"):
        run(former.transmit(*document))
    assert _wire(transport).seen == [] == _wire(former).seen


def test_a_number_of_twenty_characters():
    transport = chorus(ok(DEPOSITED))
    assert run(transport.transmit(*bill(number="F 2026/107-A+B_00001"))).provider_id == FLOW


@pytest.mark.parametrize("renderer, changes, doubt", [
    ("cii", {"buyer": Party(name="Mairie", country_code="FR", address=AT)}, "senza SIRET"),
    ("cii", {"buyer_reference": "F2026-107"}, "codice del servizio"),
    ("cii", {"document_type": DocumentType.CREDIT_NOTE}, "quale fattura corregge"),
    ("ubl", {"document_type": DocumentType.CREDIT_NOTE, "references": [DocumentReference("invoice", "F2026-100")]},
     "solo come Invoice di tipo 381"),
    ("cii", {"document_type": DocumentType.CREDIT_NOTE, "references": [DocumentReference("invoice", "F2026-100")]}, ""),
])
def test_the_result_warns_of_what_the_checks_discard(renderer, changes, doubt):
    """Allegato EDI V5.1, regole G2.14, S2.19, G1.06.1 e S1.04."""
    result = run(chorus(ok(DEPOSITED)).transmit(*bill(renderer, **changes)))
    assert result.status == "submitted" and doubt in result.message
    assert ("può essere scartata" in result.message) is bool(doubt)


@pytest.mark.parametrize("code, kind, why", [
    (20000, DocumentRejected, "antivirus"), (20001, DocumentRejected, "troppo grande"),
    (20002, DocumentRejected, "estensione"), (20004, CredentialsRejected, "non è abilitato"),
    (20005, DocumentRejected, "formato dichiarato"), (20006, ProviderUnreachable, "non è stato preso"),
    (20007, DocumentRejected, "base64"), (20999, DocumentRejected, "non è stata accettata")])
def test_every_no_to_a_deposit_has_its_class(code, kind, why):
    """«Tableau des erreurs» di ``deposerFluxFacture``."""
    transport = chorus(_no(code))
    with pytest.raises(kind, match=why) as refused:
        run(transport.transmit(*bill()))
    assert refused.value.code == str(code) and "GDP_MSG_11.021" in str(refused.value)
    assert not isinstance(refused.value, OutcomeUnknown) and len(_wire(transport).seen) == 2


def test_an_expired_token_is_renewed_once():
    renewed = ok({"access_token": "nouveau", "expires_in": 3600})
    transport = chorus(httpx.Response(401), renewed, ok(DEPOSITED))
    assert run(transport.transmit(*bill())).provider_id == FLOW
    assert [r.headers.get("authorization") for r in _wire(transport).seen] == [
        None, "Bearer jeton", None, "Bearer nouveau"]
    refused = chorus(httpx.Response(401), renewed, httpx.Response(401))
    with pytest.raises(CredentialsRejected):
        run(refused.transmit(*bill()))


# ── un invio dall'esito sconosciuto ────────────────────────────────────────


@pytest.mark.parametrize("answer", [
    lost(), httpx.Response(500), ok({"codeRetour": 0, "libelle": "TRA_MSG_00.000"}),
    httpx.Response(200, text="<html>Maintenance</html>")])
def test_a_lost_answer_is_looked_for_among_the_invoices_sent(answer):
    """Una fattura scartata si rimanda con lo stesso numero (G1.06): quella di prima non è questa."""
    older = {**SENT, "numeroFacture": "F2026-107", "dateFacture": "2026-12-26", "numeroFluxDepot": "CPP1",
             "dateHeureEtatCourant": "2026-12-26T11:30:00.000+01:00"}
    this = {**older, "numeroFluxDepot": "CPP2", "dateHeureEtatCourant": "2026-12-26T12:00:05.000+01:00"}
    another = {**this, "dateFacture": "2025-12-26", "numeroFluxDepot": "CPP3"}
    transport, document = chorus(answer, ok({**SEARCHED, "listeFactures": [another, older, this]})), bill()
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*document))
    found = run(transport.recover(*document, raw=unknown.value.raw))
    assert (found.state, found.result.provider_id) == ("received", "CPP2")
    assert _wire(transport).calls[-1] == "POST /cpro/factures/v1/rechercher/fournisseur"
    assert _asked(transport) == {"numeroFacture": "F2026-107", "rechercheFactureParFournisseur": {
        "pageResultatDemandee": 1, "nbResultatsParPage": 50, "triSens": "Descendant", "triColonne": "DateDepot"}}


@pytest.mark.parametrize("answer", [
    _no(20002, "GDP_MSG_11.046"),
    ok({**SEARCHED, "listeFactures": {**SENT, "numeroFacture": "F2026-107", "numeroFluxDepot": "CPP1"}})])
def test_an_invoice_not_found_may_still_be_there(answer):
    """Se i controlli la scartano non compare mai: chi non la trova non può rimandarla da solo."""
    transport, document = chorus(lost(), answer), bill()
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*document))
    found = run(transport.recover(*document, raw=unknown.value.raw))
    assert (found.state, found.safe_to_resend) == ("unknown", False) and "prima di ritrasmettere" in found.message


# ── lo stato ───────────────────────────────────────────────────────────────


def test_the_status_is_the_one_of_the_search():
    """L'esempio di ``rechercherFactureParFournisseur``."""
    transport = chorus(ok(SEARCHED))
    status = run(transport.fetch_status(FLOW))
    assert (status.status, status.sdi_status, status.message) == ("not_delivered", "A_RECYCLER", "Manque informations")
    assert str(_wire(transport).seen[-1].url) == f"{API}/cpro/factures/v1/rechercher/fournisseur"
    assert _asked(transport)["numeroFluxDepot"] == FLOW and "numeroFacture" not in _asked(transport)


@pytest.mark.parametrize("word, status", [
    ("DEPOSEE", "submitted"), ("EN_COURS_ACHEMINEMENT", "pending"), ("MISE_A_DISPOSITION", "delivered"),
    ("SUSPENDUE", "delivered"), ("REJETEE", "rejected"), ("SERVICE_FAIT", "accepted"), ("MANDATEE", "accepted"),
    ("MISE_EN_PAIEMENT", "accepted"), ("COMPTABILISEE", "accepted"), ("TECHNIQUE_INCONNU", "unknown")])
def test_the_states_of_an_invoice(word, status):
    """«Dossier général» V5.2, i cicli di vita."""
    read = run(chorus(ok({**SEARCHED, "listeFactures": [{**SENT, "statut": word}]})).fetch_status(FLOW))
    assert (read.status, read.sdi_status) == (status, word)


def test_without_a_comment_the_status_says_what_to_do():
    silent = {**SENT, "commentaireEtatCourant": None}
    recycled, suspended = (run(chorus(ok({**SEARCHED, "listeFactures": {**silent, "statut": word}}))
                               .fetch_status(FLOW)).message for word in ("A_RECYCLER", "SUSPENDUE"))
    assert "destinatario" in recycled and "allegato" in suspended


def _report(state: str, **more: Any) -> httpx.Response:
    """``consulterCRDetaille``, coi campi del «Tableau de sortie»."""
    return ok({"codeRetour": 0, "libelle": "", "nomFichier": "f.xml", "dateDepotFlux": "2026-12-26",
               "codeInterfaceDepotFlux": "FSO1106A", "etatCourantDepotFlux": state,
               "dateHeureEtatCourantFlux": "2026-12-26T12:00:00.000+01:00", **more})


def test_an_invoice_that_the_search_does_not_show():
    """«Aucun résultat» dopo un deposito: è in elaborazione, o i controlli l'hanno scartata."""
    waiting = run(chorus(_no(20002)).fetch_status(FLOW))
    assert waiting.status == "pending" and "extra['report_path']" in waiting.message
    path = "/cpro/letto/su/piste"
    transport = chorus(_no(20002), _report("IN_REJETE", listeErreurTechnique=[{"libelleErreur": "Fichier illisible"}],
                                           listeErreurDP={"numeroDP": "F1", "libelleErreurDP": "Destinataire inconnu"}),
                       extra={"report_path": path})
    status = run(transport.fetch_status(FLOW))
    assert (status.status, status.sdi_status) == ("rejected", "IN_REJETE")
    assert status.message == "Fichier illisible; Destinataire inconnu"
    assert str(_wire(transport).seen[-1].url) == f"{API}{path}" and _asked(transport) == {"numeroFluxDepot": FLOW}


@pytest.mark.parametrize("state, status", [
    ("IN_RECU", "pending"), ("IN_TRAITE_SE_CPP", "pending"), ("IN_EN_COURS_TRAITEMENT_CPP", "pending"),
    ("IN_EN_ATTENTE_RETRAITEMENT_CPP", "pending"), ("IN_INCIDENTE", "error"), ("IN_INTEGRE", "submitted"),
    ("IN_INTEGRE_PARTIEL", "rejected")])
def test_the_states_of_a_flow(state, status):
    transport = chorus(_no(20002), _report(state), extra={"report_path": "/cr"})
    assert run(transport.fetch_status(FLOW)).status == status


@pytest.mark.parametrize("code, kind", [(20000, CredentialsRejected), (20001, ProviderError)])
def test_a_flow_that_cannot_be_read(code, kind):
    with pytest.raises(kind) as refused:
        run(chorus(_no(20002), _no(code, "POQ_MSG_01.003"), extra={"report_path": "/cr"}).fetch_status(FLOW))
    assert type(refused.value) is kind and refused.value.code == str(code)


def test_a_reading_is_repeated_and_a_no_is_not(no_waiting):
    transport = chorus(httpx.Response(503), lost(), ok(SEARCHED))
    assert run(transport.fetch_status(FLOW)).sdi_status == "A_RECYCLER" and no_waiting == [0.5, 1.5]
    refused = chorus(_no(20000))
    with pytest.raises(ProviderError, match="parametro"):
        run(refused.fetch_status(FLOW))
    assert len(_wire(refused).seen) == 2


def test_an_answer_that_is_not_of_the_api():
    with pytest.raises(ProviderError, match="non è quella dell'API"):
        run(chorus(ok({"hello": "world"})).fetch_status(FLOW))


# ── l'accesso ──────────────────────────────────────────────────────────────


def test_access_for_who_sends_and_for_who_only_receives():
    """20001: «L'utilisateur n'est pas actif ou n'est pas rattaché à la structure». Chi riceve soltanto non
    è collegato a un'azienda che emette: vale la ricerca delle fatture ricevute."""
    assert run(chorus(ok(SEARCHED)).check_access()) is True
    assert run(chorus(_no(20002)).check_access()) is True
    receiver = chorus(_no(20001), ok(LISTED))
    assert run(receiver.check_access()) is True
    assert _wire(receiver).calls[-1] == "POST /cpro/factures/v1/rechercher/recipiendaire"
    with pytest.raises(CredentialsRejected, match="non è attivo"):
        run(chorus(_no(20001), _no(20000)).check_access())


def test_a_token_refused_is_not_an_account_that_only_receives():
    transport = chorus(httpx.Response(401), TOKEN, httpx.Response(401))
    with pytest.raises(CredentialsRejected):
        run(transport.check_access())
    assert not any(call.endswith("recipiendaire") for call in _wire(transport).calls)


# ── ciò che arriva ─────────────────────────────────────────────────────────


def test_the_received_invoices():
    """L'esempio di ``rechercherFactureParRecipiendaire``: le pagine non ci sono, e si legge fino a una vuota."""
    transport = chorus(ok(LISTED), _no(20000, "GDP_MSG_11.046"))
    page = run(transport.list_received(limit=2))
    assert str(_wire(transport).seen[-1].url) == f"{API}/cpro/factures/v1/rechercher/recipiendaire"
    asked = {"typeDemandePaiement": "FACTURE", "periodeDateHeureEtatCourantDu": "2026-11-26T11:00:00+00:00",
             "paramRecherche": {"pageResultatDemandee": 1, "nbResultatsParPage": 2, "triSens": "Ascendant",
                                "triColonne": "DateDepot"}}
    assert _asked(transport) == asked and "ultimi 30 giorni" in page.message
    first, second = page
    assert (first.provider_id, first.number, first.sender, first.issued_on, first.confirmed) == (
        "251", "REC060116SXP", "20160640202871", date(2018, 11, 13), False)
    assert second.received_at == datetime(2015, 12, 27, 23, 0, tzinfo=UTC)  # la mezzanotte francese del 28
    last = run(transport.list_received(after=page.next))
    asked["paramRecherche"]["pageResultatDemandee"] = 2
    assert _asked(transport) == asked  # lo stesso periodo e lo stesso passo, la pagina dopo
    assert (len(last), last.next) == (0, None)


def test_the_pages_when_chorus_pro_counts_them():
    transport = chorus(ok({**LISTED, "pages": 2}), ok({**LISTED, "pages": 2}))
    page = run(transport.list_received(since=datetime(2026, 12, 20, 8, tzinfo=UTC)))
    assert _asked(transport)["periodeDateHeureEtatCourantDu"] == "2026-12-20T08:00:00+00:00" and page.message == ""
    assert page.next and run(transport.list_received(after=page.next)).next is None


@pytest.mark.parametrize("mark", ["2", "x-1-1", "1-2-3-4", ""])
def test_a_place_that_is_not_of_chorus_pro(mark):
    transport = chorus(_no(20000), token=bool(not mark))
    if not mark:  # vuoto è l'inizio
        assert len(run(transport.list_received(after=mark))) == 0
        return
    with pytest.raises(ValueError, match="next di una pagina"):
        run(transport.list_received(after=mark))


def test_an_invoice_is_asked_by_its_number():
    """``telechargerGroupeFacture``: «format», «listeFacture», una fattura per volta."""
    pivot = b"<CPPFacturePivot/>"
    transport = chorus(ok({"codeRetour": 0, "libelle": "", "fichierResultat": base64.b64encode(pivot).decode()}))
    received = run(transport.fetch_received("141"))
    assert str(_wire(transport).seen[-1].url) == f"{API}/cpro/factures/v1/telecharger/groupe"
    assert _asked(transport) == {"format": "PIVOT", "listeFacture": [{"idFacture": 141}]}
    assert (received.provider_id, received.content, received.filename) == ("141", pivot, "141.xml")
    with pytest.raises(ProviderError, match="un numero per identificativo"):
        run(chorus(token=False).fetch_received(FLOW))


@pytest.mark.parametrize("answer, why", [
    (_no(20003), "la fattura non c'è"), (_no(20004), "non è collegato"),
    (ok({"codeRetour": 0, "libelle": "", "fichierResultat": None}), "non porta un documento"),
    (ok({"codeRetour": 0, "libelle": "", "fichierResultat": "Fichier encodé en base 64"}), "non porta un documento")])
def test_an_invoice_that_does_not_come(answer, why):
    with pytest.raises(ProviderError, match=why) as refused:
        run(chorus(answer).fetch_received("141"))
    assert "fichierResultat" not in refused.value.raw


# ── la risposta ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("response, told, sent", [
    ("under_query", {"reason": "Document manquant"}, {"nouveauStatut": "SUSPENDUE", "motif": "Document manquant"}),
    ("refused", {"reason": "Doublon", "note": "déjà payée"}, {"nouveauStatut": "REJETEE",
                                                              "motif": "Doublon; déjà payée"}),
    ("accepted", {"reason": "2589"}, {"nouveauStatut": "MANDATEE", "numeroDPMandat": "2589"}),
    ("paid", {"note": "virement"}, {"nouveauStatut": "MISE_EN_PAIEMENT", "motif": "virement"})])
def test_an_answer_to_the_supplier(response, told, sent):
    """L'esempio di ``traiterFactureRecue``, e gli altri stati che dà chi riceve."""
    transport = chorus(ok(TREATED))
    assert run(transport.send_response("215", response, **told)) is None
    assert str(_wire(transport).seen[-1].url) == f"{API}/cpro/factures/v1/traiter/recue"
    assert _asked(transport) == {"idFacture": 215, **sent}


def test_an_answer_that_cannot_leave():
    transport = chorus(token=False)
    for response, told, kind, why in (
            ("refused", {}, ValueError, "vuole un motivo"), ("under_query", {"note": "x" * 256}, ValueError, "255"),
            ("accepted", {"reason": "1" * 32}, ValueError, "31"), ("disputed", {}, NotSupported, "Contestata"),
            ("boh", {}, ValueError, "sconosciuta")):
        with pytest.raises(kind, match=why):
            run(transport.send_response("215", response, **told))
    assert _wire(transport).seen == []


@pytest.mark.parametrize("code, kind, why", [
    (20000, ProviderError, "la fattura non c'è"), (20001, CredentialsRejected, "non è collegato"),
    (20005, ProviderError, "non è ammesso")])
def test_an_answer_refused(code, kind, why):
    with pytest.raises(kind, match=why) as refused:
        run(chorus(_no(code)).send_response("215", "paid"))
    assert refused.value.code == str(code)


def test_what_chorus_pro_does_not_do():
    """Il segno di scaricata lo mette lo scarico, e lo toglie nessuno; una prova dell'invio non c'è."""
    operations = chorus(token=False).operations
    assert {"send", "status", "recover", "access", "receive", "respond"} <= operations
    assert not {"confirm", "evidence"} & operations


def test_an_inbox_described_by_the_caller():
    """Chi l'aveva già scritta in ``extra`` tiene la sua."""
    transport = chorus(ok({"data": [{"cle": "7"}]}), httpx.Response(200, content=b"<Facture/>"),
                       extra={"inbox": {"path": "/mie", "file_path": "/mie/{id}", "id_field": "cle"}})
    one, = run(transport.list_received(since=NOON - timedelta(days=1)))
    assert run(transport.fetch_received(one.provider_id)).content == b"<Facture/>"
    assert _wire(transport).calls[1:] == ["GET /mie", "GET /mie/7"]

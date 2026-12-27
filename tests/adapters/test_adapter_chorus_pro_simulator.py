"""Chorus Pro simulato, con l'adattatore di produzione davanti e i codici degli allegati di AIFE.

Le pagine sono in ``test_adapter_chorus_pro.py``, lette il 2026-12-26.
"""
from __future__ import annotations

import base64
import io
import json
import zipfile
from typing import Any
from xml.etree import ElementTree

import pytest
from test_adapter_chorus_pro import NOON, bill, in_pdf, run

from einvoice import get_renderer
from einvoice.errors import OutcomeUnknown, ProviderError
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.simulator.model import SimRequest
from einvoice.transport import transport_for_provider

HEADERS = {"Authorization": "Bearer x", "cpro-account": "bG9naW46cGFzc3dvcmQ=", "Content-Type": "application/json"}


def _simulated(scenario: str = "auto", **options: Any) -> tuple[Any, Any]:
    wire = simulated_wire("chorus_pro", scenario=scenario, clock=MockClock(NOON), **options)
    return transport_for_provider("chorus_pro", wire=wire), wire


def _answer(wire: Any, path: str, asked: Any, **headers: str) -> tuple[int, Any]:
    """Codice HTTP e ``codeRetour`` di una richiesta scritta a mano."""
    answer = wire.provider.handle(SimRequest.build(
        "POST", f"https://api.piste.gouv.fr/cpro/{path}", {**HEADERS, **headers}, json.dumps(asked).encode()))
    return answer.status, json.loads(answer.body).get("codeRetour")


@pytest.mark.parametrize("renderer", ["cii", "ubl", "facturx"])
def test_the_whole_life_of_an_invoice(renderer):
    transport, wire = _simulated("paid")
    rendered, invoice = bill(renderer)
    sent = run(transport.transmit(in_pdf(rendered) if renderer == "facturx" else rendered, invoice))
    status = run(transport.fetch_status(sent.provider_id))
    assert (sent.environment, status.status, status.sdi_status) == ("simulator", "accepted", "MISE_EN_PAIEMENT")
    assert [one.operation for one in wire.log] == ["auth", "send", "status"]


@pytest.mark.parametrize("scenario, status, word", [
    ("auto", "delivered", "MISE_A_DISPOSITION"), ("accepted", "accepted", "SERVICE_FAIT"),
    ("refused", "rejected", "REJETEE"), ("unknown_recipient", "not_delivered", "A_RECYCLER"),
    ("rejected", "rejected", "IN_REJETE")])
def test_every_end_of_an_invoice(scenario, status, word):
    transport, _ = _simulated(scenario)
    read = run(transport.fetch_status(run(transport.transmit(*bill())).provider_id))
    assert (read.status, read.sdi_status) == (status, word)


def test_a_discarded_invoice_is_never_among_the_sent():
    """Il motivo è nel resoconto del flusso, di cui il simulatore conosce il percorso."""
    transport, wire = _simulated("rejected")
    flow = run(transport.transmit(*bill())).provider_id
    assert _answer(wire, "factures/v1/rechercher/fournisseur", {"numeroFluxDepot": flow}) == (200, 20002)
    assert run(transport.fetch_status(flow)).message == "MOCK-REJECTED: Scarto simulato su richiesta."
    # Il percorso prima dell'ultimo pezzo non è pubblicato: qui vale qualunque.
    assert _answer(wire, "x/consulterCRDetaille", {"numeroFluxDepot": flow}) == (200, 0)
    assert _answer(wire, "x/consulterCRDetaille", {"numeroFluxDepot": "CPP0"}) == (200, 20001)


def test_an_answer_lost_in_the_simulator():
    for scenario, state in (("timeout_after", "received"), ("timeout_before", "unknown")):
        transport, _ = _simulated(scenario)
        with pytest.raises(OutcomeUnknown) as unknown:
            run(transport.transmit(*bill()))
        assert run(transport.recover(*bill(), raw=unknown.value.raw)).state == state


def test_what_arrives_page_by_page():
    transport, wire = _simulated()
    keys, mark = [], None
    while True:
        page = run(transport.list_received(after=mark, limit=2))
        keys += [one.provider_id for one in page]
        mark = page.next
        if mark is None:
            break
    assert keys == [one.key for one in wire.arrivals] and len(wire.log.of("inbox")) == 3 == (len(keys) + 1) // 2
    first = run(transport.fetch_received(keys[0]))
    invoice, = first.invoices()
    listed = run(transport.list_received(limit=2)).documents[0]
    assert (listed.number, listed.issued_on, listed.confirmed) == (invoice.number, invoice.date, True)
    assert [one.filename for one in first.attachments()] == [f"FAC{keys[0]}.xml"]
    run(transport.send_response(keys[0], "refused", reason="Doublon"))
    assert [one.responses for one in wire.arrivals][:2] == [[{"word": "REJETEE", "reason": "Doublon"}], []]


def test_the_pivot_has_the_fields_of_the_schema():
    """L'ordine è quello di ``CPPFacturePivot_V2_02.xsd``: il file intero è stato validato con lxml."""
    transport, wire = _simulated()
    root = ElementTree.fromstring(run(transport.fetch_received(wire.arrivals[0].key)).content)
    one = root.find("CPPFactures/CPPFacturePivotUnitaire")
    assert [child.tag for child in root] == ["Enveloppe", "CPPFactures"]
    assert [child.tag for child in one] == ["Fournisseur", "Debiteur", "DonneesFacture", "PJ"]
    assert [child.tag for child in one.find("DonneesFacture")] == [
        "Id", "IdCPRO", "Type", "Cadre", "DateEmissionFacture", "ModePaiement", "DateReception", "Devise", "Montants"]
    assert [child.tag for child in one.find("PJ")] == ["Contenu", "NomPJ", "TypePJ", "MimeTypePJ"]
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(one.findtext("PJ/Contenu")))) as archive:
        assert archive.read(archive.namelist()[0]) == wire.arrivals[0].content


FILE = base64.b64encode(bill()[0].content).decode()
UBL = base64.b64encode(get_renderer("ubl").render(bill()[1]).content).decode()
DEPOSIT = {"fichierFlux": FILE, "nomFichier": "f.xml", "syntaxeFlux": "IN_DP_E1_CII_16B", "avecSignature": False}


@pytest.mark.parametrize("path, asked, answer", [
    ("deposer/flux", DEPOSIT, (200, 0)),
    ("deposer/flux", {**DEPOSIT, "fichierFlux": "%"}, (200, 20007)),
    ("deposer/flux", {**DEPOSIT, "fichierFlux": UBL}, (200, 20005)),
    ("deposer/flux", {**DEPOSIT, "fichierFlux": base64.b64encode(b"<a/>").decode()}, (200, 20005)),
    ("deposer/flux", {**DEPOSIT, "syntaxeFlux": "IN_DP_E2_CII_FACTURX", "nomFichier": "f.pdf"}, (200, 20005)),
    ("deposer/flux", {**DEPOSIT, "nomFichier": "f.txt"}, (200, 20002)),
    ("deposer/flux", {**DEPOSIT, "fichierFlux": base64.b64encode(b" " * (10 * 1024 ** 2 + 1)).decode()}, (200, 20001)),
    ("deposer/flux", {**DEPOSIT, "syntaxeFlux": "CII"}, (400, 400)),
    ("rechercher/fournisseur", {"numeroFluxDepot": "CPP0"}, (200, 20002)),
    ("rechercher/recipiendaire", {"periodeDateHeureEtatCourantDu": "2026-12-27T00:00:00+01:00"}, (200, 20000)),
    ("rechercher/recipiendaire", {"periodeDateHeureEtatCourantDu": "ieri"}, (400, 400)),
    ("telecharger/groupe", {"format": "PIVOT", "listeFacture": [{"idFacture": 7}]}, (200, 20003)),
    ("telecharger/groupe", {"format": "PIVOT", "listeFacture": []}, (200, 20000)),
    ("traiter/recue", {"idFacture": 7, "nouveauStatut": "MANDATEE"}, (200, 20000)),
    ("traiter/recue", {"idFacture": 900000020261225, "nouveauStatut": "REJETEE"}, (200, 20003)),
    ("traiter/recue", {"idFacture": 900000020261225, "nouveauStatut": "ACCEPTEE"}, (400, 400)),
])
def test_the_simulator_answers_with_the_codes_of_the_annex(path, asked, answer):
    assert _answer(_simulated()[1], f"factures/v1/{path}", asked) == answer


def test_the_simulator_wants_both_accesses():
    _, wire = _simulated()
    assert _answer(wire, "factures/v1/deposer/flux", DEPOSIT, **{"cpro-account": ""})[0] == 401
    assert _answer(wire, "factures/v1/deposer/flux", DEPOSIT, Authorization="")[0] == 401
    assert _answer(wire, "factures/v1/deposer/flux", DEPOSIT, **{"Content-Type": "text/plain"})[0] == 415


def test_an_invoice_that_never_arrived():
    transport, _ = _simulated()
    with pytest.raises(ProviderError, match="la fattura non c'è") as refused:
        run(transport.fetch_received("7"))
    assert refused.value.code == "20003"

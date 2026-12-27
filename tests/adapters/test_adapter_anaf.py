"""e-Factura, contro le pagine dei servizi web di ANAF.

https://mfinante.gov.ro/static/10/eFactura/{upload,staremesaj,listamesaje,descarcare}.html e
«Prezentare servicii web» (prezentare%20api%20efactura.pdf), lette il 2026-12-26. Le risposte
qui sotto sono gli esempi di quelle pagine.
"""
from __future__ import annotations

import asyncio
import io
import zipfile
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs
from xml.etree import ElementTree

import httpx
import pytest

from einvoice import Address, DocumentType, Invoice, LineItem, Party, Payment, get_renderer
from einvoice.countries import renderer_for_country
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
)
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.anaf import AnafTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.generic_hub import GenericHubTransport
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, lost, ok

BASE = "https://api.anaf.ro/test/FCTEL/rest"
#: Mezzogiorno a Bucarest.
NOON = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
FROM = Address("Strada Memorandumului 1", "400114", "Cluj-Napoca", "RO-CJ", country="RO")
TO = Address("Strada Alexandru cel Bun 2", "700732", "Iași", "RO-IS", country="RO")
SELLER = Party(name="Furnizor SRL", vat_number="8000000000", country_code="RO", address=FROM)
BUYER = Party(name="Client SRL", vat_number="14388698", country_code="RO", address=TO)
CONSUMER = Party(name="Ion Popescu", country_code="RO", address=TO)
ABROAD = Party(name="Kunde GmbH", vat_number="136695976", country_code="DE",
               address=Address("Hauptstr. 1", "10115", "Berlin", country="DE"))
#: L'esempio di ``upload.html``.
TAKEN = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<header xmlns="mfp:anaf:dgti:spv:respUploadFisier:v1" '
         'dateResponse="202108051140" ExecutionStatus="0" index_incarcare="3828"/>')
NOTHING = {"eroare": "Nu exista mesaje in intervalul selectat", "titlu": "Lista Mesaje"}


class _Wire(ScriptedWire):
    """Un filo con l'orologio fermo."""

    @staticmethod
    def now() -> datetime:
        return NOON


def run(work: Any) -> Any:
    return asyncio.run(work)


def _sale(buyer: Party = BUYER, *, number: str = "FCT 107", kind: DocumentType = DocumentType.INVOICE) -> Any:
    invoice = Invoice(number=number, date=date(2026, 12, 26), document_type=kind, seller=SELLER, buyer=buyer,
                      currency="RON", payments=[Payment(due_date=date(2027, 1, 25))],
                      lines=[LineItem("Servicii", 1, 100, 21)])
    return renderer_for_country("RO").render(invoice), invoice


def _transport(*replies: Any, environment: str | None = "sandbox", **given: Any) -> Any:
    return transport_for_provider("efactura_anaf", wire=_Wire(*replies), environment=environment, **{
        "api_key": "gettone", "company_id": "RO 8000000000", **given})


def _xml(text: str) -> httpx.Response:
    return httpx.Response(200, headers={"Content-Type": "application/xml"}, content=text.encode())


def _refusal(why: str) -> httpx.Response:
    return _xml('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<header '
                'xmlns="mfp:anaf:dgti:spv:respUploadFisier:v1" dateResponse="202108051144" ExecutionStatus="1">\n'
                f'    <Errors errorMessage="{why}"/>\n</header>')


def _state(inside: str) -> httpx.Response:
    return _xml('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                f'<header xmlns="mfp:anaf:dgti:efactura:stareMesajFactura:v1" {inside}')


def _zip(content: bytes, index: str = "5001131297") -> httpx.Response:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr(f"{index}.xml", content)
        archive.writestr(f"semnatura_{index}.xml", '<Signature xmlns="http://www.w3.org/2000/09/xmldsig#"/>')
    return httpx.Response(200, headers={"Content-Type": "application/zip"}, content=packed.getvalue())


def _message(key: str = "3001503294", **changes: str) -> dict[str, str]:
    """La voce d'esempio di ``listamesaje.html``."""
    return {"data_creare": "202612251336", "cif": "8000000000", "id_solicitare": "5001131297",
            "detalii": "Factura cu id_incarcare=5001131297 emisa de cif_emitent=14388698 pentru "
                       "cif_beneficiar=8000000000", "tip": "FACTURA PRIMITA", "id": key, **changes}


def _page(*items: dict[str, str], page: int = 1, pages: int = 1) -> httpx.Response:
    return ok({"mesaje": list(items), "numar_inregistrari_in_pagina": len(items),
               "numar_total_inregistrari_per_pagina": 500, "numar_total_inregistrari": len(items) * pages,
               "numar_total_pagini": pages, "index_pagina_curenta": page, "serial": "1234AA456", "cui": "8000000000",
               "titlu": "Lista Mesaje disponibile din intervalul 06-09-2022 09:48:20 - 02-11-2022 11:49:24"})


def _wire(transport: Any) -> ScriptedWire:
    """Il filo con le risposte scritte, sotto i controlli del pacchetto."""
    return transport._gate.inner


def _asked(transport: Any, index: int = -1) -> dict[str, str]:
    """I parametri di una richiesta."""
    return {name: value[0] for name, value in parse_qs(_wire(transport).seen[index].url.query.decode()).items()}


# ── l'invio ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment, place", [("sandbox", "test"), ("production", "prod")])
def test_a_sale_to_a_company(environment, place):
    """``POST …/upload?standard=UBL&cif=8000000000``, il file nel corpo, il token OAuth 2.0."""
    document = _sale()
    transport = _transport(_xml(TAKEN), environment=environment)
    result = run(transport.transmit(*document))
    request, = _wire(transport).seen
    assert (request.method, str(request.url)) == (
        "POST", f"https://api.anaf.ro/{place}/FCTEL/rest/upload?standard=UBL&cif=8000000000")
    assert request.headers["authorization"] == "Bearer gettone" and request.content == document[0].content
    assert (result.status, result.provider_id, result.environment) == ("submitted", "3828", environment)


def test_the_standard_is_the_one_of_the_file():
    """«valorile acceptate sunt: UBL, CN, CII sau RASP, unde CN este Credit Note»."""
    transport = _transport(_xml(TAKEN), _xml(TAKEN))
    run(transport.transmit(*_sale(kind=DocumentType.CREDIT_NOTE)))
    invoice = _sale()[1]
    run(transport.transmit(get_renderer("cii").render(invoice), invoice))
    assert [_asked(transport, n)["standard"] for n in (0, 1)] == ["CN", "CII"]


@pytest.mark.parametrize("buyer, extra, path, flags", [
    (BUYER, {}, "upload", {}),
    (ABROAD, {}, "upload", {"extern": "DA"}),
    # «cumparatorul este din exteriorul Romaniei (nu are CUI sau NIF)»: questo il codice ce l'ha.
    (replace(ABROAD, vat_number="RO14388698"), {}, "upload", {}),
    (ABROAD, {"extern": False}, "upload", {}),
    (BUYER, {"extern": True}, "upload", {"extern": "DA"}),
    # «identificatorului CNP = 13 de 0», ovunque lo si scriva.
    (replace(CONSUMER, registration_number="0000000000000"), {}, "uploadb2c", {}),
    (replace(CONSUMER, tax_code="0000000000000"), {}, "uploadb2c", {}),
    (replace(CONSUMER, tax_code="0000000000000"), {"b2c": False}, "upload", {}),
    # Un codice personale vero può essere di chi compra per lavoro: decide chi chiama.
    (replace(CONSUMER, tax_code="1850101120014"), {}, "upload", {}),
    (replace(CONSUMER, tax_code="1850101120014"), {"b2c": True}, "uploadb2c", {}),
    (BUYER, {"autofactura": True, "executare": True}, "upload", {"autofactura": "DA", "executare": "DA"}),
    (BUYER, {"autofactura": False}, "upload", {}),
])
def test_the_invoice_goes_to_its_service(buyer, extra, path, flags):
    transport = _transport(_xml(TAKEN), extra=extra)
    run(transport.transmit(*_sale(buyer)))
    assert _wire(transport).calls == [f"POST /test/FCTEL/rest/{path}"]
    assert _asked(transport) == {"standard": "UBL", "cif": "8000000000", **flags}


def test_an_option_that_is_not_yes_or_no():
    with pytest.raises(ProviderConfigError, match=r"extra\['b2c'\] è True o False"):
        _transport(extra={"b2c": "DA"})


@pytest.mark.parametrize("why, kind", [
    ("Valorile acceptate pentru parametrul standard sunt UBL, CN, CII sau RASP", DocumentRejected),
    ("Marime fisier transmis mai mare de 10 MB.", DocumentRejected),
    ("Fisierul transmis nu este valid. org.xml.sax.SAXParseException; lineNumber: 15; columnNumber: 155; "
     "cvc-elt.1.a: Cannot find the declaration of element &apos;Invoice1&apos;. ", DocumentRejected),
    ("Nu aveti drept in SPV pentru CIF=1234", CredentialsRejected),
    ("Nu exista niciun CIF pentru care sa aveti drept in SPV", CredentialsRejected),
    ("A aparut o eroare tehnica. Cod: XXX", ProviderUnreachable),
])
def test_every_no_has_its_class(why, kind):
    transport = _transport(_refusal(why))
    with pytest.raises(kind) as refused:
        run(transport.transmit(*_sale()))
    assert not isinstance(refused.value, OutcomeUnknown) and why.partition("&")[0] in str(refused.value)
    assert len(_wire(transport).seen) == 1


def test_a_no_without_a_reason_is_still_a_no():
    """``ExecutionStatus`` vale 0 per un file preso e 1 per uno rifiutato."""
    transport = _transport(_xml(TAKEN.replace('ExecutionStatus="0" index_incarcare="3828"', 'ExecutionStatus="1"')))
    with pytest.raises(DocumentRejected, match="ANAF non dice perché"):
        run(transport.transmit(*_sale()))


def test_a_limit_of_the_day_lasts_until_midnight_in_romania():
    transport = _transport(_refusal(
        "S-au incarcat deja 1000 de mesaje de tip RASP pentru cui=1234 in cursul zilei"))
    with pytest.raises(RateLimited, match="Il conto riparte domani") as refused:
        run(transport.transmit(*_sale()))
    assert refused.value.retry_after == 12 * 3600


def test_an_expired_token():
    transport = _transport(httpx.Response(401), httpx.Response(401), httpx.Response(401))
    for work in (lambda: transport.transmit(*_sale()), lambda: transport.list_received(), transport.check_access):
        with pytest.raises(CredentialsRejected):
            run(work())


# ── un invio dall'esito sconosciuto ────────────────────────────────────────


@pytest.mark.parametrize("answer", [
    lost(), _xml(TAKEN.replace(' index_incarcare="3828"', "")), httpx.Response(200, text="<html>Mentenanta</html>"),
    httpx.Response(504)])
def test_a_lost_answer_is_looked_for_among_the_sent(answer):
    """L'elenco non dice il numero: si apre lo ZIP di quelle allo stesso cliente."""
    document = _sale()
    transport = _transport(
        answer,
        _page(_message("3", tip="FACTURA TRIMISA", detalii="… pentru cif_beneficiar=999", id_solicitare="300"),
              _message("2", tip="FACTURA TRIMISA", detalii="… pentru cif_beneficiar=14388698", id_solicitare="200"),
              _message("1", tip="FACTURA TRIMISA", cif_beneficiar="14388698", id_solicitare="100",
                       data_creare="202612251300")),
        _zip(_sale(number="FCT 106")[0].content), _zip(document[0].content))
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*document))
    found = run(transport.recover(*document, raw=unknown.value.raw))
    assert (found.state, found.result.provider_id) == ("received", "200")
    since = datetime.fromtimestamp(int(_asked(transport, 1)["startTime"]) / 1000, UTC)
    assert _asked(transport, 1)["filtru"] == "T" and since == NOON - timedelta(minutes=10)
    assert [_asked(transport, n).get("id") for n in (2, 3)] == ["1", "2"]  # dalla più vecchia; quella di 999 no


def test_what_is_not_found_is_not_a_no():
    """Una fattura in elaborazione non è ancora nell'elenco, e di una scartata non c'è il numero."""
    transport = _transport(lost(), ok(NOTHING), _page(_message("9", tip="FACTURA TRIMISA")), lost(), lost(), lost())
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*_sale()))
    found = run(transport.recover(*_sale(), raw=unknown.value.raw))
    assert (found.state, found.safe_to_resend) == ("unknown", False) and "prima di ritrasmettere" in found.message
    abroad = _sale(ABROAD)  # chi compra non ha un codice romeno: si aprono tutte
    with pytest.raises(ProviderUnreachable):
        run(transport.recover(*abroad, raw=unknown.value.raw))
    assert _wire(transport).calls[3] == "GET /test/FCTEL/rest/descarcare"


# ── lo stato, l'originale, gli errori ──────────────────────────────────────


def test_a_refused_invoice_says_where_the_reasons_are():
    transport = _transport(_state('stare="nok" id_descarcare="123"/>'),
                           _state('stare="XML cu erori nepreluat de sistem"/>'), _state('stare="ok" id_descarcare="1"/>'))
    refused, wrong, fine = (run(transport.fetch_status("3828")) for _ in range(3))
    assert (refused.status, wrong.status, fine.status) == ("rejected", "rejected", "delivered")
    assert "fetch_evidence" in refused.message and "risposta all'invio" in wrong.message and not fine.message
    assert str(_wire(transport).seen[0].url) == f"{BASE}/stareMesaj?id_incarcare=3828"


def test_too_many_questions_about_one_invoice():
    transport = _transport(_state(
        '><Errors errorMessage="S-au facut deja 20 descarcari de mesaj in cursul zilei"/></header>'))
    with pytest.raises(RateLimited):
        run(transport.fetch_status("3828"))
    assert len(_wire(transport).seen) == 1


def test_the_original_is_the_archive_with_the_seal():
    """«un fișier cu factura originala si unul cu semnătura electronica a Ministerului de Finanțe»."""
    document = _sale()[0]
    transport = _transport(_state('stare="ok" id_descarcare="1234"/>'), _zip(document.content))
    proof, = run(transport.fetch_evidence("3828"))
    assert str(_wire(transport).seen[1].url) == f"{BASE}/descarcare?id=1234"
    assert (proof.kind, proof.filename, proof.environment) == ("original", "1234.zip", "sandbox")
    with zipfile.ZipFile(io.BytesIO(proof.content)) as archive:
        assert archive.read("5001131297.xml") == document.content and len(archive.namelist()) == 2


def test_the_reasons_of_a_refusal():
    """La forma del file degli errori non è pubblicata: si legge ogni ``errorMessage``."""
    told = '<header xmlns="x"><Error errorMessage="E: validari globale"/><a><b errorMessage="BR-RO-010"/></a></header>'
    transport = _transport(_state('stare="nok" id_descarcare="123"/>'), _zip(told.encode()))
    proof, = run(transport.fetch_evidence("3828"))
    assert (proof.kind, proof.raw["errors"]) == ("receipt", ["E: validari globale", "BR-RO-010"])


def test_no_evidence_while_anaf_works_on_it():
    transport = _transport(_state('stare="in prelucrare"/>'))
    assert run(transport.fetch_evidence("3828")) == [] and len(_wire(transport).seen) == 1


# ── ciò che arriva ─────────────────────────────────────────────────────────


def test_the_received_invoices():
    """``GET …/listaMesajePaginatieFactura?startTime=…&endTime=…&cif=…&pagina=…&filtru=P``."""
    transport = _transport(_page(_message(), _message("7", data_creare="202607011336", cif_emitent="RO3"), pages=2),
                           _page(_message("8"), page=2, pages=2))
    page = run(transport.list_received())
    start, end = (int((NOON - back).timestamp() * 1000) for back in (timedelta(days=30), timedelta()))
    assert str(_wire(transport).seen[0].url) == (
        f"{BASE}/listaMesajePaginatieFactura?startTime={start}&endTime={end}&cif=8000000000&pagina=1&filtru=P")
    first, second = page
    assert (first.provider_id, first.sender) == ("3001503294", "14388698") and second.sender == "3"
    assert first.received_at == datetime(2026, 12, 25, 11, 36, tzinfo=UTC)  # d'inverno due ore avanti
    assert second.received_at == datetime(2026, 7, 1, 10, 36, tzinfo=UTC)
    assert "ultimi 30 giorni" in page.message
    last = run(transport.list_received(after=page.next))
    assert last.next is None and [one.provider_id for one in last] == ["8"]
    assert {**_asked(transport), "pagina": "1"} == _asked(transport, 0)  # lo stesso periodo, la pagina dopo


def test_how_far_back_the_list_goes():
    """«nu poate fi mai vechi de 60 de zile fata de momentul requestului»: un'ora di margine."""
    transport = _transport(ok(NOTHING), ok(NOTHING))
    page = run(transport.list_received(since=date(2026, 1, 1)))
    assert int(_asked(transport)["startTime"]) == int((NOON - timedelta(days=60, hours=-1)).timestamp() * 1000)
    assert "ultimi 60 giorni" in page.message and len(page) == 0 and page.next is None
    page = run(transport.list_received(since=datetime(2026, 12, 20, tzinfo=UTC)))
    assert int(_asked(transport)["startTime"]) == int(datetime(2026, 12, 20, tzinfo=UTC).timestamp() * 1000)
    assert page.message == ""


def test_a_clock_ahead_of_theirs():
    ahead = {"eroare": "endTime = 26-12-2026 12:00:00 nu poate in viitor fata de momentul requestului"}
    transport = _transport(ok(ahead), _page(_message()))
    assert len(run(transport.list_received())) == 1
    before, after = (int(_asked(transport, n)["endTime"]) for n in (0, 1))
    assert before - after == 10 * 60 * 1000


@pytest.mark.parametrize("why, kind", [
    ("Nu aveti drept in SPV pentru CIF=8000000000", CredentialsRejected),
    ("S-au facut deja 1000 interogari de lista mesaje de catre utilizator in cursul zilei", RateLimited),
    ("CIF introdus= aaa nu este un numar sau nu are o valoare acceptata de sistem", ProviderError)])
def test_a_list_that_anaf_does_not_give(why, kind):
    transport = _transport(ok({"eroare": why, "titlu": "Lista Mesaje"}))
    with pytest.raises(kind, match=why.partition("=")[0]):
        run(transport.list_received())
    assert len(_wire(transport).seen) == 1


def test_an_answer_that_is_not_a_list():
    for answer in (ok({"stare": "ok"}), httpx.Response(200, text="<html/>")):
        with pytest.raises(ProviderError, match="non porta l'elenco"):
            run(_transport(answer).list_received())
    with pytest.raises(ValueError, match="non è il next"):
        run(_transport().list_received(after="2"))


def test_the_file_is_the_archive_with_the_seal():
    document, invoice = _sale()
    transport = _transport(_zip(document.content))
    found = run(transport.fetch_received("3001503294"))
    assert str(_wire(transport).seen[0].url) == f"{BASE}/descarcare?id=3001503294"
    assert found.filename == "3001503294.zip" and found.content.startswith(b"PK")
    assert (found.xml, found.invoices()[0].number) == (document.content, invoice.number)


def test_ten_downloads_of_one_message_do_not_stop_the_others():
    """Il limite è «un anumit mesaj»: l'elenco va avanti, e quel documento porta il problema."""
    spent = ok({"eroare": "S-au facut deja 10 descarcari de mesaj in cursul zilei", "titlu": "Descarcare mesaj"})
    transport = _transport(_page(_message("1"), _message("2")), spent, _zip(_sale()[0].content))

    async def every() -> list[Any]:
        return [one async for one in transport.received()]

    first, second = run(every())
    assert "S-au facut deja 10 descarcari" in first.problem and first.content is None and second.invoices()


def test_the_access_is_a_question_of_one_day():
    long = ok({"eroare": "Lista de mesaje este mai mare decat numarul de 500 elemente permise in pagina. Folositi "
                         "endpoint-ul cu paginatie."})
    transport = _transport(ok({"eroare": "Nu exista mesaje in ultimele 1 zile"}), long,
                           ok({"eroare": "Nu exista niciun CIF pentru care sa aveti drept in SPV"}))
    assert run(transport.check_access()) and run(transport.check_access())
    assert str(_wire(transport).seen[0].url) == f"{BASE}/listaMesajeFactura?zile=1&cif=8000000000&filtru=P"
    with pytest.raises(CredentialsRejected):
        run(transport.check_access())


# ── la risposta a chi ha emesso ────────────────────────────────────────────


def test_a_message_to_the_supplier():
    """L'esempio di ``upload.html`` con ``standard=RASP``: porta l'indice, non l'``id``."""
    transport = _transport(_page(_message("1", id_solicitare="7"), pages=2), _page(_message("2", id_solicitare="191823"),
                           page=2, pages=2), _xml(TAKEN))
    run(transport.send_response("2", "refused", note="mesaj de test, standard RASP"))
    request = _wire(transport).seen[-1]
    assert (request.method, str(request.url)) == ("POST", f"{BASE}/upload?standard=RASP&cif=8000000000")
    assert request.headers["content-type"] == "application/xml"
    root = ElementTree.fromstring(request.content)
    assert root.tag == "{mfp:anaf:dgti:spv:reqMesaj:v1}header"
    assert dict(root.attrib) == {"index_incarcare": "191823", "message": "mesaj de test, standard RASP"}


def test_a_message_that_does_not_leave():
    transport = _transport(ok(NOTHING))
    with pytest.raises(ProviderError, match="La risposta non è partita"):
        run(transport.send_response("2", "refused", note="Mai ordinata"))
    for response, note, why in (("refused", " ", "note"), ("boh", "Ciao", "sconosciuta")):
        with pytest.raises(ValueError, match=why):
            run(transport.send_response("2", response, note=note))
    assert _wire(transport).calls == ["GET /test/FCTEL/rest/listaMesajePaginatieFactura"]


# ── chi chiama in un altro modo ────────────────────────────────────────────


def test_who_writes_the_path_keeps_the_configurable_hub():
    own = "/upload?standard=UBL&cif={company_id}&extern=DA"
    transport = _transport(_xml(TAKEN), ok({"mesaje": [_message(), _message("9", tip="FACTURA TRIMISA")]}),
                           company_id="8000000000", extra={"upload_path": own})
    assert type(transport) is GenericHubTransport
    run(transport.transmit(*_sale()))
    assert _asked(transport) == {"standard": "UBL", "cif": "8000000000", "extern": "DA"}
    page = run(transport.list_received(since=NOON - timedelta(days=3)))
    assert [one.provider_id for one in page] == ["3001503294"] and _asked(transport)["zile"] == "3"


def test_the_form_of_0_12():
    """Senza ``environment=``: il costruttore non rifiuta, e l'indirizzo di ANAF ha l'adattatore."""
    wire = _Wire(_xml(TAKEN), _xml(TAKEN.replace(' index_incarcare="3828"', "")))
    transport = get_transport("hub", TransportConfig(
        name="efactura_anaf", api_key="gettone", company_id="RO8000000000", sandbox=False, wire=wire))
    assert isinstance(transport, AnafTransport)
    assert run(transport.transmit(*_sale())).provider_id == "3828"
    assert str(wire.seen[0].url) == "https://api.anaf.ro/prod/FCTEL/rest/upload?standard=UBL&cif=8000000000"
    bare = run(transport.transmit(*_sale()))
    assert (bare.status, bare.provider_id) == ("submitted", None) and "non porta l'indice" in bare.message
    wrong = get_transport("hub", TransportConfig(
        name="efactura_anaf", api_key="gettone", company_id="8000000000", sandbox=False, wire=_Wire(),
        extra={"b2c": "DA"}))
    with pytest.raises(ProviderError, match="True o False"):
        run(wrong.transmit(*_sale()))

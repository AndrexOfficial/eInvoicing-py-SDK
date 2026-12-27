"""Che cosa racconta Esker di una fattura mandata, e come consegna quelle che arrivano.

Le pagine sono sotto https://doc.esker.com/eskerondemand/cv_ly/en/manager/Content/, lette il 2026-12-26:
``REST/PDP/Flow API/v1.3.0/{POST_frb2b_v1_flows_search,GET_frb2b_v1_flows_flowId}.html``,
``Processes/AR/FrenchB2B/{TransmissionStatusesCodes,PollingPAFlows}.html`` e
``Common_EN/Processes/PDP/{HandlingNonTransmittedInvoices,UnderstandingDuplicates}.html``. I messaggi di ciclo di
vita hanno gli elementi di ``UC1_F202500003_*`` e ``UC2_F202500004_*``, in ``FNFE_RFE_INVOICE/Z.example/TEST/CDAR``
di https://github.com/fnfempe/France_RFE. Chi scrive uno stato, e a chi va, è la tabella della norma XP Z12-012.
"""
from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
from test_adapter_esker import CII, FLOW, FLOWS, UBL, _esker, changed, flow, found, invoice, refused, run, said, taken

from einvoice.errors import CredentialsRejected, ProviderError
from wire_tools import ok

SELLER = ("0002", "100000009", "LE VENDEUR", "SE", "100000009_STATUTS")
BUYER = ("0002", "200000008", "LE CLIENT", "BY", "200000008")
PORTAL = ("0238", "0000", "PPF", "DFH", "")
_SPACES = " ".join(f'xmlns:{prefix}="urn:un:unece:uncefact:data:standard:{name}:100"' for prefix, name in (
    ("rsm", "CrossDomainAcknowledgementAndResponse"), ("ram", "ReusableAggregateBusinessInformationEntity"),
    ("udt", "UnqualifiedDataType"), ("qdt", "QualifiedDataType")))
_NAMED = {"200": ("10", "Déposée"), "201": ("51", "Emise"), "202": ("43", "Reçue"), "203": ("48", "Mise à disposition"),
          "204": ("45", "Prise en charge"), "205": ("1", "Approuvée"), "206": ("49", "Approuvée partiellement"),
          "207": ("46", "En litige"), "208": ("39", "Suspendue"), "209": ("37", "Complétée"), "210": ("50", "Refusée"),
          "211": ("47", "Paiement transmis"), "212": ("47", "Encaissée"), "213": ("8", "Rejetée"), "214": ("5", "Visée"),
          "501": ("5", "Irrecevable")}


def _party(kind: str, party: tuple[str, str, str, str, str], reached: bool = True) -> str:
    scheme, number, name, role, address = party
    where = (f'<ram:URIUniversalCommunication><ram:URIID schemeID="0225">{address}</ram:URIID>'
             "</ram:URIUniversalCommunication>") if reached and address else ""
    return (f'<ram:{kind}><ram:GlobalID schemeID="{scheme}">{number}</ram:GlobalID><ram:Name>{name}</ram:Name>'
            f"<ram:RoleCode>{role}</ram:RoleCode>{where}</ram:{kind}>")


def message(code: str, *to: Any, issuer: Any = None, number: str = "F202500003", day: str = "20250701",
            seller: str = "100000009", at: str = "20250701161000", received: str = "", reasons: tuple[str, ...] = (),
            note: str = "", detail: str = "", kind: str = "380") -> bytes:
    """Un messaggio di ciclo di vita con gli elementi degli esempi. ``issuer`` manca se lo scrive la piattaforma."""
    status, label = _NAMED[code]
    more = "".join(f"<ram:SpecifiedDocumentStatus><ram:ReasonCode>{one}</ram:ReasonCode>"
                   f"<ram:SequenceNumeric>{nth}</ram:SequenceNumeric><ram:IncludedNote><ram:Content>{note}"
                   "</ram:Content></ram:IncludedNote></ram:SpecifiedDocumentStatus>"
                   for nth, one in enumerate(reasons, 1)) + detail
    arrived = (f'<ram:ReceiptDateTime><udt:DateTimeString format="204">{received}</udt:DateTimeString>'
               "</ram:ReceiptDateTime>") if received else ""
    when = f'<ram:IssueDateTime><udt:DateTimeString format="204">{at}</udt:DateTimeString></ram:IssueDateTime>'
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rsm:CrossDomainAcknowledgementAndResponse {_SPACES}><rsm:ExchangedDocumentContext>
<ram:BusinessProcessSpecifiedDocumentContextParameter><ram:ID>REGULATED</ram:ID></ram:BusinessProcessSpecifiedDocumentContextParameter>
<ram:GuidelineSpecifiedDocumentContextParameter><ram:ID>urn.cpro.gouv.fr:1p0:CDV:invoice</ram:ID></ram:GuidelineSpecifiedDocumentContextParameter>
</rsm:ExchangedDocumentContext><rsm:ExchangedDocument><ram:ID>{number}_{code}_{at}</ram:ID><ram:Name>{label}</ram:Name>{when}
<ram:SenderTradeParty><ram:RoleCode>WK</ram:RoleCode></ram:SenderTradeParty>
{_party("IssuerTradeParty", issuer, False) if issuer else
 "<ram:IssuerTradeParty><ram:RoleCode>WK</ram:RoleCode></ram:IssuerTradeParty>"}
{"".join(_party("RecipientTradeParty", one) for one in to or (SELLER, BUYER))}
</rsm:ExchangedDocument><rsm:AcknowledgementDocument><ram:MultipleReferencesIndicator><udt:Indicator>false</udt:Indicator>
</ram:MultipleReferencesIndicator><ram:TypeCode>{23 if issuer else 305}</ram:TypeCode>{when}
<ram:ReferenceReferencedDocument><ram:IssuerAssignedID>{number}</ram:IssuerAssignedID><ram:StatusCode>{status}</ram:StatusCode>
<ram:TypeCode>{kind}</ram:TypeCode>{arrived}
<ram:FormattedIssueDateTime><qdt:DateTimeString format="102">{day}</qdt:DateTimeString></ram:FormattedIssueDateTime>
<ram:ProcessConditionCode>{code}</ram:ProcessConditionCode><ram:ProcessCondition>{label}</ram:ProcessCondition>
<ram:IssuerTradeParty><ram:GlobalID schemeID="0002">{seller}</ram:GlobalID></ram:IssuerTradeParty>{more}
</ram:ReferenceReferencedDocument></rsm:AcknowledgementDocument></rsm:CrossDomainAcknowledgementAndResponse>
""".encode()


def file(content: str | bytes, name: str = "") -> httpx.Response:
    """La risposta con ``docType=Original``."""
    headers = {"Content-Disposition": f'attachment; filename="{name}"'} if name else {}
    return httpx.Response(200, content=content, headers=headers)


def about(key: str, **changes: Any) -> dict[str, Any]:
    """Il flusso di un messaggio su una fattura mandata: «CustomerInvoiceLC», «In: from the PA to the SC»."""
    return flow(key, **{"name": f"{key}.xml", "flowType": "CustomerInvoiceLC", "flowDirection": "In",
                        "flowSyntax": "CDAR", **changes})


def _told(*messages: bytes, content: str | bytes = UBL, **changes: Any) -> tuple[Any, Any]:
    """Un trasporto che chiede di una fattura di cui la piattaforma ha detto questo."""
    return _esker(ok(flow(**changes)), file(content), found(*(about(f"m{nth}") for nth in range(len(messages)))),
                  *(file(one) for one in messages))


def _all(documents: Any) -> list[Any]:
    async def listed() -> list[Any]:
        return [document async for document in documents]

    return list(run(listed()))


# ── com'è andata ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(("acknowledgement", "status", "word", "words"), [
    ({"status": "Pending", "details": []}, "pending", "Pending", "sta ancora controllando"),
    (refused("AttachmentSizeExceeded", "Too big"), "rejected", "Error", "^AttachmentSizeExceeded: Too big$"),
    (refused("AlreadyExistingFlow"), "rejected", "Error", "AlreadyExistingFlow: string; .*vale l'altro flusso"),
    ({"status": "Nuovo"}, "unknown", "Nuovo", "^$")])
def test_a_flow_the_platform_did_not_take(acknowledgement, status, word, words):
    """«Error: One of the following checks has failed», «Pending: The flow has not been integrated yet»: dei
    messaggi non c'è bisogno."""
    transport, wire = _esker(ok(flow(acknowledgement=acknowledgement)))
    told = run(transport.fetch_status(FLOW))
    assert (told.status, told.sdi_status, told.provider_id) == (status, word, FLOW)
    asked = wire.seen[1]
    assert (asked.method, asked.url.path, dict(asked.url.params)) == (
        "GET", f"{FLOWS}/{FLOW}", {"docType": "Metadata"}) and len(wire.seen) == 2
    assert re.search(words, told.message or "")


def test_an_invoice_nobody_talks_about_yet():
    """Si apre la fattura per sapere come si chiama, e si cercano i messaggi da quando è partita."""
    transport, wire = _told()
    told = run(transport.fetch_status(FLOW))
    assert (told.status, told.sdi_status, told.raw["lifecycles"]) == ("submitted", "Ok", [])
    assert dict(wire.seen[2].url.params) == {"docType": "Original"}
    assert wire.calls[3] == f"POST {FLOWS}/search" and wire.body(3) == {"limit": 100, "where": {
        "flowType": ["CustomerInvoiceLC"], "flowDirection": ["In"], "updatedAfter": "2025-07-01T13:09:00.000Z"}}


@pytest.mark.parametrize(("code", "status"), [
    ("200", "submitted"), ("201", "pending"), ("202", "pending"), ("203", "delivered"), ("204", "delivered"),
    ("205", "accepted"), ("206", "accepted"), ("207", "delivered"), ("208", "delivered"), ("209", "delivered"),
    ("210", "rejected"), ("211", "accepted"), ("212", "accepted"), ("213", "rejected")])
def test_each_status_of_the_reform(code, status):
    transport, _wire = _told(message(code, at="20250701161000"))
    told = run(transport.fetch_status(FLOW))
    assert (told.status, told.sdi_status) == (status, code) and told.message.startswith(f"{code}: ")
    (step,) = told.raw["lifecycles"]
    assert (step["flowId"], step["code"], step["at"]) == ("m0", code, "2025-07-01T16:10:00+02:00")


def test_an_invoice_nobody_receives_for_the_customer():
    """«A life cycle notification (CDV) with the number 200 (submitted) and the reason code NON_TRANSMISE»."""
    transport, _wire = _told(message("200", SELLER, PORTAL, reasons=("NON_TRANSMISE",), note="Pas d'adresse active"))
    told = run(transport.fetch_status(FLOW))
    assert (told.status, told.sdi_status) == ("not_delivered", "200/NON_TRANSMISE")
    assert "Pas d'adresse active" in told.message


def test_a_file_that_was_not_admitted_is_named_by_its_name():
    """Un 501 parla di un file che non si è aperto: «IRR_SYNTAX», per chi è su Chorus Pro."""
    refusal = message("501", SELLER, number="F202500003.xml", reasons=("IRR_SYNTAX",))
    other = message("501", SELLER, number="un-altro.xml", reasons=("IRR_SYNTAX",))
    transport, _wire = _told(message("200"), refusal)
    assert run(transport.fetch_status(FLOW)).sdi_status == "501"
    transport, _wire = _told(message("200"), other)
    assert run(transport.fetch_status(FLOW)).sdi_status == "200"


_DEPARTED, _TO_BOTH = (SELLER,), (SELLER, BUYER)


@pytest.mark.parametrize(("steps", "word"), [
    ([("200", 1), ("202", 2), ("203", 3), ("205", 4)], "205"), ([("205", 4), ("203", 3), ("200", 1)], "205"),
    ([("203", 1), ("204", 2), ("207", 3), ("205", 5)], "205"), ([("205", 2), ("212", 9), ("211", 8)], "212"),
    ([("210", 3), ("204", 2), ("203", 9)], "210"), ([("203", 1), ("214", 5)], "203"),
    ([("204", 2), ("205", 2), ("203", 2)], "205"), ([("201", 1), ("202", 1), ("200", 1)], "202"),
    ([("200", 1), ("213", 2)], "213")])
def test_which_status_counts(steps, word):
    """Arrivano in un ordine qualunque, anche due nello stesso secondo. Un rifiuto chiude la fattura, ciò che dice
    chi compra vale più della consegna, e il visto di un agente (214) non dice com'è andata."""
    transport, _wire = _told(*(message(code, at=f"202507{day:02d}100000", reasons=("ADR_ERR",) if code == "213" else ())
                               for code, day in steps))
    assert run(transport.fetch_status(FLOW)).sdi_status == word


@pytest.mark.parametrize(("steps", "word"), [
    ([("200", _DEPARTED), ("213", _DEPARTED)], "200"), ([("203", _TO_BOTH), ("213", _TO_BOTH)], "203"),
    ([("205", _TO_BOTH), ("213", _TO_BOTH)], "205"), ([("200", _DEPARTED), ("213", _TO_BOTH)], "213")])
def test_the_refusal_of_a_copy_leaves_the_first(steps, word):
    """«The status of the original invoice is not affected»: chi la manda due volte riceve un 213 che nomina la
    prima. Alla partenza va solo a chi manda; la piattaforma di chi riceve lo dice a tutti e due (UC2)."""
    transport, _wire = _told(*(message(code, *to, reasons=("DOUBLON",) if code == "213" else ()) for code, to in steps))
    assert run(transport.fetch_status(FLOW)).sdi_status == word


@pytest.mark.parametrize("other", [
    message("210", number="F202500004", reasons=("DOUBLON",)), message("210", seller="300000007"),
    message("210", day="20240701"), b"<rsm:altro", b"<altro/>"],
    ids=["number", "seller", "date", "broken", "not-a-message"])
def test_what_is_said_of_another_invoice_does_not_count(other):
    """Nell'elenco ci sono i messaggi di tutte. Uno che non si legge non nasconde gli altri."""
    transport, _wire = _told(other, message("203"))
    told = run(transport.fetch_status(FLOW))
    assert told.sdi_status == "203" and [step["flowId"] for step in told.raw["lifecycles"]] == ["m1"]


def test_a_message_that_cannot_be_downloaded():
    """Uno che non c'è più non ferma gli altri; un accesso negato sì, altrimenti sembrerebbe che non ci sia niente."""
    listed = (ok(flow()), file(UBL), found(about("m0"), about("m1")))
    transport, _wire = _esker(*listed, said(404, "MISSING_RESOURCE"), file(message("205")))
    assert run(transport.fetch_status(FLOW)).sdi_status == "205"
    transport, _wire = _esker(*listed, said(403, "FORBIDDEN_ACCESS"))
    with pytest.raises(CredentialsRejected):
        run(transport.fetch_status(FLOW))


def test_a_message_is_downloaded_once():
    """Un messaggio non cambia. Della fattura appena mandata si sa già come si chiama."""
    transport, wire = _esker(taken(), ok(flow()), found(about("m0")), file(message("202")),
                             ok(flow()), found(about("m0"), about("m1")), file(message("203")))
    run(transport.transmit(*invoice()))
    assert [run(transport.fetch_status(FLOW)).sdi_status for _ in range(2)] == ["202", "203"]
    assert wire.calls.count(f"GET {FLOWS}/m0") == 1 and not wire.replies


def test_a_self_billed_invoice_has_messages_of_its_own():
    """«SupplierInvoiceLC: A lifecycle (CDAR) related to a supplier invoice»."""
    billed = changed(UBL, ("<cbc:InvoiceTypeCode>380<", "<cbc:InvoiceTypeCode>389<"))
    transport, wire = _told(message("203", kind="389"), content=billed, flowType="SupplierInvoice")
    assert run(transport.fetch_status(FLOW)).status == "delivered"
    assert wire.body(3)["where"]["flowType"] == ["SupplierInvoiceLC"]


# ── le pagine di un elenco ─────────────────────────────────────────────────


def _at(second: int) -> str:
    return f"2025-07-01T14:00:{second:02d}.250Z"


def test_the_next_page_starts_from_the_mark_of_the_norm():
    """La norma: ``nextCursor`` nella risposta, ``cursor`` nella richiesta. «If omitted, says that pagination is
    finished», anche se l'elenco dice quanti sono in tutto."""
    transport, wire = _esker(ok(flow()), file(UBL), found(about("m0"), total=2, nextCursor="segno"), file(message("200")),
                             found(about("m1"), total=2), file(message("205")))
    assert run(transport.fetch_status(FLOW)).sdi_status == "205"
    assert wire.body(5)["cursor"] == "segno" and "cursor" not in wire.body(3)["where"]


@pytest.mark.parametrize(("order", "mark", "value"), [
    ((1, 2), "updatedAfter", "2025-07-01T14:00:02.249Z"), ((9, 8), "updatedBefore", "2025-07-01T14:00:08.251Z")])
def test_the_next_page_starts_from_the_last_flow(order, mark, value):
    """Esker non dà un segno: «206 … part of the results». Si riparte dall'istante dell'ultimo, compreso."""
    first = [about(f"m{nth}", updatedAt=_at(second)) for nth, second in enumerate(order)]
    transport, wire = _esker(ok(flow()), file(UBL), found(*first, total=3), file(message("200")), file(message("202")),
                             found(first[1], about("m2", updatedAt=_at(5))), file(message("205")))
    assert run(transport.fetch_status(FLOW)).sdi_status == "205", "la seconda pagina conta"
    assert wire.body(6)["where"][mark] == value and wire.calls.count(f"GET {FLOWS}/m1") == 1


@pytest.mark.parametrize("instants", [
    (_at(3), _at(1), _at(2)), (_at(3), None, _at(4)), ("2025-07-01T13:09:00.001Z",), ()],
    ids=["no-order", "no-instant", "no-progress", "nothing"])
def test_a_list_that_cannot_go_on_says_so(instants):
    """Fermarsi zitti lascerebbe indietro un rifiuto."""
    listed = found(*(about(f"m{nth}", updatedAt=one) for nth, one in enumerate(instants)), total=9)
    transport, _wire = _esker(ok(flow()), file(UBL), listed)
    with pytest.raises(ProviderError, match="altre pagine"):
        run(transport.fetch_status(FLOW))


@pytest.mark.parametrize("total", ["x", ["x"], {"n": 1}])
def test_a_total_that_is_not_a_number(total):
    """Anche da ``outcomes`` esce un errore del pacchetto: è un elenco che si scorre, e la rete che traduce gli
    inciampi degli altri metodi non lo copre."""
    transport, _wire = _esker(ok({"total": total, "limit": 100, "filters": {}, "results": [about("m0")]}))
    with pytest.raises(ProviderError, match="quanti flussi"):
        _all(transport.outcomes(since=date(2025, 7, 1)))


# ── gli esiti di tutte le fatture ──────────────────────────────────────────


def test_the_outcomes_of_every_invoice():
    """Una lettura sola per tutte: il numero, la data e il SIREN dicono di quale si parla. Il giorno comincia dove
    in Europa comincia prima."""
    copy = message("213", SELLER, number="F202500004", reasons=("DOUBLON",), note="Déjà émise")
    transport, wire = _esker(found(about("m0"), about("m1"), about("m2")), file(message("205", at="20250702100000")),
                             file(copy), file(b"<altro/>"))
    first, second = _all(transport.outcomes(since=date(2025, 7, 1)))
    assert wire.body(1) == {"limit": 100, "where": {"flowType": ["CustomerInvoiceLC"], "flowDirection": ["In"],
                                                    "updatedAfter": "2025-06-30T21:00:00.000Z"}}
    assert (first.number, first.issued_on, first.seller, first.status, first.code, first.flow_id) == (
        "F202500003", date(2025, 7, 1), "100000009", "accepted", "205", "m0")
    assert first.at == datetime(2025, 7, 2, 8, 0, tzinfo=UTC) and not first.duplicate
    assert (second.number, second.status, second.duplicate) == ("F202500004", "rejected", True)
    assert second.message.startswith("DOUBLON") and "Déjà émise" in second.message


def test_the_messages_are_the_evidence():
    """Tutti quelli della fattura, com'erano; di un flusso respinto non ce ne sono."""
    deposited, other = message("200", SELLER, PORTAL), message("205", number="F9")
    transport, _wire = _esker(ok(flow()), file(UBL), found(about("m0"), about("m1")), file(deposited), file(other),
                              file(deposited, "F202500003_200.xml"), ok(flow(acknowledgement=refused("InvalidSchema"))))
    (proof,) = run(transport.fetch_evidence(FLOW))
    assert (proof.kind, proof.content, proof.filename) == ("receipt", deposited, "F202500003_200.xml")
    assert proof.at == datetime(2025, 7, 1, 14, 10, tzinfo=UTC)
    assert run(transport.fetch_evidence(FLOW)) == []


# ── ciò che arriva ─────────────────────────────────────────────────────────


def _arrived(key: str = "in-1", **changes: Any) -> dict[str, Any]:
    return flow(key, **{"name": "achat.xml", "flowType": "SupplierInvoice", "flowDirection": "In", **changes})


def test_the_invoices_that_arrived():
    """«SupplierInvoice: A non-self-billed incoming invoice», «CustomerInvoice: … a self-billed incoming invoice»."""
    transport, wire = _esker(found(_arrived(), _arrived("in-2", flowType="CustomerInvoice")))
    page = run(transport.list_received(since=date(2025, 6, 30), limit=500))
    assert wire.body(1) == {"limit": 100, "where": {"flowType": ["SupplierInvoice", "CustomerInvoice"],
                                                    "flowDirection": ["In"], "updatedAfter": "2025-06-29T21:00:00.000Z"}}
    first, second = page.documents
    assert (first.provider_id, first.filename, first.confirmed) == ("in-1", "achat.xml", None)
    assert first.received_at == datetime(2025, 7, 1, 13, 10, tzinfo=UTC) and second.raw["flowType"] == "CustomerInvoice"
    assert (page.next, page.message, page.environment) == (None, "", "production")


def test_who_does_not_say_since_when_gets_a_month():
    transport, wire = _esker(found())
    page = run(transport.list_received())
    assert wire.body(1)["where"]["updatedAfter"] == "2025-06-02T09:00:00.000Z" and "30 giorni" in page.message


def test_every_page_is_read_and_nothing_twice():
    """La pagina seguente riparte da ``next``: il flusso all'estremo torna, e si riconosce."""
    first = [_arrived("in-1", updatedAt=_at(1)), _arrived("in-2", updatedAt=_at(2))]
    transport, wire = _esker(found(*first, total=3), file(UBL), file(CII),
                             found(first[1], _arrived("in-3", updatedAt=_at(3))), file(UBL))
    assert [one.provider_id for one in _all(transport.received(since=date(2025, 7, 1)))] == ["in-1", "in-2", "in-3"]
    assert wire.body(4)["where"]["updatedAfter"] == "2025-07-01T14:00:02.249Z"


@pytest.mark.parametrize("mark", ["200", "offset=3", "updatedAfter=2025-07-01&altro=1"])
def test_a_mark_of_another_list(mark):
    transport, wire = _esker()
    with pytest.raises(ValueError, match="after"):
        run(transport.list_received(after=mark))
    assert wire.seen == []


@pytest.mark.parametrize(("content", "name", "filename"), [
    (UBL.encode(), "achat 7.xml", "achat 7.xml"), (CII.encode(), "", "in-1.xml"), (b"%PDF-1.7\n", "", "in-1.pdf")])
def test_the_file_as_it_was_sent(content, name, filename):
    """«Original: Returns the document originally submitted by the sender»."""
    transport, wire = _esker(file(content, name))
    document = run(transport.fetch_received("in-1"))
    assert (document.content, document.filename, document.provider_id) == (content, filename, "in-1")
    assert (wire.calls[1], dict(wire.seen[1].url.params)) == (f"GET {FLOWS}/in-1", {"docType": "Original"})


def test_there_is_no_mark_for_what_was_taken():
    """Le pagine non danno un modo di segnare un flusso, e il trasporto non finge di averlo."""
    transport, wire = _esker()
    assert "confirm" not in transport.operations and "receive" in transport.operations
    with pytest.raises(ProviderError):
        run(transport.confirm_received("in-1"))
    assert wire.seen == []

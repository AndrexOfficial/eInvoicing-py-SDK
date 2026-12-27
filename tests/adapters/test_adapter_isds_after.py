"""ISDS dopo l'invio: ritrovare un messaggio, gli stati, i cambiamenti, le ricevute firmate.

Le risposte d'esempio sono quelle del manuale «WS pro manipulaci s datovými zprávami» 3.8.1 (§1.5 gli stati, §2.6.5 il
messaggio firmato, §2.8 la ricevuta, §2.9 gli elenchi, §1.11 come si chiede), letto il 2026-12-26.
"""
from __future__ import annotations

import base64
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from test_adapter_isds import (
    BOX,
    CREDENTIALS,
    IS,
    LIVE,
    NOON,
    OTHER,
    TAKEN,
    TEST,
    TOWN,
    asked,
    bill,
    boxes,
    fields,
    run,
    seen,
    told,
)

from einvoice.errors import CredentialsRejected, NotSupported, ProviderError, RateLimited
from einvoice.transport import TransportConfig
from einvoice.transport.adapters.isds import IsdsTransport
from wire_tools import lost

SENT_AT = NOON - timedelta(minutes=30)
RAW = {"sent_at": SENT_AT.isoformat(), "box": BOX}
#: La più piccola busta CMS «signedData» con dentro qualcosa (``<a/>``): un file ``.zfo`` è fatto così.
CMS = bytes.fromhex("302b06092a864886f70d010702a01e301c0201013100301306092a864886f70d010701a00604043c612f3e3100")


def _message(key: str = "78021", number: str | None = "2026/0007", box: str = BOX, state: str = "6") -> str:
    """Un ``dmRecord`` di «Ukázka výstupních XML dat» (§2.9.2), con il numero della fattura fra i suoi campi."""
    reference = f"<q:dmSenderRefNumber>{number}</q:dmSenderRefNumber>" if number else '<q:dmSenderRefNumber xsi:nil="true"/>'
    return (f"<q:dmRecord><q:dmOrdinal>1</q:dmOrdinal><q:dmID>{key}</q:dmID><q:dbIDSender>ximacm6</q:dbIDSender>"
            "<q:dmSender>Testovací exekutor</q:dmSender><q:dmSenderAddress>Dlouhá 1, 12300 Praha, CZ</q:dmSenderAddress>"
            "<q:dmSenderType>15</q:dmSenderType><q:dmRecipient>testovací schránka 007</q:dmRecipient>"
            "<q:dmRecipientAddress>krátká 8, 12300 Praha, CZ</q:dmRecipientAddress>"
            f'<q:dmSenderOrgUnit xsi:nil="true"/><q:dmSenderOrgUnitNum>0</q:dmSenderOrgUnitNum><q:dbIDRecipient>{box}'
            "</q:dbIDRecipient><q:dmToHands xsi:nil=\"true\"/><q:dmAnnotation>zkušební zpráva</q:dmAnnotation>"
            f"{reference}<q:dmPersonalDelivery>false</q:dmPersonalDelivery><q:dmMessageStatus>{state}</q:dmMessageStatus>"
            "<q:dmAttachmentSize>12</q:dmAttachmentSize><q:dmDeliveryTime>2010-03-31T11:41:10.760+02:00</q:dmDeliveryTime>"
            "<q:dmAcceptanceTime>2010-04-05T10:40:11.000+02:00</q:dmAcceptanceTime></q:dmRecord>")


def _sent(*messages: str) -> httpx.Response:
    return told("GetListOfSentMessages", f"<q:dmRecords>{''.join(messages)}</q:dmRecords>")


# ── ritrovare un messaggio ─────────────────────────────────────────────────


def test_a_message_is_found_again_by_its_number():
    """§2.9.2: si cerca per ora di consegna, da poco prima dell'invio, in tutti gli stati."""
    transport = boxes(_sent(_message("78000", None), _message("78010", box=OTHER), _message()))
    recovery = run(transport.recover(*bill(), raw=RAW))
    assert (recovery.state, recovery.result.provider_id, recovery.result.status) == ("received", "78021", "submitted")
    request, = seen(transport)
    assert str(request.url) == f"{TEST}/DS/dx" and asked(transport).tag == f"{IS}GetListOfSentMessages"
    assert fields(asked(transport)) == [("dmFromTime", "2026-12-26T10:25:00Z"), ("dmToTime", None),
                                        ("dmSenderOrgUnitNum", None), ("dmStatusFilter", "-1"), ("dmOffset", "1"),
                                        ("dmLimit", None)]


def test_a_message_that_is_not_there():
    """Fra l'invio e la casella passano secondi, o quattro minuti di antivirus: prima di dieci non si dice di no."""
    transport = boxes(_sent(_message(number="2026/0008")))
    gone = run(transport.recover(*bill(), raw=RAW))
    assert (gone.state, gone.safe_to_resend) == ("not_received", True)
    early = {**RAW, "sent_at": (NOON - timedelta(minutes=9)).isoformat()}
    for transport, raw in ((boxes(_sent()), early), (boxes(_sent()), None), (boxes(_sent()), {"box": BOX}),
                           (boxes(_sent(*[_message(number="1")] * 1000)), RAW)):
        unclear = run(transport.recover(*bill(), raw=raw))
        assert (unclear.state, unclear.safe_to_resend) == ("unknown", False)


@pytest.mark.parametrize("on, since", [(date(2026, 12, 1), "2026-11-30T22:00:00Z"), (date(2027, 1, 4), "2026-12-26T10:55:00Z")])
def test_without_the_time_of_the_sending(on, since):
    """Si parte dalla data della fattura, che può anche essere domani."""
    transport = boxes(_sent(_message(box=OTHER)))
    assert run(transport.recover(*bill(date=on))).result.provider_id == "78021"
    assert fields(asked(transport))[0] == ("dmFromTime", since)


def test_a_resend_after_ten_minutes():
    transport = boxes(_sent(), TOWN, TAKEN)
    assert run(transport.resend(*bill(), raw=RAW)).provider_id == "169100"


# ── lo stato ───────────────────────────────────────────────────────────────

#: «Ukázka výstupních XML dat» di §2.8.1, senza la marca temporale: tre eventi in un ``dmEvent`` solo.
RECEIPT = """<q:dmDelivery><p:dmDm xmlns:p="http://isds.czechpoint.cz/v20"><p:dmID>1721</p:dmID>
<p:dbIDSender>ximacm6</p:dbIDSender><p:dmSender>můj testovací exekutor2</p:dmSender><p:dmRecipient>Jan Svazák</p:dmRecipient>
<p:dmRecipientAddress xsi:nil="true"/><p:dbIDRecipient>fcx6dqk</p:dbIDRecipient><p:dmAnnotation>test 2 nedoručenky</p:dmAnnotation>
<p:dmPersonalDelivery>false</p:dmPersonalDelivery><p:dmAllowSubstDelivery>true</p:dmAllowSubstDelivery></p:dmDm>
<q:dmHash algorithm="SHA-256">ovssggE+BBpZkF92n8hPSLu5Oi0=</q:dmHash>
<q:dmDeliveryTime>2009-06-23T19:51:23.256+02:00</q:dmDeliveryTime><q:dmAcceptanceTime xsi:nil="true"/>
<q:dmMessageStatus>8</q:dmMessageStatus><q:dmEvents><q:dmEvent>
<q:dmEventTime>2009-06-23T19:51:20.100+02:00</q:dmEventTime><q:dmEventDescr>EV0: Datová zpráva byla podána.</q:dmEventDescr>
<q:dmEventTime>2009-06-23T19:51:21.130+02:00</q:dmEventTime><q:dmEventDescr>EV5: Datová zpráva byla dodána do datové schránky
příjemce.</q:dmEventDescr><q:dmEventTime>2009-06-23T19:52:49.029+02:00</q:dmEventTime>
<q:dmEventDescr>EV3: Datová schránka adresáta byla zpětně (tj. po dodání
zprávy), znepřístupněna, datová zpráva není doručitelná (§ 11, odst. 1-4, zákona č.
300/2008 Sb.)</q:dmEventDescr></q:dmEvent></q:dmEvents></q:dmDelivery>"""


def _receipt(state: str, *events: str, arrived: str | None = "2026-12-26T11:51:00.000+01:00") -> httpx.Response:
    """Una ricevuta con un ``dmEvent`` per evento, come vuole l'XSD."""
    when = f"<q:dmDeliveryTime>{arrived}</q:dmDeliveryTime>" if arrived else '<q:dmDeliveryTime xsi:nil="true"/>'
    listed = "".join(f"<q:dmEvent><q:dmEventTime>2026-12-26T11:50:00.000+01:00</q:dmEventTime><q:dmEventDescr>{one}"
                     "</q:dmEventDescr></q:dmEvent>" for one in events)
    return told("GetDeliveryInfo", f"<q:dmDelivery>{when}<q:dmMessageStatus>{state}</q:dmMessageStatus>"
                f"<q:dmEvents>{listed}</q:dmEvents></q:dmDelivery>")


def test_the_receipt_of_the_manual():
    transport = boxes(told("GetDeliveryInfo", RECEIPT))
    status = run(transport.fetch_status("1721"))
    assert (status.status, status.sdi_status, status.provider_id) == ("not_delivered", "8", "1721")
    assert status.message == ("EV3: Datová schránka adresáta byla zpětně (tj. po dodání zprávy), znepřístupněna, datová "
                              "zpráva není doručitelná (§ 11, odst. 1-4, zákona č. 300/2008 Sb.)")
    assert status.raw["dmDm"]["dbIDRecipient"] == "fcx6dqk"
    request, = seen(transport)
    assert str(request.url) == f"{TEST}/DS/dx" and asked(transport).tag == f"{IS}GetDeliveryInfo"
    assert fields(asked(transport)) == [("dmID", "1721")]


@pytest.mark.parametrize("state, events, arrived, status", [
    ("1", ["EV0: a"], False, "submitted"), ("2", ["EV0: a"], False, "submitted"),
    ("3", ["EV0: a", "EV8: b"], False, "not_delivered"), ("4", ["EV0: a", "EV5: b"], True, "delivered"),
    ("5", ["EV0: a", "EV5: b", "EV2: c"], True, "delivered"), ("6", ["EV0: a", "EV5: b", "EV12: c"], True, "delivered"),
    ("7", [], True, "delivered"), ("8", ["EV0: a", "EV5: b", "EV3: c"], True, "not_delivered"),
    ("9", ["EV0: a", "EV5: b", "EV2: c"], True, "delivered"), ("9", ["EV0: a", "EV8: b"], False, "not_delivered"),
    ("9", ["EV0: a", "EV5: b", "EV3: c"], True, "not_delivered"), ("10", ["EV0: a", "EV5: b"], True, "delivered"),
    ("11", [], True, "unknown")])
def test_what_the_states_mean(state, events, arrived, status):
    """§1.5 e §2.8.1. Di un messaggio cancellato (9) resta com'era finito: gli eventi, e l'ora di consegna."""
    when = "2026-12-26T11:51:00.000+01:00" if arrived else None
    seen_now = run(boxes(_receipt(state, *events, arrived=when)).fetch_status("169100"))
    assert (seen_now.status, seen_now.sdi_status, seen_now.message) == (status, state, events[-1] if events else None)


def test_a_status_that_cannot_be_read(no_waiting):
    transport = boxes(httpx.Response(503), lost(), _receipt("4", "EV5: b"))
    assert run(transport.fetch_status("169100")).status == "delivered" and no_waiting == [0.5, 1.5]
    with pytest.raises(ProviderError, match="lo stato del messaggio"):
        run(boxes(told("GetDeliveryInfo", "<q:dmDelivery/>")).fetch_status("169100"))
    with pytest.raises(ProviderError, match="není v databázi") as refused:
        run(boxes(told("GetDeliveryInfo", code="1219", why="Zpráva 1 pro (x) není v databázi")).fetch_status("1"))
    assert refused.value.code == "1219"


CHANGES = "".join(
    f"<q:dmRecord><q:dmID>{key}</q:dmID><q:dmEventTime>{at}</q:dmEventTime><q:dmMessageStatus>{state}</q:dmMessageStatus>"
    "</q:dmRecord>" for key, at, state in (
        ("169100", "2010-10-11T11:18:23.249+02:00", "6"), ("169100", "2010-10-11T11:18:17.308+02:00", "4"),
        ("169101", "2010-10-11T11:20:00.000+02:00", "8"), ("169102", "", "4")))


def test_the_messages_that_have_moved():
    """§2.9.3: un messaggio compare una volta per ogni cambiamento, e conta l'ultimo. L'ordine non è promesso."""
    transport = boxes(told("GetMessageStateChanges", f"<q:dmRecords>{CHANGES}</q:dmRecords>"))
    moved = run(transport.fetch_statuses(since=datetime(2010, 10, 11, 11, 15, tzinfo=timezone(timedelta(hours=2)))))
    assert [(one.provider_id, one.status, one.sdi_status) for one in moved] == [
        ("169100", "delivered", "6"), ("169101", "not_delivered", "8")]
    assert str(seen(transport)[0].url) == f"{TEST}/DS/dx" and asked(transport).tag == f"{IS}GetMessageStateChanges"
    assert fields(asked(transport)) == [("dmFromTime", "2010-10-11T09:15:00Z"), ("dmToTime", None)]
    quiet = boxes(told("GetMessageStateChanges", "<q:dmRecords/>"))
    assert run(quiet.fetch_statuses(since=date(2026, 12, 20))) == []
    assert fields(asked(quiet))[0] == ("dmFromTime", "2026-12-19T22:00:00Z")


# ── le prove ───────────────────────────────────────────────────────────────


def _file(operation: str) -> httpx.Response:
    return told(operation, f"<q:dmSignature>{base64.b64encode(CMS).decode()}</q:dmSignature>")


def test_the_receipt_and_the_message_are_signed_by_isds():
    transport = boxes(_receipt("6", "EV0: a", "EV5: b", "EV12: c"), _file("GetSignedDeliveryInfo"),
                      _file("SignedSentMessageDownload"))
    receipt, original = run(transport.fetch_evidence("169100"))
    assert (receipt.kind, receipt.filename, receipt.content) == ("delivery", "169100-dorucenka.zfo", CMS)
    assert (original.kind, original.filename, original.content) == ("original", "169100-zprava.zfo", CMS)
    arrived = datetime(2026, 12, 26, 10, 51, tzinfo=UTC)
    assert (receipt.at, original.at, receipt.environment) == (arrived, arrived, "sandbox")
    assert [(str(one.url), asked(transport, place).tag, fields(asked(transport, place)))
            for place, one in enumerate(seen(transport)) if place] == [
        (f"{TEST}/DS/dx", f"{IS}GetSignedDeliveryInfo", [("dmID", "169100")]),
        (f"{TEST}/DS/dz", f"{IS}SignedSentMessageDownload", [("dmID", "169100")])]


def test_a_message_that_was_stopped_has_only_a_receipt():
    """§2.1.3: ciò che l'antivirus ha fermato non si scarica."""
    transport = boxes(_receipt("3", "EV0: a", "EV8: b", arrived=None), _file("GetSignedDeliveryInfo"))
    only, = run(transport.fetch_evidence("169100"))
    assert (only.kind, only.at) == ("receipt", None) and len(seen(transport)) == 2


@pytest.mark.parametrize("code", ["1219", "1229"])
def test_a_message_that_isds_does_not_have_any_more(code):
    """Dopo novanta giorni il messaggio è cancellato e la ricevuta resta; ``1229`` è un messaggio che non è ancora
    arrivato (§1.11.3)."""
    transport = boxes(_receipt("9", "EV0: a", "EV5: b"), _file("GetSignedDeliveryInfo"),
                      told("SignedSentMessageDownload", code=code, why="není"))
    assert [one.kind for one in run(transport.fetch_evidence("169100"))] == ["delivery"]


def test_the_proofs_that_cannot_be_had():
    assert run(boxes(_receipt("2", "EV0: a", arrived=None)).fetch_evidence("169100")) == []
    with pytest.raises(RateLimited) as busy:
        run(boxes(_receipt("4"), told("GetSignedDeliveryInfo", code="3009", why="později")).fetch_evidence("169100"))
    assert busy.value.code == "3009"
    with pytest.raises(ProviderError, match="file firmato"):
        run(boxes(_receipt("4"), told("GetSignedDeliveryInfo", "<q:dmSignature/>")).fetch_evidence("169100"))


# ── l'accesso, gli ambienti, la ricezione ──────────────────────────────────


def test_the_access_is_tried_with_the_operation_that_does_nothing():
    transport = boxes(told("DummyOperation"))
    assert run(transport.check_access()) is True
    assert str(seen(transport)[0].url) == f"{TEST}/DS/dz" and asked(transport).tag == f"{IS}DummyOperation"
    with pytest.raises(CredentialsRejected):
        run(boxes(httpx.Response(401)).check_access())


def test_nothing_is_received_from_here():
    """``GetListOfReceivedMessages`` farebbe risultare notificati anche gli atti di fisco e tribunali (§2.9.1)."""
    transport = boxes()
    assert transport.operations == {"send", "status", "recover", "access", "evidence"}
    for call in (transport.list_received(), transport.fetch_received("1")):
        with pytest.raises(NotSupported):
            run(call)
    assert seen(transport) == []


def test_the_two_addresses():
    live = boxes(told("DummyOperation"), environment="production")
    run(live.check_access())
    assert str(seen(live)[0].url) == f"{LIVE}/DS/dz"


def test_the_form_of_0_12():
    """Senza ``environment=`` si va alla prova, e ciò che non va si dice alla prima chiamata."""
    for given, address in (({}, TEST), ({"sandbox": False}, LIVE)):
        transport = boxes(TOWN, TAKEN, environment=None, **given)
        assert run(transport.transmit(*bill())).provider_id == "169100"
        assert str(seen(transport)[0].url).startswith(f"{address}/DS/")
    built: Any = IsdsTransport(TransportConfig(name="isds", **CREDENTIALS, extra={"boxes": {"x": "y"}}))
    with pytest.raises(ProviderError, match="voce 1"):
        run(built.transmit(*bill()))

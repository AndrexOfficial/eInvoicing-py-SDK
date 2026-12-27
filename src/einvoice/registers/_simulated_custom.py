"""Il servizio XML di un registratore Custom, per il registratore simulato.

Legge i comandi come risulta da chi li ha provati su un apparecchio, stranezze comprese:
``3,50`` vale tre centesimi, la quantità non conta, il pagamento «0» fa annullare lo
scontrino, e uno scontrino senza chiusura resta aperto anche se la risposta dice di sì.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from xml.sax.saxutils import escape

from .._xml import parse_untrusted
from ._simulated_till import Refusal, Slip, Till

__all__ = ["PATH", "SETUP", "answer", "busy"]

PATH = "/xml/printer.htm"
SETUP = ("96MK3000001", {"1": "22", "2": "10", "3": "4", "4": "5", "5": "N4", "6": "N1", "7": "N2",
                         "8": "N3", "9": "N5", "10": "N6"})

#: I numeri della tabella ufficiale degli errori, e «valore non valido» per il resto.
_CODES = {"no_document": 5, "sequence": 5, "document_open": 134, "payment_short": 25, "change": 46,
          "department": 28, "cover": 64, "paper": 16, "not_in_service": 47, "closure_needed": 214,
          "nothing_to_close": 71, "already_voided": 8, "already_refunded": 8, "too_much": 142}
_INVALID = 3
#: La tabella dei pagamenti di fabbrica: nome e se finisce nel cassetto.
_PAYMENTS = {1: ("CONTANTE", True), 2: ("ASSEGNO", True), 3: ("CARTA DI CREDITO", False),
             4: ("PAGAMENTO GENERICO", False), 5: ("BUONO PASTO", False), 6: ("SOSPESO", False),
             7: ("CREDITO", False), 8: ("BANCOMAT", False), 11: ("NON RISCOSSO SERVIZI", False),
             12: ("NON RISCOSSO FATTURE", False), 13: ("NON RISCOSSO SSN", False),
             14: ("SCONTO A PAGARE", False)}


class _Malformed(Exception):
    """Un attributo che manca o ha la forma sbagliata: la risposta è «-1», che non spiega altro."""


def _reply(till: Till, status: int = 0, more: str = "", *, last: str = "", slip: Slip | None = None) -> str:
    printer = f"{int(till.cover_open)}{int(till.paper == 'out')}000"
    step = 0 if till.open is None else 3 if till.open.payments else 1
    issued = f"<nClose>{slip.closure:04d}</nClose><fiscalDoc>{slip.number:04d}</fiscalDoc>" if slip else ""
    return ('<?xml version="1.0" encoding="utf-8"?>'
            f'<response success="{str(status == 0).lower()}" status="{status}"><addInfo>'
            f"<lastCommand>{last}</lastCommand>"
            f"<dateTime>{till.now.isoformat(timespec='seconds')}</dateTime>"
            f"<printerStatus>{printer}</printerStatus><fpStatus>000</fpStatus>"
            f"<receiptStep>{step}</receiptStep>{issued}{more}</addInfo></response>")


def answer(till: Till, body: str, *, stop_halfway: bool = False) -> str:
    """La risposta a una richiesta. ``stop_halfway``: finisce la carta a metà del documento."""
    try:
        root = parse_untrusted(body.encode("utf-8"))
        handler = {"printerCommand": _command, "printerFiscalReceipt": _receipt,
                   "printerFiscalReport": _report, "printerNonFiscal": _text}[root.tag]
        return handler(till, root, stop_halfway)
    except (ET.ParseError, KeyError, _Malformed):
        return _reply(till, -1)
    except Refusal as refusal:
        return _reply(till, _CODES.get(refusal.reason, _INVALID))


def busy(till: Till) -> str:
    """Un altro terminale sta mandando un documento: non ha eseguito niente."""
    return _reply(till, 21)


def _cents(one: ET.Element, name: str) -> int:
    """Le cifre fino al primo segno che non lo è: ``3,50`` sono tre centesimi, senza errore."""
    found = re.match(r"\d+", one.get(name, ""))
    if found is None:
        raise _Malformed
    return int(found[0])


# ── printerCommand ─────────────────────────────────────────────────────


def _command(till: Till, root: ET.Element, _halfway: bool) -> str:
    if len(root) != 1:
        raise _Malformed
    return _COMMANDS[root[0].tag](till, root[0])


def _info(till: Till, one: ET.Element) -> str:
    state = "IN SERVIZIO" if till.in_service else "FUORI SERVIZIO"
    return ('<?xml version="1.0" encoding="utf-8"?><infoResp success="true" status="0">'
            f"<serialNumber>{till.serial}</serialNumber><fiscalized>SI</fiscalized>"
            f"<fpuState>{state}</fpuState><zSetNumber>{till.closures}</zSetNumber>"
            f"<simulation>{'SI' if till.training else 'NO'}</simulation><demoMode>NO</demoMode>"
            "<ejFilling>0.1%</ejFilling><certExpired>NO</certExpired></infoResp>")


def _state(till: Till, one: ET.Element) -> str:
    return _reply(till, last=one.tag)


def _reset(till: Till, one: ET.Element) -> str:
    till.cancel()
    return _reply(till, last=one.tag)


def _daily(till: Till, one: ET.Element) -> str:
    def row(name: str, value: int, digits: int = 9) -> str:
        return f"<{name}>{value:0{digits}d}</{name}>"

    today = [slip for slip in till.journal if slip.closure == till.closures + 1]
    return ('<?xml version="1.0" encoding="utf-8"?><dailyTotals>'
            + row("receiptsNum", till.number, 4) + row("receiptsTot", till.takings)
            + row("telematicCancelRecNum", sum(slip.kind == "void" for slip in today), 4)
            + row("telematicCancelRecTot", till.voids)
            + row("telematicRefundRecNum", sum(slip.kind == "refund" for slip in today), 4)
            + row("telematicRefundRecTot", till.refunds) + "</dailyTotals>")


def _on_demand(till: Till, one: ET.Element) -> str:
    last = till.last()
    inside = "" if last is None else (
        f"<lastDocument><number>{last.number}</number><dateTime>{last.at[:19]}</dateTime>"
        f"<total>{last.total / 100:.2f}</total><flagDocCanc>0</flagDocCanc></lastDocument>")
    return _reply(till, more=f'<getVatTotalsOnDemand vatgroup="{escape(one.get("vatgroup", "0"))}" '
                             f'doctype="{escape(one.get("doctype", "0"))}">{inside}</getVatTotalsOnDemand>')


_COMMANDS: dict[str, Callable[[Till, ET.Element], str]] = {
    "getInfo": _info, "queryPrinterStatus": _state, "displayText": _state, "openDrawer": _state,
    "resetPrinter": _reset, "getDailyTotals": _daily, "getVatTotalsOnDemand": _on_demand}


# ── i documenti ────────────────────────────────────────────────────────


def _receipt(till: Till, root: ET.Element, stop_halfway: bool) -> str:
    lines, issued = list(root), None
    if not lines:
        raise _Malformed
    if lines[0].tag == "printDuplicateReceipt":
        till.copy_last()
        return _reply(till, last=lines[0].tag)
    if lines[0].get("checkOnly") == "1":
        kind, reference = _reference(till, lines[0])
        reason = till.refuses(kind, reference)
        return _reply(till, last=lines[0].tag, more=f"<responseBuf>{1 if reason is None else 2}</responseBuf>")
    for position, one in enumerate(lines):
        if stop_halfway and position > len(lines) // 2:
            till.paper = "out"
            raise Refusal("paper")
        if one.tag in ("endFiscalReceipt", "endFiscalReceiptCut"):
            issued = _end(till)
        else:
            _LINES[one.tag](till, one)
    return _reply(till, last=lines[-1].tag, slip=issued)


def _reference(till: Till, one: ET.Element) -> tuple[str, tuple[int, int, str, str]]:
    kind = {"beginRtDocAnnulment": "void", "beginRtDocRefund": "refund"}[one.tag]
    forms = {"docRefZ": r"\d{4}", "docRefNumber": r"\d{4}", "docDate": r"\d{6}", "fiscalSerial": "[0-9A-Z]{11}"}
    for name, form in forms.items():
        if not re.fullmatch(form, one.get(name, "")):
            raise _Malformed
    if one.get("codLottery") == "":             # vuoto non è come assente
        raise _Malformed
    day = one.get("docDate", "")
    return kind, (int(one.get("docRefZ", "")), int(one.get("docRefNumber", "")),
                  f"20{day[4:]}-{day[2:4]}-{day[:2]}", one.get("fiscalSerial", ""))


def _begin(till: Till, one: ET.Element) -> None:
    till.begin()


def _begin_reversal(till: Till, one: ET.Element) -> None:
    kind, reference = _reference(till, one)
    if reference[3] == till.serial and (reason := till.refuses(kind, reference)):
        raise Refusal(reason)
    till.begin(kind, reference)


def _item(till: Till, one: ET.Element) -> None:
    till.sell(one.get("description", "")[:44] or "REPARTO", _cents(one, "unitPrice"),
              _cents(one, "department"))


def _adjustment(till: Till, one: ET.Element) -> None:
    kind, label = one.get("adjustmentType"), one.get("description", "")[:44]
    if kind not in ("2", "3"):
        raise Refusal("amount")
    if one.tag == "printRecSubtotalAdjustment" and kind == "3":
        till.discount_total(label, _cents(one, "amount"))
    elif kind == "3":
        till.discount(label, _cents(one, "amount"))
    else:
        till.sell(label, _cents(one, "amount"), _cents(one, "department"))


def _message(till: Till, one: ET.Element) -> None:
    if one.get("messageType") not in ("1", "2", "3", "4"):
        raise Refusal("amount")
    till.note(one.get("message", "")[:42])


def _lottery(till: Till, one: ET.Element) -> None:
    till.identify(lottery=one.get("code") or "?")


def _customer(till: Till, one: ET.Element) -> None:
    if one.get("pitch") != "B":
        raise Refusal("amount")
    till.identify(tax_id=one.get("description") or "?")


def _payment(till: Till, one: ET.Element) -> None:
    form = _PAYMENTS.get(_cents(one, "paymentType"))
    if form is None:
        till.cancel()                           # uscito «annullato», a zero euro
        raise Refusal("amount")
    till.pay(one.get("description", "")[:44] or form[0], _cents(one, "payment"), cash=form[1])


def _nothing(till: Till, one: ET.Element) -> None:
    """Il subtotale stampato: non cambia niente."""


def _end(till: Till) -> Slip | None:
    slip = till.open
    if slip is None:
        raise Refusal("no_document")
    if slip.kind == "void" and not slip.lines and slip.reference is not None:
        till.open = None
        if till.memo.get("void_needs_lines"):
            return None                         # dice di sì, e non stampa niente
        return till.void_whole(slip.reference)
    return till.close()


_LINES: dict[str, Callable[[Till, ET.Element], None]] = {
    "beginFiscalReceipt": _begin, "beginRtDocAnnulment": _begin_reversal,
    "beginRtDocRefund": _begin_reversal, "printRecItem": _item, "printRecItemAdjustment": _adjustment,
    "printRecSubtotalAdjustment": _adjustment, "printRecSubtotal": _nothing, "printRecMessage": _message,
    "setLotteryCode": _lottery, "fixedLines": _customer, "printRecTotal": _payment}


# ── rapporti e fogli non fiscali ───────────────────────────────────────


def _report(till: Till, root: ET.Element, _halfway: bool) -> str:
    if len(root) != 1 or root[0].tag not in ("printZReport", "printXReport"):
        raise _Malformed
    if root[0].tag == "printXReport":
        till.read_day()
    else:
        till.close_day(empty=False)
    return _reply(till, last=root[0].tag)


def _text(till: Till, root: ET.Element, _halfway: bool) -> str:
    if len(root) < 2 or root[0].tag != "beginNonFiscal" or root[-1].tag != "endNonFiscal":
        raise _Malformed
    till.write(one.get("data", "")[:42] for one in root[1:-1])
    return _reply(till, last=root[-1].tag)

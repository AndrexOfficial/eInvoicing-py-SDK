"""Il servizio ``fpmate.cgi`` di una stampante Epson, per il registratore simulato.

Legge i comandi in modo severo e senza guardare come li scrive :mod:`.epson`: importi con
la virgola, una sola radice nella busta, un comando alla volta dove il manuale ne vuole
uno. Ciò che una stampante vera rifiuta, qui viene rifiutato con lo stesso codice.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from xml.sax.saxutils import escape

from .._xml import parse_untrusted
from ._simulated_till import Refusal, Slip, Till

__all__ = ["PATH", "SETUP", "answer", "busy"]

PATH = "/cgi-bin/fpmate.cgi"
#: La tabella di fabbrica: matricola e reparti.
SETUP = ("99IEC000001", {"1": "22", "2": "10", "3": "4", "4": "5",
                         **{str(index): "22" for index in range(5, 10)},
                         **{str(index): f"N{index - 9}" for index in range(10, 16)}})

_ENVELOPE = "{http://schemas.xmlsoap.org/soap/envelope/}"
#: L'errore nativo di ogni rifiuto, e «vietato adesso» per il resto.
_CODES = {"document_open": 11, "no_document": 11, "sequence": 11, "payment_short": 11,
          "amount": 16, "department": 16, "lottery": 16, "change": 13, "tax_id": 30, "too_much": 21,
          "already_voided": 39, "already_refunded": 40, "not_in_service": 14, "cash": 26}
#: Il comando nativo dietro ogni elemento, come lo nomina ``lastCommand``.
_NATIVE = {"beginFiscalReceipt": 85, "printRecItem": 80, "printRecRefund": 80,
           "printRecItemAdjustment": 83, "printRecSubtotalAdjustment": 83, "printRecMessage": 78,
           "printRecLotteryID": 135, "printRecTotal": 84, "endFiscalReceipt": 87}
#: I pagamenti ammessi: tipo, indici, e se sono contanti.
_PAYMENTS = {"0": (range(6), True), "1": (range(1), True), "2": (range(11), False),
             "3": (range(1, 11), False), "4": (range(1, 100), False), "5": (range(6), False),
             "6": (range(2), False)}
_VAT_GROUPS = {"22": 1, "10": 2, "4": 3, "5": 4, "N4": 0, "N1": 10, "N2": 11, "N3": 12, "N5": 13, "N6": 14}


class _Malformed(Exception):
    """Il servizio si ferma prima di arrivare alla stampante."""


def _reply(ok: bool, code: str = "", status: int = 2, **info: object) -> str:
    items = "".join(f"<{key}>{escape(str(value))}</{key}>" for key, value in info.items())
    return ('<?xml version="1.0" encoding="utf-8"?><soapenv:Envelope '
            'xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
            f'<response success="{str(ok).lower()}" code="{code}" status="{status}"><addInfo>'
            f'<elementList>{",".join(info)}</elementList>{items}</addInfo></response>'
            "</soapenv:Body></soapenv:Envelope>")


def answer(till: Till, body: str, *, stop_halfway: bool = False) -> str:
    """La risposta a una richiesta. ``stop_halfway``: si interrompe a metà del documento."""
    try:
        root = _root(body)
        handler = {"printerCommand": _command, "printerFiscalReceipt": _receipt,
                   "printerFiscalReport": _report, "printerNonFiscal": _text}[root.tag]
    except (_Malformed, KeyError):
        return _reply(False, "PARSER ERROR", 0)
    if root.tag != "printerCommand":
        till.cancel()                           # queste radici cominciano sempre da un azzeramento
        if till.cover_open or till.paper == "out":
            return _reply(False, "EPTR_REC_EMPTY", 3, lastCommand=88, printerStatus=_condition(till))
    last = [0]
    try:
        return handler(till, root, last, stop_halfway)
    except _Malformed:
        return _reply(False, "non valid XML command", 0, lastCommand=last[0])
    except Refusal as refusal:
        if refusal.reason in ("paper", "cover"):
            return _reply(False, "EPTR_REC_EMPTY", 3, lastCommand=last[0], printerStatus=_condition(till))
        return _reply(False, "PRINTER ERROR", _CODES.get(refusal.reason, 17), lastCommand=last[0],
                      printerStatus=_condition(till))


def busy(till: Till) -> str:
    """Sta facendo altro: non ha eseguito niente."""
    return _reply(False, "LAN_ERROR", 0)


def _root(body: str) -> ET.Element:
    try:
        envelope = parse_untrusted(body.encode("utf-8"))
    except ET.ParseError:
        raise _Malformed from None
    if envelope.tag != f"{_ENVELOPE}Envelope" or len(envelope) != 1 or envelope[0].tag != f"{_ENVELOPE}Body":
        raise _Malformed
    if len(envelope[0]) != 1:                   # una radice sola: mai una dentro l'altra
        raise _Malformed
    return envelope[0][0]


def _need(one: ET.Element, name: str, form: str) -> str:
    value = one.get(name)
    if value is None or not re.fullmatch(form, value):
        raise _Malformed
    return value


def _cents(one: ET.Element, name: str) -> int:
    return int(_need(one, name, r"\d{1,7},\d{2}").replace(",", ""))


def _operator(one: ET.Element) -> None:
    if not 1 <= int(_need(one, "operator", r"\d{1,2}")) <= 12:
        raise Refusal("operator")


def _condition(till: Till) -> str:
    paper = "3" if till.cover_open or till.paper == "out" else {"ok": "0", "low": "2"}[till.paper]
    slip = till.open
    document = "1" if slip is None else "3" if slip.payments else "0"
    return f"{paper}01{document}0"


def _euro(cents: int) -> str:
    return f"{cents / 100:.2f}".replace(".", ",")


# ── printerCommand: uno solo, e non azzera niente ──────────────────────


def _command(till: Till, root: ET.Element, last: list[int], _halfway: bool) -> str:
    if len(root) != 1:
        raise _Malformed
    one = root[0]
    handler = {"queryPrinterStatus": _status, "getSerialNumber": _serial, "getDate": _date,
               "directIO": _direct, "resetPrinter": _reset, "openDrawer": _drawer,
               "printRecCash": _cash, "printDuplicateReceipt": _duplicate}.get(one.tag)
    if handler is None:
        raise _Malformed
    if one.tag != "directIO":
        _operator(one)
    return handler(till, one, last)


def _status(till: Till, one: ET.Element, last: list[int]) -> str:
    if _need(one, "statusType", "[01]") == "0":
        return _reply(True, lastCommand=74, printerStatus=_condition(till), cpuRel="12.01",
                      mfRel="05.1", mfStatus=0, fpStatus=_condition(till))
    return _reply(True, lastCommand=138, rtType="I", rtMainStatus="02" if till.in_service else "01",
                  rtSubStatus="08" if till.in_service else "05", rtDailyOpen=int(till.day_open),
                  rtNoWorkingPeriod=int(till.closure_needed), rtFileToSend=till.files_waiting,
                  rtOldFileToSend=0, rtFileRejected=0, rtExpiryCD="20330101", rtExpiryCA="20330101",
                  rtTrainingMode=int(till.training), rtUpgradeResult=0)


def _serial(till: Till, one: ET.Element, last: list[int]) -> str:
    return _reply(True, lastCommand=3217, printerStatus=_condition(till), serialNumber=till.serial)


def _date(till: Till, one: ET.Element, last: list[int]) -> str:
    now = till.now
    return _reply(True, day=now.day, month=now.month, year=now.year, hour=now.hour, minute=now.minute)


def _reset(till: Till, one: ET.Element, last: list[int]) -> str:
    last[0] = 88
    if till.cover_open or till.paper == "out":
        raise Refusal("paper")
    till.cancel()
    return _reply(True, lastCommand=88, printerStatus=_condition(till))


def _drawer(till: Till, one: ET.Element, last: list[int]) -> str:
    last[0] = 50
    return _reply(True, lastCommand=50, printerStatus=_condition(till))


def _cash(till: Till, one: ET.Element, last: list[int]) -> str:
    last[0] = 60
    cents = _cents(one, "amount")
    till.move_cash(cents if _need(one, "direction", "in|out") == "in" else -cents)
    return _reply(True, lastCommand=60, printerStatus=_condition(till))


def _duplicate(till: Till, one: ET.Element, last: list[int]) -> str:
    last[0] = 47
    till.copy_last()
    return _reply(True, lastCommand=47, printerStatus=_condition(till))


def _direct(till: Till, one: ET.Element, last: list[int]) -> str:
    command, data = _need(one, "command", r"\d{4}"), one.get("data", "")
    handler = _DIRECT.get(command)
    last[0] = int(command[1:])
    if handler is None:
        raise Refusal("unknown")
    return _reply(True, lastCommand=int(command[1:]), printerStatus=_condition(till),
                  responseData=handler(till, data))


def _next_number(till: Till, data: str) -> str:
    return f"{data[:2]}{till.number + 1:04d}{1 if till.open is None else 0}"


def _counter(till: Till, data: str) -> str:
    index = data[:2]
    amounts = {"13": till.cash, "24": till.number, "05": till.cancelled, "27": till.closures,
               "28": till.takings, "36": till.refunds, "37": till.voids}
    if index not in amounts or len(data) != 4:
        raise Refusal("unknown")
    return f"{data}+{0:09d}+{amounts[index]:09d}"


def _last(till: Till, data: str) -> str:
    slip = till.last()
    if slip is None:
        return f"{data}{'0' * 9}{'0' * 9}{till.now:%d%m%y%H%M%S}{till.closures + 1:04d}0000".ljust(193)
    moment = f"{slip.at[8:10]}{slip.at[5:7]}{slip.at[2:4]}{slip.at[11:19].replace(':', '')}"
    written = (f"{data}{slip.total:09d}{0:09d}{moment}{slip.closure:04d}{slip.number:04d}"
               f"{till.serial:<12}{slip.lottery:<8}1")
    return written.ljust(193)


def _reference(text: str) -> tuple[int, int, str, str]:
    """``ZZZZ NNNN GGMMAAAA MATRICOLA``."""
    closure, number, day, serial = text.split()
    return int(closure), int(number), f"{day[4:]}-{day[2:4]}-{day[:2]}", serial


def _can_reverse(till: Till, data: str) -> str:
    form = re.fullmatch(r"([12])([0-9A-Z]{11})(\d{8})(\d{4})(\d{4})", data)
    if form is None:
        raise Refusal("amount")
    purpose, serial, day, number, closure = form.groups()
    if serial != till.serial:
        return "1"
    kind = "refund" if purpose == "1" else "void"
    found = till.find(_reference(f"{closure} {number} {day} {serial}"))
    if found is not None and found.kind != "sale":
        return "5" if found.kind == "refund" else "6"
    reason = till.refuses(kind, _reference(f"{closure} {number} {day} {serial}"))
    return {"not_found": "2", "already_refunded": "3", "already_voided": "4"}.get(reason or "", "0")


def _department(till: Till, data: str) -> str:
    vat = till.departments.get(str(int(data)))
    group = 9 if vat is None else _VAT_GROUPS.get(vat, 5)
    return (f"{int(data):02d}{f'REPARTO {int(data)}':<20}{0:09d}{0:09d}{0:09d}0{group:02d}{0:09d}")


def _rate(till: Till, data: str) -> str:
    rate = next((vat for vat, group in _VAT_GROUPS.items() if group == int(data) and vat.isdigit()), "0")
    return f"{data}{int(rate) * 100:04d}"


def _sent(till: Till, data: str) -> str:
    if not 1 <= int(data) <= till.closures:
        return "1"
    return "2" if int(data) > till.closures - till.files_waiting else "0"


_DIRECT: dict[str, Callable[[Till, str], str]] = {
    "1070": _next_number, "2050": _counter, "1387": _last, "9205": _can_reverse, "4202": _department,
    "4205": _rate, "9217": _sent, "4214": lambda till, data: f"{data}{'0' if data == '68' else '1'}",
    "4238": lambda till, data: f"{data}0"}


# ── i documenti ────────────────────────────────────────────────────────


def _receipt(till: Till, root: ET.Element, last: list[int], stop_halfway: bool) -> str:
    lines = [one for one in root if one.tag != "displayText"]
    if not lines:
        raise _Malformed
    opened: tuple[str, tuple[int, int, str, str] | None] = ("sale", None)
    for position, one in enumerate(lines):
        if stop_halfway and position > len(lines) // 2:
            raise Refusal("paper")
        if one.tag == "directIO":
            last[0] = int(_need(one, "command", r"\d{4}")[1:])
            _tax_id(till, one)
            continue
        if one.tag not in _NATIVE:
            raise _Malformed
        _operator(one)
        last[0] = _NATIVE[one.tag]
        if one.tag == "printRecMessage" and _need(one, "messageType", "[1-7]") == "4" and till.open is None:
            opened = _opening(till, one.get("message", ""))
            if opened[0] == "void" and len(lines) == 1 and opened[1] is not None:
                last[0] = 87
                return _issued(till, till.void_whole(opened[1]))
        elif one.tag == "beginFiscalReceipt":
            till.begin(*opened)
        else:
            _LINES[one.tag](till, one)
    if till.open is not None:
        return _reply(False, "INCOMPLETE FILE", 0, lastCommand=last[0])
    last[0] = 87
    return _issued(till, till.journal[-1])


def _opening(till: Till, text: str) -> tuple[str, tuple[int, int, str, str] | None]:
    form = re.fullmatch(r"(VOID|REFUND) (\d{4} \d{4} \d{8} [0-9A-Z]{11})", text)
    if form is None:
        return "sale", None                     # come sulla stampante: una riga qualunque, e si vende
    kind, reference = "void" if form[1] == "VOID" else "refund", _reference(form[2])
    if reference[3] == till.serial and till.find(reference) is None:
        raise Refusal("not_found")
    return kind, reference


def _issued(till: Till, slip: Slip) -> str:
    day, clock = slip.at[:10], slip.at[11:19]
    return _reply(True, lastCommand=87, printerStatus=_condition(till), fiscalReceiptNumber=slip.number,
                  fiscalReceiptAmount=_euro(slip.total),
                  fiscalReceiptDate=f"{day[8:]}/{day[5:7]}/{day[:4]}", fiscalReceiptTime=clock[:5],
                  receiptISODateTime=f"{day.replace('-', '')}T{clock.replace(':', '')}",
                  zRepNumber=slip.closure, serialNumber=till.serial)


def _item(till: Till, one: ET.Element) -> None:
    refund = till.open is not None and till.open.kind != "sale"
    if (one.tag == "printRecRefund") is not refund:
        raise Refusal("not_now")                # dipende da due opzioni, di fabbrica accese
    description = _need(one, "description", ".{1,38}")
    quantity = _need(one, "quantity", r"\d{1,4}(,\d{1,3})?")
    thousandths = round(float(quantity.replace(",", ".")) * 1000)
    if not thousandths:
        raise Refusal("amount")
    price, department = _cents(one, "unitPrice"), int(_need(one, "department", r"\d{1,2}"))
    text = description if thousandths == 1000 else f"{quantity} x {_euro(price)} {description}"
    till.sell(text, (price * thousandths + 500) // 1000, department)


def _line_discount(till: Till, one: ET.Element) -> None:
    if _need(one, "adjustmentType", r"\d{1,2}") != "0":
        raise Refusal("unknown")
    till.discount(_need(one, "description", ".{1,38}"), _cents(one, "amount"))


def _total_discount(till: Till, one: ET.Element) -> None:
    if _need(one, "adjustmentType", r"\d{1,2}") not in ("1", "2"):
        raise Refusal("unknown")
    till.discount_total(_need(one, "description", ".{1,38}"), _cents(one, "amount"))


def _message(till: Till, one: ET.Element) -> None:
    kind = one.get("messageType")
    if kind == "1":                             # intestazione aggiuntiva: solo a documento chiuso
        if till.open is not None:
            raise Refusal("not_now")
        return
    _need(one, "message", ".{0,46}")
    till.note(one.get("message", ""))


def _lottery(till: Till, one: ET.Element) -> None:
    till.identify(lottery=_need(one, "code", ".*"))


def _tax_id(till: Till, one: ET.Element) -> None:
    command, data = one.get("command"), one.get("data", "")
    if command not in ("1060", "1061") or len(data) != (18 if command == "1061" else 13):
        raise Refusal("tax_id")
    till.identify(tax_id=data[2:])


def _payment(till: Till, one: ET.Element) -> None:
    kind, index = _need(one, "paymentType", r"\d"), int(_need(one, "index", r"\d{1,2}"))
    if kind not in _PAYMENTS or index not in _PAYMENTS[kind][0]:
        raise Refusal("amount")
    text = _need(one, "payment", r"0|\d{1,7},\d{2}")
    cents = None if text == "0" else int(text.replace(",", ""))
    if kind == "4" and cents is not None:
        cents *= index                          # tanti buoni uguali: l'importo è quello di uno
    till.pay(_need(one, "description", ".{1,38}"), cents, cash=_PAYMENTS[kind][1])


def _end(till: Till, one: ET.Element) -> None:
    till.close()


_LINES: dict[str, Callable[[Till, ET.Element], None]] = {
    "printRecItem": _item, "printRecRefund": _item, "printRecItemAdjustment": _line_discount,
    "printRecSubtotalAdjustment": _total_discount, "printRecMessage": _message,
    "printRecLotteryID": _lottery, "printRecTotal": _payment, "endFiscalReceipt": _end}


# ── rapporti e fogli non fiscali ───────────────────────────────────────


def _report(till: Till, root: ET.Element, last: list[int], stop_halfway: bool) -> str:
    if len(root) != 1 or root[0].tag not in ("printZReport", "printXReport"):
        raise _Malformed
    _operator(root[0])
    if root[0].tag == "printXReport":
        till.read_day()
        return _reply(True, lastCommand=1, printerStatus=_condition(till), serialNumber=till.serial)
    closed = till.close_day()
    return _reply(True, lastCommand=1, printerStatus=_condition(till), zRepNumber=till.closures,
                  dailyAmount=_euro(closed), serialNumber=till.serial)


def _text(till: Till, root: ET.Element, last: list[int], stop_halfway: bool) -> str:
    inside = [one for one in root if one.tag == "printNormal"]
    if len(root) < 2 or root[0].tag != "beginNonFiscal" or root[-1].tag != "endNonFiscal":
        raise _Malformed
    till.write(_need(one, "data", ".{0,46}") for one in inside)
    return _reply(True, lastCommand=89, printerStatus=_condition(till))

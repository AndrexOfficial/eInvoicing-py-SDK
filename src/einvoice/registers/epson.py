"""Epson: FP-81 II RT, FP-90 III RT e le stampanti fiscali con il servizio ``fpmate.cgi``.

Dai manuali pubblicati da Epson Italia (https://www.scontrinosmart.it/en/fp81ii/documents):
«Fiscal ePOS-Print XML Development Guide» Rev. U e «Communication Protocol» 8.10.

Una richiesta è un file XML in una busta SOAP con **una sola** radice. Quelle che stampano
un documento o un rapporto riportano prima la stampante a zero, annullando ciò che era
aperto; ``printerCommand`` no, ed è con quella che si guarda.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import ClassVar
from xml.sax.saxutils import escape

from .._xml import parse_untrusted
from ..money import D, fmt2
from ..pos import PosPaymentMethod
from .driver import RegisterDriver, Reply, Steps, Stop, cents, requests_with, silent, whole
from .exchange import RegisterAnswer, RegisterRequest
from .model import Maker, OriginalReceipt, RegisterSale, SaleLine
from .operations import Operation, OperationKind
from .outcome import (
    ClosureResult,
    IssuedDocument,
    Mark,
    Paper,
    RegisterDepartment,
    RegisterPayment,
    RegisterStatus,
)
from .problems import Problem

__all__ = ["EpsonDriver"]

_request = requests_with({"Content-Type": "text/xml; charset=utf-8"},
                         "/cgi-bin/fpmate.cgi?devid=local_printer&timeout=10000")

#: Il quarto carattere dello stato quando un documento è aperto. Il 4 non c'è: è un guasto
#: sul finale, e se il documento è uscito lo dicono i totali.
_OPEN = frozenset("023578A")
_MODELS = {"EX": "FP-81 II RT", "EY": "FP-90 III RT", "EA": "RT Server",
           "EB": "FP-81 II RT", "EC": "FP-90 III RT"}
#: I gruppi IVA senza imposta e la natura a cui corrispondono.
_NATURES = {0: "N4", 10: "N1", 11: "N2", 12: "N3", 13: "N5", 14: "N6"}
#: Gli indici dei totali della giornata.
_TOTALS = {"takings": "28", "refunds": "36", "voids": "37"}
_READABLE_DEPARTMENTS = 20
_REFERENCE = re.compile(r"(VOID|REFUND) \d{4} \d{4} \d{8} [0-9A-Z]{11}")

#: Risposta a «posso annullare o rendere questo documento?».
_REFERENCE_ANSWERS = {"2": Problem.REFERENCE_NOT_FOUND, "3": Problem.ALREADY_REFUNDED,
                      "4": Problem.ALREADY_VOIDED, "5": Problem.NOT_A_SALE, "6": Problem.NOT_A_SALE}

#: Gli errori nativi, quando dicono qualcosa di preciso. Gli altri sono «rifiutato».
_NATIVE = {
    2: Problem.PAPER_LOW, 3: Problem.PAPER_OUT, 14: Problem.NOT_IN_SERVICE,
    20: Problem.LIMIT_EXCEEDED, 21: Problem.LIMIT_EXCEEDED, 23: Problem.LIMIT_EXCEEDED,
    24: Problem.LIMIT_EXCEEDED, 26: Problem.CASH_TOO_LOW, 27: Problem.LIMIT_EXCEEDED,
    30: Problem.TAX_ID_REFUSED, 34: Problem.UNSUPPORTED, 38: Problem.TERMINAL_FAILED,
    39: Problem.ALREADY_VOIDED, 40: Problem.ALREADY_REFUNDED, 41: Problem.NOT_A_SALE,
    42: Problem.NOT_A_SALE,
}
#: Gli errori del servizio che arrivano prima di stampare la prima riga.
_BEFORE_THE_LINES = {"NODATA": Problem.COMMAND_REFUSED, "PARSERERROR": Problem.COMMAND_REFUSED,
                     "CONFIGURATIONFILEERROR": Problem.WRONG_SERVICE}
_NO_ANSWER = frozenset({"LANTIMEOUT", "FPNOANSWER", "FPNOANSWERNETWORK"})
#: Comandi nativi, come li nomina ``lastCommand``.
_PAYMENT, _RESET, _LOTTERY, _TAX_IDS = 84, 88, 135, (60, 61)


def _element(name: str, **attributes: str) -> str:
    written = "".join(f' {key}="{escape(value, {chr(34): "&quot;"})}"'
                      for key, value in attributes.items())
    return f"<{name}{written} />"


def _file(root: str, inner: Iterable[str]) -> str:
    return ('<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
            f"<{root}>{''.join(inner)}</{root}></s:Body></s:Envelope>")


def _comma(number: Decimal) -> str:
    return f"{number.normalize():f}".replace(".", ",")


def _euro(text: str) -> Decimal | None:
    """Un importo delle risposte: «1,00», o «1.00» se chi porta ha chiesto il punto."""
    cleaned = text.replace(",", ".")
    return abs(D(cleaned)) if re.fullmatch(r"-?\d+(\.\d+)?", cleaned) else None


def _moment(text: str, *forms: str) -> datetime | None:
    for form in forms:
        try:
            return datetime.strptime(text, form)
        except ValueError:
            continue
    return None


def _day(text: str) -> date | None:
    found = _moment(text, "%Y%m%d", "%d%m%y")
    return found.date() if found else None


class EpsonDriver(RegisterDriver):
    maker = Maker.EPSON
    supports = frozenset(OperationKind)
    letters = "ÄäàâáÇçÉèéêëìïîíÖòôöóÜùüûúÿñÑ£€°"
    #: La tabella di fabbrica. Il 5–9 ripete il 22, dal 16 in poi è tutto esente.
    factory_departments = (
        RegisterDepartment(1, rate=Decimal(22)), RegisterDepartment(2, rate=Decimal(10)),
        RegisterDepartment(3, rate=Decimal(4)), RegisterDepartment(4, rate=Decimal(5)),
        *(RegisterDepartment(index, rate=Decimal(0), nature=f"N{index - 9}")
          for index in range(10, 16)),
    )
    factory_payments: ClassVar = {
        PosPaymentMethod.CASH: "0/0", PosPaymentMethod.CHEQUE: "1/0",
        PosPaymentMethod.BANKERS_DRAFT: "1/0", PosPaymentMethod.CARD: "2/1",
        PosPaymentMethod.BANK_TRANSFER: "2/1", PosPaymentMethod.DIRECT_DEBIT: "2/1",
        PosPaymentMethod.PAGOPA: "2/1", PosPaymentMethod.MEAL_VOUCHER: "3/1",
        PosPaymentMethod.NOT_COLLECTED: "5/1", PosPaymentMethod.NOT_COLLECTED_SERVICES: "5/2",
        PosPaymentMethod.NOT_COLLECTED_INVOICED: "5/3",
        PosPaymentMethod.DISCOUNT_AT_PAYMENT: "6/0",
        PosPaymentMethod.MULTI_PURPOSE_VOUCHER: "6/1",
    }

    # ── riconoscere e leggere ──────────────────────────────────────────

    @classmethod
    def hello(cls) -> RegisterRequest:
        return _request(_file("printerCommand", [
            _element("queryPrinterStatus", operator="1", statusType="0")]), step="hello", timeout=12.0)

    @classmethod
    def recognises(cls, answer: RegisterAnswer) -> bool:
        found = _response(answer.body) if answer.status == 200 else None
        return found is not None and "code" in found.attrib

    def _read(self, request: RegisterRequest, answer: RegisterAnswer) -> Reply:
        if (nothing := silent(answer)) is not None:
            return nothing
        root = _response(answer.body)
        if root is None:
            return Reply(False, Problem.UNREADABLE_ANSWER, uncertain=True)
        if root.get("success") == "true":
            return Reply(True, root=root)
        return self._refusal(Reply(False, root=root))

    @staticmethod
    def _refusal(reply: Reply) -> Reply:
        """Che cosa prova un errore: niente di stampato, documento a metà, o non si sa."""
        assert reply.root is not None
        spelled = (reply.root.get("code") or "").strip()
        # Nei manuali lo stesso errore è scritto con spazi, trattini bassi o minuscole.
        name = re.sub(r"[\s_]", "", spelled).upper()
        code, last = whole(reply.root.get("status")), reply.number("lastCommand")
        detail = f"{spelled} {code or ''}".strip()[:60]

        def refused(problem: Problem, **more: bool) -> Reply:
            return Reply(False, problem, detail, reply.root, code=code, **more)

        if name in _BEFORE_THE_LINES:
            return refused(_BEFORE_THE_LINES[name], untouched=True)
        if name == "LANERROR":                  # la stampante sta finendo un'altra cosa
            return refused(Problem.BUSY, busy=True, untouched=True)
        if name in _NO_ANSWER:
            return refused(Problem.ANSWER_LOST, uncertain=True)
        if name == "EPTRRECEMPTY":
            before = last == _RESET             # si è fermata prima della prima riga
            return refused(Problem.PAPER_OUT, untouched=before, uncertain=not before)
        if name == "PRINTERERROR":
            return refused(_NATIVE.get(code or 0, Problem.COMMAND_REFUSED))
        if name == "NONVALIDXMLCOMMAND":
            return refused(Problem.UNSUPPORTED)
        if name == "EFTPOSERROR":
            return refused(Problem.TERMINAL_FAILED)
        if name == "INCOMPLETEFILE":
            return refused(Problem.COMMAND_REFUSED)
        return refused(Problem.PRINTER_FAULT, uncertain=True)

    def _reason(self, kind: OperationKind, reply: Reply) -> Problem:
        last, code = reply.number("lastCommand"), reply.code
        if code == 16 and last == _LOTTERY:
            return Problem.LOTTERY_REFUSED
        if last in _TAX_IDS and code is not None:
            return Problem.TAX_ID_REFUSED
        if kind in (OperationKind.VOID, OperationKind.REFUND):
            if last == _PAYMENT and code in (17, 21):
                return Problem.REFUND_TOO_HIGH
            if code == 18:
                return Problem.REFERENCE_REFUSED
        elif kind is OperationKind.SALE:
            if last == _PAYMENT and code in (11, 13, 16, 18, 21):
                return Problem.PAYMENT_REFUSED
            if code == 18:                      # un reparto con aliquota zero, o fuori corso
                return Problem.DEPARTMENT_MISSING
        elif kind is OperationKind.REPRINT and code == 17:
            return Problem.LOGIN_REFUSED
        return self._why(reply)

    # ── scrivere ───────────────────────────────────────────────────────

    def _tag(self, name: str, **attributes: str) -> str:
        return _element(name, operator=str(self.settings.operator), **attributes)

    def _command(self, inner: str, step: str, **more: bool) -> RegisterRequest:
        return _request(_file("printerCommand", [inner]), step=step, timeout=15.0, **more)

    def _native(self, command: str, data: str, *, optional: bool = False) -> Steps[str]:
        """Un comando nativo di sola lettura. Vuoto se è facoltativo e la stampante non lo conosce."""
        asked = self._command(_element("directIO", command=command, data=data), "read")
        reply = yield from self._ask(asked, optional=optional)
        return reply.text("responseData") if reply.ok else ""

    def _receipt(self, lines: Iterable[str], step: str) -> list[RegisterRequest]:
        return [_request(_file("printerFiscalReceipt", lines), step=step, acts=True, timeout=60.0)]

    def _items(self, lines: Iterable[SaleLine], element: str = "printRecItem") -> list[str]:
        written = []
        for line in lines:
            exact = line.pieces()
            quantity, price = exact or (Decimal(1), line.amount)
            written.append(self._tag(
                element, description=self._described(line, with_quantity=exact is None),
                quantity=_comma(quantity), unitPrice=_euros(price),
                department=str(self._department(line)), justification="1"))
            if line.discount:
                written.append(self._tag(
                    "printRecItemAdjustment", adjustmentType="0",
                    description=self._words(line.discount_label or "Sconto"),
                    amount=_euros(line.discount), justification="1"))
        return written

    def _notes(self, texts: Sequence[str], kind: str, most: int) -> list[str]:
        printed = [self._words(text, 46) for text in texts]
        return [self._tag("printRecMessage", messageType=kind, index=str(index), font="1", message=text)
                for index, text in enumerate([text for text in printed if text][:most], 1)]

    def _payments(self, sale: RegisterSale) -> list[str]:
        written = []
        for tender in sale.tenders:
            kind, _, index = self._payment(tender).partition("/")
            amounts = [tender.amount]
            if kind == "3" and tender.count > 1:
                amounts = tender.vouchers()
                if len(set(amounts)) == 1 and index == "1":     # tutti uguali: una riga sola
                    kind, index, amounts = "4", str(tender.count), amounts[:1]
            # Zero vuol dire «tutto il resto»: con i contanti esatti comprende l'arrotondamento
            # ai cinque centesimi, che fa la stampante e che da qui non si conosce.
            exact = tender.in_cash and not sale.change
            written += [self._tag("printRecTotal", description=self._words(self._tender_name(tender)),
                                  payment="0" if exact else _euros(amount), paymentType=kind,
                                  index=index or "0", justification="1") for amount in amounts]
        return written

    def _customer(self, lottery_code: str, tax_id: str = "") -> list[str]:
        if lottery_code:
            return [self._tag("printRecLotteryID", code=lottery_code)]
        if tax_id:
            command = "1061" if len(tax_id) == 16 else "1060"
            return [_element("directIO", command=command, data=f"{self.settings.operator:02d}{tax_id}")]
        return []

    def _write_sale(self, sale: RegisterSale) -> list[RegisterRequest]:
        lines = [*self._notes(sale.header, "1", 9), self._tag("beginFiscalReceipt"),
                 *self._items(sale.lines), *self._notes(sale.footer, "2", 99)]
        if sale.discount:
            lines.append(self._tag(
                "printRecSubtotalAdjustment", adjustmentType="1",
                description=self._words(sale.discount_label or "Sconto"),
                amount=_euros(sale.discount), justification="1"))
        lines += [*self._customer(sale.lottery_code, sale.customer_tax_id), *self._payments(sale),
                  self._tag("endFiscalReceipt")]
        return self._receipt(lines, "sale")

    # ── annullo e reso ─────────────────────────────────────────────────

    def _write_void(self, original: OriginalReceipt,
                    sale: RegisterSale | None) -> Steps[list[RegisterRequest]]:
        serial = self._serial_of(original) or (yield from self._serial())
        opening = self._opening("VOID", original, serial)
        found_here = yield from self._can_reverse(original, serial, "2")
        if found_here and not (yield from self._flag("68")):
            return self._receipt([opening], "void")     # la stampante riscrive tutto da sé
        if sale is None:
            raise Stop(Problem.REFERENCE_NOT_FOUND)
        element = "printRecRefund" if (yield from self._flag("59")) else "printRecItem"
        return self._receipt(self._reversal(opening, sale, element, original, found_here), "void")

    def _write_refund(self, original: OriginalReceipt,
                      returned: RegisterSale) -> Steps[list[RegisterRequest]]:
        serial = self._serial_of(original) or (yield from self._serial())
        opening = self._opening("REFUND", original, serial)
        found_here = yield from self._can_reverse(original, serial, "1")
        element = "printRecRefund" if (yield from self._flag("58")) else "printRecItem"
        return self._receipt(self._reversal(opening, returned, element, original, found_here), "refund")

    def _reversal(self, opening: str, sale: RegisterSale, element: str, original: OriginalReceipt,
                  found_here: bool) -> list[str]:
        # Se l'originale è in questa stampante, il codice lotteria lo riprende lei.
        lottery = "" if found_here else original.lottery_code
        return [opening, self._tag("beginFiscalReceipt"), *self._items(sale.lines, element),
                *self._customer(lottery), *self._payments(sale), self._tag("endFiscalReceipt")]

    def _opening(self, word: str, original: OriginalReceipt, serial: str) -> str:
        """La riga che apre un annullo o un reso. Con una lettera sbagliata aprirebbe una vendita."""
        text = f"{word} {original.closure:04d} {original.number:04d} {original.date:%d%m%Y} {serial}"
        if not _REFERENCE.fullmatch(text):
            raise Stop(Problem.REFERENCE_REFUSED)
        return self._tag("printRecMessage", message=text, messageType="4")

    def _can_reverse(self, original: OriginalReceipt, serial: str, purpose: str) -> Steps[bool]:
        """``True`` se l'originale è nel giornale di questa stampante. Qui il numero va prima della chiusura."""
        answer = yield from self._native(
            "9205", f"{purpose}{serial}{original.date:%d%m%Y}{original.number:04d}{original.closure:04d}",
            optional=True)
        if (problem := _REFERENCE_ANSWERS.get(answer[:1])) is not None:
            raise Stop(problem)
        return answer[:1] == "0"

    def _flag(self, number: str) -> Steps[bool]:
        answer = yield from self._native("4214", number)
        return answer[2:3] == "1"

    # ── lo stato ───────────────────────────────────────────────────────

    def _look(self, pause: float = 0.0) -> Steps[RegisterStatus]:
        basic, fiscal = yield from self._states(pause)
        serial = (yield from self._serial()) if self.settings.serial else ""
        return self._named(self._status(basic, fiscal, serial))

    def _states(self, pause: float) -> Steps[tuple[Reply, Reply]]:
        asked = [self._command(self._tag("queryPrinterStatus", statusType=kind), "state") for kind in "01"]
        basic = yield from self._ask(asked[0].after(pause))
        return basic, (yield from self._ask(asked[1], optional=True))

    def _serial(self) -> Steps[str]:
        reply = yield from self._ask(self._command(self._tag("getSerialNumber"), "state"), optional=True)
        return reply.text("serialNumber").upper() if reply.ok else ""

    def _status(self, basic: Reply, fiscal: Reply, serial: str) -> RegisterStatus:
        condition = basic.text("fpStatus").ljust(5, "-")
        faults, notes = [], []
        if condition[1] == "5":
            faults.append(Problem.JOURNAL_FULL)
        elif condition[1] in "234":             # non formattato, precedente, di un'altra stampante
            faults.append(Problem.TECHNICIAN_NEEDED)
        elif condition[1] == "1":
            notes.append(Problem.JOURNAL_NEARLY_FULL)
        if basic.text("mfStatus") in ("1", "2", "3"):       # memoria fiscale: guasta o alla fine
            notes.append(Problem.TECHNICIAN_NEEDED)
        expires = _day(fiscal.text("rtExpiryCD"))
        if expires is not None and (expires - self.at.date()).days <= 60:
            notes.append(Problem.CERTIFICATE_EXPIRING)
        service = fiscal.number("rtMainStatus"), fiscal.number("rtSubStatus")
        return RegisterStatus(
            model=_MODELS.get(serial[3:5], ""), serial=serial, firmware=basic.text("cpuRel"),
            in_service=None if None in service else service == (2, 8),
            training=_yes(fiscal.text("rtTrainingMode")),
            paper={"0": Paper.OK, "2": Paper.LOW, "3": Paper.OUT}.get(condition[0]),
            drawer_open=condition[2] == "0", document_open=condition[3] in _OPEN,
            day_open=_yes(fiscal.text("rtDailyOpen")),
            closure_needed=_yes(fiscal.text("rtNoWorkingPeriod")),
            files_waiting=fiscal.number("rtFileToSend"),
            files_overdue=fiscal.number("rtOldFileToSend"),
            files_rejected=fiscal.number("rtFileRejected"),
            certificate_expires=expires, faults=tuple(faults), notes=tuple(notes))

    def _full_look(self) -> Steps[RegisterStatus]:
        basic, fiscal = yield from self._states(0.0)
        status = self._status(basic, fiscal, (yield from self._serial()))
        closures = yield from self._try(self._counter("27"), None)
        following = yield from self._try(self._next_number(), None)
        clock = yield from self._ask(self._command(self._tag("getDate"), "state"), optional=True)
        parts = [clock.number(name) for name in ("year", "month", "day", "hour", "minute")]
        return self._named(_with(status, closures, following, parts, self.at))

    def _counter(self, index: str) -> Steps[int]:
        """Un totale della giornata: una quantità, o un importo in centesimi."""
        answer = yield from self._native("2050", f"{index}00")
        found = re.search(r"([+-])(\d{9})\s*$", answer)
        if found is None:
            raise Stop(Problem.UNREADABLE_ANSWER)
        return int(found[1] + found[2])

    def _next_number(self) -> Steps[int | None]:
        """Il numero del prossimo documento: quello aperto, se ce n'è uno."""
        answer = yield from self._native("1070", f"{self.settings.operator:02d}")
        return whole(answer[2:6])

    def _mark(self, counter: str) -> Steps[Mark]:
        closures = yield from self._counter("27")
        return Mark.taken(counter, (yield from self._total(counter)), closures=closures)

    def _total(self, counter: str) -> Steps[Decimal | None]:
        return Decimal((yield from self._counter(_TOTALS[counter]))) / 100

    def _clear(self) -> Steps[None]:
        yield self._command(self._tag("resetPrinter"), "clear", acts=True)

    # ── ciò che è uscito ───────────────────────────────────────────────

    def _document(self, reply: Reply, before: Mark) -> Steps[IssuedDocument | None]:
        number, closure = reply.number("fiscalReceiptNumber"), reply.number("zRepNumber")
        if not number:
            return None
        if closure is None and before.closures is not None:     # servizio precedente all'1.042
            closure = before.closures + 1
        printed = f"{reply.text('fiscalReceiptDate')} {reply.text('fiscalReceiptTime')}"
        return IssuedDocument(
            closure, number, reply.text("serialNumber").upper() or self.settings.serial,
            _euro(reply.text("fiscalReceiptAmount")),
            _moment(reply.text("receiptISODateTime"), "%Y%m%dT%H%M%S")
            or _moment(printed, "%d/%m/%Y %H:%M"))
        yield                                   # pragma: no cover - lo rende un generatore

    def _last_document(self, after: Mark) -> Steps[IssuedDocument]:
        closure = None if after.closures is None else after.closures + 1
        # Dal firmware 10.01 (12.01 sui modelli adattati) la stampante lo racconta per intero.
        told = yield from self._native("1387", f"{self.settings.operator:02d}", optional=True)
        if told[60:61] == "1" and whole(told[32:36]) == closure:
            return IssuedDocument(closure, whole(told[36:40]), told[40:51].strip().upper(),
                                  cents(told[2:11]), _moment(told[20:32], "%d%m%y%H%M%S"))
        following = yield from self._next_number()
        return IssuedDocument(closure, following - 1 if following else None, self.settings.serial)

    # ── chiusura, letture, contanti ────────────────────────────────────

    def _write_z(self) -> list[RegisterRequest]:
        # Stampa e poi parla con l'Agenzia, fino a un minuto: la risposta arriva alla fine.
        report = _file("printerFiscalReport", [self._tag("printZReport", timeout="120000")])
        return [_request(report, step="z_report", acts=True, timeout=150.0)]

    def _closure(self, reply: Reply | None, before: Mark) -> Steps[ClosureResult]:
        following = self._next_closure(before)
        number = (reply.number("zRepNumber") if reply else None) or following.number
        if number is not None and number == before.closures:    # RT Server: il numero arriva dopo
            number += 1
        amount = _euro(reply.text("dailyAmount")) if reply else following.amount
        serial = reply.text("serialNumber").upper() if reply else self.settings.serial
        known = ClosureResult(number, amount, serial or self.settings.serial)
        if number is None:
            return known
        sent = yield from self._try(self._transmission(number), known)
        return ClosureResult(number, amount, known.serial, sent.files_waiting, sent.files_rejected,
                             sent.received)

    def _transmission(self, closure: int) -> Steps[ClosureResult]:
        answer = yield from self._native("9217", f"{closure:04d}")
        reply = yield from self._ask(
            self._command(self._tag("queryPrinterStatus", statusType="1"), "state"), optional=True)
        rejected = reply.number("rtFileRejected")
        # «3» vuol dire scartata, ma anche introvabile: lo decide se ci sono file scartati.
        received = {"0": True, "2": False}.get(answer[:1], False if rejected else None)
        return ClosureResult(closure, serial=self.settings.serial,
                             files_waiting=reply.number("rtFileToSend"), files_rejected=rejected,
                             received=received)

    def _write_plain(self, operation: Operation) -> Steps[list[RegisterRequest]]:
        kind = operation.kind
        if kind is OperationKind.X_REPORT:
            return [_request(_file("printerFiscalReport", [self._tag("printXReport")]),
                             step=kind.value, acts=True, timeout=45.0)]
        if kind is OperationKind.TEXT:
            printed = [self._tag("printNormal", font="1", data=self._words(line, 46) or " ")
                       for line in operation.lines]
            return [_request(_file("printerNonFiscal", [
                self._tag("beginNonFiscal"), *printed, self._tag("endNonFiscal")]),
                step=kind.value, acts=True, timeout=45.0)]
        if kind is OperationKind.DRAWER:
            return [self._command(self._tag("openDrawer"), kind.value, acts=True)]
        if kind is OperationKind.REPRINT:
            yield from self._login()
            return [self._command(self._tag("printDuplicateReceipt"), kind.value, acts=True)]
        direction = "in" if kind is OperationKind.CASH_IN else "out"
        assert operation.amount is not None
        return [self._command(self._tag("printRecCash", direction=direction, form="cash",
                                        amount=_euros(operation.amount)), kind.value, acts=True)]

    def _login(self) -> Steps[None]:
        """Il giornale si legge e si ristampa solo dopo l'accesso, che dura mezz'ora."""
        state = yield from self._native("4238", "20", optional=True)
        if state[2:3] != "1":                   # già dentro, o un firmware che non lo chiede
            return
        password = self.settings.journal_password or "12345"
        given = _element("directIO", command="4038", data=f"02{password:<100}")
        asked = self._command(given, "login", secret=True)
        reply = self._read(asked, (yield asked))
        if not reply.ok:
            raise Stop(Problem.LOGIN_REFUSED, reply.detail)

    # ── la programmazione ──────────────────────────────────────────────

    def _programmed(self) -> Steps[tuple[tuple[RegisterDepartment, ...], tuple[RegisterPayment, ...]]]:
        rates: dict[int, Decimal] = {}
        found = []
        for index in range(1, _READABLE_DEPARTMENTS + 1):
            told = yield from self._native("4202", f"{index:02d}")
            group, limit = whole(told[50:52]), cents(told[52:61])
            if group is None:
                raise Stop(Problem.UNREADABLE_ANSWER)
            nature = _NATURES.get(group)
            if nature is None and group not in rates:
                rate = yield from self._native("4205", f"{group:02d}")
                rates[group] = cents(rate[2:6]) or Decimal(0)
            if nature is None and not rates[group]:
                continue                        # un gruppo a zero non si può battere
            found.append(RegisterDepartment(
                index, " ".join(told[2:22].split()), Decimal(0) if nature else rates[group], nature,
                limit or None, told[49:50] == "1"))
        return tuple(found), _PAYMENTS


def _response(body: str) -> ET.Element | None:
    try:
        root = parse_untrusted(body.encode("utf-8"))
    except ET.ParseError:
        return None
    return next((one for one in root.iter() if one.tag.rpartition("}")[2] == "response"
                 and "success" in one.attrib), None)


def _euros(amount: Decimal) -> str:
    return fmt2(amount).replace(".", ",")


def _yes(text: str) -> bool | None:
    return {"0": False, "1": True}.get(text)


def _with(status: RegisterStatus, closures: int | None, following: int | None,
          clock: Sequence[int | None], at: datetime) -> RegisterStatus:
    """Lo stato completo: ultimo documento, chiusure, e l'orologio confrontato con il nostro."""
    notes, now = status.notes, None
    if None not in clock:
        year, month, day, hour, minute = (one or 0 for one in clock)
        now = _moment(f"{year % 100:02d}{month:02d}{day:02d}{hour:02d}{minute:02d}", "%y%m%d%H%M")
    if now is not None and abs((now - at).total_seconds()) > 15 * 60:
        notes = (*notes, Problem.CLOCK)
    return replace(status, last_closure=closures, clock=now, notes=notes,
                   last_document=following - 1 if following else None)


#: Le forme di pagamento sono fisse: un tipo e un indice.
_PAYMENTS = (
    RegisterPayment("0/0", "Contanti", cash=True, collected=True),
    RegisterPayment("1/0", "Assegni", cash=True, collected=True),
    RegisterPayment("2/1", "Pagamento elettronico", cash=False, collected=True),
    RegisterPayment("3/1", "Ticket", cash=False, collected=False),
    RegisterPayment("5/1", "Non riscosso: beni", cash=False, collected=False),
    RegisterPayment("5/2", "Non riscosso: servizi", cash=False, collected=False),
    RegisterPayment("5/3", "Segue fattura", cash=False, collected=False),
    RegisterPayment("5/5", "Servizio sanitario", cash=False, collected=False),
    RegisterPayment("6/0", "Sconto a pagare", cash=False, collected=False),
    RegisterPayment("6/1", "Buono multiuso", cash=False, collected=False),
)

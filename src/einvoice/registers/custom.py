"""Custom: K3, KUBEX-F, Q3X-F, JSMART, BIG PLUS RT con il servizio XML ``/xml/printer.htm``.

**Il manuale del servizio non è pubblico** (0577100M000056 in italiano, 0577200M000082 in
inglese: lo dà Custom, o il rivenditore). La forma dei comandi viene da tre progetti che lo
usano, uno provato su una K3-N RT e uno scritto da chi il manuale ce l'ha; la tabella degli
errori, quella dei pagamenti e le impostazioni sull'apparecchio sono invece di Custom
(https://www.custom4u.it). La prima vendita va fatta con il tecnico, in modalità demo.

I nomi somigliano a quelli di Epson e i valori no: qui gli importi sono centesimi interi, e
``6,00`` verrebbe stampato come sei centesimi senza alcun errore.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import ClassVar
from xml.sax.saxutils import escape

from .._xml import parse_untrusted
from ..money import D
from ..pos import PosPaymentMethod
from .driver import RegisterDriver, Reply, Steps, Stop, cents, in_cents, requests_with, silent, whole
from .exchange import RegisterAnswer, RegisterRequest, basic_authorization
from .model import Maker, OriginalReceipt, RegisterSale
from .operations import Operation, OperationKind
from .outcome import ClosureResult, IssuedDocument, Mark, Outcome, Paper, RegisterStatus
from .problems import Problem

__all__ = ["CustomDriver"]

_request = requests_with({"Content-Type": "text/xml; charset=utf-8"}, "/xml/printer.htm")

#: I totali della giornata, per ciò che ogni documento muove.
_TOTALS = {"takings": "receiptsTot", "refunds": "telematicRefundRecTot",
           "voids": "telematicCancelRecTot"}

#: Sta facendo altro e non ha eseguito niente. Non si azzera: il documento è di qualcun altro.
_BUSY = frozenset({21, 48, 75, 76, 97, 98, 119, 213, 217, 218, 221})
#: Lo scontrino ricevuto uscirà quando si chiude quello aperto dalla tastiera.
_QUEUED = 62
#: Non ha eseguito niente perché non è impostato, o aspetta un tasto.
_NOT_EXECUTED = {44: Problem.CONFIRM_ON_DEVICE, 224: Problem.CONFIRM_ON_DEVICE,
                 219: Problem.WRONG_PROTOCOL, 220: Problem.WRONG_PROTOCOL,
                 222: Problem.WRONG_PROTOCOL}
#: Può essere successo a metà del documento: com'è finita lo dicono i totali.
_IN_THE_MIDDLE = {4: Problem.PRINTER_FAULT, 16: Problem.PAPER_OUT, 31: Problem.JOURNAL_NEARLY_FULL,
                  37: Problem.COVER_OPEN, 64: Problem.COVER_OPEN, 65: Problem.PRINTER_FAULT,
                  66: Problem.PRINTER_FAULT, 67: Problem.PRINTER_FAULT, 68: Problem.PRINTER_FAULT,
                  74: Problem.ANSWER_LOST}
#: Rifiutati. Dalla tabella ufficiale degli errori, raccolti per che cosa deve fare chi è alla cassa.
_REFUSALS: dict[Problem, tuple[int, ...]] = {
    Problem.DOCUMENT_OPEN: (5, 134),
    Problem.LIMIT_EXCEEDED: (9, 10, 102, 108, 118, 141, 142, 143),
    Problem.CLOCK: (12, 13, 14, 22, 57),
    Problem.PAYMENT_REFUSED: (25, 46, 137, 144),
    Problem.DEPARTMENT_MISSING: (28, 29, 124, 148, 215),
    Problem.JOURNAL_FULL: (30, 33, 38, 41, 45),
    Problem.TECHNICIAN_NEEDED: (2, 18, 32, 34, 35, 36, 43, 49, 50, 51, 52, 69, 72, 73, 84, 216, 223),
    Problem.NOT_IN_SERVICE: (47, 59, 60, 77, 81, 82, 83),
    Problem.CLOSURE_NEEDED: (54, 61, 70, 85, 192, 214),
    Problem.TRAINING_MODE: (55, 226),
    Problem.TERMINAL_FAILED: (63, 225),
    Problem.NOTHING_TO_CLOSE: (71,),
    Problem.UNSUPPORTED: (117, 191),
    Problem.LOGIN_REFUSED: (123,),
    Problem.CASH_TOO_LOW: (136, 190),
}
_REFUSED = {code: problem for problem, codes in _REFUSALS.items() for code in codes}


def _element(name: str, **attributes: str) -> str:
    # Aperto e chiuso, come negli esempi di Custom: la forma breve non è detto che la legga ogni modello.
    written = "".join(f' {key}="{escape(value, {chr(34): "&quot;"})}"'
                      for key, value in attributes.items())
    return f"<{name}{written}></{name}>"


def _file(root: str, inner: Iterable[str]) -> str:
    return f'<?xml version="1.0" encoding="UTF-8"?><{root}>{"".join(inner)}</{root}>'


def _command(name: str, step: str, *, acts: bool = False, **attributes: str) -> RegisterRequest:
    return _request(_file("printerCommand", [_element(name, **attributes)]), step=step, acts=acts,
                    timeout=15.0)


def _on_receipt(lines: Iterable[str], step: str, *, acts: bool = True) -> RegisterRequest:
    return _request(_file("printerFiscalReceipt", lines), step=step, acts=acts, timeout=60.0)


def _cash_due(total: Decimal) -> Decimal:
    """Un totale pagato in contanti, arrotondato ai cinque centesimi come fa l'apparecchio."""
    return (total * 20).quantize(Decimal(1), rounding=ROUND_HALF_UP) / 20


class CustomDriver(RegisterDriver):
    maker = Maker.CUSTOM
    supports = frozenset({OperationKind.CHECK, OperationKind.SALE, OperationKind.VOID,
                          OperationKind.REFUND, OperationKind.X_REPORT, OperationKind.Z_REPORT,
                          OperationKind.DRAWER, OperationKind.REPRINT, OperationKind.TEXT,
                          OperationKind.CANCEL_OPEN})
    #: Le righe della tabella di fabbrica (P520). Il 9 non c'è: avvia un incasso sul terminale.
    factory_payments: ClassVar = {
        PosPaymentMethod.CASH: "1", PosPaymentMethod.CHEQUE: "2", PosPaymentMethod.BANKERS_DRAFT: "2",
        PosPaymentMethod.CARD: "3", PosPaymentMethod.BANK_TRANSFER: "3",
        PosPaymentMethod.DIRECT_DEBIT: "3", PosPaymentMethod.PAGOPA: "3",
        PosPaymentMethod.MEAL_VOUCHER: "5", PosPaymentMethod.NOT_COLLECTED: "7",
        PosPaymentMethod.NOT_COLLECTED_SERVICES: "11", PosPaymentMethod.NOT_COLLECTED_INVOICED: "12",
        PosPaymentMethod.DISCOUNT_AT_PAYMENT: "14", PosPaymentMethod.MULTI_PURPOSE_VOUCHER: "14",
    }

    #: Annullare riscrivendo la vendita, dopo che la forma breve non ha stampato niente.
    _in_full = False

    # ── riconoscere e leggere ──────────────────────────────────────────

    @classmethod
    def hello(cls) -> RegisterRequest:
        return replace(_command("getInfo", "hello"), timeout=12.0)

    @classmethod
    def recognises(cls, answer: RegisterAnswer) -> bool:
        root = _parsed(answer.body) if answer.status == 200 else None
        if root is None or "status" not in root.attrib:
            return False
        # Anche Epson risponde <response status>, ma con un attributo «code» che qui non esiste.
        return root.tag == "infoResp" or (root.tag == "response" and "code" not in root.attrib)

    def signed(self, request: RegisterRequest) -> RegisterRequest:
        if not self.settings.user:
            return request
        access = basic_authorization(self.settings.user, self.settings.password)
        return replace(request, headers={**request.headers, **access})

    def _read(self, request: RegisterRequest, answer: RegisterAnswer) -> Reply:
        if (nothing := silent(answer)) is not None:
            return nothing
        root = _parsed(answer.body)
        if root is not None and root.tag == "dailyTotals":
            return Reply(True, root=root)       # i totali del giorno arrivano senza la busta
        if root is None or "success" not in root.attrib:
            return Reply(False, Problem.UNREADABLE_ANSWER, uncertain=True)
        written = root.get("status", "").strip()
        code = whole(written)
        if root.get("success", "").strip().lower() == "true" and code == 0:
            return Reply(True, root=root)

        def refused(problem: Problem, **more: bool) -> Reply:
            return Reply(False, problem, f"E{written}" if written else "", root, code=code, **more)

        if code in _BUSY:
            return refused(Problem.BUSY, busy=True, untouched=True)
        if code == _QUEUED:
            return refused(Problem.DOCUMENT_OPEN, uncertain=True, queued=True)
        if code in _NOT_EXECUTED:
            return refused(_NOT_EXECUTED[code], untouched=True)
        if code in _IN_THE_MIDDLE:
            return refused(_IN_THE_MIDDLE[code], uncertain=True)
        # «-1» copre troppe cose, da un attributo sbagliato al tempo scaduto di una chiusura.
        return refused(_REFUSED.get(code or 0, Problem.COMMAND_REFUSED), uncertain=code is None)

    def _reason(self, kind: OperationKind, reply: Reply) -> Problem:
        if reply.code == 8:                     # «già fatto»
            return {OperationKind.VOID: Problem.ALREADY_VOIDED,
                    OperationKind.REFUND: Problem.ALREADY_REFUNDED,
                    OperationKind.Z_REPORT: Problem.NOTHING_TO_CLOSE}.get(kind, Problem.COMMAND_REFUSED)
        if reply.problem is Problem.CLOCK and kind in (OperationKind.VOID, OperationKind.REFUND):
            return Problem.REFERENCE_REFUSED    # la data che non va è quella dello scontrino di origine
        return self._why(reply)

    # ── lo stato ───────────────────────────────────────────────────────

    def _look(self, pause: float = 0.0) -> Steps[RegisterStatus]:
        state = yield from self._ask(_command("queryPrinterStatus", "state").after(pause))
        info = yield from self._ask(_command("getInfo", "state"), optional=True)
        return self._named(self._status(state, info))

    @staticmethod
    def _status(state: Reply, info: Reply) -> RegisterStatus:
        flags = state.text("printerStatus").ljust(5, "0")
        faults, notes = [], []
        filled = re.match(r"\d+(\.\d+)?", info.text("ejFilling").replace(",", "."))
        if flags[3] == "1" or (filled and D(filled[0]) >= 100):
            faults.append(Problem.JOURNAL_FULL)
        elif filled and D(filled[0]) >= 90:
            notes.append(Problem.JOURNAL_NEARLY_FULL)
        if _affirmative(info.text("certExpired")):
            notes.append(Problem.CERTIFICATE_EXPIRING)
        return RegisterStatus(
            serial=info.text("serialNumber").upper(), in_service=_in_service(info),
            training=(_affirmative(info.text("simulation")) or _affirmative(info.text("demoMode")))
            if info.ok else None,
            paper=Paper.OUT if flags[1] == "1" else Paper.OK, cover_open=flags[0] == "1",
            document_open=(state.number("receiptStep") or 0) != 0,
            last_closure=info.number("zSetNumber"), clock=_moment(state.text("dateTime")),
            faults=tuple(faults), notes=tuple(notes))

    def _full_look(self) -> Steps[RegisterStatus]:
        status = yield from self._look()
        today = yield from self._ask(_command("getDailyTotals", "state"), optional=True)
        number, _amount, _at = yield from self._last_receipt()
        issued = today.number("receiptsNum")
        notes = status.notes
        if status.clock is not None and abs((status.clock - self.at).total_seconds()) > 15 * 60:
            notes = (*notes, Problem.CLOCK)
        return replace(status, day_open=None if issued is None else issued > 0, last_document=number,
                       notes=notes)

    def _last_receipt(self) -> Steps[tuple[int | None, Decimal | None, datetime | None]]:
        """Numero, totale e ora dell'ultimo documento. Qui gli importi sono in euro con il punto."""
        reply = yield from self._ask(
            _command("getVatTotalsOnDemand", "read", vatgroup="0", doctype="0"), optional=True)
        last = reply.root.find(".//lastDocument") if reply.ok and reply.root is not None else None
        if last is None:
            return None, None, None
        total = (last.findtext("total") or "").strip()
        return (whole(last.findtext("number")),
                D(total) if re.fullmatch(r"\d+\.\d{2}", total) else None,
                _moment((last.findtext("dateTime") or "").strip()))

    def _mark(self, counter: str) -> Steps[Mark]:
        info = yield from self._ask(_command("getInfo", "state"), optional=True)
        total = yield from self._total(counter)
        number, amount, _at = yield from self._last_receipt()
        return Mark.taken(counter, total, number=number, closures=info.number("zSetNumber"),
                          last_amount=amount)

    def _total(self, counter: str) -> Steps[Decimal | None]:
        today = yield from self._ask(_command("getDailyTotals", "read"), optional=True)
        return cents(today.text(_TOTALS[counter]))

    def _clear(self) -> Steps[None]:
        yield _command("resetPrinter", "clear", acts=True)

    # ── scrivere ───────────────────────────────────────────────────────

    def _note(self, text: str, kind: str) -> str:
        return _element("printRecMessage", message=text, messageType=kind, font="1")

    def _items(self, sale: RegisterSale) -> list[str]:
        written = []
        for line in sale.lines:
            department = str(self._department(line))
            if count := line.quantity_text():
                # L'attributo «quantity» una K3-N lo ignora e batte un pezzo solo: la quantità
                # si scrive nella riga sopra, e l'importo è quello di tutta la riga.
                written.append(self._note(self._words(count, 42), "1"))
            written.append(_element("printRecItem", description=self._described(line),
                                    unitPrice=in_cents(line.amount), department=department))
            if line.discount:
                written.append(_element(
                    "printRecItemAdjustment", adjustmentType="3", amount=in_cents(line.discount),
                    description=self._words(line.discount_label or "SCONTO"), department=department))
        return written

    def _row(self, method: PosPaymentMethod, found: str) -> str:
        """La riga della tabella dei pagamenti: con lo zero lo scontrino verrebbe annullato."""
        if not whole(found):
            raise Stop(Problem.PAYMENT_NOT_MAPPED, method.value)
        return found

    def _payments(self, sale: RegisterSale) -> list[str]:
        written = []
        for tender in sale.tenders:
            row = self._row(tender.method, self._payment(tender))
            amounts = tender.vouchers() if tender.method is PosPaymentMethod.MEAL_VOUCHER else [tender.amount]
            if tender.in_cash and len(sale.tenders) == 1:
                # Pagato tutto in contanti, l'apparecchio arrotonda ai cinque centesimi: con
                # l'importo esatto mancherebbero due centesimi e lo scontrino resterebbe aperto.
                amounts = [max(tender.amount, _cash_due(sale.total))]
            written += [_element("printRecTotal", description=self._words(self._tender_name(tender)),
                                 payment=in_cents(amount), paymentType=row) for amount in amounts]
        return written

    def _write_sale(self, sale: RegisterSale) -> list[RegisterRequest]:
        lines = [_element("beginFiscalReceipt")]
        if sale.lottery_code:
            lines.append(_element("setLotteryCode", code=sale.lottery_code))
        lines += [self._note(text, "1") for text in self._texts(sale.header)]
        lines += self._items(sale)
        if sale.discount:
            lines += [_element("printRecSubtotalAdjustment", adjustmentType="3",
                               description=self._words(sale.discount_label or "SCONTO"),
                               amount=in_cents(sale.discount)), _element("printRecSubtotal")]
        if sale.customer_tax_id:
            lines.append(_element("fixedLines", description=sale.customer_tax_id, pitch="B"))
        lines += [*self._payments(sale), *(self._note(text, "4") for text in self._texts(sale.footer)),
                  _element("endFiscalReceiptCut")]
        return [_on_receipt(lines, "sale")]

    def _texts(self, texts: Sequence[str]) -> list[str]:
        return [text for text in (self._words(one, 42) for one in texts) if text]

    # ── annullo e reso ─────────────────────────────────────────────────

    def _reference(self, original: OriginalReceipt) -> Steps[tuple[dict[str, str], bool]]:
        """Lo scontrino di origine, e se è di questo apparecchio. La matricola ci va sempre."""
        own = self.settings.serial
        if not own:
            info = yield from self._ask(_command("getInfo", "state"), optional=True)
            own = info.text("serialNumber").upper()
        serial = original.serial or own
        if not re.fullmatch("[0-9A-Z]{11}", serial):
            raise Stop(Problem.REFERENCE_REFUSED)
        written = {"docRefZ": f"{original.closure:04d}", "docRefNumber": f"{original.number:04d}",
                   "docDate": f"{original.date:%d%m%y}", "fiscalSerial": serial}
        if original.lottery_code and serial != own:     # vuoto, l'apparecchio rifiuterebbe tutto
            written["codLottery"] = original.lottery_code
        return written, serial == own

    def _allowed(self, element: str, reference: dict[str, str]) -> Steps[None]:
        """Chiede se si può, senza stampare. Solo il «2» vuol dire no per tutte le fonti.

        Si chiede per i documenti di questo apparecchio: degli altri non sa niente, e
        un «non trovato» fermerebbe un reso che si può fare.
        """
        asked = _on_receipt([_element(element, **reference, checkOnly="1")], "reference", acts=False)
        reply = yield from self._ask(asked, optional=True)
        if not reply.ok:
            raise Stop(self._reason(self.doing, reply), reply.detail)
        if reply.text("responseBuf") == "2":
            raise Stop(Problem.REFERENCE_REFUSED)

    def _write_void(self, original: OriginalReceipt,
                    sale: RegisterSale | None) -> Steps[list[RegisterRequest]]:
        reference, own = yield from self._reference(original)
        if own:
            yield from self._allowed("beginRtDocAnnulment", reference)
        elif sale is None:
            raise Stop(Problem.REFERENCE_NOT_FOUND)     # le righe di uno scontrino altrui non le conosce
        in_full = sale is not None and (self._in_full or not own)
        body = [*self._items(sale), *self._payments(sale)] if sale and in_full else []
        return [_on_receipt([_element("beginRtDocAnnulment", **reference), *body,
                             _element("endFiscalReceiptCut")], "void")]

    def _do_void(self, operation: Operation) -> Steps[Outcome]:
        """Prima la forma breve, che l'apparecchio completa da sé.

        Una K3-N RT risponde di sì e non stampa niente: solo allora, e solo dopo aver visto
        che i totali non si sono mossi, si rimanda con le righe e il pagamento.
        """
        outcome = yield from super()._do_void(operation)
        if outcome.problem is Problem.NOTHING_PRINTED and operation.sale is not None:
            self._in_full = True
            outcome = yield from super()._do_void(operation)
        return outcome

    def _write_refund(self, original: OriginalReceipt,
                      returned: RegisterSale) -> Steps[list[RegisterRequest]]:
        reference, own = yield from self._reference(original)
        if own:
            yield from self._allowed("beginRtDocRefund", reference)
        return [_on_receipt([_element("beginRtDocRefund", **reference), *self._items(returned),
                             *self._payments(returned), _element("endFiscalReceiptCut")], "refund")]

    # ── ciò che è uscito ───────────────────────────────────────────────

    def _finish(self, reply: Reply) -> Steps[Reply]:
        """Risponde «riuscito» anche a uno scontrino rimasto aperto: lo dice ``receiptStep``."""
        step = reply.number("receiptStep")
        if step is None:
            state = yield from self._ask(_command("queryPrinterStatus", "state"))
            step = state.number("receiptStep")
        if not step:
            return reply
        problem = Problem.PAYMENT_REFUSED if self.doing is OperationKind.SALE else Problem.COMMAND_REFUSED
        return Reply(False, problem, f"receiptStep {step}", reply.root)

    def _document(self, reply: Reply, before: Mark) -> Steps[IssuedDocument | None]:
        closure, number = reply.number("nClose"), reply.number("fiscalDoc")
        if not number:
            return None                         # «riuscito» senza numero: si va a guardare
        if not closure and before.closures is not None:
            closure = before.closures + 1
        return IssuedDocument(closure or None, number, self.settings.serial,
                              issued_at=_moment(reply.text("dateTime")))
        yield                                   # pragma: no cover - lo rende un generatore

    def _last_document(self, after: Mark) -> Steps[IssuedDocument]:
        number, amount, moment = yield from self._last_receipt()
        closure = None if after.closures is None else after.closures + 1
        return IssuedDocument(closure if number else None, number or None, self.settings.serial,
                              amount, moment)

    # ── chiusura e letture ─────────────────────────────────────────────

    def _write_z(self) -> list[RegisterRequest]:
        # Il tempo è in millisecondi: se scade risponde «-1», e la chiusura può essere fatta.
        report = _element("printZReport", operator=str(self.settings.operator), timeout="60000")
        return [_request(_file("printerFiscalReport", [report]), step="z_report", acts=True,
                         timeout=120.0)]

    def _closure(self, reply: Reply | None, before: Mark) -> Steps[ClosureResult]:
        info = yield from self._ask(_command("getInfo", "state"), optional=True)
        following = self._next_closure(before)
        return replace(following, number=following.number or info.number("zSetNumber"),
                       serial=self.settings.serial or info.text("serialNumber").upper())

    def _write_plain(self, operation: Operation) -> Steps[list[RegisterRequest]]:
        kind = operation.kind
        if kind is OperationKind.X_REPORT:
            report = _element("printXReport", operator=str(self.settings.operator))
            return [_request(_file("printerFiscalReport", [report]), step=kind.value, acts=True,
                             timeout=45.0)]
        if kind is OperationKind.REPRINT:
            return [_on_receipt([_element("printDuplicateReceipt")], kind.value)]
        if kind is OperationKind.TEXT:
            printed = [_element("printNormal", font="1", data=self._words(line, 42) or " ")
                       for line in operation.lines]
            return [_request(_file("printerNonFiscal", [
                _element("beginNonFiscal"), *printed, _element("endNonFiscal")]),
                step=kind.value, acts=True, timeout=45.0)]
        return [_command("openDrawer", kind.value, acts=True)]
        yield                                   # pragma: no cover - lo rende un generatore


def _parsed(body: str) -> ET.Element | None:
    try:
        return parse_untrusted(body.encode("utf-8"))
    except ET.ParseError:
        return None


def _affirmative(text: str) -> bool:
    return text.strip().upper() in ("SI", "SÌ", "1", "TRUE")


def _in_service(info: Reply) -> bool | None:
    """In servizio, fuori servizio, o una parola che non conosciamo."""
    state = " ".join(info.text("fpuState").upper().split())
    if info.text("fiscalized").upper() == "NO" or state.startswith(("FUORI", "NON", "DISMESSO")):
        return False
    return True if state == "IN SERVIZIO" else None


def _moment(text: str) -> datetime | None:
    with suppress(ValueError):
        return datetime.fromisoformat(text).replace(tzinfo=None)
    return None

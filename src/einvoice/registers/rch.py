"""RCH: Print! F, Print! RT e PRINT! 3.0 RT con il servizio web ``service.cgi``.

Dal «Manuale Web Service» (2019, firmware fino al 3.5) e dal manuale utente del 2021. Il
manuale del protocollo aggiornato sta dietro l'accesso di https://support.rch.it: ciò che
viene da altre fonti (il codice lotteria) è segnato dove si usa.

Una vendita è una sequenza di comandi brevi: il primo articolo apre il documento, il
pagamento che copre il totale lo chiude. La risposta dice quanti comandi sono stati
eseguiti, non se il documento è chiuso: lo si chiede sempre dopo.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import ClassVar
from xml.sax.saxutils import escape

from .._xml import parse_untrusted
from ..money import D, q2
from ..pos import PosPaymentMethod
from .driver import RegisterDriver, Reply, Steps, Stop, cents, in_cents, requests_with, silent, whole
from .exchange import RegisterAnswer, RegisterRequest
from .model import Maker, OriginalReceipt, RegisterSale, Tender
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

__all__ = ["RchDriver"]

_request = requests_with({"Content-Type": "application/xml"}, "/service.cgi")

#: Quanto accetta in una richiesta la Print! F (6142 byte), con un po' di margine.
MAX_BODY = 6000
#: Togliere un messaggio dal display e mettersi in registrazione: ogni documento comincia così.
_READY = ("=K", "=C1")
#: Letture dei totali della giornata.
_TOTALS = {"takings": "1", "refunds": "r", "voids": "k"}
_JOURNAL_NUMBER = re.compile(r"DOCUMENTO\s+N\.?\s*(\d{1,4})\s*-\s*(\d{1,4})", re.IGNORECASE)
_SERIAL = re.compile(r"\d{2}[A-Z0-9]{9}")

_ERRORS = {
    7: Problem.TAX_ID_REFUSED, 12: Problem.JOURNAL_FULL, 13: Problem.TECHNICIAN_NEEDED,
    14: Problem.TECHNICIAN_NEEDED, 15: Problem.CLOCK, 16: Problem.REFERENCE_REFUSED,
    17: Problem.TECHNICIAN_NEEDED, 19: Problem.TECHNICIAN_NEEDED, 28: Problem.PRINTER_FAULT,
    30: Problem.JOURNAL_FULL, 39: Problem.REFUND_TOO_HIGH, 41: Problem.LIMIT_EXCEEDED,
    42: Problem.CLOSURE_NEEDED, 43: Problem.LIMIT_EXCEEDED, 44: Problem.LIMIT_EXCEEDED,
    45: Problem.PAYMENT_REFUSED, 46: Problem.LIMIT_EXCEEDED, 49: Problem.PAYMENT_REFUSED,
    52: Problem.CLOSURE_NEEDED, 55: Problem.CLOCK, 56: Problem.CONFIRM_ON_DEVICE,
    58: Problem.TECHNICIAN_NEEDED, 60: Problem.PAPER_OUT, 61: Problem.PRINTER_FAULT,
    62: Problem.PRINTER_FAULT, 63: Problem.PRINTER_FAULT, 64: Problem.COVER_OPEN,
    65: Problem.PRINTER_FAULT, 71: Problem.NOT_IN_SERVICE, 73: Problem.NOT_IN_SERVICE,
    75: Problem.NOT_IN_SERVICE, 78: Problem.FILES_WAITING, 79: Problem.FILES_WAITING,
    80: Problem.TECHNICIAN_NEEDED, 81: Problem.TECHNICIAN_NEEDED, 82: Problem.TECHNICIAN_NEEDED,
    83: Problem.TECHNICIAN_NEEDED, 84: Problem.TECHNICIAN_NEEDED, 86: Problem.TECHNICIAN_NEEDED,
    87: Problem.TECHNICIAN_NEEDED, 88: Problem.CLOCK, 92: Problem.FILES_WAITING,
    93: Problem.CLOSURE_NEEDED, 96: Problem.NOT_IN_SERVICE, 97: Problem.TECHNICIAN_NEEDED,
    98: Problem.PRINTER_FAULT, 100: Problem.CLOSURE_NEEDED,
}
#: Avvisi: il comando è stato eseguito lo stesso.
_NOTICES = {31: Problem.JOURNAL_NEARLY_FULL, 57: Problem.CERTIFICATE_EXPIRING}
#: ``vatCode`` di un reparto senza imposta. Da 1 a 7 è una riga della tabella IVA.
_NATURES = {0: "N4", 8: "N1", 9: "N2", 10: "N3", 11: "N5", 12: "N6"}


def _service(commands: Iterable[str]) -> str:
    written = "".join(f"<cmd>{escape(one)}</cmd>" for one in commands)
    return f'<?xml version="1.0" encoding="UTF-8"?><Service>{written}</Service>'


def _in_pieces(commands: Sequence[str], step: str) -> list[RegisterRequest]:
    """I comandi di un documento in richieste che il registratore accetta per intero."""
    pieces: list[list[str]] = [[]]
    for one in commands:
        if pieces[-1] and len(_service([*pieces[-1], one]).encode("utf-8")) > MAX_BODY:
            pieces.append([])
        pieces[-1].append(one)
    return [_request(_service(piece), step=step, acts=True, timeout=45.0) for piece in pieces]


def _amount(text: str) -> Decimal | None:
    """Un totale: in centesimi, o con la virgola se il firmware lo scrive così."""
    cleaned = "".join(text.split()).replace(",", ".")
    if re.fullmatch(r"-?\d+\.\d{2}", cleaned):
        return D(cleaned)
    return cents(cleaned)


class RchDriver(RegisterDriver):
    maker = Maker.RCH
    supports = frozenset(OperationKind)
    description_length = 32
    #: Parentesi e barre chiudono un campo del comando.
    forbidden = "()/"
    factory_payments: ClassVar = {
        PosPaymentMethod.CASH: "1", PosPaymentMethod.NOT_COLLECTED: "2",
        PosPaymentMethod.CHEQUE: "3", PosPaymentMethod.BANKERS_DRAFT: "3",
        PosPaymentMethod.CARD: "4", PosPaymentMethod.BANK_TRANSFER: "4",
        PosPaymentMethod.DIRECT_DEBIT: "4", PosPaymentMethod.PAGOPA: "4",
        PosPaymentMethod.MEAL_VOUCHER: "5", PosPaymentMethod.NOT_COLLECTED_SERVICES: "6",
        PosPaymentMethod.NOT_COLLECTED_INVOICED: "7", PosPaymentMethod.DISCOUNT_AT_PAYMENT: "9",
        PosPaymentMethod.MULTI_PURPOSE_VOUCHER: "10",
    }

    # ── riconoscere e leggere ──────────────────────────────────────────

    @classmethod
    def hello(cls) -> RegisterRequest:
        return _request(_service(["<</?s"]), step="hello", timeout=12.0)

    @classmethod
    def recognises(cls, answer: RegisterAnswer) -> bool:
        root = _parsed(answer.body) if answer.status == 200 else None
        return root is not None and root.tag == "Service" and root.find("Request/errorCode") is not None

    def _read(self, request: RegisterRequest, answer: RegisterAnswer) -> Reply:
        if (nothing := silent(answer)) is not None:
            return nothing
        reply = Reply(True, root=_parsed(answer.body))
        error = reply.number("errorCode")
        if error is None:
            return replace(reply, ok=False, problem=Problem.UNREADABLE_ANSWER, uncertain=True)
        if reply.number("busy"):
            return replace(reply, ok=False, problem=Problem.BUSY, busy=True, untouched=True)
        if error and error not in _NOTICES:
            return replace(reply, ok=False, problem=_ERRORS.get(error, Problem.COMMAND_REFUSED),
                           detail=f"E{error:02d}", code=error)
        trouble = _trouble(reply)
        sent, done = request.body.count("<cmd>"), reply.number("lastCmd")
        if sent > 1 and done is not None and done < sent:
            # Senza un errore vuol dire carta o coperchio: si è fermato a metà del documento.
            return replace(reply, ok=False, problem=trouble or Problem.COMMAND_REFUSED,
                           detail=f"{done}/{sent}")
        return replace(reply, problem=_NOTICES.get(error) or trouble)

    # ── chiedere ───────────────────────────────────────────────────────

    def _command(self, *commands: str, step: str, acts: bool = False) -> RegisterRequest:
        return _request(_service(commands), step=step, acts=acts, timeout=20.0)

    def _state(self, pause: float = 0.0) -> Steps[Reply]:
        return (yield from self._ask(self._command("<</?s", step="state").after(pause)))

    def _told(self, what: str) -> Steps[str]:
        """Il valore di una lettura. Vuoto se questo firmware non la conosce."""
        reply = yield from self._ask(self._command(f"<</?{what}", step="read"), optional=True)
        if not reply.ok:
            return ""
        text = reply.text("value") or reply.text("valore")
        # Qualche firmware ripete davanti la lettera chiesta, come sulla seriale.
        return text[1:].strip() if what[0].isalpha() and text[:1] == what[0] else text

    def _look(self, pause: float = 0.0) -> Steps[RegisterStatus]:
        state = yield from self._state(pause)
        service, waiting = (yield from self._told("i/*3")), (yield from self._told("i/*5"))
        issued = state.number("lastDocF")
        if issued is None:
            issued = whole((yield from self._told("p")))
        status = self._status(state, service, waiting, issued)
        if self.settings.serial:
            status = replace(status, serial=(yield from self._serial()))
        return self._named(status)

    def _serial(self) -> Steps[str]:
        found = _SERIAL.search((yield from self._told("m")).upper())
        return found.group() if found else ""

    @staticmethod
    def _status(state: Reply, service: str, waiting: str, issued: int | None) -> RegisterStatus:
        flags = "".join(service.split())
        known = re.fullmatch("[01]{6}", flags) is not None
        files = re.match(r"([01])\s*(\d+)/", waiting)
        trouble = _trouble(state)
        return RegisterStatus(
            # Censito, attivato e in modalità RT; né fuori servizio né dismesso.
            in_service=flags[:4] == "1110" and flags[5] == "0" if known else None,
            paper=Paper.OUT if state.number("paperEnd") else Paper.OK,
            cover_open=bool(state.number("coverOpen")), document_open=bool(state.number("idleState")),
            day_open=None if issued is None else issued > 0,
            closure_needed=files[1] == "1" if files else None,
            files_waiting=int(files[2]) if files else None,
            last_closure=state.number("lastZ"), last_document=state.number("lastDocF"),
            faults=(Problem.PRINTER_FAULT,) if trouble is Problem.PRINTER_FAULT else ())

    def _full_look(self) -> Steps[RegisterStatus]:
        status = yield from self._look()
        serial = status.serial or (yield from self._serial())
        firmware, clock = (yield from self._told("f")), (yield from self._told("d"))
        journal, checkup = (yield from self._told("i")), (yield from self._told("i/*2"))
        faults, notes, now = list(status.faults), list(status.notes), None
        if journal[5:6] == "1":
            faults.append(Problem.JOURNAL_FULL)
        elif journal[4:5] == "1":
            notes.append(Problem.JOURNAL_NEARLY_FULL)
        if "1" in checkup[2:4]:
            notes.append(Problem.CHECKUP_DUE)
        with suppress(ValueError):              # un orologio che non si legge non è un orologio sbagliato
            now = datetime.fromisoformat(clock).replace(tzinfo=None)
        if now is not None and abs((now - self.at).total_seconds()) > 15 * 60:
            notes.append(Problem.CLOCK)
        return replace(status, serial=serial, firmware=firmware, clock=now, faults=tuple(faults),
                       notes=tuple(notes))

    def _mark(self, counter: str) -> Steps[Mark]:
        state = yield from self._state()
        if state.number("lastZ") is None:
            # La «risposta estesa» aggiunge i contatori: è l'unico modo di sapere il numero
            # stampato senza rileggere il giornale. Si accende una volta e resta accesa.
            yield from self._ask(self._command(">C941/*3/$5/[1", step="setup"), optional=True)
            state = yield from self._state()
        closures = state.number("lastZ")
        if closures is None:
            closures = whole((yield from self._told("7")))
        total = yield from self._total(counter)
        return Mark.taken(counter, total, closures=closures, number=state.number("lastDocF"))

    def _total(self, counter: str) -> Steps[Decimal | None]:
        return _amount((yield from self._told(_TOTALS[counter])))

    def _clear(self) -> Steps[None]:
        idle = (yield from self._state()).number("idleState")
        # 3 e 5 sono documenti non fiscali, 4 è un documento già registrato che aspetta le righe in coda.
        for one in {3: ("=c", "=x"), 4: ("=c",), 5: ("=o",)}.get(idle or 0, ("=K", "=x")):
            yield self._command(one, step="clear", acts=True)

    # ── scrivere ───────────────────────────────────────────────────────

    def _row(self, tender: Tender) -> str:
        """La riga della tabella dei pagamenti: un numero, o il comando farebbe altro."""
        found = self._payment(tender)
        if whole(found) is None:
            raise Stop(Problem.PAYMENT_NOT_MAPPED, tender.method.value)
        return found

    def _payments(self, sale: RegisterSale, *, last_open: bool) -> list[str]:
        """Un comando per pagamento. Senza importo, l'ultimo vale tutto il resto.

        Con i contanti esatti serve: l'arrotondamento ai cinque centesimi lo fa il
        registratore, e l'importo che resta da pagare da qui non si conosce.
        """
        written = []
        for tender in sale.tenders:
            row = self._row(tender)
            label = f"/({self._words(tender.label, 24)})" if tender.label.strip() else ""
            each = tender.vouchers() if tender.method is PosPaymentMethod.MEAL_VOUCHER else [tender.amount]
            written += [f"=T{row}/${in_cents(amount)}{label}" for amount in each]
        if last_open or (sale.tenders[-1].in_cash and not sale.change):
            written[-1] = f"=T{self._row(sale.tenders[-1])}"
        return written

    def _write_sale(self, sale: RegisterSale) -> list[RegisterRequest]:
        commands = [*_READY]
        if sale.lottery_code:
            # Da chi l'ha provato su un apparecchio: mandato dopo gli articoli non compariva.
            commands.append(f'="/?L/$1/({sale.lottery_code})')
        commands += [f'="/({text})' for text in self._texts(sale.header, 25)]
        for line in sale.lines:
            exact = line.pieces()
            quantity, price = exact or (Decimal(1), line.amount)
            count = "" if quantity == 1 else f"/*{quantity.normalize():f}"
            commands.append(f"=R{self._department(line)}/${in_cents(price)}{count}"
                            f"/({self._described(line, with_quantity=exact is None)})")
            if line.discount:
                commands.append(self._discount(line.discount, line.discount_label))
        if sale.discount:
            commands += ["=S", self._discount(sale.discount, sale.discount_label)]
        if sale.customer_tax_id:
            commands.append(f'="/?C/({sale.customer_tax_id})')
        commands += [f'="/&1/({text})' for text in self._texts(sale.footer, 35)[:10]]
        return _in_pieces([*commands, *self._payments(sale, last_open=False)], "sale")

    def _texts(self, texts: Sequence[str], limit: int) -> list[str]:
        return [text for text in (self._words(one, limit) for one in texts) if text]

    def _discount(self, amount: Decimal, label: str) -> str:
        return f"=V-/${in_cents(amount)}/({self._words(label or 'Sconto', fallback='Sconto')})"

    def _reference(self, original: OriginalReceipt) -> str:
        return f"/&{original.date:%d%m%y}/[{original.closure}/]{original.number}"

    def _from_elsewhere(self, original: OriginalReceipt) -> Steps[str]:
        """La matricola dello scontrino, se è di un altro registratore."""
        if not original.serial:
            return ""
        own = self.settings.serial or (yield from self._serial())
        return "" if original.serial == own else original.serial

    def _write_void(self, original: OriginalReceipt,
                    sale: RegisterSale | None) -> Steps[list[RegisterRequest]]:
        if (yield from self._from_elsewhere(original)):
            raise Stop(Problem.REFERENCE_NOT_FOUND)     # si annulla solo dove è stato emesso
        return _in_pieces([*_READY, f"=k{self._reference(original)}"], "void")

    def _write_refund(self, original: OriginalReceipt,
                      returned: RegisterSale) -> Steps[list[RegisterRequest]]:
        other = yield from self._from_elsewhere(original)
        opening = f"=r{self._reference(original)}" + (f"/({other})" if other else "")
        # Il manuale vuole le sole righe di importo, senza descrizione né quantità.
        lines = [f"=R{self._department(line)}/${in_cents(line.net)}" for line in returned.lines]
        lottery = [f'="/?L/$1/({original.lottery_code})'] if other and original.lottery_code else []
        return _in_pieces([*_READY, opening, *lines, *lottery,
                           *self._payments(returned, last_open=True)], "refund")

    # ── ciò che è uscito ───────────────────────────────────────────────

    def _finish(self, reply: Reply) -> Steps[Reply]:
        state = reply if reply.number("idleState") is not None else (yield from self._state())
        if state.number("idleState") == 4:      # registrato: mancano solo le righe in coda
            yield from self._ask(self._command("=c", step="finish", acts=True), optional=True)
            state = yield from self._state()
        if left := state.number("idleState"):
            problem = (Problem.REFERENCE_NOT_FOUND if self.doing is OperationKind.VOID
                       else Problem.PAYMENT_REFUSED)
            return Reply(False, problem, f"idleState {left}", state.root)
        return replace(state, problem=reply.problem, detail=reply.detail)

    def _document(self, reply: Reply, before: Mark) -> Steps[IssuedDocument | None]:
        return (yield from self._numbered(reply.number("lastZ"), reply.number("lastDocF")))

    def _last_document(self, after: Mark) -> Steps[IssuedDocument]:
        return (yield from self._numbered(after.closures if after.number else None, after.number))

    def _numbered(self, closures: int | None, number: int | None) -> Steps[IssuedDocument]:
        """Il numero dai contatori, o dal giornale. Mai per deduzione: un annullo lo userebbe."""
        if closures is not None and number:
            return IssuedDocument(closures + 1, number, self.settings.serial)
        found = yield from self._try(self._from_journal(), None)
        if found is None:
            return IssuedDocument(serial=self.settings.serial)
        return IssuedDocument(int(found[1]), int(found[2]), self.settings.serial)

    def _from_journal(self) -> Steps[re.Match[str] | None]:
        yield from self._ask(self._command("=C3", step="read"))
        reply = yield from self._ask(self._command("=C453/$0", step="read"), optional=True)
        yield from self._ask(self._command("=C1", step="read"))
        text = "\n".join(reply.root.itertext()) if reply.ok and reply.root is not None else ""
        found = list(_JOURNAL_NUMBER.finditer(text))
        # In un reso c'è anche il numero dello scontrino di origine: quello suo è in fondo.
        return found[-1] if found else None

    # ── chiusura, letture, contanti ────────────────────────────────────

    def _write_z(self) -> list[RegisterRequest]:
        # Il manuale vuole il modo e l'esecuzione in due richieste.
        return [self._command("=K", "=C3", step="z_report"),
                _request(_service(["=C10"]), step="z_report", acts=True, timeout=150.0)]

    def _after_z(self) -> Steps[None]:
        if self.doing in (OperationKind.Z_REPORT, OperationKind.X_REPORT, OperationKind.REPRINT):
            yield from self._ask(self._command("=C1", step="finish"), optional=True)

    def _closure(self, reply: Reply | None, before: Mark) -> Steps[ClosureResult]:
        following = self._next_closure(before)
        waiting = yield from self._transmission(following.number or 0)
        return replace(following, serial=self.settings.serial, files_waiting=waiting.files_waiting)

    def _transmission(self, closure: int) -> Steps[ClosureResult]:
        files = re.match(r"[01]\s*(\d+)/", (yield from self._told("i/*5")))
        waiting = int(files[1]) if files else None
        # Dice quante chiusure aspettano, non quali: di questa si è sicuri solo a zero.
        return ClosureResult(closure, serial=self.settings.serial, files_waiting=waiting,
                             received=True if waiting == 0 else None)

    def _write_plain(self, operation: Operation) -> Steps[list[RegisterRequest]]:
        kind = operation.kind
        if kind is OperationKind.X_REPORT:
            return [self._command("=K", "=C2", step=kind.value),
                    self._command("=C10", step=kind.value, acts=True)]
        if kind is OperationKind.REPRINT:
            return [self._command("=K", "=C3", step=kind.value),
                    self._command("=C453/$1", step=kind.value, acts=True)]
        if kind is OperationKind.TEXT:
            printed = [f'="/({self._words(line, 32) or " "})' for line in operation.lines]
            return _in_pieces([*_READY, "=o", *printed, "=o"], kind.value)
        if kind is OperationKind.DRAWER:
            return [self._command("=C86", step=kind.value, acts=True)]
        letter = "e" if kind is OperationKind.CASH_IN else "p"
        assert operation.amount is not None
        return _in_pieces([*_READY, f"={letter}/${in_cents(operation.amount)}"], kind.value)
        yield                                   # pragma: no cover - lo rende un generatore

    # ── la programmazione ──────────────────────────────────────────────

    def _programmed(self) -> Steps[tuple[tuple[RegisterDepartment, ...], tuple[RegisterPayment, ...]]]:
        asked = _request(_service(["<</?C"]), step="programming", timeout=60.0)
        root = (yield from self._ask(asked)).root
        assert root is not None
        rates = {}
        for one in root.iter("VAT"):
            if (value := _amount(_inside(one, "value"))) is not None:
                # «Non dividere per 100»: 22 è il ventidue per cento, ma c'è chi scrive 2200.
                rates[one.get("id", "")] = q2(value * 100 if value < 1 else value)
        return (tuple(found for one in root.iter("Department")
                      if (found := _department(one, rates)) is not None),
                tuple(_payment(one) for one in root.iter("Payment")))


def _trouble(reply: Reply) -> Problem | None:
    """Carta, coperchio e stampante: li dice ogni risposta."""
    if reply.number("coverOpen"):
        return Problem.COVER_OPEN
    if reply.number("paperEnd"):
        return Problem.PAPER_OUT
    return Problem.PRINTER_FAULT if reply.number("printerError") else None


def _parsed(body: str) -> ET.Element | None:
    try:
        return parse_untrusted(body.encode("utf-8"))
    except ET.ParseError:
        return None


def _inside(element: ET.Element, *names: str) -> str:
    return (element.findtext("/".join(names)) or "").strip()


def _department(one: ET.Element, rates: dict[str, Decimal]) -> RegisterDepartment | None:
    index, code = whole(one.get("id")), whole(_inside(one, "vatCode", "value"))
    nature = _NATURES.get(code) if code is not None else None
    rate = Decimal(0) if nature else rates.get(str(code))
    if index is None or rate is None:
        return None
    return RegisterDepartment(index, _inside(one, "txt"), rate, nature,
                              cents(_inside(one, "halo", "value")) or None,
                              _inside(one, "single", "enabled") == "1")


def _payment(one: ET.Element) -> RegisterPayment:
    return RegisterPayment(one.get("id", ""), _inside(one, "txt"),
                           cash=_inside(one, "cash", "enabled") == "1",
                           collected=_inside(one, "credit", "enabled") != "1")

"""Il servizio ``service.cgi`` di una stampante RCH, per il registratore simulato.

I comandi si eseguono uno alla volta e il primo che non va ferma gli altri: ciò che era
già stato battuto resta aperto, come sull'apparecchio. Le letture ``<</?`` vanno mandate
da sole.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from xml.sax.saxutils import escape

from .._xml import parse_untrusted
from ._simulated_till import Refusal, Till

__all__ = ["PATH", "SETUP", "answer", "busy"]

PATH = "/service.cgi"
SETUP = ("72MU1000001", {"1": "22", "2": "10", "3": "4", "4": "5", "5": "N4", "6": "N1", "7": "N2",
                         "8": "N3", "9": "N5", "10": "N6"})

#: Quanto accetta in una richiesta.
_LIMIT = 6142
#: Ciò che fa anche senza carta.
_WITHOUT_PAPER = frozenset({"=K", "=C1", "=C2", "=C3", "=C86"})
_CODES = {"syntax": 101, "sequence": 20, "no_document": 20, "document_open": 21, "payment_short": 20,
          "amount": 24, "department": 1, "change": 45, "tax_id": 7, "lottery": 1, "not_found": 16,
          "already_voided": 16, "already_refunded": 16, "not_a_sale": 16, "too_much": 39,
          "closure_needed": 93, "not_in_service": 75, "cash": 21, "mode": 21, "total_word": 5}
#: Le forme di pagamento di fabbrica: nome e se finisce nel cassetto.
_PAYMENTS = {1: ("CONTANTE", True), 2: ("NON RISCOSSO", False), 3: ("ASSEGNI", True),
             4: ("ELETTRONICO", False), 5: ("TICKET", False), 6: ("NON RISCOSSO SERVIZI", False),
             7: ("SEGUE FATTURA", False), 8: ("SSN", False), 9: ("SCONTO A PAGARE", False),
             10: ("BUONO MULTIUSO", False)}
_CODE_OF_VAT = {"22": 1, "10": 2, "4": 3, "5": 4, "N4": 0, "N1": 8, "N2": 9, "N3": 10, "N5": 11, "N6": 12}


def answer(till: Till, body: str, *, stop_halfway: bool = False) -> str:
    """La risposta a una richiesta. ``stop_halfway``: finisce la carta a metà dei comandi."""
    commands = _commands(body)
    if commands is None:
        return _reply(till, 101, 0)
    if any(one.startswith("<<") for one in commands):
        return _reply(till, 0, 1, _reading(till, commands[0])) if len(commands) == 1 else _reply(till, 101, 0)
    for position, one in enumerate(commands):
        if stop_halfway and position >= (len(commands) + 1) // 2:
            till.paper = "out"
        if (till.cover_open or till.paper == "out") and one not in _WITHOUT_PAPER:
            return _reply(till, 0, position)            # nessun errore: lo dicono carta e coperchio
        try:
            more = _execute(till, one)
        except Refusal as refusal:
            return _reply(till, _CODES.get(refusal.reason, 21), position + 1)
        if more:                                        # il testo del giornale, da solo
            return _reply(till, 0, 0, more)
    return _reply(till, 0, len(commands))


def busy(till: Till) -> str:
    """Sta facendo altro: non ha eseguito niente."""
    return _reply(till, 0, 0).replace("<busy>0<", "<busy>1<")


def _commands(body: str) -> list[str] | None:
    if len(body.encode("utf-8")) > _LIMIT:
        return None
    try:
        root = parse_untrusted(body.encode("utf-8"))
    except ET.ParseError:
        return None
    if root.tag != "Service" or not len(root) or any(one.tag != "cmd" or len(one) for one in root):
        return None
    return [one.text or "" for one in root]


def _idle(till: Till) -> int:
    if till.open is None:
        return 5 if till.memo.get("sheet") is not None else 0
    return 2 if till.open.payments else 1


def _state(till: Till) -> str:
    return (f"<ECRStatus><mode>{till.memo.get('mode', 'REG')}</mode>"
            f"<idleState>{_idle(till)}</idleState></ECRStatus>")


def _reply(till: Till, error: int, last: int, more: str = "") -> str:
    extended = ""
    if till.memo.get("extended"):
        extended = f"{_state(till)}<lastZ>{till.closures}</lastZ><lastDocF>{till.number}</lastDocF>"
    return ('<?xml version="1.0" encoding="UTF-8"?><Service><Request>'
            f"<errorCode>{error}</errorCode><printerError>0</printerError>"
            f"<paperEnd>{int(till.paper == 'out')}</paperEnd><coverOpen>{int(till.cover_open)}</coverOpen>"
            f"<lastCmd>{last}</lastCmd>{extended}<busy>0</busy></Request>{more}</Service>")


# ── le letture ─────────────────────────────────────────────────────────


def _reading(till: Till, command: str) -> str:
    asked = command.removeprefix("<</?")
    if asked == "s":
        return _state(till)
    if asked == "C":
        return _programming(till)
    values = {
        "m": till.serial, "f": "4.0.0", "d": till.now.isoformat(timespec="seconds"), "1": till.takings,
        "r": till.refunds, "k": till.voids, "v": till.cancelled, "7": till.closures, "p": till.number,
        "i": "i000000", "i/*2": "i000000", "i/*4": "i000000",
        "i/*3": f"i111{int(not till.in_service)}00", "i/*5": _inactivity(till),
    }
    if asked not in values:
        return ""
    return f"<Enq><name>{asked[0]}</name><value>{escape(str(values[asked]))}</value></Enq>"


def _inactivity(till: Till) -> str:
    waiting = f" {till.now:%d/%m/%Y %H:%M:%S}" if till.files_waiting else ""
    return f"i{int(till.closure_needed)} {till.files_waiting}/11{waiting}"


def _programming(till: Till) -> str:
    departments = "".join(
        f'<Department id="{index}"><txt>REPARTO {index}</txt><halo><value>0</value></halo>'
        f"<single><enabled>0</enabled></single><vatCode><value>{_CODE_OF_VAT.get(vat, 0)}</value>"
        "</vatCode></Department>" for index, vat in till.departments.items())
    payments = "".join(
        f'<Payment id="{index}"><txt>{name}</txt><cash><enabled>{int(cash)}</enabled></cash>'
        f"<credit><enabled>{int(index in (2, 6, 7, 8))}</enabled></credit></Payment>"
        for index, (name, cash) in _PAYMENTS.items())
    rates = "".join(f'<VAT id="{code}"><value>{vat}</value></VAT>'
                    for vat, code in _CODE_OF_VAT.items() if vat.isdigit())
    return f"<Prg>{departments}{payments}{rates}</Prg>"


# ── i comandi ──────────────────────────────────────────────────────────


def _execute(till: Till, command: str) -> str:
    """Esegue un comando. Torna il testo da aggiungere alla risposta, quasi sempre vuoto."""
    for form, handler in _FORMS:
        if (found := re.fullmatch(form, command)) is not None:
            return handler(till, found) or ""
    raise Refusal("syntax")


def _in(till: Till, mode: str) -> None:
    if till.memo.get("mode", "REG") != mode:
        raise Refusal("mode")


def _key(till: Till, found: re.Match[str]) -> None:
    if till.open is not None or till.memo.get("sheet") is not None:
        raise Refusal("mode")                   # il modo si cambia solo a documento chiuso
    till.memo["mode"] = {"1": "REG", "2": "X", "3": "Z"}[found[1]]


def _run(till: Till, found: re.Match[str]) -> None:
    mode = till.memo.get("mode", "REG")
    if mode == "REG":
        raise Refusal("mode")
    if mode == "Z":
        till.close_day()
    else:
        till.read_day()


def _options(text: str) -> tuple[int | None, float, str]:
    """``/$centesimi``, ``/*quantità`` e ``/(testo)``, in qualunque ordine."""
    cents = re.search(r"/\$(\d+)", text)
    quantity = re.search(r"/\*(\d+(?:\.\d{1,3})?)", text)
    words = re.search(r"/\(([^()/]*)\)", text)
    if words and re.search("totale", words[1], re.IGNORECASE):
        raise Refusal("total_word")
    return (int(cents[1]) if cents else None, float(quantity[1]) if quantity else 1.0,
            words[1] if words else "")


def _sale(till: Till, found: re.Match[str]) -> None:
    _in(till, "REG")
    cents, quantity, words = _options(found[2])
    if cents is None:
        raise Refusal("amount")
    if till.open is None:
        till.begin()
        till.identify(lottery=till.memo.pop("lottery", ""), tax_id=till.memo.pop("tax_id", ""))
        for text in till.memo.pop("header", ()):
            till.note(text)
    text = words or f"REPARTO {found[1]}"
    till.sell(text if quantity == 1 else f"{quantity:g} x {cents / 100:.2f} {text}",
              round(cents * quantity), int(found[1]))
    till.memo["subtotal"] = False


def _discount(till: Till, found: re.Match[str]) -> None:
    cents, _, words = _options(found[1])
    if cents is None:
        raise Refusal("amount")
    if till.memo.pop("subtotal", False):
        till.discount_total(words or "SCONTO", cents)
    else:
        till.discount(words or "SCONTO", cents)


def _subtotal(till: Till, found: re.Match[str]) -> None:
    if till.open is None:
        raise Refusal("sequence")
    till.memo["subtotal"] = True


def _payment(till: Till, found: re.Match[str]) -> None:
    form = _PAYMENTS.get(int(found[1]))
    if form is None:
        raise Refusal("amount")
    if till.open is None:                       # senza vendita farebbe altro: qui è un errore
        raise Refusal("sequence")
    cents, _, words = _options(found[2])
    till.pay(words or form[0], cents, cash=form[1])
    if till.covered:
        till.close()                            # il pagamento che copre il totale chiude da sé


def _customer(till: Till, found: re.Match[str]) -> None:
    if till.open is None:
        till.memo["tax_id"] = found[1]
    else:
        till.identify(tax_id=found[1], lottery=till.open.lottery)


def _lottery(till: Till, found: re.Match[str]) -> None:
    if till.open is None:
        till.memo["lottery"] = found[1]
    else:
        till.identify(lottery=found[1], tax_id=till.open.tax_id)


def _line(till: Till, found: re.Match[str]) -> None:
    sheet = till.memo.get("sheet")
    if sheet is not None:
        sheet.append(found[1])
    elif till.open is not None:
        till.note(found[1])
    else:
        till.memo.setdefault("header", []).append(found[1])


def _reference(till: Till, found: re.Match[str]) -> tuple[int, int, str, str]:
    day, closure, number = found[1], int(found[2] or till.closures + 1), int(found[3])
    serial = found[4] if found.re.groups >= 4 and found[4] else till.serial
    return closure, number, f"20{day[4:]}-{day[2:4]}-{day[:2]}", serial


def _void(till: Till, found: re.Match[str]) -> None:
    _in(till, "REG")
    reference = _reference(till, found)
    if reason := till.refuses("void", reference):
        raise Refusal(reason)
    till.void_whole(reference)


def _refund(till: Till, found: re.Match[str]) -> None:
    _in(till, "REG")
    reference = _reference(till, found)
    if reference[3] == till.serial and (reason := till.refuses("refund", reference)):
        raise Refusal(reason)
    till.begin("refund", reference)


def _sheet(till: Till, found: re.Match[str]) -> None:
    """``=o`` apre e chiude un documento gestionale."""
    sheet = till.memo.pop("sheet", None)
    if sheet is None:
        if till.open is not None:
            raise Refusal("document_open")
        till.memo["sheet"] = []
    else:
        till.write(sheet)


def _cancel(till: Till, found: re.Match[str]) -> None:
    till.cancel()
    for key in ("sheet", "header", "lottery", "tax_id", "subtotal"):
        till.memo.pop(key, None)
    till.memo["mode"] = "REG"


def _cash(till: Till, found: re.Match[str]) -> None:
    _in(till, "REG")
    till.move_cash(int(found[2]) if found[1] == "e" else -int(found[2]))


def _copy(till: Till, found: re.Match[str]) -> str | None:
    """L'ultimo documento: ``$0`` ne manda il testo, ``$1`` lo ristampa."""
    _in(till, "Z")
    printed = till.printed
    till.copy_last()
    if found[1] == "1":
        return None
    text, till.printed = "\n".join(till.printed[1:]), printed
    return f"<EJ>\n{escape(text)}\n</EJ>"


def _extended(till: Till, found: re.Match[str]) -> None:
    till.memo["extended"] = found[1] == "1"


def _nothing(till: Till, found: re.Match[str]) -> None:
    """Un tasto che non cambia niente: togliere un messaggio, il cassetto, avanzare la carta."""


_CENTS, _QUANTITY, _TEXT = r"/\$\d+", r"/\*\d+(?:\.\d{1,3})?", r"/\([^()/]{0,36}\)"
#: ``/&ggmmaa``, ``/[chiusura`` che per un documento di oggi può mancare, ``/]numero``.
_REFERENCE = r"/&(\d{6})(?:/\[(\d{1,4}))?/\](\d{1,4})"
_FORMS: list[tuple[str, Callable[[Till, re.Match[str]], str | None]]] = [
    ("=K|=C86|=f|=c", _nothing), ("=C([123])", _key), ("=C10", _run),
    (rf"=R(\d{{1,2}})((?:{_CENTS}|{_QUANTITY}|{_TEXT})*)", _sale),
    (rf"=V-((?:{_CENTS}|{_TEXT})+)", _discount), ("=S", _subtotal),
    (rf"=T(\d{{1,2}})((?:{_CENTS}|{_TEXT})*)", _payment),
    (r'="/\?C/\(([0-9A-Z]{11}|[0-9A-Z]{16})\)', _customer),
    (r'="/\?L/\$1/\(([0-9A-Z]{8})\)', _lottery),
    (r'="(?:/&1)?/\(([^()/]{0,48})\)', _line),
    ("=k" + _REFERENCE, _void), ("=r" + _REFERENCE + r"(?:/\(([0-9A-Z]{11})\))?", _refund),
    ("=o", _sheet), ("=x", _cancel), (r"=([ep])/\$(\d+)", _cash), (r"=C453/\$([01])", _copy),
    (r">C941/\*3/\$5/\[([01])", _extended),
]

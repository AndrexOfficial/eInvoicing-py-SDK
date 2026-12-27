"""Gli identificativi del simulatore: riconoscibili, ripetibili, leggibili altrove.

**Riconoscibili.** Un documento di prova non si deve confondere con uno vero.
Ogni identificativo porta un segno dichiarato, e :func:`is_simulated_id` lo
riconosce:

==============================  ==============================================
testo (hub, Peppol, token)      comincia con ``SIM-``
nome di file dato da Aruba      ``…_SIM….xml.p7m``
numero (SdI, Fatture in Cloud)  12 o 15 cifre, la prima è 9
numero (server locale)          10 cifre, da 2100000000: sta in 32 bit
riferimento e numero KSeF       ``FA15E`` («false», in cifre esadecimali)
CSV dell'AEAT                   comincia con ``A-SIM``
numero dato dalle altre reti    ``mock-…`` o ``MOCK…`` (Peppol, Chorus Pro…)
==============================  ==============================================

Una sola eccezione: il numero di e-Factura (Romania) sono dieci cifre, che
possono essere anche un numero vero. Non arriva mai da solo: sta dentro un
documento che ha già il suo identificativo simulato.

**Ripetibili.** Nascono da un seme e da un contatore (:class:`IdSource`): la
stessa prova dà gli stessi identificativi. Il filo condiviso dal processo usa un
seme a caso, perché un prodotto li conserva e non ne vuole due uguali.

**Leggibili altrove.** Dove la forma lo permette l'identificativo contiene ciò
che serve a ricalcolare lo stato (:func:`pack_state`): un altro processo, o lo
stesso dopo un riavvio, risponde senza aver visto l'invio.
"""
from __future__ import annotations

import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta

from ..mock.token import SCENARIO_ORDER, WORKFLOW_ORDER, MockToken, base36, is_mock_id

__all__ = [
    "TEXT_MARK", "HEX_MARK", "CSV_MARK", "IdSource", "is_simulated_id", "without_names", "token_expiry",
    "pack_state", "unpack_state", "pack_number", "unpack_number", "pack_fields", "unpack_fields",
]

TEXT_MARK = "SIM-"
HEX_MARK = "FA15E"
CSV_MARK = "A-SIM"

_SIMULATED = re.compile(
    rf"^(?:{TEXT_MARK}.+|{CSV_MARK}.+|.+_SIM[0-9A-Z]+\.xml(?:\.p7m)?|9\d{{11}}|9\d{{14}}|21[0-4]\d{{7}}"
    rf"|\d{{8}}-[A-Z]{{2}}-{HEX_MARK}[0-9A-F]{{5}}-[0-9A-F]{{10}}-[0-9A-F]{{2}}"
    rf"|\d{{10}}-\d{{8}}-(?:{HEX_MARK}[0-9A-F]{{7}}|MOCK[0-9A-F]{{8}})-[0-9A-F]{{2}}"
    r"|mock-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|MOCK-\d{10}|MOCK[0-9A-Z]{26})$")


def is_simulated_id(value: object) -> bool:
    """Se un identificativo viene dal simulatore (o dall'ambiente di mock).

    ``sessione/fattura`` di KSeF si riconosce dalle due parti, ``pending/numero`` di Fatture in
    Cloud dal numero.
    """
    text = str(value or "")
    if not text:
        return False
    if is_mock_id(text) or _SIMULATED.match(text):
        return True
    return "/" in text and all(_SIMULATED.match(part) for part in text.removeprefix("pending/").split("/"))


#: Un identificativo con dentro lo stato: le parti 7, 8 e 10 sono il venditore, il
#: destinatario e il nome del file (:meth:`~einvoice.mock.token.MockToken.encode`).
_STATE = re.compile(r"(mk1(?:~[^~]*){5})~[^~]*~[^~]*~([^~]*)~[^~]*~[0-9a-f]{4}")


def without_names(identifier: str) -> str:
    """Lo stesso identificativo senza ciò che dice di chi vende e di chi compra.

    Si riconosce ancora, ma lo stato non si può più chiedere con questo.
    """
    return _STATE.sub(r"\1~~~\2~~", identifier)


class IdSource:
    """Una sequenza di identificativi: a parità di seme è sempre la stessa."""

    def __init__(self, seed: str = "einvoice") -> None:
        self.seed = seed
        self._drawn = 0

    @classmethod
    def random(cls) -> IdSource:
        return cls(secrets.token_hex(16))

    def draw(self) -> int:
        """Il prossimo numero, di 256 bit."""
        self._drawn += 1
        return int.from_bytes(hashlib.sha256(f"{self.seed}:{self._drawn}".encode()).digest(), "big")

    def text(self) -> str:
        """``SIM-3K9V…``: un token, una chiave, un identificativo senza forma."""
        return TEXT_MARK + base36(self.draw() % 36 ** 20).upper().zfill(20)

    def digits(self) -> str:
        """Un numero di 12 cifre che comincia per 9, come quelli del mock."""
        return "9" + str(self.draw() % 10 ** 11).zfill(11)

    def small_number(self) -> str:
        """Un numero che comincia per 21 e sta in un intero a 32 bit."""
        return str(2_100_000_000 + self.draw() % 47_000_000)

    def hexadecimal(self, length: int) -> str:
        return f"{self.draw() % 16 ** length:0{length}X}"

    def token(self, kind: str, expires_at: datetime) -> str:
        """Un token d'accesso che porta con sé la scadenza (:func:`token_expiry`)."""
        return f"{TEXT_MARK}{kind}-{self.text()[len(TEXT_MARK):]}-{base36(int(expires_at.timestamp()))}"

    def csv(self) -> str:
        """Il «código seguro de verificación» di una risposta dell'AEAT."""
        return CSV_MARK + base36(self.draw() % 36 ** 11).upper().zfill(11)


_TOKEN = re.compile(rf"{TEXT_MARK}(?P<kind>[0-9A-Za-z]+)-[0-9A-Z]{{20}}-(?P<until>[0-9a-z]{{1,8}})")


def token_expiry(value: str, kind: str = "") -> datetime | None:
    """La scadenza di un token emesso dal simulatore; ``None`` se non è uno dei
    suoi, o se non è del tipo ``kind``."""
    found = _TOKEN.fullmatch(value)
    if found is None or kind not in ("", found["kind"]):
        return None
    return datetime.fromtimestamp(int(found["until"], 36), UTC)


# ── lo stato dentro un numero ──────────────────────────────────────────────

#: I tempi nominali della rete, scritti come distanza fra i passi.
_NOMINAL_STEP = 0xFFFF
#: (nome, bit) dallo stato all'intero: 129 bit.
_LAYOUT = (("workflow", 4), ("scenario", 4), ("step", 16), ("started", 32),
           ("seed", 48), ("code", 17), ("check", 8))


def pack_fields(values: dict[str, int], layout: tuple[tuple[str, int], ...]) -> int:
    """Più numeri piccoli in uno grande, nell'ordine dato."""
    number = 0
    for name, bits in layout:
        value = values[name]
        if not 0 <= value < 1 << bits:
            raise ValueError(f"{name}={value} non sta in {bits} bit")
        number = number << bits | value
    return number


def unpack_fields(number: int, layout: tuple[tuple[str, int], ...]) -> dict[str, int]:
    values: dict[str, int] = {}
    for name, bits in reversed(layout):
        values[name] = number & (1 << bits) - 1
        number >>= bits
    if number:
        raise ValueError("numero troppo grande")
    return values


def _check(values: dict[str, int]) -> int:
    text = ":".join(str(values[name]) for name, _bits in _LAYOUT if name != "check")
    return hashlib.sha256(text.encode()).digest()[0]


def pack_state(token: MockToken) -> int:
    """Lo stato di un documento in un intero di 129 bit.

    Porta un solo codice d'errore, e solo se è un numero (quelli di SdI): il
    nome del file e il destinatario non ci stanno.
    """
    seconds = _NOMINAL_STEP if token.step is None else min(
        int(token.step.total_seconds()), _NOMINAL_STEP - 1)
    code = next((int(c) for c in token.codes if c.isdigit() and int(c) < 1 << 17), 0)
    values = {
        "workflow": WORKFLOW_ORDER.index(token.workflow),
        "scenario": SCENARIO_ORDER.index(token.scenario), "step": seconds,
        "started": int(token.submitted_at.timestamp()), "seed": int(token.seed, 36), "code": code}
    return pack_fields({**values, "check": _check(values)}, _LAYOUT)


def unpack_state(number: int) -> MockToken | None:
    """Lo stato dietro un intero; ``None`` se non è uno dei nostri."""
    try:
        values = unpack_fields(number, _LAYOUT)
    except ValueError:
        return None
    if (values["check"] != _check(values) or values["workflow"] >= len(WORKFLOW_ORDER)
            or values["scenario"] >= len(SCENARIO_ORDER)):
        return None
    step = None if values["step"] == _NOMINAL_STEP else timedelta(seconds=values["step"])
    return MockToken(
        workflow=WORKFLOW_ORDER[values["workflow"]], scenario=SCENARIO_ORDER[values["scenario"]],
        submitted_at=datetime.fromtimestamp(values["started"], UTC), step=step,
        seed=base36(values["seed"]), codes=(f"{values['code']:05d}",) if values["code"] else ())


# ── lo stato dentro 15 cifre ───────────────────────────────────────────────

#: Più di 2⁵³ non si può: un numero JSON più grande perde le ultime cifre in
#: molti linguaggi. Restano 46 bit, che bastano per SdI e poco altro.
_NUMBER_BASE = 9 * 10 ** 14
#: I passi rappresentabili; il primo è quello nominale della rete.
_STEPS = (None, 1, 2, 3, 5, 10, 15, 20, 30, 45, 60, 120, 300, 600, 1800, 3600)
_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
#: Tutto subito: l'istante non serve, e resta più posto per non ripetersi.
_AT_ONCE = (("paced", 1), ("public", 1), ("scenario", 4), ("seed", 40))
_PACED = (("paced", 1), ("public", 1), ("scenario", 4), ("step", 4), ("minute", 22), ("seed", 14))


def pack_number(token: MockToken) -> int:
    """Lo stato di una fattura SdI in 15 cifre che cominciano per 9.

    L'istante si arrotonda al minuto e il passo al più vicino fra quelli
    previsti; il codice di uno scarto non ci sta.
    """
    values = {"public": int(token.workflow == "sdi.pa"),
              "scenario": SCENARIO_ORDER.index(token.scenario)}
    seed = int(token.seed, 36)
    if token.step == timedelta(0):
        packed = pack_fields({**values, "paced": 0, "seed": seed % (1 << 40)}, _AT_ONCE)
    else:
        seconds = token.step.total_seconds() if token.step else 0
        step = 0 if token.step is None else min(
            range(1, len(_STEPS)), key=lambda i: abs((_STEPS[i] or 0) - seconds))
        minute = max(0, int((token.submitted_at - _EPOCH).total_seconds() // 60)) % (1 << 22)
        packed = pack_fields({**values, "paced": 1, "step": step, "minute": minute,
                              "seed": seed % (1 << 14)}, _PACED)
    return _NUMBER_BASE + packed


def unpack_number(number: int, now: datetime) -> MockToken | None:
    """Lo stato dietro 15 cifre; ``None`` se il numero non è uno dei nostri."""
    packed = number - _NUMBER_BASE
    if not 0 <= packed < 1 << 46:
        return None
    paced = packed >> 45
    values = unpack_fields(packed, _PACED if paced else _AT_ONCE)
    if values["scenario"] >= len(SCENARIO_ORDER):
        return None
    seconds = _STEPS[values["step"]] if paced else 0
    return MockToken(
        workflow="sdi.pa" if values["public"] else "sdi.b2b",
        scenario=SCENARIO_ORDER[values["scenario"]], seed=base36(values["seed"]),
        submitted_at=_EPOCH + timedelta(minutes=values["minute"]) if paced else now,
        step=None if seconds is None else timedelta(seconds=seconds))

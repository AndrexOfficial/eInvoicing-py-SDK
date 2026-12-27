"""L'identificativo di mock: lo stato di un documento scritto in una riga.

Contiene il percorso, lo scenario e l'istante di partenza: con quelli e con
l'ora si ricalcola lo stato in qualunque processo, senza una memoria comune.
:class:`MockToken` lo scrive e lo rilegge; il simulatore dei fornitori
(:mod:`einvoice.simulator`) usa gli stessi campi per gli identificativi che
devono avere un'altra forma.
"""
from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ..errors import ProviderConfigError
from .workflows import SCENARIOS, WORKFLOWS

__all__ = ["MockToken", "TOKEN_PREFIX", "TOKEN_MAX", "WORKFLOW_ORDER", "SCENARIO_ORDER",
           "base36", "is_mock_id", "network_id"]

#: Il prefisso degli identificativi che l'ambiente di mock restituisce.
TOKEN_PREFIX = "mk1"
#: La lunghezza massima dell'identificativo: sta in una colonna da 120.
TOKEN_MAX = 120
_SEP = "~"
#: L'ordine è parte del formato dell'identificativo: si aggiunge in coda, non
#: si riordina e non si toglie.
WORKFLOW_ORDER = ("sdi.b2b", "sdi.pa", "peppol", "ksef", "chorus", "fr.pdp", "face",
                  "efactura", "mydata", "rtir")
SCENARIO_ORDER = tuple(SCENARIOS)
_NOMINAL = "n"
_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"


def base36(number: int) -> str:
    if number == 0:
        return "0"
    out = ""
    while number:
        number, digit = divmod(number, 36)
        out = _DIGITS[digit] + out
    return out


def network_id(workflow: str, seed: str, when: datetime, extra: str) -> str:
    """L'identificativo che la rete assegnerebbe, in una forma che la ricorda
    e che si riconosce come simulata."""
    number = int(seed, 36)
    if workflow.startswith("sdi"):
        return "9" + str(number % 10 ** 11).zfill(11)
    if workflow == "ksef":
        tail = f"{number:012X}"[-10:]
        return f"{(extra or '0000000000')[:10]}-{when:%Y%m%d}-MOCK{tail[:8]}-{tail[8:]}"
    if workflow == "efactura":
        return "9" + str(number % 10 ** 9).zfill(9)
    if workflow == "mydata":
        return "9" + str(number % 10 ** 14).zfill(14)
    if workflow == "rtir":
        return ("MOCK" + seed.upper()).ljust(30, "0")[:30]
    if workflow == "peppol":
        return f"mock-{uuid.uuid5(uuid.NAMESPACE_URL, seed)}"
    return f"MOCK-{number % 10 ** 10:010d}"


def is_mock_id(value: str | None) -> bool:
    """Se un identificativo è stato emesso da un ambiente di mock."""
    return bool(value) and str(value).startswith(TOKEN_PREFIX + _SEP)


@dataclass(frozen=True)
class MockToken:
    """Ciò che un identificativo di mock porta con sé."""

    #: La chiave in :data:`~einvoice.mock.workflows.WORKFLOWS`.
    workflow: str
    scenario: str
    submitted_at: datetime
    #: La distanza fra un passo e l'altro; ``None`` = i tempi nominali.
    step: timedelta | None
    #: Da dove nasce l'identificativo della rete, in base 36.
    seed: str
    extra: str = ""
    recipient: str = ""
    #: I codici d'errore dello scarto.
    codes: tuple[str, ...] = ()
    filename: str = ""

    def encode(self, limit: int = TOKEN_MAX) -> str:
        """L'identificativo, lungo al massimo ``limit``. Ciò che non ci sta si
        accorcia, prima quello che serve di meno."""
        step = _NOMINAL if self.step is None else base36(int(self.step.total_seconds()))
        filename = self.filename if re.fullmatch(r"[A-Za-z0-9._\-]{1,60}", self.filename) else ""
        recipient = self.recipient if re.fullmatch(r"[A-Za-z0-9:.\-]{0,20}", self.recipient) else ""
        codes = list(self.codes)
        while True:
            body = _SEP.join((
                TOKEN_PREFIX, str(WORKFLOW_ORDER.index(self.workflow)),
                str(SCENARIO_ORDER.index(self.scenario)),
                base36(int(self.submitted_at.timestamp())), step, self.seed, self.extra,
                recipient, ".".join(codes), filename))
            token = body + _SEP + hashlib.sha1(body.encode("ascii")).hexdigest()[:4]
            if len(token) <= limit or not (codes or filename or recipient):
                return token
            if len(codes) > 1:
                codes.pop()
            elif filename:
                filename = ""
            else:
                codes.clear()
                recipient = ""

    @classmethod
    def decode(cls, value: str) -> MockToken:
        """:raises ProviderConfigError: l'identificativo non è di un ambiente
        di mock, o è stato alterato."""
        parts = (value or "").split(_SEP)
        if len(parts) != 11 or parts[0] != TOKEN_PREFIX:
            raise ProviderConfigError(
                f"{value!r} non è un identificativo dell'ambiente di mock.")
        body, checksum = _SEP.join(parts[:-1]), parts[-1]
        if hashlib.sha1(body.encode("utf-8", "replace")).hexdigest()[:4] != checksum:
            raise ProviderConfigError(
                f"Identificativo di mock alterato o troncato: {value!r}.")
        _prefix, workflow, scenario, started, step, seed, extra, recipient, codes, filename, _ = parts
        try:
            key = WORKFLOW_ORDER[int(workflow)]
            return cls(
                workflow=WORKFLOWS[key].key, scenario=SCENARIO_ORDER[int(scenario)],
                submitted_at=datetime.fromtimestamp(int(started, 36), UTC),
                step=None if step == _NOMINAL else timedelta(seconds=int(step, 36)),
                seed=seed, extra=extra, recipient=recipient,
                codes=tuple(code for code in codes.split(".") if code), filename=filename)
        except (ValueError, IndexError) as exc:
            raise ProviderConfigError(
                f"Identificativo di mock non leggibile: {value!r}.") from exc

"""I pezzi con cui l'ambiente di mock racconta ciò che è successo."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ..lifecycle import Notification

__all__ = ["Finding", "MockArtifact", "MockEvent"]


@dataclass(frozen=True)
class Finding:
    """Una regola che il documento non rispetta.

    ``code`` è il codice che la rete vera userebbe quando ne ha uno pubblico
    (``00404`` per SdI, ``BR-CO-15`` per EN 16931, ``PEPPOL-EN16931-R010`` per
    Peppol, ``BR-DE-15`` per XRechnung). Dove la regola è vera ma il suo codice
    ufficiale non è fra quelli che questo pacchetto può citare con certezza, il
    codice è nostro e comincia con ``MOCK-``: meglio un codice dichiaratamente
    nostro che uno ufficiale inventato.
    """

    code: str
    message: str
    #: ``sdi`` | ``en16931`` | ``peppol`` | ``xrechnung`` | ``nlcius`` |
    #: ``cius-ro`` | ``national`` | ``mock``.
    rule_set: str = "sdi"
    #: ``error`` fa scartare il documento; ``warning`` lo lascia passare e resta
    #: scritto nell'esito, perché la rete vera lì si fermerebbe o protesterebbe.
    severity: str = "error"
    #: Dove, nel documento (un percorso leggibile, non un XPath).
    location: str | None = None
    #: Cosa fare.
    hint: str = ""

    @property
    def blocking(self) -> bool:
        return self.severity == "error"

    def to_dict(self) -> dict:
        data = {"code": self.code, "message": self.message, "rule_set": self.rule_set,
                "severity": self.severity}
        if self.location:
            data["location"] = self.location
        if self.hint:
            data["hint"] = self.hint
        return data

    def __str__(self) -> str:
        where = f" ({self.location})" if self.location else ""
        return f"[{self.code}] {self.message}{where}"


@dataclass(frozen=True)
class MockArtifact:
    """Un file che la rete simulata restituisce: una ricevuta, una risposta.

    Per SdI sono le ricevute XML nella forma degli schemi ufficiali, così il
    codice che le legge in produzione si prova su file della stessa forma. Per
    le altre reti è un riepilogo JSON dichiaratamente nostro: questo pacchetto
    non ne riproduce il formato di filo, e non finge di farlo.
    """

    name: str
    kind: str
    mime: str
    content: bytes

    def text(self) -> str:
        return self.content.decode("utf-8")


@dataclass(frozen=True)
class MockEvent:
    """Un passo del percorso di un documento nella rete simulata."""

    #: La sigla del passo nella rete (``RC``, ``NS``, ``MLR``, ``UPO``…).
    key: str
    at: datetime
    #: Lo stato normalizzato del trasporto (``einvoice.transport.STATUS_*``).
    status: str
    #: Lo stato come lo chiama la rete («Ricevuta di consegna», «ok», «DONE»).
    native_status: str
    message: str
    #: La notifica da applicare al ciclo di vita; ``None`` per i passi che non
    #: lo muovono (la presa in carico, un'elaborazione in corso).
    notification: Notification | None = None
    artifact: MockArtifact | None = None
    #: Dopo questo passo la rete non dirà altro.
    final: bool = False

    def to_dict(self) -> dict:
        data: dict = {
            "key": self.key,
            "at": self.at.isoformat(),
            "status": self.status,
            "native_status": self.native_status,
            "message": self.message,
            "final": self.final,
        }
        if self.notification is not None:
            data["notification"] = self.notification.type.value
            data["positive"] = self.notification.positive
        if self.artifact is not None:
            data["artifact"] = self.artifact.name
        return data

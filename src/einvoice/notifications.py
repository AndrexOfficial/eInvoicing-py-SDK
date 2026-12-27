"""Le ricevute SdI: leggere la risposta, non solo mandare la domanda.

Il pacchetto sapeva costruire la fattura, firmarla, trasmetterla e modellarne il
ciclo di vita — e non sapeva leggere l'unica cosa che torna indietro. Le
ricevute arrivano come file XML (dal provider, dalla PEC, o scaricate dal
portale) e ogni integrazione se le riparsava per conto suo, che è la
duplicazione che questo pacchetto esiste per togliere.

    from einvoice.notifications import parse_sdi_receipt

    notifica = parse_sdi_receipt(open("IT01234567890_00001_NS_001.xml").read())
    notifica.type          # NotificationType.REJECTED
    notifica.errors        # [SdiError(code="00404", description="Fattura duplicata")]
    lifecycle.apply(notifica)

**Perché conta più di quanto sembri.** Su una notifica di scarto (NS) il codice
d'errore è il dato più utile dell'intero flusso: dice *perché* la fattura è
stata rifiutata, e senza si ricomincia a tentativi. Il resto — identificativo
SdI, nome file, data — serve a riconciliare, ma è il codice che fa ripartire il
lavoro.

**Sul formato.** I nomi degli elementi sono quelli delle specifiche SdI; il
*namespace* no, perché non è affidabile: alcuni intermediari lo riscrivono,
altri lo tolgono del tutto, e un parser che lo pretendesse fallirebbe su file
perfettamente validi. Qui si guarda il nome locale della radice, come già fa il
lettore FatturaPA per lo stesso motivo.

I campi opzionali restano opzionali. Una ricevuta a cui manca un elemento non è
un errore: è una ricevuta di un tipo che quell'elemento non lo porta, oppure di
un intermediario che lo omette. Sollevare qui bloccherebbe la riconciliazione
per un dato che spesso non serve.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from xml.etree import ElementTree as ET

from ._clock import italian_time
from ._xml import parse_untrusted as parse_untrusted
from ._xml import read_root, reader
from .enums import NotificationType
from .errors import ValidationError
from .lifecycle import Notification

__all__ = [
    "SdiError",
    "SdiReceipt",
    "SDI_RECEIPT_TYPES",
    "parse_sdi_receipt",
    "receipt_kind_from_filename",
]

#: Nome locale della radice → tipo normalizzato.
#:
#: Le sigle sono quelle che SdI usa anche nel nome file (``..._NS_001.xml``).
#:
#: Gli schemi sono due e non usano gli stessi nomi: ``MessaggiTypes`` per le
#: fatture alla pubblica amministrazione (``NotificaScarto``,
#: ``NotificaMancataConsegna``…) e ``MessaggiFatturaTypes`` per quelle fra
#: privati (``RicevutaScarto``, ``RicevutaImpossibilitaRecapito``). Mancava
#: proprio quest'ultima: è la ricevuta di OGNI fattura a un consumatore o a un
#: destinatario senza canale (codice ``0000000``), cioè la più frequente dopo
#: quella di consegna, e leggerla sollevava «radice non riconosciuta».
SDI_RECEIPT_TYPES: dict[str, tuple[str, NotificationType]] = {
    "RicevutaConsegna": ("RC", NotificationType.DELIVERED),
    "NotificaScarto": ("NS", NotificationType.REJECTED),
    "RicevutaScarto": ("NS", NotificationType.REJECTED),
    "NotificaMancataConsegna": ("MC", NotificationType.NOT_DELIVERED),
    "RicevutaImpossibilitaRecapito": ("MC", NotificationType.NOT_DELIVERED),
    "NotificaEsito": ("NE", NotificationType.OUTCOME),
    "NotificaDecorrenzaTermini": ("DT", NotificationType.DEADLINE_PASSED),
    # L'attestazione arriva quando SdI rinuncia a recapitare alla PA: non è
    # una ricevuta qualunque, è l'esito definitivo «trasmessa, non recapitata».
    "AttestazioneTrasmissioneFattura": ("AT", NotificationType.NOT_DELIVERED),
    "EsitoCommittente": ("EC", NotificationType.CUSTOMER_OUTCOME),
    "NotificaEsitoCommittente": ("EC", NotificationType.CUSTOMER_OUTCOME),
    # Lo scarto dell'esito inviato dal committente, e i metadati che
    # accompagnano una fattura RICEVUTA: non cambiano lo stato di una fattura
    # emessa, ma chi riconcilia deve poterli leggere invece di fermarsi.
    "ScartoEsitoCommittente": ("SE", NotificationType.RECEIPT),
    "MetadatiInvioFile": ("MT", NotificationType.RECEIPT),
    "FileMetadati": ("MT", NotificationType.RECEIPT),
}

#: ``IT01234567890_00001_NS_001.xml`` → ``NS``.
_FILENAME_KIND = re.compile(
    r"_(RC|NS|MC|NE|DT|AT|EC|SE|MT)_", re.IGNORECASE
)

#: L'istante che conta per ogni ricevuta, in ordine di preferenza.
#:
#: Una ricevuta porta più di una data. ``DataOraRicezione`` (T0 nelle
#: specifiche) è quando SdI ha ricevuto il FILE, ed è su tutte; ma il momento
#: in cui la fattura è stata consegnata è ``DataOraConsegna`` (T1), e quello in
#: cui è stata messa a disposizione è ``DataMessaADisposizione``. Prima si
#: prendeva la prima data in ordine di documento, cioè sempre T0: lo storico
#: diceva «consegnata» all'ora in cui era stata spedita.
_EVENT_TIME: dict[str, tuple[str, ...]] = {
    "RC": ("DataOraConsegna", "DataOraRicezione"),
    "MC": ("DataMessaADisposizione", "DataOraRicezione"),
}
_EVENT_TIME_DEFAULT: tuple[str, ...] = (
    "DataOraRicezione", "DataOraConsegna", "DataMessaADisposizione", "DataOraTrasmissione")


@dataclass(frozen=True)
class SdiError:
    """Un errore dentro una notifica di scarto.

    ``code`` è il dato che fa ripartire il lavoro: i codici SdI sono stabili e
    documentati, e su quelli si costruisce una risposta automatica (rinumerare,
    correggere il codice destinatario, non ritrasmettere un duplicato).
    ``description`` è per una persona e cambia formulazione fra versioni.
    """

    code: str
    description: str = ""
    suggestion: str = ""

    def __str__(self) -> str:
        return f"[{self.code}] {self.description}" if self.description else f"[{self.code}]"

    def to_dict(self) -> dict[str, str]:
        """Il codice, la descrizione e, se SdI l'ha scritto, il suggerimento."""
        data = {"code": self.code, "description": self.description}
        if self.suggestion:
            data["suggestion"] = self.suggestion
        return data


@dataclass
class SdiReceipt:
    """Una ricevuta SdI, letta."""

    kind: str                       # RC | NS | MC | NE | DT | AT | EC
    type: NotificationType
    sdi_id: str | None = None       # IdentificativoSdI
    filename: str | None = None     # NomeFile della fattura a cui si riferisce
    message_id: str | None = None
    #: Quando è successo ciò che la ricevuta attesta: la consegna per una RC,
    #: la messa a disposizione per una MC, la ricezione del file per le altre.
    #: Ha sempre il fuso: senza, nel file, è l'ora italiana.
    at: datetime | None = None
    #: Quando SdI ha ricevuto il file (``DataOraRicezione``, T0): è l'istante
    #: da cui decorrono i termini, ed è diverso da :attr:`at` su RC e MC.
    received_at: datetime | None = None
    #: La risposta del committente: conta solo su NE ed EC. Sulle altre ricevute
    #: vale ``True``, anche su uno scarto (NS): lì l'esito lo dice :attr:`type`.
    positive: bool = True
    errors: list[SdiError] = field(default_factory=list)
    note: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def to_notification(self) -> Notification:
        """La forma che il ciclo di vita sa applicare.

        ``message`` porta il primo errore di uno scarto, ``raw["errors"]`` tutti:
        chi corregge la fattura li legge insieme, invece di uno scarto alla volta.
        """
        return Notification(
            type=self.type,
            positive=self.positive,
            sdi_id=self.sdi_id,
            message=self.note or (str(self.errors[0]) if self.errors else None),
            at=self.at,
            raw={**self.raw, "errors": [error.to_dict() for error in self.errors]},
        )


def receipt_kind_from_filename(name: str | None) -> str | None:
    """La sigla dal nome file, quando la radice non basta.

    Serve come conferma, non come fonte: il nome file si rinomina, la radice no.
    """
    if not name:
        return None
    found = _FILENAME_KIND.search(name)
    return found.group(1).upper() if found else None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find_text(root: ET.Element, *names: str) -> str | None:
    """Il primo elemento con uno di questi nomi locali, a qualunque profondità.

    Namespace-agnostica di proposito: vedi il docstring del modulo.
    """
    wanted = {n.lower() for n in names}
    for el in root.iter():
        if _local(el.tag).lower() not in wanted:
            continue
        text = (el.text or "").strip()
        if text:
            return text
    return None


def _child_text(root: ET.Element, *names: str) -> str | None:
    """Il testo del primo figlio DIRETTO con uno di questi nomi, nell'ordine
    in cui sono chiesti (non in quello del documento)."""
    children = {_local(el.tag).lower(): (el.text or "").strip() for el in reversed(list(root))}
    for name in names:
        text = children.get(name.lower())
        if text:
            return text
    return None


#: «YYYY-MM-DD-HH:MM», come le specifiche SdI scrivono la precisione dell'ora.
_DASHED_TIME = re.compile(r"(\d{4}-\d{2}-\d{2})-(?=\d{2}:)")


def _parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    text = _DASHED_TIME.sub(r"\1T", value.strip()).replace("Z", "+00:00")
    try:
        return italian_time(datetime.fromisoformat(text))
    except ValueError:
        # Alcuni intermediari mandano ``YYYY-MM-DDTHH:MM:SS.mmm`` troncato o con
        # il fuso attaccato senza due punti. Una data illeggibile non vale una
        # ricevuta persa: si tiene il resto.
        return None


def _receipt_note(root: ET.Element) -> str | None:
    """Ciò che la ricevuta dice a parole.

    ``Note`` e ``Descrizione`` della ricevuta stessa, cioè figli della radice —
    oppure, su un esito del committente, il motivo che ha scritto lui. Mai una
    ``Descrizione`` qualunque: su una ricevuta di consegna l'unica che c'è è il
    nome del destinatario, e finiva nello storico come messaggio dell'esito.
    """
    direct = _child_text(root, "Note", "Descrizione")
    if direct:
        return direct
    for el in root:
        if _local(el.tag) == "EsitoCommittente":
            return _child_text(el, "Descrizione")
    return None


@reader
def parse_sdi_receipt(xml: bytes | str) -> SdiReceipt:
    """Legge una ricevuta SdI e la normalizza.

    :raises ValidationError: la radice non è una ricevuta riconosciuta. È
        deliberatamente un errore e non un ``None``: chi passa qui un file si
        aspetta una ricevuta, e restituire ``None`` farebbe proseguire un flusso
        di riconciliazione su un documento che non è quello che crede.
    """
    root = read_root(xml)
    name = _local(root.tag)
    entry = SDI_RECEIPT_TYPES.get(name)
    if entry is None:
        raise ValidationError(
            f"Ricevuta SdI: radice {name[:120]!r} non riconosciuta. "
            f"Attese: {', '.join(sorted(SDI_RECEIPT_TYPES))}"
        )
    kind, notification_type = entry

    errors: list[SdiError] = []
    for el in root.iter():
        if _local(el.tag) != "Errore":
            continue
        # Figli diretti, come nello schema: cercati a ogni profondità, centomila
        # <Errore> uno dentro l'altro (1,7 MB) tenevano occupato un processo
        # per minuti.
        code = _child_text(el, "Codice") or ""
        if code:
            errors.append(SdiError(
                code=code,
                description=_child_text(el, "Descrizione") or "",
                suggestion=_child_text(el, "Suggerimento") or "",
            ))

    esito = (_find_text(root, "Esito") or "").upper()
    # EC/NE portano l'esito del committente: EC01 accettato, EC02 rifiutato.
    positive = notification_type not in (NotificationType.OUTCOME,
                                         NotificationType.CUSTOMER_OUTCOME) or \
        esito in ("", "EC01", "ACCETTATO")

    filename = _find_text(root, "NomeFile")
    receipt = SdiReceipt(
        kind=kind,
        type=notification_type,
        sdi_id=_find_text(root, "IdentificativoSdI"),
        filename=filename,
        message_id=_find_text(root, "MessageId", "MessageIdCommittente"),
        at=_parse_datetime(_child_text(root, *_EVENT_TIME.get(kind, _EVENT_TIME_DEFAULT))),
        received_at=_parse_datetime(_child_text(root, "DataOraRicezione")),
        positive=positive,
        errors=errors,
        note=_receipt_note(root) if not errors else None,
        raw={"root": name, "esito": esito or None},
    )

    declared = receipt_kind_from_filename(filename)
    if declared and declared != kind:
        # Non è un errore — il NomeFile è quello della FATTURA, non della
        # ricevuta — ma quando coincide vale la pena tenerlo, e quando diverge
        # vale la pena poterlo vedere invece di scoprirlo dopo.
        receipt.raw["filename_kind"] = declared
    return receipt

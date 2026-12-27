"""I fatti documentati di un fornitore, ognuno con la sua pagina e la sua data.

Un fatto entra in un preset solo se si è letto sulla documentazione ufficiale.
Per questo ``source`` (la pagina) e ``verified_on`` (il giorno in cui è stata
letta) sono obbligatori in ogni tipo di questo modulo: chi non li ha non può
costruirlo. Dove la documentazione non è pubblica il campo del preset resta al
suo valore predefinito.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import MISSING, dataclass, field, fields
from datetime import date
from typing import Any, TypeVar

from ...errors import ProviderConfigError
from ..inbound import EVIDENCE_KINDS, RESPONSES

__all__ = [
    "Fact", "SandboxCredential", "WebhookSignature", "RateLimit", "IdempotencyKey",
    "AccessCheck", "DocumentLookup",
    "InboxShape", "InboxCalls", "EvidenceShape", "EvidenceCalls", "ResponseShape", "ResponseCalls",
    "shape_of",
    "NOTIFICATION_MODES", "WEBHOOK_ALGORITHMS", "RATE_PERIODS", "INBOX_PLACEHOLDERS",
]

#: Come si viene a sapere l'esito di un documento.
NOTIFICATION_MODES = {
    "webhook": "Il fornitore chiama un indirizzo dell'applicazione",
    "polling": "L'applicazione chiede lo stato",
    "both": "Notifica del fornitore, oppure richiesta dello stato",
    "mailbox": "Le ricevute arrivano nella casella di posta",
    "answer": "L'esito è nella risposta all'invio",
    "none": "Nessuna notifica e nessuno stato",
    "unknown": "Non documentato pubblicamente",
}

#: Come è firmata una notifica.
#:
#: ``shared-secret`` non è una firma: è un valore fisso, concordato, in
#: un'intestazione. Dice chi chiama e non protegge il contenuto.
#: ``jwt-es256`` è un gettone firmato con la chiave privata del fornitore: dice
#: chi chiama e per quale messaggio, non copre il corpo.
WEBHOOK_ALGORITHMS = frozenset({
    "hmac-sha256", "hmac-sha512", "hmac-sha1", "shared-secret", "jwt-es256",
})

#: I periodi di un limite di frequenza.
RATE_PERIODS = ("second", "minute", "hour", "day", "month", "year")


@dataclass(frozen=True, kw_only=True)
class Fact:
    """La fonte di un fatto: senza, il fatto non si scrive."""

    #: La pagina ufficiale dove si legge.
    source: str
    #: Il giorno in cui è stata letta (``2026-12-26``).
    verified_on: str

    def __post_init__(self) -> None:
        if not self.source.startswith("https://"):
            raise ValueError(f"{type(self).__name__}: la fonte è una pagina https://, "
                             f"non {self.source!r}")
        date.fromisoformat(self.verified_on)


@dataclass(frozen=True, kw_only=True)
class SandboxCredential(Fact):
    """Come si riconosce una prova quando l'indirizzo è lo stesso.

    Serve ai fornitori con ``sandbox_status="credentials"``. Due modi, uno
    solo per fornitore:

    * il **prefisso** di una credenziale di prova (``ik_test_``), con quello di
      una vera (``live_prefix``) se la documentazione lo dice;
    * un **parametro** della richiesta con il valore che sceglie la prova: lo
      aggiunge il trasporto, solo in prova. Se sta nel corpo può essere un
      percorso (``options.dry_run``).
    """

    #: Il campo che porta il prefisso: ``api_key``, ``username``,
    #: ``company_id`` o una chiave di ``extra``.
    credential: str = "api_key"
    prefix: str = ""
    live_prefix: str = ""
    #: Il parametro della richiesta e il suo valore di prova: un testo, o un
    #: booleano dove il corpo JSON vuole quello.
    parameter: str = ""
    value: str | bool = ""
    #: Dove va il parametro: ``header``, ``query`` o ``body``.
    place: str = "header"
    #: La fine del percorso dell'unica richiesta che ha quel parametro
    #: (``/e_invoice/send``). Vuoto: tutte.
    request: str = ""
    #: Il parametro ferma la consegna, ma il documento resta nell'account: chi
    #: chiama dichiara che è di prova (``confirm_test_credentials=True``).
    confirm: bool = False

    def __post_init__(self) -> None:
        super().__post_init__()
        if bool(self.prefix) == bool(self.parameter):
            raise ValueError("SandboxCredential: il prefisso di una credenziale di prova o un "
                             "parametro della richiesta; dove non c'è un segno si lascia "
                             "sandbox_credential=None")
        if self.parameter and self.value == "":
            raise ValueError("SandboxCredential: quale valore del parametro sceglie la prova?")
        if self.place not in ("header", "query", "body"):
            raise ValueError(f"SandboxCredential: posto {self.place!r} sconosciuto")
        if isinstance(self.value, bool) and self.place != "body":
            raise ValueError("SandboxCredential: un booleano sta solo nel corpo")
        if (self.request or self.confirm) and not self.parameter:
            raise ValueError("SandboxCredential: request e confirm parlano di un parametro")
        if self.request and not self.request.startswith("/"):
            raise ValueError("SandboxCredential: request è la fine di un percorso, comincia con /")


@dataclass(frozen=True, kw_only=True)
class WebhookSignature(Fact):
    """Come si verifica una notifica (vedi :func:`einvoice.transport.webhooks.verify_webhook`).

    ``header`` semplice: il valore è la firma, dopo ``prefix`` (``sha256=…``).
    ``header`` a coppie (``t=1657133145,s=479f…``): ``signature_field`` è il
    nome della coppia con la firma, ``timestamp_field`` quello dell'orario.
    """

    header: str
    algorithm: str
    #: ``hex`` o ``base64``.
    encoding: str = "hex"
    prefix: str = ""
    signature_field: str = ""
    timestamp_field: str = ""
    #: Intestazione dell'orario, quando sta a parte.
    timestamp_header: str = ""
    #: Il testo firmato: ``{body}`` è il corpo grezzo, ``{timestamp}`` l'orario
    #: come scritto nell'intestazione.
    signed_content: str = "{body}"
    #: Secondi di scarto ammessi fra l'orario firmato e l'orologio.
    tolerance: int = 300
    #: Chiave pubblica del fornitore in PEM, solo per ``jwt-es256``.
    public_key: str = ""
    #: ``iss`` atteso, solo per ``jwt-es256``.
    issuer: str = ""

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.algorithm not in WEBHOOK_ALGORITHMS:
            raise ValueError(f"WebhookSignature: algoritmo {self.algorithm!r} sconosciuto")
        if self.encoding not in ("hex", "base64"):
            raise ValueError(f"WebhookSignature: codifica {self.encoding!r} sconosciuta")
        if self.algorithm == "jwt-es256" and not self.public_key:
            raise ValueError("WebhookSignature: jwt-es256 vuole la chiave pubblica del fornitore")
        if self.algorithm.startswith("hmac") and "{body}" not in self.signed_content:
            raise ValueError("WebhookSignature: una firma che non copre il corpo non lo protegge")
        if "{timestamp}" in self.signed_content and not (self.timestamp_field or self.timestamp_header):
            raise ValueError("WebhookSignature: da dove si legge l'orario firmato?")


@dataclass(frozen=True, kw_only=True)
class RateLimit(Fact):
    """Un limite di frequenza: ``requests`` chiamate ogni ``every`` ``per``."""

    requests: int
    #: Uno di :data:`RATE_PERIODS`.
    per: str
    every: int = 1
    #: A chi si applica: ``per azienda``, ``per IP, solo l'upload``.
    scope: str = ""

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.per not in RATE_PERIODS:
            raise ValueError(f"RateLimit: periodo {self.per!r} sconosciuto: {', '.join(RATE_PERIODS)}")
        if self.requests < 1 or self.every < 1:
            raise ValueError("RateLimit: numeri positivi")


@dataclass(frozen=True, kw_only=True)
class IdempotencyKey(Fact):
    """Dove mettere la chiave che impedisce un secondo documento uguale.

    Una sola fra ``header`` (``Idempotency-Key``) e ``body_field``
    (``idempotencyGuid``). La chiave è un UUID ricavato dal documento: lo
    stesso file produce la stessa chiave.
    """

    header: str = ""
    body_field: str = ""
    #: Che cosa risponde il fornitore a una chiave già vista: ``same`` (la
    #: risposta della prima volta), ``refused`` (un rifiuto: il primo documento
    #: è arrivato). Vuoto: la documentazione non lo dice.
    repeated: str = ""

    def __post_init__(self) -> None:
        super().__post_init__()
        if bool(self.header) == bool(self.body_field):
            raise ValueError("IdempotencyKey: uno fra header e body_field")
        if self.repeated not in ("", "same", "refused"):
            raise ValueError(f"IdempotencyKey: risposta {self.repeated!r} sconosciuta: same o refused")


@dataclass(frozen=True, kw_only=True)
class AccessCheck(Fact):
    """Una chiamata di sola lettura che dice se le credenziali sono accettate.

    Mai una che crea, invia o consuma qualcosa. ``path`` si aggiunge
    all'indirizzo dell'API; ``{company_id}`` è l'azienda della configurazione.
    """

    path: str

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.path.startswith("/"):
            raise ValueError("AccessCheck: il percorso comincia con /")


@dataclass(frozen=True, kw_only=True)
class DocumentLookup(Fact):
    """Come si cerca un documento già inviato, dopo un esito sconosciuto.

    Una ``GET`` su ``path``: ``{filename}`` è il nome del file, ``{number}`` il
    numero del documento, ``{date}`` la data ISO. Nella risposta l'elenco sta
    sotto ``items`` (vuoto: la radice, o ``data``), ogni voce è confrontata su
    ``match`` e l'identificativo è in ``id_field``.
    """

    path: str
    #: Il campo della voce da confrontare col valore cercato.
    match: str
    #: Cosa si confronta: ``filename``, ``number`` o ``idempotency_key``.
    by: str = "filename"
    items: str = ""
    id_field: str = "id"
    #: Dove la voce porta la data del documento. Serve con ``by="number"``: i
    #: numeri ricominciano ogni anno, e senza data il documento non si riconosce.
    date_field: str = ""

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.path.startswith("/"):
            raise ValueError("DocumentLookup: il percorso comincia con /")
        if self.by not in ("filename", "number", "idempotency_key"):
            raise ValueError(f"DocumentLookup: confronto {self.by!r} sconosciuto")


# ── ciò che arriva ─────────────────────────────────────────────────────────

#: I segnaposto di un elenco di documenti ricevuti. Un parametro della richiesta il
#: cui segnaposto è vuoto non parte: ``since={since}`` senza ``since`` sparisce.
INBOX_PLACEHOLDERS = {
    "company_id": "L'azienda della configurazione",
    "limit": "Quante voci per pagina",
    "page": "Il numero della pagina",
    "offset": "Quante voci saltare",
    "cursor": "Il segno della pagina seguente, dato dal fornitore",
    "since": "Il giorno da cui partire (2026-12-01)",
    "since_at": "L'istante da cui partire, scritto con time_format",
    "since_ms": "Lo stesso istante in millisecondi dal 1970",
    "until": "Il giorno di oggi",
    "until_at": "Adesso, scritto con time_format",
    "until_ms": "Adesso, in millisecondi dal 1970",
    "days": "Quanti giorni indietro",
}
_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_WRITING = ("POST", "PUT", "PATCH", "DELETE")


def _path_of(owner: object, name: str, path: str, allowed: frozenset[str], *, needs_id: bool) -> None:
    """Un percorso si può comporre: comincia con «/» e ha solo segnaposto conosciuti."""
    label = f"{type(owner).__name__}: {name}"
    if not path.startswith("/"):
        raise ValueError(f"{label}: il percorso comincia con /")
    found = set(_PLACEHOLDER.findall(path))
    if found - allowed:
        raise ValueError(f"{label}: segnaposto sconosciuti: {', '.join(sorted(found - allowed))}. "
                         f"Ammessi: {', '.join(sorted(allowed))}.")
    if needs_id and "id" not in found:
        raise ValueError(f"{label}: manca {{id}}")


@dataclass(frozen=True, kw_only=True)
class InboxShape:
    """Come si leggono i documenti ricevuti: l'elenco, il file, la conferma.

    È la forma che un hub proprio passa in ``extra["inbox"]``, con gli stessi nomi;
    in un preset c'è :class:`InboxCalls`, che porta anche la fonte. Un nome di
    campo può essere un percorso (``delivery.receivedAt``).
    """

    #: La ``GET`` dell'elenco, coi segnaposto di :data:`INBOX_PLACEHOLDERS`:
    #: ``/receive?page={page}&page_size={limit}&last_update_from={since_at}``.
    path: str
    #: La ``GET`` del file: ``/receive/{id}?include_payload=true``.
    file_path: str
    #: Dove sta l'elenco nella risposta; vuoto: la radice, o ``data``.
    items: str = ""
    #: Quali voci sono documenti ricevuti, dove l'elenco ne porta anche altri:
    #: ``{"tip": "FACTURA PRIMITA"}``.
    only: Mapping[str, str] = field(default_factory=dict)
    id_field: str = "id"
    filename_field: str = ""
    #: Quando è arrivato.
    at_field: str = ""
    #: Come è scritto quell'istante, per ``strptime``; vuoto: ISO 8601, o secondi o
    #: millisecondi dal 1970.
    at_format: str = ""
    #: Di quante ore è avanti su UTC, d'inverno, l'orologio di un'ora scritta senza
    #: fuso: 1 in Italia, 2 in Romania. L'ora legale europea si aggiunge da sola.
    #: ``None``: quell'ora è UTC.
    utc_offset: int | None = None
    sender_field: str = ""
    number_field: str = ""
    date_field: str = ""
    sdi_id_field: str = ""
    #: Un sì o un no: il documento è già stato preso.
    confirmed_field: str = ""

    #: Come si scrivono ``{since_at}`` e ``{until_at}`` (``strftime``, in UTC).
    time_format: str = "%Y-%m-%dT%H:%M:%SZ"
    #: Dove la risposta dice la pagina seguente: un segno per ``{cursor}``, o un
    #: indirizzo intero. Vuoto: si va avanti finché una pagina è piena.
    next_field: str = ""
    #: Un sì o un no: ci sono altre pagine.
    more_field: str = ""
    #: Come il fornitore dice che non c'è niente, quando non dà un elenco vuoto:
    #: ``{"eroare": "Nu exista mesaje"}``. Basta che il campo contenga quel testo.
    empty_when: Mapping[str, str] = field(default_factory=dict)
    #: Il numero della prima pagina.
    first_page: int = 1
    #: Quante voci al massimo dà una pagina.
    page_size: int = 100
    #: L'elenco porta solo ciò che non è ancora confermato.
    queue: bool = False
    #: I giorni da guardare quando chi chiama non dice ``since`` e il fornitore lo
    #: vuole. 0: non lo vuole.
    default_days: int = 0
    #: Quanti giorni indietro arriva il fornitore. 0: non lo dice.
    max_days: int = 0

    #: Il campo della risposta che porta il file, in base64 o com'è. Vuoto: la
    #: risposta è il file.
    file_field: str = ""
    #: L'``Accept`` della richiesta del file.
    file_accept: str = "*/*"
    #: Il file è un archivio ZIP, col documento e il sigillo dell'autorità.
    zipped: bool = False

    #: La richiesta che segna il documento come preso; vuoto: non c'è.
    confirm_path: str = ""
    confirm_method: str = "POST"
    #: Il corpo della conferma, con ``{id}`` e ``{company_id}``; vuoto: senza corpo.
    confirm_body: Mapping[str, Any] = field(default_factory=dict)
    #: Scaricare il file lo segna già come preso.
    marks_on_read: bool = False

    #: Quali notifiche annunciano un documento ricevuto
    #: (``{"event": "invoice.received"}``); vuoto: nessuna.
    notification_match: Mapping[str, str] = field(default_factory=dict)
    #: Dove la notifica porta l'identificativo del documento.
    notification_id_field: str = ""

    def __post_init__(self) -> None:
        by_id = frozenset({"id", "company_id"})
        _path_of(self, "path", self.path, frozenset(INBOX_PLACEHOLDERS), needs_id=False)
        _path_of(self, "file_path", self.file_path, by_id, needs_id=True)
        if self.confirm_path:
            _path_of(self, "confirm_path", self.confirm_path, by_id, needs_id=False)
            if self.confirm_method not in _WRITING:
                raise ValueError(f"{type(self).__name__}: confirm_method {self.confirm_method!r}: "
                                 f"uno di {', '.join(_WRITING)}")
        if bool(self.notification_match) != bool(self.notification_id_field):
            raise ValueError(f"{type(self).__name__}: notification_match e notification_id_field vanno insieme")
        if "{cursor}" in self.path and not self.next_field:
            raise ValueError(f"{type(self).__name__}: da dove si legge {{cursor}}? Serve next_field")
        if self.page_size < 1 or self.default_days < 0 or self.max_days < 0:
            raise ValueError(f"{type(self).__name__}: numeri positivi")

    @property
    def confirms(self) -> bool:
        """Il fornitore tiene il segno dei documenti presi."""
        return bool(self.confirm_path) or self.marks_on_read


@dataclass(frozen=True, kw_only=True)
class InboxCalls(InboxShape, Fact):
    """:class:`InboxShape` di un fornitore, letta sulla sua documentazione."""

    def __post_init__(self) -> None:
        Fact.__post_init__(self)
        InboxShape.__post_init__(self)


@dataclass(frozen=True, kw_only=True)
class EvidenceShape:
    """Come si scaricano le prove di un documento inviato: le ricevute dell'autorità,
    l'originale col suo sigillo, la prova di consegna della rete.

    Una ``GET`` su ``path``. La risposta è il file; con ``file_field`` lo porta in un
    campo, e con ``items`` ne porta più d'uno.
    """

    path: str
    #: Una di :data:`~einvoice.transport.inbound.EVIDENCE_KINDS`.
    kind: str = "receipt"
    #: ``{id}`` non è l'identificativo del documento: è questo campo della risposta
    #: allo stato (``id_descarcare``).
    via: str = ""
    items: str = ""
    file_field: str = ""
    filename_field: str = ""
    at_field: str = ""
    at_format: str = ""
    utc_offset: int | None = None
    file_accept: str = "*/*"
    #: Il file è un archivio ZIP.
    zipped: bool = False
    #: Gli stati HTTP che vogliono dire «non c'è ancora» (404).
    not_yet: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        _path_of(self, "path", self.path, frozenset({"id", "company_id"}), needs_id=True)
        if self.kind not in EVIDENCE_KINDS:
            raise ValueError(f"{type(self).__name__}: tipo {self.kind!r} sconosciuto: {', '.join(EVIDENCE_KINDS)}")
        if self.items and not self.file_field:
            raise ValueError(f"{type(self).__name__}: con items serve file_field")


@dataclass(frozen=True, kw_only=True)
class EvidenceCalls(EvidenceShape, Fact):
    """:class:`EvidenceShape` di un fornitore, letta sulla sua documentazione."""

    def __post_init__(self) -> None:
        Fact.__post_init__(self)
        EvidenceShape.__post_init__(self)


@dataclass(frozen=True, kw_only=True)
class ResponseShape:
    """Come si risponde a una fattura: accettata, rifiutata, pagata.

    ``words`` dice quali risposte il fornitore sa mandare e con quale parola:
    ``{"accepted": "AP", "refused": "RE"}``. ``body`` è il corpo della richiesta,
    coi segnaposto ``{word}``, ``{reason}``, ``{note}``, ``{amount}``, ``{date}``,
    ``{id}`` e ``{company_id}``; un campo il cui segnaposto è vuoto non parte.
    """

    path: str
    words: Mapping[str, str]
    method: str = "POST"
    body: Mapping[str, Any] = field(default_factory=dict)
    #: Le risposte che vogliono un motivo (``reason``).
    reason_for: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _path_of(self, "path", self.path, frozenset({"id", "company_id", "word"}), needs_id=False)
        unknown = sorted(set(self.words) - set(RESPONSES))
        if unknown or not self.words:
            raise ValueError(f"{type(self).__name__}: risposte sconosciute: {', '.join(unknown) or 'nessuna'}. "
                             f"Ammesse: {', '.join(RESPONSES)}.")
        if self.method not in _WRITING:
            raise ValueError(f"{type(self).__name__}: method {self.method!r}: uno di {', '.join(_WRITING)}")


@dataclass(frozen=True, kw_only=True)
class ResponseCalls(ResponseShape, Fact):
    """:class:`ResponseShape` di un fornitore, letta sulla sua documentazione."""

    def __post_init__(self) -> None:
        Fact.__post_init__(self)
        ResponseShape.__post_init__(self)


_Shape = TypeVar("_Shape", InboxShape, EvidenceShape, ResponseShape)


def shape_of(knob: str, kind: type[_Shape], preset: Any, extra: Mapping[str, Any]) -> _Shape | None:
    """La forma scritta in ``extra[knob]``, o quella del preset; ``None``: non c'è.

    :raises ProviderConfigError: ``extra`` ne porta una che non si legge.
    """
    own = extra.get(knob)
    if own is None:
        documented: _Shape | None = getattr(preset, knob, None)
        return documented
    if isinstance(own, kind):
        return own
    if not isinstance(own, Mapping):
        raise ProviderConfigError(f"extra[{knob!r}] è una forma: un dizionario coi nomi di {kind.__name__}")
    names = {item.name: item for item in fields(kind)}
    if unknown := sorted(str(name) for name in own if name not in names):
        raise ProviderConfigError(f"extra[{knob!r}]: nomi sconosciuti: {', '.join(unknown)}. "
                                  f"Quelli di {kind.__name__}: {', '.join(names)}.")
    if missing := [name for name, item in names.items() if name not in own
                   and item.default is MISSING and item.default_factory is MISSING]:
        raise ProviderConfigError(f"extra[{knob!r}]: mancano {', '.join(missing)}")
    try:
        return kind(**own)
    except (TypeError, ValueError, AttributeError) as exc:
        raise ProviderConfigError(f"extra[{knob!r}] non si legge: {exc}") from exc

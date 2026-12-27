"""Le fatture ricevute da KSeF: l'elenco, il file, l'UPO di quelle inviate.

Dall'OpenAPI del Ministero (2.11.1) e dalla guida https://github.com/CIRFMF/ksef-docs
(``pobieranie-faktur/pobieranie-faktur.md``, ``przyrostowe-pobieranie-faktur.md`` e
``hwm.md``), letti il 26/12/2026:

* ``POST /invoices/query/metadata`` dà le fatture di un periodo di **100 giorni al
  massimo**, a pagine da 10 a 250 voci, non più di 10.000 per ricerca. Una lettura che
  riprende da dove era rimasta usa la data ``PermanentStorage`` in ordine crescente;
* ``permanentStorageHwmDate`` dice fino a quando l'elenco è completo: una fattura appena
  presa può comparire dopo, con una data precedente
  (:attr:`~.inbound.ReceivedPage.complete_until`);
* ``GET /invoices/ksef/{numero KSeF}`` dà il file, con la sua impronta nell'intestazione;
* la data di ricezione di una fattura è quella in cui le è stato dato il numero
  (``acquisitionDate``), non quella in cui la si scarica.

Le letture sono contate: 20 elenchi e 64 file all'ora. Chi riceve di più si ferma con
:class:`~einvoice.errors.RateLimited` e riprende dopo, o passa ai pacchetti
(:mod:`._ksef_export`).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

from .._clock import start_of
from ..errors import ProviderError
from ..naming import storable_name
from ._fields import identifier, read_path
from ._http import require_list
from ._hub_inbound import _is_document
from ._ksef_crypto import _sha256_b64
from .base import STATUS_ACCEPTED, Transport, TransportStatus
from .inbound import Evidence, ReceivedDocument, ReceivedPage

__all__ = ["KsefInbox", "parse_time"]

#: Un giorno meno dei 100 che KSeF ammette: il periodo senza fine arriva all'ora del suo
#: orologio, che può essere avanti sul nostro.
_WINDOW = timedelta(days=99)
_SMALLEST_PAGE, _LARGEST_PAGE = 10, 250
#: Quanti giorni si guarda indietro senza un ``since``.
_LOOKBACK = 30


def parse_time(value: Any) -> datetime | None:
    """Un istante di KSeF, sempre col fuso. ``None`` se non si legge."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass(frozen=True)
class _Place:
    """A che punto è un elenco: l'inizio del periodo, la pagina, quante voci ha."""

    start: datetime
    page: int
    size: int

    def __str__(self) -> str:
        return f"{self.start.isoformat()}~{self.page}~{self.size}"

    @classmethod
    def read(cls, mark: str) -> _Place:
        """:raises ValueError: non è il ``next`` di una pagina di KSeF."""
        try:
            start, page, size = mark.split("~")
            found = cls(datetime.fromisoformat(start), int(page), int(size))
        except ValueError:
            found = None
        if found is None or found.start.tzinfo is None or found.page < 0:
            raise ValueError(f"KSeF: after non è il next di una pagina: {mark!r}")
        return found


class KsefInbox(Transport):
    """La parte di :class:`~.ksef.KsefTransport` che riceve."""

    # Le chiamate sono del resto del trasporto.
    def _client(self) -> Any:
        raise NotImplementedError  # pragma: no cover

    async def _call(self, client: Any, method: str, path: str, **options: Any) -> Any:
        raise NotImplementedError  # pragma: no cover

    async def fetch_upo(self, provider_id: str) -> bytes:
        raise NotImplementedError  # pragma: no cover

    # ── l'elenco ───────────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture in cui l'azienda è il compratore, dalla più vecchia.

        Senza ``since`` va indietro di ``extra["lookback_days"]`` giorni (30). Un'azienda
        può comparire anche con un altro ruolo, che si chiede a parte con
        ``extra["subject_type"]``: ``Subject3`` è un altro soggetto (chi riceve la merce,
        chi paga), ``Subject1`` il venditore.
        """
        place = _Place.read(after) if after else _Place(
            self._first(since), 0, max(_SMALLEST_PAGE, min(limit, _LARGEST_PAGE)))
        period: dict[str, Any] = {"dateType": "PermanentStorage", "from": place.start.isoformat()}
        end = place.start + _WINDOW
        past = end < self._now()
        if past:
            period["to"] = end.isoformat()
        asked = urlencode({"sortOrder": "Asc", "pageOffset": place.page, "pageSize": place.size})
        async with self._client() as client:
            answer = await self._call(
                client, "POST", f"/invoices/query/metadata?{asked}", document=False,
                json={"subjectType": self._role, "dateRange": period})
        fields = answer if isinstance(answer, dict) else {}
        items = require_list("KSeF", fields, "invoices", "ksefNumber")
        following = self._following(place, fields, items) or (_Place(end, 0, place.size) if past else None)
        return ReceivedPage(
            self.name, [self._entry(item) for item in items],
            next=str(following) if following else None,
            complete_until=parse_time(fields.get("permanentStorageHwmDate")),
            message=self._reach(after, since))

    @property
    def _role(self) -> str:
        """In che veste l'azienda compare sulle fatture da elencare."""
        return str(self.config.extra.get("subject_type") or "Subject2")

    @property
    def _lookback(self) -> int:
        return int(self.config.extra.get("lookback_days", _LOOKBACK))

    def _reach(self, after: str | None, since: date | datetime | None) -> str:
        """Fin dove si è guardato, a chi non l'ha detto."""
        if since is not None or after:
            return ""
        return f"KSeF: gli ultimi {self._lookback} giorni. Per andare più indietro, since."

    def _first(self, since: date | datetime | None) -> datetime:
        return start_of(since) if since is not None else self._now() - timedelta(days=self._lookback)

    @staticmethod
    def _following(place: _Place, answer: dict[str, Any], items: list[dict[str, Any]]) -> _Place | None:
        """La pagina seguente dello stesso periodo, o ``None`` se è finito."""
        if not items or not answer.get("hasMore"):
            return None
        if not answer.get("isTruncated"):
            return replace(place, page=place.page + 1)
        # Oltre 10.000 voci la ricerca si ferma, e si ricomincia dall'ultima vista.
        last = parse_time(items[-1].get("permanentStorageDate"))
        if last is None or last <= place.start:
            raise ProviderError("KSeF: l'elenco si interrompe a 10.000 fatture e non dice da dove riprendere.",
                                raw=items[-1])
        return _Place(last, 0, place.size)

    def _entry(self, item: dict[str, Any]) -> ReceivedDocument:
        number = identifier(item.get("ksefNumber"))
        if number is None:
            raise ProviderError("KSeF: una fattura dell'elenco è senza numero KSeF.", raw=item)
        issued = parse_time(item.get("issueDate"))
        return ReceivedDocument(
            self.name, number, filename=storable_name(f"{number}.xml"), sdi_id=number,
            received_at=parse_time(item.get("acquisitionDate")),
            sender=identifier(read_path(item, "seller.nip")) or identifier(read_path(item, "seller.name")),
            number=identifier(item.get("invoiceNumber")), issued_on=issued.date() if issued else None, raw=item)

    # ── un documento ───────────────────────────────────────────────────
    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """Una fattura per numero KSeF: anche una inviata, o una di cui si conosce solo il
        numero, purché l'azienda ne sia parte."""
        async with self._client() as client:
            response = await self._call(client, "GET", f"/invoices/ksef/{quote(provider_id, safe='')}",
                                        accept="application/xml", whole=True)
        return ReceivedDocument(
            self.name, provider_id, content=_intact(response), filename=storable_name(f"{provider_id}.xml"),
            sdi_id=provider_id, received_at=parse_time(response.headers.get("x-ms-meta-acquisition-date")))

    # ── la prova di una inviata ────────────────────────────────────────
    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """L'UPO, la ricevuta ufficiale di una fattura inviata. Vuoto finché la fattura non
        ha il suo numero KSeF, e per una rifiutata."""
        status: TransportStatus = await self.fetch_status(provider_id)
        if status.status != STATUS_ACCEPTED:
            return []
        content = await self.fetch_upo(provider_id)
        return [Evidence(self.name, provider_id, "receipt", content,
                         filename=storable_name(f"UPO-{status.sdi_id}.xml"),
                         at=parse_time(status.raw.get("acquisitionDate")), raw=status.raw)]


def _intact(response: Any) -> bytes:
    """Il file di una risposta, se è quello di cui KSeF dà l'impronta.

    :raises ProviderError: l'impronta non torna, o è arrivata la pagina di un sito.
    """
    content: bytes = response.content
    declared = response.headers.get("x-ms-meta-hash")
    if content and not declared and not _is_document(content):
        raise ProviderError("KSeF: ciò che è arrivato non è la fattura. Riprovare.", raw={"size": len(content)})
    if not content or (declared and declared != _sha256_b64(content)):
        raise ProviderError("KSeF: il file arrivato non è intero (la sua impronta non torna). Riprovare.",
                            raw={"declared_hash": declared, "size": len(content)})
    return content

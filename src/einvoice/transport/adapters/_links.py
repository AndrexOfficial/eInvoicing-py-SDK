"""Il file che un fornitore dà con un indirizzo suo.

Quell'indirizzo vale per poco e apre il file a chiunque lo abbia. Per questo il token non parte
(può essere di un altro servizio) e l'indirizzo non finisce in un errore. Chi dà anche indirizzi
protetti dice di chi devono essere: lì il token va, e solo dopo un rifiuto.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

from ...errors import CredentialsRejected, ProviderError
from .._address import is_loopback
from .._http import request
from .._hub_inbound import _name_in, document_bytes

if TYPE_CHECKING:
    from ..generic_hub import GenericHubTransport

__all__ = ["linked_file"]

_MOVED = frozenset({301, 302, 303, 307, 308})
_REFUSED = frozenset({401, 403})
#: Quante volte l'indirizzo di un file può mandare a un altro.
_HOPS = 4


async def linked_file(hub: GenericHubTransport, link: str, *, access: dict[str, str] | None = None,
                      owner: str = "") -> tuple[bytes, str]:
    """Il file a un indirizzo dato dal fornitore, e il suo nome dove c'è.

    :param access: le intestazioni dell'accesso. Partono se l'indirizzo da solo non apre il file, e solo
        verso un host di ``owner`` (``esempio.com`` e i suoi sottodomini).
    :raises ProviderError: non si scarica, o non è un XML, un PDF o un archivio.
    """
    last = urlsplit(link).path.rpartition("/")[2]
    for hop in range(_HOPS):
        try:
            response = await _opened(hub, link)
        except ProviderError as exc:
            if hop or not access or not _belongs(link, owner) or exc.raw.get("status_code") not in _REFUSED:
                raise
            response = await _opened(hub, link, access)
        if response.status_code not in _MOVED:
            content = document_bytes(response.content)
            if content is None:
                raise ProviderError(f"{hub.name}: il file della fattura non è un XML, un PDF o un archivio.")
            return content, _name_in(response.headers) or (last if "." in last else "")
        link = urljoin(link, response.headers.get("Location") or "")
    raise ProviderError(f"{hub.name}: l'indirizzo del file rimanda sempre a un altro.")


def _belongs(link: str, owner: str) -> bool:
    """L'indirizzo è di quel dominio, su https."""
    address = urlsplit(link)
    host = (address.hostname or "").lower()
    return bool(owner) and address.scheme == "https" and (host == owner or host.endswith(f".{owner}"))


async def _opened(hub: GenericHubTransport, link: str, access: dict[str, str] | None = None) -> Any:
    """La risposta a un indirizzo del file."""
    address = urlsplit(link)
    origin = f"{address.scheme}://{address.netloc}"
    if not address.netloc or (address.scheme != "https" and not is_loopback(origin)):
        raise ProviderError(f"{hub.name}: il file della fattura non sta a un indirizzo https.")
    # In prova si va solo a un indirizzo dichiarato, e questo lo dichiara il fornitore.
    origin = str(hub.route(origin, field="file", declared=True)).rstrip("/")
    try:
        return await request("GET", f"{origin}{address.path}{'?' if address.query else ''}{address.query}",
                             headers=access, wire=hub.wire, timeout=hub.config.timeout,
                             keep=lambda response: response.status_code in _MOVED)
    except ProviderError as exc:
        raise _without_address(hub.name, exc) from None


def _without_address(name: str, exc: ProviderError) -> ProviderError:
    """Lo stesso errore senza l'indirizzo. Un rifiuto riguarda quell'indirizzo, e il token resta
    buono."""
    code = exc.raw.get("status_code")
    kind = ProviderError if isinstance(exc, CredentialsRejected) else type(exc)
    why = f"HTTP {code}" if code else "nessuna risposta"
    return kind(f"{name}: il file della fattura non si scarica ({why}). La stessa chiamata chiede un "
                "indirizzo nuovo.", raw={"status_code": code} if code else {}, retry_after=exc.retry_after)

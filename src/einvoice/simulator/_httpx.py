"""Il simulatore dietro ``httpx.AsyncClient``. Caricato solo quando serve: ``httpx``
è un extra del pacchetto."""
from __future__ import annotations

import httpx

from .model import AnswerLost, NotSent, SimRequest
from .provider import SimulatedProvider

__all__ = ["SimulatedTransport", "simulated_client"]


class SimulatedTransport(httpx.AsyncBaseTransport):
    """Porta ogni richiesta al fornitore simulato, senza aprire un socket."""

    def __init__(self, provider: SimulatedProvider) -> None:
        self._provider = provider

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        try:
            answer = self._provider.handle(SimRequest.build(
                request.method, str(request.url), dict(request.headers), body))
        except NotSent as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        except AnswerLost as exc:
            raise httpx.ReadTimeout(str(exc), request=request) from exc
        return httpx.Response(answer.status, headers=dict(answer.headers), content=answer.body,
                              request=request)


def simulated_client(provider: SimulatedProvider, timeout: float) -> httpx.AsyncClient:
    # ``trust_env=False``: niente dell'ambiente (proxy, ``.netrc``) entra in una prova.
    return httpx.AsyncClient(transport=SimulatedTransport(provider), timeout=timeout,
                             follow_redirects=False, trust_env=False)

"""ecosio: l'archivio dei documenti di un invio, che per un po' non c'è.

L'invio, lo stato e i messaggi ricevuti sono dell'hub configurabile: percorsi e nomi stanno
nella scheda. Qui c'è una risposta che una scheda non descrive. Finché il messaggio è in viaggio
``GET /documents/{messageId}`` dà un 202 senza corpo: «The message is not yet in a final state.
Please try again later».

Fonte, letta il 2026-12-26: https://connect.ecosio.com/reference/get_api-v1-documents-messageid.
"""
from __future__ import annotations

from typing import Any

from ...errors import ProviderError
from ..generic_hub import GenericHubTransport

__all__ = ["EcosioTransport"]

_ACCEPTED = 202


class EcosioTransport(GenericHubTransport):
    """La Messaging API di ecosio."""

    promises_identifier = True

    async def _file(self, path: str, field: str, accept: str) -> dict[str, Any]:
        """Un corpo vuoto è il «non ancora» di ecosio: vale come lo stato che lo dice
        (``not_yet`` nella scheda)."""
        answer = await super()._file(path, field, accept)
        if not field and not answer["_content"]:
            raise ProviderError(f"{self.name}: il messaggio non è ancora in uno stato finale.",
                                raw={"status_code": _ACCEPTED})
        return answer

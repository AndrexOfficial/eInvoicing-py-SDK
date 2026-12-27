"""Le parole di Fatture in Cloud: come spiega un rifiuto, come chiama gli stati, e che cosa si dice a chi emette.

Fonti, lette il 2026-12-27: https://developers.fattureincloud.it/docs/basics/errors/,
https://developers.fattureincloud.it/docs/guides/invoice-totals/ e
https://developers.fattureincloud.it/docs/guides/e-invoice-management/ per gli errori,
https://help-center.fattureincloud.it/help/articolo/127 per gli stati.
"""
from __future__ import annotations

from typing import Any

from ..money import D
from ._fic_amounts import amount_text

__all__ = ["MESSAGES", "PANEL_WORDS", "explain"]

#: Che cosa vuol dire uno stato, quando il nome non basta.
MESSAGES = {
    "not_sent": "Il documento è su Fatture in Cloud e non è ancora partito per SdI: l'invio va ripreso, anche dal "
                "pannello",
    "error": "Fatture in Cloud non è riuscito a gestire la fattura: l'invio si può ripetere",
    "no_response": "Decorrenza dei termini: la pubblica amministrazione non ha risposto",
}
#: Gli stati di un documento già partito, come li chiama il pannello.
PANEL_WORDS = {
    "attempt": "in attesa", "pending": "controlli in corso", "processing": "in gestione", "sent": "inviata",
    "missing": "mancante", "discarded": "scartata", "not_delivered": "non recapitata", "accepted": "accettata",
    "manual_accepted": "accettata", "rejected": "rifiutata", "manual_rejected": "rifiutata",
    "no_response": "decorrenza termini",
}


def explain(response: Any) -> str:
    """``{"error": {"message": …, "validation_result": …}, "extra": {"totals": …}}``, in una riga."""
    answer = response.json()
    error = answer["error"]
    message, said = error.get("message"), _sentences(error.get("validation_result")) or _totals(answer.get("extra"))
    return f"{str(message).rstrip('.')} ({said})" if message and said else str(message or "")


def _sentences(result: Any) -> str:
    """Le frasi di ``validation_result``: una mappa da campo (o ``xml_errors``) a elenco, o l'elenco da solo."""
    if isinstance(result, dict):
        result = [text for texts in result.values() for text in (texts if isinstance(texts, list) else [texts])]
    return " ".join(str(text) for text in result) if isinstance(result, list) else str(result or "")


def _totals(extra: Any) -> str:
    """I due numeri che non tornano, quando Fatture in Cloud rifiuta il documento per il totale."""
    totals = extra.get("totals") if isinstance(extra, dict) else None
    if not isinstance(totals, dict) or totals.get("amount_due") is None or totals.get("payments_sum") is None:
        return ""
    return (f"per Fatture in Cloud da pagare sono {amount_text(D(totals['amount_due']))} euro, nei pagamenti ne sono "
            f"indicati {amount_text(D(totals['payments_sum']))}")

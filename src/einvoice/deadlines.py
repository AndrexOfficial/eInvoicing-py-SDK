"""Entro quando si emette una fattura e si trasmettono i corrispettivi: i termini
di legge, scritti una volta sola.

``check()`` li usa per i suoi rilievi, :func:`~einvoice.documents.group_for_deferred`
per dire entro quando fatturare i DDT di un mese, un gestionale per colorare uno
scadenzario. Prima ognuno rifaceva il conto del «15 del mese dopo» per conto suo.

=====================  =========================  ================================
Documento              Termine                    Norma (fino al 2026 / dal 2027)
=====================  =========================  ================================
immediata (TD01)       12 giorni dall'operazione  art. 21 c.4 DPR 633/72 /
                                                  art. 72 c.4 D.Lgs. 10/2026
differita, consegne    il 15 del mese dopo        art. 21 c.4 lett. a /
di un mese con DDT                                art. 72 c.4 lett. a
(TD24)
differita triangolare  la fine del mese dopo      art. 21 c.4 lett. b /
(TD25)                                            art. 72 c.4 lett. b
corrispettivi di un    12 giorni dall'operazione  art. 2 c.6-ter D.Lgs. 127/2015 /
giorno, trasmissione                              art. 82 c.9 D.Lgs. 10/2026
=====================  =========================  ================================

La differita triangolare è quella delle cessioni che il cessionario fa a un terzo
per il tramite del proprio cedente: «la fattura è emessa entro il mese successivo
a quello della consegna o spedizione dei beni».

**Fonte**: testo unico IVA, D.Lgs. 19 gennaio 2026 n. 10, art. 72 («Fatturazione
delle operazioni», riprende l'art. 21 del DPR 633/72), art. 170 (abrogazioni: i
rinvii alle norme abrogate si leggono come rinvii al testo unico) e art. 171 (si
applica dal 1° gennaio 2027), su Normattiva, letti il 25 dicembre 2026; art. 82
(corrispettivi) e art. 2 del D.Lgs. 5 agosto 2015 n. 127, letti il 26. Il DDT
resta quello del DPR 14 agosto 1996 n. 472, che il testo unico cita e non abroga.

**Sabati e festivi.** Le funzioni restituiscono il giorno scritto nella legge e
non lo spostano: chi emette entro quel giorno è in regola in ogni caso, e un
rinvio al primo giorno lavorativo va deciso con il commercialista, non da una
libreria.
"""
from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, timedelta

from .enums import TESTO_UNICO_IVA_FROM

__all__ = [
    "IMMEDIATE_INVOICE_DAYS", "TAKINGS_TRANSMISSION_DAYS",
    "immediate_invoice_deadline", "deferred_invoice_deadline", "triangular_invoice_deadline",
    "takings_transmission_deadline",
    "fifteenth_of_next_month",
    "immediate_invoice_law", "deferred_invoice_law", "triangular_invoice_law",
    "takings_transmission_law",
]

#: I giorni dall'effettuazione dell'operazione entro cui si emette la fattura
#: immediata.
IMMEDIATE_INVOICE_DAYS = 12

#: I giorni dall'effettuazione dell'operazione entro cui i corrispettivi
#: giornalieri arrivano all'Agenzia delle Entrate.
TAKINGS_TRANSMISSION_DAYS = 12


def _day(value: date) -> date:
    """Il giorno di ``value``, anche quando arriva un ``datetime`` (che è una data)."""
    return value.date() if isinstance(value, datetime) else value


def _next_month(value: date) -> date:
    """Il primo giorno del mese dopo quello di ``value``."""
    day = _day(value)
    # 32 giorni dopo il primo del mese si è sempre nel mese dopo, mai in quello
    # ancora successivo.
    return (day.replace(day=1) + timedelta(days=32)).replace(day=1)


def fifteenth_of_next_month(day: date) -> date:
    """Il 15 del mese successivo a quello di ``day``."""
    return _next_month(day).replace(day=15)


def immediate_invoice_deadline(performed_on: date) -> date:
    """L'ultimo giorno utile per la fattura immediata di un'operazione.

    ``performed_on`` è il giorno in cui l'operazione si considera effettuata
    (art. 24 del testo unico, già art. 6 DPR 633/72): per i beni mobili la
    consegna o la spedizione, per un servizio il pagamento.
    """
    return _day(performed_on) + timedelta(days=IMMEDIATE_INVOICE_DAYS)


def deferred_invoice_deadline(delivered_on: date) -> date:
    """L'ultimo giorno utile per la fattura differita (TD24) di una consegna con DDT.

    Il 15 del mese successivo a quello della consegna. Vale per tutte le
    consegne del mese: basta una data qualunque del mese.
    """
    return fifteenth_of_next_month(delivered_on)


def triangular_invoice_deadline(delivered_on: date) -> date:
    """L'ultimo giorno utile per la fattura differita triangolare (TD25).

    La fine del mese successivo a quello della consegna o spedizione, non il 15.
    """
    following = _next_month(delivered_on)
    return following.replace(day=monthrange(following.year, following.month)[1])


def takings_transmission_deadline(day: date) -> date:
    """L'ultimo giorno utile per trasmettere i corrispettivi di ``day``.

    Dodici giorni dall'operazione. La memorizzazione resta di ogni giorno, e il
    termine della liquidazione non cambia. Un registratore collegato trasmette
    da sé alla chiusura: il termine serve quando la rete o il registratore si
    fermano.
    """
    return _day(day) + timedelta(days=TAKINGS_TRANSMISSION_DAYS)


def _law(document_date: date, suffix: str) -> str:
    if _day(document_date) >= TESTO_UNICO_IVA_FROM:
        return f"art. 72 c.4{suffix} D.Lgs. 10/2026"
    return f"art. 21 c.4{suffix} DPR 633/72"


def immediate_invoice_law(document_date: date) -> str:
    """La norma dei dodici giorni, come si cita su un documento di quella data."""
    return _law(document_date, "")


def deferred_invoice_law(document_date: date) -> str:
    """La norma della fattura differita (TD24) per un documento di quella data."""
    return _law(document_date, " lett. a")


def triangular_invoice_law(document_date: date) -> str:
    """La norma della differita triangolare (TD25) per un documento di quella data."""
    return _law(document_date, " lett. b")


def takings_transmission_law(day: date) -> str:
    """La norma dei dodici giorni per i corrispettivi di quel giorno."""
    if _day(day) >= TESTO_UNICO_IVA_FROM:
        return "art. 82 c.9 D.Lgs. 10/2026"
    return "art. 2 c.6-ter D.Lgs. 127/2015"

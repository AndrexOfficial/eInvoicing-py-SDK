"""Le note di variazione: perché una nota di credito o di debito cambia una fattura.

Una nota di credito con l'IVA non è sempre una nota di credito che può stornare
l'IVA. Dipende dal **motivo**, e il motivo non sta in nessun elemento del
tracciato: lo sa solo chi la emette. Qui il motivo diventa un dato
(:class:`VariationReason`, sul campo ``Invoice.variation``), e da quel dato
:meth:`~einvoice.models.Invoice.check` ricava i rilievi che la legge permette di
ricavare. Non blocca mai: la nota resta un documento valido per SdI anche quando
l'IVA stornata non è detraibile, e solo il commercialista sa se c'è una
ragione.

**Fonte.** Art. 26 DPR 633/72 fino al 31 dicembre 2026; dal 1° gennaio 2027 lo
stesso testo è l'art. 92 del testo unico IVA (D.Lgs. 19 gennaio 2026, n. 10,
che all'art. 171 dice «Le disposizioni del presente testo unico si applicano a
decorrere dal 1° gennaio 2027»). Letto su Normattiva l'8 dicembre 2026: l'art.
92 si dichiara trasposizione dell'art. 26 e ne riprende i commi.

* comma 1 (art. 92 c.1): la variazione **in aumento** è sempre dovuta, per
  qualsiasi motivo — è la nota di debito;
* comma 2 (art. 92 c.2): la variazione **in diminuzione** dà diritto a
  detrarre l'IVA se l'operazione viene meno o si riduce per nullità,
  annullamento, revoca, risoluzione, rescissione e simili, o per abbuoni e
  sconti previsti contrattualmente;
* comma 3 (art. 92 c.3): la stessa facoltà **non si applica dopo un anno**
  dall'effettuazione dell'operazione se gli eventi dipendono da sopravvenuto
  accordo fra le parti, e — entro lo stesso anno — vale anche per la rettifica
  di inesattezze della fatturazione che abbiano fatto applicare l'art. 21 c.7
  (dal 2027 art. 72 c.9: l'imposta indicata in eccesso);
* comma 3-bis (art. 92 c.4): vale anche per il **mancato pagamento**, a partire
  dalla data in cui il cessionario è assoggettato a una procedura concorsuale
  (lett. a) o a causa di procedure esecutive individuali rimaste infruttuose
  (lett. b);
* comma 5 (art. 92 c.5): il cessionario registra la variazione, **salvo** nelle
  procedure concorsuali.

Quello che il pacchetto ne ricava, con i codici dei rilievi:

* ``variation_after_one_year`` — una nota di credito per sopravvenuto accordo o
  per inesattezza, con IVA, datata oltre un anno dalla fattura collegata;
* ``variation_before_event`` — una nota per mancato pagamento datata prima
  della procedura (concorsuale o esecutiva) indicata in
  ``Invoice.variation_event_date``;
* ``variation_direction`` — un motivo di riduzione su una nota di debito, o
  l'aumento su una nota di credito;
* ``variation_not_a_correction`` — un motivo su un documento che non rettifica
  niente.

**Il termine dell'anno si misura dalla data della fattura collegata**, non
dall'effettuazione dell'operazione, che il documento non porta: per una
fattura immediata coincidono, per una differita la fattura viene dopo. Partire
dalla fattura sposta in avanti la scadenza, quindi il rilievo può tacere su un
caso al limite ma non scatta mai su una nota ancora nei termini.

Non codificato, e lasciato al chiamante: il termine ultimo per esercitare la
detrazione (art. 19 DPR 633/72, dal 2027 art. 56 del testo unico), che dipende
dalla dichiarazione annuale dell'anno dell'evento, e cosa scrivere sulla nota
oltre l'anno (la legge toglie la detrazione, non dice quale natura dare alla
nota).
"""
from __future__ import annotations

from datetime import date
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from .models import Advisory, Invoice

__all__ = ["VariationReason", "VARIATIONS_VERIFIED_AS_OF", "variation_advisories",
           "one_year_after"]

#: Quando le regole di questo modulo sono state rilette sulla fonte.
VARIATIONS_VERIFIED_AS_OF = date(2026, 12, 8)


class VariationReason(str, Enum):
    """Il motivo di una nota di variazione, nelle parole dell'art. 26.

    I valori sono stabili (finiscono in un database): l'etichetta per una
    persona sta nel catalogo, chiave ``variation_reason.<valore>``.
    """

    #: Dichiarazione di nullità del contratto (c.2).
    NULLITY = "nullity"
    #: Annullamento (c.2).
    ANNULMENT = "annulment"
    #: Revoca (c.2).
    REVOCATION = "revocation"
    #: Risoluzione, per esempio per inadempimento o con un reso (c.2).
    TERMINATION = "termination"
    #: Rescissione «e simili» (c.2).
    RESCISSION = "rescission"
    #: Abbuoni o sconti previsti dal contratto (c.2).
    CONTRACTUAL_DISCOUNT = "contractual_discount"
    #: Sopravvenuto accordo fra le parti: entro un anno dall'operazione (c.3).
    LATER_AGREEMENT = "later_agreement"
    #: Rettifica di inesattezze della fatturazione, IVA indicata in eccesso:
    #: entro un anno (c.3).
    INVOICING_ERROR = "invoicing_error"
    #: Mancato pagamento: cessionario assoggettato a procedura concorsuale
    #: (c.3-bis lett. a). Il cessionario non registra la variazione (c.5).
    INSOLVENCY = "insolvency"
    #: Mancato pagamento: procedure esecutive individuali infruttuose
    #: (c.3-bis lett. b).
    FAILED_ENFORCEMENT = "failed_enforcement"
    #: Variazione in aumento, per qualsiasi motivo (c.1): la nota di debito.
    INCREASE = "increase"

    @property
    def reduces(self) -> bool:
        """La variazione riduce l'imponibile o l'imposta (nota di credito)."""
        return self is not VariationReason.INCREASE

    @property
    def within_one_year(self) -> bool:
        """La detrazione dell'IVA stornata vale solo entro un anno (c.3)."""
        return self in (VariationReason.LATER_AGREEMENT, VariationReason.INVOICING_ERROR)

    @property
    def unpaid(self) -> bool:
        """Il motivo è il mancato pagamento: conta da quando (c.3-bis)."""
        return self in (VariationReason.INSOLVENCY, VariationReason.FAILED_ENFORCEMENT)

    @property
    def buyer_registers(self) -> bool:
        """Il cessionario deve registrare la variazione (c.5): non nelle
        procedure concorsuali."""
        return self is not VariationReason.INSOLVENCY

    @property
    def legal_reference(self) -> str:
        """Il comma che regge il motivo, nelle due numerazioni."""
        if self is VariationReason.INCREASE:
            return "art. 26 c.1 DPR 633/72 (dal 2027 art. 92 c.1 TU IVA)"
        if self.within_one_year:
            return "art. 26 c.3 DPR 633/72 (dal 2027 art. 92 c.3 TU IVA)"
        if self is VariationReason.INSOLVENCY:
            return "art. 26 c.3-bis lett. a DPR 633/72 (dal 2027 art. 92 c.4 lett. a TU IVA)"
        if self is VariationReason.FAILED_ENFORCEMENT:
            return "art. 26 c.3-bis lett. b DPR 633/72 (dal 2027 art. 92 c.4 lett. b TU IVA)"
        return "art. 26 c.2 DPR 633/72 (dal 2027 art. 92 c.2 TU IVA)"


def one_year_after(day: date) -> date:
    """Lo stesso giorno dell'anno dopo; il 29 febbraio diventa il 28."""
    try:
        return day.replace(year=day.year + 1)
    except ValueError:
        return day.replace(year=day.year + 1, day=28)


def _carries_vat(invoice: Invoice) -> bool:
    return any(ln.vat_rate > 0 for ln in invoice.lines) or any(
        fund.vat_rate > 0 for fund in invoice.funds)


def variation_advisories(invoice: Invoice) -> list[Advisory]:
    """I rilievi dell'art. 26 per un documento con ``variation`` impostato.

    Vuoto quando il motivo non c'è: il campo è facoltativo, e una nota senza
    motivo non è una nota sbagliata.
    """
    from .models import Advisory

    reason = invoice.variation
    if reason is None:
        return []
    out: list[Advisory] = []
    doc = invoice.document_type
    # Le integrazioni del cessionario (TD16-TD20 e simili) con importi
    # negativi valgono come nota di variazione (Guida alla compilazione
    # v1.10, TD04 e TD05): anche lì il motivo ha senso.
    corrects = doc.corrects_an_earlier_document or invoice.issued_by_buyer
    if not corrects:
        out.append(Advisory(
            "variation_not_a_correction",
            f"Motivo di variazione «{reason.value}» su un documento {doc.value}, che non "
            "rettifica una fattura: il motivo dell'art. 26 si indica su una nota di credito "
            "o di debito."))
        return out
    if doc.is_debit_note and reason.reduces:
        out.append(Advisory(
            "variation_direction",
            f"Nota di debito con un motivo che riduce l'operazione ({reason.value}, "
            f"{reason.legal_reference}): la variazione in diminuzione si documenta con una "
            "nota di credito."))
    if doc.is_credit_note and not reason.reduces:
        out.append(Advisory(
            "variation_direction",
            "Nota di credito con motivo «variazione in aumento»: l'aumento dell'imponibile "
            "o dell'imposta si documenta con una nota di debito (art. 26 c.1 DPR 633/72)."))

    # With several linked invoices the most recent one sets the limit: the
    # finding must never fire on a note that is still within the year for
    # some of what it corrects.
    linked = sorted(r.date for r in invoice.references if r.kind == "invoice" and r.date)
    if reason.reduces and reason.within_one_year and linked and _carries_vat(invoice):
        limit = one_year_after(linked[-1])
        if invoice.date > limit:
            out.append(Advisory(
                "variation_after_one_year",
                f"Nota del {invoice.date:%d/%m/%Y} per {reason.value} con IVA, oltre un anno "
                f"dalla fattura del {linked[-1]:%d/%m/%Y} (termine {limit:%d/%m/%Y}): per "
                f"questo motivo la detrazione dell'IVA stornata non spetta dopo l'anno "
                f"({reason.legal_reference}). Verificare il motivo o emettere la nota "
                "senza IVA."))
    if reason.unpaid and invoice.variation_event_date is not None \
            and invoice.date < invoice.variation_event_date:
        out.append(Advisory(
            "variation_before_event",
            f"Nota del {invoice.date:%d/%m/%Y} per mancato pagamento, anteriore alla "
            f"procedura del {invoice.variation_event_date:%d/%m/%Y}: la variazione si può "
            f"emettere solo da quella data ({reason.legal_reference})."))
    return out

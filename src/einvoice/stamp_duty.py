"""L'imposta di bollo sulle fatture elettroniche: quando è dovuta, e perché.

Una fattura che non applica l'IVA paga 2 euro di bollo quando supera 77,47
euro. Sulla fattura elettronica il bollo si dichiara con ``BolloVirtuale`` =
``SI`` (``DatiBollo``) e si versa ogni trimestre con F24 (art. 6 DM 17 giugno
2014). L'Agenzia delle Entrate controlla da sé: ogni trimestre mette a
disposizione due elenchi, **A** (le fatture con ``BolloVirtuale``: non
modificabile, si pagano 2 euro ciascuna qualunque sia ``ImportoBollo``) e **B**
(le fatture che secondo lei lo dovevano avere e non l'hanno: modificabile entro
la fine del mese successivo al trimestre).

**Fonte**: Agenzia delle Entrate, guida «L'imposta di bollo sulle fatture
elettroniche», aggiornata a giugno 2026, capitolo 2 (letta l'8 dicembre 2026).
I criteri con cui l'Agenzia compone l'elenco B sono gli unici scritti per
esteso in una fonte primaria, e questo modulo li applica alla lettera:

* la somma degli importi ``PrezzoTotale`` (della fattura semplificata,
  ``Importo``) è maggiore di **77,47 euro**;
* almeno una riga ha natura **N2.1, N2.2, N3.5, N3.6 o N4**;
* nessuna riga porta in ``AltriDatiGestionali`` uno dei codici di esclusione
  **NB1** (documento assicurativo), **NB2** (terzo settore), **NB3** (banca e
  correntista) — e il blocco esiste solo nella fattura ordinaria;
* il tipo documento non è **TD16, TD17, TD18, TD19, TD28**;
* il regime fiscale del cedente non è **RF05–RF11**;
* il codice destinatario non è **XXXXXXX** (documenti verso operatori esteri).

**RF21** (forfetario di ODV e APS, art. 86 D.Lgs. 117/2017, dall'11 gennaio
2027) è valutato come RF19: l'esclusione riguarda solo RF05–RF11, e fino a RF21
quegli enti emettevano proprio con RF19 e natura N2.2 «nelle more
dell'introduzione di un nuovo Regime Fiscale ad hoc» (FAQ dell'Agenzia
«Compilazione della fattura elettronica», letta l'8 dicembre 2026). Nessuna fonte
dell'Agenzia letta qui aggiunge RF21 alle esclusioni; l'esenzione degli enti del
Terzo settore (art. 82 c.5 D.Lgs. 117/2017) si dichiara con **NB2**.

Il bollo è di **2 euro** per fattura; l'Agenzia dice che ``ImportoBollo`` «non è
rilevante».

**Cosa il modulo non decide.** I criteri dell'elenco B dicono che cosa
l'Agenzia aggiunge d'ufficio, non tutto ciò che la legge assoggetta. Restano al
chiamante, e :class:`StampDutyAssessment` lo dice con ``due = None``:

* le fatture verso operatori esteri (``XXXXXXX``): l'Agenzia non le integra, ma
  se il bollo è dichiarato le mette nell'elenco A;
* le fatture **miste** (righe con IVA e righe senza) in cui la somma di tutte
  le righe supera 77,47 euro e quella delle sole righe senza IVA no: l'Agenzia
  le mette nell'elenco B, e chi ritiene il bollo non dovuto lo toglie;
* le nature fuori dall'elenco (N1, N3.1–N3.4, N5, N6.x, N7): l'Agenzia non le
  integra, e la presenza del bollo non è un rilievo.

Il riaddebito del bollo al cliente è una riga in più: la sua natura IVA la
sceglie il chiamante (``recharge_nature``), perché nessuna fonte primaria
riletta qui la fissa.

**Il bollo non è un importo del cliente.** ``Invoice.stamp_duty`` dichiara
l'assolvimento («BolloVirtuale: indica l'assolvimento dell'imposta di bollo ai
sensi del decreto MEF 17 giugno 2014», specifiche tecniche FatturaPA 1.10,
Allegato A) e non cambia i totali: ``ImportoTotaleDocumento`` è il totale
«comprensivo di imposta a debito del cessionario/committente», e il bollo lo
versa chi emette (elenco A). Il cliente lo paga solo se gli viene riaddebitato,
e allora è una riga del documento, contata una volta come ogni riga: 100 euro
esenti fanno 100,00 senza riaddebito e 102,00 con. Fino alla 0.12.0 il totale
sommava ``stamp_duty`` sempre, e con la riga di riaddebito lo sommava due volte.

Non c'è un modo di riaddebitarlo **senza** riga, ed è una scelta: in EN 16931
un importo a carico del compratore è una riga o una maggiorazione di documento
con la sua categoria IVA (BG-21, BT-95), e la CIUS-IT vuole che la maggiorazione
che segna il bollo valga zero (sotto); in FatturaPA sarebbe un importo nel
totale che nessun riepilogo spiega. Con un solo modo, sommarlo due volte non è
possibile. Chi riceve un FatturaPA di un altro programma che lo riaddebita così
(totale dichiarato = riepiloghi + ``ImportoBollo``) lo vede dichiarato per quello
che è da :func:`einvoice.parsing.compare_declared_totals`
(``stamp_duty_recharged``), non come un errore di calcolo.

**In UBL e CII** il bollo è il segno che prevede la CIUS-IT: una maggiorazione di
documento di importo **zero** con codice ``SAE``, motivo ``BOLLO`` e categoria
``Z`` (regola BR-IT-DC-480); nella nota di credito uno sconto di documento di
importo zero con codice ``95`` e motivo ``BOLLO``, che la mappatura AgID rilegge
come ``BolloVirtuale`` (Agenzia delle Entrate, «Regole tecniche relative alla
gestione delle fatture europee» v2.7 del 20 novembre 2026, Appendice 2 e
Appendice 4, campi 2.1.1.6.1 e 2.1.1.6.2, lette l'8 dicembre 2026). Sempre in
``Z``: dalla 0.12.1 nessuna natura è in categoria ``O`` (Appendice 5.1), quindi
il riepilogo ``Z`` a zero non incontra mai la categoria che EN 16931 vuole sola
(BR-O-11).

**Dal 1° gennaio 2027** il DPR 642/1972 è sostituito dal testo unico
dell'imposta di registro e degli altri tributi indiretti (D.Lgs. 1 agosto
2025, n. 123): Normattiva mostra l'art. 1 del DPR «abrogato» in quella data.
Importi e criteri di questo modulo vengono dalla guida dell'Agenzia, datata, e
vanno riletti quando l'Agenzia la aggiorna (:data:`STAMP_DUTY_VERIFIED_AS_OF`).

    from einvoice.stamp_duty import assess_stamp_duty, apply_stamp_duty

    assess_stamp_duty(invoice).due            # True / False / None
    invoice = apply_stamp_duty(invoice)       # DatiBollo, se dovuto
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING

from .enums import VatNature
from .models import LineItem, ManagementData
from .money import D, q2

if TYPE_CHECKING:  # pragma: no cover
    from .models import Advisory, Invoice

__all__ = [
    "STAMP_DUTY_AMOUNT", "STAMP_DUTY_THRESHOLD", "STAMP_DUTY_NATURES",
    "STAMP_DUTY_EXCLUDED_TYPES", "STAMP_DUTY_EXCLUDED_REGIMES", "STAMP_DUTY_VERIFIED_AS_OF",
    "STAMP_DUTY_CHARGE_REASON_CODE", "STAMP_DUTY_CREDIT_NOTE_REASON_CODE",
    "STAMP_DUTY_REASON", "StampDutyExemption", "StampDutyAssessment", "assess_stamp_duty",
    "apply_stamp_duty", "stamp_duty_advisories", "en16931_stamp_duty_mark",
    "is_en16931_stamp_duty_mark",
]

#: Quando i criteri sono stati riletti sulla guida dell'Agenzia (giugno 2026).
STAMP_DUTY_VERIFIED_AS_OF = date(2026, 12, 8)
#: L'importo dovuto per ogni fattura soggetta.
STAMP_DUTY_AMOUNT = Decimal("2.00")
#: La soglia: il bollo è dovuto sopra (strettamente) questo importo.
STAMP_DUTY_THRESHOLD = Decimal("77.47")
#: Le nature che fanno scattare il bollo nei criteri dell'Agenzia.
STAMP_DUTY_NATURES = frozenset({
    VatNature.NOT_SUBJECT_ART7,                # N2.1
    VatNature.NOT_SUBJECT,                     # N2.2
    VatNature.NOT_TAXABLE_DECLARATION_INTENT,  # N3.5
    VatNature.NOT_TAXABLE_OTHER,               # N3.6
    VatNature.EXEMPT,                          # N4
})
#: I tipi documento che l'Agenzia esclude: le integrazioni e TD28.
STAMP_DUTY_EXCLUDED_TYPES = frozenset({"TD16", "TD17", "TD18", "TD19", "TD28"})
#: I regimi speciali «monofase» e simili che l'Agenzia esclude.
STAMP_DUTY_EXCLUDED_REGIMES = frozenset({f"RF{n:02d}" for n in range(5, 12)})

#: Il segno del bollo in UBL e CII (CIUS-IT, Regole tecniche v2.7 del 20/11/2026,
#: BR-IT-DC-480): BT-105, il codice della maggiorazione di documento (UNCL 7161
#: «stamp duty»), con BT-104 :data:`STAMP_DUTY_REASON` e importo BT-99 zero.
STAMP_DUTY_CHARGE_REASON_CODE = "SAE"
#: Nella nota di credito la mappatura AgID (2.1.1.6.1) legge il bollo da uno
#: sconto di documento con questo codice BT-98 (UNCL 5189).
STAMP_DUTY_CREDIT_NOTE_REASON_CODE = "95"
#: BT-104 / BT-97, il motivo scritto accanto al codice.
STAMP_DUTY_REASON = "BOLLO"


class StampDutyExemption(str, Enum):
    """I codici ``TipoDato`` con cui una riga dichiara che il bollo non è
    dovuto «per specifica disposizione normativa» (specifiche tecniche 1.9.1,
    2.2.1.16.1; guida dell'Agenzia, giugno 2026)."""

    #: Documento assicurativo: il bollo è assorbito nell'imposta sulle assicurazioni.
    INSURANCE = "NB1"
    #: Documento emesso da un ente del terzo settore.
    THIRD_SECTOR = "NB2"
    #: Fra banca e cliente correntista: assorbito nel bollo sull'estratto conto.
    BANK_ACCOUNT = "NB3"

    def as_management_data(self) -> ManagementData:
        return ManagementData(self.value)


_EXEMPTION_CODES = frozenset(e.value for e in StampDutyExemption)


@dataclass(frozen=True)
class StampDutyAssessment:
    """Il bollo di una fattura secondo i criteri dell'Agenzia.

    ``due``: ``True`` dovuto, ``False`` non dovuto, ``None`` non deciso qui (il
    chiamante sceglie: vedi il modulo). ``reason`` è un codice stabile:
    ``due``, ``below_threshold``, ``no_qualifying_nature``, ``exemption_code``,
    ``excluded_document_type``, ``excluded_regime``, ``foreign_recipient``,
    ``mixed_below_threshold``.
    """

    due: bool | None
    reason: str
    #: Somma degli importi di riga come li scrive il file (``PrezzoTotale``,
    #: o ``Importo`` nella semplificata): ciò che l'Agenzia confronta con la soglia.
    total_base: Decimal
    #: Somma delle sole righe con una natura che fa scattare il bollo.
    exempt_base: Decimal
    #: L'Agenzia metterebbe la fattura nell'elenco B se il bollo mancasse.
    agency_lists: bool
    message: str

    @property
    def amount(self) -> Decimal:
        return STAMP_DUTY_AMOUNT if self.due else Decimal("0.00")


def _written_amounts(invoice: Invoice) -> list[tuple[Decimal, VatNature | None]]:
    """Ogni importo di riga come lo scrive il renderer FatturaPA, con la sua natura.

    Lo sconto o la maggiorazione di documento è una riga anche lei (SC/AC). Nella
    semplificata l'importo è IVA inclusa: il totale per aliquota viene dal
    riepilogo, come lo scrive il renderer.
    """
    entries: list[tuple[Decimal, VatNature | None]] = [(ln.total, ln.nature)
                                                       for ln in invoice.lines]
    for ac in invoice.allowances_charges:
        entries.append((ac.signed, invoice.allowance_bucket(ac)[1]))
    if not invoice.document_type.is_simplified:
        return entries
    gross: list[tuple[Decimal, VatNature | None]] = [
        (vs.taxable + vs.tax, vs.nature) for vs in invoice.vat_summary()]
    if invoice.rounding and gross:
        amount, nature = gross[-1]
        gross[-1] = (amount + D(invoice.rounding), nature)
    return gross


def assess_stamp_duty(invoice: Invoice) -> StampDutyAssessment:
    """Se la fattura deve portare il bollo, con il perché.

    Vale anche per le note di credito: i criteri dell'Agenzia non le escludono.
    """
    entries = _written_amounts(invoice)
    total = q2(sum((amount for amount, _n in entries), Decimal("0")))
    exempt = q2(sum((amount for amount, nature in entries if nature in STAMP_DUTY_NATURES),
                    Decimal("0")))
    qualifying = [ln for ln in invoice.lines if ln.nature in STAMP_DUTY_NATURES]
    doc_type = invoice.document_type.value
    regime = invoice.seller.tax_regime
    threshold = STAMP_DUTY_THRESHOLD

    def verdict(due: bool | None, reason: str, message: str, *,
                lists: bool = False) -> StampDutyAssessment:
        return StampDutyAssessment(due, reason, total, exempt, lists, message)

    if doc_type in STAMP_DUTY_EXCLUDED_TYPES:
        return verdict(False, "excluded_document_type",
                       f"{doc_type}: le integrazioni del cessionario sono escluse dal bollo.")
    if regime in STAMP_DUTY_EXCLUDED_REGIMES:
        return verdict(False, "excluded_regime",
                       f"Regime fiscale {regime}: escluso dai criteri dell'Agenzia.")
    if not qualifying:
        return verdict(False, "no_qualifying_nature",
                       "Nessuna riga non soggetta, non imponibile N3.5/N3.6 o esente: "
                       "il bollo non scatta.")
    if any(d.kind.strip().upper() in _EXEMPTION_CODES
           for ln in invoice.lines for d in ln.management_data):
        return verdict(False, "exemption_code",
                       "Una riga dichiara il bollo non dovuto (NB1, NB2 o NB3).")
    if total <= threshold:
        return verdict(False, "below_threshold",
                       f"Importo {total} non superiore a {threshold} euro.")
    code, _pec = invoice.resolved_recipient()
    if code == "XXXXXXX":
        return verdict(None, "foreign_recipient",
                       "Destinatario estero (XXXXXXX): l'Agenzia non integra il bollo su "
                       "questi documenti; se dovuto, va dichiarato.")
    if exempt <= threshold:
        return verdict(None, "mixed_below_threshold",
                       f"Fattura mista: {total} in tutto, ma le sole righe senza IVA "
                       f"fanno {exempt}, non oltre {threshold} euro. L'Agenzia la mette "
                       "nell'elenco B; decidere se il bollo è dovuto.", lists=True)
    return verdict(True, "due",
                   f"Righe senza IVA per {exempt} euro, oltre {threshold}: bollo di "
                   f"{STAMP_DUTY_AMOUNT} euro.", lists=True)


def apply_stamp_duty(invoice: Invoice, *, recharge_nature: VatNature | None = None,
                     recharge_description: str | None = None,
                     undecided: bool = False) -> Invoice:
    """Una copia di ``invoice`` col bollo, se è dovuto.

    Il bollo dichiarato (``DatiBollo``) non cambia i totali: lo versa chi
    emette. ``undecided=True`` lo applica anche quando :func:`assess_stamp_duty`
    non decide (``due is None``). Con ``recharge_nature`` il bollo è anche
    addebitato al cliente con una riga di 2 euro ad aliquota 0 e quella natura
    (la sceglie il chiamante), ed è quella riga, una volta sola, a portarlo nel
    totale: 100 euro esenti diventano 102,00. Una fattura che ha già il bollo
    torna com'è, senza una seconda riga.
    """
    out = copy.deepcopy(invoice)
    if out.stamp_duty:
        return out
    verdict = assess_stamp_duty(invoice)
    if not (verdict.due or (undecided and verdict.due is None)):
        return out
    out.stamp_duty = STAMP_DUTY_AMOUNT
    if recharge_nature is not None:
        from .i18n import locale_for_country, translate

        description = recharge_description or translate(
            "stamp_duty.recharge", locale_for_country(out.seller.country_code))
        out.lines.append(LineItem(description, Decimal("1"), STAMP_DUTY_AMOUNT,
                                  Decimal("0"), nature=recharge_nature))
    return out


def en16931_stamp_duty_mark(invoice: Invoice) -> tuple[bool, str] | None:
    """``(is_charge, reason_code)`` del segno CIUS-IT del bollo, o ``None``.

    Il segno è un importo **zero** con motivo :data:`STAMP_DUTY_REASON`: dice
    che il bollo è assolto e non tocca i totali. Una maggiorazione ``SAE`` sulla
    fattura, uno sconto ``95`` sulla nota di credito, come li rilegge la
    mappatura AgID (vedi il modulo).
    """
    if not invoice.stamp_duty:
        return None
    if invoice.document_type.is_credit_note:
        return False, STAMP_DUTY_CREDIT_NOTE_REASON_CODE
    return True, STAMP_DUTY_CHARGE_REASON_CODE


def is_en16931_stamp_duty_mark(reason_code: str | None, reason: str | None) -> bool:
    """Se uno sconto o una maggiorazione di documento UBL/CII segna il bollo.

    ``SAE`` basta: è il codice UNCL 7161 dell'imposta di bollo. ``95`` vuol dire
    «sconto» e basta, quindi segna il bollo solo con il motivo ``BOLLO`` accanto:
    uno sconto vero con quel codice resta uno sconto.
    """
    code = (reason_code or "").strip().upper()
    if code == STAMP_DUTY_CHARGE_REASON_CODE:
        return True
    return (code == STAMP_DUTY_CREDIT_NOTE_REASON_CODE
            and (reason or "").strip().upper() == STAMP_DUTY_REASON)


def stamp_duty_advisories(invoice: Invoice) -> list[Advisory]:
    """I rilievi sul bollo di un documento italiano."""
    from .models import Advisory

    verdict = assess_stamp_duty(invoice)
    out: list[Advisory] = []
    declared = bool(invoice.stamp_duty)
    if verdict.due and not declared:
        out.append(Advisory(
            "stamp_duty_missing",
            f"Imposta di bollo dovuta e non indicata: {verdict.message} Senza DatiBollo "
            "l'Agenzia la aggiunge d'ufficio (elenco B) e va comunque versata."))
    elif verdict.due is None and verdict.agency_lists and not declared:
        out.append(Advisory(
            "stamp_duty_listed_by_agency",
            f"{verdict.message} Se il bollo non è dovuto, toglierla dall'elenco B entro "
            "la fine del mese successivo al trimestre."))
    if declared and verdict.due is False:
        out.append(Advisory(
            "stamp_duty_not_due",
            f"Bollo indicato ma non dovuto: {verdict.message} Una fattura con "
            "BolloVirtuale finisce nell'elenco A, che non è modificabile: si pagano "
            f"{STAMP_DUTY_AMOUNT} euro."))
    if declared and D(invoice.stamp_duty) != STAMP_DUTY_AMOUNT:
        out.append(Advisory(
            "stamp_duty_amount",
            f"Importo del bollo {invoice.stamp_duty}: l'imposta sulle fatture elettroniche "
            f"è di {STAMP_DUTY_AMOUNT} euro, e l'Agenzia conta quella qualunque sia "
            "l'importo indicato."))
    return out

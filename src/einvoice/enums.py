"""Shared enumerations and code lists.

Country-neutral where possible; IT-specific value lists carry helpers to map
onto the European code lists (UNCL) used by UBL / EN 16931.
"""
from __future__ import annotations

from datetime import date
from enum import Enum


class TransmissionFormat(str, Enum):
    """FormatoTrasmissione: verso un privato o verso la Pubblica Amministrazione."""

    PRIVATE = "FPR12"          # FatturaPA B2B/B2C
    PA = "FPA12"               # FatturaPA Pubblica Amministrazione


#: Dal 1° gennaio 2027 il DPR 633/72 è sostituito dal testo unico IVA: «Le
#: disposizioni del presente testo unico si applicano a decorrere dal 1° gennaio
#: 2027» (D.Lgs. 19 gennaio 2026, n. 10, allegato, art. 171; l'art. 170 abroga
#: gli articoli del DPR dalla stessa data). Normattiva, verificato l'08/12/2026.
TESTO_UNICO_IVA_FROM = date(2027, 1, 1)


#: ``RegimeFiscale`` ammessi dallo schema 1.2.3 (specifiche 1.9 e 1.9.1): RF03
#: è stato ritirato con le specifiche 1.2.2; RF20 (regime transfrontaliero di
#: franchigia IVA, dir. UE 2020/285) è stato aggiunto dalle specifiche 1.9, in
#: vigore dal 1° aprile 2025.
REGIMI_FISCALI_1_2_3 = frozenset(
    {"RF01", "RF02"}
    | {f"RF{n:02d}" for n in range(4, 20)}
    | {"RF20"}
)

#: Tutti i ``RegimeFiscale`` che il pacchetto conosce: quelli dello schema
#: 1.2.4 (specifiche 1.10, utilizzabili dall'11 gennaio 2027), che aggiunge
#: **RF21**, «Regime forfetario di cui all'art. 86 del Decreto Legislativo n.
#: 117 del 3 luglio 2017» (il forfetario delle organizzazioni di volontariato e
#: delle associazioni di promozione sociale). RF21 è nella lista perché è un
#: codice vero; lo schema in cui si scrive il file decide se si può usare
#: (:attr:`FatturaPASchema.tax_regimes`): prima dell'11/01/2027 SdI lo scarta.
REGIMI_FISCALI = REGIMI_FISCALI_1_2_3 | {"RF21"}


class FatturaPASchema(str, Enum):
    """The FatturaPA schema a file is written for.

    The file does not say which one: the root keeps ``versione="FPR12"`` (or
    ``FPA12``) and the namespace is the same. What changes is what SdI accepts
    on the day it **receives** the file — the format check is one of the
    controls SdI runs «per ogni file correttamente ricevuto» (specifiche 1.10,
    §1.6), at T0 — so the day that matters is the transmission, not the date of
    the document.

    * ``1.2.3`` — specifiche tecniche 1.9 (dal 1° aprile 2025) e 1.9.1 (dal 15
      maggio 2026); fattura semplificata FSM10 1.0.2.
    * ``1.2.4`` — specifiche tecniche 1.10, «utilizzabili dall'11 gennaio 2027»;
      fattura semplificata FSM10 1.0.3. Against 1.2.3 it only rewrites the
      descriptions (the references move to the testi unici) and adds the
      regime RF21; the simplified schema also drops an unused ``Art73Type``.
      No new error code: the list in Appendice 1 is the same 65 codes.

    1.2.4 accepts every file 1.2.3 accepts, so from 11 January 2027 a file
    written for 1.2.3 is still valid; before that day a file that uses what
    1.2.4 adds (RF21) is discarded with ``00200``. Sources (downloaded and
    compared on 08/12/2026): agenziaentrate.gov.it, «Specifiche tecniche
    versione 1.10 utilizzabili dall'11 gennaio 2027»; fatturapa.gov.it,
    «Documentazione valida dal 11 gennaio 2027» (same XSD files, byte for byte).
    """

    V1_2_3 = "1.2.3"
    V1_2_4 = "1.2.4"

    @property
    def specifications(self) -> str:
        """The version of the *specifiche tecniche* that publishes this schema."""
        return {"1.2.3": "1.9.1", "1.2.4": "1.10"}[self.value]

    @property
    def simplified_version(self) -> str:
        """The FSM10 schema published with it (fattura semplificata)."""
        return {"1.2.3": "1.0.2", "1.2.4": "1.0.3"}[self.value]

    @property
    def usable_from(self) -> date:
        """The first day SdI accepts files written for this schema."""
        return {"1.2.3": date(2025, 4, 1), "1.2.4": date(2027, 1, 11)}[self.value]

    @property
    def tax_regimes(self) -> frozenset[str]:
        """The ``RegimeFiscale`` values the schema's enumeration admits."""
        return REGIMI_FISCALI if self is FatturaPASchema.V1_2_4 else REGIMI_FISCALI_1_2_3

    @classmethod
    def for_transmission(cls, day: date) -> FatturaPASchema:
        """The newest schema SdI accepts on ``day``.

        Before 1 April 2025 SdI was on 1.2.2, which this package does not
        write: the answer is then 1.2.3, the oldest it knows.
        """
        return cls.V1_2_4 if day >= cls.V1_2_4.usable_from else cls.V1_2_3


class DocumentType(str, Enum):
    """Italian ``TipoDocumento`` (specifiche tecniche 1.9, schema 1.2.3:
    complete list TD01–TD09 + TD16–TD29 — unchanged by the specifiche 1.10,
    schema 1.2.4, which only rewrite the descriptions); ``.uncl1001`` maps to
    the EN 16931 type code (UNCL 1001) used by UBL/CII.

    Mapping rationale: 380 (commercial invoice) for ordinary invoices,
    self-invoices and the TD16–TD19 "integrazioni" (which on the EU side are
    plain invoices issued by the buyer); 381 for credit notes (TD04);
    383 for debit notes (TD05); 386 for prepayment invoices (TD02/TD03).
    """

    INVOICE = "TD01"                       # fattura
    ADVANCE = "TD02"                       # acconto/anticipo su fattura
    ADVANCE_FEE = "TD03"                   # acconto/anticipo su parcella
    CREDIT_NOTE = "TD04"                   # nota di credito
    DEBIT_NOTE = "TD05"                    # nota di debito
    FEE = "TD06"                           # parcella
    SIMPLIFIED_INVOICE = "TD07"            # fattura semplificata
    SIMPLIFIED_CREDIT_NOTE = "TD08"        # nota di credito semplificata
    SIMPLIFIED_DEBIT_NOTE = "TD09"         # nota di debito semplificata
    REVERSE_CHARGE_INTERNAL = "TD16"       # integrazione fattura reverse charge interno
    SELF_INVOICE = "TD16"                  # alias storico di REVERSE_CHARGE_INTERNAL
    SELF_INVOICE_FOREIGN_SERVICES = "TD17"  # integrazione/autofattura servizi dall'estero
    INTRA_EU_GOODS = "TD18"                # integrazione beni intracomunitari
    #: Integrazione/autofattura art. 17 c.2 DPR 633/72; dal 2027 «art. 64, comma 2,
    #: e art. 72, comma 5, del D.Lgs. 10/2026» (schema 1.2.4).
    SELF_INVOICE_ART17 = "TD19"
    SELF_INVOICE_REGULARIZATION = "TD20"   # autofattura regolarizzazione (art. 6 c.8 D.lgs 471/97)
    SELF_INVOICE_PLAFOND = "TD21"          # autofattura splafonamento
    VAT_WAREHOUSE_EXTRACTION = "TD22"      # estrazione beni da deposito IVA
    VAT_WAREHOUSE_EXTRACTION_VAT = "TD23"  # estrazione beni da deposito IVA con versamento IVA
    #: Fattura differita art. 21 c.4 lett. a DPR 633/72; dal 2027 art. 72 c.4 lett. a
    #: D.Lgs. 10/2026 (TD25: lett. b).
    DEFERRED_INVOICE = "TD24"
    DEFERRED_INVOICE_TRIANGULAR = "TD25"   # fattura differita art. 21 c.4 terzo periodo lett. b
    DEPRECIABLE_ASSETS = "TD26"            # beni ammortizzabili / passaggi interni (dal 2027 art. 63)
    SELF_CONSUMPTION = "TD27"              # autoconsumo / cessioni gratuite senza rivalsa
    SAN_MARINO_PURCHASE = "TD28"           # acquisti da San Marino con IVA (fattura cartacea)
    #: Comunicazione per omessa o irregolare fatturazione (art. 6 c.8 D.lgs.
    #: 471/97), introdotta dalle specifiche 1.9 (in vigore dal 1° aprile 2025):
    #: il cessionario che non riceve la fattura non emette più un'autofattura
    #: TD20, COMUNICA l'omissione all'Agenzia con questo tipo. Il cedente
    #: indicato è sempre italiano (controllo 00473).
    OMITTED_INVOICE_REPORT = "TD29"

    @property
    def is_simplified(self) -> bool:
        """Whether this is a type of the *simplified* invoice (art. 21-bis DPR
        633/72, from 2027 art. 73 D.Lgs. 10/2026): TD07, TD08, TD09. They live
        on a schema of their own (FSM10), identify the buyer by a tax id alone
        and are capped at 400 euro."""
        return self in (DocumentType.SIMPLIFIED_INVOICE,
                        DocumentType.SIMPLIFIED_CREDIT_NOTE,
                        DocumentType.SIMPLIFIED_DEBIT_NOTE)

    @property
    def uncl1001(self) -> str:
        special = {
            "TD02": "386",   # prepayment invoice
            "TD03": "386",   # prepayment invoice
            "TD04": "381",   # credit note
            "TD05": "383",   # debit note
            "TD08": "381",   # simplified credit note — still a credit note
            "TD09": "383",   # simplified debit note
        }
        return special.get(self.value, "380")  # commercial invoice / self-billed

    @property
    def is_credit_note(self) -> bool:
        """Whether the document REDUCES what the buyer owes.

        Load-bearing well beyond a label: UBL puts credit notes on a different
        root element with different line tags, so getting this wrong produces a
        document on the wrong schema entirely. The *simplified* credit note
        (TD08) counts — "simplified" describes how little the buyer has to be
        identified, not what the document does.
        """
        return self in (DocumentType.CREDIT_NOTE, DocumentType.SIMPLIFIED_CREDIT_NOTE)

    @property
    def is_debit_note(self) -> bool:
        """Whether the document INCREASES what the buyer owes.

        A debit note is not a credit note with the sign flipped: it stays on the
        Invoice root and carries UNCL 383. The distinction exists because both
        correct an earlier invoice, in opposite directions.
        """
        return self in (DocumentType.DEBIT_NOTE, DocumentType.SIMPLIFIED_DEBIT_NOTE)

    @property
    def corrects_an_earlier_document(self) -> bool:
        """True for credit and debit notes — the documents that only make sense
        with a reference to what they correct."""
        return self.is_credit_note or self.is_debit_note


class VatNature(str, Enum):
    """``Natura`` — required when the VAT rate is 0.

    Complete post-2021 list: the parent codes N2, N3 and N6 are no longer
    accepted by SdI, only the dotted sub-codes (plus N1, N4, N5, N7).

    ``.en16931_category`` (BT-118/BT-151) and ``.vatex_code`` (BT-121) follow
    the table the Agenzia delle Entrate publishes for this mapping («Regole
    tecniche relative alla gestione delle fatture europee» v2.7 del 20 novembre
    2026, Appendice 5.1, fatture domestiche; read on 8 December 2026):

    ======================  ====  ==============
    Natura                  cat.  BT-121
    ======================  ====  ==============
    N1                      Z     (none)
    N2.1, N2.2, N4, N5      E     VATEX-EU-132
    N3.1, N3.3, N3.4, N3.5  G     VATEX-EU-G
    N3.2, N3.6              K     VATEX-EU-IC
    N6.1–N6.9               AE    VATEX-EU-AE
    N7                      K     VATEX-EU-151
    ======================  ====  ==============

    No nature is "O". Up to 0.12.0 N1, N2.x and N7 were: a category EN 16931
    reserves to sellers without a VAT identifier (BR-O-02), and that the CIUS-IT
    does not accept at all (BT-151 «esclusivamente AE E S G K Z B»). The
    table writes the codes in lower case; the VATEX code list is upper case.
    """

    EXCLUDED = "N1"                        # escluse ex art. 15
    NOT_SUBJECT_ART7 = "N2.1"              # non soggette ad IVA artt. 7–7-septies
    NOT_SUBJECT = "N2.2"                   # non soggette — altri casi
    NOT_TAXABLE_EXPORT = "N3.1"            # non imponibili — esportazioni
    NOT_TAXABLE = "N3.2"                   # non imponibili — cessioni intracomunitarie
    NOT_TAXABLE_SAN_MARINO = "N3.3"        # non imponibili — cessioni verso San Marino
    NOT_TAXABLE_EXPORT_ASSIMILATED = "N3.4"  # non imponibili — operazioni assimilate
    NOT_TAXABLE_DECLARATION_INTENT = "N3.5"  # non imponibili — dichiarazioni d'intento
    NOT_TAXABLE_OTHER = "N3.6"             # non imponibili — altre op. che non concorrono al plafond
    EXEMPT = "N4"                          # esenti
    MARGIN = "N5"                          # regime del margine / IVA non esposta
    REVERSE_CHARGE = "N6.1"                # inversione contabile — rottami
    REVERSE_CHARGE_GOLD = "N6.2"           # inversione contabile — oro e argento
    REVERSE_CHARGE_CONSTRUCTION_SUB = "N6.3"  # inversione contabile — subappalto edile
    REVERSE_CHARGE_BUILDINGS = "N6.4"      # inversione contabile — cessione fabbricati
    REVERSE_CHARGE_MOBILE_PHONES = "N6.5"  # inversione contabile — telefoni cellulari
    REVERSE_CHARGE_ELECTRONICS = "N6.6"    # inversione contabile — prodotti elettronici
    REVERSE_CHARGE_CONSTRUCTION = "N6.7"   # inversione contabile — comparto edile e connessi
    REVERSE_CHARGE_ENERGY = "N6.8"         # inversione contabile — settore energetico
    REVERSE_CHARGE_OTHER = "N6.9"          # inversione contabile — altri casi
    VAT_PAID_OTHER_EU = "N7"               # IVA assolta in altro Stato UE

    @property
    def en16931_category(self) -> str:
        """EN 16931 VAT category (UNCL 5305), AgID Appendice 5.1."""
        return _AGID_CATEGORY[self.value][0]

    @property
    def vatex_code(self) -> str | None:
        """VAT exemption reason code (BT-121, VATEX), AgID Appendice 5.1.

        ``None`` for N1: it is "Z", and a "Z" breakdown carries no exemption
        reason (BR-Z-10).
        """
        return _AGID_CATEGORY[self.value][1]

    @property
    def default_exemption_reason(self) -> str:
        """Short Italian legal reference, used as fallback for the UBL
        ``TaxExemptionReason`` and the FatturaPA ``RiferimentoNormativo``.

        It cites the law in force up to 31 December 2026 (DPR 633/72 and the
        decrees around it). A document dated from 1 January 2027 cites the
        testo unico IVA instead: :meth:`exemption_reason_on` picks the text by
        date, and the FatturaPA renderer uses it whenever the text it is given
        is this default.
        """
        return {
            "N1": "Esclusa ex art. 15 DPR 633/72",
            "N2.1": "Non soggetta — artt. 7–7-septies DPR 633/72",
            "N2.2": "Non soggetta — altri casi",
            "N3.1": "Non imponibile — esportazione art. 8 DPR 633/72",
            "N3.2": "Non imponibile — cessione intracomunitaria art. 41 DL 331/93",
            "N3.3": "Non imponibile — cessione verso San Marino art. 71 DPR 633/72",
            "N3.4": "Non imponibile — operazione assimilata art. 8-bis DPR 633/72",
            "N3.5": "Non imponibile — dichiarazione d'intento art. 8 c.1 lett. c DPR 633/72",
            "N3.6": "Non imponibile — altra operazione che non concorre al plafond",
            "N4": "Esente art. 10 DPR 633/72",
            "N5": "Regime del margine / IVA non esposta art. 36 DL 41/95",
            "N6.1": "Inversione contabile — cessione di rottami art. 74 DPR 633/72",
            "N6.2": "Inversione contabile — cessione di oro e argento art. 17 c.5 DPR 633/72",
            "N6.3": "Inversione contabile — subappalto nel settore edile art. 17 c.6 lett. a",
            "N6.4": "Inversione contabile — cessione di fabbricati art. 17 c.6 lett. a-bis",
            "N6.5": "Inversione contabile — cessione di telefoni cellulari art. 17 c.6 lett. b",
            "N6.6": "Inversione contabile — cessione di prodotti elettronici art. 17 c.6 lett. c",
            "N6.7": "Inversione contabile — comparto edile e settori connessi art. 17 c.6 lett. a-ter",
            "N6.8": "Inversione contabile — operazioni settore energetico art. 17 c.6 lett. d-bis/ter/quater",
            "N6.9": "Inversione contabile — altri casi",
            "N7": "IVA assolta in altro Stato UE",
        }[self.value]

    @property
    def testo_unico_reason(self) -> str:
        """The same reference for a document dated from 1 January 2027, when
        the testo unico IVA (D.Lgs. 19 gennaio 2026, n. 10) applies.

        Each article comes from the testo unico itself: every article of it
        names, in its heading, the provision it takes over («Esclusioni dal
        computo della base imponibile (articolo 15 decreto del Presidente della
        Repubblica 26 ottobre 1972, n. 633 …)» is art. 29), and the letters of
        art. 64 c.6 were read one by one against those of art. 17 c.6 DPR
        633/72. Where the Agenzia's schema 1.2.4 cites the testo unico in the
        description of a code (N1, N2.1, N3.3, N3.5, N6.2), the two agree.
        Sources: Normattiva, D.Lgs. 10/2026 vigente, allegato artt. 2, 15,
        17-20, 22, 29, 37, 39, 45, 48, 50, 64, 139, 143; Schema_VFPR12_v1.2.4.xsd
        — both read on 08/12/2026.

        The texts that cite no article before 2027 (N2.2, N3.6, N6.9, N7) stay
        as they were: nothing to move.
        """
        return {
            "N1": "Esclusa ex art. 29 D.Lgs. 10/2026",
            "N2.1": "Non soggetta - art. 2 c.1, art. 15, artt. 17-20 e 22 D.Lgs. 10/2026",
            "N2.2": "Non soggetta - altri casi",
            "N3.1": "Non imponibile - esportazione art. 45 D.Lgs. 10/2026",
            "N3.2": "Non imponibile - cessione intraunionale art. 39 D.Lgs. 10/2026",
            "N3.3": "Non imponibile - cessione verso San Marino art. 50 D.Lgs. 10/2026",
            "N3.4": "Non imponibile - operazione assimilata art. 48 D.Lgs. 10/2026",
            "N3.5": "Non imponibile - dichiarazione d'intento art. 45 c.1 lett. d D.Lgs. 10/2026",
            "N3.6": "Non imponibile - altra operazione che non concorre al plafond",
            "N4": "Esente art. 37 D.Lgs. 10/2026",
            "N5": "Regime del margine / IVA non esposta art. 143 D.Lgs. 10/2026",
            "N6.1": "Inversione contabile - cessione di rottami art. 139 c.7 D.Lgs. 10/2026",
            "N6.2": "Inversione contabile - cessione di oro e argento art. 64 c.5 D.Lgs. 10/2026",
            "N6.3": "Inversione contabile - subappalto nel settore edile art. 64 c.6 lett. a "
                    "D.Lgs. 10/2026",
            "N6.4": "Inversione contabile - cessione di fabbricati art. 64 c.6 lett. b "
                    "D.Lgs. 10/2026",
            "N6.5": "Inversione contabile - cessione di telefoni cellulari art. 64 c.6 lett. e "
                    "D.Lgs. 10/2026",
            "N6.6": "Inversione contabile - cessione di prodotti elettronici art. 64 c.6 lett. f "
                    "D.Lgs. 10/2026",
            "N6.7": "Inversione contabile - comparto edile e settori connessi art. 64 c.6 lett. c "
                    "D.Lgs. 10/2026",
            "N6.8": "Inversione contabile - settore energetico art. 64 c.6 lett. g/h/i "
                    "D.Lgs. 10/2026",
            "N6.9": "Inversione contabile - altri casi",
            "N7": "IVA assolta in altro Stato UE",
        }[self.value]

    def exemption_reason_on(self, day: date) -> str:
        """The default legal reference for a document dated ``day``.

        Up to 31 December 2026 the DPR 633/72 (:attr:`default_exemption_reason`),
        from 1 January 2027 the testo unico IVA (:attr:`testo_unico_reason`):
        the testo unico «si applica a decorrere dal 1° gennaio 2027» (art. 171),
        and the date of the document is the one the document itself states.
        """
        if day >= TESTO_UNICO_IVA_FROM:
            return self.testo_unico_reason
        return self.default_exemption_reason


#: Natura → (EN 16931 category, VATEX code): Agenzia delle Entrate, «Regole
#: tecniche relative alla gestione delle fatture europee» v2.7 del 20/11/2026,
#: Appendice 5.1 (fatture domestiche), read on 8 December 2026.
_AGID_CATEGORY: dict[str, tuple[str, str | None]] = {
    "N1": ("Z", None),
    "N2.1": ("E", "VATEX-EU-132"), "N2.2": ("E", "VATEX-EU-132"),
    "N3.1": ("G", "VATEX-EU-G"), "N3.2": ("K", "VATEX-EU-IC"),
    "N3.3": ("G", "VATEX-EU-G"), "N3.4": ("G", "VATEX-EU-G"),
    "N3.5": ("G", "VATEX-EU-G"), "N3.6": ("K", "VATEX-EU-IC"),
    "N4": ("E", "VATEX-EU-132"), "N5": ("E", "VATEX-EU-132"),
    **{f"N6.{i}": ("AE", "VATEX-EU-AE") for i in range(1, 10)},
    "N7": ("K", "VATEX-EU-151"),
}


class PaymentMeans(str, Enum):
    """Italian ``ModalitaPagamento`` (lista completa MP01–MP23);
    ``.uncl4461`` maps to the EN 16931 payment means code.

    Where UNCL 4461 has no precise equivalent the generic fallback is
    97 ("clearing between partners" — usato come "altro"); MP06 maps to 60
    (promissory note, l'equivalente esatto del vaglia cambiario).
    """

    CASH = "MP01"                       # contanti
    CHEQUE = "MP02"                     # assegno
    BANKERS_DRAFT = "MP03"              # assegno circolare
    CASH_AT_TREASURY = "MP04"           # contanti presso tesoreria
    BANK_TRANSFER = "MP05"              # bonifico
    PROMISSORY_NOTE = "MP06"            # vaglia cambiario
    BANK_BULLETIN = "MP07"              # bollettino bancario
    CARD = "MP08"                       # carta di pagamento
    RID = "MP09"                        # RID
    RID_UTILITIES = "MP10"              # RID utenze
    RID_FAST = "MP11"                   # RID veloce
    RIBA = "MP12"                       # RIBA
    MAV = "MP13"                        # MAV
    TAX_OFFICE_RECEIPT = "MP14"         # quietanza erario
    SPECIAL_ACCOUNT_TRANSFER = "MP15"   # giroconto su conti di contabilità speciale
    BANK_DOMICILIATION = "MP16"         # domiciliazione bancaria
    POSTAL_DOMICILIATION = "MP17"       # domiciliazione postale
    POSTAL_BULLETIN = "MP18"            # bollettino di c/c postale
    SEPA_DD = "MP19"                    # SEPA Direct Debit
    SEPA_DD_CORE = "MP20"               # SEPA Direct Debit CORE
    SEPA_DD_B2B = "MP21"                # SEPA Direct Debit B2B
    WITHHELD_ON_SUMS = "MP22"           # trattenuta su somme già riscosse
    PAGOPA = "MP23"                     # PagoPA

    @property
    def uncl4461(self) -> str:
        return {
            "MP01": "10",   # in cash
            "MP02": "20",   # cheque
            "MP03": "20",   # cheque (banker's draft)
            "MP04": "10",   # in cash (treasury)
            "MP05": "30",   # credit transfer
            "MP06": "60",   # promissory note
            "MP07": "97",   # clearing between partners (fallback "altro")
            "MP08": "48",   # bank card
            "MP09": "49",   # direct debit
            "MP10": "49",   # direct debit
            "MP11": "49",   # direct debit
            "MP12": "49",   # direct debit (RIBA)
            "MP13": "97",   # fallback "altro" (MAV)
            "MP14": "97",   # fallback "altro" (quietanza erario)
            "MP15": "42",   # payment to bank account
            "MP16": "49",   # direct debit
            "MP17": "49",   # direct debit
            "MP18": "97",   # fallback "altro" (bollettino postale)
            "MP19": "59",   # SEPA direct debit
            "MP20": "59",   # SEPA direct debit
            "MP21": "59",   # SEPA direct debit
            "MP22": "97",   # fallback "altro" (trattenuta)
            "MP23": "68",   # online payment service (PagoPA)
        }[self.value]


class VatExigibility(str, Enum):
    """``EsigibilitaIVA`` — VAT chargeability."""

    IMMEDIATE = "I"
    DEFERRED = "D"
    SPLIT_PAYMENT = "S"


class WithholdingType(str, Enum):
    """``TipoRitenuta``."""

    NATURAL_PERSON = "RT01"
    LEGAL_PERSON = "RT02"
    INPS = "RT03"
    ENASARCO = "RT04"
    ENPAM = "RT05"
    OTHER = "RT06"


class InvoiceState(str, Enum):
    """Unified lifecycle, channel-agnostic."""

    DRAFT = "draft"
    VALIDATED = "validated"
    SIGNED = "signed"
    QUEUED = "queued"
    SENT = "sent"
    DELIVERED = "delivered"          # consegnata al destinatario
    ACCEPTED = "accepted"            # esito positivo committente / consegnata
    REJECTED = "rejected"            # scartata da SDI / esito negativo
    NOT_DELIVERED = "not_delivered"  # mancata consegna (messa a disposizione)
    ARCHIVED = "archived"            # in conservazione
    CANCELLED = "cancelled"
    FAILED = "failed"                # errore di trasporto/rendering


class NotificationType(str, Enum):
    """Normalized SDI / PEPPOL outcomes (esiti). The IT SDI code is in
    parentheses for reference."""

    DELIVERED = "delivered"              # RC ricevuta di consegna
    REJECTED = "rejected"                # NS notifica di scarto
    NOT_DELIVERED = "not_delivered"      # MC mancata consegna
    OUTCOME = "outcome"                  # NE notifica esito (PA)
    DEADLINE_PASSED = "deadline_passed"  # DT decorrenza termini
    CUSTOMER_OUTCOME = "customer_outcome"  # EC esito committente
    RECEIPT = "receipt"                  # generic acknowledgement


# ── i documenti intorno alla fattura ──────────────────────────────────────


class DocumentKind(str, Enum):
    """The documents a business issues around a sale.

    Three of them are fiscal. A quote, a pro forma and a delivery note are
    commercial documents: they carry prices and quantities, and none of them may
    ever reach SdI or a Peppol access point — a pro forma transmitted by mistake
    is a real invoice, and undoing it takes a credit note.
    """

    QUOTE = "quote"                  # preventivo
    PROFORMA = "proforma"            # fattura pro forma
    DELIVERY_NOTE = "delivery_note"  # documento di trasporto (DDT)
    INVOICE = "invoice"              # fattura
    CREDIT_NOTE = "credit_note"      # nota di credito
    #: Nota di debito (0.11.0). It used to be told apart only by the invoice's
    #: ``document_type``: a host listing «invoices» showed the note that raises
    #: what a customer owes among them, with nothing to say it was one.
    DEBIT_NOTE = "debit_note"

    @property
    def is_fiscal(self) -> bool:
        """Whether this document is itself a tax document (and is transmitted)."""
        return self in (DocumentKind.INVOICE, DocumentKind.CREDIT_NOTE,
                        DocumentKind.DEBIT_NOTE)


class DocumentStatus(str, Enum):
    """Where a commercial document stands. Fiscal documents follow
    :class:`InvoiceState` instead: their status is whatever SdI says it is."""

    DRAFT = "draft"            # preventivo in preparazione
    SENT = "sent"              # preventivo consegnato al cliente
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    EXPIRED = "expired"
    ISSUED = "issued"          # pro forma o DDT emessi
    CONVERTED = "converted"    # diventato un altro documento
    INVOICED = "invoiced"      # DDT fatturato (fattura differita)
    CANCELLED = "cancelled"


class TransportBy(str, Enum):
    """«Trasporto a cura del» — who moves the goods."""

    SENDER = "sender"          # mittente
    RECIPIENT = "recipient"    # destinatario
    CARRIER = "carrier"        # vettore


class TransportReason(str, Enum):
    """«Causale del trasporto».

    It matters beyond the label: a delivery note is also how goods leaving the
    premises are shown NOT to be a sale (DPR 441/1997 presumes a sale for goods
    that cannot be accounted for), so "on approval" or "for repair" is what
    keeps a transfer from being taxed as one.
    """

    SALE = "sale"                        # vendita
    RETURN = "return"                    # reso
    APPROVAL = "approval"                # conto visione
    PROCESSING = "processing"            # conto lavorazione
    CONSIGNMENT = "consignment"          # conto deposito
    FREE_OF_CHARGE = "free_of_charge"    # omaggio
    LOAN = "loan"                        # comodato d'uso
    REPAIR = "repair"                    # riparazione
    TRANSFER = "transfer"                # trasferimento tra sedi
    OTHER = "other"


class Freight(str, Enum):
    """«Porto» — who pays the carriage."""

    PAID = "paid"          # porto franco: paga il mittente
    COLLECT = "collect"    # porto assegnato: paga il destinatario

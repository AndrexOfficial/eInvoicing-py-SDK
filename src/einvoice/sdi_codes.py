"""I codici di scarto del Sistema di Interscambio, con cosa farne.

Una ricevuta di scarto porta un codice e, quando va bene, una descrizione. Gli
intermediari la inoltrano come la ricevono: a volte intera, a volte col solo
codice, a volte con la descrizione tagliata. E la descrizione ufficiale dice
*cosa* non va («2.2.2.6 <Imposta> non calcolato secondo le regole…»), non cosa
fare: chi la legge al banco di un negozio non ha le specifiche tecniche aperte.

Qui sta l'elenco completo dei controlli dell'Appendice 1 delle specifiche
tecniche 1.9.1 (in vigore dal 15 maggio 2026: aggiungono il 00327 alla 1.9),
ognuno con la sua descrizione e con un'indicazione operativa scritta da noi.
Le specifiche 1.10, utilizzabili dall'11 gennaio 2027, non cambiano l'elenco
(confrontato l'8 dicembre 2026). Verso la pubblica amministrazione i controlli sono
in un documento a parte, l'«Elenco controlli» 2.1 del 20 novembre 2026: porta quattro
codici in più (00302, 00304, 00398, 00399; confrontato il 26 dicembre 2026):

    from einvoice.sdi_codes import describe_sdi_error

    voce = describe_sdi_error("00404")
    voce.description   # "Fattura duplicata"
    voce.hint          # cosa fare adesso
    voce.retry         # False: ritrasmettere lo stesso file non serve

``retry`` risponde alla domanda che un'integrazione si fa per prima: ha senso
riprovare con lo stesso file? Quasi mai — uno scarto è un errore del file, non
del canale — e ritrasmettere uguale produce un secondo scarto, o peggio un
duplicato. È ``True`` solo dove il file può essere giusto e il rifiuto dipende
da qualcosa che cambia da solo.

Le descrizioni seguono il testo ufficiale, abbreviato; le indicazioni sono
nostre e sono una guida operativa, non una consulenza fiscale.
"""
from __future__ import annotations

from dataclasses import dataclass

__all__ = ["SdiErrorInfo", "SDI_ERRORS", "SDI_ERRORS_VERIFIED_AGAINST", "describe_sdi_error"]

#: La versione delle specifiche da cui l'elenco è stato ricopiato.
SDI_ERRORS_VERIFIED_AGAINST = (
    "Specifiche tecniche SdI 1.9.1, Appendice 1 (verificato il 2026-12-08); "
    "Elenco controlli 2.1 verso la PA (verificato il 2026-12-26)")


@dataclass(frozen=True)
class SdiErrorInfo:
    """Un codice d'errore del Sistema di Interscambio, con che cosa fare."""

    code: str
    description: str
    #: Cosa fare, in una frase, per chi non ha le specifiche davanti.
    hint: str
    #: La famiglia del controllo: ``file`` | ``signature`` | ``format`` |
    #: ``content`` | ``identity`` | ``uniqueness``.
    family: str
    #: Ha senso ritrasmettere lo STESSO file. Quasi sempre no.
    retry: bool = False
    #: Vale per la fattura ordinaria, per la semplificata, o per entrambe.
    applies_to: str = "both"

    def __str__(self) -> str:
        return f"[{self.code}] {self.description}"


def _e(code: str, description: str, hint: str, family: str, *, retry: bool = False,
       applies_to: str = "both") -> tuple[str, SdiErrorInfo]:
    return code, SdiErrorInfo(code, description, hint, family, retry, applies_to)


_RINUMERA = "Correggere il documento ed emetterlo di nuovo: lo scarto equivale a fattura non emessa."

SDI_ERRORS: dict[str, SdiErrorInfo] = dict([
    # ── il file ───────────────────────────────────────────────────────
    _e("00001", "Nome file non valido",
       "Il nome deve essere IT + identificativo fiscale + «_» + progressivo di al massimo "
       "5 caratteri alfanumerici, con estensione .xml, .xml.p7m o .zip.", "file"),
    _e("00002", "Nome file duplicato",
       "Questo nome è già stato usato dallo stesso trasmittente: dare al file un "
       "progressivo nuovo. Se è un secondo invio della stessa fattura, non ritrasmetterla.",
       "file"),
    _e("00003", "Le dimensioni del file superano quelle ammesse",
       "Ridurre gli allegati o toglierli: il limite dipende dal canale (5 MB via "
       "servizio web, 30 MB via PEC).", "file"),
    # ── la firma ──────────────────────────────────────────────────────
    _e("00100", "Certificato di firma scaduto",
       "Rinnovare il certificato di firma e firmare di nuovo il file.", "signature"),
    _e("00101", "Certificato di firma revocato",
       "Il certificato è stato revocato: serve un certificato nuovo.", "signature"),
    _e("00102", "La firma elettronica apposta al file non risulta valida",
       "Il file è stato modificato dopo la firma, o la firma è corrotta: firmare "
       "di nuovo il file originale.", "signature"),
    _e("00103", "Alla firma elettronica apposta al file manca il riferimento temporale",
       "Firmare con un riferimento temporale (signing time).", "signature"),
    _e("00104", "La CA che ha emesso il certificato di firma non è nell'elenco delle CA affidabili",
       "Usare un certificato di firma qualificata emesso da un prestatore accreditato.",
       "signature"),
    _e("00105", "Il riferimento temporale della firma è successivo alla data di ricezione",
       "Controllare l'orologio del sistema che firma.", "signature"),
    _e("00106", "Il file compresso è vuoto oppure non è leggibile",
       "Ricreare l'archivio: deve contenere i file fattura, senza cartelle.", "file"),
    _e("00107", "Il certificato di firma non è valido",
       "Il certificato non è utilizzabile per la firma: verificarlo col prestatore.",
       "signature"),
    # ── il formato ────────────────────────────────────────────────────
    _e("00200", "File non conforme al formato",
       "Il file non rispetta lo schema: la descrizione nella ricevuta indica "
       "l'elemento. Rigenerare il file dopo la correzione.", "format"),
    _e("00201", "Gli errori di formato superano il numero massimo previsto (50)",
       "Il file è lontano dallo schema: va rigenerato, non corretto a mano.", "format"),
    # ── la coerenza del contenuto ─────────────────────────────────────
    _e("00400", "Natura non presente a fronte di aliquota IVA pari a zero",
       "Ogni riga a IVA zero deve dire perché: indicare la natura dell'operazione.",
       "content"),
    _e("00401", "Natura presente a fronte di aliquota IVA diversa da zero",
       "Togliere la natura dalle righe imponibili (è ammessa solo sul tipo TD16).",
       "content"),
    _e("00403", "Data della fattura successiva alla data di ricezione",
       "La fattura porta una data futura: correggere la data.", "content"),
    _e("00411", "DatiRitenuta non presente a fronte di una riga con ritenuta",
       "Aggiungere il blocco della ritenuta d'acconto, oppure togliere il segno "
       "di ritenuta dalla riga.", "content", applies_to="ordinary"),
    _e("00413", "Natura non presente sul contributo cassa a IVA zero",
       "Indicare la natura del contributo previdenziale non imponibile.", "content",
       applies_to="ordinary"),
    _e("00414", "Natura presente sul contributo cassa con IVA diversa da zero",
       "Togliere la natura dal contributo previdenziale imponibile.", "content",
       applies_to="ordinary"),
    _e("00415", "DatiRitenuta non presente a fronte di contributo cassa con ritenuta",
       "Aggiungere il blocco della ritenuta d'acconto.", "content", applies_to="ordinary"),
    _e("00417", "Cessionario senza partita IVA e senza codice fiscale",
       "Indicare almeno uno fra partita IVA e codice fiscale del cliente.", "content"),
    _e("00418", "Data della fattura antecedente a quella del documento collegato",
       "Una nota di credito non può precedere la fattura che rettifica: "
       "controllare le due date.", "content"),
    _e("00419", "Riepilogo IVA mancante per un'aliquota presente nelle righe",
       "Ogni aliquota usata nelle righe o nella cassa deve avere il suo riepilogo.",
       "content", applies_to="ordinary"),
    _e("00420", "Natura N6 a fronte di esigibilità IVA «S» (scissione dei pagamenti)",
       "Inversione contabile e scissione dei pagamenti non possono stare insieme.",
       "content", applies_to="ordinary"),
    _e("00421", "Imposta non calcolata secondo le regole",
       "L'imposta del riepilogo deve valere aliquota × imponibile ÷ 100, "
       "arrotondata al centesimo (tolleranza di un centesimo).", "content",
       applies_to="ordinary"),
    _e("00422", "Imponibile non calcolato secondo le regole",
       "L'imponibile del riepilogo deve essere la somma dei totali di riga, dei "
       "contributi cassa e degli arrotondamenti di quell'aliquota (tolleranza di un euro).",
       "content", applies_to="ordinary"),
    _e("00423", "Prezzo totale di riga non calcolato secondo le regole",
       "Il totale di riga deve valere (prezzo unitario ± sconti) × quantità "
       "(tolleranza di un centesimo).", "content", applies_to="ordinary"),
    _e("00424", "Aliquota IVA non indicata in termini percentuali",
       "Il 10% si scrive 10.00, non 0.10.", "content"),
    _e("00425", "Numero della fattura senza caratteri numerici",
       "Il numero deve contenere almeno una cifra.", "content"),
    _e("00427", "Codice destinatario di lunghezza non coerente col formato di trasmissione",
       "Sei caratteri verso la pubblica amministrazione (FPA12), sette verso i privati (FPR12).",
       "content", applies_to="ordinary"),
    _e("00428", "Formato di trasmissione non coerente con l'attributo «versione»",
       "I due valori devono coincidere: rigenerare il file.", "content"),
    _e("00429", "Natura non presente nel riepilogo a IVA zero",
       "Indicare la natura nel riepilogo dell'aliquota zero.", "content",
       applies_to="ordinary"),
    _e("00430", "Natura presente nel riepilogo con IVA diversa da zero",
       "Togliere la natura dal riepilogo imponibile (è ammessa solo sul tipo TD16).",
       "content", applies_to="ordinary"),
    _e("00437", "Sconto o maggiorazione di documento senza percentuale e senza importo",
       "Indicare la percentuale o l'importo dello sconto.", "content",
       applies_to="ordinary"),
    _e("00438", "Sconto o maggiorazione di riga senza percentuale e senza importo",
       "Indicare la percentuale o l'importo dello sconto di riga.", "content",
       applies_to="ordinary"),
    _e("00443", "Aliquote delle righe non presenti nel riepilogo",
       "Tutte le aliquote usate nelle righe e nella cassa devono comparire nei riepiloghi.",
       "content", applies_to="ordinary"),
    _e("00444", "Nature delle righe non presenti nel riepilogo",
       "Tutte le nature usate nelle righe e nella cassa devono comparire nei riepiloghi.",
       "content", applies_to="ordinary"),
    _e("00445", "Natura generica non più ammessa (N2, N3, N6)",
       "Dal 2021 si usano solo i codici di dettaglio: N2.1, N2.2, N3.1…N3.6, N6.1…N6.9.",
       "content"),
    _e("00460", "Importo superiore al limite della fattura semplificata",
       "La fattura semplificata non può superare 400 euro: emettere una fattura "
       "ordinaria (il limite non vale per i regimi RF19 e RF20 e per le rettifiche).",
       "content", applies_to="simplified"),
    _e("00471", "Cedente e cessionario non possono coincidere per questo tipo di documento",
       "Per un'autofattura usare il tipo che la prevede (TD21, TD27).", "content"),
    _e("00472", "Cedente e cessionario devono coincidere per questo tipo di documento",
       "Sui tipi TD21 e TD27 chi emette è anche il destinatario.", "content",
       applies_to="ordinary"),
    _e("00473", "Paese del cedente non ammesso per questo tipo di documento",
       "TD17, TD18, TD19 e TD28 vogliono un cedente estero; TD29 un cedente italiano.",
       "content", applies_to="ordinary"),
    _e("00474", "Righe a IVA zero non ammesse per questo tipo di documento",
       "Nell'autofattura per splafonamento (TD21) ogni riga è imponibile.", "content",
       applies_to="ordinary"),
    _e("00475", "Partita IVA del cessionario obbligatoria per questo tipo di documento",
       "Sui tipi TD16–TD20, TD22, TD23, TD28 e TD29 il cessionario ha la partita IVA.",
       "content", applies_to="ordinary"),
    _e("00476", "Cedente e cessionario entrambi con identificativo non italiano",
       "Almeno una delle due parti deve essere italiana.", "content"),
    _e("00477", "Dichiarazione d'intento invalidata",
       "La dichiarazione d'intento citata è stata invalidata: l'operazione non "
       "può essere fatturata come non imponibile.", "content", applies_to="ordinary"),
    # ── le anagrafiche ────────────────────────────────────────────────
    _e("00300", "Identificativo del trasmittente non valido",
       "Il codice fiscale di chi trasmette non risulta in anagrafe tributaria.",
       "identity"),
    _e("00301", "Partita IVA del cedente non valida",
       "La partita IVA di chi emette non risulta in anagrafe tributaria.", "identity"),
    _e("00302", "Codice fiscale del cedente non valido",
       "Il codice fiscale di chi emette non risulta in anagrafe tributaria.", "identity",
       applies_to="ordinary"),
    _e("00303", "Identificativo del rappresentante fiscale o del terzo non valido",
       "Verificare l'identificativo fiscale indicato.", "identity"),
    _e("00304", "Codice fiscale del rappresentante fiscale non valido",
       "Il codice fiscale indicato non risulta in anagrafe tributaria.", "identity",
       applies_to="ordinary"),
    _e("00305", "Partita IVA del cessionario non valida",
       "La partita IVA del cliente non risulta in anagrafe tributaria: verificarla "
       "col cliente prima di riemettere.", "identity"),
    _e("00306", "Codice fiscale del cessionario non valido",
       "Il codice fiscale del cliente non risulta in anagrafe tributaria.", "identity"),
    _e("00311", "Codice destinatario non valido",
       "Il codice non esiste: chiederlo di nuovo al cliente (per la pubblica "
       "amministrazione è il codice univoco ufficio dell'IPA).", "identity"),
    _e("00312", "Codice destinatario non attivo",
       "Il codice esiste ma il canale non è attivo: chiedere al cliente un codice "
       "o una PEC validi.", "identity"),
    _e("00313", "Codice «XXXXXXX» usato per un cliente residente",
       "«XXXXXXX» vale solo per clienti esteri con identificativo fiscale non italiano.",
       "identity", applies_to="ordinary"),
    _e("00320", "Partita IVA e codice fiscale del cedente non coerenti",
       "I due identificativi non appartengono allo stesso soggetto.", "identity"),
    _e("00321", "Codice fiscale del cedente non partecipante al gruppo IVA",
       "Il codice fiscale non appartiene al gruppo IVA indicato.", "identity"),
    _e("00322", "Codice fiscale del cedente assente a fronte di partita IVA di gruppo",
       "Con una partita IVA di gruppo va indicato il codice fiscale del partecipante.",
       "identity"),
    _e("00323", "Partita IVA del cedente cessata da oltre cinque anni",
       "La partita IVA risulta cessata: non può emettere fatture.", "identity",
       applies_to="ordinary"),
    _e("00324", "Partita IVA e codice fiscale del cessionario non coerenti",
       "I due identificativi del cliente non appartengono allo stesso soggetto: "
       "tenerne uno solo o correggerli.", "identity"),
    _e("00325", "Codice fiscale del cessionario non partecipante al gruppo IVA",
       "Il codice fiscale non appartiene al gruppo IVA indicato.", "identity"),
    _e("00326", "Codice fiscale del cessionario assente a fronte di partita IVA di gruppo",
       "Con una partita IVA di gruppo va indicato il codice fiscale del partecipante.",
       "identity"),
    _e("00327", "Codice fiscale di gruppo IVA non riferito a un partecipante, senza partita IVA "
                "di gruppo",
       "Senza la partita IVA del cliente, il codice fiscale deve essere quello della società "
       "partecipante al gruppo IVA, non quello del gruppo.", "identity"),
    _e("00330", "PEC del destinatario non ammessa",
       "L'indirizzo PEC indicato non può ricevere fatture (per esempio una casella "
       "del Sistema di Interscambio).", "identity"),
    _e("00398", "Codice dell'ufficio «Centrale» usato per un ente con il suo ufficio di "
                "fatturazione",
       "L'ente ha un solo ufficio attivo nell'indice della pubblica amministrazione "
       "(indicepa.gov.it): indicare il codice di quell'ufficio.", "identity",
       applies_to="ordinary"),
    _e("00399", "Cliente presente nell'indice della pubblica amministrazione, fattura nel "
                "formato per i privati (FPR12)",
       "Il cliente è un ente pubblico: emettere la fattura nel formato FPA12 con il codice "
       "univoco dell'ufficio.", "identity", applies_to="ordinary"),
    # ── l'unicità ─────────────────────────────────────────────────────
    _e("00404", "Fattura duplicata",
       "Esiste già una fattura con lo stesso emittente, anno e numero. Se è la "
       "stessa, non va ritrasmessa; se è un'altra, cambiare il numero.", "uniqueness"),
    _e("00409", "Fattura duplicata nel lotto",
       "Nel lotto ci sono due documenti con lo stesso numero.", "uniqueness"),
])


def describe_sdi_error(code: str | None) -> SdiErrorInfo | None:
    """La voce dell'elenco per un codice, ``None`` se non è fra i controlli.

    Tollera le forme che si incontrano nei dati veri: ``"404"``, ``" 00404 "``,
    ``"0414"`` (così lo scrivono le stesse specifiche in un punto).
    """
    if not code:
        return None
    text = str(code).strip()
    if text.isdigit():
        text = text.zfill(5)
    return SDI_ERRORS.get(text)

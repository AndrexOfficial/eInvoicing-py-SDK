# FatturaPA — mappatura e riferimenti

Riferimento: schema **FatturaElettronica v1.2** dell'Agenzia delle Entrate.
Namespace: `http://ivaservizi.agenziaentrate.gov.it/docs/xsd/fatture/v1.2`.

## Dominio → XML

| Dominio (`models.py`) | Elemento FatturaPA |
|---|---|
| `Invoice.transmission_format` | root `versione` + `FormatoTrasmissione` (`FPR12`/`FPA12`) |
| `Invoice.resolved_recipient()` | `CodiceDestinatario` (7 char) + opz. `PECDestinatario` |
| `Invoice.document_type` | `DatiGeneraliDocumento/TipoDocumento` (`TD01`, `TD04`…) |
| `Invoice.currency` / `date` / `number` | `Divisa` / `Data` / `Numero` |
| `Invoice.total_document()` | `ImportoTotaleDocumento` |
| `Invoice.causale` | `Causale` |
| `Party` (seller) | `CedentePrestatore` (`IdFiscaleIVA`, `CodiceFiscale`, `Anagrafica`, `RegimeFiscale`, `Sede`) |
| `Party` (buyer) | `CessionarioCommittente` (`IdFiscaleIVA?`, `CodiceFiscale?`, `Anagrafica`, `Sede`) |
| `LineItem` | `DettaglioLinee` (`NumeroLinea`, `Descrizione`, `Quantita`, `UnitaMisura?`, `PrezzoUnitario`, `PrezzoTotale`, `AliquotaIVA`) |
| `Invoice.vat_summary()` | `DatiRiepilogo` per (aliquota, natura) (`ImponibileImporto`, `Imposta`, `EsigibilitaIVA`, `RiferimentoNormativo?`) |
| `Payment` | `DatiPagamento/DettaglioPagamento` (`ModalitaPagamento`, `DataScadenzaPagamento?`, `ImportoPagamento`, `IBAN?`) |

## Scorporo IVA (prezzi lordi → netti)

FatturaPA lavora su importi **netti** (imponibile) e aggiunge l'IVA. I POS
salvano spesso prezzi **IVA inclusa**. `LineItem.from_gross(...)` fa lo scorporo:

```
netto_unitario = lordo / (1 + aliquota/100)
```

I `DatiRiepilogo` sono calcolati raggruppando le righe per aliquota:
`imponibile = Σ PrezzoTotale`, `imposta = imponibile × aliquota/100`.
`ImportoTotaleDocumento = Σ (imponibile + imposta)`.

## Naming del file SDI

`{IdPaese}{IdCodice}_{progressivo}.xml`, es. `IT01234567890_00007.xml`.
Il `progressivo` è alfanumerico `[A-Z0-9]` (max 5), **univoco** per
trasmittente: SdI scarta con **00002** un nome di file già usato, anche se il primo file era
stato scartato. Il renderer riceve il contatore come intero, e lo scrive in base 36 nel nome
e nell'XML:

```python
from einvoice import renderer_for_country

renderer = renderer_for_country("IT", progressivo_invio=37)
print(renderer.render(invoice).filename)   # → IT01234567897_00011.xml
```

Senza `progressivo_invio` il file si chiama sempre `…_00001.xml`. Il contatore si salva
insieme alla fattura, e avanza a ogni invio, anche dopo uno scarto. La piattaforma tiene
nel database solo l'`int`: la conversione è `naming.to_base36(n)`, se serve altrove.

## Codici (liste complete 1.2.3 e 1.2.4)

- **TipoDocumento** (`DocumentType`): TD01–TD09 + TD16–TD29 completi (TD29,
  comunicazione di omessa o irregolare fatturazione, dalle specifiche 1.9).
  Per chi consegna con DDT e fattura a fine mese (distribuzione, ristorazione) è
  fondamentale `TD24` (**fattura differita**, art. 72 c.4 lett. a del testo unico
  IVA, fino al 2026 art. 21 c.4 lett. a DPR 633/72; `DocumentType.DEFERRED_INVOICE`,
  vedi [DOCUMENTS.md](DOCUMENTS.md#la-fattura-differita)). TD16–TD19 sono le
  integrazioni/autofatture estero e reverse charge, TD20–TD23 e TD26–TD28 le
  altre autofatture/casi speciali.
- **RegimeFiscale** (cedente): validato contro `REGIMI_FISCALI`
  (RF01, RF02, RF04–RF19 + RF20 franchigia transfrontaliera; RF03 ritirato;
  **RF21** dallo schema 1.2.4, che SdI accetta dall'11 gennaio 2027: il renderer
  lo rifiuta in un file per lo schema 1.2.3 — vedi «Versioni delle specifiche»).
- **ModalitaPagamento** (`PaymentMeans`): MP01–MP23 completi, ciascuno con il
  mapping `.uncl4461` verso EN 16931 (fallback generico `97`).
- **CondizioniPagamento**: `TP01` a rate, `TP02` completo, `TP03` anticipo.
- **Natura** (`VatNature`, quando `AliquotaIVA = 0`): lista completa post-2021
  con i soli sotto-codici puntati — `N1`, `N2.1`/`N2.2`, `N3.1`–`N3.6`, `N4`,
  `N5`, `N6.1`–`N6.9`, `N7` (i padri N2/N3/N6 non sono più ammessi da SdI).
  Si imposta sulla riga (`LineItem(..., nature=VatNature.EXEMPT)`);
  `validate()` la richiede per le righe a 0% e la vieta con aliquota > 0
  (mutuamente esclusive). Ogni natura ha `.en16931_category` (mapping UBL,
  vedi [RENDERERS.md](RENDERERS.md)) e `.default_exemption_reason` (testo
  usato come `RiferimentoNormativo`/`TaxExemptionReason` di default).
- **EsigibilitaIVA** (`VatExigibility`): `I` immediata (default), `D`
  differita, `S` split payment. Override con `Invoice.exigibility`; se assente
  vale la logica `split_payment → S, altrimenti I`.

## Blocchi opzionali supportati

Oltre al backbone, `FatturaPARenderer` emette (quando valorizzati sul modello,
sempre nell'ordine della sequence XSD):

- **DatiRitenuta** ← `Invoice.withholdings` (`WithholdingTax`)
- **DatiBollo** ← `Invoice.stamp_duty`. Dichiara il bollo virtuale e **non entra**
  in `ImportoTotaleDocumento` né in `ImportoPagamento`: lo versa chi emette (dalla
  0.12.1; prima il totale lo sommava). Il riaddebito al cliente è una riga
  (`apply_stamp_duty(..., recharge_nature=...)`), vedi [TAXES.md](TAXES.md).
- **DatiCassaPrevidenziale** ← `Invoice.funds` (`SocialSecurityFund`: TipoCassa,
  AlCassa, ImportoContributoCassa, ImponibileCassa?, AliquotaIVA, Ritenuta SI?,
  Natura?). Il contributo **concorre all'imponibile IVA** della sua aliquota
  nei `DatiRiepilogo` (via `vat_summary()`).
- **Sconto o maggiorazione di documento** ← `Invoice.allowances_charges`, scritto
  come **riga** tipizzata: `TipoCessionePrestazione` `SC` (sconto) o `AC` (spesa
  accessoria), prezzo col segno, l'aliquota del riepilogo che riduce. Fino alla
  0.10.1 usciva nel blocco `ScontoMaggiorazione` di `DatiGeneraliDocumento`
  (2.1.1.8) mentre il riepilogo portava l'imponibile già ridotto: SdI ricalcola
  quell'imponibile dalle sole righe (controllo **00422**, tolleranza 1 euro) e
  quel blocco nella formula non c'è, quindi ogni fattura con uno sconto di
  documento sopra un euro era un file scartato. In lettura torna uno sconto di
  documento, con la sua aliquota; i file nella vecchia forma si leggono ancora.
- **Arrotondamento** ← `Invoice.rounding` (incluso in `ImportoTotaleDocumento`)
- **Art73 = "SI"** ← `Invoice.art73`
- **CodiceArticolo** (0..N) ← `LineItem.article_code` (+ `article_code_type`, default
  `INTERNO`), poi uno per ogni `LineItem.article_codes` (0.13.0: codice del
  produttore, EAN, originale…). `CodiceTipo` e `CodiceValore` fino a 35 caratteri. Vedi
  [DOCUMENTS.md](DOCUMENTS.md#più-codici-sullo-stesso-articolo-0130).
- **DataInizioPeriodo / DataFinePeriodo** ← `LineItem.period_start` / `period_end`
- **ScontoMaggiorazione di linea** ← `LineItem.discounts`. Attenzione: nel
  modello lo sconto di riga è un importo **sul totale della riga** (come in
  EN 16931), in FatturaPA è **per unità** — SdI ricalcola
  `PrezzoTotale = (PrezzoUnitario − ΣSconti + ΣMaggiorazioni) × Quantita`
  (controllo **00423**, tolleranza 1 centesimo). Il renderer divide per la
  quantità (fino a 8 decimali) e rifà il calcolo di SdI sui valori scritti
  prima di restituire il file: se non torna solleva `RenderError` invece di
  produrre uno scarto. Prima della 0.10.0 lo sconto veniva scritto come totale
  di riga: con quantità diversa da 1 il file era scartato.
  **`Percentuale`** (0.13.0) ← `AllowanceCharge.percent`, sempre **insieme** a
  `Importo`. Le specifiche descrivono i due campi e la formula del 00423 ma non
  dicono quale valga quando ci sono entrambi, né che le percentuali si applichino in
  cascata (Allegato A 1.10, 2.2.1.10 e controllo 00423, riletto il 25 dicembre
  2026): il renderer scrive le percentuali solo se la riga torna al centesimo in
  tutti e due i modi, altrimenti scrive i soli importi. `RateType` ha due decimali:
  33,333% esce come importo.
- **RiferimentoNormativo** nei `DatiRiepilogo` con Natura ← `LineItem.exemption_reason`
  della prima riga del bucket, fallback il testo di default della natura per la
  data del documento (`nature.exemption_reason_on(invoice.date)`: DPR 633/72 fino
  al 2026, testo unico IVA dal 2027). Riletto dal parser.
- **DatiOrdineAcquisto / DatiContratto / DatiFattureCollegate / DatiDDT** ←
  `Invoice.references`, sempre nell'ordine della sequence XSD qualunque sia
  l'ordine del chiamante (prima della 0.10.0 lo seguiva, e una nota di credito
  con fattura collegata e ordine era scartata). `DatiDDT` ha una forma sua:
  `NumeroDDT`, `DataDDT` (**obbligatoria**), poi le `RiferimentoNumeroLinea`
  — non `IdDocumento`/`Data` come gli altri riferimenti, che è come lo scriveva
  il pacchetto prima della 0.10.0. Il parser rilegge anche quella forma vecchia.
- **DatiTrasporto** ← `Invoice.transport` (`TransportDetails`): la *fattura
  accompagnatoria*. Vettore (solo se ha P.IVA: `IdFiscaleIVA` è obbligatorio nel
  blocco), mezzo, causale nella lingua del cedente, colli, aspetto, pesi, data e
  ora del ritiro/inizio trasporto, resa Incoterms, indirizzo di resa. Vedi
  [DOCUMENTS.md](DOCUMENTS.md).
- **Allegati** ← `Invoice.attachments` (con `FormatoAttachment` dall'estensione
  e `DescrizioneAttachment`)
- **EsigibilitaIVA** ← `Invoice.exigibility` / `Invoice.split_payment`
- `ImportoPagamento` = `total_payable()` (totale al netto delle ritenute)
- **AltriDatiGestionali** (2.2.1.16, 0.12.0) ← `LineItem.management_data`
  (`ManagementData(kind, text, number, date)`): gli ultimi figli della riga, dopo
  `Natura`, uno per blocco. `TipoDato` fino a 10 caratteri ASCII,
  `RiferimentoTesto` fino a 60 Latin-1, `RiferimentoNumero` con al massimo 11
  cifre intere: un valore che non ci sta ferma il documento con un errore che
  nomina la riga. I codici che contano per SdI e per l'Agenzia sono nelle
  specifiche: `INTENTO` (dichiarazione d'intento, controllo 00477),
  `N.DOC.COMM` (scontrino o documento commerciale già emesso), `NB1`–`NB3`
  (bollo non dovuto), `TARGA`, `INVCONT`, `F24`, `ALI-COMP`… Il modello non li
  restringe. La fattura semplificata non ha il blocco: un documento TD07–TD09
  con `management_data` è rifiutato invece di perderlo.
- **SoggettoEmittente** = `CC` (0.12.0) sui documenti che emette il cessionario
  (`BUYER_ISSUED_TYPES`: TD16–TD20, TD22, TD23, TD28, TD29): «nei casi di
  documenti emessi da un soggetto diverso dal cedente/prestatore va valorizzato»
  (specifiche 1.9.1, 1.6). Su quei tipi anche il **trasmittente** predefinito e
  il **nome del file** sono del cessionario, non del fornitore estero.
- **Natura accanto all'aliquota nel TD16** (0.12.0): il documento integrativo del
  reverse charge interno ripete la natura N6 della fattura ricevuta accanto
  all'aliquota, nella riga e nel riepilogo. È l'unico tipo in cui SdI le accetta
  insieme (00401, 00430); su ogni altro tipo `validate()` lo rifiuta.

**Destinatari esteri** (convenzioni SdI): `CodiceDestinatario = "XXXXXXX"`
automatico quando `buyer.country_code != "IT"` senza codice esplicito; `CAP =
"00000"` quando il CAP estero non è di 5 cifre; `Provincia` omessa fuori
dall'Italia. Per la PA (`FPA12`) il codice destinatario è di 6 caratteri e
`validate()` ne verifica la lunghezza (7 per `FPR12`).

## Quello che lo schema e SdI pretendono (0.10.0)

Il renderer è validato in test contro lo **schema ufficiale 1.2.3**
(`tests/schemas/fatturapa`, specifiche tecniche 1.9) e, dalla 0.12.0, anche
contro l'**1.2.4** (specifiche 1.10) su una matrice di fatture:
ogni tipo documento, ogni natura IVA, riferimenti in ogni ordine, DDT multipli,
trasporto, PA, estero, resi, sconti, testi tipografici. Le regole che ne sono
uscite:

- **Testo solo Latin-1** (`String…LatinType`; alcuni campi solo ASCII). Tutti i
  campi di testo passano da `einvoice.formats.latin.to_latin`: la tipografia si
  riscrive (’ → ', – → -, … → ..., € → EUR), le lettere si piegano quando si
  può (ł → l, ș → s, ő → o), le decorazioni cadono (emoji), e le lettere senza
  grafia latina (cirillico, greco, CJK, thai) **fermano** il documento con un
  errore che nomina campo e caratteri — mai punti interrogativi. Lunghezze
  massime per campo, misurate dopo la riscrittura.
- **Causale** oltre 200 caratteri → più elementi `Causale` (lo schema li ammette
  0..N), spezzati sugli spazi; il parser li ricongiunge.
- **Quantità mai negative** (`QuantitaType` non ha segno): un reso su riga
  negativa esce come quantità positiva a prezzo negativo — stesso importo.
  Quantità fino a 8 decimali: 1,125 kg non diventa più «1.13».
- **IBAN e BIC** senza spazi e in maiuscolo; **codice fiscale** in maiuscolo;
  **IscrizioneREA** letta come «PR-NUMERO» (l'Ufficio deve essere la sigla della
  provincia: un REA illeggibile è un errore, non un file invalido).
- **Beneficiario** è il **primo** elemento di `DettaglioPagamento` (prima della
  0.10.0 era scritto dopo l'importo, dove lo schema lo rifiuta).
- **Partita IVA** scritta normalizzata (senza prefisso paese né spazi).

Controlli di contenuto SdI riprodotti in `validate()` (profilo IT), con il loro
codice: **00425** numero senza cifre (e al massimo 20 caratteri ASCII),
**00418** documento anteriore alla fattura collegata, **00471** cedente uguale
al cessionario per TD01/02/03/06/16–20/24/25/28, DDT senza data.

### I controlli aggiunti nella 0.12.0

Confronto dell'8 dicembre 2026 fra l'Appendice 1 delle specifiche **1.9.1** (in
vigore dal 15 maggio 2026; la 1.10, utilizzabile dall'11 gennaio 2027, non cambia
l'elenco) e ciò che il pacchetto controllava. Aggiunti in `validate()` gli
scarti su contenuti che il pacchetto sapeva produrre:

| Codice | Cosa | Dove |
|---|---|---|
| 00313 | `XXXXXXX` senza un identificativo IVA estero del cessionario: anche il consumatore estero ne vuole uno (SdI non lo verifica) | profilo IT |
| 00330 | una casella `sdixx@pec.fatturapa.it` come `PECDestinatario` | profilo IT |
| 00401 | natura con aliquota: ammessa solo sul TD16 | profilo IT |
| 00413, 00414, 00415 | cassa previdenziale: aliquota 0 senza natura (i valori predefiniti di `SocialSecurityFund`!), natura con aliquota, ritenuta senza `DatiRitenuta` | profilo IT |
| 00420 | natura N6 con scissione dei pagamenti | profilo IT |
| 00424 | aliquota scritta come frazione (0.22) su riga o cassa | profilo IT |
| 00473 | TD29 con cedente estero; TD17/18/19/28 con cedente italiano (ora che il profilo è quello del cessionario) | profilo IT |
| 00476 | FatturaPA fra due parti estere: il profilo del cedente estero non sa niente di SdI | renderer |

Nel catalogo `sdi_codes` entra **00327** (codice fiscale di un gruppo IVA al posto
di quello del partecipante, dalla 1.9.1). Nel SdI simulato entrano **00477** (le
dichiarazioni d'intento che il chiamante mette in `SdiRegistry.invalidated_intents`)
e i controlli dei gruppi IVA **00321, 00322, 00325, 00326, 00327**
(`SdiRegistry.vat_groups`).

Lasciati fuori, con la ragione: la firma (001xx) e l'anagrafe tributaria
(00300–00306, 00311, 00312, 00320–00327, 00323) chiedono archivi che solo
l'Agenzia ha — il simulatore li fa scattare dal registro; l'unicità (00002,
00404, 00409) chiede memoria, e la tiene il registro; 00403 (data futura) dipende
dal giorno di ricezione; 00411 (ritenuta sulla riga) non si può produrre, perché
il renderer non scrive `Ritenuta` di riga; 00419, 00421–00423, 00429, 00430, 00437,
00438, 00443, 00444 sono calcoli che il renderer fa da sé e ricontrolla (00423);
00445 riguarda nature generiche che `VatNature` non ha; 00477 dipende
dall'archivio delle dichiarazioni. La partita IVA del cessionario resta un
rilievo (`check()`), come nelle versioni precedenti.

### Il cessionario come emittente

Per i tipi che emette chi compra (`Invoice.issued_by_buyer`), `validate()` e
`check()` usano il profilo del **cessionario** (`Invoice.issuer()`): un TD17 con
un cedente tedesco è un documento italiano. L'identificativo del cedente estero
non si controlla con le regole del suo paese — SdI non lo verifica («fino a 28
caratteri alfanumerici su cui il SdI non effettua controlli di validità», FAQ
dell'Agenzia) — e il rilievo «cessione intracomunitaria con IVA» non scatta: in
un TD18 l'IVA italiana è lo scopo del documento. Come costruire questi documenti
dalla fattura ricevuta: [PASSIVE_CYCLE.md](PASSIVE_CYCLE.md).

### Versioni delle specifiche: 1.2.3 e 1.2.4 (0.12.0)

Due cambi arrivano a dieci giorni l'uno dall'altro, e seguono due date diverse:

| Dal | Cosa cambia | Quale data conta | Nel pacchetto |
|---|---|---|---|
| 1° gennaio 2027 | il DPR 633/72 è sostituito dal **testo unico IVA** (D.Lgs. 19 gennaio 2026, n. 10, art. 171), il DPR 642/72 dal testo unico D.Lgs. 1 agosto 2025, n. 123 (art. 205) | la **data del documento** | i riferimenti normativi di default |
| 11 gennaio 2027 | SdI accetta le **specifiche 1.10**, schema **1.2.4** (semplificata FSM10 **1.0.3**) | la **data di trasmissione** | `FatturaPASchema`, RF21 |

**Riletto il 25 dicembre 2026.** Le specifiche più recenti pubblicate sono ancora
le 1.10; la pagina dell'Agenzia le dà utilizzabili dall'11 gennaio 2027, con
documenti aggiornati al 24 novembre 2026. Gli schemi 1.2.4 e VFSM10 1.0.3 sono
identici byte per byte a quelli in `tests/schemas/fatturapa`, e non ci sono codici
di scarto, tipi documento o nature nuovi. La data di inizio del testo unico IVA non è
stata spostata: l'art. 171 su Normattiva dice 1° gennaio 2027, e in Gazzetta (fino
al n. 299 del 24 dicembre 2026) non c'è una proroga. La legge di bilancio 2027 e il
decreto milleproroghe non erano ancora pubblicati: vanno riguardati dopo il 31
dicembre.

**Cosa porta lo schema 1.2.4.** Scaricato dall'Agenzia e da fatturapa.gov.it
(identici byte per byte) e confrontato riga per riga con l'1.2.3 l'8 dicembre
2026: cambiano solo le descrizioni (i riferimenti passano al D.Lgs. 10/2026) e si
aggiunge il regime **RF21**, «Regime forfetario di cui all'art. 86 del Decreto
Legislativo n. 117 del 3 luglio 2017» — il forfetario delle organizzazioni di
volontariato e delle associazioni di promozione sociale (art. 86 del Codice del
Terzo settore: ricavi fino a 85.000 euro, niente rivalsa dell'IVA). Tipi
documento, nature, modalità di pagamento, l'ordine degli elementi: invariati. La
FSM10 1.0.3 aggiunge RF21 e toglie un `Art73Type` che nessun elemento usava.
L'elenco dei controlli (Appendice 1) ha gli stessi 65 codici della 1.9.1: nelle
descrizioni cambiano solo i riferimenti normativi. Le fatture verso la PA ne hanno altri
quattro (00302, 00304, 00398, 00399), nell'«Elenco controlli» 2.1 del 20 novembre 2026:
`SDI_ERRORS` li contiene tutti, 69. Il 00460 continua a esonerare
dal tetto di 400 euro della semplificata solo RF19 e RF20: **RF21 ha il tetto**.

**Perché conta la trasmissione.** Il file non dice per quale schema è scritto: la
radice resta `versione="FPR12"`/`"FPA12"`, il namespace è lo stesso. SdI
controlla il formato «per ogni file correttamente ricevuto» (specifiche 1.10,
§1.6), al momento T0. Le specifiche 1.10 sono «utilizzabili dall'11 gennaio
2027»; nessuna fonte dice fino a quando valgono le 1.9.1, ma non serve: lo
schema 1.2.4 accetta tutto quello che accetta l'1.2.3, quindi dall'11 gennaio un
file scritto per l'1.2.3 resta valido. Prima di quel giorno, un file che usa
RF21 è scartato con 00200.

```python
from datetime import date
from einvoice import FatturaPARenderer, FatturaPASchema, build_fattura_xml, fatturapa_schema_for

fatturapa_schema_for(date(2027, 1, 10))     # FatturaPASchema.V1_2_3
fatturapa_schema_for(date(2027, 1, 11))     # FatturaPASchema.V1_2_4
fatturapa_schema_for()                      # quello di oggi

xml = build_fattura_xml(invoice)                                # trasmessa oggi
xml = build_fattura_xml(invoice, transmission_date=date(2027, 1, 12))
xml = build_fattura_xml(invoice, schema="1.2.4")                # forzato
FatturaPARenderer(transmission_date=date(2027, 1, 12)).render(invoice)
```

Senza parametri lo schema è quello del giorno in cui il file viene prodotto: il
renderer scrive un file per spedirlo. Chi prepara oggi un file che partirà un
altro giorno passa la data di invio (o lo schema). Il profilo IT accetta ogni
regime che il pacchetto conosce (`REGIMI_FISCALI`, ora con RF21; quelli dello
schema 1.2.3 sono in `REGIMI_FISCALI_1_2_3`); il renderer, che sa per quale
schema scrive, rifiuta RF21 nell'1.2.3 con un `ValidationError` che dice da
quando si può usare. Cosa usi un ente RF21 fra il 1° e il 10 gennaio 2027 non lo
dice nessuna fonte letta: lo decide il chiamante (trasmettere dall'11, o un
altro regime su indicazione del suo consulente).

Il **mock** fa lo stesso con il suo orologio: `check_sdi_file(...,
received_on=…)` scarta con 00200 un RegimeFiscale che lo schema di quel giorno
non ha, e `MockEnvironment.simulate` scrive il file per il giorno dell'orologio
simulato, non per quello del computer.

### Riferimenti normativi dal 1° gennaio 2027

Il `RiferimentoNormativo` di default di un riepilogo con natura
(`VatNature.exemption_reason_on(data)`) cita il **DPR 633/72** per i documenti
datati fino al 31 dicembre 2026 (`default_exemption_reason`, invariato) e il
**testo unico IVA** da quelli del 1° gennaio 2027 (`testo_unico_reason`). Il
renderer sostituisce il testo di default anche quando arriva come testo esplicito
della riga — è così che `credit_note_for(amount=…)` e la fattura di saldo lo
copiano dalla fattura che seguono — e scrive invece com'è ogni testo scritto dal
chiamante.

La corrispondenza non è ricostruita: ogni articolo del testo unico dichiara nel
titolo la norma che riprende («Esclusioni dal computo della base imponibile
(articolo 15 decreto del Presidente della Repubblica 26 ottobre 1972, n. 633 …)»
è l'art. 29), e le lettere dell'art. 64 c.6 sono state confrontate una per una
con quelle dell'art. 17 c.6 del DPR. Fonte: Normattiva, D.Lgs. 10/2026 vigente,
letto l'8 dicembre 2026; dove lo schema 1.2.4 cita il testo unico nella
descrizione di una natura, gli articoli coincidono (una prova lo controlla).

| Natura | Fino al 31/12/2026 | Dal 1/1/2027 (D.Lgs. 10/2026) | Articolo del TU ← norma ripresa |
|---|---|---|---|
| N1 | art. 15 DPR 633/72 | art. 29 | 29 ← art. 15 DPR |
| N2.1 | artt. 7–7-septies DPR 633/72 | art. 2 c.1, art. 15, artt. 17-20 e 22 | 2, 15, 17-20, 22 ← artt. 7, 7-bis … 7-septies |
| N3.1 | art. 8 DPR 633/72 | art. 45 | 45 ← art. 8 DPR |
| N3.2 | art. 41 DL 331/93 | art. 39 | 39 ← art. 41 DL 331/93 |
| N3.3 | art. 71 DPR 633/72 | art. 50 | 50 ← art. 71 DPR |
| N3.4 | art. 8-bis DPR 633/72 | art. 48 | 48 ← art. 8-bis DPR |
| N3.5 | art. 8 c.1 lett. c DPR 633/72 | art. 45 c.1 lett. d | 45 c.1 d ← art. 8 c.1 c |
| N4 | art. 10 DPR 633/72 | art. 37 | 37 ← art. 10 DPR |
| N5 | art. 36 DL 41/95 | art. 143 | 143 ← art. 36 DL 41/95 |
| N6.1 | art. 74 DPR 633/72 | art. 139 c.7 | 139 ← art. 74 DPR (c.7: rottami) |
| N6.2 | art. 17 c.5 DPR 633/72 | art. 64 c.5 | 64 ← art. 17 DPR |
| N6.3 | art. 17 c.6 lett. a | art. 64 c.6 lett. a | |
| N6.4 | art. 17 c.6 lett. a-bis | art. 64 c.6 lett. b | |
| N6.5 | art. 17 c.6 lett. b | art. 64 c.6 lett. e | |
| N6.6 | art. 17 c.6 lett. c | art. 64 c.6 lett. f | |
| N6.7 | art. 17 c.6 lett. a-ter | art. 64 c.6 lett. c | |
| N6.8 | art. 17 c.6 lett. d-bis/ter/quater | art. 64 c.6 lett. g/h/i | |

N2.2, N3.6, N6.9 e N7 non citavano un articolo e restano come erano. Due note che
il pacchetto non trasforma in regole: il comma 8 dell'art. 64 limita le lettere
e)–i) (cellulari, elettronica, energia: N6.5, N6.6, N6.8) alle operazioni
effettuate fino al 31 dicembre 2026, come già l'art. 17 c.6 del DPR; e cosa
scrivere su una nota del 2027 che rettifica un'operazione del 2026 nessuna fonte
letta lo dice: il pacchetto segue la data del documento.

**Testi salvati dai prodotti.** Un `exemption_reason` scritto a mano che su un documento
dal 2027 cita il DPR 633/72, il DPR 642/72, il DL 331/93, il DL 41/95 o la L. 190/2014
(forfettari) è scritto com'è, e `check()` lo segnala con il rilievo
`legal_reference_repealed`. Il rilievo non blocca: SdI non legge il testo, e «ex art. 10
DPR 633/72» accanto all'articolo nuovo è una forma legittima, che usa anche lo schema
dell'Agenzia. Tace se il testo cita anche il testo unico. Gli articoli nuovi, legge per
legge, sono in [TAXES.md](TAXES.md#dal-1-gennaio-2027).

**In lettura.** Il parser rilegge ora il `RiferimentoNormativo` dei riepiloghi
sulla prima riga del suo (aliquota, natura): prima restava nel file, e riemettere
una fattura ricevuta sostituiva «Esente art. 10 n. 18» con il testo di default.
Il testo di default per la data del documento non torna come testo esplicito: lo
riproduce il renderer dalla natura.

## Fattura semplificata (FSM10)

`TD07`, `TD08` e `TD09` escono nello schema della **fattura semplificata**
(`FatturaElettronicaSemplificata`, versione `FSM10`): è il tipo a decidere lo
schema, `build_fattura_xml` e il renderer `fatturapa` non vanno cambiati. Il
cessionario è identificato dalla sola partita IVA o dal solo codice fiscale;
ogni riga diventa una voce con l'importo **IVA inclusa** e l'aliquota. Limite di
400 euro (controllo **00460**), non applicato a `RF19`/`RF20` e alle rettifiche
(`RF21`, il forfetario del Terzo settore, il tetto ce l'ha: il 00460 delle
specifiche 1.10 non lo esonera). Lo schema è FSM10 1.0.2 per i file trasmessi
fino al 10 gennaio 2027, 1.0.3 dall'11 (stesse regole della fattura ordinaria).
Ritenuta, cassa previdenziale, dati di trasporto e pubblica amministrazione non
hanno un elemento in cui andare e vengono rifiutati. Dettagli in
[COMMERCE.md](COMMERCE.md).

Anche il telefono del cedente (`Party.phone` → `Contatti/Telefono`) è scritto
solo se sta nei 5–12 caratteri del tracciato: un numero tagliato è peggio di
nessuno.

## Firma e trasmissione

L'XML prodotto **non è firmato**. Verso la pubblica amministrazione (`FPA12`)
la firma qualificata CAdES (`.xml.p7m`) o XAdES è obbligatoria; fra privati
(`FPR12`) è facoltativa, e SdI accetta il file così com'è. Chi firma lo stesso
passa anche dai controlli sul certificato: uno scaduto fa scartare la fattura.
La firma la fanno i portali (vedi [TRANSPORT.md](TRANSPORT.md)), oppure la
integri come `Signer` nell'`EInvoiceEngine` ([SIGNING.md](SIGNING.md)). L'export
su file (`transport "file"`) genera l'XML da firmare o da caricare.

Per estendere: aggiungi i campi al dataclass (`models.py`) e il blocco
nell'ordine **esatto** dell'XSD (sequence-bound). `tests/test_fatturapa.py`
mostra come verificare struttura e totali.

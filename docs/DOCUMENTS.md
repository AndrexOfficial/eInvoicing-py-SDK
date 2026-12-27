# Preventivi, pro forma, DDT, fatture e note di credito

Cinque documenti accompagnano una vendita, e solo due sono fiscali.

```
Quote ──► ProForma ──► Invoice ──► credit_note_for(invoice)
  │                      ▲
  └──► DeliveryNote ─────┘   deferred_invoice([ddt, ddt, …])      (TD24)
```

| Documento | Classe | Fiscale | Va a SdI / Peppol | Stato iniziale |
|---|---|---|---|---|
| Preventivo | `Quote` | no | **mai** | `draft` |
| Fattura pro forma | `ProForma` | no | **mai** | `issued` |
| Documento di trasporto (DDT) | `DeliveryNote` | no | **mai** | `issued` |
| Fattura (TD01, TD24 differita, …) | `Invoice` | sì | sì | — (lo dà SdI) |
| Nota di credito (TD04) | `Invoice` con `DocumentType.CREDIT_NOTE` | sì | sì | — (lo dà SdI) |

## Perché tipi separati e non un `Invoice` con un flag

Preventivo e pro forma hanno quasi tutti i campi di una fattura, e il duck
typing li renderebbe volentieri. Ma **una pro forma trasmessa per errore è una
fattura**: SdI la accetta, entra nei registri del cliente, e annullarla richiede
una nota di credito. Per questo ogni renderer fiscale (`build_fattura_xml`,
`build_ubl_xml`, `build_cii_xml`, `get_renderer(...).render`) rifiuta con
`RenderError` tutto ciò che non è un `Invoice`, prima di scrivere un byte:

```python
build_fattura_xml(proforma)
# RenderError: FatturaPA: rappresenta solo fatture e note di credito, non un
# documento 'proforma'. Una pro forma o un preventivo si convertono prima in
# fattura (to_invoice), un DDT si fattura con deferred_invoice().
```

## Stessi totali, per costruzione

`Quote`, `ProForma` e `Invoice` sommano con **lo stesso codice**
(`models._TotalsMixin`): `vat_summary()`, `taxable_total()`, `tax_total()`,
`total_document()`, `total_payable()`. Un preventivo che dice 1.220,00 e diventa
una fattura da 1.219,99 è un preventivo di cui nessuno si fida più; due
implementazioni della stessa somma finiscono sempre per divergere di un
centesimo. Preventivo e pro forma possono portare anche cassa previdenziale,
ritenuta e bollo: il preventivo di un professionista mostra il netto a pagare.

## Conversioni

Tutte restituiscono un documento **nuovo** (copia profonda: modificare la
fattura non tocca il preventivo) e **non validano**: un'offerta a un potenziale
cliente può non avere i dati fiscali che la fattura richiederà, e il posto
dove dirlo è `Invoice.validate()`, al momento dell'emissione.

```python
quote = Quote("PR-3/2026", date(2026, 9, 1), seller, buyer, lines,
              valid_until=date(2026, 9, 30), notes="Acconto del 30% alla conferma")

proforma = quote.to_proforma(number="PF-7/2026", date=date(2026, 9, 5))
invoice  = proforma.to_invoice(number="12/2026", date=date(2026, 9, 12))
ddt      = quote.to_delivery_note(number="DDT-12/2026", date=date(2026, 9, 20),
                                  transport=TransportDetails(...))
```

- **Il numero e la data sono sempre quelli nuovi.** Una fattura si numera nella
  serie delle fatture e si data quando si emette: non eredita nulla dal
  preventivo.
- Con `mention_source=True` (default) la causale cita il documento d'origine
  nella lingua del cedente: «Preventivo N. PR-3/2026 — 01/09/2026».
- Qualunque campo si può sovrascrivere per parola chiave: `to_invoice(...,
  payments=[...], recipient_code="ABCDEFG")`.
- `ProForma.document_type` dice che fattura diventerà (TD01, o TD06 per la
  parcella di un professionista); una pro forma di una nota di credito non
  esiste e `validate()` la rifiuta.
- `to_delivery_note(include_prices=True)` produce un **DDT valorizzato**:
  prezzo, aliquota e sconti di riga viaggiano con la merce, così la fattura
  differita non deve chiederli di nuovo. Lo sconto di riga non si perde per
  strada: perderlo qui sarebbe un sovrapprezzo sulla fattura.
- **La riga passa intera** (0.13.0): tutto ciò che una riga di DDT e una di
  fattura hanno in comune (codici, tipo del codice, motivo di esenzione,
  `management_data`, categoria) va e torna. Prima il tipo del codice e gli
  `AltriDatiGestionali` si perdevano nel DDT.

## Il DDT (DPR 472/1996)

`DeliveryNote.validate()` pretende ciò che la norma chiede (art. 1 c.3): la data,
generalità del cedente e del cessionario (nome e indirizzo, o un luogo di
destinazione), descrizione e quantità dei beni e, se il trasporto è a cura del
vettore, i dati del vettore. Il numero non è in quell'elenco, ma la fattura
differita lo deve citare: un DDT senza numero è rifiutato anche lui. Il decreto
resta in vigore nel 2027: il testo unico IVA lo cita (art. 72 c.4 lett. a) e non
lo abroga. Il resto di `TransportDetails` è quello che ogni DDT stampato porta
comunque:

| Campo | Significato | FatturaPA (fattura accompagnatoria) |
|---|---|---|
| `reason` / `reason_text` | causale del trasporto (vendita, conto visione, reso, …) | `CausaleTrasporto` |
| `by` | trasporto a cura di mittente / destinatario / vettore | — (perdita dichiarata) |
| `carrier` | vettore: denominazione, P.IVA, CF, licenza di guida | `DatiAnagraficiVettore` |
| `means` | mezzo di trasporto | `MezzoTrasporto` |
| `packages` | numero colli (1–9999) | `NumeroColli` |
| `goods_appearance` | aspetto esteriore dei beni | `Descrizione` |
| `gross_weight` / `net_weight` / `weight_unit` | pesi (fino a 9999,99) | `PesoLordo` / `PesoNetto` / `UnitaMisuraPeso` |
| `start` | data e ora di inizio trasporto | `DataOraRitiro` + `DataInizioTrasporto` |
| `freight` | porto franco / assegnato | — (perdita dichiarata) |
| `incoterm` | resa Incoterms (tre lettere) | `TipoResa` |
| `delivery_address` | luogo di destinazione | `IndirizzoResa` |

La causale del trasporto non è un'etichetta: il DDT è anche il documento che
vince la **presunzione di cessione** (DPR 441/1997) per i beni che escono dai
locali senza essere venduti — «conto visione», «riparazione», «conto
lavorazione».

Su un cedente italiano il numero del DDT è controllato contro FatturaPA
(massimo 20 caratteri ASCII), perché la fattura differita lo scriverà in
`DatiDDT/NumeroDDT`: un DDT numerato in un modo che la fattura non può citare si
scopre un mese dopo. Un reso è un DDT con causale «reso» e **quantità
positive**, non una quantità negativa.

`check()` segnala senza bloccare: trasporto iniziato prima della data del DDT
(va emesso prima dell'inizio del trasporto), cessionario senza P.IVA né codice
fiscale, vettore senza P.IVA.

## La fattura differita

Una fattura sola per le consegne di un mese allo stesso cliente, ciascuna
documentata da un DDT, emessa entro il 15 del mese dopo. La norma è l'art. 72 c.4
lett. a) del testo unico IVA (D.Lgs. 10/2026) per i documenti datati dal 1°
gennaio 2027, l'art. 21 c.4 lett. a) DPR 633/72 per quelli di prima. Il contenuto
è lo stesso; i rilievi citano l'articolo giusto per la data del documento.

```python
for gruppo in group_for_deferred(ddt_da_fatturare):         # 0.13.0
    gruppo.buyer, gruppo.period_start, gruppo.period_end    # chi, e quale mese
    gruppo.issue_by                                         # il 15 del mese dopo
    fattura = gruppo.to_invoice(number=numero, date=oggi)

fattura = deferred_invoice([ddt_1, ddt_2, ddt_3], number="15/2027",
                           date=date(2027, 1, 11))          # un gruppo già scelto
```

**`group_for_deferred(notes, by="month")`** divide i DDT in ciò che può stare su
una fattura sola: un `DeferredGroup` per cedente, cessionario, valuta e mese
solare della **data del DDT**. Il cessionario è lo stesso quando ha la stessa
partita IVA (o, senza, lo stesso codice fiscale; senza nemmeno quello, lo stesso
nome). L'ordine è sempre quello, comunque arrivino i DDT: il mese più vecchio, poi
il cliente per nome, e nel gruppo i DDT per data e per numero, con il 9 prima del
10. `gruppo.notes` si passa così com'è a `deferred_invoice`; `gruppo.priced` dice
se ogni riga ha già il suo prezzo, e se no serve `pricing=`. Raggruppa ciò che
riceve: un DDT già fatturato, un reso, un trasferimento fra magazzini, una merce in
conto visione non ancora accettata li toglie chi chiama.

`deferred_invoice`:

- elenca le righe di tutti i DDT, in ordine di data e di numero, e cita ogni DDT in
  `DatiDDT` con numero, data e, quando i DDT sono più d'uno, le righe della fattura
  che copre (`RiferimentoNumeroLinea`);
- **non tocca le righe**: quantità, prezzo, aliquota, sconti e codici sono quelli
  del DDT;
- porta con sé i riferimenti dei DDT (l'ordine del cliente → `DatiOrdineAcquisto`)
  con le righe che coprono (0.13.0: prima l'ordine di un DDT risultava l'ordine di
  tutta la fattura);
- **rifiuta** DDT di cedenti o cessionari diversi, in valute diverse, o lo
  stesso DDT due volte;
- prezza le righe senza prezzo con `pricing=lambda line: (prezzo, aliquota)`
  (o `(prezzo, aliquota, natura)`); senza, l'errore le elenca.

### I termini di emissione

| Funzione (0.13.0) | Termine | Norma: dal 2027 / fino al 2026 |
|---|---|---|
| `immediate_invoice_deadline(performed_on)` | 12 giorni dall'operazione (TD01) | art. 72 c.4 D.Lgs. 10/2026 / art. 21 c.4 DPR 633/72 |
| `deferred_invoice_deadline(delivered_on)` | il 15 del mese dopo la consegna (TD24) | lett. a / lett. a |
| `triangular_invoice_deadline(delivered_on)` | la fine del mese dopo (TD25: beni consegnati a un terzo per il tramite del proprio cedente) | lett. b / lett. b |
| `takings_transmission_deadline(day)` | 12 giorni dall'operazione, per trasmettere i corrispettivi | art. 82 c.9 D.Lgs. 10/2026 / art. 2 c.6-ter D.Lgs. 127/2015 |

Restituiscono il giorno scritto nella legge e non lo spostano quando cade di sabato
o in un festivo: chi emette entro quel giorno è in regola in ogni caso.

Vengono da `einvoice.deadlines`, che dà anche l'articolo da citare per un documento di
una certa data: `deferred_invoice_law(date(2027, 1, 11))` è «art. 72 c.4 lett. a D.Lgs.
10/2026», per il 31 dicembre 2026 è «art. 21 c.4 lett. a DPR 633/72». Per gli altri
termini ci sono `immediate_invoice_law`, `triangular_invoice_law` e
`takings_transmission_law`. Fonte: artt. 72, 82, 170 e 171 del
[testo unico IVA](https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:decreto.legislativo:2026-01-19;10)
e art. 2 del [D.Lgs. 127/2015](https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:decreto.legislativo:2015-08-05;127~art2)
su Normattiva, letti il 25 e il 26 dicembre 2026.

`Invoice.check()` usa le stesse funzioni. Sono rilievi, non errori: SdI non li
controlla, e un documento può dover essere emesso comunque.

| Rilievo | Quando |
|---|---|
| `deferred_mixed_months` | DDT di mesi diversi nella stessa fattura |
| `deferred_late` | una TD24 oltre il 15 del mese dopo, una TD25 oltre la fine (fino alla 0.12.1 anche la TD25 era misurata sul 15) |
| `deferred_before_delivery` | una fattura datata prima dell'ultimo DDT |
| `immediate_late` (0.13.0) | una **TD01** italiana che cita un DDT di più di dodici giorni prima: il giorno sarebbe giusto per una TD24, il tipo no |

In UBL/CII il riferimento al DDT (BT-16) è **uno solo** (UBL-SR-03): la fattura
cita il primo; tutti restano nel modello e in FatturaPA.

## Più codici sullo stesso articolo (0.13.0)

Un ricambio ha il codice del magazzino, quello del produttore, quello del
costruttore dell'auto e un EAN. Il principale resta in `article_code`, gli altri
vanno in `article_codes`:

```python
LineItem("Pastiglie freno anteriori", 2, Decimal("80.00"), 22, "PZ",
         article_code="DEM-FR-001",
         article_codes=[ArticleCode("PRODUTTORE", "DEMO-85020"),
                        ArticleCode("EAN", "4006381333931"),
                        ArticleCode("OE", "DEMO 698 151"),
                        ArticleCode("CLIENTE", "OFF-77")])
```

`kind` è testo libero. Questi il pacchetto li riconosce, comunque siano scritti
(maiuscole, spazi e trattini non contano), e in UBL e CII danno al codice il
campo che EN 16931 ha per lui:

| `kind` | Anche | FatturaPA | UBL e CII |
|---|---|---|---|
| `article_code` (tipo `article_code_type`, `INTERNO` se non detto) | | il primo `CodiceArticolo` | codice del venditore (BT-155) |
| `EAN` | `GTIN`, `UPC`, `BARCODE`, `EAN-13`… | `CodiceArticolo` | identificativo standard con schema 0160 (BT-157), se la cifra di controllo è giusta |
| `PRODUTTORE` | `COSTRUTTORE`, `MANUFACTURER`, `MPN` | `CodiceArticolo` | classificazione, lista `MF` (BT-158) |
| `OE` | `OEM`, `OEN`, `ORIGINALE` | `CodiceArticolo` | classificazione, lista `BZ` (BT-158) |
| `CLIENTE` | `ACQUIRENTE`, `COMMITTENTE`, `CESSIONARIO` | `CodiceArticolo` | codice del compratore (BT-156) |
| `CPV` | | `CodiceArticolo` | classificazione, lista `STI` (BT-158) |
| qualunque altro | | `CodiceArticolo`, com'è scritto | attributo dell'articolo (BG-32), che in lettura torna fra i `management_data` |

- In FatturaPA tipo e valore hanno al massimo 35 caratteri, e il tipo solo ASCII:
  uno più lungo è un errore che nomina la riga, non un codice tagliato.
- Un codice ripetuto con lo stesso tipo e valore si scrive una volta sola.
- KSeF ha posto per il codice interno (`Indeks`) e il GTIN, Facturae per uno solo
  (`ArticleCode`), il profilo Factur-X BASIC per il GTIN: gli altri lì non si
  scrivono.
- **Nessuna conversione ne perde uno**: preventivo, DDT, fattura differita, nota di
  credito e di debito, integrazione, conto diviso, ricevuta. Chi deriva una riga da
  un'altra usi `riga.with_changes(quantity=…)`, che copia tutto il resto: una riga
  ricostruita campo per campo dimentica il prossimo campo che si aggiunge.
- `riga.all_article_codes()` li dà tutti in ordine, `riga.main_article_code()` il
  primo.

## Sconti in percentuale (0.13.0)

Un listino ragiona in percentuali, una riga di fattura in euro.
`percent_discounts` fa il conto:

```python
LineItem("Kit distribuzione", 3, Decimal("214.00"), 22, "PZ",
         discounts=percent_discounts("214.00", 3, 50, 10))      # «50+10»
# 642,00 − 321,00 − 32,10 = 288,90
```

- Gli sconti si applicano **uno dopo l'altro**: «50+10» lascia il 45% del prezzo,
  non il 40%. Uno sconto a zero (la colonna vuota di un listino) si salta.
- L'arrotondamento è **uno solo per riga**, al centesimo, sul netto. Arrotondare
  ogni passaggio per conto suo sposta la riga di un centesimo: 1,13 meno 50+10+5
  vale 0,48, e passo per passo verrebbe 0,47.
- Quello che conta è `AllowanceCharge.amount`, sul totale della riga.
  `AllowanceCharge.percent` dice da dove viene, e si può impostare anche a mano.
- La percentuale arriva sul PDF («Sconto 50%»), in FatturaPA (`Percentuale` accanto a
  `Importo`), in UBL e CII (con la sua base) e nel JSON, e torna in lettura.
  Facturae e KSeF portano solo l'importo. Su uno sconto di **documento** resta nel
  JSON e basta.
- **Se la percentuale non porta all'importo** (più di un centesimo di differenza)
  non si scrive e non si stampa: accanto a un importo diverso sarebbe un secondo
  prezzo. `check()` lo dice con `discount_percent`.

## La nota di credito

```python
credit_note_for(invoice, number="NC-1/2026", date=date(2026, 10, 3))                 # tutta
credit_note_for(invoice, number="NC-2/2026", date=..., lines={1: Decimal("3")})      # 3 pezzi della riga 2
credit_note_for(invoice, number="NC-3/2026", date=..., amount=Decimal("150.00"))     # 150 € IVA inclusa
```

- **Intera**: righe, sconti di documento, cassa e ritenuta specchiati — il
  riepilogo IVA della nota è quello della fattura.
- **Per righe** (indici da 0): la merce tornata indietro; gli sconti di riga si
  riducono in proporzione alla quantità.
- **Per importo**: l'importo lordo si ripartisce sulle aliquote della fattura in
  proporzione al loro peso, una riga per aliquota, al centesimo (resto maggiore).
  Stornare tutto a un'aliquota sola è l'errore che la funzione esiste per
  evitare: su un conto di cibo al 10% e vino al 22% sposterebbe IVA da
  un'aliquota all'altra. A certe aliquote alcuni importi lordi non hanno una
  scomposizione netto+IVA esatta al centesimo: dalla 0.12.0 il centesimo va
  nell'arrotondamento e la nota dice l'importo chiesto.
- Su una fattura con ritenuta o cassa lo storno parziale **per importo** è
  rifiutato: l'importo da solo non dice come ripartirle. Si indicano le righe.
- Il bollo non si copia: era dovuto sulla fattura e la nota non lo rimborsa.
- **Dalla 0.12.0** la nota per importo dice esattamente l'importo chiesto (il
  centesimo va nell'arrotondamento), la nota intera copia anche l'arrotondamento
  della fattura, il tipo predefinito è TD08 su una semplificata, e con
  `already_credited=[note]` la somma delle note non supera mai la fattura in
  soldi, per aliquota e per riga; `credit_balance` dice quanto resta. Vedi
  [SALES.md](SALES.md#le-note-di-credito-non-superano-mai-la-fattura).
- La nota cita la fattura (`DatiFattureCollegate`) e non può esserle anteriore
  (SdI scarta con **00418**). Non si storna una nota di credito: per annullarla
  si emette una nuova fattura.

## Stati

`initial_status(kind)`, `next_statuses(kind, stato)`, `can_transition(...)`,
`transition(...)` (solleva `IllegalTransition` con gli stati ammessi):

| Documento | Da | A |
|---|---|---|
| Preventivo | `draft` | `sent`, `accepted`, `rejected`, `converted`, `cancelled` |
| | `sent` | `draft`, `accepted`, `rejected`, `expired`, `converted`, `cancelled` |
| | `accepted` | `converted`, `cancelled` |
| | `expired` | `sent`, `cancelled` |
| | `rejected`, `converted`, `cancelled` | — |
| Pro forma | `issued` | `converted`, `cancelled` |
| DDT | `issued` | `invoiced`, `cancelled` |

Un DDT nasce `issued`: una bolla che ha viaggiato con la merce non torna bozza.
Gli stati dei documenti fiscali li dà SdI (`InvoiceState`), non questa tabella.

La **numerazione** resta al chiamante: una sequenza senza buchi è una riga di
database con il suo lock, non qualcosa che un pacchetto senza stato può
garantire.

## JSON e PDF

`document_to_dict` / `document_from_dict` (e le varianti `_json`) scrivono e
rileggono tutti e cinque i documenti con un discriminante `"kind"`; un JSON
senza `kind` è una fattura, come ogni JSON scritto prima della 0.10.0.

`document_pdf(doc)` stampa qualunque documento (A4, 31 lingue, logo):
il preventivo con la validità e lo spazio «per accettazione»; la pro forma con
la dichiarazione che **non è una fattura**; il DDT con cedente, cessionario,
destinazione, dati del trasporto, righe (con i prezzi solo se valorizzato) e le
tre firme — conducente, vettore, destinatario; fattura e nota di credito col
proprio titolo, i riferimenti, sconti, ritenuta e netto a pagare, il bollo
virtuale sotto i totali (non fra le voci che li compongono: lo versa chi emette),
e la modalità di pagamento con IBAN. Dalla riga di comando: `einvoice pdf doc.json`.

### Il vestito del PDF (0.13.0)

```python
document_pdf(fattura,
             branding=PdfBranding(layout="modern", logo="logo.png", accent="#0B5FA5", watermark="DEMO",
                                  notice="Documento dimostrativo: non valido ai fini fiscali",
                                  localized_numbers=True),
             info=[("Veicolo", "Utilitaria 1.2"), ("Rappresentante", "Zona Nord"),
                   ("Giro", "Bergamo 2"), ("Riferimento ordine", "OC-900")])
```

| Opzione | Cosa fa |
|---|---|
| `PdfBranding.layout` | l'impaginazione: `"classic"`, quella di sempre e il valore predefinito, o `"modern"` (sotto). Un nome che non esiste è un `ValidationError` |
| `PdfBranding.accent` | il colore dell'azienda, `#RRGGBB`: titolo, filetto dell'intestazione, totale. Un colore che su bianco non si legge (contrasto sotto 4,5:1) tinge solo i filetti e il testo resta nero. Un valore che non è un colore è un `ValidationError` prima di disegnare |
| `PdfBranding.watermark` | una scritta diagonale grigio chiaro su ogni pagina, **sotto** a testi e cifre |
| `PdfBranding.notice` | un avviso in un riquadro sottile sotto l'intestazione, solo in prima pagina |
| `PdfBranding.localized_numbers` | le cifre come le scrive la lingua del documento: «1.234,56» in italiano, «1,234.56» in inglese (`number_marks`, 31 lingue dal CLDR di Unicode). Spento, «1 234.56» in tutte, come sempre |
| `info=` | coppie (etichetta, valore) accanto alle parti; una coppia senza valore non si stampa. C'è su `document_pdf`, `invoice_pdf`, `quote_pdf`, `proforma_pdf` e `delivery_note_pdf` |

Senza queste opzioni il disegno è quello di prima. `receipt_pdf` usa filigrana e
avviso, non il colore né l'impaginazione: imita la carta della termica e ripete parola
per parola le sue righe, dove le cifre hanno sempre il segno decimale della lingua.

**L'impaginazione «modern»** dice le stesse cose, con gli stessi testi e le stesse cifre,
in un altro ordine visivo:

- una testata nel colore dell'azienda, il titolo e il numero in grande, cedente e
  cessionario in due riquadri affiancati, le righe `info` e il trasporto in una fascia
  sotto. Per un soggetto italiano «P.IVA» e «C.F.» stanno accanto al loro numero;
- la tabella delle righe con l'intestazione in tinta, ripetuta su ogni pagina, le righe
  alternate e i numeri allineati a destra;
- il riepilogo IVA aliquota per aliquota, con la norma delle operazioni senza imposta, e il
  totale in evidenza;
- le rate in tabella: mezzo di pagamento, scadenza, importo. Per un bonifico anche IBAN,
  BIC e banca, e l'intestatario se non è il cedente;
- «Pagina 1 di 3» su ogni pagina;
- sul DDT valorizzato il totale imponibile, che il cliente ritroverà in fattura.

Vale per fatture, note di credito e di debito, preventivi, pro forma e DDT. Il colore è
quello di `accent`, o un blu notte se manca.

Cosa si trova in più sulla pagina, senza chiederlo, in tutte e due le impaginazioni:

- il **titolo del documento** per ogni tipo: «Fattura differita» per TD24 e TD25, le
  integrazioni e le autofatture (TD16–TD29) con il loro nome. TD01 resta «Fattura»;
- ogni **pagamento** con il suo nome (MP01–MP23) e, quando le rate sono più d'una, con il
  suo importo: «RiBa (MP12) · Scadenza 28/02/2027 · 189.22 EUR»;
- un documento che emette il cessionario (TD16–TD20, TD22, TD23, TD28, TD29) nella
  **lingua di chi lo emette**: l'integrazione di una fattura tedesca esce in italiano;
- i **codici** dell'articolo, in piccolo sotto la descrizione (sul DDT il principale
  ha la sua colonna), e l'unità di misura accanto alla quantità;
- in una fattura differita, sopra le righe di ogni consegna, il **DDT** da cui
  vengono; se le righe continuano sulla pagina dopo, l'intestazione si ripete;
- dalla seconda pagina il numero del documento, la data e chi lo emette, e su ognuna
  «1/3»; una riga non si spezza dai suoi sconti e il totale non resta da solo su una
  pagina;
- un **prezzo unitario** con tre o quattro decimali li mostra: «10 × 3.33 = 33.33»
  non tornava. Un prezzo ricavato da uno IVA inclusa, che ne ha sei, resta al
  centesimo.

## Cosa non c'è

- **Formati elettronici per preventivo e DDT** (UBL `Quotation`,
  `DespatchAdvice` / Peppol BIS Despatch Advice): in Italia il DDT non si
  trasmette a SdI, e i canali che li usano (per esempio il nodo NSO della sanità
  pubblica) hanno regole proprie che questo pacchetto non modella.
- **Le scadenze di legge dello storno** (art. 26 DPR 633/72, dal 2027 art. 92 del
  testo unico IVA): il termine di un anno vale solo per alcune cause della
  variazione, che il documento non dice.

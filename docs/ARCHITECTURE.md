# Architettura

Motore di **e-invoicing multicanale**: un dominio fiscale unico, indipendente da
paese e canale, con due layer di adattamento intercambiabili.

## I tre livelli

```
                         EInvoiceEngine  (orchestratore)
   ┌───────────────┬──────────────────────────┬───────────────────────────┐
   │  CORE DOMAIN  │      FORMATS (render)     │     TRANSPORT (channels)  │
   ├───────────────┼──────────────────────────┼───────────────────────────┤
   │ Invoice       │ InvoiceRenderer           │ Transport                 │
   │ (EN16931)     │  ├─ FatturaPARenderer     │  ├─ FileExportTransport   │
   │ Lifecycle     │  ├─ UBL / CII (EN16931)   │  ├─ FattureInCloud, Aruba │
   │ Notification  │  ├─ KsefRenderer (FA(3))  │  ├─ PEC, SdICoop (SdI)    │
   │ (esiti)       │  ├─ FacturaeRenderer      │  ├─ Peppol AP, KSeF       │
   │ audit trail   │  └─ VerifactuRenderer     │  ├─ VERI*FACTU (AEAT)     │
   │               │ RenderedDocument(bytes)   │  └─ get_transport("aruba")│
   └───────────────┴──────────────────────────┴───────────────────────────┘
        nessuna dep            nessuna dep              httpx (opzionale)
```

1. **Core domain** — un solo modello `Invoice` (allineato a EN 16931) +
   `Lifecycle` (macchina a stati + audit + notifiche normalizzate). Non modella
   "l'Italia nel database": i campi IT (ritenuta, bollo, natura, split payment,
   regime) sono opzionali e convivono con altri paesi.
2. **Formats / renderers** — trasformano il modello nei byte di uno standard
   (FatturaPA, UBL/Peppol BIS, …). Il rendering è **separato dal trasporto**: lo
   stesso UBL può andare su PEPPOL o essere esportato su file.
3. **Transport / channels** — consegnano il documento su un canale (SdI via
   provider, PEPPOL Access Point, portale, file) e normalizzano gli esiti.
   Firma e conservazione sono pluggable (`Signer`, `ArchiveStore`).

L'**`EInvoiceEngine`** lega i tre: `validate → render → [sign] → transmit →
[archive]`, facendo avanzare la macchina a stati e registrando l'audit.

## Macchina a stati unica

```
draft → validated → [signed] → queued → sent ─┬─ delivered ─┬─ accepted ─┐
                                  │            ├─ rejected   ┘            ├─ archived
                       (failed) ──┘            └─ not_delivered ──────────┘
```

Le notifiche asincrone (RC consegna, NS scarto, MC mancata consegna, NE/EC esito,
DT decorrenza termini) sono normalizzate in `Notification` e applicate uniforme­
mente: `lifecycle.apply(notification)`. Ogni transizione è un evento immutabile
in `lifecycle.audit_trail()` — è il vero valore del modulo (audit/riconciliazione
perfetti, indipendenti dal canale).

## Mappa dei moduli

```
einvoice/
├── models.py        Invoice + Party/Address/LineItem/Payment + AllowanceCharge,
│                    WithholdingTax, DocumentReference, Attachment, BankAccount, VatSummary
├── enums.py         DocumentType, VatNature, PaymentMeans, WithholdingType,
│                    InvoiceState, NotificationType (+ map verso UNCL/EN16931)
├── money.py         helper Decimal
├── countries.py     CountryProfile + EInvoicingRegime (30 paesi) + renderer_for_country
├── taxid.py         validazione tax-id: cifra di controllo (20 paesi) o struttura
├── serde.py         JSON ⇄ Invoice (importi come stringhe, enum come codici)
├── parsing.py       XML → Invoice: rileva il formato e lo rilegge (FatturaPA, UBL, CII,
│                    FA(3), Facturae)
├── cli.py · _cli_providers.py   python -m einvoice / comando `einvoice`
├── lifecycle.py     Lifecycle (state machine) + LifecycleEvent + Notification
├── naming.py        sdi_filename / to_base36 / safe_filename
├── rates.py         aliquote IVA per categoria di prodotto (Allegato III)
├── reference.py     viste JSON dei dati di riferimento, per le UI di setup
├── _xml.py          lettura dell'XML ricevuto: niente entità né DTD esterne, errori
│                    sempre ValidationError (vedi «Ciò che arriva da fuori»)
├── _fields.py · _messages.py · _clock.py   conversioni dei campi, messaggi senza dati
│                    personali, orari italiani senza fuso
├── formats/         base.py (InvoiceRenderer + registry, xml_text)
│                    fatturapa.py · ubl.py · cii.py · latin.py (testo Latin-1)
│                    ksef.py / ksef_read.py   FA(3) per la Polonia
│                    facturae.py / facturae_read.py   Facturae 3.2.2 per la Spagna
│                    catalog.py  cosa è ogni renderer
├── verifactu/       registri, impronta concatenata, messaggio e QR VERI*FACTU
├── transport/       base.py (Transport + Signer/ArchiveStore + Notification norm.)
│                    environment.py  produzione, sandbox, simulatore: quale e perché
│                    _http.py (ritentativi, segreti, TLS) · _gate.py (l'ultimo controllo
│                    prima della rete) · _sdi.py (nomi e ricevute SdI)
│                    file_export.py · fattureincloud.py · aruba.py · zucchetti.py
│                    peppol.py · generic_hub.py · registry.py
│                    pec.py · sdicoop.py · ksef.py · verifactu.py
│                    adapters/  un modulo per ogni piattaforma che la configurazione
│                    dell'hub non basta a descrivere
│                    inbound.py  fatture ricevute, prove da conservare, risposte
│                    account.py · trial.py · rehearsal.py  le credenziali di prova a
│                    parte, dove si fa la prova, la prova generale
│                    webhooks.py · events.py · wire.py · diagnosis.py  webhook firmati,
│                    log delle richieste, che cosa farebbe un invio
│                    providers.py · presets/  le schede delle piattaforme, con le fonti
├── simulator/       i server finti dei fornitori, per provare senza un account
├── signer.py · _cades.py · _asn1.py   CAdES .p7m (opz.) ed estrazione del .p7m
│                    ricevuto (senza dipendenze)
├── xades.py         firma e verifica XAdES-EPES della Facturae (extra [xades])
├── conservation.py  pacchetto di conservazione
├── notifications.py · sdi_codes.py   ricevute SdI e codici di scarto
├── documents.py     preventivi, pro forma, DDT, note di credito, credit_balance
├── deadlines.py     entro quando si emette una fattura, e l'articolo che lo dice
├── units.py         unità di misura: dal testo della riga al codice UN/ECE e ritorno
├── commerce.py      acconti e saldo, note di debito, fattura da scontrino, rimborsi,
│                    sequenze, incassi di giornata
├── receipt.py · _receipt_text.py · pos.py · devices.py · bills.py   scontrino e suo
│                    testo, punto cassa, conto diviso
├── deposits.py · vouchers.py · subscriptions.py  caparre, buoni, abbonamenti
├── stamp_duty.py · intent.py · variations.py · integrations.py
│                    bollo, dichiarazione d'intento, note di variazione, TD16-TD20/TD27
├── vat_ledger.py    registri IVA e liquidazione
├── payments.py · _interest.py · _citations.py   scadenzario e incassi, tassi e interessi
│                    di mora, numeri di fattura nelle causali
├── registers/       registratori telematici: un modulo per la lingua di Epson, RCH e
│                    Custom, il simulatore; job.py scrive le richieste e legge le
│                    risposte, senza aprire connessioni
├── mock/            rete simulata (SdI, Peppol, portali) e registratore di cassa
├── i18n.py · onboarding.py · business.py
├── pdf.py           PDF per chi legge; _pdf_modern.py l'impaginazione «modern»
└── engine.py        EInvoiceEngine + EngineResult
```

### Ciò che arriva da fuori

Fatture dei fornitori, ricevute in una casella PEC, chiamate SdICoop, risposte
dell'AEAT: il pacchetto legge file scritti da altri, e li legge dentro i
backend dei prodotti. Tre regole valgono per tutti i lettori:

- **niente entità.** `_xml.parse_untrusted` rifiuta un documento che dichiara
  entità o rimanda a una DTD esterna: nessun formato le usa, e un'entità
  ripetuta trasformava un file di 3 MB in 300 MB di memoria;
- **un solo errore.** Un file rovinato produce `ValidationError`, mai un
  `ValueError` o un `InvalidOperation` nato in fondo a una conversione: è
  l'errore che i prodotti intercettano per dire «file non valido»;
- **estrarre non è verificare.** `extract_p7m` apre la busta senza controllare
  la firma, e lo dice; una ricevuta in una casella PEC conta solo se arriva da
  un indirizzo di SdI.

I canali hanno le loro: una scrittura che può essere arrivata non si ripete mai
da sola (`status="unknown"`), le credenziali viaggiano solo su TLS e non
compaiono negli errori né nel `repr` della configurazione, i reindirizzamenti
non si seguono.

### Il motore va in due direzioni

I renderer scrivono, `parsing.py` rilegge. Non è simmetria per eleganza:
l'obbligo di **ricezione** (Germania 2025, Francia 2026) è vincolante quanto
quello di emissione, e un pacchetto che sa solo emettere copre metà del problema.

La regola che governa la lettura è che **i totali si ricalcolano, non si
credono**: da un documento ricevuto si estraggono le righe e si lascia che sia
`Invoice` a derivare gli importi. Importare il totale dichiarato come fatto
nasconderebbe esattamente il caso che interessa vedere — quello in cui non
coincide con le righe del fornitore stesso (`compare_declared_totals`).

### Due livelli di verifica, non uno

`Invoice.validate()` **solleva**: il documento è sbagliato e non deve partire.
`Invoice.check()` **restituisce** rilievi: il documento è valido ma sospetto —
un'aliquota che quel paese non usa, una cessione intra-UE con IVA esposta, una
scadenza anteriore alla data.

Tenerli separati è deliberato. Regimi speciali ed eccezioni locali sono troppi
per essere enumerati: trasformare un sospetto in un errore bloccherebbe fatture
legittime, e un motore che rifiuta documenti validi viene aggirato, non corretto.

### Dati di riferimento per una UI

`reference.py` non aggiunge conoscenza: rende serializzabile quella che c'è
già. Esiste perché chi incorporava il pacchetto si teneva a mano la propria tabella
dei paesi nell'interfaccia: quattro paesi contro i trenta qui, allineati da un
commento in cima al file. Dati di riferimento copiati sono dati di riferimento che divergono, e una
schermata di setup che mostra l'etichetta fiscale sbagliata è sbagliata in un
modo che nessuno nota finché una fattura non viene rifiutata.

Due regole nella conversione:

- **niente `float`.** Le aliquote escono come stringhe e rientrano come
  `Decimal` identici. Un 8.1 che passa per un binario non è più 8,1.
- **`country_reference()` è stretto**, mentre `profile_for()` è permissivo
  apposta. Quella serve a non far mai fallire il rendering su un paese
  sconosciuto; questa risponde alla domanda «quali sono le regole qui», dove
  un profilo generico spacciato per quelle del Portogallo è peggio di un
  `KeyError`.
- **I valori di vocabolario viaggiano con la loro parola.** `country_reference(code,
  locale)` affianca `kind_label` a ogni aliquota e `b2b_label` / `b2g_label` al
  regime, nelle trentuno lingue di `einvoice.i18n`. L'identificatore **resta**:
  `kind` è ciò su cui il codice si dirama, `kind_label` è ciò che legge una
  persona. Prima di questo i due prodotti stampavano `super_reduced` accanto a
  etichette tradotte, e si erano poi costruiti ciascuno la propria tabella —
  la stessa divergenza che questo modulo era nato per chiudere. Un'etichetta
  che manca torna `None`, mai l'identificatore: altrimenti «non tradotto» e
  «tradotto» diventano indistinguibili.
- **Le categorie di prodotto pure.** `product_categories(locale)` porta un
  `label`, e ogni aliquota affianca `category_labels` a `categories` — è il
  testo del suggerimento sulla pastiglia, che mostrava «accommodation,
  restaurant, passenger_transport». Qui però l'etichetta **ripiega
  sull'identificatore** invece di tornare `None`: è sempre e solo testo da
  mostrare, e un buco in una tendina è peggio di una parola non tradotta. La
  differenza con `b2b_label` è deliberata e va tenuta: lì l'assenza è
  un'informazione.

### Due piani di regole, e perché non diventano uno

Quello che **vendi** decide l'aliquota: è `ProductCategory`, mappata paese per
paese in `einvoice.rates`, datata e volutamente parziale. Quello che **sei**
decide il regime: è `BusinessType` in `einvoice.business`, e porta con sé i
regimi che seguono l'attività e non la merce — margine per le agenzie di
viaggio, forfait agricolo, margine per l'usato, piccole imprese.

`business_profile()` **risolve** nel primo piano, non lo riscrive: chiede alla
tabella per paese quale aliquota tocca a ogni categoria che quell'attività
cede. È l'unica forma che regge, perché la tentazione — una tabella «regole
fiscali per tipo di attività, paese per paese» — produrrebbe due fonti della
stessa verità che divergono il giorno in cui una si muove. È la divergenza che
`einvoice.reference` è nato per chiudere, e c'è un test che fallisce se
qualcuno scrive un'aliquota dentro `business.py`.

Per la stessa ragione qui non ci sono soglie nazionali né opzioni nazionali:
gli Stati scelgono se offrire il forfait agricolo, fissano i propri limiti per
le piccole imprese, esentano enti sportivi diversi l'uno dall'altro. Il
pacchetto nomina il regime e l'articolo della direttiva — l'unico appiglio che
non si muove — e lascia il resto a chi ha un commercialista.

## Europa: EN 16931, PEPPOL, CIUS

- **EN 16931** = modello dati semantico comune europeo → è la base del nostro
  `Invoice`.
- **Sintassi**: UBL 2.1 (`ubl`) **e** UN/CEFACT CII (`cii`) — entrambe
  implementate. Portano lo stesso significato ma non sono intercambiabili sul
  filo: un destinatario ne accetta una sola. Factur-X / ZUGFeRD = CII dentro un
  PDF/A-3 (qui produciamo l'XML, non il PDF).
- **PEPPOL** = rete di trasporto (Access Point) → `PeppolTransport`.
- **CIUS** = regole nazionali aggiuntive, selezionate dal profilo paese:
  `renderer_for_country(code, b2g=True)` sceglie XRechnung (DE), NLCIUS (NL) o
  CIUS-RO (RO). Mandare Peppol BIS liscio a chi si aspetta un CIUS è uno scarto.
- **Formati nazionali fuori EN 16931** — KSeF FA(3) in Polonia (renderer e
  trasporto `ksef`, vedi [KSEF.md](KSEF.md)) e Facturae 3.2.2 in Spagna, con la
  firma XAdES per FACe e i registri VERI*FACTU (vedi [SPAIN.md](SPAIN.md)). Un
  paese il cui formato nazionale non è coperto lo dichiara in
  `regime.national_format` invece di lasciarlo scoprire in produzione.

## Roadmap di prodotto (allineata alle fasi consigliate)

1. **IT via provider** — `fatturapa` + transport `aruba`/`fattureincloud`/`zucchetti` (✅).
2. **Ricezione + conservazione** — le fatture dei fornitori si scaricano dai canali che
   lo permettono, con le ricevute da conservare (✅, 0.13.0: [RECEIVING.md](RECEIVING.md));
   resta un `ArchiveStore` certificato (oggi c'è l'interfaccia + `FileArchive` per dev).
3. **PEPPOL / EN 16931** — `ubl` + `PeppolTransport` per PA e cross-border (✅).
4. **CII / Factur-X** — `cii` per Francia (Chorus Pro) e Germania (ZUGFeRD) (✅).
5. **Copertura paese** — 30 profili con validazione tax-id, aliquote e regimi (✅).
6. **Ricezione** — `parse_invoice` per i formati che il pacchetto scrive, totali
   ricalcolati (✅).
7. **Formati nazionali** — KSeF FA(3) per la Polonia e Facturae con FACe e
   VERI*FACTU per la Spagna (✅, 0.12.0).
8. **Factur-X completo** — embedding dell'XML in PDF/A-3 (aperto: serve un
   toolkit PDF, che romperebbe il core senza dipendenze — probabilmente un
   pacchetto separato).
9. **In-house** — porta in casa firma/AP solo se volumi/margini lo giustificano;
   l'architettura non cambia (basta un nuovo `Transport`/`Signer`).
10. **Registratori telematici** — vendita, annullo, reso e chiusura su Epson, RCH e Custom
    (✅, 0.13.0: [REGISTERS.md](REGISTERS.md)); aperto: Olivetti, che pubblica il suo servizio.

## Punti di estensione

- **Nuovo formato** → sottoclasse `InvoiceRenderer` + `register_renderer(...)`.
- **Nuovo canale** → sottoclasse `Transport` + `register_transport(...)`.
- **Nuovo registratore** → un modulo in `registers/` con la sua lingua, e il suo simulatore.
- **Firma / conservazione** → implementa `Signer` / `ArchiveStore` e passali
  all'`EInvoiceEngine`.
- **Campi fiscali opzionali** → estendi i dataclass in `models.py` e i blocchi nel
  renderer (ordine XSD).

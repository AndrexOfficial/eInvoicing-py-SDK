# Copertura, verifiche e limiti

Che cosa il pacchetto fa per ogni area, come è stato controllato e dove si ferma. Le date dicono quando un controllo è
stato fatto o una fonte è stata letta.

## Come è stato verificato

Quattro livelli, dal più forte al più debole:

1. **A ogni modifica**: la suite di prove confronta i documenti con lo schema o con gli esempi pubblicati
   dall'autorità. Gli schemi sono in `tests/schemas`.
2. **Una volta, alla data scritta**: regole ufficiali che non stanno nella suite perché chiedono un altro programma.
3. **Sulla documentazione**: il codice segue un contratto pubblico, letto alla data scritta. Le prove usano risposte
   costruite su quel contratto.
4. **Dal vivo**: una chiamata vera al servizio. **Nessuna area è a questo livello**: questo progetto non ha mai mandato
   un documento a un'autorità o a un fornitore.

| Area | Livello | Contro che cosa | Resta scoperto |
|---|---|---|---|
| FatturaPA 1.2.3 e 1.2.4, semplificata FSM10 1.0.2 e 1.0.3 | 1 | Schemi XSD dell'Agenzia delle Entrate | I controlli che SdI fa sui propri archivi (partite IVA cessate, codici destinatario) |
| Codici di scarto SdI | 3 | Elenco dei controlli 2.1, letto il 26/12/2026 | |
| Ricevute SdI (RC, NS, MC, NE, DT, AT, EC) | 1 | Schema dei messaggi | |
| SdICoop | 1 e 3 | WSDL e schemi ufficiali, specifiche SdI | L'accreditamento del canale e una chiamata vera |
| UBL (Peppol BIS 3) | 2 | EN 16931 1.3.17.1 e Peppol BIS 2026.11 su 400 documenti, 25/12/2026 | Le regole nazionali di XRechnung, NLCIUS e CIUS-RO |
| CII (Factur-X, ZUGFeRD) | 1 e 2 | Elenchi degli elementi di Factur-X 1.10.0; EN 16931 su 400 documenti, 25/12/2026 | Il PDF/A-3 che contiene l'XML |
| KSeF FA(3) | 1 e 3 | Schema ed esempi del Ministero, UPO; OpenAPI di KSeF 2.0 | Una chiamata vera |
| Facturae 3.2.1 e 3.2.2 | 1 | Schemi ufficiali e la fattura di prova firmata di FACe | La consegna vera a FACe |
| VERI\*FACTU | 1 e 3 | Schemi e WSDL dell'AEAT, esempi di impronta pubblicati | Una chiamata vera |
| Firma CAdES Baseline B | 1 | OpenSSL (`cms -verify -cades`), dove è installato | La validità legale del certificato |
| Fornitori: invio, stato, fatture ricevute, prove, risposte | 3 | Pagina e data sono scritte nei dati di ognuno ([PROVIDERS.md](PROVIDERS.md)) | Una chiamata vera |
| Registratori telematici Epson e RCH | 3 | I manuali dei due costruttori ([REGISTERS.md](REGISTERS.md#le-marche)) | Un apparecchio vero |
| Registratori telematici Custom | 3 | Errori, pagamenti e attivazione dai documenti di Custom; i comandi XML da tre programmi indipendenti che li usano | Il manuale dell'XML, che si chiede al costruttore, e un apparecchio vero |
| Registri IVA, liquidazioni, interessi | 3 | Norme e circolari citate in [LEDGER.md](LEDGER.md) e [PAYMENTS.md](PAYMENTS.md) | Il confronto con un gestionale certificato |

Il primo invio nell'ambiente di prova va quindi fatto con le proprie credenziali, e il primo in produzione con un
documento vero e una persona che ne segue l'esito: [PRODUCTION.md](PRODUCTION.md).

## Che cosa è coperto

### Italia

- **FatturaPA** con gli elenchi completi: tipi documento TD01-TD09 e TD16-TD29, natura N1-N7 coi sottocodici,
  pagamenti MP01-MP23, regimi fiscali RF01-RF20 e RF21 nei file trasmessi dall'11/01/2027.
- **Blocchi**: ritenuta, bollo, cassa previdenziale, sconti e maggiorazioni di riga e di documento anche in percentuale,
  più codici articolo per riga, periodo di competenza, esigibilità immediata, differita e scissione dei pagamenti,
  arrotondamento, riferimenti a ordini, contratti, DDT e fatture, allegati, clienti esteri.
- **Fattura semplificata** fino a 400 euro, **differita** TD24 dai documenti di trasporto, acconti e saldi, note di
  credito e di debito, integrazioni e autofatture TD16-TD20 e TD27.
- **In lettura** anche i file con più fatture e le ricevute di SdI con i loro codici.
- **Cassa**: scontrino di cortesia, resi, chiusura del giorno nei campi dei corrispettivi, conto diviso, buoni, caparre.
- **Registratori telematici**: vendita, annullo, reso, letture, chiusura e cassetto su Epson, RCH e Custom
  ([REGISTERS.md](REGISTERS.md)).
- **Fatture dei fornitori** dagli intermediari, dalla PEC e da SdICoop, col file originale; le ricevute di SdI da
  conservare; l'esito committente dove il canale lo manda ([RECEIVING.md](RECEIVING.md)).
- **Contabilità IVA**: registri, liquidazioni nei righi della LIPE, acconto di dicembre, scadenzario, interessi di mora.

### Europa, Svizzera, Regno Unito e Stati Uniti

- **UBL** (Peppol BIS 3): radice `CreditNote` per le note di credito, identificativi elettronici per paese, categorie IVA
  dalla natura italiana secondo la tabella dell'Agenzia, motivi di esenzione VATEX. Varianti nazionali: XRechnung,
  NLCIUS, CIUS-RO, i segni della CIUS italiana per il bollo.
- **CII** coi profili di Factur-X da `minimum` a `extended`, e XRechnung in questa sintassi.
- **Polonia**: FA(3), lettura, invio a KSeF 2.0 col token, UPO, codici QR, fatture ricevute anche a pacchetti
  ([KSEF.md](KSEF.md)).
- **Spagna**: Facturae, firma XAdES, consegna a FACe col servizio per gli integratori, registri VERI\*FACTU
  ([SPAIN.md](SPAIN.md)).
- **Portali nazionali**: Chorus Pro in Francia, e-Factura in Romania con le fatture ricevute e l'originale firmato,
  e-Rechnung.gv.at in Austria, SABIS in Lituania, le caselle di dati in Repubblica Ceca
  ([PROVIDERS.md](PROVIDERS.md)).
- **Svizzera**: UID con cifra di controllo, aliquote 8,1, 3,8 e 2,6, franchi; nessuna cessione intracomunitaria.
- **Regno Unito**: partita IVA verificata. Making Tax Digital riguarda i registri IVA e non il formato della fattura.
- **Stati Uniti**: imposta sulle vendite al posto dell'IVA, EIN col prefisso verificato.

La tabella paese per paese, con obblighi e reti, è in [COUNTRIES.md](COUNTRIES.md).

## Dove non basta

- **Croazia**: il formato nazionale aggiunge estensioni che il pacchetto non scrive. Lo dice il profilo:
  `profile_for("HR").regime.covered_by_this_package` è `False`.
- **Ungheria e Grecia**: le comunicazioni dei dati (NAV Online Számla, myDATA) sono adempimenti separati dalla fattura e
  non ci sono.
- **Spagna**: fuori SII, TicketBAI, Navarra e il profilo UBL dell'AEAT per il B2B.
- **Polonia**: fuori la fattura di saldo `ROZ` e l'accesso con firma XAdES.
- **Francia e Belgio**: la fattura si scrive; per trasmetterla serve una piattaforma fra quelle in
  [PROVIDERS.md](PROVIDERS.md). In **Germania** fra imprese per ricevere basta un indirizzo email
  ([scheda della Commissione](COUNTRIES.md#fonti)): spedire il messaggio è dell'applicazione.
- **Registratore telematico**: il documento commerciale lo emette l'apparecchio, e i corrispettivi li trasmette lui. Il
  pacchetto gli dà i comandi e ne legge la risposta; portarli fino a lui è dell'applicazione. Olivetti, DTR, Ditron e Axon
  parlano protocolli che qui non ci sono.
- **Conservazione a norma**: prepara il pacchetto di versamento; la fa un conservatore, o il servizio dell'Agenzia
  ([SIGNING.md](SIGNING.md#conservazione)).
- **Dichiarazioni**: niente file telematico della LIPE né dichiarazione annuale.

## Limiti da conoscere

- **Le partite IVA si controllano nella forma.** La cifra di controllo è verificata per 20 paesi su 30. Nessun
  controllo dice che il numero esiste o che è attivo: serve il VIES o il registro nazionale.
- **Le aliquote danno un avviso.** `check()` segnala un'aliquota che quel paese non usa e non ferma il documento.
- **Obblighi e scadenze per paese sono informazioni di lavoro**, datate da `MANDATES_VERIFIED_AS_OF`. Non sono
  consulenza legale.
- **Una cessione intracomunitaria in UBL o CII** vuole data e paese di consegna (BR-IC-11 e BR-IC-12): senza, le regole
  europee la scartano.
- **Factur-X** è un PDF/A-3 con l'XML dentro. Qui si genera l'XML.
- **Le firme si creano, non si giudicano.** `extract_p7m` apre una busta senza verificarla. `verify_xades` controlla
  che la firma corrisponda al documento e non la fiducia nel certificato.
- **PDF**: 14 lingue su 31 usano i caratteri di serie di ReportLab, le altre un font TrueType cercato nel sistema. Se
  nessuno copre il documento il pacchetto si ferma. L'arabo ha i caratteri ma non la composizione da destra a sinistra.
- **Le perdite fra formati** sono elencate in [PARSING.md](PARSING.md#cosa-non-sopravvive-e-da-quale-formato).

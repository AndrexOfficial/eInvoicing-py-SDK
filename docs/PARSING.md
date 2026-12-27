# Leggere una fattura ricevuta

Il pacchetto **rilegge** i formati che scrive: FatturaPA, UBL, CII, FA(3) polacca e
Facturae spagnola. È la metà dell'integrazione che manca più spesso, ed è ormai la metà
obbligatoria: la
Germania impone di **accettare** fatture strutturate dal 2025-01-01, la Francia
da tutti nel 2026, l'Italia da anni. Non si è conformi solo emettendo.

```python
from einvoice import parse_invoice, detect_standard

detect_standard(xml)       # 'fatturapa' | 'ubl' | 'cii' | 'ksef' | 'facturae'
invoice = parse_invoice(xml)
```

```bash
einvoice inspect ricevuta.xml     # chi, quanto, e se torna
einvoice parse   ricevuta.xml     # → JSON
```

## Il riconoscimento è per namespace, non per contenuto

L'elemento radice è l'unica cosa su cui tutti questi standard sono espliciti:

| Radice | Formato |
|---|---|
| `rsm:CrossIndustryInvoice` | `cii` |
| `Invoice` / `CreditNote` (namespace UBL) | `ubl` |
| `p:FatturaElettronica` | `fatturapa` |
| `fe:Facturae` (3.2, 3.2.1, 3.2.2) | `facturae` |

Niente euristiche sul contenuto: un documento non riconosciuto solleva un errore
che dice cosa si aspettava, invece di essere interpretato a caso.

`parse_invoice(xml, standard="ubl")` forza il parser quando la radice mente
(capita con intermediari che rinamespaceano i documenti).

## I totali si ricalcolano, non si credono

Questa è la scelta di progetto più importante del modulo.

Un documento ricevuto **dichiara** i propri totali. Qui si estraggono le
**righe** e si lascia che sia `Invoice` a derivare gli importi, con lo stesso
codice che usa per una fattura in uscita. Il totale che leggi da un invoice
parsato è quindi *quello che le righe del fornitore producono*, non quello che
il fornitore afferma.

Perché: importare il totale dichiarato come fatto nasconde esattamente il caso
che vuoi vedere — quello in cui non coincide.

```python
from einvoice import compare_declared_totals

r = compare_declared_totals(xml)
r["declared"]     # 9999.00  ← quello che dice il documento
r["computed"]     # 1220.00  ← quello che producono le sue righe
r["difference"]   # 8779.00  ← da chiarire prima di pagare
```

`einvoice inspect` esce con codice **1** quando i due divergono: è l'unica
discrepanza per cui vale la pena fermare una pipeline.

`declared` è `None` quando il documento non dichiara un totale — succede con i
profili Factur-X header-only.

Che cosa è «dichiarato» dipende dal formato: in FatturaPA
`ImportoTotaleDocumento`, in UBL `PayableAmount`, in CII `GrandTotalAmount` più
`RoundingAmount` (BT-112 + BT-114, cioè il totale col suo arrotondamento, come lo
calcola `total_document()`; dalla 0.12.1, prima il solo `GrandTotalAmount`). Un CII
scritto dalla 0.12.0 con un arrotondamento aveva l'arrotondamento anche dentro il
totale generale: il confronto lo mostra come differenza, perché quel totale non
torna (BR-CO-15).

### Il bollo riaddebitato senza riga (0.12.1)

Il bollo virtuale lo versa chi emette, e il pacchetto non lo mette nel totale
(se il cliente lo paga, è una riga: vedi [TAXES.md](TAXES.md)). Altri programmi
lo riaddebitano **senza** riga: `ImportoTotaleDocumento` e `ImportoPagamento`
dicono righe + `ImportoBollo`, e nessun riepilogo lo spiega. Non è un errore di
calcolo, e non va trattato come tale:

```python
r = compare_declared_totals(xml)
r["declared"]               # 102.00
r["computed"]               # 100.00  ← righe e riepiloghi
r["stamp_duty_recharged"]   # 2.00    ← il bollo chiesto al cliente fuori dalle righe
r["difference"]             # 0.00    ← quello che resta da chiarire
```

Lo scarto si legge così solo se è **esattamente** il bollo dichiarato
(`DatiBollo`); qualunque altro scarto resta in `difference`. `difference` è quindi
`declared − computed − stamp_duty_recharged`. Il totale da pagare al fornitore è
`declared` (o la somma degli `ImportoPagamento`), non `total_document()` della
fattura letta, che sono le sue righe. `einvoice inspect` stampa la riga «bollo» ed
esce 0. In UBL e CII `stamp_duty_recharged` è sempre `None`: lì un importo chiesto
al compratore è una riga o una maggiorazione, ed è già in `computed`.

Il bollo si rilegge **dalla dichiarazione**, non dall'importo. `ImportoBollo` è
facoltativo e la mappatura AgID lo scrive a zero quando il bollo non è
riaddebitato: fino alla 0.12.0 un `DatiBollo` senza importo, o a zero, tornava
senza bollo, e così il `BolloVirtuale` della fattura semplificata (FSM10, che
l'importo non ce l'ha). Ora `stamp_duty` vale l'importo scritto se c'è, altrimenti
i 2 euro che l'Agenzia conta per ogni fattura che lo dichiara. In UBL e CII il
segno `SAE` a zero torna come bollo; un `SAE` con un importo (chi segue la
mappatura AgID per un bollo riaddebitato) resta anche fra le maggiorazioni,
perché è denaro che il documento chiede.

## Cosa sopravvive al viaggio

Tutto ciò che **EN 16931 modella**: numero, data, valuta, tipo documento, le due
parti con indirizzo e identificativi fiscali, le righe con quantità, prezzo,
aliquota, unità di misura, codice articolo e periodo di competenza, gli sconti di
riga e di documento, i mezzi di pagamento con IBAN e scadenza, i riferimenti
(ordine, contratto, DDT, fatture collegate), gli allegati, le note.

### Cosa NON sopravvive, e da quale formato

| Dato | FatturaPA | UBL | CII |
|---|---|---|---|
| Bollo (`stamp_duty`) | ✅ elemento dedicato | ⚠️ segno CIUS-IT `SAE` a importo zero: torna sempre 2,00 | ⚠️ come UBL |
| Cassa previdenziale (`funds`) | ✅ | ⚠️ come onere | ⚠️ come onere |
| Ritenuta (`withholdings`) | ✅ | ❌ non modellata | ❌ non modellata |
| Art. 73 (`art73`) | ✅ | ❌ | ❌ |
| `Natura` con sotto-codice | ✅ `N6.3` | ✅ attributo di riga «Natura» (0.12.1); da un file che non lo porta, ⚠️ → `N6.9` | ✅ come UBL; nel profilo BASIC dal riepilogo, vedi sotto |
| `CodiceDestinatario` / PEC | ✅ | ❌ | ❌ |
| Nome della banca (`bank_name`) | ✅ `IstitutoFinanziario` | ❌ vedi sotto | ❌ dalla 0.13.0, vedi sotto; da un file altrui si legge |
| Più pagamenti (`payments`) | ✅ tutti, con importo e scadenza | ⚠️ il primo, senza importo | ⚠️ quelli con il mezzo del primo (0.13.0), senza importo e con la prima scadenza |
| Unità di misura (`unit_of_measure`, 0.13.0) | ✅ com'è scritta | ⚠️ è un codice: vedi sotto | ⚠️ come UBL |
| Contatti delle parti, allegati, intestatario e BIC del conto | ✅ tranne il referente e i contatti del cessionario | ✅ | ✅; assenti dal profilo BASIC in giù (0.13.0) |
| Arrotondamento (`rounding`) | ✅ | ✅ | ✅; BASIC e BASIC WL rifiutano il documento (0.13.0) |
| Email di contatto del cedente | ✅ `Contatti` | ✅ BG-6 | ✅ BT-43 |
| Email del cessionario | ❌ lo schema non ha `Contatti` per il cessionario (0.10.1) | ✅ BG-9 | ✅ |
| Riferimento del committente (`buyer_reference`, BT-10) | ⚠️ solo con un ordine di documento: `CodiceCommessaConvenzione` (0.10.1) | ✅ | ✅ |
| REA (`registration_number`) | ✅ | ✅ | ✅ |
| `article_code_type` | ✅ `CodiceTipo` | ❌ | ❌ |
| Gli altri codici dell'articolo (`article_codes`, 0.13.0) | ✅ tutti, con il loro tipo | ✅ quelli con un campo in EN 16931 (EAN, produttore, OE, cliente, CPV); ⚠️ gli altri tornano fra i `management_data` | ✅ come UBL; nel profilo BASIC solo il GTIN |
| Percentuale di uno sconto di **riga** (`percent`, 0.13.0) | ✅ `Percentuale` | ✅ BT-138 | ✅ BT-138; assente nel profilo BASIC |
| Motivo di uno sconto di riga (`reason`) | ❌ lo schema non ha un campo | ✅ | ✅ |
| Tipo documento «semplificato» | ✅ `TD07/08/09` | ⚠️ → `TD01/04/05` | ⚠️ → `TD01/04/05` |
| Aliquota di uno sconto/onere **di documento** | ❌ vedi sotto | ✅ | ✅ |
| Dati di trasporto (`transport`) | ✅ `DatiTrasporto`, tranne «a cura di» senza vettore e il porto | ❌ non mappati | ❌ non mappati |
| Più DDT o contratti citati | ✅ tutti | ⚠️ solo il primo (BT-16/BT-12 sono 0..1) | ⚠️ solo il primo |
| Righe coperte da un riferimento (`line_numbers`) | ✅ `RiferimentoNumeroLinea` | ❌ | ❌ |
| `AltriDatiGestionali` della riga (`management_data`, 0.12.0) | ✅ ogni blocco, ogni riferimento | ⚠️ attributi BG-32, vedi sotto | ⚠️ come UBL; assenti nel profilo BASIC |
| Motivo della variazione (`variation`, `variation_event_date`, 0.12.0) | ❌ nessun formato lo porta: resta nel JSON (`serde`) | ❌ | ❌ |
| Natura accanto all'aliquota nel **TD16** (0.12.0) | ✅ | — | — |

**FatturaPA è lossless, con tre eccezioni.** La prima è l'email del cessionario: lo schema
1.2.3 non ha un posto per scriverla, e fino alla 0.10.0 il pacchetto la scriveva lo stesso — file
che SdI scarta con 00200, mentre il giro completo la ritrovava e diceva «lossless». La seconda è
il riferimento del committente (BT-10): la mappatura AgID gli dà un solo posto,
`CodiceCommessaConvenzione` dell'ordine d'acquisto che copre tutto il documento, e senza un ordine
così non si scrive. Fino alla 0.10.0 finiva in `CessionarioCommittente`, dove lo schema non lo
prevede: stesso 00200, stesso giro completo che non se ne accorgeva. Per questo il test del giro
completo valida il file contro lo schema prima di rileggerlo. La terza è
qui sotto. C'è un test che confronta
*ogni* campo del modello dopo il giro e pretende zero differenze. Prima non lo
era affatto — ritenuta, cassa, sconti di documento e allegati venivano scritti
nell'XML e poi buttati via in lettura.

La terza eccezione è **l'aliquota di uno sconto o onere di documento, quando il
file non permette di ricostruirla**: `ScontoMaggiorazione` porta `Tipo`,
`Percentuale` e `Importo`, e non ha un campo per l'aliquota IVA a cui l'onere
appartiene. Il documento emesso resta corretto e coerente — i riepiloghi e
`ImportoTotaleDocumento` ne tengono conto — e in lettura l'aliquota si rilegge
dai riepiloghi (vedi sotto, «Lo sconto documento e l'aliquota che il formato non
trasporta»), anche quando è un'aliquota che nessuna riga usa. Resta senza
aliquota solo l'onere che i riepiloghi non permettono di collocare con
certezza: lì il modello assume quella della prima riga, e
`compare_declared_totals` mostra la differenza.

Fuori dal conto restano i campi che nessun formato porta per costruzione, perché
sono informazioni per chi emette e non per chi riceve: la categoria di una riga
(`LineItem.category`) e il motivo di una nota di variazione (`Invoice.variation`,
`variation_event_date`). Tornano `None` da qualunque XML; il JSON li conserva.

Il **nome della banca** in UBL e in CII è un'omissione volontaria: Peppol BIS 3.0
ammette in `cac:FinancialInstitutionBranch` il solo `cbc:ID` (il BIC), lo schema CII il
solo `ram:BICID`, e scriverlo per guadagnare un campo nel round-trip significherebbe
emettere un documento che chi riceve può rifiutare. Meglio perdere il nome che la
validazione. In CII il pacchetto lo scriveva fino alla 0.12.1.

**L'unità di misura (0.13.0).** In UBL e in CII è un codice UN/ECE
([RENDERERS.md](RENDERERS.md#le-unità-di-misura-in-ubl-e-cii-0130)). Letta dalla fattura
di un cedente italiano torna come si scrive in Italia: `H87` è «PZ», `KGM` è «KG», `MON`
è «MESE». Dagli altri Paesi torna il codice, che riscritto è lo stesso. Due modi di
scrivere la stessa unità («PEZZI», «Pz.») tornano in uno; un'unità senza codice
(«FUSTINO») torna intera, dall'attributo che la porta. Un file scritto fino alla 0.12.1,
con «PZ» al posto del codice, si legge come prima.

**Il codice fiscale del cliente in CII (0.13.0)** sta fra gli identificativi (BT-46,
schema `0210`) e torna in `tax_code`. Quello di un cliente straniero non ha uno schema:
esce come identificativo e non torna, perché nei file altrui quel campo è il numero di
cliente. I file scritti fino alla 0.12.1, che lo dicevano `FC`, si leggono come prima.

La riga della `Natura` merita una parola: EN 16931 ha **una** categoria
`AE` (reverse charge) dove l'Italia ne ha nove, e una `E` per N2.1, N2.2, N4 e
N5, quindi la categoria da sola non dice il sotto-codice. **Dalla 0.12.1** il
pacchetto scrive la natura di ogni riga ad aliquota zero nell'attributo di riga
BG-32 «Natura» (BT-160, con il codice in BT-161), il canale con cui la
mappatura dell'Agenzia la rilegge (Regole tecniche v2.7, campo 2.2.1.14), e il
parser la riprende da lì: tutte le 21 nature tornano uguali da UBL e da CII
(fino alla 0.12.0 ne tornavano uguali 5; N6.3 tornava N6.9, N7 tornava N2.2). In
ordine, il parser usa:

1. l'attributo «Natura» della riga, se il codice appartiene alla categoria della
   riga (un codice che la contraddice resta fra gli `AltriDatiGestionali`);
2. il motivo del riepilogo della categoria (BT-120, «Natura riferimento» nella
   mappatura AgID), se nomina **una** sola natura: è il caso del profilo CII
   BASIC, che non ha attributi di riga;
3. il membro generico della famiglia (`G` → N3.1, `K` → N3.2, `AE` → N6.9,
   `E` → N4, `O` → N2.2), conservando la motivazione testuale sulla riga.

Restano perdite **dichiarate e testate**: un file di terzi senza attributo né
codice nel motivo torna al membro generico; nel profilo BASIC due nature della
stessa categoria (N2.2 e N4) tornano entrambe N4, e N1, in `Z` dove un motivo non
è ammesso (BR-Z-10), torna senza natura (fino alla 0.12.0 tornava N2.2, che è
un'altra natura).

Lo stesso vale per il **tipo documento**: UNCL 1001 ha tre codici dove l'Italia
ne ha nove, quindi `TD08` (nota di credito semplificata) torna come `TD04`. Ciò
che sopravvive sempre è il **verso** — una nota di credito torna una nota di
credito, mai una fattura. Vedi [CORRECTIONS.md](CORRECTIONS.md).

**Sconti in percentuale e per unità (0.10.0).** In FatturaPA lo sconto di
riga è *per unità* e può essere un `Importo` o una `Percentuale`, applicate a
cascata sul prezzo unitario (con entrambi presenti il parser usa l'importo).
Il parser le riporta al modello — sconto sul totale della riga, come EN 16931 —
moltiplicando per la quantità. Prima leggeva solo `Importo`, e come totale di
riga: ogni sconto percentuale di una fattura ricevuta valeva zero, e visto che i
totali si ricalcolano dalle righe, il debito risultava più alto del dovuto.
Anche lo sconto di **documento** espresso solo in percentuale ora vale qualcosa:
la base è il totale di righe e cassa, e se il fornitore intendeva altro
`compare_declared_totals` mostra la differenza.

**La percentuale torna, se è vera (0.13.0).** `AllowanceCharge.percent` riporta quella
scritta nel file quando porta all'importo accanto, entro un centesimo. Chi la
intende in un altro modo («50+10» tutti e due sul listino, un fattore 0,10 per dire
10% in UBL) resta con il solo importo, che è ciò che chiede: la percentuale non si
tiene, e `check()` non segnala come errore l'abitudine di un fornitore.

**La data della fattura stornata in CII (0.13.0).** Lo schema vuole
`FormattedIssueDateTime` con un `qdt:DateTimeString`; il parser cercava solo
`udt:DateTimeString`, e ogni nota di credito CII conforme tornava senza la data della
fattura che corregge. Ora legge entrambe.

**`AltriDatiGestionali` attraverso UBL e CII (0.12.0).** EN 16931 non ha il
blocco, ma ha gli *item attributes* (BG-32: nome BT-160, valore BT-161), e la
mappatura AgID li collega a 2.2.1.16 (Regole tecniche v2.7 del 20 novembre
2026). Il renderer scrive **un attributo per riferimento**, col `TipoDato` come
nome: `INTENTO` diventa due attributi, il protocollo e la data. In lettura il
valore torna nel campo giusto dalla sua forma: una data ISO è `RiferimentoData`,
un numero con due-otto decimali (la forma che il renderer scrive) è
`RiferimentoNumero`, il resto è `RiferimentoTesto`; attributi consecutivi con lo
stesso nome riempiono lo stesso blocco finché un campo si ripete. Un `TipoDato`
senza riferimenti (`NB1`) ripete il nome come valore, perché EN 16931 vuole
entrambi (BR-54). Perdita dichiarata: un `RiferimentoTesto` che ha la forma di
una data o di un numero (`"12.50"`) torna nell'altro campo, e il testo uguale
al nome si legge come vuoto. Il profilo Factur-X BASIC non ha attributi: lì il
blocco non si scrive.

**Il motivo di una nota di variazione** (`Invoice.variation`) non sta in nessun
tracciato: è ciò che sa chi emette, e serve a `check()`. Si conserva col
documento nel JSON di `serde`, e da un XML torna `None`.

**Riferimenti.** I `DatiDDT` scritti dalle versioni precedenti del pacchetto
(`IdDocumento`/`Data` invece di `NumeroDDT`/`DataDDT`) si rileggono ancora; i
numeri di riga dei riferimenti tornano; più elementi `Causale` si ricongiungono.

Corollario pratico: se emetti verso SdI e ti serve un round-trip fedele, il
formato di riferimento è FatturaPA. Se ricevi da un fornitore estero, quello che
arriva è quello che EN 16931 sa dire, e va bene così.

### KSeF FA(3) (Polonia)

`parse_invoice` riconosce FA(3) dallo spazio dei nomi
`http://crd.gov.pl/wzor/2025/06/25/13775/`; quello che il modello non ha
(numeri KSeF delle fatture corrette, codici `np I`/`np II`, ordine di un
acconto, metodo di cassa, autofattura, cambio) torna da
`read_ksef_details(xml)`. Con quei dettagli un documento letto e riemesso è
**identico byte per byte** a quello di partenza (c'è una prova su ogni caso
della matrice). Il verso: una `KOR` con differenza negativa torna nota di
credito (TD04) con importi **positivi**, una positiva torna nota di debito; le
righe «stan przed» (`StanPrzed`) si sottraggono.

Cosa non torna, con la prova in `tests/test_ksef_read.py`:

- **nome e cognome** separati: FA(3) ha solo `Nazwa`, che torna in `name`;
- la **provincia** dell'indirizzo: `AdresL2` porta solo CAP e città;
- l'**importo delle rate**: `TerminPlatnosci` ha solo la data;
- la **data dei DDT**: `WZ` è un numero e basta;
- **più sconti sulla stessa riga** tornano come uno (`P_10` è uno per riga, per
  unità come nell'esempio 4 del Ministero);
- gli **sconti e le maggiorazioni di documento** tornano come righe, nella
  stessa aliquota e con gli stessi totali;
- l'**inversione contabile**: `oo` non dice quale `N6.x` fosse, torna `N6.9`;
- gli **spazi** ripetuti nei testi si riducono a uno (`xsd:token`).

Dai file scritti da altri: `FormaPlatnosci` 3 (bon), 5 (kredyt) e 7 (mobilna)
non hanno un `ModalitaPagamento` e tornano come bonifico, il valore predefinito
di `Payment`; un documento senza `FaWiersz` (un acconto, un rabbatto
collettivo, una semplificata che indica solo l'aliquota) torna con una riga
per campo `P_13_x`, così i totali restano; una fattura di saldo (`ROZ`) torna
come fattura ordinaria con le righe dell'ordine intero, e
`compare_declared_totals` mostra la differenza con `P_15`, che è il residuo.

### Facturae (Spagna)

`parse_invoice` riconosce Facturae dallo spazio dei nomi della radice (3.2.2,
3.2.1 e 3.2); `parse_invoices` legge tutte le fatture di un lotto, e
`parse_facturae_xml` rifiuta un lotto invece di troncarlo. Quel che il modello
non ha (serie, codici DIR3, dati della rettifica, recargo de equivalencia,
imposta IVA/IPSI/IGIC, base della ritenuta, persona fisica o giuridica) torna in
`read_facturae(xml)[i].details`, un `FacturaeDetails`: con quello un documento
letto e riemesso è **identico byte per byte** a quello di partenza, su ogni caso
della matrice di `tests/test_facturae.py`. Una rettificativa per differenze con
totale negativo torna nota di credito con importi **positivi**; con totale
positivo, nota di debito; una rettifica integrale (01) o autorizzata (04) torna
nota di credito, perché il file non dice il verso. `compare_declared_totals`
usa l'aritmetica di Facturae: recargo compreso, ritenuta dedotta.

Cosa non torna, ognuno con la sua prova in `tests/test_facturae.py`:

- il **nome del file** di un allegato: Facturae ha solo formato e descrizione,
  l'allegato torna come `allegato-N.<formato>`;
- le **nature italiane** a IVA zero: Facturae dice solo «esente» (torna `N4`),
  «non soggetta» (torna `N2.2`) o niente (l'inversione contabile, riconosciuta
  dalla dicitura «Inversión del sujeto pasivo», torna `N6.9`);
- un **pagamento** senza importo o senza scadenza torna con l'importo del
  documento e la data del documento (Facturae non ha rate senza l'uno o
  l'altra); un BIC di 8 caratteri torna di 11 (`XXX`), come lo vuole lo
  schema; i `ModalitaPagamento` senza un equivalente spagnolo esatto tornano
  col primo codice italiano della stessa voce (un RID torna SEPA Direct Debit);
- il **CAP e la località** di un indirizzo estero sono un campo solo
  (`PostCodeAndTown`): si separano al primo spazio, quindi un CAP con uno spazio
  dentro (Regno Unito, Paesi Bassi) torna spezzato;
- il **riferimento d'ordine** e quello di **contratto** sono uno per documento
  (il primo); il **codice tipo** dell'articolo, la **categoria** e gli
  `AltriDatiGestionali` non hanno elementi e non tornano;
- una riga con **più imposte indirette** (IVA e IPSI insieme, come nella
  fattura di prova di FACe): il modello ha un'aliquota per riga, la seconda
  imposta non si legge e lo dice un avviso in `warnings`;
- `InvoiceIssuerType` **RE** (fattura emessa dal destinatario): il modello lo
  esprime solo coi tipi documento italiani, torna come avviso.

Dai file scritti da altri: i `PaymentMeans` 06 (crédito documentario), 07
(contrato adjudicación), 12 (reposición) e 13 (especiales) non hanno un
corrispondente e la rata non si legge (avviso); 05, 08 e 10 (letra, pagaré)
tornano vaglia cambiario, 16 assegno, 18 (contra reembolso) contanti. Una
fattura in valuta diversa dall'euro si legge, ma il controvalore in euro no.

## Prezzi quotati «per N unità»

Nel commercio all'ingrosso il prezzo si quota spesso per 100 o per 1000 pezzi, e
entrambe le sintassi lo esprimono affiancando all'importo una **quantità base**
(`cbc:BaseQuantity` in UBL, `ram:BasisQuantity` in CII).

Il modello non ha il concetto: `LineItem.unit_price` è il prezzo di **una**
unità. La normalizzazione avviene in lettura — l'importo viene diviso per la
base — così il totale di riga coincide con quello dichiarato dal mittente.

```
<cbc:PriceAmount>50.00</cbc:PriceAmount>
<cbc:BaseQuantity>10</cbc:BaseQuantity>   quantità 10  →  riga = 50.00, non 500.00
```

Leggere l'importo ignorando la base moltiplicava la riga per la base: un errore
di dieci volte su un documento perfettamente valido. In ri-emissione si scrive il
prezzo unitario per una unità: stessi soldi, scritti diversamente.

## Una fattura letta è una fattura usabile

Il risultato non è una struttura di sola lettura: è lo stesso `Invoice` che usi
per emettere.

```python
invoice = parse_invoice(received)
invoice.validate()                      # le regole del paese del cedente
invoice.check()                         # rilievi (IVA intra-UE, aliquote, date)
get_renderer("ubl").render(invoice)     # ricevi, archivia, inoltra
```

Il ciclo ricevi → analizza → inoltra è la forma di qualunque flusso di ciclo
passivo, ed è coperto dai test su tutti e 30 i paesi profilati e in entrambe le
sintassi EN 16931.

## Un file FatturaPA può contenere più fatture

FatturaPA prevede il **lotto**: un solo `FatturaElettronicaHeader` — stesso
cedente, stesso cessionario — seguito da più `FatturaElettronicaBody`, uno per
fattura. Non è un caso di scuola: è la forma normale delle forniture ricorrenti
e di molti flussi di ciclo passivo.

```python
from einvoice import parse_invoices

for invoice in parse_invoices(received):     # una qualunque delle due sintassi
    archivia(invoice)
```

`parse_invoices()` restituisce sempre una lista, per tutti i formati: uno solo
per UBL e CII, tutti quelli presenti per FatturaPA. È la funzione da usare
quando il file arriva da fuori e non sai cosa contiene.

`parse_invoice()` resta la forma singolare e su un lotto **solleva**, dicendo
quante fatture ha trovato:

```
FatturaPA: il file contiene 3 fatture (lotto). parse_invoice() ne restituisce
una sola: usa parse_invoices() per leggerle tutte.
```

Prima restituiva la prima e buttava via le altre senza dire niente, che sul
ciclo passivo significa fatture che non entrano in contabilità mentre tutto
sembra funzionare. Un avviso nei log non sarebbe bastato: chi non li legge
avrebbe continuato a perdere documenti. L'unica opzione che non nasconde nulla è
fermarsi.

## Lo sconto documento e l'aliquota che il formato non trasporta

`ScontoMaggiorazione` a livello di documento, nello schema FatturaPA, contiene
`Tipo`, `Percentuale` e `Importo` — **non** `AliquotaIVA`. A quale aliquota lo
sconto sia stato applicato, il file non lo dice in quel punto.

Conta, però. Su una fattura con più aliquote uno sconto di 5 € tolto
dall'esente o tolto dal 22% produce due riepiloghi diversi e due totali diversi:

```
sconto sull'esente : 22% → 93.60 | 0% → 45.00   totale 161.20
sconto sul 22%     : 22% → 88.60 | 0% → 50.00   totale 160.10
```

L'informazione c'è, solo altrove: i `DatiRiepilogo` dichiarano l'imponibile per
aliquota, e la **differenza fra quello e la somma delle righe è lo sconto**. Il
parser la legge da lì e rimette `vat_rate` al suo posto, così il giro
ricevi → inoltra riproduce il documento invece di riscriverlo.

L'attribuzione avviene **solo su corrispondenza esatta**, o quando un solo
bucket si è mosso. Nel dubbio `vat_rate` resta `None`: attribuire a caso
sarebbe lo stesso spostamento di imponibile, con l'aggravante di sembrare
intenzionale. Quel che resta non attribuito lo segnala
`compare_declared_totals`.

## Le ricevute SdI: leggere la risposta, non solo mandare la domanda

Il ciclo non finisce con la trasmissione. SdI risponde con file XML — consegna,
scarto, mancata consegna, esito del committente — che arrivano dal provider,
dalla PEC o dal portale, e che ogni integrazione finiva per riparsarsi da sola.

```python
from einvoice.notifications import parse_sdi_receipt

ricevuta = parse_sdi_receipt(xml)
ricevuta.kind          # 'NS'
ricevuta.type          # NotificationType.REJECTED
ricevuta.sdi_id        # per riconciliare con la trasmissione
ricevuta.errors        # [SdiError(code='00404', description='Fattura duplicata')]

lifecycle.apply(ricevuta.to_notification())
```

Su uno scarto il **codice d'errore è il dato più utile dell'intero flusso**:
dice perché la fattura è stata rifiutata, e senza si ricomincia a tentativi. Un
`00404` (duplicata) non va ritrasmesso, un `00311` (codice destinatario non
valido) va corretto e rimandato: sono due azioni opposte, e distinguerle
richiede il codice.

La notifica che arriva al ciclo di vita ne racconta uno nella nota; quando lo scarto ne
ha più d'uno, l'elenco intero è in `notifica.raw["errors"]`, con il suggerimento per
ciascuno.

Sono riconosciute tutte e sette le sigle — `RC`, `NS`, `MC`, `NE`, `DT`, `AT`,
`EC` — e su `NE`/`EC` l'esito `EC01`/`EC02` diventa il campo `positive`.

**Il namespace non si pretende.** Alcuni intermediari lo riscrivono, altri lo
tolgono: si guarda il nome locale della radice, come già fa il lettore
FatturaPA e per lo stesso motivo. Pretenderlo farebbe fallire file
perfettamente validi.

**I campi opzionali restano opzionali.** Una ricevuta a cui manca un elemento
non è rotta: è di un tipo che quell'elemento non lo porta, o di un intermediario
che lo omette. Sollevare lì bloccherebbe la riconciliazione per un dato che
spesso non serve. Una radice non riconosciuta invece **solleva**, perché chi
passa un file qui si aspetta una ricevuta e proseguire su un documento diverso è
peggio che fermarsi.

## Limiti

- **Non si valida contro lo schema XSD.** Il parser legge quello che trova; un
  documento malformato dà `ValidationError` sul parsing XML, ma la conformità
  formale allo standard non viene verificata. Per quello serve il validatore
  ufficiale del formato.
- **Non si verifica la firma.** Un `.p7m` si apre prima con `unwrap_signed_file` (vedi
  [SIGNING.md](SIGNING.md#leggere-un-p7m-ricevuto)), che tira fuori il documento e non dice chi lo ha firmato.
- **I profili Factur-X header-only** (MINIMUM, BASIC WL) non contengono righe
  per definizione: un invoice letto da uno di quelli ha `lines == []` e un totale
  calcolato pari a zero. Il totale dichiarato resta leggibile con
  `compare_declared_totals`.

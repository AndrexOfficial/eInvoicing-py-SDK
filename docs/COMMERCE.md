# Acconti, saldi, scontrini, resi: ciò che un'attività emette davvero

Un negozio, un ristorante, un artigiano non emettono «una fattura». Prendono un
acconto e poi fatturano il saldo, fanno una fattura al banco a chi la chiede
dopo lo scontrino, riprendono indietro della merce, addebitano una spesa che
avevano dimenticato. Ognuno di questi è un documento con le sue regole.

| Cosa succede | Funzione | Documento |
|---|---|---|
| Si incassa un acconto | `advance_invoice(preventivo, …)` | fattura d'acconto, `TD02` |
| Si fattura il resto | `balance_invoice(preventivo, [acconti], …)` | fattura con lo storno degli acconti, `TD01` |
| Il cliente chiede la fattura dopo lo scontrino | `invoice_from_receipt(scontrino, …)` | semplificata `TD07` se basta, ordinaria sennò |
| La fattura diceva meno del dovuto | `debit_note_for(fattura, …)` | nota di debito, `TD05` / `TD09` |
| Si restituiscono dei soldi | `refund(fattura \| scontrino \| caparra, …)` | nota di credito, documento di reso o annullo, o nessuno per la caparra |
| Torna della merce venduta al banco | `scontrino.return_document(…)` | documento commerciale di reso |
| Uno scontrino è stato battuto per errore | `scontrino.void_document(…)` | documento commerciale di annullo |
| Acconto e saldo al banco | `advance_receipt(…)`, `balance_receipt(…)` | documenti commerciali |

Preventivi, pro forma, DDT, fattura differita e nota di credito stanno in
[DOCUMENTS.md](DOCUMENTS.md); lo scontrino in [POS.md](POS.md). Caparre, buoni
corrispettivo, buoni pasto, mance, conto diviso, abbonamenti e i corrispettivi
giornalieri come li trasmette il registratore stanno in [SALES.md](SALES.md).

## Acconto e saldo

```python
from einvoice import advance_invoice, balance_invoice

acconto = advance_invoice(preventivo, number="40/2026", date=oggi, percent=30)
saldo = balance_invoice(preventivo, [acconto], number="51/2026", date=consegna)
```

L'acconto è **ripartito sulle aliquote** del documento in proporzione al loro
peso, al centesimo. Su un banchetto con cibo al 10% e vino al 22%, prenderlo
tutto a un'aliquota sposta IVA da una all'altra, e il saldo non torna più.

Il saldo porta le righe per intero e, sotto, una riga negativa per ogni
aliquota di ogni acconto («Storno acconto, fattura n. …»), e cita ogni acconto
fra le fatture collegate. **Acconti più saldo ridanno il totale del preventivo
al centesimo**: l'imposta del saldo si calcola sul suo imponibile e può
scostarsi di un centesimo da «imposta del preventivo meno imposta degli
acconti», e quel centesimo va nell'arrotondamento. La riga di storno ha **quantità negativa a prezzo positivo**: è valida
in FatturaPA come in EN 16931, dove il prezzo negativo non lo è.

## La fattura semplificata (FSM10)

È la fattura del banco (art. 21-bis DPR 633/72, dal 2027 art. 73 del testo unico
IVA): fino a **400 euro** IVA inclusa, il cliente identificato dal **solo** codice
fiscale o partita IVA.

```python
fattura = Invoice(number="FS-12", date=oggi, seller=locale,
                  buyer=Party(tax_code="RSSMRA80A01H501U"),      # basta questo
                  lines=righe, document_type=DocumentType.SIMPLIFIED_INVOICE)
xml = build_fattura_xml(fattura)          # FatturaElettronicaSemplificata, FSM10
```

Il tipo decide lo schema: `TD07`, `TD08` e `TD09` escono nel formato FSM10,
tutti gli altri in quello ordinario. Il file passa lo schema ufficiale
`Schema_VFSM10_v1.0.2.xsd`, contro cui i test lo validano.

- Ogni riga diventa una voce con l'**importo IVA inclusa** e l'aliquota. Gli
  importi sono ricavati dai totali della fattura, non arrotondati riga per
  riga: sommano esattamente a `total_document()`.
- Il limite non vale per i regimi `RF19` e `RF20` né per le note che
  rettificano una fattura (controllo SdI 00460).
- Ciò che il formato non sa dire — ritenuta, cassa previdenziale, dati di
  trasporto, pubblica amministrazione — viene **rifiutato**, non lasciato
  cadere: sarebbe emettere un documento diverso da quello chiesto.
- `simplified_eligibility(totale, seller=…, buyer=…)` dice perché una vendita
  non può essere una semplificata (lista vuota = può).

## La fattura dopo lo scontrino

```python
fattura = invoice_from_receipt(scontrino, seller=locale, buyer=cliente,
                               number="12/2026", date=oggi)
```

Le righe sono quelle dello scontrino, la fattura lo **cita** nella causale —
senza quel riferimento lo stesso incasso risulta due volte, nei corrispettivi e
in fattura — e il totale è quello dello scontrino **al centesimo**: dove il
calcolo della fattura (somma dei netti) si scosta da quello della cassa
(scorporo dal lordo), la differenza va nell'arrotondamento.

Senza `simplified=` emette una semplificata quando si può e il cliente non ha
un indirizzo, altrimenti un'ordinaria. Gli incassi dello scontrino passano in
fattura col loro codice; «non riscosso» e «altro» no, perché non sono una
modalità di pagamento.

## Nota di debito

```python
nota = debit_note_for(fattura, number="33/2026", date=oggi,
                      lines=[LineItem("Trasporto", 1, 50, 22)])
nota = debit_note_for(fattura, number="34/2026", date=oggi, amount="100",
                      reason="Interessi di mora")
```

Aumenta ciò che il cliente deve. Non è una nota di credito col segno cambiato:
resta sulla radice `Invoice` in UBL e porta il codice 383. Per importo, la
somma è ripartita sulle aliquote della fattura.

## Resi e annulli al banco

Una cassa emette tre documenti commerciali: la **vendita**, il **reso** di
merce già venduta e l'**annullo** di un documento battuto per errore. Gli
ultimi due esistono solo in riferimento a una vendita, che citano.

```python
reso = scontrino.return_document(number="0012-0005", date=oggi, lines={0: 1},
                                 already_returned=resi_precedenti)
annullo = scontrino.void_document(number="0012-0006", date=oggi)
```

`already_returned` impedisce di rendere due volte la stessa bottiglia. Un articolo già
reso si riconosce da descrizione, codice, aliquota e prezzo, con una tolleranza di tre
centesimi a pezzo: un prezzo tornato da un arrotondamento è lo stesso articolo. Gli
importi restano positivi: è `kind` a dire il verso (`signed_total()` è negativo
per reso e annullo). In stampa il tipo sta sotto il titolo, col documento a cui
si riferisce, in tutte le 31 lingue.

I conti tornano al centesimo:

- il reso vale ciò che il cliente ha pagato, al netto dello sconto di riga;
- i resi un pezzo per volta sommano al prezzo della riga: 81,10 reso in tre volte fa
  27,03 + 27,03 + 27,04;
- l'annullo restituisce l'incasso **al netto del resto**: una vendita da 122,00 pagata
  con 150,00 in contanti, annullata, lascia il cassetto come prima.

`customer_tax_id` mette sullo scontrino il codice fiscale del cliente (lo
«scontrino parlante»). In stampa un codice non viene mai tagliato: su carta
stretta o con un'etichetta lunga si accorcia l'etichetta.

## Rimborsi

```python
refund(fattura, number="NC-3", date=oggi, amount="50")       # nota di credito
refund(scontrino, number="0012-0005", date=oggi, lines={1: 2}, method="cash")
refund(scontrino, number="0012-0006", date=oggi, void=True)
```

Un rimborso non è un movimento di cassa: è un documento, e quale dipende da
cosa si era emesso. Dalla 0.12.0 `refund` sceglie anche per le fatture d'acconto
(TD02) e per la caparra confirmatoria (nessun documento fiscale, solo la ricevuta
della restituzione); i rimborsi precedenti vanno in `already_refunded`, e la
somma non supera mai la vendita né, con `paid=`, ciò che il cliente ha versato.
`plan_refund` dà anche il mezzo con cui i soldi tornano, che su una nota di
credito non si scrive. Dettagli in [SALES.md](SALES.md#rimborsi).

Per l'acconto incassato al banco da chi non chiede la fattura:

```python
acconto = advance_receipt(preconto, number="0001-0002", date=oggi, amount="250")
saldo = balance_receipt(preconto, [acconto], number="0001-0050", date=evento)
```

L'acconto è ripartito sulle aliquote del conto, con una riga per aliquota il cui
lordo è esatto; il saldo porta solo ciò che resta, così che nessuna parte sia
tassata due volte.

## Numerazione

```python
fmt = NumberFormat("{prefix}-{seq:4}/{yy}", prefix="FT")
fmt.format(7, 2026)                # "FT-0007/26"
fmt.next("FT-0007/26", 2026)       # "FT-0008/26"; a gennaio riparte da 1
check_sequence([(numero, data), …], fmt=fmt)    # buchi, doppioni, date che tornano indietro
```

Non assegna numeri — quello lo fa una sequenza nel database, sotto lock — ma dà
loro una forma e li sa rileggere, che è ciò che serve per accorgersi di un
buco prima di un controllo.

## Incassi di giornata

```python
giornata = daily_takings(scontrini_del_giorno)
giornata.total          # vendite meno resi e annulli
giornata.vat            # imponibile e imposta per aliquota
giornata.payments       # per mezzo di pagamento, al netto di rimborsi e resto
giornata.cash           # ciò che deve esserci nel cassetto
```

Lo scorporo è quello di ogni scontrino, sommato: non un nuovo scorporo sul
totale del giorno, che darebbe un'imposta diversa di qualche centesimo da
quella stampata ai clienti.

Dalla 0.12.0 le **mance** (`CommercialDocument.tips`) entrano nei pagamenti del
loro mezzo e in `giornata.tips`, mai nel totale né nell'IVA; `giornata.register`
riepiloga gli stessi scontrini nei campi dei corrispettivi giornalieri (non
riscosso per beni, servizi e fatture, omaggi, beni in sospeso, sconto a pagare,
buoni pasto), e `giornata.collected` / `giornata.uncollected` separano i soldi
del giorno da ciò che ha chiuso il conto senza un incasso. Vedi
[SALES.md](SALES.md#gli-incassi-di-giornata-come-li-vede-il-registratore).

## Il codice fiscale

`validate_codice_fiscale("RSSMRA80A01H501U")` verifica il carattere di
controllo (e l'omocodia) delle persone fisiche e le 11 cifre degli altri
soggetti. Dice che è *scritto bene*, non che esiste: l'esistenza la verifica
SdI (scarto 00306).

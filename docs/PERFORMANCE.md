# Tempi e memoria

Le misure servono a scegliere: se una fattura si può produrre dentro la richiesta di un
utente, quanta memoria dare a un worker, quale limite mettere ai file caricati. Sono di una
macchina sola. Prima di decidere, rifatele sulla vostra.

## Le misure

Lette il 26/12/2026 sulla versione 0.13.0 in preparazione, con Python 3.12.13 su un portatile
Apple M1 Pro con 16 GB, mentre la macchina faceva altro. Un processo solo, un thread solo.

| Un documento | 3 righe, ms | 5.000 righe, ms | Memoria, MB |
|---|---:|---:|---:|
| `validate()` e `check()` | 0,06 | 31 | 1,1 |
| scrivere FatturaPA | 0,29 | 175 | 10,6 |
| leggere FatturaPA | 0,18 | 128 | 20,7 |
| scrivere UBL (Peppol) | 0,39 | 264 | 18,3 |
| leggere UBL | 0,26 | 230 | 33,4 |
| scrivere CII (Factur-X) | 0,39 | 288 | 20,8 |
| leggere CII | 0,31 | 280 | 40,3 |
| scrivere KSeF FA(3) | 0,23 | 126 | 7,0 |
| leggere KSeF FA(3) | 0,15 | 110 | 15,3 |
| scrivere Facturae | 0,34 | 228 | 13,6 |
| leggere Facturae | 0,19 | 199 | 27,8 |
| scrivere JSON | 0,05 | 34 | 10,4 |
| leggere JSON | 0,04 | 29 | 7,7 |
| PDF, impaginazione classica | 1,5 | 1.326 | 7,0 |
| PDF, impaginazione «modern» | 3,9 | 1.442 | 9,4 |
| DDT del mese in fattura differita | 0,06 | 34 | 2,2 |

| Un anno | 5.000 fatture, ms | Memoria, MB |
|---|---:|---:|
| registri IVA e dodici liquidazioni | 163 | 23,0 |
| abbinare 1.000 incassi a 5.000 fatture | 431 | 3,7 |

`import einvoice` costa circa 145 ms, una volta per processo. In una funzione che si
accende a ogni richiesta è la voce più grande.

La memoria è il picco delle allocazioni di Python durante l'operazione, senza il documento
già in memoria e senza l'interprete.

## Come rifarle

```bash
git clone https://github.com/AndrexOfficial/eInvoicing-py-SDK.git
cd eInvoicing-py-SDK && pip install -e ".[pdf]"
python scripts/benchmark.py                          # 3 e 5.000 righe
python scripts/benchmark.py --lines 500 --repeat 10  # la vostra misura
```

Lo script stampa le stesse tabelle. Il tempo è il migliore dei giri: gli altri misurano ciò
che la macchina stava facendo intanto. Senza `reportlab` mancano le righe dei PDF.

## Che cosa cambia i tempi

**Le righe.** Ogni operazione cresce in proporzione alle righe. Le prove della suite lo
controllano dove un difetto lo aveva rotto: una fattura con 3.000 pagamenti e 5.000 righe
chiedeva 46 secondi, 2.000 rate con la stessa scadenza 61.

**Il PDF.** Costa da cinque a tredici volte l'XML, e il tempo va nella misura dei testi. Un documento da
centinaia di pagine si produce fuori dalla richiesta.

**La rete.** Una chiamata a un fornitore dura più di tutto il resto insieme. I limiti di
attesa e i ritentativi sono in [TRANSPORT.md](TRANSPORT.md).

## In un servizio asincrono

I trasporti sono `async`; resa, lettura e PDF occupano il processore e fermano il ciclo di
eventi finché non finiscono. Su documenti piccoli sono frazioni di millisecondo. Per quelli
grandi, e per ogni file che arriva da fuori, conviene un thread:

```python
rendered = await asyncio.to_thread(get_renderer("fatturapa").render, invoice)
received = await asyncio.to_thread(parse_invoice, content)
```

Le funzioni del pacchetto non condividono stato modificabile, quindi si possono chiamare da
più thread insieme (`tests/test_concurrency.py`). Un `Invoice` è invece un oggetto normale:
due thread non lo modificano nello stesso momento. Per usare più processori servono più
processi, come per ogni calcolo in Python.

## I limiti sui file ricevuti

Chi manda un file può sceglierlo per far male. Il pacchetto si ferma con un
`ValidationError` prima di consumare risorse quando trova:

| Che cosa | Limite |
|---|---:|
| marcatori in un documento XML | 2.000.000 |
| elementi uno dentro l'altro | 100 |
| dichiarazioni di entità o DTD esterne | nessuna |
| buste `.p7m` una dentro l'altra | 4 |
| pezzi del contenuto di un `.p7m` | 500.000 |
| riferimenti in una firma XAdES | 30 |

La lettura di una fattura da 5.000 righe ha chiesto da 6 a 12 volte il peso del file, secondo
il formato. Il limite sul peso lo mette chi riceve il file, prima di leggerlo. SdI ammette 5 MB
per file sul servizio web e 30 MB per messaggio di posta certificata (specifiche tecniche
SdI 1.8.5, §3.1): un limite a 30 MB copre ogni fattura italiana. Vedi
[PRODUCTION.md](PRODUCTION.md).

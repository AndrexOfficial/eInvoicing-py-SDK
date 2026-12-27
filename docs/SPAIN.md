# Spagna: Facturae, FACe e VERI*FACTU

La Spagna chiede due cose diverse a chi fattura, e conviene non confonderle.

1. **La fattura elettronica** vera e propria: verso la pubblica
   amministrazione in **Facturae** attraverso **FACe**, firmata; fra imprese, a
   breve, in una delle sintassi del regolamento B2B.
2. **I registri di fatturazione** (VERI*FACTU): non sono fatture, sono le
   tracce che il *programma* di fatturazione deve generare per ogni fattura
   emessa o annullata, concatenate da un'impronta SHA-256 e mandate all'AEAT.
   Valgono anche per lo scontrino al banco (la *factura simplificada*).

Il pacchetto copre entrambe: `einvoice.formats.facturae` scrive e
`einvoice.formats.facturae_read` rilegge la Facturae, `einvoice.xades` la firma,
`einvoice.verifactu` costruisce i registri e `einvoice.transport.verifactu` li
manda. Le date e le regole qui sotto sono state lette sulle fonti ufficiali
l'**8 dicembre 2026** (tabella in fondo): sono guida operativa, non consulenza
legale.

## Che cosa è obbligatorio, e da quando

**Pubblica amministrazione (FACe).** La Ley 25/2013, art. 4, obbliga alla
fattura elettronica verso la PA, presentata al punto generale di ingresso, le
SA, le SL, le persone giuridiche non spagnole, le stabili organizzazioni, le
UTE e gli altri soggetti dell'art. 4.1; ogni amministrazione può esentare le
fatture fino a 5.000 euro. L'art. 5 vuole un formato strutturato e una «firma
electrónica avanzada basada en un certificado reconocido»; la disposizione
aggiuntiva seconda indica Facturae con firma XAdES. FACe legge Facturae 3.2,
3.2.1 e 3.2.2, UBL e CII; i codici DIR3 dell'ente (oficina contable, órgano
gestor, unidad tramitadora) sono obbligatori dentro la fattura.

**Fra imprese (B2B).** Il Real Decreto 238/2026 (BOE 31/03/2026), che sviluppa
la Ley 18/2022 «Crea y Crece», rende obbligatoria la fattura elettronica fra
imprese e professionisti. I termini decorrono dall'entrata in vigore dell'Orden
HAC/1028/2026 (pubblicata il 5/10/2026, in vigore il **6/10/2026**):

| Chi | Da quando |
|---|---|
| Volume d'affari oltre 8 milioni di euro nell'anno precedente | 12 mesi dopo: **6/10/2027** |
| Tutti gli altri | 24 mesi dopo: **6/10/2028** |

Sintassi ammesse (art. 7.1): UBL, CII, EDIFACT e Facturae, sul modello EN 16931.
Chi non usa la *solución pública* dell'AEAT deve mandarle una copia fedele in
UBL al momento dell'emissione, col profilo dell'AEAT (BT-23
`urn:aeat:names:specification:ubl:schema:profile:B2B`, BT-24
`urn:cen.eu:en16931:2026#conformant#urn:aeat.es:spfe:1.0.0:extended`). **Questo
profilo il pacchetto non lo scrive**: il renderer `ubl` produce Peppol BIS. Il
lavoro va fatto prima del 6/10/2027, sulle specifiche che l'AEAT pubblica: catalogo
dei servizi, WSDL di preproduzione, validazioni ed esempi sono sul portale degli
sviluppatori (letti il 26/12/2026, tabella in fondo). Il riferimento è UBL 2.5, solo
`Invoice` e mai `CreditNote`; i servizi sono SOAP con busta ebMS3 e certificato
qualificato; l'indirizzo di produzione non è ancora pubblicato. Su BT-23 le fonti si
contraddicono: l'allegato e l'esempio dell'AEAT scrivono
`urn:aeat:names:specification:schema:profile:B2B`, senza `ubl:`.

**VERI*FACTU.** Il Real Decreto 1007/2023 (sistemi informatici di fatturazione)
è stato rinviato più volte; nel testo consolidato in vigore dal 26/11/2026 il
termine per gli utenti coincide con quello del secondo gruppo B2B (RDL 43/2026,
disposizione finale prima): l'AEAT scrive che i sistemi vanno adeguati
**«antes del 6 de octubre de 2028»** e presenta il tempo che manca come un
periodo di prova. Il Congresso ha convalidato il RDL 43/2026 il 22 dicembre 2026, quindi il
rinvio resta. Anche dopo, la modalità VERI*FACTU (invio dei registri
all'AEAT) resta una scelta del contribuente rispetto a quella con registri
firmati e conservati (art. 16.5): chi la sceglie la tiene almeno fino alla fine
dell'anno.

**Chi è fuori.** Il regolamento VERI*FACTU non si applica a chi tiene i libri
registro col SII (art. 3.3 RD 1007/2023, che rinvia all'art. 62.6 del
regolamento IVA), e nei territori forali (Paesi Baschi e Navarra) vale solo per
chi ha il domicilio fiscale nel territorio comune (art. 1.3): i Paesi Baschi
hanno TicketBAI. **SII, TicketBAI e il sistema della Navarra non sono coperti
da questo pacchetto.**

## Facturae

```python
from datetime import date
from decimal import Decimal
from einvoice import (Address, BankAccount, Invoice, LineItem, Party, Payment,
                      PaymentMeans, renderer_for_country)
from einvoice.formats.facturae import FacturaeDetails, build_facturae_xml

seller = Party(name="Restaurante El Sol S.L.", vat_number="B12345674", country_code="ES",
               address=Address("Calle Mayor 1", "28013", "Madrid", "Madrid", "ES"))
ayuntamiento = Party(name="Ayuntamiento de Ejemplo", vat_number="P2800000J",
                     country_code="ES",
                     address=Address("Plaza Mayor 1", "28005", "Madrid", "Madrid", "ES"))
invoice = Invoice("157", date(2026, 11, 30), seller, ayuntamiento,
                  [LineItem("Menú del día", 10, Decimal("12.50"), 10)],
                  payments=[Payment(PaymentMeans.BANK_TRANSFER,
                                    account=BankAccount("ES9121000418450200051332"))])

details = FacturaeDetails.for_face(accounting_office="L01280796",
                                   managing_body="L01280796",
                                   processing_unit="L01280796", series="2026")
xml = build_facturae_xml(invoice, details)
# oppure: renderer_for_country("ES", b2g=True) → FacturaeRenderer
```

`renderer_for_country("ES", b2g=True)` sceglie Facturae; senza `b2g` la Spagna
resta su UBL (Peppol BIS), perché fra imprese oggi la sintassi è libera.

**Quel che il modello neutro non porta** sta in `FacturaeDetails`, come i
dettagli polacchi stanno in `KsefDetails`: il modello resta uguale per ogni
paese.

| Campo | Cosa | Perché non è nel modello |
|---|---|---|
| `series` | `InvoiceSeriesCode` | La numerazione spagnola è serie + numero; il numero resta `Invoice.number`. |
| `centres` / `for_face()` | i codici DIR3 dell'ente | Esistono solo verso la PA spagnola. |
| `correction` | motivo (`ReasonCode` 01–16, 80–85), metodo (01–04), periodo d'imposta | La rettificativa spagnola dice *perché* e *come* rettifica; il periodo dipende da come il venditore liquida (mese o trimestre) e non si indovina. |
| `equivalence_surcharge`, `surcharge_rates` | il *recargo de equivalencia* | Un'imposta in più che esiste solo in Spagna. |
| `tax_type` | IVA (01), IPSI (02, Ceuta e Melilla), IGIC (03, Canarie) | — |
| `withholding_base`, `withholding_tax_type` | la base dell'IRPF trattenuto | Il modello conosce importo e aliquota della ritenuta, non la base. |
| `file_reference` | il numero di *expediente* | Lo cita l'ente pubblico. |
| `seller_person_type`, `buyer_person_type` | persona fisica (F) o giuridica (J) | Un autónomo con un nome commerciale è F: va detto (FACe rifiuta lo scambio, codice 421). |

**L'aritmetica è quella di Facturae**, non quella di `Invoice.total_document()`:
`TotalTaxOutputs` comprende il recargo, `InvoiceTotal` è già al netto della
ritenuta. `facturae_totals(invoice, details)` restituisce i totali così come il
file li dichiara.

**Il recargo de equivalencia** si applica con le aliquote dell'art. 161 della
Ley 37/1992: 5,2 % sull'aliquota generale, 1,4 % sulla ridotta, 0,50 % sulla
super-ridotta. L'1,75 % del tabacco sta su una riga al 21 % come il 5,2 %, e
dall'aliquota non si distingue: va indicato in `surcharge_rates`. Un'aliquota
che la legge non lega a un recargo (il 5 % temporaneo, per esempio) è rifiutata
invece di indovinata.

**Note di credito.** Il pacchetto tiene i suoi importi positivi (il verso lo
dà il tipo documento). Nella Facturae una *rectificativa por diferencias*
(metodo 02 o 03) scrive le differenze col loro segno, quindi gli importi di una
nota di credito escono **negativi**; una *rectificación íntegra* (01) riscrive
la fattura intera con importi positivi. Il lettore fa il cammino inverso.

**Cosa viene rifiutato** prima di scrivere un byte, con il nome del campo:
- un bonifico senza IBAN (lo vuole la documentazione di Facturae; FACe scarta
  con 426);
- un indirizzo spagnolo senza provincia, un CAP spagnolo che non è di 5 cifre;
- un testo più lungo di quanto lo schema ammette (troncarlo cambierebbe il dato);
- una rettificativa senza `correction`, o con metodo 01/02 senza numero e data
  della fattura rettificata;
- le unità DIR3 incomplete (mancano oficina contable, órgano gestor o unidad
  tramitadora);
- una ritenuta il cui importo non è base × aliquota;
- gli istituti italiani senza un elemento in Facturae (bollo, cassa
  previdenziale, arrotondamento, split payment): toglierli cambierebbe il
  totale, scriverli è impossibile;
- una valuta diversa dall'euro: servirebbe il controvalore in euro di ogni
  importo (art. 10.1 RD 1496/2003), che questa versione non scrive.

Le righe a IVA zero dicono se l'operazione è esente (01) o non soggetta (02)
con `SpecialTaxableEvent`; senza un motivo del chiamante il testo dice
«Operación sujeta y exenta», che l'art. 6.1.j del RD 1619/2012 accetta al posto
dell'articolo di legge. L'inversione contabile non ha un codice: la riga porta
la dicitura «Inversión del sujeto pasivo» dell'art. 6.1.m.

## La firma XAdES

```python
from einvoice.xades import sign_facturae, verify_xades, signed_filename

signed = sign_facturae(xml, "/secrets/certificado.p12", "passphrase")
check = verify_xades(signed)
assert check.valid and check.facturae_policy
```

È una firma **XAdES-EPES enveloped** come la chiede la politica di firma
Facturae v3.1: tre riferimenti (il documento, le `SignedProperties`, il
`KeyInfo` col certificato), `SigningTime`, `SigningCertificate`, la politica con
la sua impronta pubblicata e il ruolo (`emisor`), RSA-SHA256 e C14N 1.0.

Serve l'extra **`[xades]`** (`lxml` e `cryptography`): XMLDSig firma la forma
*canonica* dell'XML in C14N 1.0, che la libreria standard non ha
(`xml.etree.ElementTree.canonicalize` è C14N 2.0, un algoritmo diverso).

**Come è stata provata.** Il verificatore accetta la fattura di prova firmata
che FACe stesso distribuisce (`tests/schemas/facturae/face-factura-prueba-v1-2-0.xsig`,
firmata da un certificato di prova FNMT con SHA-512): una firma fatta da altri,
che smentirebbe una canonicalizzazione o una trasformazione sbagliata. La firma
scritta dal pacchetto passa lo schema Facturae (per `ds:Signature`) e lo schema
ETSI XAdES 1.3.2 (per le proprietà qualificanti), e durante lo sviluppo è stata
verificata anche con `signxml`, una implementazione XMLDSig indipendente (tutti
e tre i riferimenti). Ogni modifica a un importo, all'ora di firma o al
certificato la invalida.

**Cosa non fa.** `verify_xades` dice che la firma è matematicamente valida per
il certificato che contiene e quale politica dichiara. **Non** dice che il
certificato è qualificato, attendibile o non revocato: serve la lista di
fiducia eIDAS e un OCSP, ed è il lavoro di FACe. Un certificato di prova firma
un file che `verify_xades` chiama valido e che FACe rifiuta (codici 432, 439,
442). Si firma con un certificato **qualificato** di chi emette.

## Leggere una Facturae

```python
from einvoice import parse_invoice, parse_invoices, compare_declared_totals
from einvoice.formats.facturae_read import read_facturae

invoice = parse_invoice(received)                # rileva Facturae dalla radice
for doc in read_facturae(received):              # con i dettagli spagnoli
    doc.invoice, doc.details, doc.declared_total, doc.warnings
compare_declared_totals(received)                # aritmetica Facturae
```

Legge le versioni 3.2, 3.2.1 e 3.2.2; un file in lotto (`Modality` L) si legge
con `parse_invoices`. Come per gli altri formati **i totali si ricalcolano**:
`compare_declared_totals` usa l'aritmetica di Facturae (recargo dentro, ritenuta
fuori). Su una riga con due imposte indirette (IVA e IPSI, come nell'esempio di
FACe) il modello ne tiene una sola: l'altra non si inventa via, compare come
differenza. Le perdite sono in [PARSING.md](PARSING.md).

## VERI*FACTU

```python
from datetime import datetime
from einvoice.verifactu import (SoftwareInfo, record_for_invoice, build_submission,
                                PreviousRecord, qr_url_for, FlowControl)
from einvoice.transport.verifactu import VerifactuTransport
from einvoice.transport import TransportConfig

software = SoftwareInfo(producer_name="Productor SL", producer_nif="B12345674",
                        name="MiTPV", system_id="MT", version="2.4.1",
                        installation_number="LOCAL-0001")
last = PreviousRecord.from_dict(stored) if stored else None    # dal database

record = record_for_invoice(invoice, software=software, previous=last,
                            generated_at=datetime.now().astimezone())
save(record.link.to_dict())                   # nella STESSA transazione del registro
url = qr_url_for(record)                      # nel QR stampato sulla fattura

transport = VerifactuTransport(TransportConfig(
    name="verifactu", sandbox=True, password="…",
    extra={"p12_path": "/secrets/certificado.p12"}))
answer = await transport.send(build_submission(
    [record], taxpayer_name=seller.name, taxpayer_nif="B12345674"))
flow.sent(now, answer)          # il prossimo invio dopo answer.wait_seconds
```

**L'impronta.** `fingerprint()` concatena i campi nell'ordine della specifica
(«nombre=valor» uniti da «&», valori senza spazi ai bordi, «nombre=» per un
campo assente), UTF-8, SHA-256, 64 cifre esadecimali maiuscole. Le prove
riproducono carattere per carattere i tre esempi del documento dell'AEAT (primo
registro, secondo registro concatenato, annullamento). Gli importi si scrivono
sempre con due decimali, e la stringa scritta nell'XML è la stessa che entra
nell'impronta: l'AEAT ricalcola l'hash da quello che riceve.

**La catena la tiene il prodotto.** Ogni registro si costruisce dal precedente
dello stesso sistema (`PreviousRecord`: NIF, numero, data e impronta). Va
salvato in modo durevole insieme al registro e i registri vanno generati **uno
alla volta per installazione**: due registri costruiti in parallelo dallo
stesso predecessore biforcano la catena (l'AEAT li accetta «con errori», codici
2000/2008), e una catena tenuta solo in memoria riparte da «primer registro»
dopo un riavvio (codice 2007). `Chain` aiuta a costruirli in fila e rifiuta un
registro che non segue l'ultimo.

**Dalla fattura al registro.** `record_for_invoice` deriva tutto, campo per
campo sovrascrivibile:
- tipo F1, o F2 per la semplificata. Una **rettificativa non ha default**: R1,
  R2, R3 o R4 dipendono dal motivo (art. 80 LIVA), che il modello non conosce;
  R5 per le semplificate. Il tipo di rettifica è «I» (differenze, importi
  negativi per una nota di credito) salvo `correction_type="S"`;
- il desglose dai riepiloghi IVA, con le corrispondenze delle nature
  italiane verso le liste dell'AEAT (N4 → E1, esportazione N3.1 → E2 con regime
  02, cessione intra UE N3.2 → E5, non soggette N1/N2 → N1/N2, inversione
  contabile N6 → S2). Il regime del margine (N5) e l'IVA assolta in un altro
  Stato (N7) non hanno una corrispondenza certa: si passa il desglose esplicito;
- il destinatario dal cessionario (NIF spagnolo, partita IVA UE con IDType 02,
  identificativo del paese per gli altri); nessuno per F2/R5;
- **la ritenuta IRPF non entra** nel registro (FAQ dell'AEAT), e
  `ImporteTotal` è il totale prima della ritenuta.

Prima di costruire il registro il pacchetto rifiuta le combinazioni che l'AEAT
respinge e che si possono vedere in anticipo (documento di validazioni v1.2.2):
aliquote IVA non ammesse alla data (0, 4, 10, 21; il 5, il 2 e il 7,5 solo nei
periodi transitori), recargo non abbinabile all'aliquota, aliquota o quota su
un'operazione esente o non soggetta, S2 su una semplificata, destinatari su F2
o assenti su F1, numero con caratteri proibiti, data anteriore al 28/10/2024,
più di 12 righe di desglose, più di 1.000 registri per invio, registri di un
altro NIF nello stesso invio.

**L'invio.** SOAP 1.1 su TLS con il **certificato del contribuente, di un suo
rappresentante o di un colaborador social**: non c'è un account né una chiave,
il certificato è la credenziale. Il PKCS#12 si passa in `extra["p12"]` (byte)
o `extra["p12_path"]`, la sua password in `password`; `extra["seal"]=True` usa
gli host per i certificati di sigillo. Gli indirizzi vengono dal WSDL ufficiale:

| Ambiente | Host |
|---|---|
| Prova | `https://prewww1.aeat.es/wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP` |
| Produzione | `https://www1.agenciatributaria.gob.es/wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP` |
| Sigillo, prova / produzione | `prewww10.aeat.es` / `www10.agenciatributaria.gob.es`, stesso percorso |

Il certificato dei server AEAT discende da «AC RAIZ FNMT-RCM SERVIDORES
SEGUROS», che c'è in `certifi` ma manca in alcuni archivi di sistema: il
contesto TLS si fida di `certifi`.

**La risposta.** `parse_response` legge lo stato dell'invio (Correcto /
ParcialmenteCorrecto / Incorrecto), quello di ogni registro (Correcto /
AceptadoConErrores / Incorrecto) con codice e descrizione, il CSV (da
conservare: non si recupera dopo) e il tempo d'attesa. Un rifiuto dell'intero
messaggio arriva come SOAP Fault: `VerifactuFault`, con `retryable` vero per un
errore del server. `RecordOutcome.needs_amendment` dice se un registro accettato
con errori va corretto con una *subsanación* (non per i codici 2004 e 2009,
che il documento di validazioni esenta). `error_category(codice)` dice se un
codice respinge l'invio, il registro o lo accetta con errori, dall'elenco
ufficiale `errores.properties`.

**Il controllo di flusso** (art. 16.2 dell'Orden HAC/1177/2024): dopo un invio
il successivo parte quando sono passati i secondi che l'AEAT ha indicato (60 la
prima volta) **o** quando ci sono 1.000 registri in attesa, quel che viene
prima. `FlowControl` fa il conto; `last_sent` e `wait_seconds` vanno salvati
con la coda.

**Il QR.** `qr_url` / `qr_url_for` costruiscono l'URL di verifica con i
quattro parametri della specifica (NIF, serie e numero, data, importo),
codificati in UTF-8. `qr_svg` / `qr_png` lo disegnano al livello di correzione
**M** con `segno` (extra `[verifactu]`). Sulla fattura il QR va in alto, nella
prima pagina, fra 30 e 40 mm, preceduto da `QR_HEADER` («QR tributario:») e
seguito da `VERIFACTU_LEGEND` («VERI*FACTU») o `VERIFIABLE_LEGEND`: diciture
di legge, che restano in spagnolo.

**Cosa non c'è.** Solo la modalità VERI*FACTU: niente modalità «NO
VERI*FACTU» (registri firmati conservati localmente, registro degli eventi,
rilevazione delle anomalie). Le FAQ per gli sviluppatori dell'AEAT (v1.3,
4/12/2025) confermano che un sistema «solo VERI*FACTU» non ha bisogno del
registro degli eventi; `SoftwareInfo.verifactu_only` è vero di default. Non è
implementato il servizio di consulta dei registri inviati
(`ConsultaFactuSistemaFacturacion`), né l'invio su richiesta dell'AEAT. La
*declaración responsable* del produttore del software resta un obbligo del
produttore: il pacchetto scrive i dati del sistema, non li certifica. Il
servizio vivo dell'AEAT non è stato chiamato: il messaggio è validato contro gli
schemi ufficiali e le risposte delle prove hanno la forma dello schema di
risposta.

## Canali e guide

| Preset | Cosa fa | Ambiente di prova |
|---|---|---|
| `face` | Facturae firmata; la carica una persona sul portale dei fornitori. Trasporto `file`. | Del portale non è pubblicato un indirizzo di prova: le fatture caricate lì sono reali |
| `face_webservice` | La stessa fattura, mandata dal programma al servizio web di FACe, con lo stato e la richiesta di annullamento. | Servicios Estables (SE): `se-face-webservice.redsara.es`, coi certificati iscritti su `se-integradores-face.redsara.es` |
| `verifactu` | Registri all'AEAT, trasporto `verifactu`. | `prewww1.aeat.es` (dal WSDL) |

Le guide (`setup_guide("face", locale)`, `setup_guide("verifactu", locale)`)
hanno passi propri in 31 lingue: i codici DIR3, la firma con un certificato
qualificato, il caricamento su FACe; il certificato, i dati del software come
nella dichiarazione del produttore, la catena e il tempo d'attesa.

**Mandare a FACe dal programma.** `face_webservice` usa il servizio SOAP, firmato con
WS-Security. Chi integra entra una volta su https://integradores.face.gob.es con un
certificato o Cl@ve, firma la dichiarazione di conformità, crea una piattaforma col
servizio di invio delle fatture e vi aggiunge la parte pubblica del certificato:

```python
face = transport_for_provider("face_webservice", environment="production", password=password_del_p12,
                              extra={"p12_path": "integratore.p12", "email": "amministrazione@azienda.es"})
result = await face.transmit(rendered, invoice)            # rendered: la Facturae firmata
status = await face.fetch_status(result.provider_id)       # il numero di registro di FACe
await face.request_cancellation(result.provider_id, "importe erróneo")
```

Una Facturae già firmata parte com'è. Una non firmata si firma con lo stesso certificato solo se
`extra["signer_role"]` dice a che titolo: `emisor` per le proprie fatture, `tercero` per quelle di
altri. FACe non ha una ricerca: dopo un invio dall'esito sconosciuto la fattura si rimanda, e se la prima
era arrivata la seconda è rifiutata col numero di registro della prima (codici 414 e 415). L'API REST non è
usata: il suo manuale non dice in quale intestazione va il token. Gli allegati non partono.

## Che cosa serve in un prodotto

- **Un venditore spagnolo** deve avere `country_code="ES"`, il NIF in
  `vat_number`, la provincia nell'indirizzo. Il NIF è controllato **solo nella
  forma** (`validation_level("ES") == "structural"`): la cifra di controllo ha
  regole diverse per persone fisiche, stranieri ed enti, e il pacchetto non ne
  codifica una che non si possa ancorare a numeri pubblici veri; una lettera
  sbagliata la scopre l'AEAT o FACe, non il renderer.
- **Verso la PA**: chiedere i tre codici DIR3 nella scheda del cliente pubblico,
  costruire `FacturaeDetails.for_face(...)`, firmare con `sign_facturae` e il
  certificato del cliente (estensione `.xsig`, `signed_filename`), caricare o
  mandare con `face_webservice`.
- **VERI*FACTU** (una cassa al banco, un gestionale che incassa quote): una tabella per la
  catena per installazione con `PreviousRecord.to_dict()` scritto nella stessa
  transazione del registro; un lavoro in coda che invia secondo `FlowControl` e
  salva il CSV e lo stato di ogni registro; il QR su scontrino e PDF con le due
  diciture; il certificato del cliente custodito come le altre credenziali. Il
  `SoftwareInfo` è del prodotto (produttore, codice di due caratteri, versione,
  numero di installazione) e deve coincidere con la sua dichiarazione
  responsabile.
- **Gli scontrini** sono *facturas simplificadas* (F2): anche loro generano un
  registro.

## Fonti (lette l'8/12/2026)

| Cosa | Fonte |
|---|---|
| Schema Facturae 3.2.2, documentazione dei campi (6/6/2017), storico delle versioni | https://www.facturae.gob.es/formato/Paginas/version-3-2.aspx |
| Politica di firma Facturae v3.1 e impronte pubblicate | https://www.facturae.gob.es/formato/politicas-firma-electronica |
| FACe: formati, DIR3, API, codici d'errore, fattura di prova firmata | https://administracionelectronica.gob.es/ctt/face/descargas ; OpenAPI https://api.face.gob.es/providers/doc.json |
| FACe, servizio web SOAP per gli integratori (letto il 26 dicembre 2026) | https://administracionelectronica.gob.es/ctt/resources/Soluciones/334/Descargas/Manual%20SOAP%20Retrocompatible%20facturasspp.pdf?idIniciativa=334&idElemento=27016 |
| Ley 25/2013 (artt. 4, 5, 6) | https://www.boe.es/buscar/act.php?id=BOE-A-2013-13722 |
| Real Decreto 238/2026 (B2B), disp. finale quarta | https://www.boe.es/eli/es/rd/2026/03/25/238 (BOE-A-2026-7295) |
| Orden HAC/1028/2026 (soluzione pubblica), entrata in vigore | https://www.boe.es/buscar/doc.php?id=BOE-A-2026-20587 |
| Soluzione pubblica (SPFE): servizi web v0.1.7 (30/11/2026), formati, WSDL, validazioni, esempi (letti il 26 dicembre 2026) | https://www.agenciatributaria.es/AEAT.desarrolladores/Desarrolladores/_menu_/Documentacion/Solucion_Publica_de_Facturacion_Electronica__SPFE_/Solucion_Publica_de_Facturacion_Electronica__SPFE_.html |
| Real Decreto-ley 43/2026, disp. finale prima (rinvio VERI*FACTU) | https://www.boe.es/eli/es/rdl/2026/11/24/43 (BOE-A-2026-24701) |
| Convalida del RDL 43/2026, 22/12/2026 (letta il 26 dicembre 2026) | https://www.boe.es/buscar/doc.php?id=BOE-A-2026-27040 |
| RD 1007/2023 consolidato (artt. 1.3, 3, 16, disp. finale quarta) | https://www.boe.es/eli/es/rd/2023/12/05/1007/con |
| Nota informativa AEAT sul nuovo termine (25/11/2026) | https://sede.agenciatributaria.gob.es/Sede/iva/sistemas-informaticos-facturacion-verifactu/nota-informativa-ampliacion-plazo-adaptacion-facturacion.html |
| Ley 37/1992 art. 161 (recargo) | https://www.boe.es/buscar/act.php?id=BOE-A-1992-28740 |
| RD 1619/2012 artt. 6 e 15 (contenuto della fattura, rettificative) | https://www.boe.es/buscar/act.php?id=BOE-A-2012-14696 |
| VERI*FACTU: servizi web v1.0.3, impronta v0.1.2, QR v0.5.0, disegno dei registri v1.0, validazioni v1.2.2, FAQ sviluppatori v1.3 | https://www.agenciatributaria.es/AEAT.desarrolladores/Desarrolladores/_menu_/Documentacion/Sistemas_Informaticos_de_Facturacion_y_Sistemas_VERI_FACTU/Sistemas_Informaticos_de_Facturacion_y_Sistemas_VERI_FACTU.html |
| WSDL e schemi (tikeV1.0), codici d'errore | https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/aplicaciones/es/aeat/tikeV1.0/cont/ws/SistemaFacturacion.wsdl |
| FAQ AEAT «Registros de facturación: alta» (ritenute fuori dal registro) | https://sede.agenciatributaria.gob.es/Sede/iva/sistemas-informaticos-facturacion-verifactu/preguntas-frecuentes/registros-facturacion-alta.html |
| TicketBAI (Diputación Foral de Gipuzkoa) | https://www.gipuzkoa.eus/es/web/ogasuna/ticketbai |

# Paesi — matrice operativa

Trenta profili: i **27 stati UE**, il **Regno Unito**, la **Svizzera** e gli
**Stati Uniti**. Questa pagina è la vista d'insieme; il dettaglio per singolo
paese si legge dal codice, che è la fonte:

```bash
einvoice countries          # la tabella qui sotto, generata dal pacchetto
einvoice countries CH       # dettaglio completo, in JSON
```

> **Sui dati normativi.** Obblighi, reti e scadenze sono **guida operativa, non
> consulenza legale**. Sono datati da `MANDATES_VERIFIED_AS_OF` (esposto anche
> dalla CLI), oggi il 26 dicembre 2026, e le aliquote da `RATES_VERIFIED_AS_OF`,
> perché le regole si muovono: verificare presso l'autorità fiscale nazionale prima
> di farne affidamento. Le parti meccaniche (validazione dei tax-id, identificativi
> CIUS, regole di rendering) non invecchiano allo stesso modo. Le [fonti](#fonti)
> sono in fondo.

## La tabella

<!-- inizio della tabella scritta da scripts/countries_table.py -->

| ISO | Paese | Formato | Rete | B2G | B2B | Tax-id | Aliquote | Valuta | Coperto |
|---|---|---|---|---|---|---|---|---|---|
| AT | Österreich | ubl | peppol | mandatory | voluntary | checksum | 20 / 13 / 10 / 4.9 | EUR | ✅ |
| BE | Belgique/België | ubl | peppol | mandatory | mandatory | checksum | 21 / 12 / 6 | EUR | ✅ |
| BG | България | ubl | peppol | voluntary | voluntary | structural | 20 / 9 | EUR | ✅ |
| CH | Schweiz/Suisse/Svizzera | ubl | peppol | mandatory | voluntary | checksum | 8.1 / 3.8 / 2.6 | CHF | ✅ |
| CY | Κύπρος | ubl | peppol | voluntary | voluntary | structural | 19 / 9 / 5 / 3 | EUR | ✅ |
| CZ | Česko | ubl | peppol | voluntary | voluntary | structural | 21 / 12 | CZK | ✅ |
| DE | Deutschland | ubl | peppol | mandatory | phased | checksum | 19 / 7 | EUR | ✅ |
| DK | Danmark | ubl | peppol | mandatory | voluntary | checksum | 25 | DKK | ✅ |
| EE | Eesti | ubl | peppol | mandatory | voluntary | checksum | 24 / 13 / 9 | EUR | ✅ |
| ES | España | ubl (facturae B2G) | facturae | mandatory | phased | structural | 21 / 10 / 4 | EUR | ✅ |
| FI | Suomi | ubl | peppol | mandatory | voluntary | checksum | 25.5 / 13.5 / 10 | EUR | ✅ |
| FR | France | ubl | chorus | mandatory | phased | checksum | 20 / 10 / 5.5 / 2.1 | EUR | ✅ |
| GB | United Kingdom | ubl | peppol | voluntary | voluntary | checksum | 20 / 5 | GBP | ✅ |
| GR | Ελλάδα | ubl | mydata | mandatory | mandatory | checksum | 24 / 13 / 6 / 4 | EUR | ✅ |
| HR | Hrvatska | ubl | peppol | mandatory | mandatory | checksum | 25 / 13 / 5 | EUR | ⚠️ EN 16931 con le estensioni croate (specifica eRačun) |
| HU | Magyarország | ubl | rtir | voluntary | voluntary | checksum | 27 / 18 / 5 | HUF | ✅ |
| IE | Ireland | ubl | peppol | voluntary | voluntary | checksum | 23 / 13.5 / 9 / 4.8 | EUR | ✅ |
| IT | Italia | fatturapa | sdi | mandatory | mandatory | checksum | 22 / 10 / 5 / 4 | EUR | ✅ |
| LT | Lietuva | ubl | peppol | mandatory | voluntary | structural | 21 / 12 / 5 | EUR | ✅ |
| LU | Luxembourg | ubl | peppol | mandatory | voluntary | checksum | 17 / 14 / 8 / 3 | EUR | ✅ |
| LV | Latvija | ubl | peppol | mandatory | voluntary | structural | 21 / 12 / 5 | EUR | ✅ |
| MT | Malta | ubl | peppol | voluntary | voluntary | structural | 18 / 12 / 7 / 5 | EUR | ✅ |
| NL | Nederland | ubl | peppol | mandatory | voluntary | structural | 21 / 9 | EUR | ✅ |
| PL | Polska | ksef | ksef | mandatory | mandatory | checksum | 23 / 8 / 5 | PLN | ✅ |
| PT | Portugal | ubl | peppol | mandatory | voluntary | checksum | 23 / 13 / 6 | EUR | ✅ |
| RO | România | ubl | efactura | mandatory | mandatory | structural | 21 / 11 | RON | ✅ |
| SE | Sverige | ubl | peppol | mandatory | voluntary | checksum | 25 / 12 / 6 | SEK | ✅ |
| SI | Slovenija | ubl | peppol | mandatory | voluntary | checksum | 22 / 9.5 / 5 | EUR | ✅ |
| SK | Slovensko | ubl | peppol | mandatory | mandatory | checksum | 23 / 19 / 5 | EUR | ✅ |
| US | United States | ubl | peppol | voluntary | voluntary | structural | — | USD | ✅ |

<!-- fine della tabella scritta da scripts/countries_table.py -->

**B2G** è l'obbligo di **chi vende**. Le amministrazioni di tutta l'Unione
devono comunque accettare una fattura EN 16931 (direttiva 2014/55/UE, art. 7).
**B2B** è ciò che la legge chiede oggi: `phased` vuol dire che una parte delle
imprese è già obbligata. Quello che comincia dopo è nella tabella che segue e
nelle note del profilo (`profile.regime.notes`).

**Coperto** = i renderer di questo pacchetto producono ciò che il canale
nazionale accetta. `⚠️` segnala un paese il cui mandato richiede una sintassi
che **non** generiamo — è dichiarato in `profile.regime.national_format`, non
lasciato scoprire in produzione.

**Tax-id** = `checksum` se la cifra di controllo è verificata (un refuso viene
intercettato), `structural` se si verifica solo la forma. Vedi
[la sezione sui tax-id](#validazione-dei-tax-id).

## Il calendario

| Dal | Paese | Che cosa comincia |
|---|---|---|
| 1/1/2027 | Slovacchia | fattura elettronica fra soggetti IVA e verso la PA, per le operazioni interne |
| 1/1/2027 | Polonia | finiscono le eccezioni del 2026 (10.000 PLN al mese, registratori di cassa); il numero KSeF va nei pagamenti fra soggetti IVA |
| 1/1/2027 | Croazia | emette eRačun anche chi non è soggetto IVA |
| 1/1/2027 | Germania | carta e altri formati restano solo a chi non supera 800.000 € di fatturato |
| 1/1/2027 | Portogallo | B2G anche per PMI e microimprese; un rinvio di un anno è nel bilancio votato a novembre, pubblicazione da controllare |
| 11/1/2027 | Italia | specifiche FatturaPA 1.10 (schema 1.2.4) e SdI 1.8.5 |
| 1/9/2027 | Francia | emissione anche per piccole imprese e microimprese |
| 6/10/2027 | Spagna | B2B per chi supera 8 milioni di volume d'affari |
| 1/1/2028 | Germania | emissione per tutti |
| 1/1/2028 | Polonia | sanzioni per chi non usa KSeF |
| 1/1/2028 | Lettonia, Slovenia | B2B, leggi approvate |
| 1/1/2028 | Lussemburgo | ricezione per tutti; emissione dal 1/7/2028 (grandi e medie) e dal 1/1/2029 |
| 6/10/2028 | Spagna | B2B per tutti; VERI*FACTU |
| 1/11/2028 | Irlanda | in programma: ricezione per tutti, emissione per le grandi imprese |
| 1/4/2029 | Regno Unito | fatture IVA fra soggetti registrati, su Peppol |
| 1/7/2030 | Unione europea | comunicazione digitale delle operazioni fra Stati (ViDA); Paesi Bassi: anche le operazioni interne |

Già obbligatoria fra imprese: Italia (2019), Romania (2024), Belgio (1/1/2026),
Croazia (1/1/2026), Polonia (1/2 e 1/4/2026), Grecia (2/3/2026, poi tutti).

## I casi che meritano attenzione

### Italia — SdI, non Peppol

L'unico paese in cui il default **non** è UBL: `renderer_for_country("IT")`
restituisce FatturaPA. Il B2B via SdI è obbligatorio dal 2019 e dal 2024 copre
anche i forfettari. Peppol resta usabile verso l'estero. L'autorizzazione del
Consiglio dell'Unione all'obbligo italiano vale fino al 31 dicembre 2027
(decisione (UE) 2024/3150). Che cosa cambia nel 2027 è in
[TAXES.md](TAXES.md#dal-1-gennaio-2027) e in [FATTURAPA.md](FATTURAPA.md).

### Francia — la riforma vuole CII

Chorus Pro (B2G) e la riforma B2B ammettono Factur-X, UBL e CII. Factur-X è ciò
che il software francese scambia davvero, ed è **CII**, non UBL:

```python
renderer_for_country("FR", standard="cii")
```

Fra soggetti IVA francesi: dal 1° settembre 2026 tutti devono poter ricevere e
grandi e medie imprese emettono; dal 1° settembre 2027 emettono anche piccole e
micro (loi 2023-1322, art. 91). La fattura passa da una piattaforma autorizzata
(«plateforme agréée»), che comunica i dati al fisco: il pacchetto scrive il
documento, la piattaforma è il fornitore che si sceglie.

Fra imprese francesi il documento ha regole in più: come si scrive è in
[RENDERERS.md](RENDERERS.md#una-fattura-fra-imprese-francesi), chi lo consegna e come si risponde in
[TRANSPORT.md](TRANSPORT.md#piattaforme-francesi-saphety-sovos-e-avalara).

### Germania — due mondi che convivono

B2G vuole **XRechnung** (`renderer_for_country("DE", b2g=True)`). Il B2B ammette
sia XRechnung sia **ZUGFeRD**, che è Factur-X sotto altro nome — quindi ancora
CII. La ricezione è obbligatoria dal 1° gennaio 2025. Per l'emissione (§ 27 Abs.
38 UStG):

| Operazioni | Chi può ancora usare carta o altri formati |
|---|---|
| fino al 31/12/2026 | tutti |
| del 2027 | chi nell'anno prima non ha superato 800.000 € di fatturato, o ha un EDI concordato |
| dal 1/1/2028 | nessuno |

Le fatture si conservano **8 anni** dal 2025 (§ 14b UStG), non più 10.

### Slovacchia — dal 1° gennaio 2027

La fattura elettronica è obbligatoria per le operazioni interne fra soggetti IVA
e verso la PA (§ 85o della legge 222/2004, introdotto dalla legge 385/2025). Il
documento è EN 16931, in pratica **Peppol BIS 3**, e passa da un fornitore
certificato, che trasmette i dati al fisco. Restano fuori le fatture
semplificate fino a 400 € e le operazioni esenti; gli scambi con l'Unione
arrivano il 1° luglio 2030. `renderer_for_country("SK")` scrive il documento; il
fornitore certificato va scelto e configurato.

### Svizzera — fuori UE, e conta

Non è nell'UE, quindi **non esistono cessioni intracomunitarie**: una vendita da
un paese UE verso la Svizzera è un'esportazione, e `check()` lo segnala se la
fattura espone IVA. L'identificativo è l'**UID CHE**, che è insieme partita IVA
e numero di registro di commercio, si valida con un mod-11 e **si usa così com'è**
sulla rete Peppol (EAS `0183`): ha già il suo prefisso `CHE`, aggiungere `CH`
produrrebbe `CHCHE…`.

Le `Natura` italiane sono rifiutate per un venditore svizzero: descrivono un
regime IVA che in Svizzera non esiste, e lasciarle passare produrrebbe un
documento che afferma il falso.

Il **QR-bill** è uno standard di **pagamento** domestico e resta separato dalla
fattura elettronica: non è un formato che questo pacchetto debba emettere.

### Polonia — KSeF, coperta dalla 0.12.0

**KSeF** accetta solo il formato nazionale **FA(3)**, che il pacchetto ora
scrive, rilegge e invia: `renderer_for_country("PL")` sceglie il renderer
`ksef`, e il trasporto `ksef` parla con l'API KSeF 2.0 (token, cifratura,
numero KSeF, UPO). Obbligatorio dal 1° febbraio 2026 per chi nel 2024 ha
superato 200 milioni di PLN di vendite, dal 1° aprile 2026 per tutti; fino al
31 dicembre 2026 chi fattura non oltre 10.000 PLN lordi al mese può restarne
fuori. Dal 2027 finiscono le eccezioni e il numero KSeF va nei pagamenti fra
soggetti IVA; le sanzioni cominciano nel 2028. Il rilievo `pl_split_payment` chiede del pagamento diviso sopra i
15.000 PLN. Tutto in [KSEF.md](KSEF.md).

### Spagna — Facturae e VERI*FACTU, coperte dalla 0.12.0

**FACe** legge **Facturae**, il formato nazionale, che il pacchetto ora scrive
(3.2.2), rilegge (3.2, 3.2.1, 3.2.2) e firma XAdES-EPES con la politica
Facturae: `renderer_for_country("ES", b2g=True)` sceglie il renderer
`facturae`, i codici DIR3 dell'ente stanno in `FacturaeDetails.for_face(...)`.
Fra imprese la sintassi resta libera finché il Real Decreto 238/2026 non
diventa obbligatorio: dal 6/10/2027 per chi supera 8 milioni di volume
d'affari, dal 6/10/2028 per gli altri, con UBL, CII, EDIFACT o Facturae e una
copia UBL alla soluzione pubblica dell'AEAT col suo profilo, che il pacchetto
**non** scrive ancora. **VERI*FACTU** — i registri di fatturazione concatenati
da un'impronta e mandati all'AEAT — è in `einvoice.verifactu`; i sistemi vanno
adeguati entro il 6/10/2028 (RDL 43/2026, convalidato dal Congresso il 22
dicembre 2026). Fuori: SII, TicketBAI (Paesi
Baschi), Navarra. Tutto, con le fonti, in [SPAIN.md](SPAIN.md).

### Croazia — obbligo dal 2026, con estensioni proprie

Fiskalizacija 2.0: dal 1° gennaio 2026 i soggetti IVA emettono e ricevono
eRačun fra imprese; gli altri ricevono dal 2026 ed emettono dal 2027. Il
documento è EN 16931 **con le estensioni croate**, che questo pacchetto non
scrive: il profilo lo dichiara (`regime.national_format`) invece di lasciar
credere il contrario.

### Romania — la CIUS-RO anche fra imprese

e-Factura è obbligatoria B2B come B2G, quindi `renderer_for_country("RO")`
dichiara la CIUS-RO **sempre**, non solo con `b2g=True`. L'indirizzo romeno
vuole il județ col codice ISO 3166-2 (`RO-CJ`) e, per Bucarest, il settore come
città: `check()` lo segnala. La fattura si trasmette entro **5 giorni
lavorativi** dall'emissione (OUG 120/2021 art. 10 c. 7, dal 1° gennaio 2026).

### Grecia — fattura obbligatoria attraverso myDATA

Dal 2 marzo 2026 la fattura elettronica è obbligatoria fra imprese e verso Paesi
terzi per chi supera 1 milione di euro di ricavi, poi per tutti: dal 1° ottobre
2026 secondo la scheda della Commissione, dal 2 novembre secondo fonti
secondarie che citano la decisione Α.1197/2026 (il sito dell'AADE non si è
potuto leggere). Passa da un fornitore certificato che la trasmette a myDATA: il
pacchetto scrive il documento EN 16931 e **non** parla con myDATA.

### Ungheria — reporting, non fatturazione

NAV RTIR è un obbligo di **trasmissione dati** parallelo alla fattura, non un
formato di fattura. Il profilo lo annota; adempierlo è fuori dal perimetro di
questo pacchetto.

### Regno Unito e Stati Uniti — nessun mandato, oggi

Nel Regno Unito l'obbligo comincia il **1° aprile 2029** per le fatture IVA fra
soggetti registrati, enti pubblici compresi, con Peppol come rete; i requisiti
sono attesi fra ottobre 2027 e aprile 2028. Making Tax Digital riguarda i
**registri IVA**, non il formato della fattura; Peppol (EAS 9932) è già usato dal
NHS e da parte del settore pubblico. Negli Stati Uniti non c'è mandato federale: l'imposta è **sales tax**
statale/locale (`STT`, non IVA) e la rete di interscambio è DBNAlliance.

## Validazione dei tax-id

Il check digit è verificato per **20 paesi**: AT, BE, CH, DE, DK, EE, FI, FR,
GB, GR, HR, HU, IE, IT, LU, PL, PT, SE, SI, SK.

Per gli altri la verifica è **strutturale**, e il profilo lo dichiara invece di
implicarlo:

```python
profile_for("ES").tax_id_validation   # "structural"
profile_for("DE").tax_id_validation   # "checksum"
```

I motivi sono documentati caso per caso in `einvoice/taxid.py`: algoritmi non
pubblicati (MT), varianti incompatibili in circolazione (BG, CZ, LT, LV, RO),
regole diverse per tipo di soggetto (ES), o l'assenza di una cifra di controllo
(NL dal 2020, EIN statunitense).

Nessuno dei due livelli prova che il numero **esista**: per quello serve una
lookup VIES / HMRC / registro UID, cioè una chiamata di rete — deliberatamente
fuori da un pacchetto il cui core è senza dipendenze.

Le forme stampate si normalizzano da sole:

```python
validate_tax_id("CH", "CHE-116.281.710 MWST")   # True
validate_tax_id("FR", "FR 40 303 265 045")      # True
validate_tax_id("GR", "EL094014249")            # True (ISO dice GR, VIES dice EL)
```

**Perché ogni algoritmo è ancorato a un numero reale.** Rifiutare la partita IVA
di un cliente vero blocca una fattura legittima; accettare un refuso la fa
scartare a valle. Il primo danno è peggiore, quindi ogni checksum è pinnato in
`tests/test_taxid.py` contro un identificativo pubblicato e realmente in uso —
quattro di questi algoritmi erano sbagliati alla prima stesura e sono quei test
ad averlo rivelato.

## Aliquote IVA

`profile.vat_rates` elenca le aliquote in vigore, e `is_known_vat_rate()` dice
se una è fra quelle. Serve a `check()` per intercettare il refuso classico —
`2.2` al posto di `22` — ma **non blocca mai** un documento: regimi speciali,
aliquote transitorie ed eccezioni locali sono troppi per essere enumerati, e un
errore bloccante qui fermerebbe fatture valide.

Quale aliquota si applica a **cosa** — libri, alberghi, alimentari, farmaci — sta
in [TAXES.md](TAXES.md), insieme alle regole non-aliquota (conservazione, soglie
per la fattura semplificata, termini di emissione, reverse charge interno).

```bash
einvoice rates IT
einvoice rules IT
```

La tabella si confronta con la banca dati IVA della Commissione europea:

```bash
python scripts/vat_rates.py                 # rosso se un'aliquota è cambiata
python scripts/vat_rates.py --categories    # anche dove le categorie non coincidono
```

## Fonti

Lette il 26 dicembre 2026.

| Che cosa | Dove |
|---|---|
| Obblighi dei 27 Stati | Commissione europea, [2026 eInvoicing Country Factsheets](https://ec.europa.eu/digital-building-blocks/sites/spaces/einvoicingCFS/pages/956171270/2026+eInvoicing+Country+factsheets), aggiornate fra settembre e ottobre 2026 |
| Aliquote dei 27 Stati | Commissione europea, [banca dati TEDB](https://ec.europa.eu/taxation_customs/tedb/), servizio `VatRetrievalService` |
| Aliquote e conservazione irlandesi | [VATCA 2010, testo aggiornato al 1/8/2026](https://revisedacts.lawreform.ie/eli/2010/act/31/revised/en/html), s. 46 e allegati 2 e 3 |
| Aliquote maltesi | [VAT Act, cap. 406, allegato 8](https://legislation.mt/getpdf/6ac352947b5e681a8405fbf4) |
| Germania | [§ 27 Abs. 38](https://www.gesetze-im-internet.de/ustg_1980/__27.html) e [§ 14b UStG](https://www.gesetze-im-internet.de/ustg_1980/__14b.html) |
| Slovacchia | Finančná správa, [FAQ del 20/11/2026](https://www.financnasprava.sk/_img/pfsedit/Dokumenty_PFS/Zverejnovanie_dok/Aktualne/DPH/2026/2026.11.20_009_DPH_2026_IM_FAQ_eFakt.pdf) |
| Romania | [OUG 89/2025](https://static.anaf.ro/static/10/Anaf/legislatie/OUG_89_2025.pdf), art. X e XIV |
| Polonia e Spagna | [KSEF.md](KSEF.md) e [SPAIN.md](SPAIN.md), con i loro atti |
| Regno Unito | HMRC e DBT, [roadmap del 28/10/2026](https://www.gov.uk/government/publications/e-invoicing-implementation-roadmap/roadmap-for-e-invoicing-implementation) |
| Euro in Bulgaria | [Banca centrale europea](https://www.ecb.europa.eu/euro/changeover/bulgaria/html/index.en.html) |

Non letti alla fonte, perché il sito non rispondeva: `aade.gr` (Grecia),
`impots.gouv.fr` ed `economie.gouv.fr` (Francia), `finance.belgium.be` (Belgio).
Per questi vale la scheda della Commissione.

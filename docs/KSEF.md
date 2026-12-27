# Polonia — KSeF e la fattura FA(3)

In Polonia una fattura fra imprese non si manda al cliente: si **emette in
KSeF**, il Krajowy System e-Faktur del Ministero delle Finanze, e il cliente la
riceve da lì. KSeF accetta un solo documento, lo schema nazionale **FA(3)**: un
UBL valido per EN 16931, per KSeF non è una fattura. Il pacchetto scrive FA(3), lo
rilegge, lo cifra e lo invia.

```python
from einvoice import renderer_for_country, get_transport, TransportConfig

rendered = renderer_for_country("PL").render(invoice)          # FA(3)
ksef = get_transport("ksef", TransportConfig(
    name="ksef", api_key=token_ksef, company_id="5260001246",   # il NIP del venditore
    environment="sandbox"))                                     # "production" per KSeF vero
result = await ksef.transmit(rendered, invoice)
status = await ksef.fetch_status(result.provider_id)           # status.sdi_id = numero KSeF
upo = await ksef.fetch_upo(result.provider_id)                 # la ricevuta ufficiale
```

Il Ministero ha due ambienti di prova: `sandbox` è `test`, e con
`extra={"environment": "demo"}` diventa la preproduzione. La forma usata fino alla 0.12,
con il solo `extra={"environment": "test" | "demo" | "prod"}`, vale ancora e sceglie gli
stessi indirizzi.

Tutto quello che segue viene da fonti del Ministero e dalla Gazzetta polacca. Schema, API e guide sono stati letti l'**8 dicembre 2026**; leggi, regolamenti e versioni
dell'API sono stati riletti il **26 dicembre 2026**. L'elenco è in fondo.

## Lo stato delle regole (26/12/2026)

| Da quando | Cosa |
|---|---|
| 1 febbraio 2026 | KSeF 2.0 obbligatorio per chi nel 2024 ha venduto oltre 200 milioni di PLN (IVA compresa). Dallo stesso giorno **tutti ricevono** le fatture in KSeF. |
| 1 aprile 2026 | Obbligatorio per tutti gli altri. |
| fino al 31 dicembre 2026 | Chi nel mese fattura non oltre **10.000 PLN lordi** può ancora emettere fuori da KSeF; superata la soglia, l'obbligo parte da quella fattura e non torna indietro. Le fatture emesse con il **registratore di cassa** restano fuori fino alla stessa data. |
| 1 gennaio 2027 | Obbligo anche per i piccoli esentati fino a quel giorno e per le fatture del registratore di cassa (artt. 145m e 145n della legge IVA). |
| 1 gennaio 2027 | Nei pagamenti fra soggetti IVA si indica il **numero KSeF** della fattura, o l'identificativo collettivo di più fatture (art. 108g). |
| 1 gennaio 2028 | Partono le **sanzioni** per gli errori nell'uso di KSeF (art. 106ni). Erano previste dal 2027: le ha spostate la legge del 6 novembre 2026. |

**Fuori dall'obbligo**: le fatture ai consumatori (B2C), che in KSeF si possono
emettere ma non si devono; i soggetti esteri registrati in Polonia senza sede né
stabile organizzazione che partecipi all'operazione (possono usarlo
volontariamente).

**I token nel 2027: da controllare prima di emettere a gennaio.** Il trasporto entra in KSeF
con un token. Il regolamento in vigore lo ammette **fino al 31 dicembre 2026** (Dz.U. 2025
poz. 1815, § 13 ust. 1 pkt 1). Un progetto del Ministero (n. 138/2026) lo prolunga: i token
di oggi fino al 30 novembre 2027, i nuovi con una durata massima di 365 giorni. Al 26
dicembre non risulta pubblicato (la Gazzetta polacca arriva al n. 1769 del 22 dicembre). Il
Ministero ha risposto che i token **non finiscono** con il 2026 e che per questo cambierà il
regolamento (domande e risposte su KSeF 2.0, n. 39 sui permessi): l'intenzione c'è, la norma no.
L'API è già pronta: i nuovi token si creano con `POST /tokens/rev2`, in produzione dal 1°
gennaio 2027, e le operazioni di prima escono il 30 settembre 2027. Se il regolamento non
esce, l'invio diretto richiede il certificato KSeF, che questo pacchetto non usa ancora.

**Quando KSeF non risponde.** Tre modi, tutti con il documento FA(3):

- *offline24*: si emette senza collegamento e si invia **entro il giorno
  lavorativo successivo**; la fattura non si consegna al cliente prima;
- *offline* (indisponibilità annunciata dal Ministero): invio entro il giorno
  lavorativo dopo la fine dell'indisponibilità;
- *emergenza* (avaria annunciata in BIP e nel software d'interfaccia): invio
  entro **7 giorni lavorativi** dalla fine; è l'unico caso in cui la fattura si
  consegna prima dell'invio.

Con un'avaria **totale**, annunciata dai media, si fattura fuori da FA(3) e non
si invia più niente. Nel trasporto, il modo offline si dichiara con
`extra={"offline_mode": True}`; KSeF stesso marca offline una fattura il cui
`P_1` è anteriore al giorno di invio.

**I codici QR.** Una fattura che arriva al cliente fuori da KSeF (PDF, carta)
porta il **KOD I**, un link che chiunque può aprire per verificare che sia in
KSeF; quelle offline portano anche il **KOD II**, che prova chi le ha emesse ed
è firmato con un certificato KSeF di tipo *Offline*. Sotto il KOD I va il numero
KSeF (o la scritta «OFFLINE» finché non c'è), sotto il KOD II «CERTYFIKAT».

```python
from einvoice import ksef_verification_url
from einvoice.transport.ksef import ksef_certificate_verification_url

ksef_verification_url(xml, environment="prod")
# https://qr.ksef.mf.gov.pl/invoice/5260001246/08-12-2026/<sha256 base64url>
ksef_certificate_verification_url(xml, private_key=chiave, certificate_serial="01F20A5D352AE590",
                                  seller_nip="5260001246", context_value="5260001246")
```

Il pacchetto produce i **link**, non le immagini: nel core non ci sono
dipendenze, e qualunque codificatore ISO/IEC 18004 trasforma la stringa in
codice. Il link si calcola dal file stesso (data `P_1`, NIP del venditore,
SHA-256 dei byte), quindi non può contraddire ciò che è stato inviato: per
questo `KsefDetails.created_at` va fissato se lo stesso documento deve rinascere
identico.

## Il renderer FA(3)

`get_renderer("ksef")`, `renderer_for_country("PL")` o `build_ksef_xml(invoice,
details=...)`. Ogni file è validato in prova contro lo schema ufficiale
vendorizzato (`tests/schemas/ksef`, matrice di 27 casi) e contro i file
d'esempio del Ministero.

### Dal modello neutro a FA(3)

| Modello | FA(3) |
|---|---|
| `seller` (NIP polacco obbligatorio) | `Podmiot1`: `NIP`, `Nazwa`, `Adres` (`AdresL1` via, `AdresL2` CAP e città), `DaneKontaktowe` |
| `buyer` | `Podmiot2`: `NIP` se polacco, `KodUE`+`NrVatUE` se UE (la Grecia è `EL`), `KodKraju`+`NrID` se extra UE, `BrakID` se consumatore |
| `number`, `date`, `currency` | `P_2`, `P_1`, `KodWaluty` |
| periodo uguale su tutte le righe | `P_6` (un giorno) o `OkresFa` (un periodo); altrimenti `P_6A` per riga |
| righe | `FaWiersz`: `P_7`, `Indeks` (codice interno), `GTIN` (0.13.0: da `article_codes`, se è un GTIN vero), `P_8A`, `P_8B`, `P_9A`, `P_10` (sconto **per unità**, senza la percentuale), `P_11`, `P_12` |
| sconti e maggiorazioni di documento | una riga ciascuno, nell'aliquota dei totali |
| totali per aliquota | `P_13_x` / `P_14_x`, `P_15` |
| `split_payment` | `P_18A` («mechanizm podzielonej płatności») |
| riferimenti `invoice` | `DaneFaKorygowanej` (data obbligatoria) |
| riferimenti `order`, `contract`, `ddt` | `Zamowienia`, `Umowy`, `WZ` |
| `payments` | `Platnosc`: `TerminPlatnosci`, `FormaPlatnosci`, `RachunekBankowy` |
| `causale`, `payment_terms_note` | `DodatkowyOpis` con chiave `Uwagi` / `Warunki płatności` |
| `seller.registration_number` | `Stopka/Rejestry`: `KRS` (10 cifre) o `REGON` (9 o 14) |

### Le aliquote non sono solo percentuali

`P_12` vale `23`, `8`, `5` (e `22`/`7` per le rettifiche di fatture vecchie),
oppure un codice: `0 KR`, `0 WDT`, `0 EX`, `zw`, `oo`, `np I`, `np II`. Il
pacchetto lo ricava dalla riga **solo dove non c'è dubbio**:

| Riga | `P_12` | Totale |
|---|---|---|
| aliquota > 0, nessuna natura | l'aliquota | `P_13_1` (23/22), `P_13_2` (8/7), `P_13_3` (5) |
| aliquota 0, nessuna natura | `0 KR` | `P_13_6_1` |
| `N3.2` cessione intracomunitaria | `0 WDT` | `P_13_6_2` |
| `N3.1` esportazione | `0 EX` | `P_13_6_3` |
| `N4` esente | `zw` (+ `P_19`, `P_19A`) | `P_13_7` |
| `N6.x` inversione contabile | `oo` (+ `P_18`) | `P_13_10` |

Tutto il resto vuole una scelta esplicita in `KsefDetails.rate_codes` (numero di
riga → codice). Il caso tipico sono i servizi a un'impresa di un altro paese UE:
la natura italiana `N2.1` dice «non soggetta per territorialità», ma la Polonia
distingue `np II` (servizi dell'art. 100 ust. 1 pkt 4, che vanno nel riepilogo
VAT-UE) da `np I` (tutto il resto fuori territorio), e il codice italiano non
registra quale dei due sia. Indovinare sposterebbe l'importo nel campo sbagliato
della dichiarazione.

```python
details = KsefDetails(rate_codes={1: "np II"})
```

Una riga **esente** porta la base giuridica dell'esenzione: va in
`LineItem.exemption_reason` («art. 43 ust. 1 pkt 32 ustawy o VAT»). Il testo
italiano di ripiego che gli altri formati usano qui sarebbe falso, quindi senza
base giuridica il renderer si ferma.

### Note di credito: la differenza col segno

Il pacchetto tiene positivi gli importi di una nota di credito; FA(3) scrive la
correzione come **differenza** (art. 106j ust. 2 pkt 5), e una riduzione è
negativa: `P_13_1 = -80.00`, `P_15 = -98.40`, come nell'esempio 3 del Ministero.
Il renderer fa la conversione, il lettore la disfa. Una nota di debito è una
`KOR` positiva.

La correzione indica la fattura corretta con numero e data
(`DocumentReference(kind="invoice", doc_id=…, date=…)`) e, se quella fattura è
in KSeF, con il suo **numero KSeF**, che il modello non ha:

```python
build_ksef_xml(nota, details=KsefDetails(
    ksef_numbers={"FV/2026/12/001": "5265877635-20260302-0100001AF629-AF"},
    correction_reason="zwrot towaru", correction_type=2))
```

Una fattura del riferimento senza numero KSeF viene scritta come «emessa fuori
da KSeF» (`NrKSeFN`): giusto per le fatture di prima dell'obbligo, sbagliato per
quelle che KSeF ha numerato. `ksef_number_is_valid()` controlla la somma di
controllo CRC-8 di un numero KSeF.

### Acconti e fattura semplificata

Un acconto (`DocumentType.ADVANCE`) diventa `ZAL` e porta l'**ordine** a cui si
riferisce (`Zamowienie`, obbligatorio per l'art. 106f ust. 1 pkt 4):
`KsefDetails(order_lines=[...])`. La fattura semplificata (`SIMPLIFIED_INVOICE`)
diventa `UPR`: NIP dell'acquirente obbligatorio, totale non oltre 450 PLN o 100
EUR; la sua rettifica è una `KOR`.

### In valuta estera

L'IVA va indicata **anche in złoty** (art. 106e ust. 11): i campi `P_14_xW`.
Serve il cambio, che il pacchetto non indovina:
`KsefDetails(exchange_rate=Decimal("4.2512"))`; va anche su ogni riga come
`KursWaluty`.

### Cosa il renderer rifiuta, e perché

`RenderError` con il motivo, invece di un documento approssimato:

- **fattura di saldo dopo gli acconti** (`ROZ`) e le rettifiche di acconti e
  saldi (`KOR_ZAL`, `KOR_ROZ`): FA(3) vuole nelle righe l'ordine intero e in
  `P_13_x` il residuo ripartito in proporzione al lordo per aliquota; il modello
  rappresenta il saldo all'italiana (righe piene e righe negative di storno) e
  la conversione non è univoca;
- regimi del **margine**, forfait dei **taxi** (aliquote 4 e 3), procedura
  **OSS**, nuovi mezzi di trasporto, triangolazione semplificata;
- **ritenuta**, **cassa previdenziale**, **bollo**, **arrotondamento**: blocchi
  italiani senza un elemento FA(3);
- i tipi documento italiani senza equivalente (integrazioni, autofatture,
  estrazioni da deposito);
- forme di pagamento diverse fra i pagamenti (FA(3) ne porta una per fattura);
- testi oltre il limite dello schema (il renderer non tronca).

Non scritti, senza errore: i dati di trasporto (`TransportDetails`, salvo
l'Incoterm) e gli allegati binari — FA(3) non ha posto per un file.
Unità di enti locali (`JST`) e gruppi IVA (`GV`) sono sempre «2».

## La lettura

`parse_invoice(xml)` riconosce FA(3) dallo spazio dei nomi;
`read_ksef_details(xml)` restituisce ciò che il modello non porta (numeri KSeF,
codici `np`, ordine dell'acconto, `P_16`/`P_17`, cambio). Un documento letto e
riemesso con i suoi dettagli torna **identico byte per byte**, ed è una prova.
I totali, come per gli altri formati, si ricalcolano dalle righe:
`compare_declared_totals(xml)` mette `P_15` accanto al calcolato (nell'esempio 1
del Ministero differiscono di un centesimo). Le perdite sono in
[PARSING.md](PARSING.md).

## Il trasporto KSeF 2.0

`get_transport("ksef", ...)` o il preset `transport_for_provider("ksef",
api_key=token, company_id=nip)`. Il flusso, dall'OpenAPI del Ministero:

1. `POST /auth/challenge` → sfida e `timestampMs`;
2. `GET /security/public-key-certificates` → i certificati del Ministero (uno
   per i token, uno per le chiavi di sessione), scelti per uso e validità;
3. `POST /auth/ksef-token` con `token|timestampMs` cifrato **RSA-OAEP SHA-256
   (MGF1 SHA-256)** e il NIP come contesto; `GET /auth/rev2/{ref}` finché lo
   stato è 200; `POST /auth/token/redeem` → `accessToken` (minuti) e
   `refreshToken` (fino a 7 giorni), rinnovato con `/auth/token/refresh`;
4. `POST /sessions/online` con `formCode` `FA (3)` / `1-0E` / `FA` e una chiave
   **AES-256** nuova cifrata RSA-OAEP, più l'IV di 16 byte;
5. `POST /sessions/online/{ref}/invoices` con la fattura cifrata **AES-256-CBC
   PKCS#7** e SHA-256 e dimensione del file in chiaro e di quello cifrato;
6. `POST /sessions/online/{ref}/close`, che avvia l'UPO di sessione.

`provider_id` è `sessione/fattura`. `fetch_status` normalizza i codici: 100 e
150 in corso, **200 accettata** con il numero KSeF in `sdi_id`, 405–450
rifiutata (440 è un duplicato: il messaggio porta il numero originale), 500 e
550 errore. `fetch_upo` restituisce l'UPO, i byte così come arrivano: l'UPO
d'esempio dell'ambiente di test **non passa** il suo stesso schema v4-3 (il nome
del Ministero porta « - środowisko testowe (TE)» dove lo schema fissa
«Ministerstwo Finansów»), e un validatore stretto li rifiuterebbe tutti.

| Ambiente | API | QR |
|---|---|---|
| `test` | https://api-test.ksef.mf.gov.pl/v2 | https://qr-test.ksef.mf.gov.pl |
| `demo` (preproduzione) | https://api-demo.ksef.mf.gov.pl/v2 | https://qr-demo.ksef.mf.gov.pl |
| `prod` | https://api.ksef.mf.gov.pl/v2 | https://qr.ksef.mf.gov.pl |

`httpx` (extra `providers`) e `cryptography` (extra `signing`) si importano
dentro le funzioni: il core resta senza dipendenze. Le prove usano
`httpx.MockTransport` con un KSeF finto che **decifra** token, chiave e fattura
con la chiave privata di prova.

### Le fatture ricevute

`list_received` elenca le fatture in cui l'azienda è il compratore e `fetch_received` ne scarica una, come con
ogni canale che riceve ([RECEIVING.md](RECEIVING.md)). KSeF
ammette 20 elenchi e 64 file all'ora: chi ne riceve molte ordina un **pacchetto**, il modo che il Ministero
consiglia. Porta fino a 10.000 fatture coi loro file, e se ne possono ordinare 20 all'ora:

```python
page = await ksef.export_received(since=ultimo_complete_until)
for document in page:
    archivia(document.filename, document.content)
while page.next:                                   # il pacchetto era pieno, o il periodo più lungo
    page = await ksef.export_received(after=page.next)
    ...
salva(page.complete_until)                         # da qui riparte la prossima lettura
```

- **La lettura seguente parte da `complete_until`**: fino a lì l'archivio di KSeF è completo. Il Ministero chiede
  di aspettare almeno 15 minuti fra una lettura e l'altra. Conviene salvarlo dopo ogni pacchetto.
- **Il pacchetto si prepara dopo l'ordine.** Il metodo aspetta `extra["export_wait"]` secondi (300); se non bastano
  solleva `ProviderUnreachable`, e la stessa chiamata, rifatta dallo stesso processo, ritira quel pacchetto. La
  chiave che lo apre sta solo nella memoria di chi lo ha ordinato.
- **Sta in memoria**: niente finisce su disco. `extra["export_max_bytes"]` (1 GiB) è il tetto da aperto,
  `extra["export_days"]` (99 al massimo) accorcia il periodo di un pacchetto.
- Con `extra={"use_exports": True}` anche `list_received` passa dai pacchetti: chi scorre le pagine non cambia niente.
- Un file che manca, o la cui impronta non torna, arriva con `document.problem` e senza `content`.

KSeF non pubblica quanto ci mette a preparare un pacchetto né per quanto lo tiene.

**Non implementato**: l'accesso con certificato KSeF o firma qualificata (`/auth/xades-signature`:
`einvoice.xades` firma le fatture spagnole, non questa richiesta), la sessione batch, la gestione
dei token e dei certificati via API, l'identificativo collettivo per i pagamenti.

## Configurare il token

Il token KSeF si genera una volta, nell'**Aplikacja Podatnika KSeF**: accesso
con profilo fiduciario (Węzeł krajowy) o firma o sigillo qualificati, menu
«Tokeny / Generuj token», nome e permessi (emettere e consultare fatture),
copia: l'applicazione lo mostra **una volta sola**. Dal 2027 un token nuovo ha una
scadenza: la data si segna fra i controlli periodici, insieme a quella dei certificati. La guida del preset (`setup_guide("ksef", lingua)`, 31 lingue) lo
spiega passo per passo, insieme all'ambiente **TEST**: accetta certificati
autofirmati al posto di quelli qualificati, e i suoi dati sono visibili agli
altri integratori, quindi NIP casuali e mai dati veri.

## Fonti

Lette il 26 dicembre 2026:

- Sanzioni dal 1° gennaio 2028: legge del 6 novembre 2026, Dz.U. 2026 poz. 1745, art. 2 pkt 2,
  https://api.sejm.gov.pl/eli/acts/DU/2026/1745/text.pdf
- Numero KSeF nei pagamenti, fine delle esenzioni del 2026: Dz.U. 2025 poz. 1203 (artt. 108g,
  145m, 145n; art. 17), https://api.sejm.gov.pl/eli/acts/DU/2025/1203/text.pdf
- Token fino al 31 dicembre 2026: Dz.U. 2025 poz. 1815, § 13,
  https://api.sejm.gov.pl/eli/acts/DU/2025/1815/text.pdf; il progetto di proroga:
  https://legislacja.rcl.gov.pl/projekt/12416152; la risposta del Ministero:
  https://ksef.podatki.gov.pl/pytania-i-odpowiedzi-ksef-20/
- Versioni dell'API: la 2.11.1 è su tutti gli ambienti dal 22 dicembre 2026,
  https://github.com/CIRFMF/ksef-docs/blob/main/api-changelog.md
- Ricezione: https://github.com/CIRFMF/ksef-docs, `pobieranie-faktur/pobieranie-faktur.md`,
  `pobieranie-faktur/przyrostowe-pobieranie-faktur.md`, `pobieranie-faktur/hwm.md`, `limity/limity-api.md`

Lette l'8 dicembre 2026:

- Schema FA(3): http://crd.gov.pl/wzor/2025/06/25/13775/schemat.xsd (e i tipi
  importati da `crd.gov.pl/xml/schematy/dziedzinowe/mf/2022/01/05/eD/DefinicjeTypy/`).
- «Broszura informacyjna dotycząca struktury logicznej FA(3)» e «Information sheet
  on the FA(3) logical structure» (agosto 2026), file d'esempio FA(3), «Podręcznik
  KSeF 2.0 cz. I» (06/08/2026): https://ksef.podatki.gov.pl/pliki-do-pobrania-ksef-20/
- Date e obblighi: https://ksef.podatki.gov.pl/od-kiedy-trzeba-wystawiac-faktury-w-ksef/
  (30/04/2026), https://ksef.podatki.gov.pl/wyjasnienia/co-warto-wiedziec-przed-startem-ii-etapu-wdrozenia-krajowego-systemu-e-faktur/
  (31/03/2026), https://ksef.podatki.gov.pl/etapy-wdrozenia-ksef/ (29/05/2026),
  https://ksef.podatki.gov.pl/pytania-i-odpowiedzi-ksef-20/.
- API KSeF 2.0: OpenAPI di `api-test`, `api-demo`, `api` `.ksef.mf.gov.pl/docs/v2/openapi.json`
  e la guida per integratori
  https://github.com/CIRFMF/ksef-docs (`uwierzytelnianie.md`, `sesja-interaktywna.md`,
  `tokeny-ksef.md`, `srodowiska.md`, `kody-qr.md`, `tryby-offline.md`,
  `faktury/numer-ksef.md`, `bezpieczenstwo/klucze-publiczne-do-szyfrowania.md`).

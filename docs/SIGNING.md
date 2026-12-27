# Firma, certificati e conservazione

Un certificato di firma scade, e il giorno in cui scade non cambia niente di visibile: il
file si apre, la schermata di configurazione è ancora verde, e il documento viene rifiutato
settimane dopo. Questa pagina dice come firmare, che cosa controllare prima e che cosa
consegnare al conservatore.

## Quando serve la firma

Verso la pubblica amministrazione la firma è obbligatoria; fra privati è facoltativa. SdI
ammette due formati (specifiche tecniche SdI 1.8.5 del 20/11/2026, in vigore dall'11/01/2027,
§2.1, lette il 26/12/2026 su
[fatturapa.gov.it](https://www.fatturapa.gov.it/it/norme-e-regole/DocumentazioneSDI/)):

| Formato | File | Nel pacchetto |
|---|---|---|
| CAdES Baseline B | `.xml.p7m` | `sign_cades()` |
| XAdES Baseline B, *enveloped* | `.xml` | no: la firma XAdES del pacchetto è quella di Facturae ([SPAIN.md](SPAIN.md)) |

SdI vuole anche l'ora della firma (attributo `signing-time`): senza, scarta con 00103.

## Firmare

```python
from einvoice import sign_cades, sign_filename

p7m = sign_cades(xml_bytes, p12_bytes, "passphrase")
name = sign_filename("IT01234567890_00001.xml")        # IT01234567890_00001.xml.p7m
```

La firma è *attached*, come SdI la vuole in un `.p7m`: la busta contiene il file com'è, byte
per byte, il certificato di chi firma, la catena trovata nell'archivio e i quattro attributi
firmati che ETSI EN 319 122-1 chiede al livello B-B: `content-type`, `message-digest`,
`signing-time`, `signing-certificate-v2`. SHA-256, chiavi RSA o EC. La suite fa verificare la
busta anche a OpenSSL (`cms -verify -cades`).

Serve l'extra `signing` ([installazione](QUICKSTART.md#installazione)): `cryptography` si
importa solo quando si firma, e il nucleo resta senza dipendenze. Con l'engine:

```python
from einvoice import EInvoiceEngine, P12Signer

engine = EInvoiceEngine(renderer, transport, signer=P12Signer("firma.p12", "passphrase"))
```

Un certificato scaduto o non ancora valido non firma: `sign_cades` solleva `ValueError` con le
date. SdI scarterebbe il file con 00100.

### Che cosa resta fuori

- **Il certificato.** Verso la pubblica amministrazione deve essere di firma elettronica
  qualificata (eIDAS), intestato a chi firma e rilasciato da un prestatore dell'elenco AgID.
  Con un certificato qualsiasi, anche quello TLS di un sito, la busta è ben formata e SdI la
  scarta (00104, 00107).
- **Smart card e firma remota.** Molti certificati qualificati non escono dal dispositivo o
  dal servizio che li tiene, e un `.p12` non esiste. In quel caso si firma con quel servizio e
  si passa al trasporto il file firmato, oppure si scrive un `Signer` che lo chiama
  ([TRANSPORT.md](TRANSPORT.md)).
- **Marca temporale e livelli a lungo termine** (B-T, B-LT, B-LTA): li aggiunge il
  conservatore.

## Leggere un `.p7m` ricevuto

Le fatture passive arrivano spesso firmate: un `….xml.p7m` è una busta PKCS#7 con l'XML dentro.
Per aprirle non serve `cryptography`:

```python
from einvoice import extract_p7m, parse_invoice, unwrap_signed_file

xml = extract_p7m(contenuto)
nome, xml = unwrap_signed_file("IT0123_ab1.xml.p7m", contenuto)   # "IT0123_ab1.xml"
fattura = parse_invoice(xml)
```

Le buste vere non sono tutte uguali. Si leggono DER e BER (con le lunghezze indefinite che
alcuni programmi di firma scrivono), contenuti spezzati in più pezzi, base64, buste firmate
più volte. Una
firma staccata, dove il documento non è nella busta, e una struttura rotta sono un
`ValidationError`, come ogni altro file rovinato. I trasporti PEC e SdICoop aprono da soli le fatture che ricevono.

**Aprire non è verificare.** `extract_p7m` dice che cosa c'è nella busta. Per sapere chi l'ha
chiusa e se la firma è valida servono una libreria crittografica e le liste di fiducia eIDAS:
il pacchetto non lo fa, e il risultato non va presentato come «firma verificata».

## Controllare il certificato prima di usarlo

```python
from einvoice import SigningUnavailable, inspect_p12

try:
    cert = inspect_p12(archivio, passphrase)
except SigningUnavailable:
    ...          # manca l'extra: qui non si può controllare
except ValueError:
    ...          # archivio non valido o passphrase sbagliata: da rifiutare
```

`inspect_p12()` apre l'archivio senza firmare niente.

| Campo o metodo | Che cosa dice |
|---|---|
| `subject`, `issuer` | Di chi è e chi l'ha emesso |
| `serial_number` | Quale certificato è, quando ce n'è più d'uno |
| `valid_from`, `valid_until` | Da quando e fino a quando vale, in UTC: l'ora locale sposterebbe il confine di un giorno |
| `is_expired(on=…)`, `is_not_yet_valid(on=…)` | Se oggi, o quel giorno, è fuori validità |
| `days_until_expiry(on=…)` | Quanti giorni restano, negativi se è scaduto |
| `expires_within(30)` | Se è ora di rinnovarlo |

I due errori chiedono due risposte diverse, e un `except Exception` li confonde: chi li
trattava tutti come «manca l'estensione» salvava per valido un archivio corrotto, che
riemergeva al primo invio vero.

| Eccezione | Significa | Che cosa fare |
|---|---|---|
| `ValueError` | L'archivio o la passphrase sono sbagliati | Rifiutare la configurazione |
| `SigningUnavailable` | Manca `cryptography` su questa macchina | Accettare e ricontrollare alla prima firma |

`SigningUnavailable` eredita anche da `RuntimeError`, come l'errore che c'era prima: chi già lo
catturava non cambia niente.

### Che cosa mostrare a chi configura

- Il **soggetto**, per riconoscere quale certificato è caricato.
- La **scadenza**, sempre, e non solo quando è vicina: «certificato caricato» da solo nasconde
  l'informazione che conta.
- Un **avviso a 30 giorni**: rinnovare una firma qualificata richiede tempo.
- Il **rifiuto al salvataggio** di un certificato già scaduto: ogni firma verrebbe respinta.

## Conservazione

```python
from einvoice import build_conservation_package

package = build_conservation_package(
    [{"filename": "IT01234567890_00001.xml", "content": xml_bytes,
      "invoice_number": "2027/1", "invoice_date": "2027-01-15"}],
    out_dir="conservazione")
print(package)          # conservazione/conservazione_20270115093000.zip
```

Il pacchetto contiene i file, `manifest.json` con l'impronta SHA-256 di ciascuno e un indice
`pdd_index.xml`. È quello da **consegnare a un conservatore**: da solo non è conservazione a
norma. Compare col suo nome solo quando è completo, e un nome già usato è un `FileExistsError`
(`overwrite=True` per sostituirlo di proposito).

`WebhookConservationProvider` lo consegna a un indirizzo HTTP, se il conservatore ne ha uno.
Una risposta che non arriva è `OutcomeUnknown`: prima di riprovare si controlla dal
conservatore.

L'accreditamento AgID dei conservatori non c'è più. Il
[regolamento](https://www.agid.gov.it/sites/agid/files/2024-05/regolamento_sui_criteri_di_conservazione.pdf)
che lo ha sostituito fissa i requisiti di chi conserva per conto di una pubblica amministrazione
(art. 1, letto il 26/12/2026). Un'impresa sceglie il suo con un contratto, e può chiedere gli stessi
requisiti.

Per quanti anni conservare lo dicono i profili dei paesi:

```python
from einvoice import profile_for

profile_for("IT").fiscal_rules.retention_years   # 10
profile_for("DE").fiscal_rules.retention_years   # 8
profile_for("US").fiscal_rules.retention_years   # None: è una regola dei singoli stati
```

Le altre regole sono in [TAXES.md](TAXES.md), i canali di invio in
[TRANSPORT.md](TRANSPORT.md), i controlli prima della produzione in
[PRODUCTION.md](PRODUCTION.md).

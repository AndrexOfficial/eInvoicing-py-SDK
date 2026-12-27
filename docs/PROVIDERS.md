# Fornitori

Chi porta la fattura a destinazione: intermediari, portali nazionali, Access Point Peppol,
gestionali. Per ognuno c'è una scheda (un *preset*) con trasporto, credenziali, formato,
ambiente di prova e la pagina ufficiale in cui questi fatti si leggono, con la data.

```python
from einvoice import transport_for_provider

transport = transport_for_provider("aruba", environment="simulator")
```

```bash
einvoice providers                # tutti
einvoice providers --country IT   # chi serve l'Italia
einvoice providers aruba          # la scheda intera, in JSON
einvoice providers aruba --setup  # i passi per collegarlo
```

I tre ambienti (produzione, prova del fornitore, simulatore) sono in
[ENVIRONMENTS.md](ENVIRONMENTS.md). Il simulatore c'è sempre, anche dove il fornitore non ha
prove.

## Come si leggono le tabelle

**Da qui** dice che cosa succede usando il fornitore con questo pacchetto:

| Valore | Significa |
|---|---|
| **pronto** | il contratto è pubblico, il trasporto lo segue per intero e le prove ne ricostruiscono le richieste. Nel codice è `endpoints_verified=True` |
| da completare | la forma è giusta, i dettagli no: percorsi e nomi dei campi si confermano sulla documentazione dell'account e si passano in `extra` |
| trasporto dedicato | il canale segue specifiche pubbliche e ha un modulo suo ([SDI.md](SDI.md)): servono la casella o l'accreditamento |
| non ancora | manca qualcosa di preciso, scritto accanto. Il trasporto si ferma alla costruzione e lo dice |
| il file si consegna a mano | il canale non ha un'API: il pacchetto produce il file, lo carica una persona |

«Pronto» non vuol dire provato con un account vero: nessuna chiamata ai fornitori fa parte
delle prove di questo pacchetto. La prima prova con le proprie credenziali si fa
nell'ambiente di prova, seguendo [PRODUCTION.md](PRODUCTION.md).

«Da completare» si dice apposta. Molti fornitori danno il contratto della loro API solo a chi ha un account, e
alcuni cambiano i percorsi da un piano all'altro. Un indirizzo che nessuno ha letto sembrerebbe un'integrazione e si
fermerebbe al primo invio. Per questo quasi tutti chiedono anche il `base_url` a chi li usa.

**Ambiente di prova** riporta ciò che pubblica il fornitore:

| Valore | Significa |
|---|---|
| indirizzo pubblico | c'è un indirizzo di prova, e il trasporto lo usa da solo |
| stesso indirizzo, credenziali di prova | si riconosce la prova dalla credenziale o da un parametro |
| indirizzo dato dal fornitore | arriva con l'account: si passa come `sandbox_base_url` |
| non c'è | ogni invio è vero: restano il simulatore e la produzione |
| non documentato | la documentazione pubblica non ne parla. Si chiede al fornitore |

## I fornitori

<!-- inizio delle tabelle scritte da scripts/providers_table.py -->

Sono **81**.

| Da qui | Quanti |
|---|---|
| pronto | 44 |
| da completare | 22 |
| non ancora | 7 |
| il file si consegna a mano | 5 |
| trasporto dedicato | 3 |

| Ambiente di prova del fornitore | Quanti |
|---|---|
| indirizzo pubblico | 37 |
| stesso indirizzo, credenziali di prova | 10 |
| indirizzo dato dal fornitore | 12 |
| non c'è | 4 |
| non documentato | 18 |

## Per paese

| Paese | Fornitori |
|---|---|
| AT | `erechnung_at`, `ecosio` |
| BE | `unifiedpost`, `billit`, `exact`, `maventa` |
| CH | `abacus`, `bexio`, `swisscom_conextrade`, `ebill_ch` |
| CZ | `isds` |
| DE | `comarch`, `datev`, `ecosio`, `maventa`, `seeburger` |
| DK | `logiq`, `maventa`, `nemhandel`, `visma` |
| EE | `maventa` |
| ES | `b2brouter`, `cegid`, `face`, `face_webservice`, `seres`, `verifactu`, `voxel` |
| FI | `apix`, `maventa`, `opuscapita`, `visma` |
| FR | `unifiedpost`, `cegid`, `chorus_pro`, `docaposte`, `esker`, `generix`, `iopole`, `pennylane`, `sage`, `seres`, `voxel` |
| IS | `maventa` |
| IT | `agenzia_entrate`, `aruba`, `assoinvoice`, `b2brouter`, `credemtel`, `danea`, `fattura_elettronica_api`, `fattura_per_tutti`, `fattura24`, `fatturaelettronica_app`, `fattureincloud`, `fiscozen`, `wolters_kluwer`, `infocert`, `invoicetronic`, `libero_sifattura`, `namirial`, `notartel`, `openapi_it`, `passepartout`, `register_it`, `sdipec`, `sdi_pec`, `sdicoop`, `agyo`, `zucchetti` |
| LT | `sabis` |
| LV | `maventa` |
| NL | `unifiedpost`, `billit`, `digipoort`, `exact`, `maventa`, `visma` |
| NO | `logiq`, `maventa`, `opuscapita`, `visma` |
| PL | `comarch`, `ksef` |
| PT | `saphety` |
| RO | `efactura_anaf`, `smartbill` |
| SE | `galaxygw`, `inexchange`, `logiq`, `maventa`, `opuscapita`, `qvalia`, `tickstar`, `visma` |
| Europa | `b2brouter`, `unifiedpost`, `comarch`, `ecosio`, `esker`, `galaxygw`, `generix`, `logiq`, `opuscapita`, `qvalia`, `seeburger`, `storecove`, `tickstar` |
| mondo | `avalara`, `basware`, `coupa`, `edicom`, `fonoa`, `pagero`, `sap_business_network`, `sni`, `sovos`, `tradeshift`, `tungsten`, `vertex` |

## Per categoria

### Intermediari SdI

| Fornitore | Paesi | Formato | Ambiente di prova | Si ottiene | Fonte | Da qui |
|---|---|---|---|---|---|---|
| Aruba Fatturazione Elettronica `aruba` | IT | FatturaPA | indirizzo pubblico | su richiesta | [26/12/2026](https://fatturazioneelettronica.aruba.it/apidoc/docs.html) | **pronto** |
| Credemtel `credemtel` | IT | FatturaPA | non documentato | — | [26/12/2026](https://www.credemtel.it/library/Documenti/WP_FatturaPA.pdf) | da completare con il contratto e l'indirizzo |
| Fattura Elettronica API `fattura_elettronica_api` | IT | FatturaPA | indirizzo pubblico | registrazione | [26/12/2026](https://www.fattura-elettronica-api.it/faq/) | **pronto** |
| Fattura per tutti `fattura_per_tutti` | IT | FatturaPA | indirizzo dato dal fornitore | su richiesta | [26/12/2026](https://fatturapertutti.it/Sviluppatori-e-Softwarehouse) | **pronto** |
| Fiscozen `fiscozen` | IT | FatturaPA | non documentato | — | [26/12/2026](https://www.fiscozen.it/faq/) | da completare con il contratto e l'indirizzo |
| Genya Fattura Smart (Wolters Kluwer) `wolters_kluwer` | IT | FatturaPA | non documentato | — | [26/12/2026](https://assets.contenthub.wolterskluwer.com/api/public/content/2599468-software-genya-fattura-smart-f7afc386b4?v=86008647) | da completare con il contratto e l'indirizzo |
| InfoCert Legalinvoice HUB `infocert` | IT | FatturaPA | indirizzo pubblico | su richiesta | [26/12/2026](https://devportal.infocert.digital/linv/summary/2/3/application-environment) | **pronto** |
| Invoicetronic `invoicetronic` | IT | FatturaPA | stesso indirizzo, credenziali di prova | registrazione | [26/12/2026](https://invoicetronic.com/en/docs/sandbox/) | **pronto** |
| Libero SiFattura `libero_sifattura` | IT | FatturaPA | non documentato | — | [26/12/2026](https://info.libero.it/contratti/libero-sifattura/) | da completare con il contratto e l'indirizzo |
| Namirial `namirial` | IT | FatturaPA | indirizzo dato dal fornitore | su richiesta | [26/12/2026](https://partner.namirial.it/fatturazione-elettronica/) | non ancora: il servizio per i partner è SOAP («WebService Fattura Elettronica Attiva» e «Passiva», su NamirialArchive) e il contratto non è pubblicato |
| Notartel `notartel` | IT | FatturaPA | non documentato | — | [26/12/2026](https://neonotai.notartel.it/prodotti/) | da completare con il contratto e l'indirizzo |
| OpenAPI.it Fatturazione `openapi_it` | IT | FatturaPA | indirizzo pubblico | registrazione | [26/12/2026](https://console.openapi.com/oas/en/sdi.openapi.json) | **pronto** |
| Register.it Fatturazione `register_it` | IT | FatturaPA | non documentato | — | [26/12/2026](https://www.register.it/fatturazione-elettronica/) | il file si consegna a mano |
| TeamSystem Digital Invoice (ex Agyo) `agyo` | IT | FatturaPA | non documentato | — | [26/12/2026](https://www.teamsystem.com/store/ts-digital-invoice/) | da completare con il contratto e l'indirizzo |
| Zucchetti Digital Hub `zucchetti` | IT | FatturaPA | indirizzo dato dal fornitore | su richiesta | [26/12/2026](https://www.zucchetti.it/it/cms/soluzioni/obblighi-normativi/fatturazione-elettronica/digital-hub/fatturazione-elettronica-aziende-descrizione.html) | trasporto dedicato, con l'indirizzo dato dal canale |

### Portali e canali nazionali

| Fornitore | Paesi | Formato | Ambiente di prova | Si ottiene | Fonte | Da qui |
|---|---|---|---|---|---|---|
| Agenzia delle Entrate — Fatture e Corrispettivi `agenzia_entrate` | IT | FatturaPA | non c'è | — | [26/12/2026](https://www.fatturapa.gov.it/it/sistemainterscambio/sperimentazione/) | il file si consegna a mano |
| Chorus Pro `chorus_pro` | FR | CII | indirizzo pubblico | [registrazione](https://chorus-pro.gouv.fr/qualif) | [26/12/2026](https://portail.chorus-pro.gouv.fr/aife_documentation?id=kb_article_view&sysparm_article=KB0011554) | **pronto** |
| Digipoort `digipoort` | NL | UBL | indirizzo dato dal fornitore | [su richiesta](https://aansluiten.procesinfrastructuur.nl/site/registratienieuw) | [26/12/2026](https://aansluiten.procesinfrastructuur.nl/site/nieuwe-digipoort/digipoort-migratie) | non ancora: Digipoort prende la UBL-OHNL 1.9, che questo pacchetto non scrive, in messaggi SOAP (WUS) firmati con un certificato PKIoverheid |
| e-Factura (ANAF) `efactura_anaf` | RO | UBL | indirizzo pubblico | [registrazione](https://www.anaf.ro/InregOauth) | [26/12/2026](https://mfinante.gov.ro/static/10/eFactura/prezentare%20api%20efactura.pdf) | **pronto** |
| e-Rechnung.gv.at `erechnung_at` | AT | UBL | indirizzo pubblico | su richiesta | [26/12/2026](https://www.erechnung.gv.at/erb/en_GB/tec_test_ws) | **pronto** |
| FACe `face` | ES | Facturae | indirizzo pubblico | registrazione | [26/12/2026](https://administracionelectronica.gob.es/ctt/resources/Soluciones/334/Descargas/FACe%20-%20Manual%20de%20API%20de%20Proveedores.pdf?idIniciativa=334&idElemento=28754) | **pronto** |
| FACe (servizio web per integratori) `face_webservice` | ES | Facturae | indirizzo pubblico | [registrazione](https://se-integradores-face.redsara.es/inicio) | [26/12/2026](https://administracionelectronica.gob.es/ctt/resources/Soluciones/334/Descargas/Manual%20SOAP%20Retrocompatible%20facturasspp.pdf?idIniciativa=334&idElemento=27016) | **pronto** |
| ISDS (datové schránky) `isds` | CZ | UBL | indirizzo pubblico | su richiesta | [26/12/2026](https://datovka.gov.cz/info/cs/95.html) | **pronto** |
| KSeF (Krajowy System e-Faktur) `ksef` | PL | FA(3) | indirizzo pubblico | aperto a tutti | [26/12/2026](https://github.com/CIRFMF/ksef-docs/blob/main/srodowiska.md) | **pronto** |
| Nemhandel `nemhandel` | DK | UBL | indirizzo pubblico | — | [26/12/2026](https://nemhandel.dk/vejledning-vejleding-til-nemhandel-demo-miljoe-test-miljoe) | non ancora: Nemhandel è una rete AS4 fra access point, con busta SBDH e certificato danese, e la fattura è OIOUBL 2.1, che questo pacchetto non scrive |
| SABIS `sabis` | LT | UBL | indirizzo pubblico | [registrazione](https://sabis-mok.nbfc.lt) | [26/12/2026](https://sabis.nbfc.lt/universali-sasaja/) | **pronto** |
| SdI via PEC `sdipec` | IT | FatturaPA | non c'è | — | [26/12/2026](https://www.fatturapa.gov.it/export/documenti/Specifiche-tecniche-relative-al-Sistema-di-Interscambio-versione-1.8.4.pdf) | il file si consegna a mano |
| SdI via PEC (automatica) `sdi_pec` | IT | FatturaPA | non c'è | — | [26/12/2026](https://www.fatturapa.gov.it/export/documenti/Specifiche-tecniche-relative-al-Sistema-di-Interscambio-versione-1.8.4.pdf) | trasporto dedicato |
| SdI via SdICoop (canale accreditato) `sdicoop` | IT | FatturaPA | indirizzo dato dal fornitore | accreditamento | [26/12/2026](https://www.fatturapa.gov.it/it/sistemainterscambio/sperimentazione/) | trasporto dedicato, con l'indirizzo dato dal canale |
| VERI*FACTU (AEAT) `verifactu` | ES | VERI*FACTU | indirizzo pubblico | [aperto a tutti](https://preportal.aeat.es/) | [26/12/2026](https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/aplicaciones/es/aeat/tikeV1.0/cont/ws/SistemaFacturacion.wsdl) | **pronto** |

### Access Point Peppol e reti

| Fornitore | Paesi | Formato | Ambiente di prova | Si ottiene | Fonte | Da qui |
|---|---|---|---|---|---|---|
| B2Brouter `b2brouter` | ES, IT, Europa | UBL | stesso indirizzo, credenziali di prova | [registrazione](https://app.b2brouter.net/en/register) | [26/12/2026](https://docs.b2brouter.net/en/developers/testing/sandbox/) | **pronto** |
| Banqup (ex Unifiedpost) `unifiedpost` | BE, NL, FR, Europa | UBL | indirizzo pubblico | [su richiesta](https://dev.cve.btx.banqup.com/) | [26/12/2026](https://docs.btx.banqup.com/docs/api-guides/getting-started/faq) | **pronto** |
| Basware `basware` | mondo | UBL | indirizzo pubblico | su richiesta | [26/12/2026](https://web.archive.org/web/20260611075114/https://developer.basware.com/en/api/network/guide) | **pronto** |
| Billit `billit` | BE, NL | UBL | indirizzo pubblico | [registrazione](https://my.sandbox.billit.be/Account/Register) | [26/12/2026](https://docs.billit.be/docs/sandbox-vs-production-1) | **pronto** |
| Conextrade (Swisscom) `swisscom_conextrade` | CH | UBL | non documentato | — | [26/12/2026](https://www.swisscom.ch/en/business/enterprise/offer/platforms-applications/business-process-tranformation/conextrade.html) | da completare con il contratto e l'indirizzo |
| eBill (SIX) `ebill_ch` | CH | UBL | indirizzo pubblico | [su richiesta](https://www.ebill.ch/en/home/partner/partner-contact.html) | [26/12/2026](https://www.ebill.ch/en/home/download-center.html) | non ancora: accetta solo eBill PDF/A-3 (SIX) |
| ecosio (Vertex) `ecosio` | AT, DE, Europa | UBL | indirizzo pubblico | su richiesta | [26/12/2026](https://connect.ecosio.com/reference/getting-started-with-our-api) | **pronto** |
| Finago Apix `apix` | FI | UBL | indirizzo pubblico | [su richiesta](https://apix.fi/api/) | [26/12/2026](https://wiki.apix.fi/rest-api-for-external-usage) | **pronto** |
| Galaxy Gateway (Tickstar) `galaxygw` | SE, Europa | UBL | indirizzo pubblico | [su richiesta](https://www.tickstar.com/freesignup/) | [26/12/2026](https://app.swaggerhub.com/apis/galaxygateway/Transaction-API/2.1.30) | **pronto** |
| InExchange `inexchange` | SE | UBL | indirizzo pubblico | su richiesta | [26/12/2026](https://api.inexchange.com/docs/ApiTesting) | **pronto** |
| Iopole `iopole` | FR | UBL | indirizzo pubblico | [registrazione](https://labs.iopole.io) | [26/12/2026](https://docs.iopole.com/docs/iopole-api/reference) | da completare con il contratto |
| Logiq `logiq` | NO, SE, DK, Europa | UBL | indirizzo dato dal fornitore | su richiesta | [26/12/2026](https://www.logiqconnect.com/resources/insights/how-to-set-up-microsoft-dynamics-365-business-central-e-documents-with-logiq) | da completare con il contratto e l'indirizzo |
| Maventa (InExchange) `maventa` | FI, SE, NO, DK, NL, BE, DE, EE, LV, IS | UBL | indirizzo pubblico | [su richiesta](https://testing.maventa.com/registrations?lang=en) | [26/12/2026](https://documentation.maventa.com/integration-guide/getting-started/) | **pronto** |
| OpusCapita (GEP) `opuscapita` | FI, SE, NO, Europa | UBL | indirizzo pubblico | su richiesta | [26/12/2026](https://docs.messagesnetwork.com/upload-api) | da completare con il contratto e l'indirizzo |
| Pagero (Thomson Reuters) `pagero` | mondo | UBL | stesso indirizzo, credenziali di prova | su richiesta | [26/12/2026](https://pagero.github.io/additional-functionality/send-modes/) | **pronto** |
| Qvalia `qvalia` | SE, Europa | UBL | indirizzo pubblico | [su richiesta](https://app.qvalia.com/#/signup?paymentPlan=SC_MEDIUM) | [26/12/2026](https://api.qvalia.io/api-documentation/apis/transaction-api) | **pronto** |
| Storecove `storecove` | Europa | UBL | stesso indirizzo, credenziali di prova | [su richiesta](https://www.storecove.com/start-now/) | [26/12/2026](https://www.storecove.com/us/en/mystorecove/faq) | **pronto** |
| Tickstar (Xero) `tickstar` | SE, Europa | UBL | indirizzo pubblico | [su richiesta](https://www.tickstar.com/freesignup/) | [26/12/2026](https://app.swaggerhub.com/apis/galaxygateway/Transaction-API/2.1.30) | **pronto** |
| Tradeshift `tradeshift` | mondo | UBL | indirizzo pubblico | [registrazione](https://sandbox.tradeshift.com/register/) | [26/12/2026](https://developers.tradeshift.com/docs/guides/get-started) | **pronto** |

### Gestionali

| Fornitore | Paesi | Formato | Ambiente di prova | Si ottiene | Fonte | Da qui |
|---|---|---|---|---|---|---|
| Abacus `abacus` | CH | UBL | non documentato | — | [26/12/2026](https://downloads.abacus.ch/fileadmin/ablage/abaconnect/htmlfiles/docs/restapi/abacus_authorization_rest_api.html) | da completare con il contratto e l'indirizzo |
| AssoInvoice (AssoSoftware) `assoinvoice` | IT | FatturaPA | non documentato | — | [26/12/2026](https://www.assosoftware.it/servizi-offerti/assoinvoice/) | il file si consegna a mano |
| bexio `bexio` | CH | UBL | stesso indirizzo, credenziali di prova | [registrazione](https://www.bexio.com/en-CH/api/sandbox-account) | [26/12/2026](https://www.bexio.com/en-CH/api/sandbox-account) | **pronto** |
| Cegid eConnect `cegid` | FR, ES | UBL | indirizzo dato dal fornitore | su richiesta | [26/12/2026](https://developers.cegid.com/docreference/BusinessUnits/eFacture-APIM-CC-Doc/external-app.html) | da completare con il contratto e l'indirizzo |
| Danea Easyfatt `danea` | IT | FatturaPA | non documentato | — | [26/12/2026](https://www.danea.it/software/easyfatt/xml/) | il file si consegna a mano |
| DATEV `datev` | DE | UBL | indirizzo pubblico | [registrazione](https://developer.datev.de/) | [26/12/2026](https://developer.datev.de/de/product-detail/traffiqx-invoice/1.0.0/documentation/sandbox-details) | **pronto** |
| Exact Online `exact` | NL, BE | UBL | stesso indirizzo, credenziali di prova | su richiesta | [26/12/2026](https://www.exact.com/nl/app-store/developer) | **pronto** |
| Fattura24 `fattura24` | IT | FatturaPA | non c'è | — | [26/12/2026](https://www.fattura24.com/documentazione-legale/regolamento-api/) | non ancora: l'API crea il documento dentro l'account, da un formato suo, e non lo trasmette a SdI |
| FatturaElettronica APP `fatturaelettronica_app` | IT | FatturaPA | non documentato | — | [26/12/2026](https://www.fatturaelettronica-app.it/) | da completare con il contratto e l'indirizzo |
| Fatture in Cloud (TeamSystem) `fattureincloud` | IT | FatturaPA | stesso indirizzo, credenziali di prova | — | [26/12/2026](https://developers.fattureincloud.it/docs/guides/e-invoice-management/) | **pronto** |
| Passepartout `passepartout` | IT | FatturaPA | non documentato | — | [26/12/2026](https://www.passepartout.net/funzioni/gestionale-fatturazione-elettronica) | da completare con il contratto e l'indirizzo |
| Pennylane `pennylane` | FR | UBL | stesso indirizzo, credenziali di prova | registrazione | [26/12/2026](https://help.pennylane.com/fr/articles/18773-creer-un-environnement-de-test) | **pronto** |
| Sage E-Invoicing `sage` | FR | UBL | indirizzo pubblico | su richiesta | [26/12/2026](https://developer.sage.com/e-invoicing/docs/v1.15.0/get-started/environments) | **pronto** |
| SAP Business Network (Ariba) `sap_business_network` | mondo | UBL | stesso indirizzo, credenziali di prova | su richiesta | [26/12/2026](https://help.sap.com/doc/200d160380a24c9d92b163a88e320d12/2605/en-US/TestAccounts_1.pdf) | **pronto** |
| SmartBill `smartbill` | RO | UBL | indirizzo dato dal fornitore | su richiesta | [26/12/2026](https://api.smartbill.ro/) | **pronto** |
| Visma AutoInvoice `visma` | NO, SE, FI, DK, NL | UBL | indirizzo pubblico | [su richiesta](https://testing.maventa.com/registrations?lang=en) | [26/12/2026](https://documentation.maventa.com/integration-guide/getting-started/) | **pronto** |

### Suite di conformità multi-paese

| Fornitore | Paesi | Formato | Ambiente di prova | Si ottiene | Fonte | Da qui |
|---|---|---|---|---|---|---|
| Avalara E-Invoicing `avalara` | mondo | UBL | indirizzo pubblico | [su richiesta](https://developer.avalara.com/products/e-invoicing/integration-guides/elr/tlh8792062576116/) | [26/12/2026](https://developer.avalara.com/products/e-invoicing/integration-guides/elr/authenticating-in-avalara-elr/) | **pronto** |
| Comarch e-Invoicing (Comarch EDI) `comarch` | PL, DE, Europa | UBL | non documentato | — | [26/12/2026](https://www.comarch.com/trade-and-services/data-management/e-invoicing/e-invoicing-in-poland-ksef/) | non ancora: il collegamento documentato è un web service SOAP che prende Ecod-XML, l'XML di Comarch, e la specifica del formato la dà il suo consulente EDI |
| Coupa `coupa` | mondo | UBL | indirizzo dato dal fornitore | su richiesta | [26/12/2026](https://docs.coupa.com/en/supplier-documentation/coupa-for-suppliers/the-coupa-supplier-portal-or-csp/features-and-processes-in-the-coupa-supplier-portal/invoices/cxml-invoices) | **pronto** |
| Docaposte (Maileva) `docaposte` | FR | UBL | indirizzo pubblico | su richiesta | [26/12/2026](https://www.maileva.com/catalogue-api/) | **pronto** |
| EDICOM `edicom` | mondo | UBL | indirizzo dato dal fornitore | su richiesta | [26/12/2026](https://edicomgroup.com/ipaas-integration-platform) | da completare con il contratto e l'indirizzo |
| Esker `esker` | FR, Europa | UBL | stesso indirizzo, credenziali di prova | su richiesta | [26/12/2026](https://doc.esker.com/eskerondemand/cv_ly/en/manager/Content/Processes/AR/FrenchB2B/ConfiguringFrenchEInvoicing.html) | **pronto** |
| Fonoa `fonoa` | mondo | UBL | indirizzo pubblico | su richiesta | [26/12/2026](https://docs.fonoa.com/reference/environments) | non ancora: la fattura si manda campo per campo (POST /v1/transactions), e che cosa scrivere cambia col paese: nome, tipo e codici dell'imposta, numerazione, campi ammessi. Lo dicono le guide per paese, che Fonoa mostra solo ai clienti nella sua bacheca |
| Generix Invoice Services `generix` | FR, Europa | UBL | non documentato | — | [26/12/2026](https://www.generixgroup.com/fr/blog/standardisation-de-lapi-pdp-un-levier-essentiel-pour-la-conformite-fiscale) | da completare con il contratto e l'indirizzo |
| Saphety Invoice Network (Sovos) `saphety` | PT | UBL | indirizzo pubblico | registrazione | [26/12/2026](https://dcn-solution.saphety.com/Dcn.Sandbox.Client/assets/api-docs/markdowns/api-configurations.html) | **pronto** |
| SEEBURGER E-Invoicing Hub `seeburger` | DE, Europa | UBL | non documentato | — | [26/12/2026](https://help.cloud.seeburger.com/en/apps/8/sections/D20210624T142456) | da completare con il contratto e l'indirizzo |
| SERES `seres` | ES, FR | UBL | indirizzo dato dal fornitore | su richiesta | [26/12/2026](https://www.docaposte.com/blog/article/docaposte-au-service-de-vos-projets-de-facturation-electronique) | da completare con il contratto e l'indirizzo |
| SNI `sni` | mondo | UBL | non documentato | — | [26/12/2026](https://snitechnology.net/) | da completare con il contratto e l'indirizzo |
| Sovos `sovos` | mondo | UBL | indirizzo pubblico | [su richiesta](https://account-test.sovos.com/registration) | [26/12/2026](https://docs.sovos.com/en/e-invoicing/indirect-tax-api/connect-to-sovos) | **pronto** |
| Tungsten e-Invoice Network (Tungsten Automation) `tungsten` | mondo | UBL | indirizzo dato dal fornitore | su richiesta | [26/12/2026](https://docshield.tungstenautomation.com/eInvoiceNetwork/en_US/print/TungsteneInvoiceNetworkSupplierConnectImplementationGuide_EN.pdf) | da completare con il contratto e l'indirizzo |
| Vertex e-Invoicing `vertex` | mondo | UBL | indirizzo pubblico | su richiesta | [26/12/2026](https://connect.ecosio.com/reference/vertex-messaging-api) | da completare con il contratto |
| Voxel (Amadeus) `voxel` | ES, FR | UBL | non documentato | — | [26/12/2026](https://www.voxelgroup.net/about-voxel/) | da completare con il contratto e l'indirizzo |

## Che cosa si fa da qui

Sono le `transport.operations` di ogni fornitore: ciò che il pacchetto sa fare con lui. Ciò che il fornitore offre è in `preset.supports`. Come si usano è in [RECEIVING.md](RECEIVING.md) e in [TRANSPORT.md](TRANSPORT.md).

| Fornitore | Manda | Stato | Notifiche | Ritrova un invio | Riceve | Segna come presa | Prove | Risponde |
|---|---|---|---|---|---|---|---|---|
| **Quanti** | 74 | 58 | 23 | 37 | 36 | 17 | 26 | 22 |
| Abacus `abacus` | sì | — | — | — | — | — | — | — |
| Agenzia delle Entrate — Fatture e Corrispettivi `agenzia_entrate` | scrive il file | — | — | — | — | — | — | — |
| Aruba Fatturazione Elettronica `aruba` | sì | sì | sì | sì | sì | — | sì | sì |
| AssoInvoice (AssoSoftware) `assoinvoice` | scrive il file | — | — | — | — | — | — | — |
| Avalara E-Invoicing `avalara` | sì | sì | sì | sì | sì | — | sì | — |
| B2Brouter `b2brouter` | sì | sì | sì | sì | sì | sì | sì | sì |
| Banqup (ex Unifiedpost) `unifiedpost` | sì | sì | — | sì | sì | — | — | sì |
| Basware `basware` | sì | sì | sì | sì | sì | sì | sì | sì |
| bexio `bexio` | sì | sì | — | sì | — | — | — | — |
| Billit `billit` | sì | — | — | sì | sì | sì | — | sì |
| Cegid eConnect `cegid` | sì | sì | — | — | — | — | — | — |
| Chorus Pro `chorus_pro` | sì | sì | — | sì | sì | — | — | sì |
| Conextrade (Swisscom) `swisscom_conextrade` | sì | sì | — | — | — | — | — | — |
| Coupa `coupa` | sì | — | — | — | — | — | — | — |
| Credemtel `credemtel` | sì | sì | — | — | — | — | — | — |
| Danea Easyfatt `danea` | scrive il file | — | — | — | — | — | — | — |
| DATEV `datev` | sì | sì | — | sì | sì | sì | sì | — |
| Docaposte (Maileva) `docaposte` | sì | sì | — | sì | sì | — | sì | sì |
| e-Factura (ANAF) `efactura_anaf` | sì | sì | — | sì | sì | — | sì | sì |
| e-Rechnung.gv.at `erechnung_at` | sì | — | sì | — | — | — | — | — |
| ecosio (Vertex) `ecosio` | sì | sì | — | — | sì | sì | sì | — |
| EDICOM `edicom` | sì | sì | — | — | — | — | — | — |
| Esker `esker` | sì | sì | — | sì | sì | — | sì | sì |
| Exact Online `exact` | sì | sì | — | sì | — | — | — | — |
| FACe `face` | sì | — | — | — | — | — | — | — |
| FACe (servizio web per integratori) `face_webservice` | sì | sì | — | — | — | — | — | — |
| Fattura Elettronica API `fattura_elettronica_api` | sì | sì | sì | — | sì | — | sì | — |
| Fattura per tutti `fattura_per_tutti` | sì | sì | — | sì | sì | — | sì | — |
| FatturaElettronica APP `fatturaelettronica_app` | sì | sì | — | — | — | — | — | — |
| Fatture in Cloud (TeamSystem) `fattureincloud` | sì | sì | — | sì | sì | — | — | — |
| Finago Apix `apix` | sì | — | — | — | sì | sì | — | — |
| Fiscozen `fiscozen` | sì | sì | — | — | — | — | — | — |
| Galaxy Gateway (Tickstar) `galaxygw` | sì | sì | sì | sì | sì | sì | sì | — |
| Generix Invoice Services `generix` | sì | sì | — | — | — | — | — | — |
| Genya Fattura Smart (Wolters Kluwer) `wolters_kluwer` | sì | sì | — | — | — | — | — | — |
| InExchange `inexchange` | sì | sì | — | sì | sì | sì | — | — |
| InfoCert Legalinvoice HUB `infocert` | sì | sì | sì | — | sì | — | sì | sì |
| Invoicetronic `invoicetronic` | sì | sì | sì | sì | sì | sì | sì | — |
| Iopole `iopole` | sì | sì | sì | sì | sì | sì | sì | sì |
| ISDS (datové schránky) `isds` | sì | sì | — | sì | — | — | sì | — |
| KSeF (Krajowy System e-Faktur) `ksef` | sì | sì | — | sì | sì | — | sì | — |
| Libero SiFattura `libero_sifattura` | sì | sì | — | — | — | — | — | — |
| Logiq `logiq` | sì | sì | — | — | — | — | — | — |
| Maventa (InExchange) `maventa` | sì | sì | sì | sì | sì | — | sì | sì |
| Notartel `notartel` | sì | sì | — | — | — | — | — | — |
| OpenAPI.it Fatturazione `openapi_it` | sì | sì | sì | — | sì | — | sì | — |
| OpusCapita (GEP) `opuscapita` | sì | — | — | — | — | — | — | — |
| Pagero (Thomson Reuters) `pagero` | sì | sì | — | sì | sì | sì | sì | sì |
| Passepartout `passepartout` | sì | sì | — | — | — | — | — | — |
| Pennylane `pennylane` | sì | sì | sì | sì | sì | — | — | sì |
| Qvalia `qvalia` | sì | sì | sì | sì | sì | sì | — | sì |
| Register.it Fatturazione `register_it` | scrive il file | — | — | — | — | — | — | — |
| SABIS `sabis` | sì | sì | — | sì | sì | — | — | sì |
| Sage E-Invoicing `sage` | sì | sì | sì | sì | sì | — | — | sì |
| SAP Business Network (Ariba) `sap_business_network` | sì | — | sì | sì | — | — | — | — |
| Saphety Invoice Network (Sovos) `saphety` | sì | sì | — | — | sì | sì | sì | sì |
| SdI via PEC `sdipec` | scrive il file | — | — | — | — | — | — | — |
| SdI via PEC (automatica) `sdi_pec` | sì | sì | sì | sì | sì | — | — | — |
| SdI via SdICoop (canale accreditato) `sdicoop` | sì | — | sì | sì | — | — | — | — |
| SEEBURGER E-Invoicing Hub `seeburger` | sì | sì | — | — | — | — | — | — |
| SERES `seres` | sì | sì | — | — | — | — | — | — |
| SmartBill `smartbill` | sì | — | — | sì | — | — | — | — |
| SNI `sni` | sì | sì | — | — | — | — | — | — |
| Sovos `sovos` | sì | sì | sì | sì | sì | sì | sì | sì |
| Storecove `storecove` | sì | — | sì | sì | sì | sì | sì | sì |
| TeamSystem Digital Invoice (ex Agyo) `agyo` | sì | sì | — | — | — | — | — | — |
| Tickstar (Xero) `tickstar` | sì | sì | sì | sì | sì | sì | sì | — |
| Tradeshift `tradeshift` | sì | sì | — | sì | sì | sì | sì | sì |
| Tungsten e-Invoice Network (Tungsten Automation) `tungsten` | sì | sì | — | — | — | — | — | — |
| VERI*FACTU (AEAT) `verifactu` | sì | sì | — | sì | — | — | — | — |
| Vertex e-Invoicing `vertex` | sì | sì | sì | — | — | — | — | — |
| Visma AutoInvoice `visma` | sì | sì | sì | sì | sì | — | sì | sì |
| Voxel (Amadeus) `voxel` | sì | sì | — | — | — | — | — | — |
| Zucchetti Digital Hub `zucchetti` | sì | sì | — | — | — | — | — | — |

## Esiti, limiti e riprese

Solo i fornitori di cui si è letta la documentazione. Una casella vuota vuol dire che non lo dice.

| Fornitore | Esiti | Firma delle notifiche | Limiti | Chiave di idempotenza | Ricerca di un documento inviato |
|---|---|---|---|---|---|
| `agenzia_entrate` | nessuna | — | — | — | — |
| `aruba` | webhook, o si chiede lo stato | shared-secret, `Authorization` | 1 richiesta ogni minuto (accesso, per IP); 30 richieste ogni minuto (invio senza tier, per IP); 12 richieste ogni minuto (ogni ricerca, per IP); 60 richieste ogni ora (per account col tier 0); 10000 richieste ogni anno (per account col tier 0) | — | — |
| `assoinvoice` | nessuna | — | — | — | — |
| `avalara` | webhook, o si chiede lo stato | — | — | sì | sì |
| `b2brouter` | webhook, o si chiede lo stato | hmac-sha256, `X-B2Brouter-Signature` | 1000 richieste ogni minuto (produzione); 600 richieste ogni minuto (prova) | — | sì |
| `unifiedpost` | si chiede lo stato | — | 100000 richieste ogni ora (produzione); 500000 richieste ogni 12 ore (produzione); 10000 richieste ogni ora (prova); 50000 richieste ogni 12 ore (prova) | sì | — |
| `basware` | si chiede lo stato | — | — | sì | — |
| `bexio` | si chiede lo stato | — | — | — | — |
| `billit` | nella risposta all'invio | hmac-sha256, `Billit-Signature` | — | sì | — |
| `cegid` | — | — | 500 richieste ogni minuto (per cliente (Customer ID)); 20 richieste ogni minuto (per identità, solo le chiamate che non nominano il cliente) | — | — |
| `chorus_pro` | si chiede lo stato | — | — | — | — |
| `coupa` | nella risposta all'invio | — | — | — | — |
| `danea` | nessuna | — | — | — | — |
| `datev` | si chiede lo stato | — | — | — | — |
| `digipoort` | si chiede lo stato | — | — | — | — |
| `docaposte` | si chiede lo stato | — | — | — | — |
| `efactura_anaf` | si chiede lo stato | — | 1000 richieste ogni minuto (tutte le chiamate); 100 richieste ogni giorno (solo lo stato, per messaggio); 1500 richieste ogni giorno (solo l'elenco semplice, per CIF); 100000 richieste ogni giorno (solo l'elenco a pagine, per CIF); 10 richieste ogni giorno (solo lo scarico, per messaggio); 1000 richieste ogni giorno (solo le risposte ai fornitori (RASP), per CIF) | — | — |
| `erechnung_at` | webhook | — | — | — | — |
| `ebill_ch` | si chiede lo stato | — | — | — | — |
| `ecosio` | si chiede lo stato | — | — | — | — |
| `esker` | si chiede lo stato | — | 2000 richieste ogni minuto (per utente) | — | — |
| `exact` | si chiede lo stato | — | — | — | — |
| `face_webservice` | si chiede lo stato | — | — | — | — |
| `fattura_elettronica_api` | webhook, o si chiede lo stato | shared-secret, `Authorization` | — | — | — |
| `fattura_per_tutti` | si chiede lo stato | — | 100 richieste ogni minuto | — | — |
| `fattura24` | — | — | 30 richieste ogni minuto; 200 richieste ogni ora; 500 richieste ogni giorno | — | — |
| `fattureincloud` | webhook, o si chiede lo stato | jwt-es256, `Authorization` | 300 richieste ogni 5 minuti (per azienda); 1000 richieste ogni ora (per azienda e applicazione pubblica); 40000 richieste ogni mese (per azienda e applicazione pubblica) | — | — |
| `apix` | nella risposta all'invio | — | — | — | — |
| `fonoa` | webhook, o si chiede lo stato | — | — | — | sì |
| `galaxygw` | webhook, o si chiede lo stato | — | — | sì | — |
| `inexchange` | si chiede lo stato | — | — | — | — |
| `infocert` | webhook, o si chiede lo stato | — | — | — | — |
| `invoicetronic` | webhook, o si chiede lo stato | hmac-sha256, `Invoicetronic-Signature` | 100 richieste ogni secondo (per utente); 2000 richieste ogni minuto (per utente); 100000 richieste ogni giorno (per utente); 180 richieste ogni minuto (letture di send, update, receive e log, per utente) | sì | sì |
| `iopole` | webhook, o si chiede lo stato | — | 3600 richieste ogni minuto (per IP) | — | — |
| `isds` | si chiede lo stato | — | — | — | — |
| `ksef` | si chiede lo stato | — | 30 richieste ogni minuto (apertura di una sessione, per contesto e indirizzo IP); 120 richieste ogni ora (apertura di una sessione, per contesto e indirizzo IP); 30 richieste ogni minuto (invio di una fattura, per contesto e indirizzo IP); 180 richieste ogni ora (invio di una fattura, per contesto e indirizzo IP); 16 richieste ogni minuto (elenco delle fatture ricevute, per contesto e indirizzo IP); 20 richieste ogni ora (elenco delle fatture ricevute, per contesto e indirizzo IP); 16 richieste ogni minuto (scarico di una fattura, per contesto e indirizzo IP); 64 richieste ogni ora (scarico di una fattura, per contesto e indirizzo IP); 16 richieste ogni minuto (ordine di un pacchetto di fatture, per contesto e indirizzo IP); 20 richieste ogni ora (ordine di un pacchetto di fatture, per contesto e indirizzo IP); 60 richieste ogni minuto (stato di un pacchetto, per contesto e indirizzo IP); 600 richieste ogni ora (stato di un pacchetto, per contesto e indirizzo IP) | — | — |
| `maventa` | webhook, o si chiede lo stato | — | — | sì | sì |
| `openapi_it` | webhook, o si chiede lo stato | — | — | — | — |
| `opuscapita` | si chiede lo stato | — | 60 richieste ogni minuto (file inviati; indicativo) | — | — |
| `pagero` | si chiede lo stato | — | — | — | — |
| `pennylane` | webhook, o si chiede lo stato | hmac-sha256, `X-Pennylane-Signature` | 25 richieste ogni 5 secondi (per token) | — | sì |
| `qvalia` | webhook, o si chiede lo stato | hmac-sha256, `X-Qvalia-Signature` | — | sì | — |
| `register_it` | nessuna | — | — | — | — |
| `sabis` | si chiede lo stato | — | 1 richiesta ogni 10 minuti (solo l'elenco delle fatture, per integrazione); 1 richiesta ogni 5 minuti (solo l'elenco degli stati, per integrazione) | — | — |
| `sage` | si chiede lo stato | — | — | sì | — |
| `sap_business_network` | webhook | — | — | — | — |
| `sdipec` | messaggi nella casella | — | — | — | — |
| `sdi_pec` | messaggi nella casella | — | — | — | — |
| `sdicoop` | webhook | — | — | — | — |
| `smartbill` | nessuna | — | 30 richieste ogni 10 secondi (per token, poi un blocco di dieci minuti; un invio ne fa quattro, uno storno cinque) | — | — |
| `sovos` | webhook, o si chiede lo stato | — | 50 richieste ogni ora (in prova, per sviluppatore, accesso); 1000 richieste ogni ora (in prova, per sviluppatore, documenti); 600 richieste ogni ora (in prova, per sviluppatore, notifiche) | sì | — |
| `storecove` | webhook | — | — | sì | — |
| `tickstar` | webhook, o si chiede lo stato | — | — | sì | — |
| `tradeshift` | si chiede lo stato | — | — | — | — |
| `verifactu` | nella risposta all'invio | — | — | — | — |
| `vertex` | webhook, o si chiede lo stato | — | — | — | — |
| `visma` | webhook, o si chiede lo stato | — | — | sì | sì |

<!-- fine delle tabelle scritte da scripts/providers_table.py -->

## Le categorie

| Categoria | Che cosa cambia per chi integra |
|---|---|
| `sdi_intermediary` | riceve una **FatturaPA** già pronta e la porta a SdI |
| `national_portal` | è il canale di uno Stato, spesso obbligatorio. Può volere un formato suo (KSeF, FACe) |
| `access_point` | riceve un UBL o un CII già pronto e lo consegna sulla rete Peppol |
| `accounting_platform` | tiene tutta la vita della fattura: l'invio è una delle sue funzioni |
| `compliance_suite` | copre molti paesi, anche fuori dall'Unione Europea, dove il documento passa da un'autorità prima di valere |

Il formato di un preset non si cambia a piacere. SdI vuole FatturaPA, Peppol vuole UBL o CII,
KSeF vuole FA(3) ([KSEF.md](KSEF.md)), FACe vuole Facturae ([SPAIN.md](SPAIN.md)), Chorus Pro prende CII e UBL, e la sua
scheda usa CII. Mandare UBL ad Aruba o a Fiscozen è uno scarto.

```bash
einvoice providers --kinds
einvoice providers --kind national_portal
```

## Adattare un preset

I nomi dei campi cambiano fra fornitori e fra contratti. Ciò che si passa in `extra` vince sui
valori del preset, che restano per il resto:

```python
transport = transport_for_provider(
    "fiscozen", environment="sandbox",
    api_key="…", sandbox_base_url="https://…",
    extra={"content_field": "documentXml", "upload_path": "/v2/documents"},
)
```

Le più usate sono `upload_path`, `status_path`, `content_field`, `filename_field`, `auth_scheme` (`bearer`, `apikey`,
`basic`, `oauth2`), `auth_header` ed `extra_fields`. Tutte sono in [TRANSPORT.md](TRANSPORT.md).

### Che cosa alcuni chiedono in più

Ciò che un fornitore vuole e una fattura non dice si passa in `extra`. Le altre opzioni sono nella documentazione di ogni
classe (`help(type(transport))`).

| Fornitore | In `extra` | Che cos'è |
|---|---|---|
| `apix` | `software`, `software_version` | **obbligatori**: nome e versione dell'interfaccia, concordati con Apix da chi scrive il programma |
| `inexchange` | `document_format` | **obbligatorio**: il nome del formato concordato con InExchange |
| `tradeshift` | `document_types` | **obbligatorio**: il profilo a cui si attiene ogni tipo di documento, secondo chi riceve |
| `sap_business_network`, `coupa` | `customer_id` | **obbligatorio**: l'identità del cliente nella rete, o un dizionario dalla partita IVA di ognuno |
| `face_webservice` | `p12` o `p12_path` | **obbligatorio**: il certificato iscritto al portale degli integratori |
| `face_webservice` | `signer_role` | per firmare qui una Facturae: `emisor` le proprie, `tercero` quelle di altri |
| `sdi_pec` | `smtp_host`, `imap_host` | **obbligatori**: i server del gestore PEC |
| `sdicoop` | `client_cert`, `client_key` | il certificato dell'accreditamento |
| `iopole`, `opuscapita` | `auth_url` | in produzione: l'indirizzo dell'accesso, che non è pubblicato |
| `datev` | `view_pdf`, `app_name` | la copia leggibile, che una UBL o una CII vuole accanto; il nome del programma |
| `sovos` | `country`, `erp_system_id`, `inbound_erp_system_id` | il paese, se `company_id` non comincia con lui; i nomi del gestionale configurati presso Sovos |
| `avalara` | `output_data_format` | il formato per chi riceve: in Francia ci vuole |
| `pagero` | `region` | `europe2` per la Francia |
| `efactura_anaf` | `b2c`, `extern`, `autofactura`, `executare` | i casi che la fattura non basta a riconoscere |
| `isds` | `boxes`, `paid_messages` | la casella di chi riceve; il consenso ai messaggi a pagamento fra privati |
| `erechnung_at` | `email`, `callback_url` | dove arriva l'esito dei controlli |
| `exact` | `accept_number`, `send_via` | se tenere il numero che dà Exact; come consegnare |
| `fattureincloud` | `vat_ids`, `received_sections` | l'aliquota, quando l'account ne ha più d'una uguale; quali fatture ricevute leggere |
| `galaxygw`, `tickstar` | `mls_type` | quali conferme chiedere a chi riceve |
| `sage` | `access_point_id` | il punto d'accesso, se l'azienda ne ha più d'uno |
| `basware` | `attempt` | per rimandare di proposito un documento che la rete non ha consegnato |

La chiave di idempotenza vale 24 ore su Qvalia e su Sovos, 14 giorni su Galaxy Gateway e Tickstar: dopo, lo stesso file è un
documento nuovo.

### I campi di una scheda

`preset_for("aruba")` li dà tutti; `einvoice providers aruba` li scrive in JSON.

| Campo | Che cosa dice |
|---|---|
| `transport`, `renderer`, `credentials` | con quale trasporto, in quale formato, con quali credenziali |
| `supports`, `operations` | ciò che il fornitore offre; ciò che questo pacchetto sa fare con lui |
| `endpoints_verified` | il contratto è pubblico e il trasporto lo segue. `missing_adapter` dice che cosa manca, se manca |
| `incompatible_national_format` | il canale accetta solo un formato che il pacchetto non scrive: il trasporto si ferma, e la guida lo dice in cima |
| `setup_flags` | `contract` (credenziali a contratto), `oauth2` (si registra un'applicazione), `certificate` (serve un certificato qualificato) |
| `base_url`, `needs_base_url`, `has_host` | l'indirizzo, se si conosce; se va chiesto; se il canale ne ha uno |
| `sandbox_status` | `public`, `credentials`, `private`, `none`, `unknown`: le righe della tabella «Ambiente di prova» |
| `sandbox_url`, `sandbox_auth_url` | gli indirizzi di prova, solo dove il fornitore li pubblica |
| `sandbox_access`, `sandbox_signup_url` | come si ottiene l'accesso di prova, e dove |
| `sandbox_source`, `sandbox_verified_on`, `sandbox_notes` | la pagina letta, il giorno, e che cosa la prova non fa |
| `sandbox_switches_host` | se il solo `sandbox=True` cambia indirizzo. Dove è falso l'invio resta vero ([ENVIRONMENTS.md](ENVIRONMENTS.md)) |
| `manual_delivery`, `delivery_target`, `is_manual` | come e dove si consegna a mano, dove non c'è un'API |
| `rate_limits`, `idempotency`, `webhook_signature`, `document_lookup` | la tabella [«Esiti, limiti e riprese»](#esiti-limiti-e-riprese) |
| `docs_url`, `docs_verified_on`, `notes` | la documentazione, il giorno in cui è stata letta, le note (in italiano) |

## Per ricevere

Molti obblighi riguardano la ricezione, non solo l'emissione: in Germania dal 2025 e in Francia dal 2026 ogni impresa deve
poter ricevere una fattura elettronica, e lo stesso vale in Italia e in Belgio. Si sceglie un fornitore che
dichiara `receive` in `preset.supports`: vuol dire che il fornitore lo offre. Che cosa ne sa fare questo
pacchetto lo dice `transport.operations`: con `receive` ci sono `received`, `list_received`,
`fetch_received` e, per la notifica che annuncia una fattura, `parse_received`. Il file che arriva si legge con
[`parse_invoice`](PARSING.md), che riconosce il formato e ricalcola i totali invece di crederli.

Da dove ripartire, le prove da conservare e le risposte a chi ha mandato la fattura sono in [RECEIVING.md](RECEIVING.md); che
cosa farne dopo in [PASSIVE_CYCLE.md](PASSIVE_CYCLE.md).

## Canali senza un'API

Tre canali usati in Italia non hanno niente da chiamare. Il pacchetto prepara la FatturaPA con
il nome che SdI si aspetta e la guida dice come consegnarla:

| Chiave | Consegna |
|---|---|
| `agenzia_entrate` | si carica sul portale Fatture e Corrispettivi, dove si entra a mano con SPID, CIE o CNS. L'accesso dei programmi è un'altra cosa: SdICoop, con l'accreditamento |
| `sdipec` | si allega a una PEC per `sdi01@pec.fatturapa.it`, poi all'indirizzo da cui SdI risponde |
| `assoinvoice` | si apre in AssoInvoice, un programma da installare, e si invia da lì |

```python
from einvoice.transport.providers import preset_for

preset = preset_for("sdipec")
preset.is_manual                     # True
preset.transport                     # 'file'
preset.credentials                   # (): non c'è niente da chiedere
preset.delivery_target               # 'sdi01@pec.fatturapa.it'
```

Questi preset non chiedono credenziali né un indirizzo, e non sanno dire com'è andata: «inviata» è uno stato
che può segnare solo una persona. La PEC ha anche una strada automatica, il preset `sdi_pec`: spedisce dalla casella del
cliente e ne legge le ricevute ([SDI.md](SDI.md)). Chiede l'indirizzo e la password della casella e i server SMTP e IMAP del
gestore.

## La guida per chi configura

Ogni scheda genera le istruzioni per collegare il fornitore, in 31 lingue: passi, campi da
compilare, avvertenze. I testi e il modo di mostrarle sono in [SETUP.md](SETUP.md).

```python
from einvoice import setup_guide

guide = setup_guide("fattureincloud", "de")
```

## Aggiungere un fornitore

Se si accede con una chiave, si manda il documento con una richiesta sola e si chiede lo stato
con un'altra, basta una scheda, senza codice. Per provarla senza toccare il pacchetto:

```python
from einvoice.transport.providers import ProviderPreset

preset = ProviderPreset(
    key="nuovo", name="Nuovo intermediario", countries=("IT",), transport="hub",
    kind="sdi_intermediary", renderer="fatturapa",
    docs_url="https://…", extra={"upload_path": "/documents", "content_field": "fileContent"},
)
```

La guida per chi configura c'è già, in tutte le lingue: si compone dai campi della scheda.

Per proporla qui servono la pagina ufficiale di ogni fatto e la data di lettura; per dichiararla
pronta (`endpoints_verified=True`) anche la prova che ricostruisce le sue richieste. Le regole
sono in [CONTRIBUTING.md](../CONTRIBUTING.md). Un trasporto dedicato si scrive solo quando il
giro è davvero diverso: un accesso in più passi, un documento campo per campo, un certificato
per la connessione.

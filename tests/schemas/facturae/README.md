# Schemi e campioni ufficiali Facturae — solo per i test

Copie non modificate. Servono a `tests/test_facturae.py` (ogni file che il
renderer scrive passa lo schema) e a `tests/test_xades.py` (la firma passa gli
schemi di XMLDSig e XAdES, e il verificatore accetta una firma fatta da altri).

| File | Fonte | Scaricato |
|---|---|---|
| `Facturaev3_2_2.xsd` | facturae.gob.es, «Versión 3.2.x» — https://www.facturae.gob.es/content/dam/facturae/formato/versiones/Facturaev3_2_2.xml (pubblicato con estensione `.xml`) | 2026-12-08 |
| `Facturaev3_2_1.xsd` | stessa pagina, `…/Facturaev3_2_1.xml` (per leggere il campione FACe, che è 3.2.1) | 2026-12-08 |
| `xmldsig-core-schema.xsd` | W3C — https://www.w3.org/TR/xmldsig-core/xmldsig-core-schema.xsd (l'URL che lo schema Facturae importa) | 2026-12-08 |
| `XAdES-v1.3.2.xsd` | ETSI — https://uri.etsi.org/01903/v1.3.2/XAdES.xsd | 2026-12-08 |
| `face-factura-prueba-v1-2-0.xsig` | FACe, area download del CTT (PAe): https://administracionelectronica.gob.es/ctt/face/descargas, «factura-prueba-v1-2-0.xsig» — fattura 3.2.1 firmata XAdES-EPES con la politica Facturae da un certificato di prova FNMT | 2026-12-08 |
| `politica_firma_v3_1_sha1.txt`, `politica_firma_v3_1_sha2.txt` | facturae.gob.es, «Políticas de firma electrónica», versione 3.1: le impronte pubblicate del documento di politica | 2026-12-08 |

Gli schemi importano la firma da un URL remoto: i test riscrivono l'import
verso la copia locale **in memoria**, così i file restano identici agli
originali e i test non vanno in rete.

Nota sulla politica: il PDF della politica v3.1 oggi servito da facturae.gob.es
ha un'impronta diversa da quella pubblicata accanto (`Ohixl6upD6av8N7pEvDABhEL6hM=`
in SHA-1), perché è stato risalvato. La firma usa l'impronta pubblicata, che è
anche quella del campione FACe.

"""XAdES-EPES with the Facturae policy: the signature is valid, says what the
policy asks, and breaks when anything it covers changes.

Two judges that do not share this module's code: FACe's own signed sample
invoice (signed by FACe's tooling with an FNMT test certificate), which the
verifier must accept, and the official schemas (Facturae 3.2.2 for the
``ds:Signature`` element, ETSI XAdES 1.3.2 for the qualifying properties),
which the signature written here must pass. During development the signatures
were also checked with ``signxml``, an independent XMLDSig implementation
(see docs/SPAIN.md); it is not a dependency of the tests.
"""
from __future__ import annotations

import base64
import datetime as dt
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID
from lxml import etree

from einvoice.formats.facturae_read import parse_facturae_xml
from einvoice.xades import (
    FACTURAE_POLICY_ID,
    FACTURAE_POLICY_SHA1,
    XADES_NS,
    sign_facturae,
    signed_filename,
    verify_xades,
)
from test_facturae import MATRIX, SCHEMA, SCHEMAS, build_facturae_xml

DS = "{http://www.w3.org/2000/09/xmldsig#}"
XA = f"{{{XADES_NS}}}"


def _p12(common_name: str = "Prueba Firma", passphrase: bytes = b"pw") -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COUNTRY_NAME, "ES"),
                      x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = dt.datetime.now(dt.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
            .sign(key, hashes.SHA256()))
    return pkcs12.serialize_key_and_certificates(
        b"t", key, cert, None, serialization.BestAvailableEncryption(passphrase))


P12 = _p12()
WHEN = dt.datetime(2026, 12, 8, 10, 30, tzinfo=dt.timezone(dt.timedelta(hours=1)))


def _signed() -> bytes:
    invoice, details = MATRIX["face"]()
    return sign_facturae(build_facturae_xml(invoice, details), P12, "pw", signing_time=WHEN)


SIGNED = _signed()


def test_the_signature_verifies_and_declares_the_facturae_policy():
    result = verify_xades(SIGNED)
    assert result.valid, result.problems
    assert result.facturae_policy
    assert result.role == "emisor"
    assert result.signing_time == WHEN
    assert result.policy_id == FACTURAE_POLICY_ID
    assert "CN=Prueba Firma" in (result.signer or "")


def test_the_official_face_sample_signature_is_accepted():
    """Signed by FACe's tooling, not by this module: if the canonicalisation,
    the enveloped transform or the digests were wrong here, this would fail."""
    result = verify_xades((SCHEMAS / "face-factura-prueba-v1-2-0.xsig").read_bytes())
    assert result.valid, result.problems
    assert result.facturae_policy
    assert result.role == "emisor"
    assert "EIDAS CERTIFICADO PRUEBAS" in (result.signer or "")


def test_the_policy_hash_is_the_published_one():
    """politica_firma_v3_1_sha1.txt from facturae.gob.es, vendored unchanged."""
    published = (SCHEMAS / "politica_firma_v3_1_sha1.txt").read_text(encoding="ascii").strip()
    assert published == FACTURAE_POLICY_SHA1


def test_the_signed_file_still_passes_the_facturae_schema():
    doc = etree.fromstring(SIGNED)
    assert SCHEMA.validate(doc), [e.message for e in SCHEMA.error_log]
    assert doc[-1].tag == f"{DS}Signature"       # enveloped: the last child


def test_the_qualifying_properties_pass_the_etsi_schema():
    source = (SCHEMAS / "XAdES-v1.3.2.xsd").read_text(encoding="utf-8").replace(
        "http://www.w3.org/TR/2002/REC-xmldsig-core-20020212/xmldsig-core-schema.xsd",
        (SCHEMAS / "xmldsig-core-schema.xsd").as_uri())
    parser = etree.XMLParser(load_dtd=False, no_network=True, resolve_entities=False)
    xades = etree.XMLSchema(etree.fromstring(source.encode(), parser,
                                             base_url=SCHEMAS.as_uri() + "/"))
    qp = etree.fromstring(SIGNED).find(f".//{XA}QualifyingProperties")
    assert xades.validate(etree.ElementTree(etree.fromstring(etree.tostring(qp)))), \
        [e.message for e in xades.error_log]


def test_the_three_references_the_policy_asks_for_are_signed():
    signed_info = etree.fromstring(SIGNED).find(f"{DS}Signature/{DS}SignedInfo")
    refs = signed_info.findall(f"{DS}Reference")
    assert refs[0].get("URI") == ""
    assert refs[0].find(f"{DS}Transforms/{DS}Transform").get("Algorithm").endswith("enveloped-signature")
    assert refs[1].get("Type") == "http://uri.etsi.org/01903#SignedProperties"
    assert refs[2].get("URI", "").endswith("-KeyInfo")


def test_a_changed_amount_breaks_the_signature():
    tampered = SIGNED.replace(b"<InvoiceTotal>156.86</InvoiceTotal>",
                              b"<InvoiceTotal>156.87</InvoiceTotal>", 1)
    assert tampered != SIGNED
    result = verify_xades(tampered)
    assert not result.valid
    assert any("documento" in p for p in result.problems)


def test_a_changed_signing_time_breaks_the_signature():
    root = etree.fromstring(SIGNED)
    root.find(f".//{XA}SigningTime").text = "2020-01-01T00:00:00+01:00"
    assert not verify_xades(etree.tostring(root)).valid


def test_a_swapped_certificate_is_caught():
    other = pkcs12.load_key_and_certificates(_p12("Otro"), b"pw")[1]
    root = etree.fromstring(SIGNED)
    root.find(f".//{DS}X509Certificate").text = base64.b64encode(
        other.public_bytes(serialization.Encoding.DER)).decode()
    result = verify_xades(etree.tostring(root))
    assert not result.valid


def test_a_signature_placed_before_the_closing_whitespace_still_verifies():
    """Some signers insert the signature *before* the document's last line
    break, so the text that followed the invoices follows the signature. The
    enveloped transform removes the element, not that text: the signed content
    is the same, and the signature must still verify."""
    root = etree.fromstring(SIGNED)
    signature = root[-1]
    invoices = signature.getprevious()
    signature.tail, invoices.tail = invoices.tail, ""
    moved = etree.tostring(root)
    assert moved != SIGNED
    result = verify_xades(moved)
    assert result.valid, result.problems


def test_a_malformed_signature_is_invalid_not_an_exception():
    root = etree.fromstring(SIGNED)
    method = root.find(f".//{DS}SignedInfo/{DS}Reference/{DS}DigestMethod")
    method.getparent().remove(method)
    result = verify_xades(etree.tostring(root))
    assert not result.valid and result.problems[0].startswith("firma malformata")


def test_an_unsigned_file_is_not_valid():
    invoice, details = MATRIX["minimal"]()
    result = verify_xades(build_facturae_xml(invoice, details))
    assert not result.valid and result.problems == ["nessuna firma ds:Signature"]


def test_the_reader_ignores_the_signature():
    assert parse_facturae_xml(SIGNED).number == "157"


@pytest.mark.parametrize("kwargs,message", [
    ({"passphrase": "sbagliata"}, "passphrase"),
    ({"role": "cassiere"}, "ruolo"),
])
def test_bad_credentials_and_roles_are_refused(kwargs, message):
    invoice, details = MATRIX["minimal"]()
    xml = build_facturae_xml(invoice, details)
    passphrase = kwargs.pop("passphrase", "pw")
    with pytest.raises(ValueError, match=message):
        sign_facturae(xml, P12, passphrase, **kwargs)


def test_a_file_is_not_signed_twice():
    with pytest.raises(ValueError, match="già firmato"):
        sign_facturae(SIGNED, P12, "pw")


def test_the_signed_file_takes_the_xsig_extension():
    assert signed_filename("ES_B12345674_157-facturae.xml") == "ES_B12345674_157-facturae.xsig"


def test_a_p12_path_works_like_its_bytes(tmp_path: Path):
    path = tmp_path / "cert.p12"
    path.write_bytes(P12)
    invoice, details = MATRIX["minimal"]()
    assert verify_xades(sign_facturae(build_facturae_xml(invoice, details), path, "pw")).valid

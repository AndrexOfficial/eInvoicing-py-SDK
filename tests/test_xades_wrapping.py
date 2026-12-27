"""Una firma vale per ciò che copre, non per ciò che le sta accanto.

La verifica cercava le ``SignedProperties`` per ``Id``: bastava spostarne la copia
firmata in un ``ds:Object`` che nessun riferimento copre, e metterne un'altra al
suo posto, per avere «firma valida» con un ruolo e una data scelti da chi
attacca (signature wrapping). Lo stesso per una firma che non copre la fattura.
"""
from __future__ import annotations

import base64
import copy
import time
import uuid

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import pkcs12
from lxml import etree

from einvoice.xades import sign_facturae, verify_xades
from test_facturae import MATRIX, SCHEMAS, build_facturae_xml
from test_xades import DS, P12, SIGNED, XA

KEY = pkcs12.load_key_and_certificates(P12, b"pw")[0]


def _signature(root):
    return root.find(f"{DS}Signature")


def _digest(data: bytes) -> str:
    digest = hashes.Hash(hashes.SHA256())
    digest.update(data)
    return base64.b64encode(digest.finalize()).decode()


def _resign(root) -> bytes:
    """Firma di nuovo ``SignedInfo``, come farebbe chi possiede il certificato."""
    signature = _signature(root)
    info = etree.tostring(signature.find(f"{DS}SignedInfo"), method="c14n")
    signature.find(f"{DS}SignatureValue").text = base64.b64encode(
        KEY.sign(info, padding.PKCS1v15(), hashes.SHA256())).decode()
    return etree.tostring(root)


def _forged(*, same_id: bool) -> bytes:
    """Le proprietà firmate spostate dove nessuno le legge, e altre al loro posto."""
    root = etree.fromstring(SIGNED)
    signature = _signature(root)
    signed = signature.find(f".//{XA}SignedProperties")
    hidden = etree.SubElement(signature, f"{DS}Object")
    fake = copy.deepcopy(signed)
    signed.getparent().replace(signed, fake)
    hidden.append(signed)
    fake.find(f".//{XA}ClaimedRole").text = "RUOLO FALSO"
    fake.find(f".//{XA}SigningTime").text = "2001-01-01T00:00:00+01:00"
    if not same_id:
        fake.set("Id", "altro")
    return etree.tostring(root)


@pytest.mark.parametrize("same_id", [True, False])
def test_properties_beside_the_signed_ones_are_not_believed(same_id):
    result = verify_xades(_forged(same_id=same_id))
    assert not result.valid
    assert any("SignedProperties" in p or "ripetuto" in p for p in result.problems)


def test_the_copy_in_front_of_the_signed_one_is_not_believed_either():
    """Lo stesso scambio con la copia firmata *prima*: la ricerca per ``Id``
    trovava quella, la lettura delle proprietà l'altra."""
    root = etree.fromstring(_forged(same_id=True))
    signature = _signature(root)
    signature.insert(0, signature[-1])
    result = verify_xades(etree.tostring(root))
    assert not result.valid


def test_a_signature_that_does_not_cover_the_invoice_is_not_valid():
    root = etree.fromstring(SIGNED)
    info = _signature(root).find(f"{DS}SignedInfo")
    info.remove(info.find(f"{DS}Reference[@URI='']"))
    result = verify_xades(_resign(root))
    assert not result.valid
    assert any("documento" in p for p in result.problems)


def test_the_invoice_may_be_referenced_by_its_id():
    """``URI="#factura"`` sull'elemento radice copre quanto ``URI=""``: chi firma
    XAdES fuori da Facturae lo scrive spesso così."""
    root = etree.fromstring(SIGNED)
    root.set("Id", "factura")
    bare = copy.deepcopy(root)
    bare.remove(_signature(bare))
    reference = _signature(root).find(f"{DS}SignedInfo/{DS}Reference[@URI='']")
    reference.set("URI", "#factura")
    reference.find(f"{DS}DigestValue").text = _digest(etree.tostring(bare, method="c14n"))
    # Il nuovo attributo sulla radice non cambia le altre due impronte.
    signed = _resign(root)
    assert verify_xades(signed).valid, verify_xades(signed).problems
    assert not verify_xades(signed.replace(b"<InvoiceTotal>156.86", b"<InvoiceTotal>156.87")).valid


def test_the_certificate_is_the_one_in_key_info():
    """Un certificato lasciato in un ``ds:Object`` non dice chi ha firmato."""
    root = etree.fromstring(SIGNED)
    signature = _signature(root)
    key_info = signature.find(f"{DS}KeyInfo")
    outside = etree.SubElement(signature, f"{DS}Object")
    outside.append(key_info.find(f"{DS}X509Data"))
    result = verify_xades(etree.tostring(root))
    assert not result.valid
    assert any("nessun certificato" in p for p in result.problems)


def test_an_id_with_a_quote_is_an_id(monkeypatch):
    """Usciva un ``SyntaxError`` dall'espressione di ricerca."""
    monkeypatch.setattr(uuid, "uuid4", lambda: "d'Oro")
    signed = sign_facturae(build_facturae_xml(*MATRIX["minimal"]()), P12, "pw")
    assert b"d'Oro" in signed
    assert verify_xades(signed).valid


def test_every_piece_of_the_signature_counts():
    """Tolto un elemento qualunque della firma, non è più valida e non esce
    nessuna eccezione."""
    count = len(list(_signature(etree.fromstring(SIGNED)).iterdescendants()))
    assert count > 40
    for index in range(count):
        root = etree.fromstring(SIGNED)
        target = list(_signature(root).iterdescendants())[index]
        target.getparent().remove(target)
        assert not verify_xades(etree.tostring(root)).valid, target.tag


def test_thousands_of_references_are_refused_before_computing_them():
    """Ogni riferimento costa una canonicalizzazione del documento."""
    root = etree.fromstring(SIGNED)
    info = _signature(root).find(f"{DS}SignedInfo")
    reference = info.find(f"{DS}Reference")
    for _ in range(5000):
        info.append(copy.deepcopy(reference))
    start = time.process_time()
    result = verify_xades(etree.tostring(root))
    assert time.process_time() - start < 2
    assert not result.valid and "riferimenti" in result.problems[0]


def test_a_transform_nobody_computes_is_a_problem_not_a_pass():
    """Una XPath fra le trasformazioni restringe ciò che è firmato: ignorarla
    direbbe «firmato» di quello che la firma lascia fuori."""
    root = etree.fromstring(SIGNED)
    transforms = _signature(root).find(f"{DS}SignedInfo/{DS}Reference/{DS}Transforms")
    for algorithm in ("http://www.w3.org/TR/2001/REC-xml-c14n-20010315",
                      "http://www.w3.org/TR/1999/REC-xpath-19991116"):
        etree.SubElement(transforms, f"{DS}Transform", Algorithm=algorithm)
    result = verify_xades(_resign(root))
    assert not result.valid


def test_a_digest_broken_over_two_lines_is_the_same_digest():
    root = etree.fromstring(SIGNED)
    value = _signature(root).find(f"{DS}SignedInfo/{DS}Reference/{DS}DigestValue")
    value.text = f"\n  {value.text[:20]}\n  {value.text[20:]}\n"
    assert verify_xades(_resign(root)).valid


def test_the_sample_of_the_administration_still_passes():
    result = verify_xades((SCHEMAS / "face-factura-prueba-v1-2-0.xsig").read_bytes())
    assert result.valid, result.problems


def test_a_document_with_a_dtd_is_not_signed():
    xml = build_facturae_xml(*MATRIX["minimal"]())
    entity = xml.replace(b"?>", b'?><!DOCTYPE a [<!ENTITY e "x">]>', 1)
    with pytest.raises(ValueError, match="entità"):
        sign_facturae(entity, P12, "pw")

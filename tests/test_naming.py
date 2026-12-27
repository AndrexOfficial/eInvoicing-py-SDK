import re
from datetime import date

import pytest

from einvoice import (
    Address,
    DocumentType,
    Invoice,
    LineItem,
    Party,
    ValidationError,
    get_renderer,
    sdi_filename,
    to_base36,
)


def test_to_base36_padding():
    assert to_base36(0) == "00000"
    assert to_base36(7) == "00007"
    assert to_base36(35) == "0000Z"
    assert to_base36(36) == "00010"


def test_sdi_filename_from_int():
    assert sdi_filename("IT", "01234567897", 7) == "IT01234567897_00007.xml"


def test_sdi_filename_from_string():
    assert sdi_filename("it", "01234567897", "abc12") == "IT01234567897_ABC12.xml"


def test_sdi_filename_rejects_bad_progressive():
    with pytest.raises(ValueError):
        sdi_filename("IT", "01234567897", "TOOLONG6")
    with pytest.raises(ValueError):
        sdi_filename("IT", "01234567897", "ab-1")


def _invoice(kind: DocumentType) -> Invoice:
    return Invoice(
        number="1", date=date(2026, 12, 1), document_type=kind,
        seller=Party(name="Alfa S.r.l.", vat_number="01234567897",
                     address=Address("Via Roma 1", "00184", "Roma", "RM")),
        buyer=Party(name="Beta S.p.A.", vat_number="09876543217", sdi_code="ABCDEFG",
                    address=Address("Corso Italia 2", "20122", "Milano", "MI")),
        lines=[LineItem("Servizio", 1, "100", 22)])


@pytest.mark.parametrize("kind", [DocumentType.INVOICE, DocumentType.SIMPLIFIED_INVOICE])
@pytest.mark.parametrize(("counter", "written"), [(1, "00001"), (36, "00010"), (60_466_175, "ZZZZZ"), ("0A7", "0A7")])
def test_a_counter_is_the_same_in_the_file_name_and_in_the_xml(kind, counter, written):
    """Un contatore intero bastava al nome del file, e nell'XML restava in base dieci."""
    document = get_renderer("fatturapa", progressivo_invio=counter).render(_invoice(kind))
    assert document.filename == f"IT01234567897_{written}.xml"
    assert re.search(rb"<ProgressivoInvio>(.*?)<", document.content).group(1) == written.encode()


@pytest.mark.parametrize("counter", [-1, 36 ** 5, None, True])
def test_a_counter_that_is_not_one_is_refused(counter):
    with pytest.raises(ValidationError):
        get_renderer("fatturapa", progressivo_invio=counter).render(_invoice(DocumentType.INVOICE))

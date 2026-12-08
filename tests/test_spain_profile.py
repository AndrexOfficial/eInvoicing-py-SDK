"""Spain in the country profile, the renderer catalog and the setup guides."""
from __future__ import annotations

import pytest

from einvoice import profile_for, renderer_for_country
from einvoice.formats.catalog import renderer_spec, renderers_for_country
from einvoice.i18n import LOCALES, translate
from einvoice.onboarding import setup_guide
from einvoice.transport.providers import preset_for

SPAIN_KEYS = (
    "renderer.facturae.name", "renderer.facturae.description",
    "renderer.verifactu.name", "renderer.verifactu.description",
    "step.face_dir3", "step.face_signature", "step.face_upload",
    "step.verifactu_certificate", "step.verifactu_software", "step.verifactu_chain",
)


def test_spain_is_no_longer_flagged_as_uncovered():
    regime = profile_for("ES").regime
    assert regime.covered_by_this_package
    assert regime.b2g_standard == "facturae"
    assert regime.national_format is None


def test_the_regime_notes_carry_the_dates_in_force():
    notes = profile_for("ES").regime.notes
    for fact in ("Real Decreto 238/2026", "6/10/2027", "6/10/2028", "RDL 43/2026",
                 "TicketBAI", "SII", "2026-12-08"):
        assert fact in notes, fact


def test_b2g_picks_facturae_and_nothing_else_changes_for_other_countries():
    assert renderer_for_country("ES", b2g=True).standard == "facturae"
    assert renderer_for_country("ES").standard == "ubl"
    assert renderer_for_country("ES", b2g=True, standard="ubl").standard == "ubl"
    assert renderer_for_country("DE", b2g=True).customization.endswith("xrechnung_3.0")
    assert renderer_for_country("IT", b2g=True).standard == "fatturapa"


def test_the_catalog_offers_facturae_to_a_spanish_seller_and_hides_verifactu():
    keys = [s.key for s in renderers_for_country("ES")]
    assert keys[0] == "facturae"
    assert "verifactu" not in keys
    assert "facturae" not in [s.key for s in renderers_for_country("FR")]
    assert renderer_spec("verifactu").syntax.startswith("VERI*FACTU")


@pytest.mark.parametrize("key", SPAIN_KEYS)
def test_every_spain_text_exists_in_every_language(key):
    for locale in LOCALES:
        assert translate(key, locale) != key
    assert "—" not in "".join(translate(key, loc) for loc in LOCALES)


@pytest.mark.parametrize("preset_key", ["face", "verifactu"])
@pytest.mark.parametrize("locale", LOCALES)
def test_the_spanish_guides_exist_in_every_language_with_their_test_environment(preset_key, locale):
    guide = setup_guide(preset_key, locale)
    keys = [s["key"] for s in guide["steps"]]
    assert keys[:3] == list(preset_for(preset_key).guide_steps)
    assert "step.sandbox_url" in keys
    assert guide["sandbox_url"] == preset_for(preset_key).sandbox_url
    assert all(s["text"] and not s["text"].startswith("step.") for s in guide["steps"])


def test_the_presets_point_at_the_renderers_this_package_writes():
    assert preset_for("face").renderer == "facturae"
    verifactu = preset_for("verifactu")
    assert (verifactu.renderer, verifactu.transport) == ("verifactu", "verifactu")
    assert verifactu.sandbox_url and verifactu.sandbox_url.startswith("https://prewww1.aeat.es/")
    assert "certificate" in verifactu.setup_flags

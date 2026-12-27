"""``einvoice providers`` ed ``einvoice check-provider``."""
import io
import json

import pytest

from einvoice.cli import main
from einvoice.i18n import translate
from einvoice.transport import PROVIDER_PRESETS, preset_for, trial_for


def _run(capsys, *args):
    code = main(list(args))
    out, err = capsys.readouterr()
    return code, out, err


# ── providers ───────────────────────────────────────────────────────────────


def test_the_table_has_the_test_environment_and_how_to_get_in(capsys):
    code, out, _ = _run(capsys, "providers")
    rows = {line.split()[0]: line for line in out.splitlines()[1:] if line.strip()}

    assert code == 0
    assert "PROVA" in out.splitlines()[0] and "ACCESSO" in out.splitlines()[0]
    assert "pubblica" in rows["aruba"] and "a richiesta" in rows["aruba"]
    assert "credenziali" in rows["invoicetronic"] and "libero" in rows["invoicetronic"]
    assert " ? " in rows["fiscozen"]


def test_the_test_environments_come_with_page_and_date(capsys):
    _, out, _ = _run(capsys, "providers", "--sandbox")

    assert out.count("[") >= len(PROVIDER_PRESETS)
    for preset in PROVIDER_PRESETS.values():
        assert f"{preset.key}  [{preset.name}]" in out
        if preset.sandbox_source:
            assert f"{preset.sandbox_source}  (letta il {preset.sandbox_verified_on})" in out


def test_one_provider_in_words(capsys):
    _, out, _ = _run(capsys, "providers", "aruba", "--sandbox")

    assert preset_for("aruba").sandbox_url in out and preset_for("aruba").sandbox_auth_url in out
    assert "storecove" not in out


@pytest.mark.parametrize("args, keys", [
    ((), sorted(PROVIDER_PRESETS)),
    (("--country", "IT"), None),
    (("--kind", "national_portal"), None),
])
def test_the_same_facts_in_json(capsys, args, keys):
    code, out, _ = _run(capsys, "providers", *args, "--json")
    listed = json.loads(out)

    assert code == 0 and listed
    assert keys is None or [item["key"] for item in listed] == keys
    for item in listed:
        preset = PROVIDER_PRESETS[item["key"]]
        assert item["sandbox"]["status"] == preset.sandbox_status
        assert item["sandbox"]["access"] == preset.sandbox_access
        assert item["sandbox"]["source"] == (preset.sandbox_source or None)
        assert item["sandbox"]["needs"] == preset.sandbox_needs


def test_the_detail_keeps_the_names_it_had(capsys):
    """Chi legge già questo JSON trova le stesse chiavi."""
    _, out, _ = _run(capsys, "providers", "aruba")

    assert {"key", "name", "countries", "kind", "transport", "renderer", "supports", "credentials",
            "needs_base_url", "base_url", "sandbox_url", "endpoints_verified", "docs", "extra_defaults",
            "setup_flags", "incompatible_national_format", "notes"} <= set(json.loads(out))


def test_the_guide_shows_what_the_switch_needs(capsys):
    private = next(p for p in PROVIDER_PRESETS.values() if p.sandbox_needs == "address")
    _, out, _ = _run(capsys, "providers", private.key, "--setup", "--lang", "de")

    assert "sandbox_base_url — " + translate("credential.sandbox_base_url", "de") in out
    assert translate("step.sandbox_switch_stops", "de", platform=private.name) in out


def test_the_guide_in_json(capsys):
    _, out, _ = _run(capsys, "providers", "aruba", "--setup", "--json", "--lang", "fr")

    assert json.loads(out)["locale"] == "fr"


# ── check-provider ──────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def no_credentials_around(monkeypatch):
    for name in ("EINVOICE_USERNAME", "EINVOICE_PASSWORD", "EINVOICE_API_KEY", "EINVOICE_COMPANY_ID"):
        monkeypatch.delenv(name, raising=False)


def test_the_simulator_is_ready_without_an_account(capsys):
    code, out, _ = _run(capsys, "check-provider", "aruba", "--environment", "simulator")

    assert code == 0
    assert out.splitlines()[0].split() == ["Aruba", "Fatturazione", "Elettronica", "[aruba]", "simulator"]
    assert translate("check.sending_simulated", "it", platform=preset_for("aruba").name) in out


def test_without_an_environment_it_is_a_test(capsys):
    code, out, _ = _run(capsys, "check-provider", "aruba", "--no-access", "--json")
    report = json.loads(out)

    assert code == 1, "mancano le credenziali: non si può inviare"
    assert report["environment"] == "sandbox" and report["missing"] == ["username", "password"]


def test_a_trial_is_ready_and_says_where_it_happens(capsys):
    code, out, _ = _run(capsys, "check-provider", "aruba", "--environment", "test", "--no-access")

    assert code == 0 and "simulator" in out.splitlines()[0]
    assert all(sentence in out for sentence in trial_for("aruba").sentences("it"))

    code, out, _ = _run(capsys, "check-provider", "fiscozen", "--environment", "test", "--json")
    assert code == 0 and json.loads(out)["trial"]["reason"] == "unknown"


def test_credentials_come_from_the_variables(capsys, monkeypatch):
    monkeypatch.setenv("EINVOICE_USERNAME", "u")
    monkeypatch.setenv("EINVOICE_PASSWORD", "s3greta")

    code, out, _ = _run(capsys, "check-provider", "aruba", "--no-access")

    assert code == 0 and "s3greta" not in out


def test_the_file_is_above_the_variables(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("EINVOICE_USERNAME", "u")
    path = tmp_path / "credenziali.json"
    path.write_text(json.dumps({"password": "p", "extra": {"auth_url": "https://auth.fatturazioneelettronica.aruba.it"}}))

    code, out, _ = _run(capsys, "check-provider", "aruba", "--no-access", "--credentials", str(path))

    assert code == 1, "l'accesso di produzione non entra in una prova"
    assert "auth_url" in out


def test_credentials_can_come_from_stdin(capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO('{"username": "u", "password": "p"}'))

    assert _run(capsys, "check-provider", "aruba", "--no-access", "--credentials", "-")[0] == 0

    monkeypatch.setattr("sys.stdin", io.StringIO("[]"))
    assert "errore: stdin: " in _run(capsys, "check-provider", "aruba", "--credentials", "-")[2]


@pytest.mark.parametrize("text", ['["s3greta"]', '{"password": "s3greta"', "s3greta"])
def test_a_file_that_is_not_an_object_is_refused_without_quoting_it(capsys, tmp_path, text):
    path = tmp_path / "credenziali.json"
    path.write_text(text)

    code, out, err = _run(capsys, "check-provider", "aruba", "--credentials", str(path))

    assert code == 1 and "oggetto JSON" in err
    assert "s3greta" not in out + err


def test_a_credentials_file_does_not_choose_the_environment(capsys, tmp_path):
    path = tmp_path / "credenziali.json"
    path.write_text('{"username": "u", "password": "p", "environment": "production"}')

    code, _, err = _run(capsys, "check-provider", "aruba", "--credentials", str(path))

    assert code == 1 and "--environment" in err


def test_a_test_address_is_passed_by_name(capsys, tmp_path):
    preset = next(p for p in PROVIDER_PRESETS.values() if p.sandbox_status == "unknown" and p.transport == "hub")
    path = tmp_path / "credenziali.json"
    path.write_text(json.dumps(dict.fromkeys(preset.credentials, "x")))
    asked = ("check-provider", preset.key, "--no-access", "--credentials", str(path))

    refused, _, _ = _run(capsys, *asked)
    code, out, _ = _run(capsys, *asked, "--sandbox-url", "https://prova.example/api")

    assert refused == 1
    assert code == 0 and "https://prova.example/api" in out


def test_the_language_of_the_sentences(capsys):
    _, out, _ = _run(capsys, "check-provider", "aruba", "--no-access", "--lang", "pl")

    assert translate("check.missing", "pl", credentials="username, password") in out


def test_an_unknown_environment_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as caught:
        main(["check-provider", "aruba", "--environment", "prod"])
    assert caught.value.code == 2


def test_an_unknown_provider_says_which_exist(capsys):
    code, _, err = _run(capsys, "check-provider", "non_esiste")

    assert code == 1 and "aruba" in err

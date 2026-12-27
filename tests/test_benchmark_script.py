"""Lo script delle misure gira: ``docs/PERFORMANCE.md`` dice di rifarle con quello."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _script():
    spec = importlib.util.spec_from_file_location("benchmark", ROOT / "scripts" / "benchmark.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_script_measures_every_operation(capsys, monkeypatch):
    script = _script()
    monkeypatch.setattr(script, "import_time", lambda: 0.1)
    monkeypatch.setattr(script, "best_time", lambda operation, repeat: operation() and 0.001)
    assert script.main(["--lines", "12", "--repeat", "1"]) == 0
    printed = capsys.readouterr().out
    for standard in script.MARKET:
        assert f"scrivere {standard}" in printed
        assert f"leggere {standard}" in printed
    assert "registri IVA" in printed


def test_the_page_names_the_script_that_makes_the_figures():
    page = (ROOT / "docs" / "PERFORMANCE.md").read_text(encoding="utf-8")
    assert "python scripts/benchmark.py" in page

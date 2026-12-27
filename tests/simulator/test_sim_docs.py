"""``docs/SIMULATOR.md`` dice il vero: i blocchi girano, le tabelle sono complete."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from einvoice.simulator import FAULTS, MODIFIERS, OUTCOMES, simulated_providers
from test_documentation import _OFFLINE, _blocks

_ROOT = Path(__file__).resolve().parents[2]
_PAGE = _ROOT / "docs" / "SIMULATOR.md"
_TEXT = _PAGE.read_text(encoding="utf-8")
#: La pagina parte dalla fattura di QUICKSTART.
_PREAMBLE = "from first_invoice import build_invoice\ninvoice = build_invoice()\n"
#: Il servizio locale ascolta sulla macchina: resta fuori solo ciò che ne esce.
_LOCAL_ONLY = _OFFLINE.replace(
    "socket.socket.connect = socket.create_connection = socket.getaddrinfo = _refuse", """_connect = socket.socket.connect
def _local(self, address):
    return _connect(self, address) if address[0] == "127.0.0.1" else _refuse()
socket.socket.connect = _local
""")


def _section(title: str) -> str:
    return _TEXT.split(f" {title}\n", 1)[1].split("\n#", 1)[0]


def test_the_blocks_of_the_page_run_in_order(tmp_path: Path) -> None:
    program = "\n".join(_blocks(_PAGE, "python"))
    assert "_local(self" in _LOCAL_ONLY
    (tmp_path / "page.py").write_text(_LOCAL_ONLY + _PREAMBLE + program, encoding="utf-8")
    clean = {name: value for name, value in os.environ.items() if not name.startswith("EINVOICE_")}
    path = os.pathsep.join([str(_ROOT / "src"), str(_ROOT / "examples")])
    done = subprocess.run([sys.executable, "-W", "error", "page.py"], cwd=tmp_path, capture_output=True, text=True,
                          timeout=60, env={**clean, "PYTHONPATH": path, "PYTHONIOENCODING": "utf-8"})
    assert done.returncode == 0, done.stderr
    printed = iter(done.stdout.splitlines())
    promised = re.findall(r"^(?:print\(.*\)\s+)?# → (.+)$", program.replace("\n    print", "\nprint"), re.MULTILINE)
    assert len(promised) >= 10
    for line in promised:
        assert line in printed, f"«{line}» non compare in:\n{done.stdout}"


@pytest.mark.parametrize("title, names", [
    ("Esiti fiscali", OUTCOMES), ("Guasti del canale", FAULTS), ("Modificatori", MODIFIERS)])
def test_every_scenario_is_in_its_table(title: str, names: dict[str, object]) -> None:
    rows = [line.split("|")[1] for line in _section(title).splitlines() if line.startswith("| `")]
    written = {name.partition(":")[0] for row in rows for name in re.findall(r"`([^`]+)`", row)}
    assert written == set(names)


def test_every_shape_is_in_the_table() -> None:
    rows = [line.split("|")[1] for line in _section("Quali fornitori, e da dove viene la forma").splitlines()
            if line.startswith("| `")]
    assert {name for row in rows for name in re.findall(r"`([^`]+)`", row)} == set(simulated_providers().values())

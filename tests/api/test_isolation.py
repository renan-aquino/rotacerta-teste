"""The API reads the DB only and never reaches the portal."""

import ast
import subprocess
import sys
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[2] / "backend" / "app" / "api"
FORBIDDEN = ("app.collector", "httpx", "requests", "aiohttp", "urllib3")


def _imports(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            mod = ("." * node.level) + (node.module or "")
            names.add(mod)
            names |= {f"{mod}.{a.name}" for a in node.names}
    return names


def test_api_does_not_import_portal_client():
    files = list(API_DIR.glob("*.py"))
    assert {f.name for f in files} >= {"main.py", "queries.py", "schemas.py"}
    for f in files:
        for name in _imports(f):
            assert not name.startswith(FORBIDDEN) and "collector" not in name, f"{f.name} imports {name}"


def test_importing_api_does_not_load_collector():
    code = "import sys, app.api.main; bad=[m for m in sys.modules if m.startswith('app.collector')]; print(bad)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd=API_DIR.parents[1])
    assert out.stdout.strip() == "[]"

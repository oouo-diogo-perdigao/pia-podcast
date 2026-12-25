import ast
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1] / "worker-k3s"


def test_worker_files():
    chart = (ROOT / "templates/worker.yaml").read_text(encoding="utf8")
    for path in ROOT.iterdir():
        if path.suffix in {".py", ".js", ".css"}:
            assert f'"{path.name}"' in chart
        if path.suffix == ".py":
            compile(path.read_bytes(), str(path), "exec")
    assert "warm_cpu" not in (ROOT / "service.py").read_text(encoding="utf8")


def test_redaction():
    tree = ast.parse((ROOT / "resumable.py").read_bytes())
    tree.body = [node for node in tree.body if (
        isinstance(node, ast.Assign) and node.targets[0].id in {"SECRET_FIELDS", "SENSITIVE_NAMES"}
    ) or (isinstance(node, ast.FunctionDef) and node.name in {"sanitize_message", "_extract_secrets"})]
    ns = dict(Any=Any, re=re)
    exec(compile(tree, "redaction", "exec"), ns)
    secrets = ns["_extract_secrets"]({"nested": [{"refresh_token": "example-value"}]})
    result = ns["sanitize_message"]("example-value https://example.org/a?sig=private", secrets)
    assert "example-value" not in result and "private" not in result

import ast
import importlib.util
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


def load_report():
    spec = importlib.util.spec_from_file_location("worker_report", ROOT / "report.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_audio_limit():
    source = (ROOT / "inference.py").read_text(encoding="utf8")
    limit = next(node.value for node in ast.parse(source).body
                 if isinstance(node, ast.Assign) and node.targets[0].id == "LIMIT")
    assert eval(compile(ast.Expression(limit), "limit", "eval")) == 1024**3
    assert "max_upload_bytes=LIMIT" in source


def test_transcription_failure_status():
    explain = load_report().explain
    too_large = ("PIA: arquivo faixa.flac tem 1100.0 MiB; o limite configurado é "
                 "1024 MiB por requisição. Ajuste o limite de upload.")
    for message, status in [
        (too_large, 413),
        ("PIA: transcrição retornou HTTP 413.", 413),
        ("PIA: transcrição retornou HTTP 503. Ocupado", 503),
        ("Não foi possível comunicar com a PIA para transcrever o áudio.", None),
    ]:
        event = {"code": "worker_error", "message": message}
        detail = explain(RuntimeError(message), event, {})
        assert detail.get("status_code") == status
        assert "faixa.flac" not in str(detail)


def test_publication_links_cover_every_upload():
    source = (ROOT / "resumable.py").read_text(encoding="utf8")
    for key, label in [("audio_path", "MP3"), ("srt_path", "SRT"), ("vtt_path", "VTT"),
                       ("roteiro_path", "Transcrição TXT"), ("resumo_json_path", "Resumo")]:
        assert re.search(rf'if key == "{key}":\s+publication_links\["{label}"\] = url', source)

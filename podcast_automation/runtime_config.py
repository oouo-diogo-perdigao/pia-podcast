"""Configuração de inferência transmitida pelo worker ao subprocesso."""

import json
import os
from pathlib import Path

BASE_DIR = Path("/data")


def current():
    return json.loads(os.environ["PIA_APP_CONTEXT"])


def headers():
    key = current().get("apiKey")
    return {"Authorization": f"Bearer {key}"} if key else {}


def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(path)

"""Testes offline para o pipeline TravelRPG (demanda 0055, T1)."""

from __future__ import annotations

import importlib.util
import json
import sys
import types
import zipfile
from pathlib import Path

import pytest
import requests

from podcast_automation import server_worker
from podcast_automation.transcritorWhisper import SegmentoFala


def _load_worker_module(name: str):
    path = Path(__file__).resolve().parents[1] / "worker-k3s" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"podcast_automation.{name}", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    added_stubs = []
    for dep in ("podcast_automation.main", "podcast_automation.objectStorageManager"):
        if dep not in sys.modules:
            sys.modules[dep] = types.ModuleType(dep)
            added_stubs.append(dep)
    try:
        spec.loader.exec_module(mod)
    finally:
        for dep in added_stubs:
            sys.modules.pop(dep, None)
    return mod


_load_worker_module("audioEditing")
travelrpg = _load_worker_module("travelrpg")
resumable_worker = _load_worker_module("resumable")


def _make_travelrpg_zip(
    tmp_path: Path,
    files: dict[str, bytes | str],
    *,
    name: str = "sessao-travelrpg.zip",
) -> Path:
    archive = tmp_path / name
    with zipfile.ZipFile(archive, "w") as zf:
        for member, content in files.items():
            zf.writestr(member, content)
    return archive


def _base_upload_urls() -> dict[str, str]:
    return {
        key: f"https://r2.example.test/upload/{key}?X-Amz-Signature=secreto-{key}"
        for key in travelrpg.ARTIFACT_ORDER
    }


def _base_payload(
    archive: Path,
    work_dir: Path,
    *,
    track_files: list[dict],
    members: dict | None = None,
    usernames: dict | None = None,
    session_overrides: dict | None = None,
    upload_urls: dict | None = None,
) -> dict:
    session_cfg = {
        "title": "",
        "startedAt": "2026-12-31T01:00:00Z",
        "endedAt": "2026-12-31T02:00:00Z",
        "durationSeconds": 3600,
        "narrator": {"userId": "42", "nick": "Diogo"},
        "season": 1,
        "episode": 5,
        "previousTitles": ["O Pacto da Névoa", "A Torre Cinzenta"],
        "minimumSessionSeconds": 10,
        "language": "pt-BR",
        **(session_overrides or {}),
    }
    return {
        "action": "prepare",
        "recordingId": "job-0055-1",
        "archive": str(archive),
        "workDir": str(work_dir),
        "account": {"id": "pia-acc-1"},
        "travelrpg": {
            "room": {"id": "room-1", "name": "Crônicas <Eldoria>", "game": "D&D 5e"},
            "session": session_cfg,
            "metadata": {
                "source": "travelrpg-voice",
                "tracks": [t["participantId"] for t in track_files],
                "usernames": usernames or {},
                "members": members or {},
                "trackFiles": track_files,
            },
            "uploadUrls": upload_urls if upload_urls is not None else _base_upload_urls(),
        },
    }


class _FakeHttpResponse:
    def __init__(self, status_code: int = 200):
        self.status_code = status_code


class _FakeHttpSession:
    def __init__(self, statuses: dict[str, list[int | Exception]] | None = None):
        self.calls: list[dict] = []
        self._statuses = {k: list(v) for k, v in (statuses or {}).items()}

    def put(self, url, data=None, headers=None, allow_redirects=True, timeout=None):
        body = data.read() if hasattr(data, "read") else data
        self.calls.append(
            {
                "url": url,
                "bytes": len(body or b""),
                "headers": dict(headers or {}),
                "allow_redirects": allow_redirects,
                "timeout": timeout,
            }
        )
        for key, queue in self._statuses.items():
            if f"/{key}?" in url or url.endswith(f"/{key}"):
                if queue:
                    outcome = queue.pop(0)
                    if isinstance(outcome, Exception):
                        raise outcome
                    return (
                        outcome
                        if isinstance(outcome, _FakeHttpResponse)
                        else _FakeHttpResponse(outcome)
                    )
        return _FakeHttpResponse(200)


def test_worker_k3s_manifest_and_diagnostic_runner_include_travelrpg():
    worker_k3s = Path(__file__).resolve().parents[1] / "worker-k3s"
    assert '"travelrpg.py"' in (worker_k3s / "templates" / "worker.yaml").read_text(
        encoding="utf-8"
    )
    assert 'load("travelrpg")' not in (
        worker_k3s / "diagnostic_runner.py"
    ).read_text(encoding="utf-8")
    assert "travelrpg.py" in (worker_k3s / "README.md").read_text(encoding="utf-8")
    assert not (
        Path(__file__).resolve().parents[1] / "podcast_automation" / "travelrpg.py"
    ).exists()


def test_decode_audio_duration_reads_webm_without_header(monkeypatch, tmp_path):
    webm = tmp_path / "track.webm"
    webm.write_bytes(b"webm-sem-duracao")

    def fake_run(cmd, **_kwargs):
        assert cmd[0] == "ffmpeg"
        assert "-f" in cmd and "null" in cmd
        return types.SimpleNamespace(
            stdout="out_time_us=12500000\nprogress=end\n",
            stderr="",
            returncode=0,
        )

    monkeypatch.setattr(travelrpg.subprocess, "run", fake_run)
    assert travelrpg.decode_audio_duration(webm) == pytest.approx(12.5)


def test_two_segments_same_person_and_two_equal_names_plus_offset_and_pause_cut(
    monkeypatch, tmp_path
):
    archive = _make_travelrpg_zip(
        tmp_path,
        {
            "pia_data/42-ana-p1.webm": b"a1",
            "pia_data/42-ana-p2.webm": b"a2",
            "pia_data/77-ana.ogg": b"b1",
            "pia-session.json": json.dumps({"source": "travelrpg-voice"}),
        },
    )
    work_dir = tmp_path / "work"
    track_files = [
        {
            "participantId": "42",
            "username": "Ana",
            "role": "narrator",
            "character": "Ana",
            "filename": "42-ana-p1.webm",
            "offsetMs": 0,
        },
        {
            "participantId": "42",
            "username": "Ana",
            "role": "narrator",
            "character": "Ana",
            "filename": "42-ana-p2.webm",
            "offsetMs": 10000,
        },
        {
            "participantId": "77",
            "username": "Ana",
            "role": "player",
            "character": "Ana",
            "filename": "77-ana.ogg",
            "offsetMs": 5000,
        },
    ]
    payload = _base_payload(
        archive,
        work_dir,
        track_files=track_files,
        session_overrides={"title": "<script>alert(1)</script> A Ponte"},
    )

    ffmpeg_calls: list[list[str]] = []

    def fake_ffmpeg(self, args, descricao, duracao=None):
        ffmpeg_calls.append(list(args))
        out_path = Path(args[-1])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"RIFF-fake" if out_path.suffix == ".wav" else b"ID3-fake")

    # Corte de pausa entre 6.0s e 9.0s: trecho [6.5, 8.5] cai inteiro no corte!
    def fake_edit_pauses(source, duration, config, run_ffmpeg):
        return source, [[0.0, 6.0], [9.0, 30.0]]

    monkeypatch.setenv(
        "PIA_APP_CONTEXT",
        json.dumps({"url": "https://llm.local", "token": "tok", "model": "gemini"}),
    )
    monkeypatch.setattr(travelrpg.TravelRPGAudioManager, "ffmpeg", fake_ffmpeg)
    monkeypatch.setattr("podcast_automation.audioManager.edit_pauses", fake_edit_pauses)

    class FakePiaSTT:
        last_speed = 1.0
        progress_context = {}

        def transcribe(self, path, duration=None):
            name = Path(path).name
            if name == "42-ana-p1.webm":
                return [types.SimpleNamespace(start=1.0, end=3.0, text="Olá <b>mundo</b>")]
            if name == "42-ana-p2.webm":
                # offsetMs=10000 -> 11.0s..13.0s -> após corte [6,9] vira 8.0s..10.0s
                return [types.SimpleNamespace(start=1.0, end=3.0, text="Parte dois")]
            if name == "77-ana.ogg":
                # offsetMs=5000 -> [1.5, 3.5] = [6.5, 8.5] (cai inteiro no corte!) e [5.0, 6.0] = [10.0, 11.0] -> [7.0, 8.0]
                return [
                    types.SimpleNamespace(start=1.5, end=3.5, text="No silencio"),
                    types.SimpleNamespace(start=5.0, end=6.0, text="Outra Ana"),
                ]
            return []

    monkeypatch.setattr(
        "podcast_automation.transcritorWhisper.PiaTranscription", FakePiaSTT
    )

    class FakeSummary(travelrpg.TravelRPGSummaryGenerator):
        def gerar_resumo(self):
            assert self.carregar_nomes_sessoes_anteriores() == [
                "O Pacto da Névoa",
                "A Torre Cinzenta",
            ]
            dados = self.completar_dados(
                {
                    "nome_sessao": "Título Gerado",
                    "resumo_rapido": "Resumo <rápido>.",
                    "resumo_completo": "Parágrafo 1.\n\nParágrafo 2.",
                }
            )
            self.gravar_json(dados)
            return dados["nome_sessao"], dados["resumo_rapido"], dados["resumo_completo"]

    http_session = _FakeHttpSession()
    events: list[dict] = []
    result = travelrpg.prepare_travelrpg_session(
        payload,
        emit=events.append,
        summary_factory=FakeSummary,
        duration_fn=lambda _files: 20.0,
        http_session=http_session,
    )

    assert result["status"] == "completed"
    assert result["recordingId"] == "job-0055-1"
    # session.title preenchido prevalece sobre o gerado
    assert result["episode"]["title"] == "<script>alert(1)</script> A Ponte"
    assert len(result["episode"]["participants"]) == 2
    assert {p["participantId"] for p in result["episode"]["participants"]} == {"42", "77"}

    # Confere adelay na mixagem
    mix_args = ffmpeg_calls[0]
    filter_idx = mix_args.index("-filter_complex") + 1
    assert "adelay=10000:all=1" in mix_args[filter_idx]
    assert "adelay=5000:all=1" in mix_args[filter_idx]

    # Confere transcriptJson v1 com offset somado antes do map_time e corte de pausa aplicado
    tjson_files = list((work_dir / "extracted").glob("*.transcript.json"))
    assert len(tjson_files) == 1
    tjson = json.loads(tjson_files[0].read_text(encoding="utf-8"))
    assert tjson["version"] == 1
    texts = [seg["text"] for seg in tjson["segments"]]
    assert "No silencio" not in texts
    assert tjson["segments"] == [
        {
            "startMs": 1000,
            "endMs": 3000,
            "participantId": "42",
            "speaker": "Ana",
            "text": "Olá <b>mundo</b>",
        },
        {
            "startMs": 7000,
            "endMs": 8000,
            "participantId": "77",
            "speaker": "Ana",
            "text": "Outra Ana",
        },
        {
            "startMs": 8000,
            "endMs": 10000,
            "participantId": "42",
            "speaker": "Ana",
            "text": "Parte dois",
        },
    ]

    # Confere HTML escapado
    html_files = list((work_dir / "extracted").glob("*.transcript.html"))
    html_text = html_files[0].read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in html_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text
    assert "&lt;b&gt;mundo&lt;/b&gt;" in html_text

    # Confere 7 PUTs com Content-Type do contrato e allow_redirects=False
    assert len(http_session.calls) == 7
    assert all(c["allow_redirects"] is False for c in http_session.calls)
    for key, ct in travelrpg.ARTIFACT_CONTENT_TYPES.items():
        assert result["artifacts"][key]["uploaded"] is True
        assert result["artifacts"][key]["contentType"] == ct

    # Confere state.json sem URLs pré-assinadas
    state_text = (work_dir / "state.json").read_text(encoding="utf-8")
    assert "X-Amz-Signature" not in state_text
    assert "https://r2.example.test" not in state_text


def test_short_session_returns_skipped(tmp_path):
    archive = _make_travelrpg_zip(
        tmp_path,
        {"pia_data/42-diogo.webm": b"x"},
    )
    work_dir = tmp_path / "work"
    payload = _base_payload(
        archive,
        work_dir,
        track_files=[
            {
                "participantId": "42",
                "username": "Diogo",
                "role": "narrator",
                "character": "Mestre",
                "filename": "42-diogo.webm",
                "offsetMs": 0,
            }
        ],
        session_overrides={"minimumSessionSeconds": 30},
    )

    result = resumable_worker.prepare_session(
        payload,
        duration_fn=lambda _files: 5.0,
    )
    assert result == {
        "status": "skipped",
        "recordingId": "job-0055-1",
        "code": "below_minimum_duration",
        "message": "Sessão abaixo da duração mínima configurada.",
    }
    assert json.loads((work_dir / "state.json").read_text(encoding="utf-8")) == result


def test_upload_failure_retries_and_redacts_secrets(tmp_path):
    file_path = tmp_path / "sample.txt"
    file_path.write_text("conteudo", encoding="utf-8")
    secret_url = "https://r2.example.test/upload/txt?X-Amz-Signature=segredo12345"

    # 2 erros de rede e 1 sucesso -> passa na 3a tentativa
    session_ok = _FakeHttpSession(
        {
            "txt": [
                requests.Timeout("timeout"),
                _FakeHttpResponse(503),
                _FakeHttpResponse(200),
            ]
        }
    )
    res = travelrpg.upload_artifact_streaming(
        secret_url,
        file_path,
        "text/plain; charset=utf-8",
        http_session=session_ok,
        retry_delay=0,
    )
    assert res["uploaded"] is True
    assert len(session_ok.calls) == 3

    # Redirecionamento bloqueado -> falha sem expor URL
    session_redir = _FakeHttpSession({"txt": [_FakeHttpResponse(302)]})
    with pytest.raises(travelrpg.TravelRPGError) as exc_info:
        travelrpg.upload_artifact_streaming(
            secret_url,
            file_path,
            "text/plain; charset=utf-8",
            http_session=session_redir,
            retry_delay=0,
        )
    assert exc_info.value.code == "upload_failed"
    assert "segredo12345" not in str(exc_info.value)


def test_invalid_zip_and_secrets_not_in_state_or_error(tmp_path):
    archive = _make_travelrpg_zip(
        tmp_path,
        {"pia_data/42-diogo.webm": b"x"},
    )
    work_dir = tmp_path / "work"
    payload = _base_payload(
        archive,
        work_dir,
        track_files=[
            {
                "participantId": "42",
                "username": "Diogo",
                "role": "narrator",
                "character": "Mestre",
                "filename": "nao-existe.webm",
                "offsetMs": 0,
            }
        ],
    )
    payload["account"]["storage"] = {"secretAccessKey": "super-secret-key-999"}

    result = resumable_worker.prepare_session(payload)
    assert result["status"] == "failed"
    assert result["code"] == "invalid_input"
    assert "super-secret-key-999" not in result["message"]
    assert "X-Amz-Signature" not in result["message"]

    state_text = (work_dir / "state.json").read_text(encoding="utf-8")
    assert "super-secret-key-999" not in state_text
    assert "X-Amz-Signature" not in state_text


def test_duplicate_filename_rejected(tmp_path):
    archive = _make_travelrpg_zip(tmp_path, {"pia_data/42-a.webm": b"x"})
    work_dir = tmp_path / "work"
    payload = _base_payload(
        archive,
        work_dir,
        track_files=[
            {
                "participantId": "42",
                "username": "Diogo",
                "role": "narrator",
                "character": "Mestre",
                "filename": "42-a.webm",
                "offsetMs": 0,
            },
            {
                "participantId": "77",
                "username": "Ana",
                "role": "player",
                "character": "Lyra",
                "filename": "42-a.webm",
                "offsetMs": 1000,
            },
        ],
    )
    result = resumable_worker.prepare_session(payload)
    assert result["status"] == "failed"
    assert result["code"] == "invalid_input"


def test_discord_prepare_still_requires_bucket_and_campaign(tmp_path):
    archive = _make_travelrpg_zip(tmp_path, {"pia_data/mestre.flac": b"x"})
    for worker_mod in (server_worker, resumable_worker):
        with pytest.raises(worker_mod.WorkerError) as exc_info:
            worker_mod.prepare_session(
                {
                    "action": "prepare",
                    "recordingId": "disc-1",
                    "archive": str(archive),
                    "workDir": str(tmp_path / "work"),
                    "account": {"id": "acc-1", "config": {}, "storage": {}},
                }
            )
        assert exc_info.value.code == "missing_config"


def test_state_json_written_on_failure_before_extract_and_on_put_failure(
    monkeypatch, tmp_path
):
    # 1) Falha antes de extrair o ZIP (archive inexistente)
    work_dir_pre = tmp_path / "work-pre"
    payload_pre = _base_payload(
        tmp_path / "nao-existe.zip",
        work_dir_pre,
        track_files=[],
    )
    res_pre = resumable_worker.prepare_session(payload_pre)
    assert res_pre["status"] == "failed"
    assert res_pre["code"] == "invalid_input"
    state_pre_text = (work_dir_pre / "state.json").read_text(encoding="utf-8")
    state_pre = json.loads(state_pre_text)
    assert state_pre["status"] == "failed"
    assert state_pre["code"] == "invalid_input"
    assert "X-Amz-Signature" not in state_pre_text

    # 2) Falha de PUT grava state.json com code=upload_failed e sem URLs
    archive = _make_travelrpg_zip(
        tmp_path,
        {
            "pia_data/42-diogo.webm": b"a1",
            "pia-session.json": json.dumps({"source": "travelrpg-voice"}),
        },
    )
    work_dir_put = tmp_path / "work-put"
    payload_put = _base_payload(
        archive,
        work_dir_put,
        track_files=[
            {
                "participantId": "42",
                "username": "Diogo",
                "role": "narrator",
                "character": "Mestre",
                "filename": "42-diogo.webm",
                "offsetMs": 0,
            }
        ],
    )

    def fake_ffmpeg(self, args, descricao, duracao=None):
        out_path = Path(args[-1])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"RIFF-fake" if out_path.suffix == ".wav" else b"ID3-fake")

    monkeypatch.setenv(
        "PIA_APP_CONTEXT",
        json.dumps({"url": "https://llm.local", "token": "tok", "model": "gemini"}),
    )
    monkeypatch.setattr(travelrpg.TravelRPGAudioManager, "ffmpeg", fake_ffmpeg)
    monkeypatch.setattr(
        "podcast_automation.audioManager.edit_pauses",
        lambda source, duration, config, run_ffmpeg: (source, [[0.0, 20.0]]),
    )

    class FakePiaSTT:
        last_speed = 1.0
        progress_context = {}

        def transcribe(self, path, duration=None):
            return [types.SimpleNamespace(start=0.5, end=2.0, text="Teste PUT")]

    monkeypatch.setattr(
        "podcast_automation.transcritorWhisper.PiaTranscription", FakePiaSTT
    )

    class FakeSummary(travelrpg.TravelRPGSummaryGenerator):
        def gerar_resumo(self):
            dados = self.completar_dados(
                {
                    "nome_sessao": "Título",
                    "resumo_rapido": "Rápido.",
                    "resumo_completo": "Completo.",
                }
            )
            self.gravar_json(dados)
            return dados["nome_sessao"], dados["resumo_rapido"], dados["resumo_completo"]

    res_put = travelrpg.prepare_travelrpg_session(
        payload_put,
        summary_factory=FakeSummary,
        duration_fn=lambda _files: 15.0,
        http_session=_FakeHttpSession({"mp3": [_FakeHttpResponse(403)]}),
    )
    assert res_put["status"] == "failed"
    assert res_put["code"] == "upload_failed"
    state_put_text = (work_dir_put / "state.json").read_text(encoding="utf-8")
    state_put = json.loads(state_put_text)
    assert state_put["status"] == "failed"
    assert state_put["code"] == "upload_failed"
    assert "X-Amz-Signature" not in state_put_text
    assert "https://r2.example.test" not in state_put_text


def test_worker_k3s_resumable_dispatches_travelrpg(tmp_path):
    import importlib.util
    import sys

    worker_k3s_dir = Path(__file__).resolve().parents[1] / "worker-k3s"
    runner_spec = importlib.util.spec_from_file_location(
        "test_k3s_diagnostic_runner", worker_k3s_dir / "diagnostic_runner.py"
    )
    assert runner_spec and runner_spec.loader

    saved_modules = {
        name: sys.modules.get(name)
        for name in (
            "podcast_automation.audioEditing",
            "podcast_automation.travelrpg",
            "podcast_automation.resumable",
            "podcast_automation.main",
            "podcast_automation.objectStorageManager",
            "report",
        )
    }
    sys.path.insert(0, str(worker_k3s_dir))
    try:
        sys.modules.setdefault("podcast_automation.main", types.ModuleType("podcast_automation.main"))
        sys.modules.setdefault(
            "podcast_automation.objectStorageManager",
            types.ModuleType("podcast_automation.objectStorageManager"),
        )
        runner_mod = importlib.util.module_from_spec(runner_spec)
        runner_spec.loader.exec_module(runner_mod)
        resumable_mod = runner_mod.server_worker

        work_dir = tmp_path / "k3s-work"
        res = resumable_mod.prepare_session(
            _base_payload(
                tmp_path / "ausente.zip",
                work_dir,
                track_files=[],
            )
        )
        assert res["status"] == "failed"
        assert res["code"] == "invalid_input"
        assert (
            json.loads((work_dir / "state.json").read_text(encoding="utf-8"))["code"]
            == "invalid_input"
        )
    finally:
        sys.path.remove(str(worker_k3s_dir))
        for name, mod in saved_modules.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def test_zero_byte_upload_sends_empty_bytes_and_empty_speech_fails_cleanly(
    monkeypatch, tmp_path
):
    empty_file = tmp_path / "empty.vtt"
    empty_file.write_bytes(b"")
    seen_data = []

    class _ZeroHttp:
        def put(self, url, data=None, headers=None, allow_redirects=False, timeout=None):
            seen_data.append((data, dict(headers or {})))
            return _FakeHttpResponse(200)

    res_up = travelrpg.upload_artifact_streaming(
        "https://r2.example.test/vtt?sig=1",
        empty_file,
        "text/vtt; charset=utf-8",
        http_session=_ZeroHttp(),
    )
    assert res_up["bytes"] == 0
    assert seen_data[0][0] == b""
    assert seen_data[0][1]["Content-Length"] == "0"

    archive = _make_travelrpg_zip(
        tmp_path,
        {
            "pia_data/42-diogo.webm": b"a1",
            "pia-session.json": json.dumps({"source": "travelrpg-voice"}),
        },
    )
    work_dir = tmp_path / "work-mudo"
    payload = _base_payload(
        archive,
        work_dir,
        track_files=[
            {
                "participantId": "42",
                "username": "Diogo",
                "role": "narrator",
                "character": "Mestre",
                "filename": "42-diogo.webm",
                "offsetMs": 0,
            }
        ],
    )

    def fake_ffmpeg(self, args, descricao, duracao=None):
        out_path = Path(args[-1])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"RIFF-fake" if out_path.suffix == ".wav" else b"ID3-fake")

    monkeypatch.setenv(
        "PIA_APP_CONTEXT",
        json.dumps({"url": "https://llm.local", "token": "tok", "model": "gemini"}),
    )
    monkeypatch.setattr(travelrpg.TravelRPGAudioManager, "ffmpeg", fake_ffmpeg)
    monkeypatch.setattr(
        "podcast_automation.audioManager.edit_pauses",
        lambda source, duration, config, run_ffmpeg: (source, [[0.0, 20.0]]),
    )

    class _SilentSTT:
        last_speed = 1.0
        progress_context = {}

        def transcribe(self, path, duration=None):
            return []

    monkeypatch.setattr(
        "podcast_automation.transcritorWhisper.PiaTranscription", _SilentSTT
    )
    res_mudo = resumable_worker.prepare_session(
        payload,
        duration_fn=lambda _files: 20.0,
    )
    assert res_mudo == {
        "status": "failed",
        "recordingId": "job-0055-1",
        "code": "worker_error",
        "message": "Nenhuma fala foi reconhecida na gravação.",
    }
    assert json.loads((work_dir / "state.json").read_text(encoding="utf-8")) == res_mudo


def test_service_expect_100_continue_writes_http_11_and_then_200(
    monkeypatch, tmp_path
):
    import http.server
    import socket
    import threading

    service_path = Path(__file__).resolve().parents[1] / "worker-k3s" / "service.py"
    spec = importlib.util.spec_from_file_location("test_k3s_service_mod", service_path)
    assert spec and spec.loader

    fake_keys = tmp_path / "keys"
    fake_keys.mkdir()
    (fake_keys / "token").write_text("tok-100", encoding="utf-8")

    class _FakeServer:
        token = ""
        busy = False
        lock = threading.Lock()

    saved_keys = sys.modules.get("service")
    service_mod = importlib.util.module_from_spec(spec)
    monkeypatch.setenv("PODCAST_KEYS_DIR", str(fake_keys))
    # service.py lê KEYS = Path("/run/podcast") no import; fazemos patch após carregar se necessário
    # Como /run/podcast/token pode não existir, testamos o Handler diretamente com _FakeServer
    source = service_path.read_text(encoding="utf-8")
    ns: dict = {}
    # Executa apenas até a definição da classe Handler sem rodar o bloco de inicialização do token
    head = source.split("server = ThreadingHTTPServer", 1)[0]
    exec(compile(head, str(service_path), "exec"), ns)
    ns["server"] = _FakeServer()
    ns["server"].token = "tok-100"
    ns["ingest"] = lambda rfile, length: (
        json.loads(rfile.read(length).decode("utf-8")),
        tmp_path,
    )
    ns["execute"] = lambda payload, state, send: send({"event": "done", "ok": True})

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ns["Handler"])
    httpd.token = "tok-100"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        port = httpd.server_address[1]
        body = json.dumps({"action": "prepare", "recordingId": "r-100"}).encode("utf-8")
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            req_headers = (
                f"POST /job HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Authorization: Bearer tok-100\r\n"
                f"Expect: 100-continue\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"\r\n"
            ).encode("ascii")
            sock.sendall(req_headers)

            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                assert chunk
                buf += chunk
            first_head, rest = buf.split(b"\r\n\r\n", 1)
            assert first_head == b"HTTP/1.1 100 Continue"

            sock.sendall(body)
            chunks = [rest]
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
            final_resp = b"".join(chunks).decode("utf-8")
            assert final_resp.startswith("HTTP/1.0 200 OK\r\n")
            assert '{"event": "done", "ok": true}' in final_resp
    finally:
        httpd.shutdown()
        httpd.server_close()
        if saved_keys is not None:
            sys.modules["service"] = saved_keys


def test_transcribe_false_uploads_only_mp3_and_skips_whisper_and_llm(
    monkeypatch, tmp_path
):
    archive = _make_travelrpg_zip(
        tmp_path,
        {
            "pia_data/42-diogo.webm": b"a1",
            "pia-session.json": json.dumps({"source": "travelrpg-voice"}),
        },
    )
    work_dir = tmp_path / "work-plus"
    payload = _base_payload(
        archive,
        work_dir,
        track_files=[
            {
                "participantId": "42",
                "username": "Diogo",
                "role": "narrator",
                "character": "Mestre",
                "filename": "42-diogo.webm",
                "offsetMs": 0,
            }
        ],
        upload_urls={
            "mp3": "https://r2.example.test/upload/mp3?X-Amz-Signature=sec-mp3"
        },
    )
    payload["travelrpg"]["transcribe"] = False

    def fake_ffmpeg(self, args, descricao, duracao=None):
        out_path = Path(args[-1])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"RIFF-fake" if out_path.suffix == ".wav" else b"ID3-mp3")

    monkeypatch.setattr(travelrpg.TravelRPGAudioManager, "ffmpeg", fake_ffmpeg)
    monkeypatch.setattr(
        "podcast_automation.audioManager.edit_pauses",
        lambda source, duration, config, run_ffmpeg: (source, [[0.0, 20.0]]),
    )
    seen_stages: list[int] = []
    monkeypatch.setattr(travelrpg.ui_events, "stage", lambda idx: seen_stages.append(idx))

    def fail_factory(*_a, **_kw):
        raise AssertionError("Whisper/LLM não devem ser chamados com transcribe=false")

    http_session = _FakeHttpSession()
    result = travelrpg.prepare_travelrpg_session(
        payload,
        http_session=http_session,
        whisper_factory=fail_factory,
        summary_factory=fail_factory,
        duration_fn=lambda _files: 20.0,
    )
    assert result["status"] == "completed"
    assert seen_stages == [1, 2, 3, 8]
    assert list(result["artifacts"].keys()) == ["mp3"]
    assert len(http_session.calls) == 1
    assert result["episode"]["title"] == ""
    assert result["episode"]["summaryQuick"] == ""
    assert result["episode"]["summaryFull"] == ""
    assert result["episode"]["suggestions"] == []
    assert result["episode"]["durationSeconds"] == 20
    assert json.loads((work_dir / "state.json").read_text(encoding="utf-8")) == result

    # Título preenchido preservado em episode.title com transcribe=false
    work_dir_titled = tmp_path / "work-plus-titled"
    payload_titled = _base_payload(
        archive,
        work_dir_titled,
        track_files=[
            {
                "participantId": "42",
                "username": "Diogo",
                "role": "narrator",
                "character": "Mestre",
                "filename": "42-diogo.webm",
                "offsetMs": 0,
            }
        ],
        session_overrides={"title": "Sessão Épica"},
        upload_urls={
            "mp3": "https://r2.example.test/upload/mp3?X-Amz-Signature=sec-mp3"
        },
    )
    payload_titled["travelrpg"]["transcribe"] = False
    res_titled = travelrpg.prepare_travelrpg_session(
        payload_titled,
        http_session=_FakeHttpSession(),
        whisper_factory=fail_factory,
        summary_factory=fail_factory,
        duration_fn=lambda _files: 20.0,
    )
    assert res_titled["status"] == "completed"
    assert res_titled["episode"]["title"] == "Sessão Épica"
    assert list(res_titled["artifacts"].keys()) == ["mp3"]


def test_transcribe_validation_and_incompatible_upload_urls(tmp_path):
    archive = _make_travelrpg_zip(
        tmp_path,
        {"pia_data/42-diogo.webm": b"a1"},
    )
    track = [
        {
            "participantId": "42",
            "username": "Diogo",
            "role": "narrator",
            "character": "Mestre",
            "filename": "42-diogo.webm",
            "offsetMs": 0,
        }
    ]

    # 1) transcribe não booleano -> invalid_input
    for bad_value in ("false", 1, 0, []):
        p = _base_payload(archive, tmp_path / f"w-bad-{type(bad_value).__name__}", track_files=track)
        p["travelrpg"]["transcribe"] = bad_value
        res = resumable_worker.prepare_session(p)
        assert res["status"] == "failed" and res["code"] == "invalid_input"

    # 2) transcribe=false com 7 URLs (chave extra) -> invalid_input
    p_extra = _base_payload(archive, tmp_path / "w-extra", track_files=track)
    p_extra["travelrpg"]["transcribe"] = False
    res_extra = resumable_worker.prepare_session(p_extra)
    assert res_extra["status"] == "failed" and res_extra["code"] == "invalid_input"

    # 3) transcribe=false sem mp3 -> invalid_input
    p_no_mp3 = _base_payload(
        archive,
        tmp_path / "w-nomp3",
        track_files=track,
        upload_urls={"vtt": "https://r2.example.test/vtt"},
    )
    p_no_mp3["travelrpg"]["transcribe"] = False
    res_no_mp3 = resumable_worker.prepare_session(p_no_mp3)
    assert res_no_mp3["status"] == "failed" and res_no_mp3["code"] == "invalid_input"

    # 4) transcribe ausente (= true) só com mp3 -> invalid_input
    p_only_mp3 = _base_payload(
        archive,
        tmp_path / "w-onlymp3",
        track_files=track,
        upload_urls={"mp3": "https://r2.example.test/mp3"},
    )
    res_only_mp3 = resumable_worker.prepare_session(p_only_mp3)
    assert res_only_mp3["status"] == "failed" and res_only_mp3["code"] == "invalid_input"

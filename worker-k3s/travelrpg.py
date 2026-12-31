"""Pipeline TravelRPG para processamento de sessões de voz no worker PIA."""

from __future__ import annotations

import contextlib
import hashlib
import html
import json
import math
import os
import re
import shutil
import subprocess
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import requests

from . import (
    feedCache as feed_cache_mod,
    geradorResumoSessao as summary_mod,
    piaTranscription as transcription_mod,
    settings as settings_mod,
    transcritorWhisper as whisper_mod,
)
from .audioEditing import edit_pauses, map_time, save_timeline
from .audioManager import AudioManager
from .geradorResumoSessao import GeradorResumoSessao
def _find_repetition(rows: list[dict[str, Any]]) -> Any:
    return whisper_mod.find_repetition(rows)


def _repair_point_segments(
    rows: list[dict[str, Any]], max_end: float
) -> tuple[list[dict[str, Any]], Any]:
    return whisper_mod.repair_point_segments(rows, max_end)


from . import ui_events
from .transcritorWhisper import SegmentoFala, TranscritorWhisper

ALLOWED_AUDIO_EXTENSIONS = frozenset(
    {".webm", ".ogg", ".opus", ".wav", ".flac", ".mp3"}
)

ARTIFACT_ORDER = (
    "mp3",
    "vtt",
    "srt",
    "txt",
    "resumoJson",
    "transcriptJson",
    "transcriptHtml",
)

ARTIFACT_CONTENT_TYPES = {
    "mp3": "audio/mpeg",
    "vtt": "text/vtt; charset=utf-8",
    "srt": "text/plain; charset=utf-8",
    "txt": "text/plain; charset=utf-8",
    "resumoJson": "application/json",
    "transcriptJson": "application/json",
    "transcriptHtml": "text/html; charset=utf-8",
}

SECRET_FIELDS = frozenset(
    {
        "accessKeyId",
        "secretAccessKey",
        "sessionToken",
        "token",
        "apiKey",
        "password",
        "authorization",
    }
)


class TravelRPGError(RuntimeError):
    """Erro conhecido do pipeline TravelRPG devolvido como resultado estruturado."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _extract_secrets(payload: Any) -> tuple[str, ...]:
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "uploadUrls" and isinstance(value, dict):
                    for url in value.values():
                        if isinstance(url, str) and url.strip():
                            found.append(url.strip())
                elif key in SECRET_FIELDS and isinstance(value, str) and value.strip():
                    found.append(value.strip())
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return tuple(dict.fromkeys(found))


def sanitize_message(text: str, secrets: tuple[str, ...] = ()) -> str:
    cleaned = str(text or "Erro interno no worker.")
    for secret in secrets:
        if isinstance(secret, str) and len(secret) >= 4:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = re.sub(
        r"(?i)(bearer\s+|sk-[a-z0-9_-]+|AKIA[0-9A-Z]{16})([^\s\"']+)?",
        "[REDACTED]",
        cleaned,
    )
    cleaned = re.sub(
        r"https://[^\s\"']+\?[^\s\"']+",
        "[REDACTED_URL]",
        cleaned,
    )
    return cleaned.strip()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _emit_stage(
    emit: Callable[[dict[str, Any]], None],
    recording_id: str,
    stage_index: int,
) -> None:
    ui_events.stage(stage_index)


def _default_travelrpg_config(raw_config: Any) -> dict[str, Any]:
    config = raw_config if isinstance(raw_config, dict) else {}
    publication = {
        "brand": "TravelRPG",
        "language": "pt-BR",
        "genre": "Podcast",
        "website": "",
        "copyright": "",
        "comment": "",
        "unpublished_prefix": "nao-publicados",
        **(
            config.get("publication")
            if isinstance(config.get("publication"), dict)
            else {}
        ),
    }
    processing = {
        "minimum_session_seconds": 10,
        "duplicate_max_bytes": 100000,
        "duplicate_max_seconds": 3600,
        **(
            config.get("processing")
            if isinstance(config.get("processing"), dict)
            else {}
        ),
    }
    audio = {
        "remove_silence": True,
        "silence_threshold_db": -40,
        "minimum_silence_seconds": 1.5,
        "keep_silence_seconds": 0.6,
        "fade_seconds": 0.005,
        "compressor_threshold_db": -18,
        "compressor_ratio": 4,
        "compressor_attack_ms": 20,
        "compressor_release_ms": 200,
        "loudness_lufs": -16,
        "loudness_range": 11,
        "true_peak_db": -1.5,
        **(config.get("audio") if isinstance(config.get("audio"), dict) else {}),
    }
    outputs = {
        "resumo.json": True,
        "srt": True,
        "txt": True,
        "vtt": True,
        **(config.get("outputs") if isinstance(config.get("outputs"), dict) else {}),
        "mp3": True,
    }
    return {
        **config,
        "nomes_reais": (
            config.get("nomes_reais")
            if isinstance(config.get("nomes_reais"), dict)
            else {}
        ),
        "campaign_details": (
            config.get("campaign_details")
            if isinstance(config.get("campaign_details"), dict)
            else {}
        ),
        "publication": publication,
        "processing": processing,
        "audio": audio,
        "outputs": outputs,
        "discord_users": (
            config.get("discord_users")
            if isinstance(config.get("discord_users"), dict)
            else {}
        ),
    }


@contextlib.contextmanager
def scoped_travelrpg_config(config: dict[str, Any], work_dir: Path):
    """Isola configurações globais por execução do job TravelRPG."""
    has_checkpoint = hasattr(transcription_mod, "CHECKPOINT_ROOT")
    has_cache_dir = hasattr(feed_cache_mod, "BASE_DIR")
    checkpoint_root = getattr(transcription_mod, "CHECKPOINT_ROOT", None)
    cache_root = getattr(feed_cache_mod, "BASE_DIR", None)
    if has_checkpoint:
        transcription_mod.CHECKPOINT_ROOT = work_dir / "cache/transcription-responses"
    if has_cache_dir:
        feed_cache_mod.BASE_DIR = work_dir

    if hasattr(settings_mod, "account_config"):
        try:
            with settings_mod.account_config(config):
                yield
        finally:
            if has_checkpoint:
                transcription_mod.CHECKPOINT_ROOT = checkpoint_root
            if has_cache_dir:
                feed_cache_mod.BASE_DIR = cache_root
        return

    from . import audioManager as audio_manager_mod

    outputs = dict(config.get("outputs") or {})
    patched: list[tuple[Any, str, Any]] = []
    for mod in (settings_mod, audio_manager_mod, summary_mod, whisper_mod):
        if hasattr(mod, "get_config"):
            patched.append((mod, "get_config", getattr(mod, "get_config")))
            setattr(mod, "get_config", lambda cfg=config: cfg)
        if hasattr(mod, "output_formats"):
            patched.append((mod, "output_formats", getattr(mod, "output_formats")))
            setattr(mod, "output_formats", lambda out=outputs: dict(out))
    try:
        yield
    finally:
        for mod, attr, original in reversed(patched):
            setattr(mod, attr, original)
        if has_checkpoint:
            transcription_mod.CHECKPOINT_ROOT = checkpoint_root
        if has_cache_dir:
            feed_cache_mod.BASE_DIR = cache_root


def _safe_extract_zip(archive: Path, destination: Path) -> Path:
    if destination.is_dir() and any(destination.iterdir()):
        return destination
    temporary = destination.with_suffix(".partial")
    if temporary.exists():
        shutil.rmtree(temporary)
    temporary.mkdir(parents=True)
    dest_root = temporary.resolve()
    try:
        with zipfile.ZipFile(archive, "r") as zf:
            for member in zf.infolist():
                target = (temporary / member.filename).resolve()
                if not target.is_relative_to(dest_root):
                    raise TravelRPGError(
                        "invalid_input",
                        "O arquivo ZIP contém um caminho fora da pasta de trabalho.",
                    )
            zf.extractall(temporary)
    except zipfile.BadZipFile as exc:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)
        raise TravelRPGError(
            "invalid_input", "Arquivo ZIP da gravação inválido ou corrompido."
        ) from exc
    temporary.replace(destination)
    return destination


def _validate_upload_urls(
    upload_urls: Any, *, expected_keys: tuple[str, ...] = ARTIFACT_ORDER
) -> dict[str, str]:
    if not isinstance(upload_urls, dict):
        raise TravelRPGError(
            "invalid_input", "Informe uploadUrls válido para os artefatos TravelRPG."
        )
    expected_set = set(expected_keys)
    provided_set = set(upload_urls.keys())
    if provided_set != expected_set:
        missing = sorted(expected_set - provided_set)
        extra = sorted(provided_set - expected_set)
        if missing:
            raise TravelRPGError(
                "invalid_input",
                f"URL de upload ausente para o artefato: {missing[0]}.",
            )
        raise TravelRPGError(
            "invalid_input",
            f"Chave inesperada em uploadUrls: {extra[0]}.",
        )
    validated: dict[str, str] = {}
    for key in expected_keys:
        raw_url = upload_urls.get(key)
        if not isinstance(raw_url, str) or not raw_url.strip():
            raise TravelRPGError(
                "invalid_input", f"URL de upload ausente para o artefato: {key}."
            )
        url = raw_url.strip()
        parsed = urlsplit(url)
        if parsed.scheme.lower() != "https" or not parsed.netloc:
            raise TravelRPGError(
                "invalid_input",
                f"URL de upload inválida para {key}: apenas HTTPS é permitido.",
            )
        validated[key] = url
    return validated


def decode_audio_duration(path: str | Path) -> float:
    """Obtém a duração real do áudio via decodificação FFmpeg (suporta .webm sem cabeçalho)."""
    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-i",
            str(path),
            "-vn",
            "-f",
            "null",
            "-progress",
            "pipe:1",
            "-nostats",
            "-",
        ],
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        text=True,
        check=True,
    )
    duration = 0.0
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if line.startswith(("out_time_us=", "out_time_ms=")):
            raw_val = line.split("=", 1)[1].strip()
            if raw_val and raw_val != "N/A":
                try:
                    duration = max(duration, int(raw_val) / 1_000_000.0)
                except ValueError:
                    pass
    if duration > 0.0:
        return duration
    for match in re.finditer(
        r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", result.stderr or ""
    ):
        h, m, s = int(match.group(1)), int(match.group(2)), float(match.group(3))
        duration = max(duration, h * 3600 + m * 60 + s)
    return duration


def _find_data_dir(extracted_dir: Path) -> Path:
    pia_data = extracted_dir / "pia_data"
    if pia_data.is_dir():
        return pia_data
    candidates = [
        item
        for item in extracted_dir.iterdir()
        if item.is_dir() and item.name.endswith("_data")
    ]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise TravelRPGError(
            "invalid_input",
            "O pacote ZIP contém múltiplas pastas de dados de áudio.",
        )
    raise TravelRPGError(
        "invalid_input",
        "Pasta pia_data/ não encontrada no arquivo ZIP.",
    )


def _validate_and_collect_tracks(
    extracted_dir: Path, travelrpg: dict[str, Any]
) -> dict[str, Any]:
    data_dir = _find_data_dir(extracted_dir)
    data_root = data_dir.resolve()

    session_file = extracted_dir / "pia-session.json"
    file_metadata: dict[str, Any] = {}
    if session_file.is_file():
        try:
            loaded = json.loads(session_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TravelRPGError(
                "invalid_input", "Arquivo pia-session.json inválido."
            ) from exc
        if isinstance(loaded, dict):
            file_metadata = loaded

    payload_metadata = travelrpg.get("metadata")
    if payload_metadata is not None and not isinstance(payload_metadata, dict):
        raise TravelRPGError(
            "invalid_input", "Campo travelrpg.metadata deve ser um objeto JSON."
        )
    metadata = payload_metadata if isinstance(payload_metadata, dict) else file_metadata
    if not metadata:
        raise TravelRPGError(
            "invalid_input", "Metadados das faixas ausentes no job TravelRPG."
        )

    source = metadata.get("source") or file_metadata.get("source")
    if source != "travelrpg-voice":
        raise TravelRPGError(
            "invalid_input",
            f"Origem de gravação inválida para TravelRPG: {source!r}.",
        )

    track_files = metadata.get("trackFiles")
    if not isinstance(track_files, list) or not track_files:
        raise TravelRPGError(
            "invalid_input", "Lista trackFiles ausente ou vazia nos metadados."
        )

    usernames_map = (
        metadata.get("usernames")
        if isinstance(metadata.get("usernames"), dict)
        else {}
    )
    members_map = (
        metadata.get("members") if isinstance(metadata.get("members"), dict) else {}
    )

    seen_filenames: set[str] = set()
    tracks: list[dict[str, Any]] = []
    participants_by_id: dict[str, dict[str, str]] = {}

    for entry in track_files:
        if not isinstance(entry, dict):
            raise TravelRPGError(
                "invalid_input", "Entrada inválida em trackFiles."
            )
        participant_id = str(entry.get("participantId") or "").strip()
        if not participant_id:
            raise TravelRPGError(
                "invalid_input", "participantId ausente em trackFiles."
            )

        raw_filename = entry.get("filename")
        if not isinstance(raw_filename, str) or not raw_filename.strip():
            raise TravelRPGError(
                "invalid_input", "filename ausente em trackFiles."
            )
        filename = raw_filename.strip()
        if (
            "/" in filename
            or "\\" in filename
            or filename in (".", "..")
            or ".." in Path(filename).parts
        ):
            raise TravelRPGError(
                "invalid_input", f"Nome de arquivo inválido em trackFiles: {filename}"
            )
        ext = Path(filename).suffix.lower()
        if ext not in ALLOWED_AUDIO_EXTENSIONS:
            raise TravelRPGError(
                "invalid_input",
                f"Extensão de áudio não suportada para {filename}: {ext or '(sem extensão)'}.",
            )
        if filename in seen_filenames:
            raise TravelRPGError(
                "invalid_input", f"Arquivo duplicado em trackFiles: {filename}."
            )
        seen_filenames.add(filename)

        file_path = (data_dir / filename).resolve()
        if not file_path.is_relative_to(data_root) or not file_path.is_file():
            raise TravelRPGError(
                "invalid_input",
                f"Faixa declarada não encontrada no pacote: {filename}.",
            )

        raw_offset = entry.get("offsetMs", 0)
        if raw_offset is None:
            raw_offset = 0
        if (
            isinstance(raw_offset, bool)
            or not isinstance(raw_offset, (int, float))
            or not math.isfinite(float(raw_offset))
            or float(raw_offset) < 0
        ):
            raise TravelRPGError(
                "invalid_input",
                f"offsetMs inválido para o arquivo {filename}.",
            )
        offset_ms = int(round(float(raw_offset)))

        member_info = (
            members_map.get(participant_id)
            if isinstance(members_map.get(participant_id), dict)
            else {}
        )
        username = str(
            entry.get("username")
            or usernames_map.get(participant_id)
            or participant_id
        ).strip()
        role = str(
            entry.get("role") or member_info.get("role") or "player"
        ).strip().lower()
        character = str(
            entry.get("character") or member_info.get("character") or ""
        ).strip()

        if participant_id not in participants_by_id:
            participants_by_id[participant_id] = {
                "participantId": participant_id,
                "username": username,
                "character": character,
                "role": role,
            }

        tracks.append(
            {
                "participantId": participant_id,
                "username": username,
                "role": role,
                "character": character,
                "filename": filename,
                "path": str(file_path),
                "offsetMs": offset_ms,
                "offsetSeconds": offset_ms / 1000.0,
            }
        )

    return {
        "data_dir": str(data_dir),
        "tracks": tracks,
        "participants_by_id": participants_by_id,
    }


def _parse_session_date(started_at: Any) -> str:
    if isinstance(started_at, str) and started_at.strip():
        text = started_at.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(text).date().isoformat()
        except ValueError:
            pass
    return datetime.now(timezone.utc).date().isoformat()


def _speaker_label(participant: dict[str, str]) -> str:
    character = str(participant.get("character") or "").strip()
    username = str(participant.get("username") or "").strip()
    return character or username or str(participant.get("participantId") or "Participante")


class TravelRPGAudioManager(AudioManager):
    """Subclasse de AudioManager para sessões TravelRPG sem S3 nem suposição de cabeçalho."""

    def __init__(
        self,
        name: str,
        pasta_extraida: str,
        travelrpg_payload: dict[str, Any],
        track_bundle: dict[str, Any],
        *,
        duration_fn: Callable[[list[str]], float] | None = None,
    ):
        self.name = name
        self.pasta_extraida = str(pasta_extraida)
        self.diretorio_dados = track_bundle["data_dir"]
        self.object_storage_manager = None
        self.recording_metadata = dict(travelrpg_payload.get("metadata") or {})
        self.NomesReais = {}
        self.PersonagensDoJogo = {}
        self.tracks = list(track_bundle["tracks"])
        self.participants_by_id = dict(track_bundle["participants_by_id"])
        self._duration_fn = duration_fn

        self.arquivos_participantes = [t["path"] for t in self.tracks]
        self.offsets_ms_por_arquivo = {t["path"]: t["offsetMs"] for t in self.tracks}
        self.offsets_por_arquivo = {
            t["path"]: t["offsetSeconds"] for t in self.tracks
        }

        grupos: dict[str, list[str]] = {}
        for track in self.tracks:
            grupos.setdefault(track["participantId"], []).append(track["path"])
        self.grupos_transcricao = grupos

        self.speaker_by_participant = {
            pid: _speaker_label(info) for pid, info in self.participants_by_id.items()
        }

        room = (
            travelrpg_payload.get("room")
            if isinstance(travelrpg_payload.get("room"), dict)
            else {}
        )
        session_cfg = (
            travelrpg_payload.get("session")
            if isinstance(travelrpg_payload.get("session"), dict)
            else {}
        )

        self.campanha = str(room.get("name") or "").strip() or "TravelRPG"
        self.session = int(session_cfg.get("season") or 1)
        self.episode = int(session_cfg.get("episode") or 1)
        self.rss = None

        narrators = [
            info
            for info in self.participants_by_id.values()
            if info.get("role") == "narrator"
        ]
        if narrators:
            self.narrador = _speaker_label(narrators[0])
        else:
            narrator_cfg = (
                session_cfg.get("narrator")
                if isinstance(session_cfg.get("narrator"), dict)
                else {}
            )
            self.narrador = (
                str(narrator_cfg.get("nick") or "").strip() or "Narrador"
            )

        self.jogadores = [
            info["username"]
            for info in self.participants_by_id.values()
            if info.get("role") != "narrator"
        ]
        self.personagens = [
            _speaker_label(info)
            for info in self.participants_by_id.values()
            if info.get("role") != "narrator"
        ]
        self.ouvintes = []

        self.dataJogo = _parse_session_date(session_cfg.get("startedAt"))
        self.ano, self.mes, self.dia = self.dataJogo.split("-")
        self.audio_mix_path = None
        self.audio_path = None
        self.edit_timeline = []
        self.session_duration = 0.0

    @staticmethod
    def obter_duracao_audio(files: list[str] | None = None) -> float:
        maior = 0.0
        for arquivo in files or ():
            maior = max(maior, decode_audio_duration(arquivo))
        return maior

    def _measure_file(self, path: str) -> float:
        if self._duration_fn is not None:
            return float(self._duration_fn([path]))
        return decode_audio_duration(path)

    def compute_session_duration(self) -> float:
        total = 0.0
        for track in self.tracks:
            dur = self._measure_file(track["path"])
            total = max(total, track["offsetSeconds"] + dur)
        self.session_duration = total
        return total

    def baixar_cover_se_existir(self) -> str | None:
        return None

    def obter_temporada_episodio(self) -> tuple[int, int]:
        return self.session, self.episode

    def mix(self):
        self.audio_mix_path = os.path.join(
            self.pasta_extraida,
            f"{self.dataJogo} - S{self.session:02d}E{self.episode:02d} - {self.nome_seguro(self.campanha)}.mix.wav",
        )
        if os.path.exists(self.audio_mix_path):
            return self.audio_mix_path

        args: list[str] = []
        filter_parts: list[str] = []
        labels: list[str] = []
        for idx, arquivo in enumerate(self.arquivos_participantes):
            args.extend(["-i", arquivo])
            offset_ms = self.offsets_ms_por_arquivo.get(arquivo, 0)
            label = f"[a{idx}]"
            if offset_ms > 0:
                filter_parts.append(f"[{idx}:a]adelay={offset_ms}:all=1{label}")
            else:
                filter_parts.append(f"[{idx}:a]anull{label}")
            labels.append(label)

        n_inputs = len(self.arquivos_participantes)
        filter_parts.append(
            f"{''.join(labels)}amix=inputs={n_inputs}:normalize=1[mix]"
        )
        args.extend(
            [
                "-filter_complex",
                ";".join(filter_parts),
                "-map",
                "[mix]",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                self.audio_mix_path,
            ]
        )

        duracao = self.session_duration or self.compute_session_duration()
        self.ffmpeg(args, "Mixando", duracao=duracao)
        return self.audio_mix_path

    def build(self):
        self.audio_path = os.path.join(
            self.pasta_extraida,
            f"{self.dataJogo} - S{self.session:02d}E{self.episode:02d} - {self.nome_seguro(self.campanha)}.mp3",
        )
        timeline_path = self.audio_path + ".timeline.json"
        if os.path.exists(self.audio_path):
            if not os.path.isfile(timeline_path):
                raise RuntimeError(
                    "Áudio final sem mapa de edição: mova o MP3 antigo para um backup e processe novamente para sincronizar legendas."
                )
            self.edit_timeline = json.loads(
                Path(timeline_path).read_text(encoding="utf-8")
            )
            return self.audio_path

        settings = settings_mod.get_config()["audio"]
        duration = self._measure_file(self.audio_mix_path)
        from . import audioManager as audio_manager_mod

        edited_source, self.edit_timeline = audio_manager_mod.edit_pauses(
            self.audio_mix_path, duration, settings, self.ffmpeg
        )
        cadeia_filtros = (
            f"acompressor=threshold={settings['compressor_threshold_db']}dB:ratio={settings['compressor_ratio']}:"
            f"attack={settings['compressor_attack_ms']}:release={settings['compressor_release_ms']},"
            f"loudnorm=I={settings['loudness_lufs']}:LRA={settings['loudness_range']}:TP={settings['true_peak_db']}"
        )
        publication = settings_mod.get_config()["publication"]
        artistas = "/".join(self.personagens) if self.personagens else self.narrador

        args = [
            "-i",
            str(edited_source),
            "-af",
            cadeia_filtros,
            "-c:a",
            "libmp3lame",
            "-q:a",
            "2",
            "-metadata",
            f"title={self.campanha}",
            "-metadata",
            f"track={self.episode}",
            "-metadata",
            f"discnumber={self.session}",
            "-metadata",
            f"artist={artistas}",
            "-metadata",
            f"album=S{self.session:02d} {self.campanha}",
            "-metadata",
            f"albumartist={self.campanha}",
            "-metadata",
            f"genre={publication['genre']}",
            "-metadata",
            f"date={self.dataJogo}",
            "-metadata",
            f"year={self.ano}",
            "-metadata",
            f"composer={publication['brand']}",
            "-metadata",
            f"encoded_by={publication['website']}",
            "-metadata",
            f"copyright={publication['copyright']} {self.ano}",
            "-metadata",
            f"language={publication['language']}",
            "-metadata",
            "publisher=TravelRPG",
            "-metadata",
            f"organization={publication['brand']}",
            "-metadata",
            f"comment={publication['comment']}",
            self.audio_path,
        ]
        self.ffmpeg(
            args,
            "Compilando",
            duracao=self._measure_file(str(edited_source)),
        )
        save_timeline(timeline_path, self.edit_timeline)
        if str(edited_source) != str(self.audio_mix_path):
            Path(edited_source).unlink(missing_ok=True)
        return self.audio_path


class TravelRPGWhisper(TranscritorWhisper):
    """Subclasse de TranscritorWhisper para agrupar por participantId e somar offsetMs antes de map_time."""

    def carregar_pasta(self, item: dict) -> None:
        super().carregar_pasta(item)
        self.offsets_por_arquivo: dict[str, float] = dict(
            item.get("offsets_por_arquivo") or {}
        )
        self.speaker_by_participant: dict[str, str] = dict(
            item.get("speaker_by_participant") or {}
        )
        self._duration_fn = item.get("duration_fn")
        self.transcript_segments: list[dict[str, Any]] = []

    def _measure_file(self, path: str) -> float:
        if self._duration_fn is not None:
            return float(self._duration_fn([path]))
        return decode_audio_duration(path)

    def processar_participantes(self):
        grupos_pendentes = []
        for participant_id, arquivos in self.grupos_transcricao.items():
            caminho_saida = self.json_paths[participant_id]
            if os.path.isfile(caminho_saida):
                try:
                    with open(caminho_saida, encoding="utf-8") as cached:
                        rows = json.load(cached)
                    if not isinstance(rows, list):
                        raise ValueError("Cache inválido.")
                    if any(
                        not isinstance(row.get("texto"), str)
                        or not all(
                            isinstance(row.get(key), (int, float))
                            and math.isfinite(row[key])
                            for key in ("inicio", "fim")
                        )
                        or row["inicio"] < 0
                        or row["fim"] < row["inicio"]
                        for row in rows
                    ):
                        raise ValueError("Cache sem timestamps válidos.")
                    certificate = Path(caminho_saida).with_suffix(
                        ".stt-validated.json"
                    )
                    digest = hashlib.sha256(
                        Path(caminho_saida).read_bytes()
                    ).hexdigest()
                    verified = (
                        json.loads(certificate.read_text(encoding="utf-8"))
                        if certificate.exists()
                        else {}
                    )
                    healthy = (
                        verified.get("version") == 2
                        and verified.get("sha256") == digest
                    ) or not _find_repetition(
                        [
                            {
                                "start": row["inicio"],
                                "end": row["fim"],
                                "text": row["texto"],
                            }
                            for row in rows
                        ]
                    )
                    if healthy:
                        continue
                except (ValueError, KeyError, TypeError, AttributeError):
                    pass
                self.cache_rebuilt = True
            grupos_pendentes.append((arquivos, participant_id, caminho_saida))

        if not grupos_pendentes:
            return

        self.carregar_modelo()
        total_files = sum(len(files) for files in self.grupos_transcricao.values())
        completed_files = total_files - sum(
            len(group[0]) for group in grupos_pendentes
        )

        for arquivos, participant_id, caminho_saida in grupos_pendentes:
            resultado: list[SegmentoFala] = []
            speaker = self.speaker_by_participant.get(
                participant_id, participant_id
            )
            for caminho_arquivo in arquivos:
                duracao_arquivo = self._measure_file(caminho_arquivo)
                offset_s = float(self.offsets_por_arquivo.get(caminho_arquivo, 0.0))
                self.pia.progress_context = {
                    "total": total_files,
                    "completed": completed_files,
                    "label": "Transcrever",
                }
                segmentos = self.pia.transcribe(caminho_arquivo, duracao_arquivo)
                for seg in segmentos:
                    texto_limpo = str(seg.text or "").strip()
                    if texto_limpo:
                        resultado.append(
                            SegmentoFala(
                                inicio=float(seg.start) + offset_s,
                                fim=float(seg.end) + offset_s,
                                autor=speaker,
                                texto=texto_limpo,
                            )
                        )
                completed_files += 1
                from .ui_events import emit

                emit(
                    "progress",
                    state="completed",
                    label="Transcrever",
                    processed=duracao_arquivo,
                    duration=duracao_arquivo,
                    percent=100,
                    total=total_files,
                    completed=completed_files,
                    speed=getattr(self.pia, "last_speed", 0),
                )

            resultado.sort(key=lambda segmento: (segmento.inicio, segmento.fim))
            unicos: list[SegmentoFala] = []
            vistos: set[tuple[float, float, str]] = set()
            for segmento in resultado:
                chave = (
                    round(segmento.inicio, 3),
                    round(segmento.fim, 3),
                    segmento.texto,
                )
                if chave not in vistos:
                    vistos.add(chave)
                    unicos.append(segmento)

            temporary = Path(caminho_saida).with_suffix(".json.tmp")
            with temporary.open("w", encoding="utf-8") as f:
                json.dump(
                    [seg.__dict__ for seg in unicos],
                    f,
                    ensure_ascii=False,
                    indent=2,
                )
            temporary.replace(caminho_saida)

            certificate = Path(caminho_saida).with_suffix(".stt-validated.json")
            _atomic_write_json(
                certificate,
                {
                    "version": 2,
                    "sha256": hashlib.sha256(
                        Path(caminho_saida).read_bytes()
                    ).hexdigest(),
                },
            )

    def ler_segmentos(self) -> list[SegmentoFala]:
        self.segmentos = []
        self.transcript_segments = []
        for participant_id, caminho_arquivo in self.json_paths.items():
            if not os.path.isfile(caminho_arquivo):
                continue
            with open(caminho_arquivo, encoding="utf-8") as f:
                dados = json.load(f)
            rows = sorted(
                [
                    {
                        **item,
                        "start": float(item.get("inicio", 0)),
                        "end": float(item.get("fim", item.get("inicio", 0))),
                    }
                    for item in dados
                ],
                key=lambda row: row["start"],
            )
            rows, _ = _repair_point_segments(
                rows, max((row["end"] for row in rows), default=0)
            )
            speaker = self.speaker_by_participant.get(
                participant_id, participant_id
            )
            for item in rows:
                inicio = item["start"]
                fim = item["end"]
                if self.edit_timeline:
                    inicio = map_time(inicio, self.edit_timeline)
                    fim = map_time(fim, self.edit_timeline)
                    if fim <= inicio:
                        continue
                texto = str(item.get("texto") or "").strip()
                if not texto:
                    continue
                self.segmentos.append(SegmentoFala(inicio, fim, speaker, texto))
                start_ms = int(round(inicio * 1000))
                end_ms = int(round(fim * 1000))
                if end_ms > start_ms:
                    self.transcript_segments.append(
                        {
                            "startMs": start_ms,
                            "endMs": end_ms,
                            "participantId": str(participant_id),
                            "speaker": str(speaker),
                            "text": texto,
                        }
                    )
        self.segmentos.sort(key=lambda x: (x.inicio, x.fim))
        self.transcript_segments.sort(key=lambda x: (x["startMs"], x["endMs"]))
        return self.segmentos


class TravelRPGSummaryGenerator(GeradorResumoSessao):
    """Subclasse de GeradorResumoSessao que usa previousTitles sem consultar S3."""

    def __init__(
        self,
        *,
        campanha: str,
        narrador: str,
        personagens: list[str],
        jogadores: list[str],
        ouvintes: list[str],
        roteiro_path: str,
        previous_titles: list[str] | None = None,
        max_tentativas: int = 6,
    ):
        super().__init__(
            campanha=campanha,
            narrador=narrador,
            personagens=personagens,
            jogadores=jogadores,
            ouvintes=ouvintes,
            roteiro_path=roteiro_path,
            obj_storage=None,
            rss_key=None,
            max_tentativas=max_tentativas,
        )
        self.previous_titles = [
            str(t).strip() for t in (previous_titles or []) if str(t).strip()
        ]

    def carregar_nomes_sessoes_anteriores(self) -> list[str]:
        return list(self.previous_titles)


def _normalize_suggestions(
    candidates: list[str],
    *,
    initial_title: str,
    limit: int,
    fallback_title: str,
) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in [initial_title, *candidates, fallback_title]:
        value = str(raw or "").strip()
        if value and value not in seen:
            seen.add(value)
            ordered.append(value)
        if len(ordered) >= limit:
            break
    return ordered


def _format_ms_timestamp(ms: int) -> str:
    total_seconds = max(0, int(ms) // 1000)
    h = total_seconds // 3600
    m = (total_seconds % 3600) // 60
    s = total_seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def render_transcript_html(
    *,
    title: str,
    campaign: str,
    season: int,
    episode: int,
    participants: list[dict[str, str]],
    summary_quick: str,
    summary_full: str,
    segments: list[dict[str, Any]],
) -> str:
    """Renderiza página HTML auto-contida com todo texto externo escapado."""
    esc = lambda value: html.escape(str(value or ""), quote=True)
    safe_title = esc(title)
    safe_campaign = esc(campaign)
    safe_quick = esc(summary_quick)
    safe_full = esc(summary_full)

    participant_items = "".join(
        f"<li><strong>{esc(_speaker_label(p))}</strong>"
        + (f" ({esc(p.get('username'))})" if p.get("character") else "")
        + f" — {esc(p.get('role') or 'player')}</li>"
        for p in participants
    )

    segment_rows = "".join(
        f'<article class="segment">'
        f'<header><span class="time">[{esc(_format_ms_timestamp(seg["startMs"]))}]</span> '
        f'<strong class="speaker">{esc(seg.get("speaker") or seg.get("participantId"))}</strong></header>'
        f'<p class="text">{esc(seg.get("text"))}</p>'
        f"</article>"
        for seg in segments
    )

    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{safe_title} · {safe_campaign}</title>
<style>
body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 860px; margin: 2rem auto; padding: 0 1rem; line-height: 1.6; color: #18181b; background: #fafafa; }}
header.page {{ border-bottom: 1px solid #e4e4e7; padding-bottom: 1rem; margin-bottom: 1.5rem; }}
.meta {{ color: #52525b; font-size: 0.9rem; }}
.summary, .participants, .transcript {{ background: #fff; border: 1px solid #e4e4e7; border-radius: 8px; padding: 1rem 1.25rem; margin-bottom: 1.25rem; }}
.segment {{ padding: 0.5rem 0; border-bottom: 1px solid #f4f4f5; }}
.segment:last-child {{ border-bottom: none; }}
.time {{ color: #71717a; font-family: monospace; font-size: 0.85rem; }}
.text {{ margin: 0.25rem 0 0; white-space: pre-wrap; }}
</style>
</head>
<body>
<header class="page">
  <div class="meta">{safe_campaign} · S{int(season):02d}E{int(episode):02d}</div>
  <h1>{safe_title}</h1>
</header>
<section class="summary">
  <h2>Resumo</h2>
  <p><strong>{safe_quick}</strong></p>
  <p style="white-space: pre-wrap;">{safe_full}</p>
</section>
<section class="participants">
  <h2>Participantes</h2>
  <ul>{participant_items}</ul>
</section>
<section class="transcript">
  <h2>Transcrição</h2>
  {segment_rows or "<p>Nenhum segmento transcrito.</p>"}
</section>
</body>
</html>
"""


def _sha256_and_size(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def upload_artifact_streaming(
    url: str,
    file_path: Path,
    content_type: str,
    *,
    http_session: Any = None,
    max_attempts: int = 3,
    retry_delay: float = 0.5,
) -> dict[str, Any]:
    """Envia artefato via PUT em fluxo com até 3 tentativas, apenas HTTPS, sem redirecionamentos."""
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise TravelRPGError(
            "invalid_input", "URL de upload inválida: apenas HTTPS é permitido."
        )

    sha256_hex, total_bytes = _sha256_and_size(file_path)
    requester = http_session or requests
    last_error = "Falha ao enviar artefato."

    for attempt in range(1, max_attempts + 1):
        try:
            headers = {
                "Content-Type": content_type,
                "Content-Length": str(total_bytes),
            }
            if total_bytes == 0:
                response = requester.put(
                    url,
                    data=b"",
                    headers=headers,
                    allow_redirects=False,
                    timeout=(15, 300),
                )
            else:
                with file_path.open("rb") as fp:
                    response = requester.put(
                        url,
                        data=fp,
                        headers=headers,
                        allow_redirects=False,
                        timeout=(15, 300),
                    )
            status = int(getattr(response, "status_code", 0))
            if 200 <= status < 300:
                return {
                    "uploaded": True,
                    "bytes": total_bytes,
                    "contentType": content_type,
                    "sha256": sha256_hex,
                }
            if 300 <= status < 400:
                raise TravelRPGError(
                    "upload_failed",
                    f"Redirecionamento bloqueado no upload (HTTP {status}).",
                )
            last_error = f"Falha no upload (HTTP {status})."
            if 400 <= status < 500 and status != 429:
                raise TravelRPGError("upload_failed", last_error)
        except TravelRPGError:
            raise
        except requests.RequestException as exc:
            last_error = f"Erro de rede no upload: {type(exc).__name__}."
        except Exception as exc:
            last_error = f"Erro inesperado no upload: {type(exc).__name__}."

        if attempt < max_attempts and retry_delay > 0:
            time.sleep(retry_delay * attempt)

    raise TravelRPGError("upload_failed", last_error)


def _update_mp3_title(mp3_path: Path, title: str) -> None:
    if not title or not mp3_path.is_file():
        return
    try:
        from mutagen.easyid3 import EasyID3
        from mutagen.id3 import ID3NoHeaderError

        try:
            tags = EasyID3(str(mp3_path))
        except ID3NoHeaderError:
            tags = EasyID3()
        tags["title"] = title
        tags.save(str(mp3_path))
    except Exception:
        pass


def prepare_travelrpg_session(
    payload: dict[str, Any],
    *,
    emit: Callable[[dict[str, Any]], None] = lambda _event: None,
    audio_factory: Any = None,
    whisper_factory: Any = None,
    summary_factory: Any = None,
    duration_fn: Callable[[list[str]], float] | None = None,
    http_session: Any = None,
) -> dict[str, Any]:
    """Executa o pipeline completo TravelRPG e devolve resultado estruturado (sem lançar exceções)."""
    recording_id = str(payload.get("recordingId") or "").strip()
    work_dir_raw = str(payload.get("workDir") or "").strip()
    secrets = _extract_secrets(payload)
    state_path = Path(work_dir_raw) / "state.json" if work_dir_raw else None

    def _fail(code: str, message: str) -> dict[str, Any]:
        result = {
            "status": "failed",
            "recordingId": recording_id,
            "code": code,
            "message": sanitize_message(message, secrets),
        }
        if state_path is not None:
            try:
                _atomic_write_json(state_path, result)
            except Exception:
                pass
        return result

    try:
        if state_path is not None:
            _atomic_write_json(
                state_path,
                {"status": "processing", "recordingId": recording_id},
            )

        archive_raw = str(payload.get("archive") or "").strip()
        travelrpg = payload.get("travelrpg")
        if not recording_id or not archive_raw or not work_dir_raw:
            raise TravelRPGError(
                "invalid_input",
                "Informe recordingId, archive e workDir para prepare.",
            )
        if not isinstance(travelrpg, dict):
            raise TravelRPGError(
                "invalid_input", "Bloco travelrpg inválido no payload."
            )

        archive = Path(archive_raw)
        if not archive.is_file():
            raise TravelRPGError(
                "invalid_input",
                f"Arquivo da gravação não encontrado: {archive.name}",
            )

        raw_transcribe = travelrpg.get("transcribe")
        if raw_transcribe is None:
            transcribe = True
        elif isinstance(raw_transcribe, bool):
            transcribe = raw_transcribe
        else:
            raise TravelRPGError(
                "invalid_input",
                "Campo travelrpg.transcribe deve ser booleano.",
            )

        expected_artifacts = ARTIFACT_ORDER if transcribe else ("mp3",)
        upload_urls = _validate_upload_urls(
            travelrpg.get("uploadUrls"), expected_keys=expected_artifacts
        )
        work_dir = Path(work_dir_raw)
        work_dir.mkdir(parents=True, exist_ok=True)
        state_path = work_dir / "state.json"

        account = payload.get("account")
        raw_config = account.get("config") if isinstance(account, dict) else {}
        config = _default_travelrpg_config(raw_config)

        session_cfg = (
            travelrpg.get("session")
            if isinstance(travelrpg.get("session"), dict)
            else {}
        )
        raw_min_seconds = session_cfg.get("minimumSessionSeconds")
        if raw_min_seconds is None:
            raw_min_seconds = config["processing"].get(
                "minimum_session_seconds", 10
            )
        min_seconds = float(raw_min_seconds)

        with scoped_travelrpg_config(config, work_dir):
            _emit_stage(emit, recording_id, 1)
            extracted_dir = _safe_extract_zip(archive, work_dir / "extracted")
            track_bundle = _validate_and_collect_tracks(extracted_dir, travelrpg)

            if audio_factory is not None:
                audio = audio_factory(
                    archive.name,
                    str(extracted_dir),
                    travelrpg,
                    track_bundle,
                    duration_fn=duration_fn,
                )
            else:
                audio = TravelRPGAudioManager(
                    archive.name,
                    str(extracted_dir),
                    travelrpg,
                    track_bundle,
                    duration_fn=duration_fn,
                )

            if hasattr(audio, "compute_session_duration"):
                duracao = float(audio.compute_session_duration())
            elif duration_fn is not None:
                duracao = float(duration_fn(audio.arquivos_participantes))
            else:
                duracao = float(
                    audio.obter_duracao_audio(audio.arquivos_participantes)
                )

            if duracao < min_seconds:
                skipped_result = {
                    "status": "skipped",
                    "recordingId": recording_id,
                    "code": "below_minimum_duration",
                    "message": "Sessão abaixo da duração mínima configurada.",
                }
                _atomic_write_json(state_path, skipped_result)
                return skipped_result

            _emit_stage(emit, recording_id, 2)
            mix_path = audio.mix()
            _emit_stage(emit, recording_id, 3)
            audio_path = Path(audio.build())

            item: dict[str, Any] = {
                "name": archive.name,
                "pasta_extraida": str(extracted_dir),
                "mix_path": str(mix_path),
                "audio_path": str(audio_path),
                "edit_timeline": getattr(audio, "edit_timeline", []),
                "arquivos_participantes": getattr(
                    audio, "arquivos_participantes", []
                ),
                "grupos_transcricao": getattr(audio, "grupos_transcricao", {}),
                "offsets_por_arquivo": getattr(audio, "offsets_por_arquivo", {}),
                "speaker_by_participant": getattr(
                    audio, "speaker_by_participant", {}
                ),
                "duration_fn": duration_fn,
                "campanha": audio.campanha,
                "narrador": audio.narrador,
                "personagens": list(audio.personagens),
                "jogadores": list(audio.jogadores),
                "season": int(audio.session),
                "episode": int(audio.episode),
                "ouvintes": list(getattr(audio, "ouvintes", []) or []),
                "rss_key": None,
            }

            initial_title = str(session_cfg.get("title") or "").strip()
            participants_list = list(track_bundle["participants_by_id"].values())

            if transcribe:
                if whisper_factory is not None:
                    whisper = whisper_factory(
                        config["nomes_reais"], config["campaign_details"]
                    )
                else:
                    whisper = TravelRPGWhisper(
                        config["nomes_reais"], config["campaign_details"]
                    )

                try:
                    _emit_stage(emit, recording_id, 4)
                    whisper.carregar_pasta(item)
                    whisper.build()
                    if not getattr(whisper, "segmentos", None):
                        raise TravelRPGError(
                            "worker_error",
                            "Nenhuma fala foi reconhecida na gravação.",
                        )
                    _emit_stage(emit, recording_id, 5)
                    srt_path = Path(whisper.gravar_srt())
                    vtt_path = Path(whisper.gravar_vtt())
                    roteiro_path = Path(whisper.gravar_roteiro())
                finally:
                    if hasattr(whisper, "descarregar_modelo"):
                        whisper.descarregar_modelo()

                transcript_segments = getattr(whisper, "transcript_segments", None)
                if transcript_segments is None:
                    transcript_segments = [
                        {
                            "startMs": int(round(float(seg.inicio) * 1000)),
                            "endMs": int(round(float(seg.fim) * 1000)),
                            "participantId": str(seg.autor),
                            "speaker": str(seg.autor),
                            "text": str(seg.texto),
                        }
                        for seg in (getattr(whisper, "segmentos", None) or [])
                        if float(seg.fim) > float(seg.inicio)
                        and str(seg.texto or "").strip()
                    ]

                transcript_json_path = audio_path.with_suffix(".transcript.json")
                _atomic_write_json(
                    transcript_json_path,
                    {"version": 1, "segments": transcript_segments},
                )

                previous_titles = [
                    str(t).strip()
                    for t in (session_cfg.get("previousTitles") or [])
                    if str(t).strip()
                ]
                fallback_title = f"Sessão {item['season']} · Episódio {item['episode']}"

                _emit_stage(emit, recording_id, 6)
                ui_events.emit("progress", state="processing")
                if summary_factory is not None:
                    gerador = summary_factory(
                        campanha=item["campanha"],
                        narrador=item["narrador"],
                        personagens=item["personagens"],
                        jogadores=item["jogadores"],
                        ouvintes=item["ouvintes"],
                        roteiro_path=str(roteiro_path),
                        previous_titles=previous_titles,
                    )
                else:
                    gerador = TravelRPGSummaryGenerator(
                        campanha=item["campanha"],
                        narrador=item["narrador"],
                        personagens=item["personagens"],
                        jogadores=item["jogadores"],
                        ouvintes=item["ouvintes"],
                        roteiro_path=str(roteiro_path),
                        previous_titles=previous_titles,
                    )

                generated_title, quick_summary, full_summary = gerador.gerar_resumo()
                final_title = (
                    initial_title
                    or str(generated_title or "").strip()
                    or fallback_title
                )
                item["resumo_rapido"] = quick_summary
                item["resumo_completo"] = full_summary
                item["nome_sessao"] = final_title
                gerador.incluir_resumo_no_roteiro(item)

                resumo_json_path = Path(gerador.resumo_json_path)
                if resumo_json_path.is_file():
                    try:
                        resumo_data = json.loads(
                            resumo_json_path.read_text(encoding="utf-8")
                        )
                        if isinstance(resumo_data, dict):
                            resumo_data["nome_sessao"] = final_title
                            _atomic_write_json(resumo_json_path, resumo_data)
                    except Exception:
                        pass

                _update_mp3_title(audio_path, final_title)

                raw_suggestions: list[str] = []
                extra_suggestions = getattr(gerador, "sugestoes_titulo", None)
                if isinstance(extra_suggestions, list):
                    raw_suggestions.extend(str(s) for s in extra_suggestions)
                if generated_title:
                    raw_suggestions.insert(0, str(generated_title))
                suggestion_count = max(1, int(payload.get("suggestionCount") or 3))
                suggestions = _normalize_suggestions(
                    raw_suggestions,
                    initial_title=initial_title,
                    limit=suggestion_count,
                    fallback_title=fallback_title,
                )

                transcript_html_path = audio_path.with_suffix(".transcript.html")
                transcript_html_path.write_text(
                    render_transcript_html(
                        title=final_title,
                        campaign=item["campanha"],
                        season=item["season"],
                        episode=item["episode"],
                        participants=participants_list,
                        summary_quick=quick_summary,
                        summary_full=full_summary,
                        segments=transcript_segments,
                    ),
                    encoding="utf-8",
                )

                artifact_paths = {
                    "mp3": audio_path,
                    "vtt": vtt_path,
                    "srt": srt_path,
                    "txt": roteiro_path,
                    "resumoJson": resumo_json_path,
                    "transcriptJson": transcript_json_path,
                    "transcriptHtml": transcript_html_path,
                }
            else:
                final_title = initial_title
                if final_title:
                    _update_mp3_title(audio_path, final_title)
                quick_summary = ""
                full_summary = ""
                suggestions = []
                artifact_paths = {"mp3": audio_path}

            final_duration = (
                float(duration_fn([str(audio_path)]))
                if duration_fn is not None
                else decode_audio_duration(audio_path)
            )
            if final_duration <= 0 and duracao > 0:
                final_duration = duracao

            _emit_stage(emit, recording_id, 8)
            artifacts_result: dict[str, dict[str, Any]] = {}
            for key in expected_artifacts:
                artifacts_result[key] = upload_artifact_streaming(
                    upload_urls[key],
                    artifact_paths[key],
                    ARTIFACT_CONTENT_TYPES[key],
                    http_session=http_session,
                )

            completed_result = {
                "status": "completed",
                "recordingId": recording_id,
                "episode": {
                    "title": final_title,
                    "suggestions": suggestions,
                    "summaryQuick": quick_summary,
                    "summaryFull": full_summary,
                    "campaign": item["campanha"],
                    "season": item["season"],
                    "episode": item["episode"],
                    "durationSeconds": int(round(final_duration)),
                    "participants": participants_list,
                },
                "artifacts": artifacts_result,
            }
            _atomic_write_json(state_path, completed_result)
            return completed_result

    except TravelRPGError as exc:
        return _fail(exc.code, str(exc))
    except Exception as exc:
        print(
            f"[travelrpg] erro inesperado: {_sanitize_error(f'{type(exc).__name__}: {exc}')}",
            file=sys.stderr,
            flush=True,
        )
        return _fail("worker_error", "Erro interno ao processar a sessão.")

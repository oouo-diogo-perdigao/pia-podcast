"""Old sessions that only have the final mixed audio.

separate: download the published audio, transcribe it and split it by voice. Each call works for a
limited time and saves its progress, so new episodes never wait for a whole old session.
compose: with a name for each voice, write the same SRT, VTT, TXT and summary as a session
recorded in separate tracks.
release: upload those files next to the audio. The audio itself is never replaced.
"""

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import time
import wave
from pathlib import Path, PurePosixPath

import numpy as np
import requests

import voices

ACTIONS = ("separate", "compose", "release")
MODELS = Path("/data/models/voices")
RELEASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
# Downloaded once, on first use. The digest of each download is fixed here.
SOURCES = {
    "segmentation.onnx": (
        RELEASE + "speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2",
        "24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488",
        "sherpa-onnx-pyannote-segmentation-3-0/model.onnx",
    ),
    "voice.onnx": (
        RELEASE + "speaker-recongition-models/wespeaker_en_voxceleb_resnet34_LM.onnx",
        "ce2c5db3fb2c438f1d58de35577c951bc27ea0d41ef74968de4a480a1a59e39b",
        None,
    ),
}
RATE = voices.RATE
CHUNK, SEARCH = 300 * RATE, 30 * RATE
KEY = re.compile(r"campaigns/[^/\\]+/[^/\\]+\.mp3", re.I)
TYPES = {".srt": "text/plain; charset=utf-8", ".vtt": "text/vtt; charset=utf-8",
         ".txt": "text/plain; charset=utf-8", ".resumo.json": "application/json"}


def save(path, data):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def model_file(name, folder=MODELS):
    target = folder / name
    if target.is_file():
        return target
    url, digest, member = SOURCES[name]
    folder.mkdir(parents=True, exist_ok=True)
    response = requests.get(url, timeout=(10, 300))
    response.raise_for_status()
    data = response.content
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("modelo de voz com conteúdo inesperado")
    if member:
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            data = archive.extractfile(member).read()
    temporary = target.with_suffix(".part")
    temporary.write_bytes(data)
    temporary.replace(target)
    return target


def audio_key(payload):
    key = payload.get("audioKey")
    if not isinstance(key, str) or not KEY.fullmatch(key) or ".." in PurePosixPath(key).parts:
        raise ValueError("áudio inválido")
    return key


def decode(source, target):
    part = target.with_suffix(".part")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source), "-map", "0:a:0", "-vn",
                    "-ac", "1", "-ar", str(RATE), "-f", "s16le", str(part)], check=True)
    part.replace(target)


def chunk_bounds(pcm, chunk=CHUNK, search=SEARCH):
    """Cut every five minutes, at the quietest half second of the last thirty."""
    bounds, start, half = [], 0, RATE // 2
    while len(pcm) - start > chunk + search:
        area = np.asarray(pcm[start + chunk - search : start + chunk], np.float32)
        energy = np.square(area[: len(area) // half * half]).reshape(-1, half).mean(1)
        cut = start + chunk - search + int(energy.argmin()) * half + half // 2
        bounds.append((start, cut))
        start = cut
    if len(pcm) > start:
        bounds.append((start, len(pcm)))
    return bounds


def wav_bytes(pcm):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as out:
        out.setparams((1, 2, RATE, 0, "NONE", ""))
        out.writeframes(np.asarray(pcm, "<i2").tobytes())
    return stream.getvalue()


def transcribe(pcm):
    context = json.loads(os.environ["PIA_APP_CONTEXT"])
    response = requests.post(context["url"] + "/v1/audio/transcriptions",
                             headers={"X-PIA-App-Token": context["token"]},
                             files={"file": ("trecho.wav", wav_bytes(pcm), "audio/wav")},
                             timeout=(10, context["stt_timeout"]))
    if response.status_code != 200:
        raise RuntimeError(f"PIA: transcrição retornou HTTP {response.status_code}.")
    return response.json()["segments"]


def words_of(segments, offset):
    """Words with session times. A segment without word times stays whole."""
    result = []
    for segment in segments:
        words = segment.get("_words") or [{**segment, "word": " " + segment["text"]}]
        for word in words:
            if word["word"].strip():
                result.append([round(word["start"] + offset, 3), round(word["end"] + offset, 3), word["word"]])
    return result


def clip(source, start, end):
    data = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{max(0, start - 0.2):.2f}", "-i", str(source),
                           "-t", f"{min(end - start + 0.4, 10):.2f}", "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "24000",
                           "-b:a", "40k", "-f", "mp3", "pipe:1"], check=True, capture_output=True).stdout
    return base64.b64encode(data).decode()


def forget(path):
    """Drop voice vectors and audio excerpts. They only serve to identify the voices."""
    data = voices.load_json(path)
    speakers = [{"seconds": s["seconds"], "clips": [{k: v for k, v in c.items() if k != "audio"} for c in s["clips"]]}
                for s in data["speakers"]]
    if speakers != data["speakers"]:
        save(path, {**data, "speakers": speakers})


def forget_old(root, days=30):
    """Sessions that nobody finished also lose their voice data."""
    for path in root.glob("*/legacy/speakers.json"):
        if path.stat().st_mtime < time.time() - days * 86400:
            forget(path)


def separate(payload, work, storage, emit, now=time.monotonic):
    limit = now() + max(60, min(3600, float(payload.get("budget") or 600)))
    known = [p for p in payload.get("people") or [] if p.get("name") and p.get("vector")]

    def progress(step, percent):
        emit({"event": "progress", "step": step, "percent": round(percent, 1)})

    result_path = work / "speakers.json"
    if not result_path.is_file():
        source, raw = work / "audio.mp3", work / "audio.pcm"
        if not raw.is_file():
            progress("audio", 0)
            if not source.is_file():
                part = work / "audio.part"
                storage._s3().download_file(storage.bucket, audio_key(payload), str(part))
                part.replace(source)
            decode(source, raw)
        pcm = np.memmap(raw, "<i2", mode="r")
        bounds = chunk_bounds(pcm)
        for index, (start, end) in enumerate(bounds):
            target = work / f"words-{index:04d}.json"
            if target.is_file():
                continue
            if now() >= limit:
                return {"done": False, "step": "transcribe", "percent": round(100 * index / len(bounds), 1)}
            progress("transcribe", 100 * index / len(bounds))
            save(target, words_of(transcribe(pcm[start:end]), start / RATE))
        words = [w for index in range(len(bounds)) for w in voices.load_json(work / f"words-{index:04d}.json")]
        if not words:
            raise ValueError("nenhuma fala encontrada")
        progress("voices", 0)
        threads = max(1, int(os.environ.get("OMP_NUM_THREADS", "3")))
        activity, centers = voices.diarize(
            pcm, voices.session(model_file("segmentation.onnx"), threads),
            voices.session(model_file("voice.onnx"), threads), lambda p: progress("voices", p * 95))
        if not len(centers):
            raise ValueError("nenhuma voz encontrada")
        found = voices.phrases(words, voices.label_words(words, activity))
        speakers = []
        for index, center in enumerate(centers):
            mine = [p for p in found if p["speaker"] == index]
            speakers.append({
                "seconds": round(sum(p["end"] - p["start"] for p in mine), 1),
                "vector": [round(float(v), 5) for v in center],
                "clips": [{**c, "audio": clip(source, c["start"], c["end"])}
                          for c in voices.samples_for(found, activity, index)],
            })
        save(work / "phrases.json", found)
        save(result_path, {"duration": round(len(pcm) / RATE, 1), "speakers": speakers})
        del pcm
        raw.unlink()
        source.unlink(missing_ok=True)
    data = voices.load_json(result_path)
    guesses = voices.suggest([s["vector"] for s in data["speakers"]], known)
    for speaker, guess in zip(data["speakers"], guesses):
        speaker.update(suggested=guess["name"], score=guess["score"])
    return {"done": True, **data}


def cast(names, seconds, narrator, players):
    """Players, characters and listeners, by the same rule used for separate tracks."""
    spoken = {}
    for name, value in zip(names, seconds):
        if name and name != narrator:
            spoken[name] = spoken.get(name, 0) + value
    order = sorted(spoken, key=lambda n: -spoken[n])
    minimum = sum(spoken.values()) / len(spoken) / 5 if spoken else 0
    active = [n for n in order if spoken[n] >= minimum]
    return active, list(dict.fromkeys(players.get(n, n) for n in active)), [n for n in order if n not in active]


def compose(payload, work, storage, worker, emit):
    names, episode = payload.get("names"), payload["episode"]
    data = voices.load_json(work / "speakers.json")
    if not isinstance(names, list) or len(names) != len(data["speakers"]) or \
            any(n is not None and (not isinstance(n, str) or not n.strip() or ":" in n) for n in names) or not any(names):
        raise ValueError("nomes inválidos")
    forget(work / "speakers.json")
    emit({"event": "progress", "step": "files", "percent": 0})
    whisper = worker.whisper_mod.TranscritorWhisper({}, {})
    segment = worker.whisper_mod.SegmentoFala
    whisper.segmentos = [segment(p["start"], p["end"], names[p["speaker"]], p["text"])
                         for p in voices.load_json(work / "phrases.json") if names[p["speaker"]]]
    base = work / "files"
    base.mkdir(exist_ok=True)
    whisper.srt_path, whisper.vtt_path = str(base / "sessao.srt"), str(base / "sessao.vtt")
    whisper.roteiro_path = str(base / "sessao.txt")
    whisper.mesclar_falas_sobrepostas()
    whisper.gravar_srt()
    whisper.gravar_vtt()
    whisper.gravar_roteiro()
    players, characters, listeners = cast(names, [s["seconds"] for s in data["speakers"]],
                                          episode["narrator"], episode.get("players") or {})
    emit({"event": "progress", "step": "summary", "percent": 0})
    # A new choice of names always asks for a new summary.
    (base / "sessao.resumo.json").unlink(missing_ok=True)
    writer = worker.summary_mod.GeradorResumoSessao(
        campanha=episode["campaign"], narrador=episode["narrator"], personagens=characters, jogadores=players,
        ouvintes=listeners, roteiro_path=whisper.roteiro_path, obj_storage=storage, rss_key=episode["rssKey"])
    _title, quick, full = writer.gerar_resumo()
    # The episode is already published, so it keeps its title.
    summary = json.loads(Path(writer.resumo_json_path).read_text(encoding="utf-8"))
    writer.gravar_json({**summary, "nome_sessao": episode["title"]})
    writer.incluir_resumo_no_roteiro({"campanha": episode["campaign"], "nome_sessao": episode["title"],
                                      "resumo_rapido": quick, "resumo_completo": full})
    draft = {suffix: hashlib.sha256((base / ("sessao" + suffix)).read_bytes()).hexdigest() for suffix in TYPES}
    save(work / "draft.json", draft)
    return {"draft": hashlib.sha256(json.dumps(draft, sort_keys=True).encode()).hexdigest()[:16], "quick": quick,
            "full": full, "players": players, "characters": characters, "listeners": listeners,
            "text": Path(whisper.roteiro_path).read_text(encoding="utf-8")}


def release(payload, work, storage, emit):
    draft = voices.load_json(work / "draft.json")
    if payload.get("draft") != hashlib.sha256(json.dumps(draft, sort_keys=True).encode()).hexdigest()[:16]:
        raise ValueError("rascunho desatualizado")
    stem = audio_key(payload)[: -len(".mp3")]
    sent_path = work / "sent.json"
    sent = voices.load_json(sent_path) if sent_path.is_file() else {}
    contents = {suffix: (work / "files" / ("sessao" + suffix)).read_bytes() for suffix in TYPES}
    # Check everything before the first upload. Only files sent by this tool can be replaced.
    for suffix in TYPES:
        existing = storage.getObjectIfExists(stem + suffix)
        if existing is not None and existing != contents[suffix] and \
                hashlib.sha256(existing).hexdigest() not in sent.get(suffix, []):
            raise ValueError("arquivo já existente")
    links = {}
    for index, (suffix, mime) in enumerate(TYPES.items()):
        emit({"event": "progress", "step": "release", "percent": 25 * index})
        sent.setdefault(suffix, []).append(draft[suffix])
        save(sent_path, sent)
        storage.putObject(stem + suffix, contents[suffix], mime)
        links[suffix] = storage.public_url(stem + suffix)
    return {"links": links}


def run(payload, worker, emit):
    config, account_storage = worker.validate_account_payload(payload.get("account"))
    storage = worker.AccountObjectStorage(account_storage, brand=str(config["publication"].get("brand") or "PIA"))
    work = Path(payload["workDir"])
    work.mkdir(parents=True, exist_ok=True)
    forget_old(work.parents[1])
    with worker.scoped_podcast_config(config, work):
        if payload["action"] == "separate":
            return separate(payload, work, storage, emit)
        if payload["action"] == "compose":
            return compose(payload, work, storage, worker, emit)
        return release(payload, work, storage, emit)

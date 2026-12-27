import json
import os
import sys
import types
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker-k3s"))
import legacy
import voices
from podcast_automation import geradorResumoSessao, transcritorWhisper

RNG = np.random.default_rng(7)


def people(count, size=64):
    return [v / np.linalg.norm(v) for v in RNG.normal(size=(count, size))]


def near(vector, noise=0.05):
    v = vector + RNG.normal(size=len(vector)) * noise
    return v / np.linalg.norm(v)


def activity_of(turns, seconds, speakers):
    activity = np.zeros((int(seconds / voices.FRAME) + 1, speakers), np.float32)
    for start, end, speaker in turns:
        activity[int(start / voices.FRAME) : int(end / voices.FRAME), speaker] = 1
    return activity


def test_groups_match_the_people():
    base = people(5)
    truth = RNG.integers(0, 5, 300)
    labels = voices.group_vectors([near(base[t]) for t in truth], np.ones(300))
    assert len(set(labels)) == 5
    assert len(set(zip(truth, labels))) == 5


def test_voices_of_one_window_are_different_people():
    a, b = people(2)
    items = [(n, 0, 4.0, near(a)) for n in range(20)] + [(n, 1, 4.0, near(b)) for n in range(15)]
    items += [(30, 0, 1.0, near(a)), (30, 1, 0.9, near(a, 0.2))]
    mapping, centers = voices.assign_voices(items)
    assert len(centers) == 2
    assert mapping[0, 0] == 0 and mapping[0, 1] == 1  # The one who speaks most comes first.
    assert {mapping[30, 0], mapping[30, 1]} == {0, 1}


def test_short_noises_do_not_become_people():
    a, noise = people(2)
    mapping, centers = voices.assign_voices([(n, 0, 5.0, near(a)) for n in range(20)] + [(40, 0, 2.5, noise)])
    assert len(centers) == 1 and mapping[40, 0] == 0


def test_words_follow_the_voice_and_isolated_doubts_are_smoothed():
    activity = activity_of([(0, 5, 0), (5, 9, 1)], 12, 2)
    activity[int(2 / voices.FRAME) : int(2.3 / voices.FRAME), 1] = 1.1
    words = [[t, t + 0.3, f" p{t}"] for t in range(9)]
    assert voices.label_words(words, activity) == [0] * 5 + [1] * 4
    # A word outside any detected speech stays with the previous person.
    assert voices.label_words([[1, 1.3, " a"], [11, 11.2, " b"]], activity) == [0, 0]


def test_phrases_split_on_person_pause_and_length():
    words = [[0, 0.5, " Oi"], [0.6, 1, " gente."], [1.1, 1.5, " Olá"], [4, 4.5, " bom"]]
    result = voices.phrases(words, [0, 0, 1, 1])
    assert [(p["speaker"], p["text"]) for p in result] == [(0, "Oi gente."), (1, "Olá"), (1, "bom")]
    long = voices.phrases([[t, t + 1, " a"] for t in range(30)], [0] * 30)
    assert max(p["end"] - p["start"] for p in long) <= 12


def test_suggestions_need_a_clear_match():
    a, b, stranger = people(3)
    known = [{"name": "Ana", "vector": a}, {"name": "Bia", "vector": b}]
    result = voices.suggest([near(a), near(b), stranger, (a + b) / np.linalg.norm(a + b)], known)
    assert [r["name"] for r in result] == ["Ana", "Bia", None, None]
    assert voices.suggest([a], []) == [{"name": None, "score": None}]


def test_filter_bank_shape_and_peak():
    tone = 0.5 * np.sin(2 * np.pi * 1000 * np.arange(voices.RATE) / voices.RATE).astype(np.float32)
    bank = voices.fbank(tone)
    assert bank.shape == (98, 80)
    mel = lambda hz: 1127 * np.log(1 + hz / 700)
    expected = (mel(1000) - mel(20)) / ((mel(8000) - mel(20)) / 81) - 1
    assert abs(bank.mean(0).argmax() - expected) <= 1
    assert np.allclose(voices.piece((tone * 32768).astype("<i2"), 0), tone, atol=1e-4)


def test_chunks_cover_everything_and_cut_on_silence():
    pcm = np.full(100 * 100, 1000, "<i2")
    rate, legacy_rate = 100, legacy.RATE
    legacy.RATE = rate
    try:
        pcm[2750:2800] = 0
        bounds = legacy.chunk_bounds(pcm, 30 * rate, 5 * rate)
    finally:
        legacy.RATE = legacy_rate
    assert bounds[0] == (0, 2775)
    assert bounds[-1][1] == len(pcm)
    assert all(a[1] == b[0] for a, b in zip(bounds, bounds[1:]))


def test_cast_follows_the_separate_track_rule():
    players = {"Roque": "Nox", "Luiz": "Nash"}
    assert legacy.cast(["Caio", "Roque", "Luiz", None, "Dota", "Roque"], [900, 300, 200, 50, 5, 100], "Caio", players) == (
        ["Roque", "Luiz"], ["Nox", "Nash"], ["Dota"])


class Storage:
    bucket = "teste"

    def __init__(self, objects=()):
        self.objects = dict(objects)

    def getObjectIfExists(self, key):
        return self.objects.get(key)

    def putObject(self, key, data, content_type=None):
        self.objects[key] = data

    def public_url(self, key):
        return "https://exemplo/" + key


class Summary(geradorResumoSessao.GeradorResumoSessao):
    def __init__(self, **values):
        super().__init__(**values)
        self.consultar_llm = lambda prompt: {"nome_sessao": "Outro", "resumo_rapido": "Curto.", "resumo_completo": "Longo."}


KEY = "campaigns/Mesa/2025-04-10 - S01E01 - Início.mp3"
EPISODE = {"campaign": "Mesa", "narrator": "Caio", "title": "Início", "rssKey": "campaigns/Mesa/rss.xml",
           "players": {"Roque": "Nox"}}


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setenv("PIA_APP_CONTEXT", json.dumps({"url": "http://127.0.0.1", "token": "t", "model": "gemini",
                                                      "max_upload_bytes": 10**9, "timeout": 5, "stt_timeout": 5}))
    legacy.save(tmp_path / "phrases.json", [
        {"start": 0.0, "end": 2.0, "speaker": 0, "text": "Boa noite."},
        {"start": 2.0, "end": 3.0, "speaker": 1, "text": "Eu abro a porta."},
        {"start": 3.0, "end": 4.0, "speaker": 2, "text": "Ruído"},
        {"start": 4.0, "end": 5.0, "speaker": 1, "text": "Com cuidado."}])
    legacy.save(tmp_path / "speakers.json", {"duration": 5, "speakers": [
        {"seconds": 2, "vector": [1, 0], "clips": []}, {"seconds": 2, "vector": [0, 1], "clips": []},
        {"seconds": 1, "vector": [0, 1], "clips": []}]})
    return tmp_path


def compose(work, names):
    worker = types.SimpleNamespace(whisper_mod=transcritorWhisper, summary_mod=types.SimpleNamespace(GeradorResumoSessao=Summary))
    return legacy.compose({"names": names, "episode": EPISODE}, work, Storage(), worker, lambda e: None)


def test_compose_writes_the_same_files(work):
    result = compose(work, ["Caio", "Roque", None])
    assert result["text"].startswith("<!-- INICIO_RESUMO_SESSAO -->\nCampanha: Mesa\n\nNome da Sessão: Início\n\n"
                                     "Narrador: Caio\nPersonagens: Nox\nJogadores: Roque\nOuvintes: Nao informados\n")
    assert result["text"].endswith("\n\nCaio: Boa noite.\nRoque: Eu abro a porta. Com cuidado.\n")
    assert "Ruído" not in result["text"]
    assert "vector" not in (work / "speakers.json").read_text(encoding="utf-8")
    srt = (work / "files/sessao.srt").read_text(encoding="utf-8")
    assert srt.startswith("1\n00:00:00,000 --> 00:00:02,000\nBoa noite.\n\n2\n")
    assert (work / "files/sessao.vtt").read_text(encoding="utf-8").startswith("WEBVTT\n\n")
    summary = json.loads((work / "files/sessao.resumo.json").read_text(encoding="utf-8"))
    assert summary["nome_sessao"] == "Início" and summary["Jogadores"] == "Roque"
    for wrong in (["Caio"], ["Caio", "Roque: x", None], [None] * 3):
        with pytest.raises(ValueError):
            compose(work, wrong)


def test_unfinished_sessions_lose_their_voice_data(tmp_path):
    speaker = {"seconds": 2, "vector": [1, 0], "clips": [{"start": 1, "end": 2, "text": "Oi", "audio": "bXAz"}]}
    for name in ("old", "new"):
        (tmp_path / name / "legacy").mkdir(parents=True)
        legacy.save(tmp_path / name / "legacy/speakers.json", {"duration": 5, "speakers": [speaker]})
    os.utime(tmp_path / "old/legacy/speakers.json", (0, 0))
    legacy.forget_old(tmp_path)
    read = lambda name: voices.load_json(tmp_path / name / "legacy/speakers.json")["speakers"]
    assert read("new") == [speaker]
    assert read("old") == [{"seconds": 2, "clips": [{"start": 1, "end": 2, "text": "Oi"}]}]


def test_release_only_replaces_its_own_files(work):
    draft = compose(work, ["Caio", "Roque", None])["draft"]
    payload = {"audioKey": KEY, "draft": draft}
    foreign = Storage({KEY[:-4] + ".vtt": b"feito a mao"})
    with pytest.raises(ValueError, match="existente"):
        legacy.release(payload, work, foreign, lambda e: None)
    assert list(foreign.objects) == [KEY[:-4] + ".vtt"]
    storage = Storage({KEY: b"audio"})
    links = legacy.release(payload, work, storage, lambda e: None)["links"]
    assert links[".txt"].endswith("S01E01 - Início.txt") and storage.objects[KEY] == b"audio"
    again = compose(work, ["Caio", "Luiz", None])["draft"]
    with pytest.raises(ValueError, match="desatualizado"):
        legacy.release(payload, work, storage, lambda e: None)
    legacy.release({**payload, "draft": again}, work, storage, lambda e: None)
    assert b"Luiz: Eu abro" in storage.objects[KEY[:-4] + ".txt"]
    for key in ("campaigns/../a.mp3", "outra/Mesa/a.mp3", "campaigns/Mesa/a.txt"):
        with pytest.raises(ValueError):
            legacy.audio_key({"audioKey": key})


def test_separate_pauses_and_resumes(tmp_path, monkeypatch):
    rate = legacy.RATE
    clock = iter(range(0, 100000, 50))
    monkeypatch.setattr(legacy, "decode", lambda source, target: np.zeros(700 * rate, "<i2").tofile(target))
    sent = []
    monkeypatch.setattr(legacy, "transcribe", lambda pcm: sent.append(len(pcm)) or [
        {"start": 1, "end": 3, "text": "oi tudo", "_words": [{"start": 1, "end": 2, "word": " oi"}, {"start": 2, "end": 3, "word": " tudo"}]}])
    center = people(1)[0]
    monkeypatch.setattr(legacy, "model_file", lambda name: name)
    monkeypatch.setattr(voices, "session", lambda *a: None)
    monkeypatch.setattr(voices, "diarize", lambda *a: (activity_of([(0, 700, 0)], 700, 1), np.array([center])))
    monkeypatch.setattr(legacy, "clip", lambda *a: "bXAz")
    (tmp_path / "audio.mp3").write_bytes(b"x")
    payload = {"audioKey": KEY, "budget": 60, "people": [{"name": "Caio", "vector": center.tolist()}]}
    calls = 0
    while True:
        result = legacy.separate(payload, tmp_path, Storage(), lambda e: None, lambda: next(clock))
        calls += 1
        if result["done"]:
            break
        assert result["step"] == "transcribe"
    assert calls > 1 and sum(sent) == 700 * rate
    speaker = result["speakers"][0]
    assert speaker["suggested"] == "Caio" and speaker["clips"][0]["audio"] == "bXAz"
    assert not (tmp_path / "audio.pcm").exists()
    assert legacy.separate(payload, tmp_path, Storage(), lambda e: None)["done"]

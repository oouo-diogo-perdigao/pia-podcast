"""Narrador com mais de uma mesa: o worker pede a escolha antes de processar o áudio."""

import contextlib
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

from podcast_automation.audioManager import AudioManager
from tests.test_server_worker import (
    FakeStorage, _create_recording_zip, _make_fake_audio_factory, _make_fake_whisper_factory, _sample_account,
)

ROOT = Path(__file__).resolve().parents[1] / "worker-k3s"
FIRST, SECOND = "campaigns/Primeira/rss.xml", "campaigns/Segunda/rss.xml"


@pytest.fixture(scope="module")
def resumable():
    sys.path.insert(0, str(ROOT))
    # Estes dois módulos só existem na imagem base do worker.
    package = sys.modules["podcast_automation"]
    stubs = [n for n in ("main", "objectStorageManager") if not hasattr(package, n)]
    for stub in stubs:
        module = types.ModuleType(f"podcast_automation.{stub}")
        setattr(package, stub, module)
    name = "podcast_automation.resumable"
    spec = importlib.util.spec_from_file_location(name, ROOT / "resumable.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(name, None)
    for stub in stubs:
        delattr(package, stub)
    sys.path.remove(str(ROOT))


def tables():
    return {
        "Mestre": {"Campanha": "Primeira", "rss_key": FIRST, "players": {"Alice": "Lyra", "Bruno": "Thorin"}},
        "Outra": {"Campanha": "Terceira", "rss_key": "campaigns/Terceira/rss.xml", "players": {"Mestre": "Zed"}},
        "Mestre · " + SECOND: {"narrator": "Mestre", "Campanha": "Segunda", "rss_key": SECOND,
                               "players": {"Alice": "Miau", "Carla": "Ron"}},
    }


class Storage(FakeStorage):
    def getObject(self, key):
        season = {FIRST: 3, SECOND: 1}.get(key, 9)
        return (f'<rss xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"><channel><item>'
                f"<itunes:season>{season}</itunes:season><itunes:episode>4</itunes:episode>"
                f"</item></channel></rss>").encode()


SIZES = {"mestre_disc": 9000, "alice_disc": 5000, "bruno_disc": 4000}


def real_audio(tmp_path, sizes=SIZES):
    data = tmp_path / "pia_data"
    data.mkdir()
    for person, size in sizes.items():
        (data / f"{person}.flac").write_bytes(b"x" * size)
    names = {"mestre_disc": "Mestre", "alice_disc": "Alice", "bruno_disc": "Bruno", "outra_disc": "Outra"}
    return lambda campaigns: AudioManager("20261227003906000-x.aup.zip", str(tmp_path), names, campaigns,
                                          Storage(), recording_metadata={})


def test_asks_then_uses_only_the_chosen_table(resumable, tmp_path):
    build = real_audio(tmp_path)
    audio, pending = resumable._build_audio_for_table(build, tables(), "")
    assert audio.narrador == "Mestre"
    assert [t["rss_key"] for t in pending] == [FIRST, SECOND]

    audio, pending = resumable._build_audio_for_table(build, tables(), SECOND)
    assert not pending
    assert (audio.campanha, audio.rss, audio.session, audio.episode) == ("Segunda", SECOND, 1, 5)
    assert audio.personagens == ["Miau", "Bruno"]
    # Uma mesa encerrada ou removida depois da escolha volta a perguntar.
    assert resumable._build_audio_for_table(build, tables(), "campaigns/Outra/rss.xml")[1]


def test_choice_keeps_the_narrator_when_a_player_talks_more(resumable, tmp_path):
    build = real_audio(tmp_path, {"alice_disc": 9000, "mestre_disc": 8000, "bruno_disc": 4000})
    audio, pending = resumable._build_audio_for_table(build, tables(), SECOND)
    assert not pending and audio.narrador == "Mestre" and audio.campanha == "Segunda"
    assert audio.jogadores == ["Alice", "Bruno"]


def test_single_table_narrator_is_never_asked(resumable, tmp_path):
    build = real_audio(tmp_path, {"outra_disc": 9000, "mestre_disc": 5000})
    audio, pending = resumable._build_audio_for_table(build, tables(), "")
    assert not pending and audio.campanha == "Terceira"

    calls = []
    single = {"Mestre": tables()["Mestre"]}
    resumable._build_audio_for_table(calls.append, single, "")
    assert calls == [single]


class FakeSummary:
    def __init__(self, **fields):
        self.sugestoes_titulo = ["Dois", "Três"]
        self.resumo_json_path = Path(fields["roteiro_path"]).with_suffix(".resumo.json")
        self.resumo_json_path.write_text("{}", encoding="utf8")

    def gerar_resumo(self):
        return "Um", "curto", "completo"

    def incluir_resumo_no_roteiro(self, _item):
        pass


def test_prepare_stops_before_mixing_and_resumes_after_the_choice(resumable, tmp_path, monkeypatch):
    # Também só existe na imagem base.
    monkeypatch.setattr(resumable.ui_events, "capture_events", lambda _emit: contextlib.nullcontext(), raising=False)
    calls, seen = [], []
    base = _make_fake_audio_factory(calls)

    class Audio(base):
        def __init__(self, name, folder, names, campaigns, storage, recording_metadata=None):
            super().__init__(name, folder, names, campaigns, storage, recording_metadata)
            seen.append(campaigns)
            self.campanha, self.rss = campaigns["Mestre"]["Campanha"], campaigns["Mestre"]["rss_key"]

    account = _sample_account()
    account["config"]["campaign_details"] = tables()
    payload = {"recordingId": "rec-1", "archive": str(_create_recording_zip(tmp_path)),
               "workDir": str(tmp_path / "work"), "account": account}
    options = dict(storage_adapter=FakeStorage(), audio_factory=Audio,
                   whisper_factory=_make_fake_whisper_factory(calls), summary_factory=FakeSummary)

    # Uma gravação curta é descartada sem perguntar.
    short = resumable.prepare_session({**payload, "workDir": str(tmp_path / "short")}, duration_fn=lambda _f: 1, **options)
    assert short["status"] == "skipped"

    asked = resumable.prepare_session(payload, duration_fn=lambda _f: 3600, **options)
    assert asked["status"] == "needs_campaign" and asked["narrator"] == "Mestre"
    assert asked["campaigns"] == [{"key": FIRST, "name": "Primeira"}, {"key": SECOND, "name": "Segunda"}]
    assert "audio_mix" not in calls
    assert json.loads(Path(asked["statePath"]).read_text(encoding="utf8"))["status"] == "preparing"

    done = resumable.prepare_session({**payload, "recordingMetadata": {"campaignKey": SECOND}},
                                     duration_fn=lambda _f: 3600, **options)
    assert done["status"] == "prepared" and done["campaign"] == "Segunda" and done["rssKey"] == SECOND
    assert list(seen[-1]) == ["Mestre"]
    assert done["suggestions"] == ["Um", "Dois", "Três"]


def test_service_sends_files_only_for_a_prepared_session():
    source = (ROOT / "service.py").read_text(encoding="utf8")
    assert 'result["result"].get("status") == "prepared"' in source


def test_first_episode_of_a_new_table(resumable, tmp_path):
    class Empty(FakeStorage):
        objects = []

        def getObject(self, _key):
            return b"<rss><channel></channel></rss>"

        def list_objects(self, _prefix):
            return self.objects

    storage = Empty()
    data = tmp_path / "pia_data"
    data.mkdir()
    (data / "mestre_disc.flac").write_bytes(b"x")
    args = ("20261227003906000-x.aup.zip", str(tmp_path), {"mestre_disc": "Mestre"}, {"Mestre": tables()["Mestre"]}, storage)
    audio = resumable._SessionAudio(*args, recording_metadata={"startsSeason": True})
    assert (audio.session, audio.episode) == (1, 1)
    for starts in (False, True):
        assert resumable._PublicationFeed(FIRST, storage).next_number(starts) == (1, 1)

    # Com áudio sem numeração reconhecível, continua parando em vez de adivinhar.
    storage.objects = [{"Key": "campaigns/Primeira/avulso.mp3"}]
    with pytest.raises(RuntimeError):
        resumable._SessionAudio(*args, recording_metadata={})
    with pytest.raises(resumable.WorkerError):
        resumable._PublicationFeed(FIRST, storage).next_number(False)

"""Mesa nova, sem áudio publicado, começa em S01E01 na preparação."""

from __future__ import annotations

from podcast_automation import server_worker
from podcast_automation.audioManager import AudioManager
from podcast_automation.settings import account_config

RSS = "campaigns/Mesa/rss.xml"
CONFIG = {
    "nomes_reais": {"mestre_disc": "Mestre"},
    "campaign_details": {
        "Mestre": {"Campanha": "Mesa", "rss_key": RSS, "players": {}},
    },
    "publication": {"brand": "PIA", "language": "pt-BR"},
}


class Storage:
    def __init__(self, objects=()):
        self.objects = list(objects)

    def getObject(self, key):
        raise FileNotFoundError(key)

    def list_objects(self, prefix):
        return [item for item in self.objects if item["Key"].startswith(prefix)]


def _prepare(tmp_path, storage):
    data = tmp_path / "pia_data"
    data.mkdir()
    (data / "mestre_disc.flac").write_bytes(b"x")
    build = getattr(server_worker, "_SessionAudio", AudioManager)
    with account_config(CONFIG):
        return build(
            "20261227003906000-x.aup.zip",
            str(tmp_path),
            CONFIG["nomes_reais"],
            CONFIG["campaign_details"],
            storage,
            recording_metadata={},
        )


def test_empty_table_starts_at_first_episode(tmp_path):
    audio = _prepare(tmp_path, Storage())
    assert (audio.session, audio.episode) == (1, 1)


def test_published_episode_keeps_the_next_number(tmp_path):
    storage = Storage([{"Key": "campaigns/Mesa/2026-01-02 - S01E01 - Inicio.mp3"}])
    audio = _prepare(tmp_path, storage)
    assert (audio.session, audio.episode) == (1, 2)


def test_audio_without_number_still_fails(tmp_path):
    storage = Storage([{"Key": "campaigns/Mesa/avulso.mp3"}])
    try:
        _prepare(tmp_path, storage)
    except RuntimeError as exc:
        assert "temporada/episódio" in str(exc)
    else:
        raise AssertionError("áudio sem número deveria falhar")

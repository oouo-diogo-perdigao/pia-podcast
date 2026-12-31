"""Data impossível no nome do episódio não derruba o feed."""

from __future__ import annotations

from datetime import datetime, timezone

from podcast_automation.rssTranscriptionUpdate import RssTranscriptionUpdater
from podcast_automation.settings import account_config

CONFIG = {
    "campaign_details": {},
    "publication": {"brand": "PIA", "language": "pt-BR"},
}
MODIFIED = datetime(2026, 3, 4, 15, 0, tzinfo=timezone.utc)


class _Storage:
    def public_url(self, key: str) -> str:
        return "https://cdn.example/" + key

    def getObjectIfExists(self, key: str):
        return None


def _episode(name: str, modified=MODIFIED):
    with account_config(CONFIG):
        updater = RssTranscriptionUpdater(_Storage())
        updater.cached_audio_duration = lambda file, url: 1
        file = {"Key": "eldoria/" + name, "Size": 10}
        if modified is not None:
            file["LastModified"] = modified
        return updater.build_episode(file, {}, None, {"title": "Mesa"})


def test_real_date_keeps_publication_time():
    episode = _episode("2026-12-01 - Mesa.mp3")
    assert episode["title"] == "Mesa"
    assert episode["date"] == datetime(2026, 12, 1, 23, 0, tzinfo=timezone.utc)


def test_impossible_dates_fall_back_to_last_modified():
    for name in ("2026-13-01 - Mesa.mp3", "2026-02-31 - Mesa.mp3"):
        episode = _episode(name)
        assert episode["title"] == "Mesa"
        assert episode["date"] == MODIFIED


def test_impossible_date_without_last_modified_uses_now():
    before = datetime.now(timezone.utc)
    episode = _episode("2026-02-31 - Mesa.mp3", modified=None)
    after = datetime.now(timezone.utc)
    assert episode["title"] == "Mesa"
    assert before <= episode["date"] <= after

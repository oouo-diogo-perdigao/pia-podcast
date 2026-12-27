"""O título no RSS começa em SxxExx, sem o nome da campanha."""

import importlib.util
import types
from datetime import datetime, timezone
from pathlib import Path

import podcast_automation
import pytest

from podcast_automation import rssTranscriptionUpdate as rss

ROOT = Path(__file__).resolve().parents[1]
CASES = [
    ("Origem e Destructo - S02E36 - Admirável Mundo Novo", "S02E36 - Admirável Mundo Novo", None),
    ("Mesa - A Volta - S01E02 - Nome", "S01E02 - Nome", None),
    ("2026-01-02 - Mesa - S01E02 - Nome", "S01E02 - Nome", "2026-01-02 - S01E02 - Nome"),
    ("2026-01-02 - S01E02 - Nome", "S01E02 - Nome", "2026-01-02 - S01E02 - Nome"),
    ("Mesa - S01E02", "S01E02", None),
    ("S01E02 - Antes - S01E01 - Depois", "S01E02 - Antes - S01E01 - Depois", None),
    ("Mesa - Especial", "Mesa - Especial", None),
]


class Storage:
    def public_url(self, key):
        return "https://cdn.example/" + key

    def getObjectIfExists(self, key):
        return None


def build(name):
    updater = object.__new__(rss.RssTranscriptionUpdater)
    updater.obj_storage = Storage()
    updater.cached_audio_duration = lambda file, url: 1
    file = {"Key": f"campaigns/Mesa/{name}.mp3", "Size": 1, "LastModified": datetime(2026, 1, 2, tzinfo=timezone.utc)}
    return updater.build_episode(file, {}, None, {"title": "Mesa"})


def check(name, title, subtitle):
    episode = build(name)
    assert episode["title"] == episode["itunes"]["title"] == title
    assert episode["itunes"]["subtitle"] == (subtitle or title)
    # O endereço publicado não muda.
    assert episode["guid"] == episode["url"] == f"https://cdn.example/campaigns/Mesa/{name}.mp3"


@pytest.mark.parametrize("name,title,subtitle", CASES)
def test_library(name, title, subtitle):
    check(name, title, subtitle)


@pytest.mark.parametrize("name,title,subtitle", CASES)
def test_worker_fixes_the_copy_in_the_base_image(monkeypatch, name, title, subtitle):
    spec = importlib.util.spec_from_file_location("worker_report_title", ROOT / "worker-k3s/report.py")
    report = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(report)
    assert report.CAMPAIGN_PREFIX.pattern == rss.CAMPAIGN_PREFIX.pattern
    updater = rss.RssTranscriptionUpdater
    monkeypatch.setattr(updater, "build_episode", updater.build_episode)
    monkeypatch.setattr(updater, "rebuild_podcast_feed", updater.rebuild_podcast_feed)
    monkeypatch.setattr(rss, "CAMPAIGN_PREFIX", report.re.compile(r"(?!)"))  # As the old copy.
    assert build(CASES[0][0])["title"] == CASES[0][0]
    # Only the base image has this module.
    monkeypatch.setattr(podcast_automation, "transcripts_page", types.SimpleNamespace(), raising=False)
    report.install()
    check(name, title, subtitle)

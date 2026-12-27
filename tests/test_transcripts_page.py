"""A página de transcrições volta a montar o HTML com o leitor deste repositório."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from podcast_automation.rssTranscriptionUpdate import RssTranscriptionUpdater
from podcast_automation.settings import account_config

ROOT = Path(__file__).resolve().parents[1]
CONFIG = {
    "campaign_details": {
        "Mestre": {
            "Campanha": "Crônicas de Eldoria",
            "rss_key": "eldoria/rss.xml",
        }
    },
    "publication": {"brand": "PIA", "language": "pt-BR"},
}


class _Storage:
    def public_url(self, key: str) -> str:
        return "https://cdn.example/" + key


def test_build_feed_html_escapes_session_text():
    with account_config(CONFIG):
        page = RssTranscriptionUpdater(_Storage()).build_feed_html(
            [{"title": "Sessão 1", "content": "fala <script>alert(1)</script>"}],
            None,
            {"title": "Crônicas de Eldoria", "rss_key": "eldoria/rss.xml"},
        )
    assert "Sessão 1" in page
    assert "fala &lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "fala <script>alert(1)</script>" not in page
    assert (ROOT / "worker-k3s" / "reader.css").read_text(encoding="utf-8") in page
    assert (ROOT / "worker-k3s" / "reader.js").read_text(encoding="utf-8") in page


def test_report_install_imports_transcripts_page():
    spec = importlib.util.spec_from_file_location(
        "worker_report", ROOT / "worker-k3s" / "report.py"
    )
    report = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(report)
    original = RssTranscriptionUpdater.rebuild_podcast_feed
    try:
        report.install()
    finally:
        RssTranscriptionUpdater.rebuild_podcast_feed = original

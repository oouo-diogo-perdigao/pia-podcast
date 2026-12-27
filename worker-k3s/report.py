"""Report the underlying feed error before the RSS updater turns it into text."""
from pathlib import Path
import re
import traceback

nested = None
# Same rule as podcast_automation/rssTranscriptionUpdate.py. The base image ships an older copy.
CAMPAIGN_PREFIX = re.compile(r"^(?!S\d+E\d+\b).+? - (?=S\d+E\d+(?:\s*[-–—:]|$))", re.I)

def without_campaign(episode):
    """The channel already names the campaign, so the episode title starts at its code."""
    title = episode["title"]
    short = CAMPAIGN_PREFIX.sub("", title)
    if short != title:
        itunes = episode["itunes"]
        itunes["subtitle"] = itunes["subtitle"].removesuffix(title) + short
        episode["title"] = itunes["title"] = short
    return episode

def install():
    from podcast_automation import rssTranscriptionUpdate as rss, transcripts_page
    transcripts_page.ASSETS = Path(__file__).parent
    original = rss.RssTranscriptionUpdater.rebuild_podcast_feed

    def checked(self, folder):
        global nested
        try:
            return original(self, folder)
        except Exception as exc:
            nested = diagnostic(exc, {})
            raise
    rss.RssTranscriptionUpdater.rebuild_podcast_feed = checked
    build = rss.RssTranscriptionUpdater.build_episode
    rss.RssTranscriptionUpdater.build_episode = lambda *args, **kwargs: without_campaign(build(*args, **kwargs))

def diagnostic(exc, detail):
    detail["exception"] = type(exc).__name__
    detail["frames"] = [(Path(f.filename).name, f.lineno, f.name)
                        for f in traceback.extract_tb(exc.__traceback__)[-10:]]
    for key in ("errno","returncode","status_code"):
        value = getattr(exc, key, None)
        if isinstance(value, int):
            detail[key] = value
    filename = Path(str(getattr(exc, "filename", ""))).name
    if filename in ("reader.css","reader.js","ffmpeg","ffprobe","state.json","transcripts.html","rss.xml"):
        detail["file"] = filename
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = response.get("Error", {}).get("Code")
        if code in ("NoSuchBucket","NoSuchKey","AccessDenied","InvalidAccessKeyId","SignatureDoesNotMatch","SlowDown","RequestTimeout"):
            detail["storage"] = code
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    else:
        status = getattr(response, "status_code", None)
    if isinstance(status, int):
        detail["status_code"] = status
    return detail

def explain(exc, event, detail):
    msg = str(event.get("message") or "").lower()
    if nested and "rss" in msg:
        detail = nested.copy()
    elif exc:
        detail = diagnostic(exc,detail)
    detail["workerCode"] = event.get("code")
    # The STT client turns HTTP failures into text; restore the status for the UI.
    if "status_code" not in detail:
        http = re.search(r"transcrição retornou http ([45]\d\d)\b", msg)
        if http:
            detail["status_code"] = int(http[1])
        elif re.search(r"o limite configurado é \S+ mib por requisição", msg):
            detail["status_code"] = 413
    for fragment, key in [
        ("resumo da sessão está incompleto","summary"),
        ("numeração da sessão","number"),
        ("estado da fase prepare","state"),
        ("não corresponde","mismatch"),
        ("zip contém","zipPath"),
        ("arquivo da gravação não encontrado","archive"),
        ("rss_key inválida","rssKey"),
        ("mais de uma mesa","duplicate"),
        ("campanha incompleta","campaign"),
        ("a campanha não foi atualizada","skippedFeed"),
        ("falha ao atualizar rss","feed"),
        ("arquivo já existente","existing"),
        ("modelo de voz","voiceModel"),
    ]:
        if fragment in msg:
            detail["issue"] = key
            break
    return detail

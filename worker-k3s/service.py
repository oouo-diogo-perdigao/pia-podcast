"""One CPU slot per environment. The PIA server owns queue and poll transitions."""

import contextlib
import hashlib
import hmac
import json
import os
import shutil
import signal
import ssl
import subprocess
import sys
import threading
import time
from uuid import UUID
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path("/data/jobs")
KEYS = Path("/run/podcast")
MAX_ARCHIVE = 8 * 1024**3
MAX_META = 2 * 1024**2
SLOT = threading.Lock()


def job_dir(payload):
    ident = [payload["account"]["id"], payload["recordingId"]]
    if not all(isinstance(s, str) and s.strip() for s in ident):
        raise ValueError("invalid identity")
    return ROOT / hashlib.sha256(json.dumps(ident).encode()).hexdigest()


def ingest(reader, size):
    line = reader.readline(16)
    length = int(line)
    if not 0 < length <= MAX_META or length + len(line) > size:
        raise ValueError("metadata")
    payload = json.loads(reader.read(length))
    remaining = size - len(line) - length
    job = job_dir(payload)
    work = job / "podcast"
    state = work / "state.json"
    if payload["action"] == "prepare":
        if not 0 < remaining <= MAX_ARCHIVE:
            raise ValueError("invalid archive size")
        name = Path(payload["archive"]).name
        if not name.lower().endswith(".zip"):
            raise ValueError("invalid archive")
        if state.exists() and json.loads(state.read_bytes()).get("published"):
            raise ValueError("already published")
        inbox = job / "input"
        inbox.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(inbox).free < remaining + 2**30:
            raise OSError("disk")
        part = inbox / ".upload"
        try:
            with part.open("wb") as out:
                while remaining:
                    block = reader.read(min(remaining, 1024**2))
                    if not block:
                        raise ValueError("incomplete upload")
                    out.write(block)
                    remaining -= len(block)
            part.replace(inbox / name)
        finally:
            part.unlink(missing_ok=True)
        payload.update(archive=str(inbox / name), workDir=str(work))
    elif payload["action"] == "publish" and not remaining:
        saved = json.loads(state.read_bytes())
        if not payload.get("artifactId") or payload["artifactId"] != saved.get(
            "artifactId"
        ):
            raise ValueError("wrong artifact")
        if saved.get("published") and saved.get("winnerTitle") != payload.get(
            "winnerTitle"
        ):
            raise ValueError("different title")
        payload["statePath"] = str(state)
    else:
        raise ValueError("invalid action")
    return payload, state


@contextlib.contextmanager
def stop_group(child):
    """When the client gives up, FFmpeg must not keep running without its parent."""
    try:
        yield
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        raise


def execute(payload, state, send):
    import datetime
    phase = "starting"
    def record(kind, **extra):
        entry = dict(time=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                     recording=job_dir(payload).name[:12], action=payload["action"], stage=phase, event=kind, **extra)
        line = json.dumps(entry)
        print(line,flush=True)
        try:
            with (job_dir(payload)/"diagnostics.jsonl").open("a") as out:
                out.write(line+chr(10))
        except OSError as exc:
            print("diagnostics write failed",exc.errno,flush=True)
    record("start")
    with subprocess.Popen(
        [sys.executable, "/opt/worker/diagnostic_runner.py"],
        cwd=job_dir(payload),  # Per-session scratch files, including the RSS cover.
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as child, stop_group(child):
        child.stdin.write(json.dumps(payload).encode())
        child.stdin.close()
        result = None
        reported = False
        for line in child.stdout:
            event = json.loads(line)
            if event["event"] == "result":
                result = event
            elif event["event"] in ("stage", "progress", "checkpoint"):
                if event["event"]=="stage":
                    phase=event.get("stageIndex",event.get("index","unknown"))
                    record("stage")
                send(event)
            elif event["event"] == "error":
                reported = True
                record("error",code=event.get("code"),detail=event.get("diagnostic"))
                send({"event":"error","diagnostic":dict(event.get("diagnostic") or {}, stageIndex=phase)})
        rc=child.wait()
        record("exit",returncode=rc,has_result=bool(result))
        if not reported and (rc or not result):
            send({"event":"error","diagnostic":{"exception":"ChildProcessError","returncode":rc}})
        if rc or not result:
            raise RuntimeError("worker failed")
    saved = json.loads(state.read_bytes())
    if payload["action"] == "prepare" and not result["result"].get("skipped"):
        for kind in ("audio_path", "roteiro_path"):
            file = Path(saved["artifacts"][kind]).resolve()
            if not file.is_relative_to(state.parent.resolve()) or not file.is_file():
                raise ValueError("invalid artifact")
            send(
                {
                    "event": "file",
                    "kind": kind,
                    "name": file.name,
                    "size": file.stat().st_size,
                }
            )
            send(file)
    send({"event": "state", "data": saved})
    send(result)


def remove_job(account, recording):
    if (
        not isinstance(account, str)
        or not account.isdecimal()
        or not isinstance(recording, str)
    ):
        raise ValueError("invalid account or recording")
    if str(UUID(recording)) != recording:
        raise ValueError("invalid recording")
    path = job_dir({"account": {"id": account}, "recordingId": recording})
    if path.is_symlink() or path.resolve().parent != ROOT.resolve():
        raise ValueError("invalid job path")
    if path.exists():
        shutil.rmtree(path)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200 if self.path == "/health" else 404)
        self.end_headers()

    def do_POST(self):
        if self.path not in ("/job", "/remove-job") or not hmac.compare_digest(
            self.headers.get("Authorization", ""), "Bearer " + self.server.token
        ):
            return self.send_error(403)
        if not SLOT.acquire(False):
            return self.send_error(503)
        try:
            self.connection.settimeout(300)
            if self.path == "/remove-job":
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 512:
                        return self.send_error(400)
                    request = json.loads(self.rfile.read(size))
                    remove_job(request["account"], request["recordingId"])
                except (ValueError, KeyError, TypeError):
                    return self.send_error(400)
                except OSError:
                    return self.send_error(500)
                self.send_response(204)
                self.end_headers()
                return
            if self.headers.get("Expect") == "100-continue":
                self.send_response_only(100)
                self.end_headers()
            try:
                payload, state = ingest(self.rfile, int(self.headers["Content-Length"]))
            except (ValueError, KeyError, OSError, TypeError) as exc:
                why = {"wrong artifact":"mismatch","different title":"title","disk":"disk","invalid action":"invalid"}.get(str(exc),"invalid")
                data = {"exception":type(exc).__name__, "errno":getattr(exc,"errno",None),"issue":why}
                self.send_response(400)
                self.end_headers()
                self.wfile.write(json.dumps({"event":"error","diagnostic":data}).encode()+b"\n")
                return
            self.send_response(200)
            self.end_headers()

            def send(event):
                if isinstance(event, Path):
                    with event.open("rb") as src:
                        shutil.copyfileobj(src, self.wfile, 1024**2)
                else:
                    self.wfile.write(json.dumps(event).encode() + b"\n")

            try:
                execute(payload, state, send)
            except Exception as exc:
                print("job failed", type(exc).__name__)
                if str(exc)!="worker failed":
                    import report
                    send({"event":"error","diagnostic":report.diagnostic(exc,{})})
            finally:
                self.server.ai.unload()
        finally:
            SLOT.release()


if __name__ == "__main__":
    from inference import Inference

    os.umask(0o077)
    server = ThreadingHTTPServer(("0.0.0.0", 9443), Handler)
    server.token = (KEYS / "token").read_text().strip()
    if len(server.token) < 40:
        raise ValueError("empty secret")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(KEYS / "tls.crt", KEYS / "tls.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.ai = Inference()
    server.ai.start()
    print("Whisper on demand")
    server.serve_forever()

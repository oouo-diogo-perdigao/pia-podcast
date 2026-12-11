"""Consume recording jobs using the shared Podcast Automation pipeline."""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import requests


class Job:
    def __init__(self, url, token, account_id, claim):
        self.url = url
        self.headers = {"Authorization": f"Bearer {token}"}
        self.identity = {"accountId": account_id, "id": claim["id"], "lease": claim["lease"]}
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.process = None

    def request(self, route, *, stream=False, **data):
        response = requests.post(
            f"{self.url}/podcast-worker/{route}",
            headers=self.headers,
            json={**self.identity, **data},
            stream=stream,
            timeout=(10, 60),
        )
        response.raise_for_status()
        return response

    def heartbeat(self):
        while not self.stop.wait(25):
            try:
                self.request("update")
            except requests.RequestException:
                self.lost.set()
                if self.process and self.process.poll() is None:
                    self.process.kill()
                return

    def run_phase(self, action, payload, inference):
        if self.lost.is_set():
            raise RuntimeError("Reserva perdida")
        env = {**os.environ, "PIA_APP_CONTEXT": json.dumps(inference)}
        with subprocess.Popen(
            [sys.executable, "-m", "podcast_automation.server_worker"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", env=env,
        ) as child:
            self.process = child
            try:
                child.stdin.write(json.dumps({"action": action, **payload}))
                child.stdin.close()
                result = None
                for line in child.stdout:
                    event = json.loads(line)
                    if event["event"] == "stage":
                        self.request("update", stage=event["index"])
                    elif event["event"] == "result":
                        result = event["result"]
                    elif event["event"] == "error":
                        raise RuntimeError(event["code"])
                if child.wait() or result is None:
                    raise RuntimeError("Pipeline interrompido")
                return result
            finally:
                if child.poll() is None:
                    child.kill()
                self.process = None

    def download(self, archive):
        if archive.exists():
            return True
        partial = archive.with_suffix(".partial")
        with self.request("archive", stream=True) as response, partial.open("wb") as output:
            if response.status_code == 204:
                return False
            for chunk in response.iter_content(1024 * 1024):
                if self.lost.is_set():
                    raise RuntimeError("Reserva perdida")
                output.write(chunk)
        partial.replace(archive)
        return True


def process_claim(url, token, account_id, claim, account, inference):
    if not re.fullmatch(r"[0-9a-f-]{36}", claim["id"]) or not re.fullmatch(
        r"[^/\\]{1,240}\.zip", claim["name"], re.IGNORECASE
    ):
        raise ValueError("Identificador ou nome de gravação inválido")
    job = Job(url, token, account_id, claim)
    work = Path("/data") / claim["id"]
    work.mkdir(parents=True, exist_ok=True)
    heartbeat = threading.Thread(target=job.heartbeat)
    heartbeat.start()
    try:
        title = job.request("update").json()["sessionTitle"]
        archive = work / claim["name"]
        payload = {"recordingId": claim["id"], "account": {**account, "id": account_id}}
        state_path = work / "state.json"
        state = json.loads(state_path.read_text()) if state_path.exists() else {}
        if state.get("published"):
            job.request("update", status="published", title=state["winnerTitle"])
        elif not job.download(archive):
            job.request("update", status="imported")
        else:
            prepared = job.run_phase("prepare", {
                **payload, "archive": str(archive), "workDir": str(work),
                "recordingMetadata": {"sessionTitle": title},
            }, inference)
            if prepared["skipped"]:
                job.request("update", status="skipped")
            else:
                latest = job.request("update").json()["sessionTitle"]
                winner = state.get("winnerTitle") or latest or prepared["initialTitle"] or prepared["suggestions"][0]
                result = job.run_phase("publish", {
                    **payload, "statePath": prepared["statePath"],
                    "artifactId": prepared["artifactId"], "winnerTitle": winner,
                }, inference)
                job.request("update", status="published", title=result["winnerTitle"])
        shutil.rmtree(work)
    except (OSError, ValueError, requests.RequestException, RuntimeError) as error:
        code = str(error) if isinstance(error, RuntimeError) else ""
        if not re.fullmatch(r"[a-z_]{1,40}", code):
            code = "worker_error"
        print(f"Podcast {claim['id']}: {code} ({type(error).__name__})", flush=True)
        if not job.lost.is_set():
            job.request("update", status="failed", code=code)
    finally:
        job.stop.set()
        heartbeat.join()


def main():
    url = os.environ["PIA_SERVER_URL"].rstrip("/")
    token = Path("/run/secrets/podcast_token").read_text().strip()
    while True:
        settings = json.loads(Path("/run/secrets/podcast_config").read_text())
        processed = False
        for account_id, account in settings["accounts"].items():
            try:
                job = Job(url, token, account_id, {})
                response = requests.post(
                    f"{url}/podcast-worker/claim", headers=job.headers,
                    json={"accountId": account_id}, timeout=15,
                )
                response.raise_for_status()
                claim = response.json()["job"]
                if claim:
                    processed = True
                    process_claim(url, token, account_id, claim, account, settings["inference"])
            except (requests.RequestException, ValueError) as error:
                print(f"Fila de podcasts: {type(error).__name__}", flush=True)
        if not processed:
            time.sleep(10)


if __name__ == "__main__":
    main()

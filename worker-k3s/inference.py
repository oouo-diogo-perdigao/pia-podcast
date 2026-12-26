"""Private, per-job PIA API for the existing podcast clients."""

import requests
import json
import os
import secrets
import threading
from pathlib import Path

from werkzeug.wrappers import Request, Response
from werkzeug.serving import make_server, WSGIRequestHandler
from audio_windows import transcribe_upload

LIMIT = 1024 * 1024 * 1024
GEMINI = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"


class Quiet(WSGIRequestHandler):
    def log(self, *args):
        pass


class Inference:
    def __init__(self):
        self.token = secrets.token_urlsafe(32)
        self.engine = None

    def unload(self):
        if self.engine is None:
            return
        self.engine = None
        import gc
        import ctypes
        gc.collect()
        trim = getattr(ctypes.CDLL(None), "malloc_trim", None)
        if trim:
            trim(0)
        print("Whisper released")


    def engine_for_audio(self):
        if self.engine is None:
            from src.VoiceAgent import VoiceAgent

            engine = VoiceAgent(Path("/data/models"))
            if engine.model.model.device != "cpu":
                raise RuntimeError("unexpected device")
            self.engine = engine
        return self.engine

    def gemini(self, messages):
        config = json.loads(Path("/run/gemini/profile").read_bytes())
        for key in config["keys"]:
            response = requests.post(
                GEMINI,
                headers={"Authorization": "Bearer " + key},
                json={
                    "model": config["model"],
                    "messages": messages,
                    "stream": False,
                    "response_format": {"type": "json_object"},
                },
                timeout=(10, 600),
                allow_redirects=False,
            )
            if response.status_code in (401, 403):
                continue
            response.raise_for_status()
            return response.json()
        raise RuntimeError("Gemini unavailable")

    def serve(self, request):
        if not secrets.compare_digest(
            request.headers.get("X-PIA-App-Token", ""), self.token
        ):
            return Response(status=403)
        if request.method != "POST":
            return Response(status=404)
        request.max_content_length = LIMIT + 1048576
        if request.path == "/v1/audio/transcriptions":
            audio = request.files["file"].stream
            if not 0 < audio.seek(0, 2) <= LIMIT:
                return Response(status=413)
            data = transcribe_upload(audio, self.engine_for_audio())
        elif request.path == "/v1/chat/completions":
            self.unload()
            data = self.gemini(request.get_json()["messages"])
        else:
            return Response(status=404)
        return Response(json.dumps(data), content_type="application/json")

    def start(self):
        @Request.application
        def app(request):
            try:
                return self.serve(request)
            except Exception as exc:
                print("CPU inference:", type(exc).__name__, flush=True)
                return Response(status=500)

        server = make_server("127.0.0.1", 0, app, request_handler=Quiet)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        os.environ["PIA_APP_CONTEXT"] = json.dumps(
            dict(
                url=f"http://127.0.0.1:{server.server_port}",
                token=self.token,
                model="gemini",
                max_upload_bytes=LIMIT,
                timeout=7200,
                stt_timeout=7200,
            )
        )
        return server

import math
import os
import signal
import subprocess
import sys
import time
import wave
from array import array
from pathlib import Path

import pytest

from podcast_automation import audioEditing

ROOT = Path(__file__).resolve().parents[1]
RATE = 48000


def write(path, samples, channels=1, width=2):
    with wave.open(str(path), "wb") as out:
        out.setparams((channels, width, RATE, 0, "NONE", ""))
        out.writeframes(samples if isinstance(samples, bytes) else array("h", samples).tobytes())


def read(path):
    with wave.open(str(path)) as src:
        return array("h", src.readframes(src.getnframes()))


def test_worker_ships_same_editing_code():
    ours, chart = (
        (ROOT / folder / "audioEditing.py").read_bytes().replace(b"\r\n", b"\n")
        for folder in ("podcast_automation", "worker-k3s")
    )
    assert ours == chart


def test_ranges_are_copied_with_fades(tmp_path):
    source, output = tmp_path / "a.wav", tmp_path / "b.wav"
    samples = [int(8000 * math.sin(i / 7)) for i in range(RATE * 4)]
    write(source, samples)
    audioEditing.write_ranges(source, output, [[0.0, 1.0], [2.5, 4.0]], 0.01)
    result = read(output)
    assert len(result) == RATE * 2.5
    edge = 480
    assert list(result[edge : RATE - edge]) == samples[edge : RATE - edge]
    assert list(result[RATE + edge : -edge]) == samples[int(2.5 * RATE) + edge : -edge]
    assert result[0] == result[RATE] == 0
    assert result[RATE + 240] == round(samples[int(2.5 * RATE) + 240] / 2)


def test_stereo_and_short_range(tmp_path):
    source, output = tmp_path / "a.wav", tmp_path / "b.wav"
    write(source, [1000, -1000] * RATE, channels=2)
    audioEditing.write_ranges(source, output, [[0.1, 0.101], [0.5, 2.0]], 0.05)
    result = read(output)
    assert len(result) == 2 * (48 + RATE // 2)
    assert all(a == -b for a, b in zip(result[::2], result[1::2]))


def test_many_pauses_finish_quickly(tmp_path):
    source, output = tmp_path / "a.wav", tmp_path / "b.wav"
    write(source, bytes(RATE * 2 * 1800))
    ranges = [[i / 2, i / 2 + 0.4] for i in range(3600)]
    started = time.monotonic()
    audioEditing.write_ranges(source, output, ranges, 0.005)
    assert time.monotonic() - started < 30
    assert len(read(output)) == 3600 * round(0.4 * RATE)


def test_other_sample_width_is_refused(tmp_path):
    source = tmp_path / "a.wav"
    write(source, bytes(300), width=3)
    with pytest.raises(ValueError, match="16 bits"):
        audioEditing.write_ranges(source, tmp_path / "b.wav", [[0.0, 0.001]], 0)


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="POSIX")
def test_abandoned_job_stops_grandchildren(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "worker-k3s"))
    import service

    code = ("import subprocess,sys;p=subprocess.Popen(['sleep','60']);"
            "print(p.pid,flush=True);p.wait()")
    with pytest.raises(BrokenPipeError):
        with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                              start_new_session=True) as child, service.stop_group(child):
            grandchild = int(child.stdout.readline())
            raise BrokenPipeError
    assert child.returncode == -signal.SIGKILL
    for _ in range(50):
        try:
            state = Path(f"/proc/{grandchild}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except FileNotFoundError:
            return
        if state == "Z":
            return
        time.sleep(0.1)
    pytest.fail("FFmpeg continuou rodando")

"""Encurta somente pausas longas e registra a transformação da linha do tempo."""

import json
import math
import re
import subprocess
import sys
import wave
from array import array
from pathlib import Path

from . import ui_events

BLOCK_FRAMES = 1 << 20


def retained_ranges(duration, silences, keep):
    ranges = []
    cursor = 0.0
    for start, end in silences:
        start, end = max(cursor, start), min(duration, end)
        if end - start <= keep:
            continue
        left, right = start + keep / 2, end - keep / 2
        if left > cursor:
            ranges.append([cursor, left])
        cursor = right
    if cursor < duration:
        ranges.append([cursor, duration])
    return ranges or [[0.0, duration]]


def map_time(timestamp, ranges):
    elapsed = 0.0
    for start, end in ranges:
        if timestamp < start:
            return elapsed
        if timestamp <= end:
            return elapsed + timestamp - start
        elapsed += end - start
    return elapsed


def ramp(block, channels, size, fade_in):
    """Aplica um fade linear nas primeiras ou nas últimas `size` amostras do bloco."""
    samples = array("h", block)
    if sys.byteorder == "big":
        samples.byteswap()
    total = len(samples) // channels
    for i in range(size):
        frame = i if fade_in else total - size + i
        gain = (i if fade_in else size - i) / size
        for c in range(frame * channels, (frame + 1) * channels):
            samples[c] = round(samples[c] * gain)
    if sys.byteorder == "big":
        samples.byteswap()
    return samples.tobytes()


def write_ranges(source, output, ranges, fade):
    """Copia os trechos em uma única passada; o custo não cresce com o número de pausas."""
    label = "Editando pausas"
    duration = sum(b - a for a, b in ranges)
    with wave.open(str(source), "rb") as src:
        # Conferido antes de criar a saída.
        if src.getsampwidth() != 2:
            raise ValueError("Áudio: a edição de pausas exige PCM de 16 bits.")
    with wave.open(str(source), "rb") as src, wave.open(str(output), "wb") as out:
        rate, channels, frames = src.getframerate(), src.getnchannels(), src.getnframes()
        out.setparams((channels, 2, rate, 0, "NONE", ""))
        written, reported = 0, 0
        ui_events.emit(
            "progress", state="processing", label=label, processed=0, duration=duration, percent=0
        )
        for a, b in ranges:
            start, end = min(frames, round(a * rate)), min(frames, round(b * rate))
            edge = min(round(fade * rate), (end - start) // 2)
            src.setpos(start)
            # As pontas com fade são lidas à parte; o miolo é copiado sem alteração.
            for count, fade_in in ((edge, True), (end - start - 2 * edge, None), (edge, False)):
                while count > 0:
                    size = count if fade_in is not None else min(count, BLOCK_FRAMES)
                    block = src.readframes(size)
                    if len(block) != size * channels * 2:
                        raise ValueError("Áudio: arquivo de mixagem incompleto.")
                    if fade_in is not None:
                        block = ramp(block, channels, size, fade_in)
                    out.writeframesraw(block)
                    count -= size
                    written += size
            if written - reported >= rate * 60:
                reported = written
                processed = min(written / rate, duration)
                ui_events.emit(
                    "progress",
                    state="processing",
                    label=label,
                    processed=processed,
                    duration=duration,
                    percent=100 * processed / duration,
                )


def edit_pauses(source, duration, config, run_ffmpeg):
    numbers = [
        float(config[k])
        for k in (
            "silence_threshold_db",
            "minimum_silence_seconds",
            "keep_silence_seconds",
            "fade_seconds",
        )
    ]
    threshold, minimum, keep, fade = numbers
    if (
        not all(math.isfinite(n) for n in numbers)
        or threshold >= 0
        or not 0 <= fade <= 0.05
        or keep < 0.1
        or minimum <= keep
    ):
        raise ValueError(
            "Áudio: limiar negativo, pausa mínima maior que a margem (>=0.1s) e fade de 0 a 0.05s são obrigatórios."
        )
    identity = [[0.0, duration]]
    if not config.get("remove_silence", False):
        return source, identity
    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-i",
            str(source),
            "-af",
            f"silencedetect=noise={threshold}dB:d={minimum}",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        text=True,
        check=True,
    )
    silences = []
    start = None
    for line in result.stderr.splitlines():
        match = re.search(r"silence_start: ([\d.]+)", line)
        if match:
            start = float(match.group(1))
        match = re.search(r"silence_end: ([\d.]+)", line)
        if match and start is not None:
            silences.append((start, float(match.group(1))))
            start = None
    if start is not None:
        silences.append((start, duration))
    ranges = retained_ranges(duration, silences, keep)
    if ranges == identity:
        return source, ranges
    output = Path(source).with_suffix(".edited.wav")
    write_ranges(source, output, ranges, fade)
    return str(output), ranges


def save_timeline(path, ranges):
    Path(path).write_text(json.dumps(ranges), encoding="utf-8")

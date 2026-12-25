"""Split each track on sustained quiet, keeping all original PCM samples."""

import io
import subprocess
import wave
import numpy as np

RATE = 16000
BYTES_PER_SECOND = RATE * 2
QUIET_SAMPLES = RATE * 5
QUIET_PEAK = 103  # approximately -50 dBFS in signed 16-bit PCM


def windows(reader, minimum):
    if minimum <= 0:
        raise ValueError("invalid minimum")
    pending = b""
    while True:
        stream = io.BytesIO()
        count = quiet = 0
        eof = False
        with wave.open(stream, "wb") as wav:
            wav.setparams((1, 2, RATE, 0, "NONE", ""))
            while True:
                # Read up to the minimum first. Only count quiet after it.
                size = min(RATE, minimum - count) if count < minimum else RATE
                block = pending or reader.read(size * 2)
                pending = b""
                if not block:
                    eof = True
                    break
                if len(block) % 2:
                    raise ValueError("incomplete sample")
                if count >= minimum:
                    samples = np.frombuffer(block, dtype="<i2")
                    loud = np.flatnonzero(
                        (samples > QUIET_PEAK) | (samples < -QUIET_PEAK)
                    )
                    # A read spans at most one second. A five-second pause
                    # can only finish in the leading quiet portion.
                    leading = int(loud[0]) if loud.size else len(samples)
                    if quiet + leading >= QUIET_SAMPLES:
                        cut = (QUIET_SAMPLES - quiet) * 2
                        pending = block[cut:]
                        wav.writeframesraw(block[:cut])
                        count += cut // 2
                        break
                    quiet = (
                        len(samples) - int(loud[-1]) - 1
                        if loud.size
                        else quiet + leading
                    )
                wav.writeframesraw(block)
                count += len(block) // 2
        if count:
            yield stream.getvalue(), count
        if eof:
            return


def transcribe_pcm(reader, engine, seconds=300):
    from src.stt_recovery import segment_dict

    frames = 0
    segments = []
    for block, count in windows(reader, int(seconds * RATE)):
        offset = frames / RATE
        frames += count
        response = engine.transcribe_chunk(block, language="pt", return_metadata=True)
        del block
        segments.extend(segment_dict(item, offset) for item in response["segments"])
    if not frames:
        raise ValueError("no samples")
    return {
        "segments": segments,
        "duration": frames / RATE,
        "language": "pt",
        "text": " ".join(item["text"] for item in segments).strip(),
    }


def transcribe_upload(source, engine):
    # Seekable upload, no extra in-memory copy of the original compressed track.
    source.seek(0)
    command = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-threads",
        "1",
        "-i",
        "pipe:0",
        "-map",
        "0:a:0",
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(RATE),
        "-f",
        "s16le",
        "pipe:1",
    ]
    with subprocess.Popen(
        command, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as proc:
        result = transcribe_pcm(proc.stdout, engine)
        if proc.wait():
            raise RuntimeError("ffmpeg decode failed")
    return result

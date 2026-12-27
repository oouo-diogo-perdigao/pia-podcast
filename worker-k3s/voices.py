"""Find who spoke when in a single mixed track. CPU only: NumPy and ONNX Runtime.

A segmentation model separates the voices inside short windows. A voice model turns each of
them into a vector, and the vectors are grouped over the whole session. Overlapping speech is
kept in the timeline, but it never feeds a voice vector.
"""

import json
from functools import lru_cache
from pathlib import Path

import numpy as np

RATE = 16000
WINDOW = 10 * RATE
HOP = 5 * RATE
# Frame geometry of pyannote segmentation 3.0.
FIELD, SHIFT = 991, 270
FRAME = SHIFT / RATE
POWERSET = np.array(
    [[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1], [1, 1, 0], [1, 0, 1], [0, 1, 1]], dtype=bool
)
MIN_VOICE = 0.8  # Seconds of clean speech needed for a voice vector.
SOLID_VOICE = 2.0  # Only these vectors decide the groups. Shorter ones join the closest group.
THRESHOLD = 0.45  # Cosine similarity below which two groups are different people.
MIN_SPEAKER = 20.0  # Seconds. Smaller groups are laughter, noise and leftovers.
SUGGEST, MARGIN = 0.5, 0.08


def session(path, threads=0):
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    return ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])


@lru_cache(1)
def mel_bank(bins=80, size=512, low=20.0, high=RATE / 2):
    mel = lambda hz: 1127.0 * np.log(1.0 + hz / 700.0)
    edges = np.linspace(mel(low), mel(high), bins + 2)
    points = mel(np.arange(size // 2) * RATE / size)
    left, center, right = edges[:-2, None], edges[1:-1, None], edges[2:, None]
    bank = np.minimum((points - left) / (center - left), (right - points) / (right - center))
    return np.pad(np.maximum(bank, 0), ((0, 0), (0, 1))).astype(np.float32)


def fbank(samples):
    """Kaldi log mel filter bank (25 ms every 10 ms), the input of the voice model."""
    if len(samples) < 400:
        return np.zeros((0, 80), np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(samples, 400)[::160] * 32768.0
    frames = frames - frames.mean(1, keepdims=True)
    frames = np.concatenate([frames[:, :1] * 0.03, frames[:, 1:] - 0.97 * frames[:, :-1]], 1)
    power = np.abs(np.fft.rfft(frames * np.hamming(400), 512, axis=1)) ** 2
    return np.log(np.maximum(power @ mel_bank().T, 1.1920929e-07)).astype(np.float32)


def piece(audio, start, size=WINDOW):
    """Float samples of one window. Accepts a 16-bit memory map, so a long session stays on disk."""
    part = np.asarray(audio[start : start + size])
    return part.astype(np.float32) / 32768.0 if part.dtype.kind == "i" else part


def segment_windows(audio, model, progress=None, batch=8):
    """Yield (start sample, active[frames, 3]) for each window."""
    starts = range(0, max(1, len(audio) - WINDOW + HOP), HOP)
    name = model.get_inputs()[0].name
    for index in range(0, len(starts), batch):
        group = starts[index : index + batch]
        block = np.zeros((len(group), 1, WINDOW), np.float32)
        for row, start in enumerate(group):
            part = piece(audio, start)
            block[row, 0, : len(part)] = part
        scores = model.run(None, {name: block})[0]
        for start, score in zip(group, scores):
            yield start, POWERSET[score.argmax(1)]
        if progress:
            progress(min(1.0, (index + batch) / len(starts)))


def voice_vectors(audio, windows, model):
    """One vector per local voice with enough speech outside overlaps."""
    name = model.get_inputs()[0].name
    items = []
    for number, (start, active) in enumerate(windows):
        alone = active & (active.sum(1, keepdims=True) == 1)
        seconds = alone.sum(0) * FRAME
        if seconds.max() < MIN_VOICE:
            continue
        features = fbank(piece(audio, start))
        centers = (np.arange(len(features)) * 160 + 200 - FIELD / 2) / SHIFT
        frames = np.clip(np.rint(centers).astype(int), 0, len(active) - 1)
        for local in range(3):
            if seconds[local] < MIN_VOICE:
                continue
            chosen = features[alone[frames, local]]
            if len(chosen) < 50:
                continue
            vector = model.run(None, {name: (chosen - chosen.mean(0))[None]})[0][0]
            items.append((number, local, float(seconds[local]), vector / np.linalg.norm(vector)))
    return items


def group_vectors(vectors, weights, threshold=THRESHOLD):
    """Average-linkage clustering on cosine similarity. Returns a label per vector."""
    count = len(vectors)
    if not count:
        return np.zeros(0, int)
    totals = np.asarray(vectors, np.float32) * np.asarray(weights, np.float32)[:, None]
    mass = np.asarray(weights, np.float32).copy()
    # For unit vectors the mean pairwise similarity is the product of the weighted means.
    means = totals / mass[:, None]
    similar = means @ means.T
    np.fill_diagonal(similar, -np.inf)
    best = similar.argmax(1)
    value = similar[np.arange(count), best]
    labels = np.arange(count)
    alive = np.ones(count, bool)
    while alive.sum() > 1:
        a = int(value.argmax())
        if value[a] < threshold:
            break
        b = int(best[a])
        totals[a] += totals[b]
        mass[a] += mass[b]
        labels[labels == b] = a
        alive[b] = False
        similar[b] = similar[:, b] = -np.inf
        value[b] = -np.inf
        row = (totals / mass[:, None]) @ (totals[a] / mass[a])
        row[~alive] = row[a] = -np.inf
        similar[a] = similar[:, a] = row
        stale = alive & ((best == a) | (best == b))
        stale[a] = True
        for index in np.flatnonzero(stale):
            best[index] = similar[index].argmax()
            value[index] = similar[index, best[index]]
        better = alive & (row > value)
        best[better], value[better] = a, row[better]
    return np.unique(labels, return_inverse=True)[1]


def centroid(vectors, weights):
    total = (np.asarray(vectors) * np.asarray(weights)[:, None]).sum(0)
    return total / np.linalg.norm(total)


def assign_voices(items, threshold=THRESHOLD, min_speaker=MIN_SPEAKER):
    """Map (window, local voice) to a speaker. Speakers are sorted by speaking time."""
    solid = [i for i in items if i[2] >= SOLID_VOICE] or items
    if not solid:
        return {}, []
    labels = group_vectors([i[3] for i in solid], [i[2] for i in solid], threshold)
    # Windows overlap by half, so each second of speech is counted twice.
    size = [sum(i[2] for i, l in zip(solid, labels) if l == n) / 2 for n in range(labels.max() + 1)]
    kept = [n for n in np.argsort(size)[::-1] if size[n] >= min_speaker] or [int(np.argmax(size))]
    centers = np.array([centroid([i[3] for i, l in zip(solid, labels) if l == n],
                                 [i[2] for i, l in zip(solid, labels) if l == n]) for n in kept])
    mapping, used = {}, {}
    for number, local, seconds, vector in sorted(items, key=lambda i: -i[2]):
        # Two voices separated inside one window are two people.
        for choice in np.argsort(centers @ vector)[::-1]:
            if (number, int(choice)) not in used:
                mapping[number, local] = int(choice)
                used[number, int(choice)] = True
                break
    return mapping, centers


def timeline(windows, mapping, speakers, samples):
    """Average the windows into activity[frames, speakers]."""
    total = int(samples / SHIFT) + 1
    votes = np.zeros((total, speakers), np.float32)
    seen = np.zeros((total, 1), np.float32)
    for number, (start, active) in enumerate(windows):
        first = round(start / SHIFT)
        size = min(len(active), total - first)
        seen[first : first + size] += 1
        for local in range(3):
            speaker = mapping.get((number, local))
            if speaker is not None:
                votes[first : first + size, speaker] += active[:size, local]
    return votes / np.maximum(seen, 1)


def label_words(words, activity):
    """Give each [start, end, text] word a speaker, then smooth isolated flips."""
    if not words:
        return []
    offset = FIELD / 2 / RATE
    sums = np.vstack([np.zeros((1, activity.shape[1])), np.cumsum(activity, 0, dtype=np.float64)])
    last = len(activity)
    labels, sure = [], []
    for start, end, _ in words:
        for margin in (0.0, 0.25, 1.0):
            a = min(last - 1, max(0, int((start - margin - offset) / FRAME)))
            b = min(last, max(a + 1, int((end + margin - offset) / FRAME) + 1))
            score = sums[b] - sums[a]
            if score.max() > 0.25:
                break
        ranked = np.sort(score)[::-1]
        labels.append(int(score.argmax()) if ranked[0] > 0 else -1)
        sure.append(ranked[0] - (ranked[1] if len(ranked) > 1 else 0) > 0.6 * max(ranked[0], 1e-6))
    for index, label in enumerate(labels):
        if label < 0:
            labels[index] = labels[index - 1] if index else next((l for l in labels if l >= 0), 0)
    # One or two doubtful words between words of the same person belong to that person.
    index = 0
    while index < len(labels):
        end = index
        while end < len(labels) and labels[end] == labels[index]:
            end += 1
        if 0 < index and end < len(labels) and labels[index - 1] == labels[end] and end - index <= 2 \
                and not all(sure[index:end]) and words[end][0] - words[index - 1][1] < 1.5:
            labels[index:end] = [labels[end]] * (end - index)
        index = end
    return labels


def phrases(words, labels, pause=1.0, longest=12.0):
    """Join words of one person into caption-sized phrases."""
    result = []
    for (start, end, text), speaker in zip(words, labels):
        last = result[-1] if result else None
        if last and last["speaker"] == speaker and start - last["end"] < pause \
                and end - last["start"] <= longest \
                and not (last["text"][-1:] in ".?!…" and last["end"] - last["start"] >= 4):
            last["text"] += text
            last["end"] = max(end, last["end"])
        elif text.strip():
            result.append({"start": start, "end": max(end, start + 0.02), "speaker": int(speaker),
                           "text": text.lstrip()})
    return [{**p, "text": p["text"].strip()} for p in result]


def suggest(centers, people):
    """Match speakers to known voices, one name per speaker. Unsure matches stay empty."""
    result = [{"name": None, "score": None} for _ in centers]
    if not len(centers) or not people:
        return result
    names = [p["name"] for p in people]
    scores = np.asarray(centers) @ np.array([p["vector"] for p in people], np.float32).T
    for flat in np.argsort(scores, axis=None)[::-1]:
        speaker, person = np.unravel_index(flat, scores.shape)
        score = float(scores[speaker, person])
        if score < SUGGEST:
            break
        others = np.delete(scores[speaker], person)
        if result[speaker]["name"] or (len(others) and score - others.max() < MARGIN):
            continue
        # Two groups may be the same person, so a name can repeat. The user confirms each one.
        result[speaker] = {"name": names[person], "score": round(score, 3)}
    return result


def samples_for(phrases_, activity, speaker, count=3):
    """Longest phrases where only this person speaks, spread over the session."""
    offset = FIELD / 2 / RATE
    clean = []
    for p in phrases_:
        if p["speaker"] != speaker or p["end"] - p["start"] < 2:
            continue
        a, b = (max(0, int((p[k] - offset) / FRAME)) for k in ("start", "end"))
        part = activity[a : max(b, a + 1)]
        if len(part):
            alone = part[:, speaker].mean() - np.delete(part, speaker, 1).sum(1).mean()
            clean.append((alone * min(p["end"] - p["start"], 8), p))
    clean.sort(key=lambda c: -c[0])
    chosen = []
    for _, p in clean:
        if all(abs(p["start"] - o["start"]) > 60 for o in chosen):
            chosen.append(p)
        if len(chosen) == count:
            break
    if not chosen:
        chosen = [c[1] for c in clean[:count]] or [p for p in phrases_ if p["speaker"] == speaker][:count]
    return [{k: p[k] for k in ("start", "end", "text")} for p in sorted(chosen, key=lambda p: p["start"])]


def diarize(audio, segmentation, voice, progress=None, threshold=THRESHOLD):
    """Return activity[frames, speakers] and one vector per speaker."""
    tell = progress or (lambda _value: None)
    windows = list(segment_windows(audio, segmentation, lambda p: tell(p * 0.4)))
    items = []
    for index in range(0, len(windows), 50):
        part = voice_vectors(audio, windows[index : index + 50], voice)
        items += [(number + index, *rest) for number, *rest in part]
        tell(0.4 + 0.6 * min(1.0, (index + 50) / len(windows)))
    mapping, centers = assign_voices(items, threshold)
    return timeline(windows, mapping, len(centers), len(audio)), centers


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))

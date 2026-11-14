"""Analyze the source recording, then plan and export lyric-safe MP3 clips."""

import argparse
from bisect import bisect_right
from hashlib import file_digest
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import wave

SAMPLE_RATE = 48_000
ID_PATTERN = re.compile(r"C[0-9]{3,}")


def ffmpeg_executable():
    executable = shutil.which("ffmpeg")
    if executable:
        return executable
    try:
        from imageio_ffmpeg import get_ffmpeg_exe
    except ImportError as exc:
        raise ValueError("FFmpeg is required. Install it or install imageio-ffmpeg.") from exc
    return get_ffmpeg_exe()


def ffmpeg(*args, input_data=None):
    result = subprocess.run(
        [ffmpeg_executable(), "-hide_banner", "-loglevel", "error", "-nostdin", *args],
        input=input_data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", errors="replace").strip())
    return result.stdout


def decode(source, target):
    ffmpeg("-i", str(source), "-map", "0:a:0", "-ar", str(SAMPLE_RATE),
           "-ac", "2", "-c:a", "pcm_s16le", str(target))
    with wave.open(str(target), "rb") as audio:
        frames = audio.getnframes()
    if frames == 0:
        raise ValueError("Source contains no decoded samples.")
    return frames


def source_hash(source):
    with source.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def measure_rhythm(pcm):
    try:
        import numpy as np
    except ImportError as exc:
        raise ValueError("Install numpy in the analysis environment.") from exc

    # Use stereo spectral magnitudes so out-of-phase channels still contribute.
    audio = np.frombuffer(pcm, dtype="<i2").reshape(-1, 2) / 32768
    hop = SAMPLE_RATE // 100
    size = 2048
    centers = np.arange(0, len(audio), hop)
    padding = size // 2
    padded = np.pad(audio, ((padding, padding), (0, 0)))
    windows = np.lib.stride_tricks.sliding_window_view(padded, size, axis=0)
    window = np.hanning(size)
    previous = np.zeros(size // 2 + 1)
    flux = np.empty(len(centers))
    for first in range(0, len(centers), 512):
        indices = centers[first:first + 512]
        spectra = np.abs(np.fft.rfft(windows[indices] * window)).mean(axis=1)
        compressed = np.log1p(spectra)
        change = np.diff(compressed, axis=0, prepend=previous[None, :])
        flux[first:first + len(indices)] = np.maximum(change, 0).mean(axis=1)
        previous = compressed[-1]
    flux[0] = 0
    threshold = max(float(np.quantile(flux, 0.75)), float(flux.max()) * 0.06)
    peaks = np.flatnonzero(
        (flux[1:-1] > flux[:-2]) & (flux[1:-1] >= flux[2:])
        & (flux[1:-1] > threshold)
    ) + 1
    onsets = []
    for peak in peaks:
        if not onsets or peak - onsets[-1] >= 5:
            onsets.append(peak)
        elif flux[peak] > flux[onsets[-1]]:
            onsets[-1] = peak

    tempo = None
    beats = []
    # Estimate a dominant period and phase, then snap only to nearby onsets.
    # These are review candidates; meter and variable-tempo sections need their own evidence.
    if len(onsets) >= 4 and len(flux) >= 200:
        centered = flux - flux.mean()
        spectrum = np.fft.rfft(centered, n=2 * len(flux))
        correlation = np.fft.irfft(abs(spectrum) ** 2)[:len(flux)]
        lags = np.arange(30, 121)
        lag = int(lags[np.argmax(correlation[lags])])
        if correlation[lag] > 0.15 * correlation[0]:
            tempo = round(6000 / lag, 2)
            phase_energy = np.bincount(np.arange(len(flux)) % lag, weights=flux)
            phase = int(np.argmax(phase_energy))
            for predicted in range(phase, len(flux), lag):
                left = max(0, predicted - 6)
                right = min(len(flux), predicted + 7)
                peak = left + int(np.argmax(flux[left:right]))
                if flux[peak] > threshold:
                    beats.append(peak)

    return {
        "bpm_estimate": tempo,
        "beat_candidates_seconds": [round(beat / 100, 3) for beat in beats],
        "onset_candidates_seconds": [round(onset / 100, 3) for onset in onsets],
        "rms_per_second": [
            round(float(np.sqrt(np.mean(audio[start:start + SAMPLE_RATE] ** 2))), 6)
            for start in range(0, len(audio), SAMPLE_RATE)
        ],
    }


def analyze(source):
    with tempfile.TemporaryDirectory() as temporary:
        pcm = Path(temporary) / "master.wav"
        frames = decode(source, pcm)
        with wave.open(str(pcm), "rb") as audio:
            rhythm = measure_rhythm(audio.readframes(frames))

    metadata = ffmpeg("-i", str(source), "-map_metadata", "0", "-f", "ffmetadata", "-")
    return {
        "sample_rate": SAMPLE_RATE,
        "frames": frames,
        "source_sha256": source_hash(source),
        "duration_seconds": frames / SAMPLE_RATE,
        "ffmetadata": metadata.decode("utf-8", errors="replace"),
        **rhythm,
    }


def transcribe(source, model, language):
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise ValueError("Install faster-whisper to enable local transcription.") from exc
    recognizer = WhisperModel(model, device="cpu", compute_type="int8")
    segments, info = recognizer.transcribe(
        str(source), language=language, word_timestamps=True, vad_filter=False,
    )
    return {
        "language": info.language,
        "language_probability": info.language_probability,
        "segments": [
            {
                "start": segment.start,
                "end": segment.end,
                "text": segment.text,
                "words": [
                    {"start": word.start, "end": word.end,
                     "text": word.word, "probability": word.probability}
                    for word in segment.words or []
                ],
            }
            for segment in segments
        ],
    }


def sample(seconds):
    return round(float(seconds) * SAMPLE_RATE)


def protected_ranges(brief, total):
    status = brief["lyrics_status"]
    raw_ranges = brief["protected"]
    if status == "instrumental" and raw_ranges:
        raise ValueError("Instrumental timelines must have an empty protected list.")
    if status == "verified" and not raw_ranges:
        raise ValueError("Verified sung lyrics require protected phrase ranges.")
    if status not in {"verified", "instrumental"}:
        raise ValueError("Resolve uncertain lyric ranges before planning the final split.")
    spans = sorted((sample(item["start"]), sample(item["end"])) for item in raw_ranges)
    merged = []
    for start, end in spans:
        if not 0 <= start < end <= total:
            raise ValueError("A protected phrase range falls outside the recording.")
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def plan(brief):
    total = int(brief["frames"])
    preferred = sample(brief.get("preferred_seconds", 15))
    maximum = sample(brief["max_seconds"])
    minimum = sample(brief.get("preferred_min_seconds", 4))
    if total <= 0 or not 0 < minimum <= preferred <= maximum:
        raise ValueError("Require a positive recording and 0 < minimum <= preferred <= maximum.")

    digest = brief["source_sha256"]
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Use the source SHA-256 from analyze.")
    spans = protected_ranges(brief, total)
    phrase_starts = [start for start, _ in spans]
    candidates = {0: (0.0, "source start"), total: (0.0, "source end")}
    for candidate in brief["candidates"]:
        position = sample(candidate["time"])
        quality = float(candidate["quality"])
        if not 0 < position < total or not 0 <= quality <= 1:
            raise ValueError("Each cut candidate needs an interior time and quality in [0, 1].")
        phrase = bisect_right(phrase_starts, position) - 1
        if phrase >= 0 and spans[phrase][0] < position < spans[phrase][1]:
            continue
        if position not in candidates or quality > candidates[position][0]:
            candidates[position] = (quality, candidate["reason"])

    required = {sample(time) for time in brief.get("required_cuts", [])}
    if not required <= candidates.keys() or required & {0, total}:
        raise ValueError("Every required cut must be a safe interior candidate.")
    points = sorted(candidates)
    previous_required = 0
    scores = [None] * len(points)
    previous = [None] * len(points)
    scores[0] = (0, 0, 0.0)
    for end_index, end in enumerate(points[1:], start=1):
        for start_index in range(end_index - 1, previous_required - 1, -1):
            duration = end - points[start_index]
            if duration > maximum:
                break
            if scores[start_index] is None:
                continue
            long_clips, short_clips, cost = scores[start_index]
            score = (
                long_clips + int(duration > preferred),
                short_clips + int(duration < minimum),
                cost + 1 - 0.45 * candidates[end][0],
            )
            if scores[end_index] is None or score < scores[end_index]:
                scores[end_index] = score
                previous[end_index] = start_index
        if end in required:
            previous_required = end_index

    if scores[-1] is None:
        raise ValueError("No complete path within the model cap. Review safe cut candidates "
                         "or choose a model mode that can contain the protected phrases.")
    ranges = []
    cursor = len(points) - 1
    while cursor:
        predecessor = previous[cursor]
        start, end = points[predecessor], points[cursor]
        ranges.append({
            "start_sample": start, "end_sample": end,
            "start_seconds": start / SAMPLE_RATE, "end_seconds": end / SAMPLE_RATE,
            "duration_seconds": (end - start) / SAMPLE_RATE,
            "end_reason": candidates[end][1],
        })
        cursor = predecessor

    return {
        "sample_rate": SAMPLE_RATE,
        "frames": total,
        "source_sha256": digest,
        "max_samples": maximum,
        "protected_samples": spans,
        "clips": [
            {"id": f"C{index:03d}", **clip}
            for index, clip in enumerate(reversed(ranges), start=1)
        ],
    }


def verify_plan(timeline):
    total = timeline["frames"]
    cap = timeline["max_samples"]
    cursor = 0
    seen = set()
    if timeline["sample_rate"] != SAMPLE_RATE:
        raise ValueError("Plan sample rate does not match the decoder.")
    for clip in timeline["clips"]:
        clip_id = clip["id"]
        start, end = clip["start_sample"], clip["end_sample"]
        if not ID_PATTERN.fullmatch(clip_id) or clip_id in seen:
            raise ValueError(f"Invalid or duplicate clip ID: {clip_id}")
        if start != cursor or not 0 < end - start <= cap:
            raise ValueError(f"Clip {clip_id} has a gap, overlap, or invalid duration.")
        if any(left < end < right for left, right in timeline["protected_samples"]):
            raise ValueError(f"Clip {clip_id} would cut through a protected lyric phrase.")
        seen.add(clip_id)
        cursor = end
    if total <= 0 or cursor != total:
        raise ValueError("Plan does not cover the whole recording.")


def export(source, timeline, output):
    verify_plan(timeline)
    if source_hash(source) != timeline["source_sha256"]:
        raise ValueError("The source is different from the analyzed recording.")
    if output.exists():
        raise ValueError("Choose a new output folder. Existing exports are preserved.")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        workspace = Path(temporary)
        pcm = workspace / "master.wav"
        if decode(source, pcm) != timeline["frames"]:
            raise ValueError("The source duration has changed. Reanalyze this recording.")
        staged = workspace / "mp3"
        staged.mkdir()
        with wave.open(str(pcm), "rb") as master:
            for clip in timeline["clips"]:
                start, end = clip["start_sample"], clip["end_sample"]
                target = staged / f'{clip["id"]}.mp3'
                master.setpos(start)
                data = master.readframes(end - start)
                ffmpeg("-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "2", "-i", "pipe:0",
                       "-map", "0:a:0", "-map_metadata", "-1",
                       "-c:a", "libmp3lame", "-q:a", "2", str(target), input_data=data)
                decoded = ffmpeg("-i", str(target), "-f", "s16le", "-")
                if len(decoded) != len(data):
                    raise ValueError(f"Decoded sample count differs for {target.name}.")
        staged.rename(output)
    return {"folder": str(output.resolve()), "clips": len(timeline["clips"])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("analyze").add_argument("source", type=Path)
    transcriber = subcommands.add_parser("transcribe")
    transcriber.add_argument("source", type=Path)
    transcriber.add_argument("--model", default="small")
    transcriber.add_argument("--language")
    subcommands.add_parser("plan").add_argument("brief", type=Path)
    exporter = subcommands.add_parser("export")
    exporter.add_argument("source", type=Path)
    exporter.add_argument("plan", type=Path)
    exporter.add_argument("output", type=Path)
    args = parser.parse_args()

    try:
        if args.command == "analyze":
            result = analyze(args.source)
        elif args.command == "transcribe":
            result = transcribe(args.source, args.model, args.language)
        elif args.command == "plan":
            result = plan(json.loads(args.brief.read_text(encoding="utf-8-sig")))
        else:
            timeline = json.loads(args.plan.read_text(encoding="utf-8-sig"))
            result = export(args.source, timeline, args.output)
    except (ValueError, TypeError, OSError, KeyError, RuntimeError, wave.Error) as exc:
        parser.exit(1, f"{exc}\n")

    print(json.dumps(result, ensure_ascii=True, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()

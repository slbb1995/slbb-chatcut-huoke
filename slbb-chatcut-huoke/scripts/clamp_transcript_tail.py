#!/usr/bin/env python3
"""Clamp minor ASR tail overruns (<= max_overrun_ms) to exact source media duration."""
import argparse
import copy
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys


def probe_duration_ms(media_path):
    media = Path(media_path).expanduser()
    if not media.is_file():
        raise ValueError(f"Media file not found: {media}")
    if not shutil.which("ffprobe"):
        raise ValueError("ffprobe unavailable")
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,duration",
         "-of", "json", str(media)],
        capture_output=True, text=True, timeout=30,
    )
    if r.returncode != 0:
        raise ValueError("ffprobe could not read media duration")
    info = json.loads(r.stdout)
    durations = []
    fmt_dur = info.get("format", {}).get("duration")
    if fmt_dur is not None:
        durations.append(float(fmt_dur))
    for stream in info.get("streams", []):
        if stream.get("codec_type") == "audio" and stream.get("duration") is not None:
            durations.append(float(stream["duration"]))
    if not durations or any(not math.isfinite(d) or d <= 0 for d in durations):
        raise ValueError("Invalid media duration from ffprobe")
    # Use the tightest duration across container and audio stream to satisfy ChatCut bounds.
    return min(durations) * 1000.0


def extract_normalized(raw):
    engine = None
    source_identity = None
    if isinstance(raw, dict):
        engine = raw.get("engine") or raw.get("provider")
        source_identity = raw.get("sourceIdentity")
        if isinstance(raw.get("content"), str):
            normalized = json.loads(raw["content"])
        elif isinstance(raw.get("utterances"), list):
            normalized = {
                "languageCode": raw.get("languageCode", "zh"),
                "utterances": raw["utterances"],
            }
        else:
            raise ValueError("Transcript JSON must contain 'utterances' list or normalized JSON 'content'")
    else:
        raise ValueError("Transcript JSON must be an object")
    if not isinstance(normalized.get("utterances"), list) or not normalized["utterances"]:
        raise ValueError("Transcript contains no utterances")
    return normalized, engine, source_identity


def clamp_normalized(normalized, source_duration_ms, *, max_overrun_ms=500.0):
    if not math.isfinite(source_duration_ms) or source_duration_ms <= 0:
        raise ValueError("source_duration_ms must be a positive finite number")
    if not math.isfinite(max_overrun_ms) or max_overrun_ms < 0:
        raise ValueError("max_overrun_ms must be non-negative")

    limit_ms = int(math.floor(source_duration_ms))
    data = copy.deepcopy(normalized)
    max_end = 0.0
    for utt in data["utterances"]:
        if "end" in utt:
            max_end = max(max_end, float(utt["end"]))
        for w in utt.get("words", []):
            if "end" in w:
                max_end = max(max_end, float(w["end"]))

    overrun_ms = round(max(0.0, max_end - limit_ms), 3)
    if overrun_ms == 0.0:
        return data, {
            "status": "ok_no_change",
            "limit_ms": limit_ms,
            "original_max_end_ms": max_end,
            "overrun_ms": 0.0,
            "clamped_utterances": 0,
            "clamped_words": 0,
        }
    if overrun_ms > max_overrun_ms:
        raise ValueError(
            f"Tail overrun {overrun_ms:.3f}ms exceeds safe limit {max_overrun_ms:.3f}ms "
            f"(max_end={max_end}ms, source_limit={limit_ms}ms); inspect timebase instead of truncating"
        )

    clamped_u = 0
    clamped_w = 0
    for utt in data["utterances"]:
        if "end" in utt and float(utt["end"]) > limit_ms:
            utt["end"] = limit_ms
            if "start" in utt and float(utt["start"]) > limit_ms:
                utt["start"] = limit_ms
            clamped_u += 1
        for w in utt.get("words", []):
            if "end" in w and float(w["end"]) > limit_ms:
                w["end"] = limit_ms
                if "start" in w and float(w["start"]) > limit_ms:
                    w["start"] = limit_ms
                clamped_w += 1
        # Keep utterance end aligned with last word end if words exist.
        words = utt.get("words", [])
        if words and "end" in utt:
            last_end = max(float(w.get("end", 0)) for w in words)
            if float(utt["end"]) < last_end:
                utt["end"] = min(limit_ms, last_end)

    return data, {
        "status": "clamped",
        "limit_ms": limit_ms,
        "original_max_end_ms": max_end,
        "overrun_ms": overrun_ms,
        "clamped_utterances": clamped_u,
        "clamped_words": clamped_w,
    }


def build_replace_payload(normalized, *, engine, asset=None, source_identity=None, project_id=None):
    if not engine or not str(engine).strip():
        raise ValueError("Actual ASR engine/provider is required; read it from artifactPath and never guess")
    payload = {
        "action": "replace",
        "format": "normalized",
        "replace": True,
        "retime": False,
        "engine": str(engine).strip(),
        "content": json.dumps(normalized, ensure_ascii=False),
    }
    if asset:
        payload["asset"] = asset
    if source_identity:
        payload["sourceIdentity"] = source_identity
    if project_id:
        payload["projectId"] = project_id
    return payload


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--transcript", type=Path, required=True, help="Raw ASR artifact or normalized transcript JSON")
    src_grp = ap.add_mutually_exclusive_group(required=True)
    src_grp.add_argument("--media", type=Path, help="Source audio/video file to probe exact duration")
    src_grp.add_argument("--source-duration-ms", type=float, help="Known source duration in milliseconds")
    ap.add_argument("--max-overrun-ms", type=float, default=500.0, help="Maximum safe overrun to clamp (default: 500ms)")
    ap.add_argument("--engine", default="", help="Override/provide actual ASR engine if absent in transcript")
    ap.add_argument("--asset", default="", help="Optional ChatCut assetId for manage_transcript replace payload")
    ap.add_argument("--source-identity", default="", help="Optional sourceIdentity for manage_transcript replace payload")
    ap.add_argument("--project-id", default="", help="Optional projectId for manage_transcript replace payload")
    ap.add_argument("--emit-payload", action="store_true", help="Write/print full manage_transcript replace args JSON")
    ap.add_argument("--out", type=Path, help="Output JSON path (never overwrites --transcript)")
    args = ap.parse_args()

    try:
        src_path = args.transcript.expanduser().resolve()
        raw = json.loads(src_path.read_text(encoding="utf-8"))
        normalized, detected_engine, detected_sid = extract_normalized(raw)
        duration_ms = args.source_duration_ms if args.source_duration_ms is not None else probe_duration_ms(args.media)
        clamped, report = clamp_normalized(normalized, duration_ms, max_overrun_ms=args.max_overrun_ms)
        engine = args.engine.strip() or detected_engine or ""
        source_identity = args.source_identity.strip() or detected_sid or ""
        report["engine"] = engine or None

        output_obj = (
            build_replace_payload(
                clamped,
                engine=engine,
                asset=args.asset.strip() or raw.get("asset"),
                source_identity=source_identity,
                project_id=args.project_id.strip() or raw.get("projectId"),
            )
            if args.emit_payload
            else clamped
        )
        if args.out:
            out_path = args.out.expanduser().resolve()
            if out_path == src_path:
                raise ValueError("Refusing to overwrite original transcript backup; choose a new --out path")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(output_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            report["output"] = str(out_path)
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            report["result"] = output_obj
            print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Read-only technical export verification (format, full decode, optional audio true-peak & silence gate)."""
import argparse
from fractions import Fraction
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys


PACING_PROFILES = {
    "default": (-45.0, 1.5),
    "classroom": (-35.0, 0.30),
}


def check_audio(path, duration, *, max_true_peak_dbtp=-1.0, max_silence_seconds=None,
                silence_noise_db=None, max_trailing_silence_seconds=2.0,
                pacing_profile="default"):
    if pacing_profile not in PACING_PROFILES:
        raise ValueError("Unsupported pacing_profile: %s" % (pacing_profile,))
    prof_noise, prof_dur = PACING_PROFILES[pacing_profile]
    noise_db = prof_noise if silence_noise_db is None else silence_noise_db
    min_silence_sec = prof_dur if max_silence_seconds is None else max_silence_seconds
    if not shutil.which("ffmpeg"):
        raise ValueError("ffmpeg unavailable for audio check")
    timeout = max(60, min(3600, duration * 10 + 30))
    af = f"ebur128=peak=true,silencedetect=n={noise_db}dB:d={min_silence_sec}"
    r = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-map", "0:a:0", "-af", af, "-f", "null", "-"],
        capture_output=True, text=True, timeout=timeout,
    )
    if r.returncode != 0:
        raise ValueError("ffmpeg audio analysis failed")
    stderr = r.stderr
    lufs_m = re.search(r"Integrated loudness:\s*\n\s*I:\s*(-?\d+(?:\.\d+)?|-?inf)\s*LUFS", stderr)
    peak_m = re.search(r"True peak:\s*\n\s*Peak:\s*(-?\d+(?:\.\d+)?|-?inf)\s*dBFS", stderr)
    integrated_lufs = float(lufs_m.group(1)) if lufs_m else None
    true_peak_dbtp = float(peak_m.group(1)) if peak_m else None

    silences = []
    cur_start = None
    for line in stderr.splitlines():
        sm = re.search(r"silence_start:\s*(-?\d+(?:\.\d+)?)", line)
        if sm:
            cur_start = float(sm.group(1))
            continue
        em = re.search(r"silence_end:\s*(-?\d+(?:\.\d+)?)\s*\|\s*silence_duration:\s*(-?\d+(?:\.\d+)?)", line)
        if em:
            end_t = float(em.group(1))
            dur_t = float(em.group(2))
            start_t = cur_start if cur_start is not None else max(0.0, end_t - dur_t)
            silences.append({"start": round(start_t, 3), "end": round(end_t, 3), "duration": round(dur_t, 3)})
            cur_start = None
    if cur_start is not None and duration > cur_start:
        dur_t = duration - cur_start
        if dur_t >= min_silence_sec:
            silences.append({"start": round(cur_start, 3), "end": round(duration, 3), "duration": round(dur_t, 3)})

    errors = []
    warnings = []
    if true_peak_dbtp is None:
        errors.append("audio true peak could not be measured")
    elif math.isfinite(true_peak_dbtp) and true_peak_dbtp > max_true_peak_dbtp:
        errors.append("audio true peak %.2f dBTP exceeds limit %.2f dBTP" % (true_peak_dbtp, max_true_peak_dbtp))
    if integrated_lufs is not None and (not math.isfinite(integrated_lufs) or integrated_lufs <= -65.0):
        errors.append("audio appears silent (%.1f LUFS)" % integrated_lufs)

    for seg in silences:
        if abs(seg["end"] - duration) <= 0.25 and seg["duration"] > max_trailing_silence_seconds:
            errors.append("trailing silence %.2fs exceeds %.2fs" % (seg["duration"], max_trailing_silence_seconds))
        elif pacing_profile == "default" or seg["duration"] >= 1.5:
            warnings.append("long silence %.2fs at %.2f..%.2fs" % (seg["duration"], seg["start"], seg["end"]))

    long_silences = [s for s in silences if s["duration"] >= 1.5] if pacing_profile == "classroom" else silences
    metrics = {
        "integrated_lufs": integrated_lufs if (integrated_lufs is not None and math.isfinite(integrated_lufs)) else None,
        "true_peak_dbtp": true_peak_dbtp if (true_peak_dbtp is not None and math.isfinite(true_peak_dbtp)) else None,
        "max_true_peak_limit_dbtp": max_true_peak_dbtp,
        "long_silences": long_silences,
    }
    if pacing_profile == "classroom":
        gt_035 = [s for s in silences if s["duration"] > 0.35]
        max_sil = round(max((s["duration"] for s in silences), default=0.0), 3)
        total_sil = round(sum(s["duration"] for s in silences), 3)
        metrics["short_silence_stats"] = {
            "noise_db": noise_db,
            "min_duration_sec": min_silence_sec,
            "count_ge_min": len(silences),
            "count_gt_035": len(gt_035),
            "max_silence_sec": max_sil,
            "total_silence_sec": total_sil,
            "gt_035_silences": gt_035,
        }
        if gt_035:
            warnings.append(
                "classroom pacing: %d silence(s) > 0.35s (max %.2fs, total %.2fs)" % (len(gt_035), max_sil, total_sil)
            )
    return metrics, errors, warnings


def verify(path, expected_duration=None, decode=False, *, expected_width=1080,
           expected_height=1920, expected_fps=30, expected_codec="h264",
           audio_check=False, max_true_peak_dbtp=-1.0, max_silence_seconds=None,
           silence_noise_db=None, max_trailing_silence_seconds=2.0,
           pacing_profile="default"):
    if (expected_width <= 0 or expected_height <= 0 or
            not math.isfinite(expected_fps) or expected_fps <= 0 or not expected_codec.strip()):
        raise ValueError("Expected dimensions, fps and codec must be valid positive values/nonempty text")
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError("Nonempty video file required")
    if not shutil.which("ffprobe"):
        raise ValueError("ffprobe unavailable")
    r = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise ValueError("ffprobe could not read the media")
    info = json.loads(r.stdout)
    streams = info.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), {})
    errors = []
    warnings = []
    if v.get("codec_name") != expected_codec:
        errors.append("video codec is not " + expected_codec)
    if (v.get("width"), v.get("height")) != (expected_width, expected_height):
        errors.append("resolution is not %sx%s" % (expected_width, expected_height))
    try:
        fps = float(Fraction(v.get("avg_frame_rate", "0/1")))
    except (ValueError, ZeroDivisionError):
        fps = 0
    if abs(fps - expected_fps) > 0.01:
        errors.append("frame rate is not %sfps" % expected_fps)
    if not a:
        errors.append("audio stream missing")
    duration = float(info.get("format", {}).get("duration", 0))
    if not math.isfinite(duration) or duration <= 0:
        errors.append("invalid duration")
    if expected_duration is not None:
        if not math.isfinite(expected_duration) or expected_duration <= 0:
            raise ValueError("Expected duration must be a positive finite number")
        tolerance = max(2 / expected_fps, 0.1)
        if abs(duration - expected_duration) > tolerance:
            errors.append("duration differs from main-track duration by more than %.3fs" % tolerance)
        for key, s in (("video", v), ("audio", a)):
            if s.get("duration") is not None:
                sd = float(s["duration"])
                if abs(sd - expected_duration) > tolerance:
                    errors.append(key + " stream duration differs from main track")
    fmt = info.get("format", {}).get("format_name", "")
    if "mp4" not in fmt.split(","):
        errors.append("container is not MP4-compatible")
    decoded = False
    if decode:
        if not shutil.which("ffmpeg"):
            raise ValueError("ffmpeg unavailable for decode check")
        timeout = max(60, min(3600, duration * 10 + 30))
        d = subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-map", "0:v:0",
                            "-map", "0:a:0?", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=timeout)
        decoded = d.returncode == 0 and not d.stderr.strip()
        if not decoded:
            errors.append("full decode reported an error")

    audio_metrics = None
    unverified = ["caption accuracy and pixels", "picture quality and sync", "audible mix and clipping"]
    if audio_check and a and math.isfinite(duration) and duration > 0:
        audio_metrics, a_errors, a_warnings = check_audio(
            path, duration,
            max_true_peak_dbtp=max_true_peak_dbtp,
            max_silence_seconds=max_silence_seconds,
            silence_noise_db=silence_noise_db,
            max_trailing_silence_seconds=max_trailing_silence_seconds,
            pacing_profile=pacing_profile,
        )
        errors.extend(a_errors)
        warnings.extend(a_warnings)
        unverified = ["caption accuracy and pixels", "picture quality and sync", "subjective audible mix balance"]

    result = {
        "technical_pass": not errors,
        "file": str(path.resolve()),
        "duration_seconds": duration,
        "expected": {"width": expected_width, "height": expected_height,
                     "fps": expected_fps, "codec": expected_codec},
        "codec": v.get("codec_name"), "width": v.get("width"), "height": v.get("height"),
        "fps": fps, "audio_present": bool(a), "decode_checked": decode,
        "decode_pass": decoded if decode else None,
        "audio_checked": bool(audio_check and a),
        "errors": errors, "warnings": warnings, "unverified": unverified,
    }
    if audio_metrics is not None:
        result["audio_metrics"] = audio_metrics
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("file", type=Path)
    ap.add_argument("--expected-duration", type=float)
    ap.add_argument("--expected-width", type=int, default=1080)
    ap.add_argument("--expected-height", type=int, default=1920)
    ap.add_argument("--expected-fps", type=float, default=30)
    ap.add_argument("--expected-codec", default="h264", help="ffprobe codec name; default: h264")
    ap.add_argument("--decode", action="store_true")
    ap.add_argument("--audio-check", action=argparse.BooleanOptionalAction, default=True,
                    help="Run ffmpeg ebur128 true-peak & silencedetect gate (default: enabled)")
    ap.add_argument("--max-true-peak", type=float, default=-1.0, help="Max allowed true peak dBTP (default: -1.0)")
    ap.add_argument("--max-silence", type=float, default=None,
                    help="Silence detection threshold seconds (default: 1.5; classroom: 0.30)")
    ap.add_argument("--silence-noise-db", type=float, default=None,
                    help="Silence noise floor dB (default: -45.0; classroom: -35.0)")
    ap.add_argument("--pacing-profile", choices=tuple(PACING_PROFILES), default="default",
                    help="Audio silence pacing profile: default (-45dB/1.5s) or classroom (-35dB/0.30s)")
    args = ap.parse_args()
    try:
        result = verify(args.file.expanduser(), args.expected_duration, args.decode,
                        expected_width=args.expected_width, expected_height=args.expected_height,
                        expected_fps=args.expected_fps, expected_codec=args.expected_codec,
                        audio_check=args.audio_check, max_true_peak_dbtp=args.max_true_peak,
                        max_silence_seconds=args.max_silence, silence_noise_db=args.silence_noise_db,
                        pacing_profile=args.pacing_profile)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["technical_pass"] else 1
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"technical_pass": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

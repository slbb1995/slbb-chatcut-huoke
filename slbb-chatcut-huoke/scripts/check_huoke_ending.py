#!/usr/bin/env python3
"""Deterministic ending main-frame gate for slbb-chatcut-huoke (no fullscreen B-Roll in closing CTA or final >=3.0s)."""
import argparse
import json
import math
from pathlib import Path
import re
import sys

DEFAULT_MIN_TAIL_SECONDS = 3.5
MIN_ALLOWED_TAIL_SECONDS = 3.0
DEFAULT_CTA_PATTERN = re.compile(
    r"(评论区|评论留言|扣\s*\d+|扣个|私信|点个?关注|关注我|关注一下|点关注|主页|领取|点赞|收藏|预约|扫码|找我|加我|报名|联系我|联系我们|下方链接|点击下方|戳下方)"
)


def _to_seconds(val, unit="us"):
    num = float(val)
    if unit == "s":
        return num
    if unit == "ms":
        return num / 1000.0
    return num / 1_000_000.0


def detect_closing_cta_start_s(captions_data, total_seconds, *, search_tail_s=15.0, pattern=DEFAULT_CTA_PATTERN):
    """Detect closing CTA onset in the tail of captions JSON; returns (start_s, matched_card) or (None, None)."""
    if not isinstance(captions_data, dict):
        return None, None
    cards = captions_data.get("cards")
    if not isinstance(cards, list) or not cards:
        return None, None
    unit = captions_data.get("time_unit", "us")
    min_window_s = max(0.0, total_seconds - max(search_tail_s, total_seconds * 0.35))

    visible = []
    for c in cards:
        if not isinstance(c, dict) or c.get("hidden"):
            continue
        text = str(c.get("text", "")).strip()
        if not text or c.get("start") is None:
            continue
        start_s = _to_seconds(c["start"], unit)
        end_s = _to_seconds(c["end"], unit) if c.get("end") is not None else start_s
        visible.append((start_s, end_s, str(c.get("id", "")), text))
    if not visible:
        return None, None
    visible.sort(key=lambda x: (x[0], x[1]))
    last_speech_end_s = max(v[1] for v in visible)
    tail_cards = [v for v in visible if v[1] >= min_window_s]
    if not tail_cards:
        return None, None

    # Find the final closing CTA card (must end near the closing tail, within <=4.0s of last spoken end).
    last_cta_idx = None
    for idx in range(len(tail_cards) - 1, -1, -1):
        if pattern.search(tail_cards[idx][3]):
            if last_speech_end_s - tail_cards[idx][1] <= 4.0:
                last_cta_idx = idx
            break
    if last_cta_idx is None:
        return None, None

    # Walk backwards across the contiguous closing CTA block (bridging at most 1 short <=3.0s transition card).
    start_idx = last_cta_idx
    idx = last_cta_idx - 1
    while idx >= 0:
        cur = tail_cards[idx]
        nxt = tail_cards[start_idx]
        gap = nxt[0] - cur[1]
        if gap > 2.5:
            break
        if pattern.search(cur[3]):
            start_idx = idx
            idx -= 1
            continue
        # Allow a single short non-matching continuation card if immediately preceded by another CTA card
        if (cur[1] - cur[0]) <= 3.0 and idx - 1 >= 0:
            prev = tail_cards[idx - 1]
            if (cur[0] - prev[1]) <= 2.0 and pattern.search(prev[3]):
                start_idx = idx - 1
                idx -= 2
                continue
        break

    first = tail_cards[start_idx]
    return first[0], {"id": first[2], "start_s": round(first[0], 3), "end_s": round(first[1], 3), "text": first[3]}


def check_ending(
    broll_windows,
    *,
    total_frames,
    fps=30.0,
    min_tail_seconds=DEFAULT_MIN_TAIL_SECONDS,
    cta_start_s=None,
    cta_start_frame=None,
    captions_data=None,
):
    if isinstance(total_frames, bool) or not isinstance(total_frames, int) or total_frames <= 0:
        raise ValueError("total_frames must be a positive integer")
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError("fps must be a positive finite number")
    if not math.isfinite(min_tail_seconds) or min_tail_seconds < MIN_ALLOWED_TAIL_SECONDS:
        raise ValueError(f"min_tail_seconds must be >= {MIN_ALLOWED_TAIL_SECONDS:.1f}s for huoke ending gate")
    if not isinstance(broll_windows, list):
        raise ValueError("broll_windows must be a list")

    total_seconds = total_frames / fps
    tail_guard_frames = int(round(min_tail_seconds * fps))
    tail_guard_start_frame = max(0, total_frames - tail_guard_frames)

    detected_cta_card = None
    resolved_cta_frame = None
    if cta_start_frame is not None:
        if isinstance(cta_start_frame, bool) or not isinstance(cta_start_frame, int) or cta_start_frame < 0:
            raise ValueError("cta_start_frame must be a non-negative integer")
        resolved_cta_frame = min(cta_start_frame, total_frames)
    elif cta_start_s is not None:
        if not math.isfinite(cta_start_s) or cta_start_s < 0:
            raise ValueError("cta_start_s must be a non-negative finite number")
        resolved_cta_frame = min(int(math.floor(cta_start_s * fps + 1e-6)), total_frames)
    elif captions_data is not None:
        cta_s, detected_cta_card = detect_closing_cta_start_s(captions_data, total_seconds)
        if cta_s is not None:
            resolved_cta_frame = min(int(math.floor(cta_s * fps + 1e-6)), total_frames)

    protected_start_frame = (
        min(tail_guard_start_frame, resolved_cta_frame)
        if resolved_cta_frame is not None
        else tail_guard_start_frame
    )

    errors = []
    allowed_non_fullscreen = []
    violations = []
    for idx, win in enumerate(broll_windows):
        wid = str(win.get("id", f"broll-{idx + 1}"))
        start_f = int(win["startFrame"])
        end_f = int(win["endFrame"])
        if end_f <= start_f:
            errors.append(f"{wid}: invalid frame range [{start_f}, {end_f})")
            continue
        is_floating = str(win.get("overlay_mode", "")).lower() == "floating"
        is_fullscreen = bool(win.get("fullscreen", True)) and not is_floating
        if end_f > protected_start_frame:
            if not is_fullscreen:
                allowed_non_fullscreen.append({"id": wid, "startFrame": start_f, "endFrame": end_f})
                continue
            overlap_start = max(start_f, protected_start_frame)
            overlap_s = (end_f - overlap_start) / fps
            reason_parts = []
            if end_f > tail_guard_start_frame:
                reason_parts.append(f"final {min_tail_seconds:.1f}s (from frame {tail_guard_start_frame})")
            if resolved_cta_frame is not None and end_f > resolved_cta_frame:
                reason_parts.append(f"closing CTA (from frame {resolved_cta_frame})")
            msg = (
                f"{wid}: fullscreen B-Roll [{start_f}, {end_f}) ({start_f/fps:.2f}s..{end_f/fps:.2f}s) "
                f"invades protected ending main-frame zone [{protected_start_frame}, {total_frames}) "
                f"by {overlap_s:.2f}s ({' & '.join(reason_parts)})"
            )
            errors.append(msg)
            violations.append({
                "id": wid,
                "startFrame": start_f,
                "endFrame": end_f,
                "overlap_start_frame": overlap_start,
                "overlap_seconds": round(overlap_s, 3),
            })

    return {
        "pass": not errors,
        "mode": "huoke",
        "fps": fps,
        "total_frames": total_frames,
        "total_seconds": round(total_seconds, 3),
        "min_tail_seconds": min_tail_seconds,
        "tail_guard_start_frame": tail_guard_start_frame,
        "cta_start_frame": resolved_cta_frame,
        "detected_cta_card": detected_cta_card,
        "protected_start_frame": protected_start_frame,
        "protected_start_seconds": round(protected_start_frame / fps, 3),
        "violations": violations,
        "allowed_non_fullscreen": allowed_non_fullscreen,
        "errors": errors,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("plan", type=Path, help="JSON plan containing broll_windows and total_frames/main_segments")
    ap.add_argument("--captions", type=Path, help="Optional merged read_captions JSON for automatic closing CTA detection")
    ap.add_argument("--fps", type=float, default=None, help="Override fps (default: from plan or 30)")
    ap.add_argument("--total-frames", type=int, default=None, help="Override total_frames")
    ap.add_argument("--min-tail-seconds", type=float, default=DEFAULT_MIN_TAIL_SECONDS,
                    help="Protected ending main-frame duration in seconds (default: 3.5, min: 3.0)")
    ap.add_argument("--cta-start-s", type=float, default=None, help="Explicit closing CTA start time in seconds")
    ap.add_argument("--cta-start-frame", type=int, default=None, help="Explicit closing CTA start frame")
    args = ap.parse_args()
    try:
        plan = json.loads(args.plan.expanduser().read_text(encoding="utf-8"))
        fps = float(args.fps if args.fps is not None else plan.get("fps", 30.0))
        total_frames = args.total_frames
        if total_frames is None:
            if "total_frames" in plan:
                total_frames = int(plan["total_frames"])
            elif isinstance(plan.get("timeline"), dict) and "duration_frames" in plan["timeline"]:
                total_frames = int(plan["timeline"]["duration_frames"])
            elif plan.get("main_segments"):
                total_frames = max(int(s["startFrame"]) + int(s["durationFrames"]) for s in plan["main_segments"])
            else:
                raise ValueError("total_frames required (pass --total-frames or include total_frames/main_segments in plan)")
        windows = plan.get("broll_windows")
        if windows is None:
            # Also accept compiled_plan.json style `segments`
            windows = plan.get("segments", [])
        captions_data = json.loads(args.captions.expanduser().read_text(encoding="utf-8")) if args.captions else None
        cta_s = args.cta_start_s if args.cta_start_s is not None else plan.get("cta_start_s")
        cta_f = args.cta_start_frame if args.cta_start_frame is not None else plan.get("cta_start_frame")
        res = check_ending(
            windows,
            total_frames=total_frames,
            fps=fps,
            min_tail_seconds=args.min_tail_seconds,
            cta_start_s=cta_s,
            cta_start_frame=cta_f,
            captions_data=captions_data,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["pass"] else 1
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(json.dumps({"pass": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

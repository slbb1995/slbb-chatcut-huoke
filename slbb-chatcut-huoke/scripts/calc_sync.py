#!/usr/bin/env python3
"""Deterministic speed-retime, fixed top-right PiP split (ChatCut v0.12.13 flat geometry), and auto-looping BGM math."""
import argparse
import json
import math
from pathlib import Path
import sys

DEFAULT_BGM_DURATION_SECONDS = 45.6
FORBIDDEN_HUOKE_KINDS = frozenset({"hyperframes", "motion", "riso", "animation"})
FORBIDDEN_HUOKE_SUBSTRINGS = ("hyperframes", ".motion", "riso", "animation-card")


def _validate_huoke_broll_windows(
    sorted_wins,
    *,
    total_frames,
    fps,
    min_ending_main_s=3.5,
    protected_start_frame=None,
    min_broll_blocks=None,
):
    total_seconds = total_frames / fps
    effective_end_s = (
        protected_start_frame / fps
        if protected_start_frame is not None
        else total_seconds - min_ending_main_s
    )
    avail_s = effective_end_s - 2.0
    min_dur_s = 4.85
    if total_seconds >= 20.0:
        min_required = 2 if avail_s >= 10.5 else 1
        max_dur_s = 12.0
    elif total_seconds >= 12.0:
        min_required = 1
        max_dur_s = min(12.0, max(5.0, total_seconds - 4.0)) if effective_end_s < 10.0 else 12.0
    else:
        min_required = 0
        max_dur_s = 12.0
    if min_broll_blocks is not None:
        if isinstance(min_broll_blocks, bool) or not isinstance(min_broll_blocks, int) or min_broll_blocks < 0:
            raise ValueError("min_broll_blocks must be a non-negative integer")
        min_required = int(min_broll_blocks)

    for idx, win in enumerate(sorted_wins):
        wid = str(win.get("id", f"broll-{idx + 1}"))
        for key in ("kind", "source_type", "generator"):
            raw_val = str(win.get(key, "") or "").strip().lower()
            if raw_val in FORBIDDEN_HUOKE_KINDS:
                raise ValueError(
                    f"Huoke B-Roll window {idx} ({wid}): forbidden {key}={win.get(key)!r}; "
                    "only real-scene live-shot B-Roll is allowed"
                )
        for key in ("assetId", "asset_path", "template"):
            raw_val = str(win.get(key, "") or "").strip().lower()
            for sub in FORBIDDEN_HUOKE_SUBSTRINGS:
                if sub in raw_val:
                    raise ValueError(
                        f"Huoke B-Roll window {idx} ({wid}): forbidden animation reference {key}={win.get(key)!r}; "
                        "HyperFrames/Motion/Riso are disabled in huoke"
                    )
        if str(win.get("overlay_mode", "") or "").strip().lower() == "floating" or win.get("fullscreen") is False:
            raise ValueError(
                f"Huoke B-Roll window {idx} ({wid}): floating/non-fullscreen overlay is rejected under huoke B-Roll gate"
            )

    # Merge contiguous or tightly-cut real-scene shots (gap <= 0.5s) into visual B-Roll blocks
    max_gap_frames = int(round(0.5 * fps))
    blocks = []
    for win in sorted_wins:
        ws = int(win["startFrame"])
        we = int(win["endFrame"])
        if blocks and ws - blocks[-1][1] <= max_gap_frames:
            blocks[-1] = (blocks[-1][0], max(blocks[-1][1], we))
        else:
            blocks.append((ws, we))

    qualifying_count = 0
    for b_idx, (bs, be) in enumerate(blocks):
        dur_s = (be - bs) / fps
        if dur_s > max_dur_s + 1e-6:
            raise ValueError(
                f"Huoke B-Roll block {b_idx + 1} duration {dur_s:.2f}s exceeds single-block ceiling {max_dur_s:.1f}s"
            )
        if min_dur_s - 1e-6 <= dur_s <= max_dur_s + 1e-6:
            qualifying_count += 1

    if qualifying_count < min_required:
        raise ValueError(
            f"Huoke B-Roll floor not met for {total_seconds:.2f}s video: "
            f"found {qualifying_count} real-scene block(s) in [{min_dur_s:.2f}, {max_dur_s:.1f}]s, "
            f"require >= {min_required}"
        )


def compute_retime(segments, *, rate=1.15, fps=30):
    if not segments:
        raise ValueError("segments must be a nonempty list")
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError("rate must be positive")
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError("fps must be positive")

    out = []
    cursor_frame = 0
    prev_out = None
    for idx, seg in enumerate(segments):
        s_in = float(seg["sourceIn_s"])
        s_out = float(seg["sourceOut_s"])
        if s_out <= s_in:
            raise ValueError(f"Segment {idx}: sourceOut_s ({s_out}) must exceed sourceIn_s ({s_in})")
        if prev_out is not None and s_in < prev_out - 1e-6:
            raise ValueError(
                f"Segment {idx}: source overlap detected (sourceIn_s={s_in} < prev sourceOut_s={prev_out})"
            )
        prev_out = s_out
        src_dur = s_out - s_in
        dur_frames = max(1, int(round(src_dur / rate * fps)))
        # Adjust effective playbackRate to match integer frame count without reading past sourceOut_s.
        eff_rate = round(src_dur / (dur_frames / fps), 6)
        entry = {
            "index": idx,
            "startFrame": cursor_frame,
            "durationFrames": dur_frames,
            "sourceIn_s": s_in,
            "sourceOut_s": s_out,
            "sourceIn": int(round(s_in * 1_000_000)),
            "playbackRate": eff_rate,
        }
        for key in ("id", "video", "audio"):
            if key in seg:
                entry[key] = seg[key]
        out.append(entry)
        cursor_frame += dur_frames
    return {"fps": fps, "target_rate": rate, "total_frames": cursor_frame,
            "total_seconds": round(cursor_frame / fps, 3), "segments": out}


def default_pip_transform(canvas_w=1080, canvas_h=1920, *, flip_horizontal=False):
    scale_x = canvas_w / 1080.0
    scale_y = canvas_h / 1920.0
    tf = {
        "left": int(round(744 * scale_x)),
        "top": int(round(340 * scale_y)),
        "width": int(round(300 * scale_x)),
        "height": int(round(533 * scale_y)),
    }
    if flip_horizontal:
        tf["flipHorizontal"] = True
    return tf


def build_bgm_adds(bgm_asset_id, total_frames, *, fps=30.0, bgm_track="A2", bgm_db=-26.0,
                   bgm_duration_frames=None, bgm_loop_source_in_us=0):
    if total_frames <= 0:
        raise ValueError("total_frames must be positive")
    if bgm_duration_frames is None:
        loop_frames = max(1, int(round(DEFAULT_BGM_DURATION_SECONDS * fps)))
    else:
        if isinstance(bgm_duration_frames, bool) or int(bgm_duration_frames) <= 0:
            raise ValueError("bgm_duration_frames must be a positive integer")
        loop_frames = int(bgm_duration_frames)
    if bgm_loop_source_in_us < 0:
        raise ValueError("bgm_loop_source_in_us must be non-negative")
    loop_skip_frames = int(round((bgm_loop_source_in_us / 1_000_000.0) * fps))
    repeat_max_frames = loop_frames - loop_skip_frames
    if repeat_max_frames <= 0:
        raise ValueError("bgm_loop_source_in_us leaves zero frames in BGM clip")

    clips = []
    cursor = 0
    clip_idx = 0
    while cursor < total_frames:
        is_first = clip_idx == 0
        src_in = 0 if is_first else int(bgm_loop_source_in_us)
        avail = loop_frames if is_first else repeat_max_frames
        dur = min(avail, total_frames - cursor)
        is_last = (cursor + dur) >= total_frames
        fade_in = min(18, dur // 4) if is_first else min(6, dur // 4)
        fade_out = min(24, dur // 4) if is_last else min(6, dur // 4)
        clips.append({
            "type": "audio",
            "assetId": bgm_asset_id,
            "trackId": bgm_track,
            "startFrame": cursor,
            "durationFrames": dur,
            "sourceIn": src_in,
            "decibelAdjustment": float(bgm_db),
            "fadeInDurationFrames": fade_in,
            "fadeOutDurationFrames": fade_out,
        })
        cursor += dur
        clip_idx += 1
    return clips


def _load_check_ending():
    script_dir = str(Path(__file__).resolve().parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    from check_huoke_ending import check_ending
    return check_ending


def compute_overlays(main_segments, broll_windows, *, main_asset_id, fps=30,
                     canvas_w=1080, canvas_h=1920, broll_track="V2", pip_track="V3",
                     bgm_asset_id=None, bgm_track="A2", bgm_db=-26.0,
                     bgm_duration_frames=None, bgm_loop_source_in_us=0,
                     flip_horizontal=False,
                     enforce_ending_main_frame=False, min_ending_main_s=3.5,
                     cta_start_s=None, cta_start_frame=None, captions_data=None,
                     enforce_huoke_broll=False, min_huoke_broll_blocks=None):
    if not main_segments:
        raise ValueError("main_segments must be nonempty")
    total_frames = max(int(s["startFrame"]) + int(s["durationFrames"]) for s in main_segments)
    protected_start_frame = None
    if enforce_ending_main_frame or cta_start_s is not None or cta_start_frame is not None:
        check_ending = _load_check_ending()
        end_res = check_ending(
            broll_windows,
            total_frames=total_frames,
            fps=fps,
            min_tail_seconds=min_ending_main_s,
            cta_start_s=cta_start_s,
            cta_start_frame=cta_start_frame,
            captions_data=captions_data,
        )
        if not end_res["pass"]:
            raise ValueError("; ".join(end_res["errors"]))
        protected_start_frame = end_res.get("protected_start_frame")

    adds = []
    warnings = []
    tf = default_pip_transform(canvas_w, canvas_h, flip_horizontal=flip_horizontal)

    sorted_wins = sorted(broll_windows, key=lambda w: int(w["startFrame"]))
    prev_end = None
    for idx, win in enumerate(sorted_wins):
        a = int(win["startFrame"])
        b = int(win["endFrame"])
        if b <= a:
            raise ValueError(f"B-Roll window {idx}: endFrame ({b}) must exceed startFrame ({a})")
        if a < 0 or b > total_frames:
            raise ValueError(f"B-Roll window {idx}: [{a}, {b}] exceeds main track [0, {total_frames}]")
        if prev_end is not None:
            gap = a - prev_end
            if gap < 0:
                raise ValueError(f"B-Roll window {idx} overlaps previous window ({a} < {prev_end})")
            if 0 < gap <= 10:
                warnings.append(f"Micro-gap of {gap} frames ({gap/fps:.3f}s) between B-Roll windows [{prev_end}, {a}]")
        prev_end = b

    if enforce_huoke_broll:
        _validate_huoke_broll_windows(
            sorted_wins,
            total_frames=total_frames,
            fps=fps,
            min_ending_main_s=min_ending_main_s,
            protected_start_frame=protected_start_frame,
            min_broll_blocks=min_huoke_broll_blocks,
        )

    for idx, win in enumerate(sorted_wins):
        a = int(win["startFrame"])
        b = int(win["endFrame"])

        is_floating = str(win.get("overlay_mode", "")).lower() == "floating" or win.get("fullscreen") is False

        if win.get("assetId"):
            b_item = {
                "type": win.get("type", "video"),
                "assetId": win["assetId"],
                "trackId": win.get("trackId", broll_track),
                "startFrame": a,
                "durationFrames": b - a,
            }
            if b_item["type"] == "video":
                b_item["media"] = "video"  # Picture-only; never attach audio or invalid muted field.
            if "sourceIn" in win:
                b_item["sourceIn"] = int(win["sourceIn"])
            # Emit live ChatCut v0.12.13 flat top-level geometry for floating overlays if provided.
            box = win.get("floating_box") if isinstance(win.get("floating_box"), dict) else win
            for k in ("left", "top", "width", "height"):
                if k in box:
                    b_item[k] = int(round(float(box[k])))
            adds.append(b_item)

        if is_floating:
            continue

        # Split V3 PiP strictly across main_segments cut points; picture-only, live v0.12.13 flat geometry.
        covered = 0
        for seg in main_segments:
            seg_start = int(seg["startFrame"])
            seg_end = seg_start + int(seg["durationFrames"])
            sub_start = max(a, seg_start)
            sub_end = min(b, seg_end)
            if sub_end <= sub_start:
                continue
            rate = float(seg.get("playbackRate", seg.get("rate", 1.0)))
            src_in_us = int(seg["sourceIn"]) if "sourceIn" in seg else int(round(float(seg["sourceIn_s"]) * 1_000_000))
            pip_src_in = src_in_us + int(round((sub_start - seg_start) * rate * 1_000_000.0 / fps))
            pip_item = {
                "type": "video",
                "media": "video",
                "assetId": main_asset_id,
                "trackId": pip_track,
                "startFrame": sub_start,
                "durationFrames": sub_end - sub_start,
                "sourceIn": pip_src_in,
                "playbackRate": rate,
            }
            pip_item.update(tf)
            adds.append(pip_item)
            covered += sub_end - sub_start
        if covered != (b - a):
            warnings.append(f"Window [{a}, {b}] PiP coverage {covered}f differs from window {b - a}f")

    if bgm_asset_id:
        adds.extend(
            build_bgm_adds(
                bgm_asset_id,
                total_frames,
                fps=fps,
                bgm_track=bgm_track,
                bgm_db=bgm_db,
                bgm_duration_frames=bgm_duration_frames,
                bgm_loop_source_in_us=bgm_loop_source_in_us,
            )
        )

    return {"total_frames": total_frames, "adds": adds, "warnings": warnings}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="mode", required=True)
    for m in ("retime", "overlays"):
        p = sub.add_parser(m)
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument("--plan", type=Path, help="Input JSON plan file")
        g.add_argument("--plan-json", help="Inline JSON plan string")
        p.add_argument("--out", type=Path, help="Optional output JSON file")
        if m == "overlays":
            p.add_argument("--bgm-duration-frames", type=int, default=None,
                           help="Single BGM clip length in frames for auto-looping (default: 45.6s * fps)")
            p.add_argument("--bgm-loop-source-in", type=int, default=None,
                           help="Optional sourceIn microseconds for 2nd+ BGM loop clips")
            p.add_argument("--enforce-huoke-ending", action="store_true",
                           help="Reject fullscreen B-Roll inside closing CTA or final >=3.5s")
            p.add_argument("--enforce-huoke-broll", action="store_true",
                           help="Lock real-scene fullscreen PiP B-Roll only (reject HyperFrames/Motion/floating and enforce real-scene block floor)")
            p.add_argument("--min-broll-blocks", type=int, default=None,
                           help="Optional override for minimum qualifying B-Roll blocks when batch real-scene stock is limited (e.g. 0 or 1)")
            p.add_argument("--min-ending-main-s", type=float, default=None,
                           help="Protected ending main-frame duration when --enforce-huoke-ending is set (default: 3.5)")
            p.add_argument("--cta-start-s", type=float, default=None,
                           help="Optional closing CTA onset seconds (enables huoke ending check)")
            p.add_argument("--captions", type=Path, default=None,
                           help="Optional merged read_captions JSON for automatic CTA detection")
    args = ap.parse_args()
    try:
        plan = json.loads(args.plan.expanduser().read_text(encoding="utf-8")) if args.plan else json.loads(args.plan_json)
        if args.mode == "retime":
            res = compute_retime(
                plan["segments"],
                rate=float(plan.get("rate", 1.15)),
                fps=float(plan.get("fps", 30)),
            )
        else:
            bgm_dur = args.bgm_duration_frames if args.bgm_duration_frames is not None else plan.get("bgm_duration_frames")
            bgm_loop_in = (
                args.bgm_loop_source_in
                if args.bgm_loop_source_in is not None
                else int(plan.get("bgm_loop_source_in", 0))
            )
            captions_data = (
                json.loads(args.captions.expanduser().read_text(encoding="utf-8"))
                if args.captions
                else plan.get("captions_data")
            )
            res = compute_overlays(
                plan["main_segments"],
                plan.get("broll_windows", []),
                main_asset_id=plan["main_asset_id"],
                fps=float(plan.get("fps", 30)),
                canvas_w=int(plan.get("canvas_width", 1080)),
                canvas_h=int(plan.get("canvas_height", 1920)),
                broll_track=plan.get("broll_track", "V2"),
                pip_track=plan.get("pip_track", "V3"),
                bgm_asset_id=plan.get("bgm_asset_id"),
                bgm_track=plan.get("bgm_track", "A2"),
                bgm_db=float(plan.get("bgm_db", -26.0)),
                bgm_duration_frames=bgm_dur,
                bgm_loop_source_in_us=bgm_loop_in,
                flip_horizontal=bool(plan.get("flip_horizontal", False)),
                enforce_ending_main_frame=bool(args.enforce_huoke_ending or plan.get("enforce_ending_main_frame", False)),
                min_ending_main_s=float(
                    args.min_ending_main_s
                    if args.min_ending_main_s is not None
                    else plan.get("min_ending_main_s", 3.5)
                ),
                cta_start_s=args.cta_start_s if args.cta_start_s is not None else plan.get("cta_start_s"),
                cta_start_frame=plan.get("cta_start_frame"),
                captions_data=captions_data,
                enforce_huoke_broll=bool(args.enforce_huoke_broll or plan.get("enforce_huoke_broll", False)),
                min_huoke_broll_blocks=(
                    args.min_broll_blocks
                    if args.min_broll_blocks is not None
                    else plan.get("min_huoke_broll_blocks")
                ),
            )
        text = json.dumps(res, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            args.out.expanduser().write_text(text, encoding="utf-8")
        else:
            print(text, end="")
        return 0
    except (OSError, ValueError, KeyError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

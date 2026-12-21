"""Offline unit tests for v3.0 deterministic gates (clamp_transcript_tail, verify_export --audio-check, calc_sync, check_captions, chatcut_mcp guardrails, ensure-chatcut)."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import calc_sync
import chatcut_mcp
import check_captions
import check_huoke_ending
import clamp_transcript_tail as clamp
import verify_export


class ClampTranscriptTailTests(unittest.TestCase):
    def _sample_asr(self, last_end_ms):
        return {
            "provider": "huoshan-flash",
            "languageCode": "zh",
            "utterances": [
                {
                    "start": 500,
                    "end": last_end_ms,
                    "text": "大家好",
                    "words": [
                        {"start": 500, "end": 800, "text": "大"},
                        {"start": 800, "end": 1200, "text": "家"},
                        {"start": 1200, "end": last_end_ms, "text": "好"},
                    ],
                }
            ],
        }

    def test_no_overrun_returns_unchanged(self):
        norm, eng, _ = clamp.extract_normalized(self._sample_asr(72000))
        self.assertEqual(eng, "huoshan-flash")
        out, rep = clamp.clamp_normalized(norm, 72500.0)
        self.assertEqual(rep["status"], "ok_no_change")
        self.assertEqual(rep["clamped_words"], 0)
        self.assertEqual(out["utterances"][0]["words"][-1]["end"], 72000)

    def test_minor_tail_overrun_clamped_safely(self):
        # Reproduces 2026-11-10 ai-shortdrama-edit (72710ms > 72708.956ms) and 2026-11-04 (10ms)
        norm, eng, _ = clamp.extract_normalized(self._sample_asr(72710))
        out, rep = clamp.clamp_normalized(norm, 72708.956)
        self.assertEqual(rep["status"], "clamped")
        self.assertEqual(rep["limit_ms"], 72708)
        self.assertEqual(rep["overrun_ms"], 2.0)
        self.assertEqual(rep["clamped_words"], 1)
        self.assertEqual(out["utterances"][0]["end"], 72708)
        self.assertEqual(out["utterances"][0]["words"][-1]["end"], 72708)
        payload = clamp.build_replace_payload(out, engine=eng, asset="a1", source_identity="sid1")
        self.assertEqual(payload["action"], "replace")
        self.assertEqual(payload["engine"], "huoshan-flash")
        self.assertTrue(payload["replace"])
        self.assertFalse(payload["retime"])

    def test_large_overrun_refused(self):
        norm, _, _ = clamp.extract_normalized(self._sample_asr(74000))
        with self.assertRaises(ValueError):
            clamp.clamp_normalized(norm, 72700.0, max_overrun_ms=500.0)

    def test_missing_engine_refused_in_payload(self):
        norm, _, _ = clamp.extract_normalized(self._sample_asr(72000))
        with self.assertRaises(ValueError):
            clamp.build_replace_payload(norm, engine="")

    def test_cli_refuses_in_place_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "asr.json"
            src.write_text(json.dumps(self._sample_asr(72710), ensure_ascii=False), encoding="utf-8")
            r = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS / "clamp_transcript_tail.py"),
                 "--transcript", str(src), "--source-duration-ms", "72708.956",
                 "--emit-payload", "--out", str(src)],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(r.returncode, 2)
            out = Path(td) / "repaired.json"
            r2 = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS / "clamp_transcript_tail.py"),
                 "--transcript", str(src), "--source-duration-ms", "72708.956",
                 "--emit-payload", "--out", str(out)],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertTrue(out.is_file())


class VerifyExportAudioGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            raise unittest.SkipTest("ffmpeg/ffprobe required")
        cls.td = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.td.cleanup)
        root = Path(cls.td.name)

        # 1. Clean safe-peak video (-12dB sine)
        cls.clean_mp4 = root / "clean.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=160x240:r=30",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-af", "volume=-12dB", "-t", "1.0",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(cls.clean_mp4),
        ], check=True, capture_output=True, timeout=30)

        # 2. Clipping hot video (+20dB on default -18dBFS sine -> > 0.0 dBTP, reproduces 2026-11-03 0.0dBFS failure)
        cls.clipping_mp4 = root / "clipping.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=160x240:r=30",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-af", "volume=20dB", "-t", "1.0",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(cls.clipping_mp4),
        ], check=True, capture_output=True, timeout=30)

        # 3. Silent audio video (anullsrc)
        cls.silent_mp4 = root / "silent.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=160x240:r=30",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", "2.5",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(cls.silent_mp4),
        ], check=True, capture_output=True, timeout=30)

    def test_clean_audio_passes_audio_gate(self):
        res = verify_export.verify(
            self.clean_mp4, 1.0, True,
            expected_width=160, expected_height=240, expected_fps=30, expected_codec="h264",
            audio_check=True,
        )
        self.assertTrue(res["technical_pass"], res)
        self.assertTrue(res["audio_checked"])
        self.assertLessEqual(res["audio_metrics"]["true_peak_dbtp"], -1.0)
        self.assertIn("subjective audible mix balance", res["unverified"])

    def test_clipping_audio_rejected(self):
        res = verify_export.verify(
            self.clipping_mp4, 1.0, True,
            expected_width=160, expected_height=240, expected_fps=30, expected_codec="h264",
            audio_check=True,
        )
        self.assertFalse(res["technical_pass"])
        self.assertTrue(any("true peak" in e for e in res["errors"]), res["errors"])

    def test_silent_audio_rejected(self):
        res = verify_export.verify(
            self.silent_mp4, 2.5, True,
            expected_width=160, expected_height=240, expected_fps=30, expected_codec="h264",
            audio_check=True,
        )
        self.assertFalse(res["technical_pass"])
        self.assertTrue(any("silent" in e or "trailing silence" in e for e in res["errors"]), res["errors"])


class CalcSyncTests(unittest.TestCase):
    def test_retime_non_overlapping_and_overlap_rejected(self):
        res = calc_sync.compute_retime(
            [{"sourceIn_s": 0.5, "sourceOut_s": 3.5}, {"sourceIn_s": 4.0, "sourceOut_s": 8.0}],
            rate=1.15, fps=30,
        )
        self.assertEqual(len(res["segments"]), 2)
        self.assertEqual(res["segments"][0]["startFrame"], 0)
        self.assertEqual(res["segments"][1]["startFrame"], res["segments"][0]["durationFrames"])
        with self.assertRaises(ValueError):
            calc_sync.compute_retime(
                [{"sourceIn_s": 0.5, "sourceOut_s": 4.5}, {"sourceIn_s": 4.2, "sourceOut_s": 8.0}]
            )

    def test_overlays_splits_pip_without_muted_and_warns_micro_gap(self):
        main_segs = [
            {"startFrame": 0, "durationFrames": 100, "sourceIn": 0, "playbackRate": 1.15},
            {"startFrame": 100, "durationFrames": 100, "sourceIn": 5_000_000, "playbackRate": 1.15},
        ]
        res = calc_sync.compute_overlays(
            main_segs,
            [
                {"startFrame": 50, "endFrame": 120, "assetId": "b1"},
                {"startFrame": 126, "endFrame": 180, "assetId": "b2"},  # 6-frame micro-gap!
            ],
            main_asset_id="main1",
            bgm_asset_id="bgm1",
            flip_horizontal=True,
        )
        pip_adds = [a for a in res["adds"] if a["trackId"] == "V3"]
        # First window crosses frame 100 -> splits into 2 PiP segments; second window adds 1 -> 3 total
        self.assertEqual(len(pip_adds), 3)
        for p in pip_adds:
            self.assertEqual(p["media"], "video")
            self.assertNotIn("muted", p)
            # ChatCut Desktop v0.12.13 flat geometry (no nested transform / borderRadius)
            self.assertNotIn("transform", p)
            self.assertNotIn("borderRadius", p)
            self.assertEqual(p["left"], 744)
            self.assertEqual(p["top"], 340)
            self.assertEqual(p["width"], 300)
            self.assertEqual(p["height"], 533)
            self.assertTrue(p["flipHorizontal"])
        bgm_adds = [a for a in res["adds"] if a["trackId"] == "A2"]
        self.assertEqual(len(bgm_adds), 1)
        self.assertEqual(bgm_adds[0]["durationFrames"], 200)
        self.assertEqual(bgm_adds[0]["decibelAdjustment"], -26.0)
        self.assertTrue(any("Micro-gap" in w for w in res["warnings"]))

    def test_overlays_auto_loops_bgm_and_supports_floating_overlay(self):
        # 3000 frames = 100s at 30fps (> default 45.6s = 1368f BGM clip)
        main_segs = [{"startFrame": 0, "durationFrames": 3000, "sourceIn": 0, "playbackRate": 1.0}]
        res = calc_sync.compute_overlays(
            main_segs,
            [
                {"startFrame": 100, "endFrame": 220, "assetId": "ev1", "overlay_mode": "floating",
                 "floating_box": {"left": 80, "top": 400, "width": 520, "height": 340}},
            ],
            main_asset_id="main1",
            bgm_asset_id="bgm1",
            fps=30,
        )
        # Floating overlay produces NO PiP item and carries flat geometry
        pip_adds = [a for a in res["adds"] if a["trackId"] == "V3"]
        self.assertEqual(len(pip_adds), 0)
        ev_adds = [a for a in res["adds"] if a["assetId"] == "ev1"]
        self.assertEqual(len(ev_adds), 1)
        self.assertEqual(ev_adds[0]["left"], 80)
        self.assertEqual(ev_adds[0]["width"], 520)
        self.assertNotIn("transform", ev_adds[0])

        # BGM auto-loops in 1368-frame chunks: 1368 + 1368 + 264 = 3000
        bgm_adds = [a for a in res["adds"] if a["trackId"] == "A2"]
        self.assertEqual(len(bgm_adds), 3)
        self.assertEqual([b["startFrame"] for b in bgm_adds], [0, 1368, 2736])
        self.assertEqual([b["durationFrames"] for b in bgm_adds], [1368, 1368, 264])
        self.assertEqual(sum(b["durationFrames"] for b in bgm_adds), 3000)
        self.assertEqual(bgm_adds[0]["fadeInDurationFrames"], 18)
        self.assertEqual(bgm_adds[-1]["fadeOutDurationFrames"], 24)

        # Also verify non-zero bgm_loop_source_in_us skips intro on repeat clips
        bgm_skip = calc_sync.build_bgm_adds("bgm1", 3000, fps=30, bgm_duration_frames=1200, bgm_loop_source_in_us=2_000_000)
        self.assertEqual([b["sourceIn"] for b in bgm_skip], [0, 2_000_000, 2_000_000])
        self.assertEqual([b["durationFrames"] for b in bgm_skip], [1200, 1140, 660])
        self.assertEqual(sum(b["durationFrames"] for b in bgm_skip), 3000)

    def test_overlays_cli_custom_bgm_duration_and_huoke_ending_enforcement(self):
        plan = {
            "fps": 30,
            "main_asset_id": "m1",
            "bgm_asset_id": "bgm1",
            "main_segments": [{"startFrame": 0, "durationFrames": 600, "sourceIn": 0, "playbackRate": 1.0}],
            "broll_windows": [{"startFrame": 450, "endFrame": 540, "assetId": "b1"}],  # ends at 18.0s of 20.0s (invades last 3.5s)
        }
        r_bad = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "calc_sync.py"), "overlays",
             "--plan-json", json.dumps(plan), "--enforce-huoke-ending"],
            capture_output=True, text=True, timeout=20,
        )
        self.assertNotEqual(r_bad.returncode, 0)
        self.assertIn("protected ending main-frame zone", r_bad.stderr)

        # Safe window ending at frame 480 (16.0s, leaving 4.0s live main frame) with custom 250f BGM loop
        plan["broll_windows"] = [{"startFrame": 300, "endFrame": 480, "assetId": "b1"}]
        r_ok = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "calc_sync.py"), "overlays",
             "--plan-json", json.dumps(plan), "--bgm-duration-frames", "250", "--enforce-huoke-ending"],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        out = json.loads(r_ok.stdout)
        bgm_adds = [a for a in out["adds"] if a["trackId"] == "A2"]
        self.assertEqual([b["durationFrames"] for b in bgm_adds], [250, 250, 100])

        # CLI --min-ending-main-s MUST override plan.min_ending_main_s
        plan["min_ending_main_s"] = 3.5
        r_override = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "calc_sync.py"), "overlays",
             "--plan-json", json.dumps(plan), "--enforce-huoke-ending", "--min-ending-main-s", "5.0"],
            capture_output=True, text=True, timeout=20,
        )
        self.assertNotEqual(r_override.returncode, 0)
        self.assertIn("protected ending main-frame zone", r_override.stderr)

    def test_isolated_import_enforces_huoke_ending_without_sys_path(self):
        import importlib.util
        saved = list(sys.path)
        try:
            sys.path = [p for p in sys.path if Path(p).resolve() != SCRIPTS.resolve()]
            spec = importlib.util.spec_from_file_location("calc_sync_isolated", SCRIPTS / "calc_sync.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            with self.assertRaises(ValueError):
                mod.compute_overlays(
                    [{"startFrame": 0, "durationFrames": 600, "sourceIn": 0, "playbackRate": 1.0}],
                    [{"startFrame": 400, "endFrame": 540, "assetId": "b1"}],
                    main_asset_id="m1",
                    enforce_ending_main_frame=True,
                )
        finally:
            sys.path = saved

    def test_enforce_huoke_broll_rejections_and_valid_30s_and_15s_pass(self):
        # 30s = 900 frames at 30fps
        main_30s = [{"startFrame": 0, "durationFrames": 900, "sourceIn": 0, "playbackRate": 1.0}]

        # Valid 30s plan with 2 real-scene fullscreen PiP B-Roll windows of 5.5s (165f) and 6.5s (195f)
        valid_windows = [
            {"id": "b1", "startFrame": 60, "endFrame": 225, "assetId": "broll_salon_01", "asset_path": "/broll/salon1.mp4"},
            {"id": "b2", "startFrame": 450, "endFrame": 645, "assetId": "broll_desk_02", "asset_path": "/broll/desk2.mp4"},
        ]
        res = calc_sync.compute_overlays(
            main_30s,
            valid_windows,
            main_asset_id="main1",
            enforce_ending_main_frame=True,
            enforce_huoke_broll=True,
        )
        self.assertEqual(len([a for a in res["adds"] if a["trackId"] == "V3"]), 2)

        # CLI roundtrip with --enforce-huoke-broll --enforce-huoke-ending
        plan = {
            "fps": 30,
            "main_asset_id": "main1",
            "main_segments": main_30s,
            "broll_windows": valid_windows,
        }
        r_ok = subprocess.run(
            [
                sys.executable, "-B", str(SCRIPTS / "calc_sync.py"), "overlays",
                "--plan-json", json.dumps(plan),
                "--enforce-huoke-broll", "--enforce-huoke-ending",
            ],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)

        # Reject forbidden kind / source_type / generator
        for key, val in [("kind", "hyperframes"), ("source_type", "motion"), ("generator", "riso"), ("kind", "animation")]:
            bad = [dict(valid_windows[0], **{key: val}), valid_windows[1]]
            with self.assertRaises(ValueError):
                calc_sync.compute_overlays(main_30s, bad, main_asset_id="main1", enforce_huoke_broll=True)

        # Reject forbidden assetId / asset_path / template substrings
        for key, val in [
            ("assetId", "hyperframes_card_01"),
            ("asset_path", "/tmp/demo_hyperframes.mp4"),
            ("asset_path", "/templates/demo.motion"),
            ("template", "animation-card-basic"),
            ("template", "riso-steps"),
        ]:
            bad = [dict(valid_windows[0], **{key: val}), valid_windows[1]]
            with self.assertRaises(ValueError):
                calc_sync.compute_overlays(main_30s, bad, main_asset_id="main1", enforce_huoke_broll=True)

        # Reject floating / fullscreen=False
        for bad_override in [{"overlay_mode": "floating"}, {"fullscreen": False}]:
            bad = [dict(valid_windows[0], **bad_override), valid_windows[1]]
            with self.assertRaises(ValueError):
                calc_sync.compute_overlays(main_30s, bad, main_asset_id="main1", enforce_huoke_broll=True)

        # Reject < 2 windows in [4.85, 12.0]s on >= 20s video (1 window, 2 short windows, or >12.0s block)
        with self.assertRaises(ValueError):
            calc_sync.compute_overlays(main_30s, [valid_windows[0]], main_asset_id="main1", enforce_huoke_broll=True)
        # Explicit batch-downgrade override (--min-broll-blocks 1) allows 1 real-scene window when stock is limited
        downgraded = calc_sync.compute_overlays(
            main_30s,
            [valid_windows[0]],
            main_asset_id="main1",
            enforce_huoke_broll=True,
            min_huoke_broll_blocks=1,
        )
        self.assertEqual(len([a for a in downgraded["adds"] if a["trackId"] == "V3"]), 1)
        too_short = [
            {"startFrame": 60, "endFrame": 150, "assetId": "b1"},   # 3.0s
            {"startFrame": 450, "endFrame": 540, "assetId": "b2"},  # 3.0s
        ]
        with self.assertRaises(ValueError):
            calc_sync.compute_overlays(main_30s, too_short, main_asset_id="main1", enforce_huoke_broll=True)
        too_long = [
            {"startFrame": 30, "endFrame": 420, "assetId": "b1"},   # 13.0s > 12.0s ceiling
            {"startFrame": 450, "endFrame": 630, "assetId": "b2"},  # 6.0s
        ]
        with self.assertRaises(ValueError):
            calc_sync.compute_overlays(main_30s, too_long, main_asset_id="main1", enforce_huoke_broll=True)

        # 12s..20s video (e.g. 12.0s = 360f, <10s available before 3.5s ending guard) requires >=1 window of 5-7s
        main_12s = [{"startFrame": 0, "durationFrames": 360, "sourceIn": 0, "playbackRate": 1.0}]
        with self.assertRaises(ValueError):
            calc_sync.compute_overlays(main_12s, [], main_asset_id="main1", enforce_huoke_broll=True)
        ok_12s = calc_sync.compute_overlays(
            main_12s,
            [{"startFrame": 30, "endFrame": 210, "assetId": "b1"}],  # 6.0s, ends at 7.0s (5.0s before end)
            main_asset_id="main1",
            enforce_ending_main_frame=True,
            enforce_huoke_broll=True,
        )
        self.assertEqual(len([a for a in ok_12s["adds"] if a["trackId"] == "V3"]), 1)

        # CLI failure exit code on invalid plan
        bad_plan = dict(plan, broll_windows=[valid_windows[0]])
        r_bad = subprocess.run(
            [
                sys.executable, "-B", str(SCRIPTS / "calc_sync.py"), "overlays",
                "--plan-json", json.dumps(bad_plan), "--enforce-huoke-broll",
            ],
            capture_output=True, text=True, timeout=20,
        )
        self.assertNotEqual(r_bad.returncode, 0)
        self.assertIn("Huoke B-Roll floor not met", r_bad.stderr)

    def test_run_state_and_verify_export_are_standalone_callable(self):
        import run_state
        self.assertTrue(Path(run_state.__file__).resolve().is_relative_to(ROOT.resolve()))
        self.assertTrue(Path(verify_export.__file__).resolve().is_relative_to(ROOT.resolve()))
        self.assertTrue(callable(run_state.operate))
        self.assertTrue(callable(verify_export.verify))


class HuokeEndingGateTests(unittest.TestCase):
    def test_blocks_fullscreen_broll_in_final_3_5s_and_allows_earlier_or_floating(self):
        # 20s video (600 frames at 30fps) -> protected tail starts at frame 495 (16.5s)
        bad = check_huoke_ending.check_ending(
            [{"id": "B1", "startFrame": 400, "endFrame": 510, "fullscreen": True}],
            total_frames=600, fps=30.0,
        )
        self.assertFalse(bad["pass"])
        self.assertEqual(bad["protected_start_frame"], 495)
        self.assertEqual(len(bad["violations"]), 1)

        ok = check_huoke_ending.check_ending(
            [
                {"id": "B1", "startFrame": 300, "endFrame": 495, "fullscreen": True},
                {"id": "F1", "startFrame": 500, "endFrame": 580, "overlay_mode": "floating"},
            ],
            total_frames=600, fps=30.0,
        )
        self.assertTrue(ok["pass"], ok["errors"])
        self.assertEqual(len(ok["allowed_non_fullscreen"]), 1)

    def test_detects_closing_cta_earlier_than_3_5s_from_captions(self):
        # 30s video (900 frames). Closing CTA starts at 24.0s (frame 720), earlier than 26.5s (frame 795).
        captions = {
            "cards": [
                {"id": "c1", "start": 1_000_000, "end": 5_000_000, "text": "今天聊一个真问题"},
                {"id": "c2", "start": 24_000_000, "end": 27_500_000, "text": "评论区扣666我发你资料"},
                {"id": "c3", "start": 27_500_000, "end": 29_800_000, "text": "点个关注不迷路"},
            ]
        }
        res = check_huoke_ending.check_ending(
            [{"id": "B2", "startFrame": 600, "endFrame": 750, "fullscreen": True}],
            total_frames=900, fps=30.0, captions_data=captions,
        )
        self.assertFalse(res["pass"])
        self.assertEqual(res["cta_start_frame"], 720)
        self.assertEqual(res["protected_start_frame"], 720)
        self.assertIn("closing CTA", res["errors"][0])

    def test_body_mention_does_not_false_positive_and_signoff_after_cta_is_handled(self):
        # 60s video (1800 frames). Body at 40s mentions "关注" (not CTA), followed by 12s body speech + B-Roll at 44-50s,
        # real closing CTA starts at 55.5s, followed by 1.5s sign-off at 58s.
        captions = {
            "cards": [
                {"id": "c1", "start": 1_000_000, "end": 10_000_000, "text": "今天讲AI知识库搭建"},
                {"id": "c2", "start": 40_000_000, "end": 43_000_000, "text": "很多人非常关注这个成本问题"},
                {"id": "c3", "start": 43_000_000, "end": 50_000_000, "text": "其实只要拆成三步就能落地"},
                {"id": "c4", "start": 50_000_000, "end": 55_000_000, "text": "我们实测下来效率提升了十倍"},
                {"id": "c5", "start": 55_500_000, "end": 58_000_000, "text": "评论区扣666我把模板发你"},
                {"id": "c6", "start": 58_000_000, "end": 59_600_000, "text": "咱们下期再见"},
            ]
        }
        # B-Roll at 44s..50s (frames 1320..1500) MUST PASS (ends 5.5s before real CTA!)
        ok = check_huoke_ending.check_ending(
            [{"id": "B-mid", "startFrame": 1320, "endFrame": 1500, "fullscreen": True}],
            total_frames=1800, fps=30.0, captions_data=captions,
        )
        self.assertTrue(ok["pass"], ok["errors"])
        self.assertEqual(ok["cta_start_frame"], 1665)  # 55.5s * 30 = 1665

        # B-Roll invading 55.5s closing CTA MUST FAIL
        bad = check_huoke_ending.check_ending(
            [{"id": "B-late", "startFrame": 1560, "endFrame": 1680, "fullscreen": True}],
            total_frames=1800, fps=30.0, captions_data=captions,
        )
        self.assertFalse(bad["pass"])
        self.assertIn("closing CTA", bad["errors"][0])

    def test_rejects_tail_below_3_0s_and_cli_exit_code(self):
        with self.assertRaises(ValueError):
            check_huoke_ending.check_ending([], total_frames=600, fps=30.0, min_tail_seconds=2.0)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "plan.json"
            p.write_text(json.dumps({
                "fps": 30,
                "total_frames": 600,
                "broll_windows": [{"id": "B1", "startFrame": 450, "endFrame": 560}],
            }), encoding="utf-8")
            r = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS / "check_huoke_ending.py"), str(p)],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(r.returncode, 1)
            self.assertFalse(json.loads(r.stdout)["pass"])


class CheckCaptionsAndMcpGuardrailTests(unittest.TestCase):
    def test_check_captions_catches_pagination_empty_maxlines_safearea_and_glossary(self):
        bad = {
            "page": {"hasMore": True},
            "cards": [
                {"id": "c1", "start": 0, "end": 1_000_000, "text": "   "},
                {"id": "c2", "start": 1_000_000, "end": 2_000_000, "text": "Workbody 很好用",
                 "ownStyle": {"maxLines": 1}, "ownLayout": {"left": 50, "top": 1400, "width": 960, "height": 120}},
            ],
        }
        terms = check_captions.parse_glossary(ROOT / "references/terminology.md")
        res = check_captions.check_captions(bad, glossary_terms=terms)
        self.assertFalse(res["captions_pass"])
        joined = "\n".join(res["errors"])
        self.assertIn("hasMore", joined)
        self.assertIn("empty/whitespace", joined)
        self.assertIn("maxLines", joined)
        self.assertIn("outside safe area", joined)
        self.assertTrue(any(h["expected"] == "WorkBuddy" for h in res["glossary_hits"]))

    def test_check_captions_valid_passes(self):
        good = {
            "page": {"hasMore": False},
            "cards": [
                {"id": "c1", "start": 0, "end": 1_000_000, "text": "WorkBuddy 和 Codex 实战活动",
                 "ownStyle": {}, "ownLayout": {"left": 108, "top": 1400, "width": 864, "height": 100}},
                {"id": "c2", "start": 1_000_000, "end": 2_000_000, "text": "用 SKILL.md 配合 AI 与 Claude Code",
                 "ownStyle": {}, "ownLayout": {"left": 108, "top": 1400, "width": 864, "height": 100}},
            ],
        }
        terms = check_captions.parse_glossary(ROOT / "references/terminology.md")
        res = check_captions.check_captions(good, glossary_terms=terms)
        self.assertTrue(res["captions_pass"], res)
        self.assertEqual(res["glossary_hits"], [])

    def test_check_captions_strict_glossary_cross_card_split_and_script_check(self):
        terms = check_captions.parse_glossary(ROOT / "references/terminology.md")
        # 1) Cross-card confusable split ('沃克巴' + '利和科戴克斯') must fail hard as errors
        split_bad = {
            "page": {"hasMore": False},
            "cards": [
                {"id": "c14", "start": 0, "end": 1_000_000, "text": "很多人第一次搭建沃克巴"},
                {"id": "c15", "start": 1_000_000, "end": 2_000_000, "text": "利和科戴克斯的自动化流程。"},
            ],
        }
        res_split = check_captions.check_captions(split_bad, glossary_terms=terms)
        self.assertFalse(res_split["captions_pass"])
        kinds = {h["kind"] for h in res_split["glossary_hits"]}
        self.assertIn("cross_card_confusable", kinds)
        self.assertIn("confusable", kinds)
        self.assertTrue(any("WorkBuddy" in e for e in res_split["errors"]), res_split["errors"])
        self.assertTrue(any("Codex" in e for e in res_split["errors"]), res_split["errors"])

        # 2) Cross-card brand split ('Work' + 'Buddy') must also fail hard
        brand_split = {
            "page": {"hasMore": False},
            "cards": [
                {"id": "c1", "start": 0, "end": 1_000_000, "text": "我们在用 Work"},
                {"id": "c2", "start": 1_000_000, "end": 2_000_000, "text": "Buddy 做实战"},
            ],
        }
        res_brand = check_captions.check_captions(brand_split, glossary_terms=terms)
        self.assertFalse(res_brand["captions_pass"])
        self.assertTrue(any(h["kind"] == "cross_card_split" and h["expected"] == "WorkBuddy" for h in res_brand["glossary_hits"]))

        # 3) Word boundary protection: 'email' / 'clip' / 'GitHub' must NOT false-positive on AI / IP / Git
        no_fp = {
            "page": {"hasMore": False},
            "cards": [
                {"id": "c1", "start": 0, "end": 1_000_000, "text": "发 email 和 clip 到 GitHub"},
            ],
        }
        res_fp = check_captions.check_captions(no_fp, glossary_terms=terms)
        self.assertTrue(res_fp["captions_pass"], res_fp)
        self.assertEqual(res_fp["glossary_hits"], [])

        # 4) --script with --script-section enforces casing and flags missing technical terms
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "script.md"
            sp.write_text(
                "# 口播稿\n> 来源：口播提纲\n\n## 第 3 条｜测试\n我们用 WorkBuddy 和 CustomTool 做 AI 实操\n\n## 第 4 条｜另一条\n聊聊 OpenClaw\n",
                encoding="utf-8",
            )
            cp = Path(td) / "caps.json"
            cp.write_text(json.dumps({
                "page": {"hasMore": False},
                "cards": [{"id": "c1", "start": 0, "end": 1_000_000, "text": "我们用 customtool 做 AI 实操"}],
            }, ensure_ascii=False), encoding="utf-8")
            r = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPTS / "check_captions.py"), str(cp),
                    "--glossary", str(ROOT / "references/terminology.md"),
                    "--script", str(sp), "--script-section", "第 3 条",
                ],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(r.returncode, 1)
            out = json.loads(r.stdout)
            self.assertFalse(out["captions_pass"])
            self.assertTrue(any(h["expected"] == "CustomTool" for h in out["glossary_hits"]))
            self.assertIn("WorkBuddy", out["script_missing_terms"])
            self.assertNotIn("OpenClaw", out["script_missing_terms"])
            self.assertNotIn("macOS", out["script_missing_terms"])

    def test_chatcut_mcp_blocks_maxlines_and_empty_set_card_text(self):
        ns = argparse.Namespace(preview_export=False, state_dir=None, revision=None)
        with self.assertRaises(ValueError):
            chatcut_mcp.check_calls([{"name": "edit_captions", "arguments": {"json": json.dumps({"style": {"maxLines": 2}})}}], ns)
        with self.assertRaises(ValueError):
            chatcut_mcp.check_calls([{"name": "edit_captions", "arguments": {"action": "set_card_text", "cardId": "c1", "text": "  "}}], ns)
        # Non-empty set_card_text is allowed
        chatcut_mcp.check_calls([{"name": "edit_captions", "arguments": {"action": "set_card_text", "cardId": "c1", "text": "WorkBuddy"}}], ns)

    def test_ensure_chatcut_detects_codex_config(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ensure_chatcut", SCRIPTS / "ensure-chatcut.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".codex").mkdir()
            fake_bin = home / "fake-chatcut-mcp"
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            (home / ".codex/config.toml").write_text(
                f'[mcp_servers.chatcut_desktop]\ncommand = "{fake_bin}"\n', encoding="utf-8"
            )
            rep, _ = mod.inspect(home, "darwin")
            self.assertTrue(rep["codex_config_present"])
            self.assertTrue(any(s["host"] == "codex" and s["command_executable"] for s in rep["local_servers"]))


if __name__ == "__main__":
    unittest.main()

"""Isolated workflow states and synthetic media; no ChatCut or real project edits."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import run_state as state


class FinishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
            raise unittest.SkipTest('ffmpeg and ffprobe required for real decode fixtures')
        cls.media_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.media_dir.cleanup)
        cls.valid = Path(cls.media_dir.name) / 'synthetic.mp4'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=c=black:s=160x240:r=30',
                        '-f','lavfi','-i','sine=frequency=440:sample_rate=48000','-t','0.5',
                        '-c:v','libx264','-preset','ultrafast','-pix_fmt','yuv420p','-c:a','aac',
                        '-shortest',str(cls.valid)],check=True,capture_output=True,timeout=30)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.video = self.root/'output.mp4'
        shutil.copyfile(self.valid,self.video)
        self.call('init')
        self.call('preview',locator='fixture://preview')
        self.call('approve',message='SYNTHETIC TEST CONFIRMATION ONLY')

    def call(self, action, **kwargs):
        data=dict(action=action,dir=str(self.root),revision='fixture-v1',output=str(self.video),
                  expected_duration=.5,expected_width=160,expected_height=240,expected_fps=30,
                  expected_codec='h264')
        data.update(kwargs)
        return state.operate(argparse.Namespace(**data))

    def data(self):
        return json.loads((self.root/'run-state.json').read_text())

    def rejected_unchanged(self, **kwargs):
        old=(self.root/'run-state.json').read_bytes()
        with self.assertRaises((ValueError,OSError)):
            self.call('finish',**kwargs)
        self.assertEqual(old,(self.root/'run-state.json').read_bytes())

    def test_valid_file_records_current_hash_revision_and_specs(self):
        result=self.call('finish')
        self.assertEqual(result['status'],'completed')
        proof=self.data()['technical_verification']
        self.assertEqual(proof['sha256'],state.file_hash(self.video))
        self.assertEqual(proof['revision'],'fixture-v1')
        self.assertEqual(proof['expected']['width'],160)
        self.assertTrue(proof['decode_pass'])
        self.assertTrue(result['technical_evidence_current'])
        self.assertIn('audible mix and clipping',proof['unverified'])

    def test_nonempty_fake_mp4_is_rejected(self):
        self.video.write_text('not a video')
        self.rejected_unchanged()

    def test_empty_file_is_rejected(self):
        self.video.write_bytes(b'')
        self.rejected_unchanged()

    def test_wrong_expectations_are_rejected(self):
        for kwargs in [dict(expected_duration=2),dict(expected_width=1080),
                       dict(expected_fps=25),dict(expected_codec='hevc')]:
            with self.subTest(kwargs=kwargs):self.rejected_unchanged(**kwargs)

    def test_approval_revision_must_match(self):
        self.rejected_unchanged(revision='another-version')

    def test_dirty_invalidates_previous_approval(self):
        self.call('dirty')
        self.rejected_unchanged()

    def test_pending_stage_prevents_completion(self):
        self.call('start',stage='export')
        self.rejected_unchanged()

    def test_missing_expected_duration_prevents_completion(self):
        self.rejected_unchanged(expected_duration=None)

    def test_missing_verifier_dependency_does_not_finish(self):
        with patch.object(state,'verify',side_effect=ValueError('ffprobe unavailable')):
            self.rejected_unchanged()

    def test_decode_failure_does_not_finish(self):
        with patch.object(state,'verify',return_value={'technical_pass':True,'decode_pass':False}):
            self.rejected_unchanged()

    def test_file_change_during_validation_is_rejected(self):
        actual=state.verify
        def changing(*args,**kwargs):
            result=actual(*args,**kwargs)
            with self.video.open('ab') as stream:stream.write(b'changed')
            return result
        with patch.object(state,'verify',side_effect=changing):self.rejected_unchanged()

    def test_replaced_or_missing_completed_file_invalidates_summary(self):
        self.call('finish')
        self.video.write_text('replaced')
        self.assertEqual(self.call('summary')['status'],'needs_reverification')
        self.video.unlink()
        self.assertEqual(self.call('summary')['status'],'needs_reverification')

    def test_completed_run_can_be_dirtied_for_a_new_review(self):
        self.call('finish')
        self.call('dirty')
        self.assertNotIn('technical_verification',self.data())
        self.assertNotIn('approved_revision',self.data())
        self.rejected_unchanged()

    def test_legacy_completed_state_without_proof_is_not_trusted(self):
        data=self.data();data.update(status='completed',output=str(self.video))
        state.save(self.root/'run-state.json',data)
        self.assertEqual(self.call('summary')['status'],'needs_reverification')

if __name__=='__main__':unittest.main()

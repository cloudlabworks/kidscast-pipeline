import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

from kidscast import cli


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.script = json.loads(cli.SEED.read_text())

    def tearDown(self):
        self.temp.cleanup()

    def ready(self):
        path = cli.create_episode(self.root, "demo", self.script)
        with wave.open(str(path / "episode.wav"), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(22050)
            w.writeframes(b"\0\0" * 2205)
        (path / "episode.srt").write_text("1\n00:00:00,000 --> 00:00:00,100\nTest fixture\n")
        cli.write_json(path / "timing.json", {"duration_seconds": 0.1})
        return path

    def test_seed_structural_validity(self):
        result = cli.validate_script(self.script)
        self.assertEqual(result["structural_validation"], "pass")
        self.assertIn("science accuracy against cited sources", result["human_checks_required"])

    def test_bad_scripts_rejected(self):
        mutations = [lambda s: s.update(question="x" * 201),
                     lambda s: s.update(question="bad\nquestion"),
                     lambda s: s.update(sources=[]),
                     lambda s: s.update(lines=s["lines"][:2]),
                     lambda s: s["lines"][0].update(speaker="Stranger"),
                     lambda s: s["lines"][0].update(text="bad\x00text")]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                script = copy.deepcopy(self.script); mutate(script)
                with self.assertRaises(ValueError): cli.validate_script(script)

    def test_traversal_and_symlink_escape(self):
        for name in ("../escape", "/tmp/escape", "", ".", "x/y", "UPPER"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                cli.create_episode(self.root, name, self.script)
        (self.root / "private").symlink_to(self.root.parent, target_is_directory=True)
        with self.assertRaises(ValueError): cli.create_episode(self.root, "escape", self.script)

    def test_no_child_output_before_approval(self):
        self.ready()
        with self.assertRaises(ValueError): cli.export_episode(self.root, "demo")
        self.assertFalse((self.root / "child").exists())

    def test_rejection_blocks_export(self):
        self.ready()
        cli.record_decision(self.root, "demo", "rejected", "Test-only rejection")
        with self.assertRaises(ValueError): cli.export_episode(self.root, "demo")

    def test_approved_fixture_exports_and_rejection_revokes(self):
        self.ready()
        cli.record_decision(self.root, "demo", "approved", "Synthetic test, not human approval")
        target = cli.export_episode(self.root, "demo")
        self.assertTrue((target / "episode.wav").exists())
        cli.record_decision(self.root, "demo", "rejected", "Synthetic test revocation")
        self.assertFalse((target / "episode.wav").exists())
        with self.assertRaises(ValueError): cli.export_episode(self.root, "demo")

    def test_each_changed_asset_invalidates_approval(self):
        path = self.ready()
        for name in cli.ASSETS:
            with self.subTest(asset=name):
                cli.record_decision(self.root, "demo", "approved", "Synthetic test")
                target = cli.export_episode(self.root, "demo")
                original = (path / name).read_bytes()
                (path / name).write_bytes(original + b" ")
                with self.assertRaises(ValueError): cli.export_episode(self.root, "demo")
                self.assertFalse((target / "episode.wav").exists())
                (path / name).write_bytes(original)

    def test_missing_asset_and_asset_symlink_fail_closed(self):
        path = self.ready()
        (path / "episode.wav").unlink()
        with self.assertRaises(ValueError): cli.content_hash(path)
        (path / "episode.wav").symlink_to(cli.SEED)
        with self.assertRaises(ValueError): cli.content_hash(path)

    def test_deleted_asset_revokes_prior_export(self):
        path = self.ready()
        cli.record_decision(self.root, "demo", "approved", "Synthetic test")
        target = cli.export_episode(self.root, "demo")
        (path / "episode.srt").unlink()
        with self.assertRaises(ValueError): cli.export_episode(self.root, "demo")
        self.assertFalse((target / "episode.wav").exists())

    def test_review_cannot_be_piped_or_flag_approved(self):
        self.ready()
        result = subprocess.run([sys.executable, "-m", "kidscast", "--root", str(self.root),
                                 "review", "demo"], input="APPROVE\nTest\n", text=True, capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("interactive terminal", result.stderr)
        self.assertFalse((self.root / "private/demo/approval.json").exists())

    def test_render_failure_does_not_leave_valid_approval(self):
        path = self.ready()
        cli.record_decision(self.root, "demo", "approved", "Synthetic test")
        target = cli.export_episode(self.root, "demo")
        with patch.object(cli.sys, "platform", "darwin"), patch.object(cli.shutil, "which", return_value="tool"), \
             patch.object(cli.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "say")):
            with self.assertRaises(subprocess.CalledProcessError): cli.render(self.root, "demo")
        self.assertFalse((target / "episode.wav").exists())
        with self.assertRaises(ValueError): cli.approved(self.root, "demo")

    def test_export_symlink_blocked(self):
        self.ready(); cli.record_decision(self.root, "demo", "approved", "Synthetic test")
        (self.root / "child").symlink_to(self.root.parent, target_is_directory=True)
        with self.assertRaises(ValueError): cli.export_episode(self.root, "demo")

    def test_revocation_never_follows_child_directory_symlink(self):
        self.ready()
        with tempfile.TemporaryDirectory() as outside:
            victim = Path(outside) / "demo"
            victim.mkdir()
            (victim / "episode.wav").write_bytes(b"preserve")
            (self.root / "child").symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                cli.record_decision(self.root, "demo", "rejected", "Synthetic test")
            self.assertEqual((victim / "episode.wav").read_bytes(), b"preserve")


if __name__ == "__main__":
    unittest.main()

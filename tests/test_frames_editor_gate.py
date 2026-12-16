"""Frames, Editor and Parent Gate checks. Disposable temp dirs and synthetic approvals only;
the real demo episode is never touched."""
import copy
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave

from kidscast import cli, editor, frames, gate

HAVE_PILLOW = frames.Image is not None
HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
SEED_SHOTS = json.loads(frames.SHOTS.read_text())


def synthetic_audio(path, script, seconds_per_line=0.3):
    """Silent WAV, timing and SRT shaped like a real render, so tests never call `say`."""
    rate, timing, start = 22050, [], 0.0
    with wave.open(str(path / "episode.wav"), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        for line in script["lines"]:
            w.writeframes(b"\0\0" * round(rate * seconds_per_line))
            timing.append({"speaker": line["speaker"], "start": start, "end": start + seconds_per_line,
                           "text": line["text"]})
            start += seconds_per_line
    cli.write_json(path / "timing.json", {"duration_seconds": start, "utterances": timing})
    (path / "episode.srt").write_text("\n".join(
        f"{i}\n{cli.timecode(t['start'])} --> {cli.timecode(t['end'])}\n{t['speaker']}: {t['text']}\n"
        for i, t in enumerate(timing, 1)))


def png_bytes(image):
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=False)
    return buffer.getvalue()


class ShotListTests(unittest.TestCase):
    def setUp(self):
        self.script = json.loads(cli.SEED.read_text())

    def test_seed_shot_list_is_valid(self):
        self.assertEqual(len(frames.validate_shots(SEED_SHOTS, self.script)), len(self.script["lines"]))

    def test_bad_shot_lists_rejected(self):
        mutations = [lambda s: s["shots"].pop(),
                     lambda s: s["shots"].reverse(),
                     lambda s: s["shots"][0].update(framing="extreme-close"),
                     lambda s: s["shots"][0].update(scene="haunted-house"),
                     lambda s: s["shots"][3].update(framing="close"),       # diagram needs wide/medium
                     lambda s: s["shots"][0].update(motion="spin"),
                     lambda s: s["shots"][0].update(description=""),
                     lambda s: s["shots"][0].update(description="x" * 201),
                     lambda s: s.update(question="Why is the sky blue?")]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                shots = copy.deepcopy(SEED_SHOTS); mutate(shots)
                with self.assertRaises(ValueError): frames.validate_shots(shots, self.script)

    def test_frame_counts_are_whole_and_telescope(self):
        utterances = [{"start": 0.0, "end": 8.875}, {"start": 8.875, "end": 18.955}, {"start": 18.955, "end": 66.409}]
        counts = editor.frame_counts(utterances)
        self.assertEqual(sum(counts), round(66.409 * 24))
        self.assertTrue(all(isinstance(n, int) and n > 0 for n in counts))
        with self.assertRaises(ValueError): editor.frame_counts([{"start": 1.0, "end": 1.01}])

    def test_motion_expressions(self):
        for kind in frames.MOTIONS:
            z, x, y = editor.motion(kind, 48)
            self.assertTrue(z and x and y)
        with self.assertRaises(ValueError): editor.motion("spin", 48)

    def test_missing_pillow_is_reported_clearly(self):
        with patch.object(frames, "Image", None):
            with self.assertRaisesRegex(ImportError, "pip install Pillow"):
                frames.render_bat_sprite()


@unittest.skipUnless(HAVE_PILLOW, "Pillow not installed")
class FrameRenderTests(unittest.TestCase):
    def setUp(self):
        self.script = json.loads(cli.SEED.read_text())

    def test_same_shot_gives_identical_bytes(self):
        shot = SEED_SHOTS["shots"][0]
        first, second = frames.render_shot(shot, 0, "Flicker"), frames.render_shot(shot, 0, "Flicker")
        self.assertEqual(png_bytes(first[0]), png_bytes(second[0]))
        self.assertEqual(png_bytes(first[1]), png_bytes(second[1]))
        line = self.script["lines"][0]
        self.assertEqual(png_bytes(frames.render_caption(line["speaker"], line["text"])),
                         png_bytes(frames.render_caption(line["speaker"], line["text"])))

    def test_every_framing_and_scene_renders_at_expected_sizes(self):
        cases = [{"framing": f, "scene": "patch"} for f in frames.FRAMINGS] + \
                [{"framing": "wide", "scene": s} for s in frames.SCENES if s != "patch"]
        for n, shot in enumerate(cases):
            with self.subTest(shot=shot):
                still, glow = frames.render_shot(shot, n, "Glow")
                self.assertEqual(still.size, (frames.W, frames.H))
                self.assertEqual(glow.size, (frames.W // frames.GLOW_DIV, frames.H // frames.GLOW_DIV))
        self.assertEqual(frames.render_caption("Flicker", "Hello!").size, (frames.OUT_W, frames.CAPTION_H))
        self.assertEqual(frames.render_bat_sprite().mode, "RGBA")


@unittest.skipUnless(HAVE_PILLOW and HAVE_FFMPEG, "Pillow and ffmpeg/ffprobe required")
class EditorAndGateTests(unittest.TestCase):
    """One synthetic 2.1 s episode is rendered once; each test works on its own copy."""

    @classmethod
    def setUpClass(cls):
        cls.template = tempfile.TemporaryDirectory()
        root = Path(cls.template.name)
        script = json.loads(cli.SEED.read_text())
        path = cli.create_episode(root, "demo", script)
        synthetic_audio(path, script)
        frames.render_frames(root, "demo")
        cls.video, cls.manifest = editor.assemble_video(root, "demo")

    @classmethod
    def tearDownClass(cls):
        cls.template.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "runtime"
        shutil.copytree(self.template.name, self.root, symlinks=True)
        self.path = self.root / "private/demo"
        self.app = gate.GateApp(self.root, "demo", 8765, token="t" * 32, csrf="c" * 32)

    def tearDown(self):
        self.temp.cleanup()

    # -- editor ---------------------------------------------------------------------------------
    def test_ffprobe_verifies_synthetic_episode(self):
        info = editor.probe(self.path / "episode.mp4")
        streams = {s["codec_type"]: s for s in info["streams"]}
        self.assertEqual((streams["video"]["width"], streams["video"]["height"]), (1280, 720))
        self.assertEqual(streams["video"]["codec_name"], "h264")
        self.assertEqual(streams["video"]["r_frame_rate"], "24/1")
        self.assertEqual(int(streams["video"]["nb_read_frames"]), round(2.1 * 24))
        self.assertEqual(streams["audio"]["codec_name"], "aac")
        self.assertEqual(streams["subtitle"]["codec_name"], "mov_text")
        self.assertLessEqual(abs(float(info["format"]["duration"]) - 2.1), 1 / 24)
        manifest = json.loads((self.path / "edit.json").read_text())
        self.assertEqual(manifest["output_sha256"], cli.file_sha256(self.path / "episode.mp4"))
        self.assertIn("frames/shot-06.png", manifest["inputs"])
        self.assertTrue(cli.video_current(self.path))
        self.assertFalse((self.path / "edit-work").exists())

    def test_video_and_shots_are_in_the_approval_hash(self):
        with_video = cli.content_hash(self.path)
        moved = self.path / "episode.mp4.aside"
        (self.path / "episode.mp4").rename(moved)
        self.assertNotEqual(cli.content_hash(self.path), with_video)
        moved.rename(self.path / "episode.mp4")
        cli.record_decision(self.root, "demo", "approved", "Synthetic test, not human approval")
        target = cli.export_episode(self.root, "demo")
        self.assertTrue((target / "episode.mp4").exists())
        for name in ("episode.mp4", "shots.json"):
            with self.subTest(asset=name):
                original = (self.path / name).read_bytes()
                (self.path / name).write_bytes(original + b" ")
                with self.assertRaises(ValueError): cli.export_episode(self.root, "demo")
                self.assertFalse((target / "episode.mp4").exists())
                (self.path / name).write_bytes(original)
                cli.record_decision(self.root, "demo", "approved", "Synthetic test")
                cli.export_episode(self.root, "demo")

    def test_audio_rerender_drops_stale_video_and_approval(self):
        cli.record_decision(self.root, "demo", "approved", "Synthetic test")
        with patch.object(cli.sys, "platform", "darwin"), patch.object(cli.shutil, "which", return_value="tool"), \
             patch.object(cli.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "say")):
            with self.assertRaises(subprocess.CalledProcessError): cli.render(self.root, "demo")
        self.assertFalse((self.path / "episode.mp4").exists())
        self.assertFalse((self.path / "edit.json").exists())
        with self.assertRaises(ValueError): cli.approved(self.root, "demo")

    def test_video_older_than_audio_cannot_be_approved(self):
        with open(self.path / "episode.wav", "ab") as handle:
            handle.write(b"\0\0")
        self.assertFalse(cli.video_current(self.path))
        with self.assertRaisesRegex(ValueError, "stale"):
            cli.record_decision(self.root, "demo", "approved", "Synthetic test")

    def test_rerunning_frames_invalidates_video_and_approval(self):
        cli.record_decision(self.root, "demo", "approved", "Synthetic test")
        frames.render_frames(self.root, "demo")
        self.assertFalse((self.path / "episode.mp4").exists())
        self.assertEqual(json.loads((self.path / "approval.json").read_text())["decision"], "invalidated")

    # -- gate -----------------------------------------------------------------------------------
    def get(self, target, host="127.0.0.1:8765", **headers):
        return self.app.handle("GET", target, {"Host": host, **headers})

    def post(self, path, body, csrf="c" * 32, origin="http://127.0.0.1:8765", host="127.0.0.1:8765"):
        headers = {"Host": host, "Content-Type": "application/json", "Origin": origin, "X-CSRF-Token": csrf}
        return self.app.handle("POST", path + "?t=" + "t" * 32, headers, json.dumps(body).encode())

    def decision(self, decision, reason="Synthetic test note", checks=None, digest=None):
        required = json.loads((self.path / "validation.json").read_text())["human_checks_required"]
        return {"decision": decision, "reason": reason, "content_digest": digest or cli.content_hash(self.path),
                "checks": required if checks is None else checks}

    def log(self):
        return [json.loads(x) for x in (self.path / "review-log.jsonl").read_text().splitlines()]

    def test_gate_needs_the_launch_token(self):
        for target in ("/", "/?t=wrong", "/video", "/status", "/video?t=" + "x" * 32):
            with self.subTest(target=target):
                response = self.get(target)
                self.assertEqual(response.status, 403)
                self.assertNotIn(b"Flicker", response.body)

    def test_gate_rejects_foreign_host(self):
        for host in ("attacker.example", "attacker.example:8765", "127.0.0.1:9999", ""):
            with self.subTest(host=host):
                self.assertEqual(self.get("/?t=" + "t" * 32, host=host).status, 403)

    def test_page_sets_cookie_and_serves_video_ranges(self):
        page = self.get("/?t=" + "t" * 32)
        self.assertEqual(page.status, 200)
        self.assertIn(b"Why do fireflies glow?", page.body)
        self.assertIn(b'src="/video"', page.body)
        self.assertNotIn(b"t" * 32, page.body)                # token never written into the page
        self.assertIn("HttpOnly; SameSite=Strict", page.headers["Set-Cookie"])
        self.assertIn("frame-ancestors 'none'", page.headers["Content-Security-Policy"])
        cookie = {"Cookie": "kidscast_gate=" + "t" * 32}
        partial = self.get("/video", Range="bytes=0-99", **cookie)
        self.assertEqual((partial.status, len(partial.body)), (206, 100))
        self.assertEqual(partial.body, (self.path / "episode.mp4").read_bytes()[:100])
        self.assertEqual(self.get("/video", **cookie).status, 200)
        self.assertEqual(self.get("/decision", **cookie).status, 404)   # no GET route can decide

    def test_post_needs_csrf_and_same_origin(self):
        for kwargs in ({"csrf": ""}, {"csrf": "x" * 32}, {"origin": "http://attacker.example"}, {"origin": ""}):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.post("/decision", self.decision("approved"), **kwargs).status, 403)
        self.assertFalse(json.loads((self.path / "approval.json").read_text()).get("decision") == "approved")
        self.assertTrue(all(entry["outcome"] == "refused" for entry in self.log()))

    def test_changed_content_refuses_decision(self):
        stale = self.decision("approved", digest="0" * 64)
        response = self.post("/decision", stale)
        self.assertEqual(response.status, 409)
        self.assertNotEqual(json.loads((self.path / "approval.json").read_text())["decision"], "approved")
        self.assertEqual(self.log()[-1]["digest_presented"], "0" * 64)

    def test_reject_is_logged_and_export_stays_blocked(self):
        self.assertEqual(self.post("/export", {}).status, 409)        # blocked before any decision
        response = self.post("/decision", self.decision("rejected", reason="Too fast for a 5-year-old"))
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads((self.path / "approval.json").read_text())["decision"], "rejected")
        self.assertEqual(self.post("/export", {}).status, 409)
        entries = self.log()
        self.assertEqual([(e["action"], e["outcome"]) for e in entries],
                         [("export", "refused"), ("decision", "accepted"), ("export", "refused")])
        self.assertEqual(entries[1]["reason"], "Too fast for a 5-year-old")
        self.assertFalse((self.root / "child/demo/episode.mp4").exists())

    def test_approval_needs_reason_and_every_check(self):
        self.assertEqual(self.post("/decision", self.decision("approved", checks=[])).status, 400)
        self.assertEqual(self.post("/decision", self.decision("approved", reason="  ")).status, 400)
        self.assertEqual(self.post("/decision", {**self.decision("approved"), "decision": "APPROVE"}).status, 400)
        self.assertNotEqual(json.loads((self.path / "approval.json").read_text())["decision"], "approved")

    def test_synthetic_approval_unblocks_export_of_exact_content(self):
        self.assertEqual(self.post("/decision", self.decision("approved")).status, 200)
        approval = json.loads((self.path / "approval.json").read_text())
        self.assertEqual(approval["operator"], gate.OPERATOR)
        self.assertTrue(self.app.status()["export_allowed"])
        exported = self.post("/export", {})
        self.assertEqual(exported.status, 200)
        self.assertTrue((self.root / "child/demo/episode.mp4").exists())

    def test_gate_without_video_shows_banner_and_refuses_approval(self):
        cli.invalidate_video(self.root, "demo")
        page = self.get("/?t=" + "t" * 32)
        self.assertIn(b"Video not available yet", page.body)
        self.assertNotIn(b"<video", page.body)
        self.assertEqual(self.post("/decision", self.decision("approved")).status, 409)


if __name__ == "__main__":
    unittest.main()

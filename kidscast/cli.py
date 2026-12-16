"""Local parent-operated prototype; not a production identity boundary."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
import wave

PROJECT = Path(__file__).resolve().parent.parent
ROOT = PROJECT / "runtime"
SEED = PROJECT / "data/seeds/fireflies.json"
ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
VOICES = {"Flicker": "Samantha", "Glow": "Daniel"}
ASSETS = ("script.json", "episode.wav", "episode.srt", "timing.json")
# Hashed when present, so adding or removing one also changes the digest.
VIDEO_ASSETS = ("shots.json", "episode.mp4", "edit.json")
VIDEO_INPUTS = ("script.json", "shots.json", "episode.wav", "episode.srt", "timing.json")


def stamp():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, value):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)


def episode_path(root, episode_id, create=False):
    if not ID.fullmatch(episode_id):
        raise ValueError("Episode ID must be 1–64 lowercase letters, digits, underscores or hyphens.")
    root = Path(root).resolve()
    path = root / "private" / episode_id
    if not path.resolve().is_relative_to(root) or path.is_symlink():
        raise ValueError("Episode path escapes private storage.")
    if create:
        path.mkdir(parents=True, mode=0o700, exist_ok=False)
    return path


def validate_script(script):
    if not isinstance(script, dict):
        raise ValueError("Script must be a JSON object.")
    question = script.get("question", "")
    if not isinstance(question, str) or not 1 <= len(question) <= 200 or not question.isprintable():
        raise ValueError("Question must be 1–200 printable characters.")
    if script.get("kind") not in ("SEED", "DYNAMIC"):
        raise ValueError("Script kind must be SEED or DYNAMIC.")
    if not isinstance(script.get("sources"), list) or not script["sources"]:
        raise ValueError("Science citations are required; human factual review is still required.")
    for source in script["sources"]:
        if not isinstance(source, dict) or not str(source.get("url", "")).startswith("https://"):
            raise ValueError("Each source needs an HTTPS URL.")
    lines = script.get("lines")
    if not isinstance(lines, list) or not 3 <= len(lines) <= 40:
        raise ValueError("Script must have 3–40 lines.")
    speakers, sections, words = set(), set(), 0
    for line in lines:
        if not isinstance(line, dict) or line.get("speaker") not in VOICES:
            raise ValueError("Only Flicker and Glow may speak.")
        text = line.get("text", "")
        if not isinstance(text, str) or not text.isprintable() or not 1 <= len(text) <= 1000:
            raise ValueError("Each line needs 1–1000 printable characters.")
        if line.get("section") not in ("hook", "body", "takeaway"):
            raise ValueError("Line section must be hook, body, or takeaway.")
        speakers.add(line["speaker"])
        sections.add(line["section"])
        words += len(text.split())
    if speakers != set(VOICES) or sections != {"hook", "body", "takeaway"}:
        raise ValueError("Both hosts and hook/body/takeaway are required.")
    if not 150 <= words <= 350:
        raise ValueError("Script must contain 150–350 words.")
    return {"structural_validation": "pass", "words": words,
            "human_checks_required": ["science accuracy against cited sources", "age appropriateness",
                                      "reading level", "private information", "audio and captions"]}


def create_episode(root, episode_id, script):
    result = validate_script(script)
    path = episode_path(root, episode_id, create=True)
    write_json(path / "script.json", script)
    write_json(path / "validation.json", result)
    write_json(path / "state.json", {"status": "awaiting-render", "created_at": stamp()})
    return path


def check_regular(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing or unsafe asset: " + path.name)


def content_hash(path):
    h = hashlib.sha256()
    for name in ASSETS:
        file = path / name
        check_regular(file)
        h.update(name.encode())
        h.update(b"\0")
        h.update(file.read_bytes())
    for name in VIDEO_ASSETS:
        file = path / name
        if file.exists() or file.is_symlink():
            check_regular(file)
            h.update(name.encode())
            h.update(b"\0")
            h.update(file.read_bytes())
    return h.hexdigest()


def file_sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def video_current(path):
    """No video, or a video whose edit manifest matches the current script/shots/audio/captions."""
    if not (path / "episode.mp4").exists() and not (path / "episode.mp4").is_symlink():
        return True
    check_regular(path / "episode.mp4")
    check_regular(path / "edit.json")
    manifest = json.loads((path / "edit.json").read_text())
    inputs = manifest.get("inputs", {}) if isinstance(manifest, dict) else {}
    for name in VIDEO_INPUTS:
        check_regular(path / name)
        if inputs.get(name) != file_sha256(path / name):
            return False
    return manifest.get("output_sha256") == file_sha256(path / "episode.mp4")


def invalidate_video(root, episode_id):
    """Frames or audio changed: revoke child copy, invalidate approval, drop the stale video."""
    path = episode_path(root, episode_id)
    revoke_export(root, episode_id)
    write_json(path / "approval.json", {"decision": "invalidated", "at": stamp()})
    for name in ("episode.mp4", "edit.json"):
        item = path / name
        if item.is_symlink():
            raise ValueError("Unsafe video asset.")
        if item.exists():
            item.unlink()


def revoke_export(root, episode_id):
    if not ID.fullmatch(episode_id):
        raise ValueError("Invalid episode ID.")
    root = Path(root).resolve()
    path = root / "child" / episode_id
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        raise ValueError("Unsafe child output path.")
    if path.exists():
        # Only this app's known generated artifacts; preserve unknown files.
        for name in (*ASSETS, *VIDEO_ASSETS, "approval.json"):
            item = path / name
            if item.is_symlink():
                raise ValueError("Unsafe exported asset.")
            if item.exists():
                item.unlink()


def timecode(seconds):
    millis = round(seconds * 1000)
    hours, millis = divmod(millis, 3600000)
    minutes, millis = divmod(millis, 60000)
    seconds, millis = divmod(millis, 1000)
    return f"{hours:02}:{minutes:02}:{seconds:02},{millis:03}"


def render(root, episode_id):
    path = episode_path(root, episode_id)
    check_regular(path / "script.json")
    script = json.loads((path / "script.json").read_text())
    validate_script(script)
    if sys.platform != "darwin" or not shutil.which("say") or not shutil.which("afconvert"):
        raise ValueError("Development rendering requires macOS say and afconvert. Kokoro is not implemented.")
    # Re-rendering always invalidates review (and any video built on the old audio), even if
    # output happens to be identical.
    invalidate_video(root, episode_id)
    write_json(path / "state.json", {"status": "rendering", "backend": "say-development"})
    chunks, timing, start, params = [], [], 0.0, None
    for n, line in enumerate(script["lines"]):
        text_file, aiff, wav = (path / f"line-{n:02}.{ext}" for ext in ("txt", "aiff", "wav"))
        text_file.write_text(line["text"])
        subprocess.run(["say", "-v", VOICES[line["speaker"]], "-r", "150", "-f", str(text_file),
                        "-o", str(aiff)], check=True, timeout=60)
        subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@22050", "-c", "1", str(aiff), str(wav)],
                       check=True, timeout=30)
        with wave.open(str(wav), "rb") as audio:
            current = (audio.getnchannels(), audio.getsampwidth(), audio.getframerate())
            if params and params != current:
                raise ValueError("Audio format changed between lines.")
            params = current
            duration = audio.getnframes() / audio.getframerate()
            chunks.append(audio.readframes(audio.getnframes()))
        timing.append({"speaker": line["speaker"], "voice": VOICES[line["speaker"]],
                       "start": start, "end": start + duration, "text": line["text"]})
        start += duration
    tmp = path / "episode.tmp.wav"
    with wave.open(str(tmp), "wb") as audio:
        audio.setnchannels(params[0]); audio.setsampwidth(params[1]); audio.setframerate(params[2])
        for chunk in chunks:
            audio.writeframes(chunk)
    tmp.replace(path / "episode.wav")
    write_json(path / "timing.json", {"backend": "say-development", "duration_seconds": start,
                                      "target_seconds": [60, 90], "within_target": 60 <= start <= 90,
                                      "utterances": timing})
    (path / "episode.srt").write_text("\n".join(
        f"{i}\n{timecode(t['start'])} --> {timecode(t['end'])}\n{t['speaker']}: {t['text']}\n"
        for i, t in enumerate(timing, 1)))
    write_json(path / "state.json", {"status": "awaiting-parent-review", "rendered_at": stamp()})
    return start


def record_decision(root, episode_id, decision, reason, operator="local-parent-CLI-demo-not-authenticated"):
    """Internal persistence; CLI requires an interactive parent gesture, not authentication."""
    if decision not in ("approved", "rejected") or not reason.strip():
        raise ValueError("Explicit decision and review note required.")
    path = episode_path(root, episode_id)
    digest = content_hash(path)
    if decision == "approved" and not video_current(path):
        raise ValueError("Video is stale for the current script/audio; run edit again before approval.")
    revoke_export(root, episode_id)
    write_json(path / "approval.json", {"decision": decision, "review_note": reason.strip(),
                                        "content_sha256": digest, "at": stamp(),
                                        "operator": operator})
    return digest


def approved(root, episode_id):
    path = episode_path(root, episode_id)
    try:
        check_regular(path / "approval.json")
        decision = json.loads((path / "approval.json").read_text())
        valid = isinstance(decision, dict) and decision.get("decision") == "approved" and decision.get("content_sha256") == content_hash(path) \
            and video_current(path)
    except (ValueError, OSError):
        revoke_export(root, episode_id)
        raise
    if not valid:
        revoke_export(root, episode_id)
        raise ValueError("Not approved, rejected, or content changed. Parent review is required.")
    return path


def export_episode(root, episode_id):
    source = approved(root, episode_id)
    child_root = Path(root).resolve() / "child"
    target = child_root / episode_id
    if target.is_symlink() or not target.resolve().is_relative_to(Path(root).resolve()):
        raise ValueError("Unsafe child output path.")
    target.mkdir(parents=True, exist_ok=True)
    present = [name for name in VIDEO_ASSETS if (source / name).exists()]
    for name in (*ASSETS, *present, "approval.json"):
        if (target / name).is_symlink():
            raise ValueError("Unsafe child output asset.")
        shutil.copyfile(source / name, target / name)
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description="KidsCast local parent-operated prototype")
    parser.add_argument("--root", type=Path, default=ROOT, help="Private runtime root (do not share with children)")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create", help="Create sourced SEED, or import a script; not dynamic generation")
    create.add_argument("id"); create.add_argument("--script", type=Path)
    for name in ("render", "review", "export", "play"):
        sub.add_parser(name).add_argument("id")
    frames = sub.add_parser("frames", help="Render one deterministic still per shot (Pillow)")
    frames.add_argument("id"); frames.add_argument("--shots", type=Path, help="Shot list JSON (default: seed)")
    sub.add_parser("edit", help="Assemble episode.mp4 with ffmpeg and verify with ffprobe").add_argument("id")
    gate = sub.add_parser("gate", help="Local parent review page (127.0.0.1 only)")
    gate.add_argument("id"); gate.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        if args.command == "create":
            file = args.script or SEED
            if file.stat().st_size > 100000:
                raise ValueError("Script exceeds 100 KB limit.")
            path = create_episode(args.root, args.id, json.loads(file.read_text()))
            print("Created private episode:", path, "(human science/safety review still required)")
        elif args.command == "render":
            print("Backend: macOS say DEVELOPMENT FALLBACK, not Kokoro")
            duration = render(args.root, args.id)
            print(f"Rendered {duration:.2f}s privately. Parent review required; nothing exported.")
        elif args.command == "review":
            if not sys.stdin.isatty():
                raise ValueError("Parent review requires an interactive terminal; no automatic approval flag.")
            path = episode_path(args.root, args.id)
            content_hash(path)
            print((path / "script.json").read_text())
            print((path / "validation.json").read_text())
            print("PRIVATE PARENT PREVIEW — local demo, not identity authentication.")
            subprocess.run(["afplay", str(path / "episode.wav")], check=True)
            answer = input("After checking science, safety, captions and audio, type APPROVE or REJECT: ")
            if answer not in ("APPROVE", "REJECT"):
                raise ValueError("Review cancelled; no approval recorded.")
            note = input("Review note (required): ")
            record_decision(args.root, args.id, "approved" if answer == "APPROVE" else "rejected", note)
            print("Decision recorded. Export remains a separate command.")
        elif args.command == "frames":
            from kidscast import frames
            listing = frames.render_frames(args.root, args.id, args.shots or frames.SHOTS)
            print(f"Rendered {len(listing)} frame files privately. Approval invalidated; run edit next.")
        elif args.command == "edit":
            from kidscast import editor
            video, manifest = editor.assemble_video(args.root, args.id)
            print(f"Assembled {video} ({manifest['ffprobe']['format_duration']} s, "
                  f"{manifest['total_frames']} frames). Parent review required; nothing exported.")
        elif args.command == "gate":
            from kidscast import gate
            return gate.serve(args.root, args.id, args.port)
        elif args.command == "export":
            print("Approved snapshot exported:", export_episode(args.root, args.id))
        else:
            path = approved(args.root, args.id)
            subprocess.run(["afplay", str(path / "episode.wav")], check=True)
        return 0
    except (ValueError, OSError, KeyError, TypeError, ImportError, json.JSONDecodeError,
            subprocess.SubprocessError) as exc:
        print("Blocked:", exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

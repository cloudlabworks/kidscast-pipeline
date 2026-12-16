"""Editor organ: ffmpeg assembly of stills + audio + captions into episode.mp4 (no GPU)."""
import json
from pathlib import Path
import shutil
import subprocess

from kidscast import cli

FPS = 24
SIZE = (1280, 720)
CAPTION_Y = 520            # caption strip is 1280x200, bottom of frame
ZOOM = 0.12                # gentle: at most 12% zoom or a 12%-zoomed pan across the still
GLOW_PERIOD = 2.4          # seconds per glow "breath"
EASE = "(1-cos(PI*on/{d}))/2"


def require_tools():
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise ValueError(f"The Editor organ needs {tool} on PATH.")


def frame_counts(utterances, fps=FPS):
    """Whole frames per shot; boundaries are rounded once, so the total telescopes to round(end*fps)."""
    counts = []
    for u in utterances:
        n = round(u["end"] * fps) - round(u["start"] * fps)
        if n < 1:
            raise ValueError("A line is shorter than one video frame.")
        counts.append(n)
    return counts


def motion(kind, frames):
    """zoompan z/x/y expressions; eased so moves start and stop softly."""
    d = max(frames - 1, 1)
    ease = EASE.format(d=d)
    centre_x, centre_y = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    if kind == "zoom-in":
        return f"1+{ZOOM}*{ease}", centre_x, centre_y
    if kind == "zoom-out":
        return f"{1 + ZOOM}-{ZOOM}*{ease}", centre_x, centre_y
    if kind == "pan-right":
        return f"{1 + ZOOM}", f"(iw-iw/zoom)*{ease}", centre_y
    if kind == "pan-left":
        return f"{1 + ZOOM}", f"(iw-iw/zoom)*(1-{ease})", centre_y
    raise ValueError("Unknown motion: " + str(kind))


def shot_filter(n, shot, frames):
    """Glow pulse (geq alpha on the small glow layer) and bat drift happen on the still, then
    Ken Burns (zoompan) frames it to 1280x720, then the caption strip goes on top."""
    z, x, y = motion(shot["motion"], frames)
    phase = round(0.7 * n, 3)   # neighbouring shots pulse and drift out of step
    alpha = f"alpha(X,Y)*(0.55+0.45*sin(2*PI*(T+{phase})/{GLOW_PERIOD}))"
    return ";".join([
        f"[1:v]format=rgba,geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='{alpha}',scale=1920:1080:flags=bicubic[glow]",
        "[2:v]format=rgba,split[bat1][bat2src]",
        "[bat2src]scale=150:-1[bat2]",
        "[0:v]format=rgba[base]",
        "[base][glow]overlay=0:0:format=auto[lit]",
        f"[lit][bat1]overlay=x='1450+90*sin(0.45*t+{phase})':y='40+22*sin(1.2*t+{phase})':eval=frame[b1]",
        f"[b1][bat2]overlay=x='140+110*sin(0.35*t+{phase}+1.5)':y='120+18*sin(1.0*t+{phase})':eval=frame[b2]",
        f"[b2]zoompan=z='{z}':x='{x}':y='{y}':d=1:s={SIZE[0]}x{SIZE[1]}:fps={FPS}[kb]",
        f"[kb][3:v]overlay=0:{CAPTION_Y}:format=auto,format=yuv420p[v]",
    ])


def run(cmd, timeout):
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise ValueError("ffmpeg failed: " + result.stderr.strip()[-800:])
    return result


def probe(path):
    result = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
                             "-count_frames", str(path)], capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        raise ValueError("ffprobe failed: " + result.stderr.strip()[-400:])
    return json.loads(result.stdout)


def rate(value):
    num, _, den = str(value).partition("/")
    try:
        return float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0


def verify_video(path, audio_seconds, total_frames):
    """ffprobe check: H.264 1280x720 @ 24 fps, AAC audio, mov_text captions, duration within one frame."""
    info = probe(path)
    streams = {s["codec_type"]: s for s in info["streams"]}
    video, audio, subs = streams.get("video"), streams.get("audio"), streams.get("subtitle")
    problems = []
    if not video or video.get("codec_name") != "h264":
        problems.append("video is not H.264")
    elif (video.get("width"), video.get("height")) != SIZE:
        problems.append("video is not 1280x720")
    elif video.get("r_frame_rate") != f"{FPS}/1" or abs(rate(video.get("avg_frame_rate")) - FPS) > 0.01:
        # avg_frame_rate can read 23.99996 after the concat demuxer joins segments; the exact
        # frame count below is the strict check.
        problems.append("video is not 24 fps")
    elif int(video.get("nb_read_frames", -1)) != total_frames:
        problems.append(f"video has {video.get('nb_read_frames')} frames, expected {total_frames}")
    if not audio or audio.get("codec_name") != "aac":
        problems.append("audio is not AAC")
    if not subs or subs.get("codec_name") != "mov_text":
        problems.append("mov_text caption track missing")
    duration = float(info["format"]["duration"])
    if abs(duration - audio_seconds) > 1 / FPS:
        problems.append(f"duration {duration:.3f}s is not within one frame of audio {audio_seconds:.3f}s")
    if problems:
        raise ValueError("Video check failed: " + "; ".join(problems))
    return {"format_duration": info["format"]["duration"], "format_name": info["format"]["format_name"],
            "size_bytes": int(info["format"]["size"]),
            "video": {k: video.get(k) for k in ("codec_name", "profile", "width", "height", "pix_fmt",
                                                 "r_frame_rate", "avg_frame_rate", "duration", "nb_read_frames")},
            "audio": {k: audio.get(k) for k in ("codec_name", "sample_rate", "channels", "duration")},
            "subtitle": {k: subs.get(k) for k in ("codec_name", "duration")}}


def assemble_video(root, episode_id):
    path = cli.episode_path(root, episode_id)
    for name in cli.VIDEO_INPUTS + ("frames.json",):
        cli.check_regular(path / name)
    script = json.loads((path / "script.json").read_text())
    cli.validate_script(script)
    shots = json.loads((path / "shots.json").read_text())["shots"]
    timing = json.loads((path / "timing.json").read_text())
    utterances = timing["utterances"]
    if len(utterances) != len(shots) or len(shots) != len(script["lines"]):
        raise ValueError("Timing, shots and script lines must match one-to-one.")
    frames_dir = path / "frames"
    if frames_dir.is_symlink():
        raise ValueError("Unsafe frames directory.")
    stills = [[frames_dir / f"{kind}-{n:02}.png" for kind in ("shot", "glow", "caption")] for n in range(len(shots))]
    for file in [f for group in stills for f in group] + [frames_dir / "bat.png"]:
        cli.check_regular(file)
    require_tools()
    cli.invalidate_video(root, episode_id)
    cli.write_json(path / "state.json", {"status": "editing", "at": cli.stamp()})
    counts = frame_counts(utterances)
    work = path / "edit-work"
    if work.is_symlink():
        raise ValueError("Unsafe work directory.")
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(mode=0o700)
    commands = []
    try:
        segments = []
        for n, (shot, frames) in enumerate(zip(shots, counts)):
            segment = work / f"seg-{n:02}.mp4"
            shot_png, glow_png, caption_png = stills[n]
            cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error"]
            for image in (shot_png, glow_png, frames_dir / "bat.png", caption_png):
                cmd += ["-loop", "1", "-framerate", str(FPS), "-i", str(image)]
            cmd += ["-filter_complex", shot_filter(n, shot, frames), "-map", "[v]", "-frames:v", str(frames),
                    "-r", str(FPS), "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
                    "-video_track_timescale", "12288", "-an", str(segment)]
            run(cmd, timeout=900)
            commands.append(cmd)
            segments.append(segment)
        listing = work / "segments.txt"
        listing.write_text("".join(f"file '{s.name}'\n" for s in segments))
        output = path / "episode.tmp.mp4"
        cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
               "-i", str(path / "episode.wav"), "-i", str(path / "episode.srt"),
               "-map", "0:v", "-map", "1:a", "-map", "2:s", "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
               "-c:s", "mov_text", "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "handler_name=Captions",
               "-movflags", "+faststart", str(output)]
        run(cmd, timeout=900)
        commands.append(cmd)
        summary = verify_video(output, timing["duration_seconds"], sum(counts))
        output.replace(path / "episode.mp4")
    finally:
        shutil.rmtree(work, ignore_errors=True)
        (path / "episode.tmp.mp4").unlink(missing_ok=True)
    version = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=30).stdout.splitlines()[0]
    inputs = {name: cli.file_sha256(path / name) for name in cli.VIDEO_INPUTS}
    inputs.update({f"frames/{f.name}": cli.file_sha256(f)
                   for f in [x for group in stills for x in group] + [frames_dir / "bat.png"]})
    manifest = {"at": cli.stamp(), "inputs": inputs, "output_sha256": cli.file_sha256(path / "episode.mp4"),
                "fps": FPS, "size": list(SIZE), "frames_per_shot": counts, "total_frames": sum(counts),
                "audio_seconds": timing["duration_seconds"], "ffmpeg_version": version,
                "ffprobe": summary, "captions": ["burned (Pillow caption strips)", "mov_text track", "episode.srt"],
                "ffmpeg_args": [[str(Path(a).name) if str(a).startswith(str(path)) else a for a in c]
                                for c in commands]}
    cli.write_json(path / "edit.json", manifest)
    cli.write_json(path / "state.json", {"status": "awaiting-parent-review", "edited_at": cli.stamp()})
    return path / "episode.mp4", manifest

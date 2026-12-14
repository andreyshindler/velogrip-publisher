"""FFmpeg / ffprobe helpers: probe, audio for whisper, frame grid, cut + frame to 9:16, final encode."""

from __future__ import annotations

import json
import logging
import math
import re
import shutil
import subprocess
import threading
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Sequence

log = logging.getLogger(__name__)

WIDTH, HEIGHT, FPS = 1080, 1920, 30
LABEL_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


class PipelineError(RuntimeError):
    pass


def run(cmd: Sequence[str], *, cwd: Path | None = None, timeout: float | None = None,
        env: dict | None = None, input_text: str | None = None, check: bool = True,
        on_line: Callable[[str], bool | None] | None = None) -> subprocess.CompletedProcess:
    """Run a command; on failure (unless check=False) raise PipelineError with the tail of its output.

    With on_line, stdout and stderr are read line by line while the command runs (for progress);
    a line for which on_line returns True is consumed and left out of the error tail."""
    log.debug("$ %s", " ".join(map(str, cmd)))
    try:
        if on_line is not None:
            proc = _stream(cmd, cwd=cwd, env=env, timeout=timeout, on_line=on_line)
        else:
            proc = subprocess.run(list(map(str, cmd)), cwd=cwd, env=env, timeout=timeout, input=input_text,
                                  stdin=None if input_text is not None else subprocess.DEVNULL,
                                  capture_output=True, text=True, errors="replace")
    except FileNotFoundError as exc:
        raise PipelineError(f"{cmd[0]} is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise PipelineError(f"{Path(str(cmd[0])).name} timed out after {timeout:.0f}s") from exc
    if check and proc.returncode != 0:
        tail = "\n".join((proc.stderr or proc.stdout).strip().splitlines()[-15:])
        raise PipelineError(f"{Path(str(cmd[0])).name} failed (exit {proc.returncode}):\n{tail}")
    return proc


def _stream(cmd: Sequence[str], *, cwd, env, timeout, on_line) -> subprocess.CompletedProcess:
    """Like subprocess.run, but hands every output line (\\r counts as a line end) to on_line as it comes."""
    args = list(map(str, cmd))
    proc = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace")
    timed_out = threading.Event()

    def kill() -> None:
        timed_out.set()
        proc.kill()

    timer = threading.Timer(timeout, kill) if timeout else None
    if timer:
        timer.daemon = True
        timer.start()
    tail: deque[str] = deque(maxlen=200)
    try:
        for line in proc.stdout:
            line = line.rstrip("\n")
            try:
                consumed = on_line(line)
            except Exception:  # a progress display must never break the job
                log.debug("progress callback failed", exc_info=True)
                consumed = False
            if not consumed and line.strip():
                tail.append(line)
        code = proc.wait()
    finally:
        if timer:
            timer.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()
    if timed_out.is_set():
        raise subprocess.TimeoutExpired(args, timeout)
    return subprocess.CompletedProcess(args, code, "\n".join(tail), "")


Fraction = Callable[[float], None]  # progress inside one step, 0..1


def ffmpeg_progress(total: float, report: Fraction | None) -> Callable[[str], bool] | None:
    """on_line for ffmpeg run with `-progress pipe:1`: turns out_time_us into a fraction of `total` seconds."""
    if report is None or total <= 0:
        return None

    def on_line(line: str) -> bool:
        key, _, value = line.partition("=")
        if key in ("out_time_us", "out_time_ms") and value.strip().isdigit():
            report(min(1.0, int(value) / 1e6 / total))
        return bool(_FFMPEG_PROGRESS_KEY.match(line))
    return on_line


_FFMPEG_PROGRESS_KEY = re.compile(r"^[a-z_0-9]+=\S*$")


@dataclass
class MediaInfo:
    duration: float
    width: int          # as displayed (rotation applied)
    height: int
    fps: float
    has_audio: bool
    video_codec: str
    pix_fmt: str
    audio_codec: str | None

    @property
    def orientation(self) -> str:
        if self.height > self.width * 1.1:
            return "portrait"
        if self.width > self.height * 1.1:
            return "landscape"
        return "square"

    def to_dict(self) -> dict:
        return {**asdict(self), "orientation": self.orientation}


def probe(path: Path) -> MediaInfo:
    out = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path]).stdout
    data = json.loads(out)
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise PipelineError("the file has no video stream")
    audio = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)

    width, height = int(video.get("width", 0)), int(video.get("height", 0))
    rotation = 0
    for side in video.get("side_data_list", []) or []:
        if "rotation" in side:
            rotation = int(float(side["rotation"]))
    if "rotate" in video.get("tags", {}):
        rotation = int(video["tags"]["rotate"])
    if abs(rotation) % 180 == 90:
        width, height = height, width

    num, _, den = (video.get("avg_frame_rate") or "0/1").partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 0.0
    duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0)
    if duration <= 0:
        raise PipelineError("could not read the video duration")
    return MediaInfo(duration=duration, width=width, height=height, fps=round(fps, 3),
                     has_audio=audio is not None, video_codec=video.get("codec_name", ""),
                     pix_fmt=video.get("pix_fmt", ""), audio_codec=audio.get("codec_name") if audio else None)


def extract_audio(src: Path, wav: Path) -> None:
    """16 kHz mono PCM, what whisper.cpp expects. When the sound starts a little after the picture (phones
    often do), silence fills the gap, so word times are video times, like the cut's (`first_pts=0`)."""
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", src, "-vn", "-af", "aresample=async=1:first_pts=0",
         "-ac", "1", "-ar", "16000",
         "-c:a", "pcm_s16le", wav])


def timeline_audio(clips: Sequence[tuple[Path, float, bool]], wav: Path) -> None:
    """Several clips' sound back to back as one 16 kHz mono WAV, each exactly as long as its video
    (silence for a clip without sound), so the transcript's times are timeline times."""
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error"]
    parts = []
    for i, (src, duration, has_audio) in enumerate(clips):
        if has_audio:
            cmd += ["-i", src]
            parts.append(f"[{i}:a:0]aresample=16000:async=1:first_pts=0,aformat=channel_layouts=mono,apad,atrim=0:{duration:.3f},"
                         f"asetpts=PTS-STARTPTS[a{i}]")
        else:
            cmd += ["-f", "lavfi", "-t", f"{duration:.3f}", "-i", "anullsrc=channel_layout=mono:sample_rate=16000"]
            parts.append(f"[{i}:a:0]atrim=0:{duration:.3f},asetpts=PTS-STARTPTS[a{i}]")
    parts.append("".join(f"[a{i}]" for i in range(len(clips))) + f"concat=n={len(clips)}:v=0:a=1[out]")
    run(cmd + ["-filter_complex", ";".join(parts), "-map", "[out]", "-ac", "1", "-ar", "16000",
               "-c:a", "pcm_s16le", wav], timeout=20 * 60)


def contact_sheet(src: Path, out: Path, duration: float, max_frames: int = 30, columns: int = 5, *,
                  offset: float = 0.0, tag: str = "") -> float:
    """A grid of frames with their timestamps, so the editor can see the footage. Returns the interval.
    offset is added to the timestamps (a clip's place on a several-clip timeline); tag goes before them."""
    interval = max(1.0, math.ceil(duration / max_frames * 2) / 2)  # 0.5 s steps, at least 1 s
    frames = max(1, min(max_frames, math.floor(duration / interval)))
    rows = math.ceil(frames / columns)
    cell = 360
    stamp = f"%{{pts\\:hms\\:{offset:.3f}}}" if offset else "%{pts\\:hms}"
    label = (f"drawtext=fontfile={LABEL_FONT}:text='{tag}{stamp}':x=8:y=8:fontsize=26:"
             "fontcolor=white:box=1:boxcolor=black@0.65:boxborderw=6")
    vf = (f"fps=1/{interval},scale={cell}:{cell}:force_original_aspect_ratio=decrease,"
          f"pad={cell}:{cell}:(ow-iw)/2:(oh-ih)/2:color=0x202020,{label},"
          f"tile={columns}x{rows}:padding=4:margin=4:color=0x000000")
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", src, "-vf", vf, "-frames:v", "1",
         "-q:v", "4", out])
    return interval


def _frame_filter(framing: str, focus: float, tag: str = "", source: tuple[int, int] | None = None) -> str:
    """Filter chain that turns any input into 1080x1920. framing: 'crop' (fill, cut sides) or 'fit' (blurred bg).
    tag keeps the internal pad labels unique when the chain is used once per segment. source = (width, height)
    of the footage: when the picture has to be enlarged, it is sharpened a little."""
    focus = min(1.0, max(0.0, focus))
    if framing == "fit":
        return (f"split=2[bg{tag}][fg{tag}];"
                f"[bg{tag}]scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,crop={WIDTH}:{HEIGHT},"
                f"boxblur=24:4,eq=brightness=-0.08[bgb{tag}];"
                f"[fg{tag}]scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease:flags=lanczos[fgs{tag}];"
                f"[bgb{tag}][fgs{tag}]overlay=(W-w)/2:(H-h)/2")
    # Cut the 9:16 window out of the original pixels first, then scale it once (lanczos): sharper than
    # scaling the whole frame up and cropping, and much less work for the CPU.
    chain = (f"crop='min(iw,ih*{WIDTH}/{HEIGHT})':'min(ih,iw*{HEIGHT}/{WIDTH})'"
             f":x='(iw-ow)*{focus:.3f}':y='(ih-oh)/2',"
             f"scale={WIDTH}:{HEIGHT}:flags=lanczos")
    if source and _crop_upscale(*source) > 1.15:
        chain += ",unsharp=5:5:0.6:5:5:0.0"
    return chain


def _crop_upscale(width: int, height: int) -> float:
    """How much the 9:16 window cut from a width x height picture is enlarged to reach 1080x1920."""
    if width <= 0 or height <= 0:
        return 1.0
    window_h = min(height, width * HEIGHT / WIDTH)
    return HEIGHT / window_h


@dataclass
class Piece:
    """One shot of the reel: input file number, its own start/end, and how to frame it."""
    input: int
    start: float
    end: float
    framing: str = "crop"
    focus: float = 0.5
    transition: str = "cut"


TRANSITIONS = ("cut", "zoom", "flash", "fade")


def transition_filter(kind: str) -> str:
    """How a shot starts (on the 1080x1920@30 picture); the shot keeps its length."""
    if kind == "zoom":       # punch-in: starts 18 % closer and settles in about 0.35 s
        return (f",zoompan=z='max(1,1.18-0.018*on)':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2'"
                f":d=1:s={WIDTH}x{HEIGHT}:fps={FPS}")
    if kind == "flash":
        return ",fade=t=in:st=0:d=0.2:color=white"
    if kind == "fade":
        return ",fade=t=in:st=0:d=0.3:color=black"
    return ""


def cut_and_frame(src: Path, out: Path, segments: Sequence[tuple[float, float]], *, has_audio: bool,
                  framing: str = "crop", focus: float = 0.5, progress: Fraction | None = None,
                  source: tuple[int, int] | None = None) -> float:
    """Cut the segments out of one source, join them, frame to 1080x1920@30. Returns the output length."""
    return cut_pieces([(src, has_audio, source)], out, [Piece(0, a, b, framing, focus) for a, b in segments],
                      progress=progress)


# The cut is an intermediate: composite() encodes the reel once more, so encode it fast, near-lossless.
# ultrafast at CRF 14 beat veryfast at CRF 17 on both counts (1080p: 9.9 s vs 14.5 s, 54.9 vs 47.6 dB PSNR
# against a lossless cut); the file is ~4x bigger, and draft() deletes it once the reel is made.
CUT_PRESET = "ultrafast"
CUT_CRF = "14"


_HALF_DECODE: dict[tuple[str, int, int], bool] = {}


def half_decode_ok(src: Path) -> bool:
    """True when decoding only the reference frames still gives an even >= 30 fps picture. Phones film
    60 fps HEVC with every other frame a sub-layer non-reference frame that nothing else needs; the reel
    is 30 fps anyway, so skipping those (`-skip_frame noref`) halves the decoding — most of the cut's
    time on 4K phone video. Checked on three 1 s stretches (start, middle, end) of HEVC at >= 50 fps:
    any gap longer than a 30 fps frame (an encoder whose B-frames come in uneven runs) says no.
    The answer is kept per file (path, size, mtime), so re-edits of a job do not check again."""
    try:
        stat = src.stat()
    except OSError:
        return False
    key = (str(src), stat.st_size, stat.st_mtime_ns)
    if key not in _HALF_DECODE:
        _HALF_DECODE[key] = _check_half_decode(src)
    return _HALF_DECODE[key]


def _check_half_decode(src: Path) -> bool:
    try:
        info = probe(src)
    except PipelineError:
        return False
    if info.video_codec != "hevc" or info.fps < 47:
        return False
    for at in (0.0, max(0.0, info.duration / 2 - 0.5), max(0.0, info.duration - 1.5)):
        try:
            out = run(["ffprobe", "-v", "error", "-threads", "0", "-select_streams", "v:0", "-skip_frame", "noref",
                       "-read_intervals", f"{at:.3f}%+1", "-show_entries", "frame=pts_time", "-of", "csv=p=0",
                       src], timeout=120).stdout
        except PipelineError:
            return False
        times = sorted(float(t) for t in re.findall(r"-?\d+(?:\.\d+)?", out))
        if len(times) < 20 or max(b - a for a, b in zip(times, times[1:])) > 1 / FPS + 0.004:
            return False
    return True


def cut_pieces(inputs: Sequence[tuple[Path, bool, tuple[int, int] | None]], out: Path, pieces: Sequence[Piece], *,
               progress: Fraction | None = None) -> float:
    """Cut pieces out of one or more inputs (path, has audio, (width, height)), frame each to
    1080x1920@30, join them in order. A piece from a silent input gets silence. Returns the length.

    Every piece is its own small ffmpeg run that seeks straight to its start, then the pieces are joined
    without re-encoding the picture. (One filter graph over all pieces kept the decoded frames of every
    later piece in memory until its turn — gigabytes for a long reel in a new order, and the VPS killed it.)
    Piece edges are snapped to the 30 fps frame grid of the reel, so picture and sound stay in step."""
    if not pieces:
        raise PipelineError("no segments to cut")
    work = out.with_name(out.stem + "_pieces")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    total = sum(pc.end - pc.start for pc in pieces)
    done, position = 0.0, 0.0
    names = []
    half: dict[int, bool] = {}
    try:
        for i, pc in enumerate(pieces):
            length = pc.end - pc.start
            frames = round((position + length) * FPS) - round(position * FPS)
            position += length
            if frames < 1:
                continue
            seconds = frames / FPS
            src, has_audio, size = inputs[pc.input]
            fade = min(0.03, seconds / 4)
            video = (f"[0:v]{_frame_filter(pc.framing, pc.focus, source=size)},fps={FPS},setsar=1"
                     f"{transition_filter(pc.transition)},format=yuv420p,tpad=stop_mode=clone:stop=-1[v]")
            audio_in = "[0:a:0]" if has_audio else "[1:a]"
            audio = (f"{audio_in}aresample=48000,aformat=sample_fmts=s16:channel_layouts=stereo,apad,"
                     f"atrim=0:{seconds:.6f},asetpts=PTS-STARTPTS,"
                     f"afade=t=in:d={fade:.3f},afade=t=out:st={seconds - fade:.6f}:d={fade:.3f}[a]")
            name = f"p{i:03d}.mov"
            cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error"]
            if progress is not None:
                cmd += ["-progress", "pipe:1", "-nostats"]
            if pc.input not in half:
                half[pc.input] = half_decode_ok(Path(src))
            if half[pc.input]:
                cmd += ["-skip_frame", "noref"]
            cmd += ["-ss", f"{pc.start:.3f}", "-i", src]
            if not has_audio:
                cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
            cmd += ["-filter_complex", f"{video};{audio}", "-map", "[v]", "-map", "[a]",
                    "-frames:v", str(frames), "-t", f"{seconds:.6f}",
                    "-c:v", "libx264", "-preset", CUT_PRESET, "-crf", CUT_CRF, "-pix_fmt", "yuv420p",
                    "-video_track_timescale", "15360", "-c:a", "pcm_s16le", work / name]
            report = None if progress is None else (lambda f, d=done, s=seconds: progress(min(1.0, (d + f * s) / total)))
            run(cmd, on_line=ffmpeg_progress(seconds, report), timeout=30 * 60)
            done += seconds
            names.append(name)
        if not names:
            raise PipelineError("all segments are shorter than a frame")
        (work / "list.txt").write_text("".join(f"file '{n}'\n" for n in names), encoding="utf-8")
        run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", work / "list.txt",
             "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", out],
            timeout=30 * 60)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return probe(out).duration


def composite(edit: Path, frames: Path, out: Path, *, duration: float, footage_volume: float,
              music: Path | None = None, progress: Fraction | None = None) -> MediaInfo:
    """The reel: the graphics (transparent PNG frames) over the cut footage, the footage's sound at its
    volume plus the music bed (already levelled and ducked), encoded once for Instagram (H.264 yuv420p,
    AAC 48 kHz stereo, moov first)."""
    first = sorted(frames.glob("*.png"))[0].name
    pattern = re.sub(r"\d+(?=\.png$)", lambda m: f"%0{len(m.group(0))}d", first)
    start = int(re.search(r"(\d+)\.png$", first).group(1))
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", edit,
           "-framerate", "30", "-start_number", str(start), "-i", frames / pattern]
    graph = ["[0:v][1:v]overlay=0:0:format=auto:eof_action=pass,format=yuv420p[v]"]
    sounds = []
    info = probe(edit)
    if info.has_audio and footage_volume > 0.01:
        graph.append(f"[0:a]aresample=48000,volume={footage_volume:.3f}[fa]")
        sounds.append("[fa]")
    if music is not None:
        cmd += ["-i", music]
        graph.append(f"[{2}:a]aresample=48000[ma]")
        sounds.append("[ma]")
    if not sounds:                                   # Instagram plays a silent track more reliably than none
        cmd += ["-f", "lavfi", "-t", f"{duration:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
        sounds.append(f"[{3 if music is not None else 2}:a]")
    graph.append("".join(sounds) + (f"amix=inputs={len(sounds)}:normalize=0:duration=first" if len(sounds) > 1
                                    else "anull") + f",atrim=0:{duration:.3f}[a]")
    cmd += ["-filter_complex", ";".join(graph), "-map", "[v]", "-map", "[a]", "-t", f"{duration:.3f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-profile:v", "high", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-movflags", "+faststart"]
    if progress is not None:
        cmd += ["-progress", "pipe:1", "-nostats"]
    run(cmd + [out], on_line=ffmpeg_progress(duration, progress), timeout=60 * 60)
    return probe(out)


def finalize(rendered: Path, out: Path) -> MediaInfo:
    """Instagram-friendly container: H.264 yuv420p, AAC 48 kHz stereo, moov atom first."""
    info = probe(rendered)
    video = (["-c:v", "copy"] if info.video_codec == "h264" and info.pix_fmt == "yuv420p"
             else ["-c:v", "libx264", "-preset", "medium", "-crf", "19", "-pix_fmt", "yuv420p",
                   "-profile:v", "high"])
    audio = ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"] if info.has_audio else ["-an"]
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", rendered, "-map", "0:v:0", "-map", "0:a:0?",
         *video, *audio, "-movflags", "+faststart", out])
    return probe(out)

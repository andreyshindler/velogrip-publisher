"""FFmpeg / ffprobe helpers: probe, audio for whisper, frame grid, cut + frame to 9:16, final encode."""

from __future__ import annotations

import json
import logging
import math
import re
import shutil
import statistics
import subprocess
import threading
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Sequence

from . import stop

log = logging.getLogger(__name__)

WIDTH, HEIGHT, FPS = 1080, 1920, 30
LABEL_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


class PipelineError(RuntimeError):
    pass


class MemoryShort(PipelineError):
    """The server has no memory for a step, or the system killed the step for using too much."""


def run(cmd: Sequence[str], *, cwd: Path | None = None, timeout: float | None = None,
        env: dict | None = None, input_text: str | None = None, check: bool = True,
        on_line: Callable[[str], bool | None] | None = None) -> subprocess.CompletedProcess:
    """Run a command; on failure (unless check=False) raise PipelineError with the tail of its output.

    With on_line, stdout and stderr are read line by line while the command runs (for progress);
    a line for which on_line returns True is consumed and left out of the error tail."""
    log.debug("$ %s", " ".join(map(str, cmd)))
    stop.check()
    try:
        if on_line is not None:
            proc = _stream(cmd, cwd=cwd, env=env, timeout=timeout, on_line=on_line)
        else:
            proc = _capture(cmd, cwd=cwd, env=env, timeout=timeout, input_text=input_text)
    except FileNotFoundError as exc:
        raise PipelineError(f"{cmd[0]} is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise PipelineError(f"{Path(str(cmd[0])).name} timed out after {timeout:.0f}s") from exc
    stop.check()                          # killed because the owner stopped the job
    if proc.returncode in (-9, 137):      # we kill only on a timeout (above): this was the system, out of memory
        raise MemoryShort(f"{Path(str(cmd[0])).name} was killed: out of memory")
    if check and proc.returncode != 0:
        tail = "\n".join((proc.stderr or proc.stdout).strip().splitlines()[-15:])
        raise PipelineError(f"{Path(str(cmd[0])).name} failed (exit {proc.returncode}):\n{tail}")
    return proc


def _capture(cmd: Sequence[str], *, cwd, env, timeout, input_text) -> subprocess.CompletedProcess:
    """subprocess.run with the output kept, but it can be stopped in the middle (stop.py)."""
    args = list(map(str, cmd))
    with subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL if input_text is None else subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace") as proc:
        try:
            with stop.watching(proc):
                out, err = proc.communicate(input_text, timeout=timeout)
        except BaseException:             # too long
            proc.kill()
            raise
    return subprocess.CompletedProcess(args, proc.returncode, out, err)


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
        with stop.watching(proc):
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
    audio_stream: int = 0          # which of the file's audio tracks to use (0:a:<n>)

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
    # An iPhone original can carry a spatial-audio track (Apple's APAC) beside the stereo one, even before it;
    # ffmpeg cannot decode it, so take the first track it can.
    tracks = [s for s in data.get("streams", []) if s.get("codec_type") == "audio"]
    audio_stream, audio = next(((n, s) for n, s in enumerate(tracks)
                                if s.get("codec_name") not in (None, "", "none", "unknown")), (0, None))
    if tracks and audio is None:
        log.warning("%s: no audio track that can be decoded (%s)", path,
                    ", ".join(str(s.get("codec_tag_string")) for s in tracks))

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
                     pix_fmt=video.get("pix_fmt", ""), audio_codec=audio.get("codec_name") if audio else None,
                     audio_stream=audio_stream)


def audio_stream(path: Path) -> int:
    """The audio track to read from a source file (see probe)."""
    try:
        return probe(path).audio_stream
    except PipelineError:
        return 0


def extract_audio(src: Path, wav: Path) -> None:
    """16 kHz mono PCM, what whisper.cpp expects. When the sound starts a little after the picture (phones
    often do), silence fills the gap, so word times are video times, like the cut's (`first_pts=0`)."""
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", src, "-vn", "-map", f"0:a:{audio_stream(src)}",
         "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", "16000",
         "-c:a", "pcm_s16le", wav])


def timeline_audio(clips: Sequence[tuple[Path, float, bool]], wav: Path) -> None:
    """Several clips' sound back to back as one 16 kHz mono WAV, each exactly as long as its video
    (silence for a clip without sound), so the transcript's times are timeline times."""
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error"]
    parts = []
    for i, (src, duration, has_audio) in enumerate(clips):
        if has_audio:
            cmd += ["-i", src]
            parts.append(f"[{i}:a:{audio_stream(src)}]aresample=16000:async=1:first_pts=0,aformat=channel_layouts=mono,apad,atrim=0:{duration:.3f},"
                         f"asetpts=PTS-STARTPTS[a{i}]")
        else:
            cmd += ["-f", "lavfi", "-t", f"{duration:.3f}", "-i", "anullsrc=channel_layout=mono:sample_rate=16000"]
            parts.append(f"[{i}:a:0]atrim=0:{duration:.3f},asetpts=PTS-STARTPTS[a{i}]")
    parts.append("".join(f"[a{i}]" for i in range(len(clips))) + f"concat=n={len(clips)}:v=0:a=1[out]")
    run(cmd + ["-filter_complex", ";".join(parts), "-map", "[out]", "-ac", "1", "-ar", "16000",
               "-c:a", "pcm_s16le", wav], timeout=20 * 60)


def sampled(interval: float) -> str:
    """A filter that gives the picture of every `interval` seconds, from 0. Rounded up: fps alone shows at each
    time the picture of half an interval later, so the editor's times were that much too early."""
    return f"fps=1/{interval:.6f}:start_time=0:round=up"


def contact_sheet(src: Path, out: Path, duration: float, max_frames: int = 30, columns: int = 5, *,
                  offset: float = 0.0, tag: str = "", shake: Path | None = None) -> float:
    """A grid of frames with their timestamps, so the editor can see the footage. Returns the interval.
    offset is added to the timestamps (a clip's place on a several-clip timeline); tag goes before them.
    shake: also write how the camera moves there (read by shake_levels), in the same pass over the video."""
    interval = max(1.0, math.ceil(duration / max_frames * 2) / 2)  # 0.5 s steps, at least 1 s
    frames = max(1, min(max_frames, math.floor(duration / interval)))
    rows = math.ceil(frames / columns)
    cell = 360
    stamp = f"%{{pts\\:hms\\:{offset:.3f}}}" if offset else "%{pts\\:hms}"
    label = (f"drawtext=fontfile={LABEL_FONT}:text='{tag}{stamp}':x=8:y=8:fontsize=26:"
             "fontcolor=white:box=1:boxcolor=black@0.65:boxborderw=6")
    vf = (f"{sampled(interval)},scale={cell}:{cell}:force_original_aspect_ratio=decrease,"
          f"pad={cell}:{cell}:(ow-iw)/2:(oh-ih)/2:color=0x202020,{label},"
          f"tile={columns}x{rows}:padding=4:margin=4:color=0x000000")
    if shake is not None:
        graph = (f"[0:v]split[a][b];[a]{vf}[sheet];[b]fps={SHAKE_FPS},scale={SHAKE_WIDTH}:-2,format=yuv420p,"
                 f"vidstabdetect=shakiness=5:accuracy=9:result={shake.name}[seen]")
        try:
            run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", Path(src).resolve(), "-filter_complex", graph,
                 "-map", "[sheet]", "-frames:v", "1", "-q:v", "4", Path(out).resolve(),
                 "-map", "[seen]", "-f", "null", "-"], cwd=shake.parent)
            return interval
        except MemoryShort:
            raise
        except PipelineError as exc:                     # the editor can do without it
            log.warning("camera shake not measured: %s", exc)
            shake.unlink(missing_ok=True)
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", src, "-vf", vf, "-frames:v", "1",
         "-q:v", "4", out])
    return interval


def strip(src: Path, out: Path, start: float, seconds: float, fps: int, columns: int) -> None:
    """Every moment of a short piece of footage: numbered frames, `fps` a second, frame n at start + n / fps."""
    count = max(1, int(seconds * fps) + 1)
    vf = (f"{sampled(1 / fps)},scale=300:300:force_original_aspect_ratio=decrease,"
          f"drawtext=fontfile={LABEL_FONT}:text='%{{n}}':x=5:y=5:fontsize=30:fontcolor=yellow:box=1:"
          f"boxcolor=black@0.7:boxborderw=5,tile={columns}x{math.ceil(count / columns)}:padding=4:color=0x000000")
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", f"{max(0.0, start):.3f}", "-t", f"{seconds + 1 / fps:.3f}",
         "-i", src, "-an", "-vf", vf, "-frames:v", "1", "-q:v", "4", out])


SHAKE_FPS, SHAKE_WIDTH = 15, 270       # enough to measure shake, and cheap


def shake_levels(moves: Path) -> list[float]:
    """Camera shake in every second of the video: how far the picture strays from its own smooth path
    (a moving average over a second), in percent of its width. Held still about 0.2, by hand 0.5–2."""
    path = [(0.0, 0.0)]
    for line in moves.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("Frame"):
            found = re.findall(r"\(LM (-?\d+) (-?\d+) ", line)
            dx, dy = (statistics.median(int(m[k]) for m in found) for k in (0, 1)) if found else (0, 0)
            path.append((path[-1][0] + dx, path[-1][1] + dy))
    half, seconds = SHAKE_FPS // 2, []
    for i in range(half, len(path) - half):
        around = path[i - half:i + half + 1]
        stray = sum((path[i][k] - sum(p[k] for p in around) / len(around)) ** 2 for k in (0, 1))
        while len(seconds) <= i // SHAKE_FPS:
            seconds.append([])
        seconds[i // SHAKE_FPS].append(stray)
    return [round(math.sqrt(sum(s) / len(s)) / SHAKE_WIDTH * 100, 2) for s in seconds]


def _frame_filter(framing: str, focus: float, tag: str = "", source: tuple[int, int] | None = None,
                  size: tuple[int, int] = (WIDTH, HEIGHT)) -> str:
    """Filter chain that turns any input into 1080x1920. framing: 'crop' (fill, cut sides) or 'fit' (blurred bg).
    tag keeps the internal pad labels unique when the chain is used once per segment. source = (width, height)
    of the footage: when the picture has to be enlarged, it is sharpened a little. size: for 'crop', the
    picture to make (larger when it is stabilized and trimmed afterwards)."""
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
             f"scale={size[0]}:{size[1]}:flags=lanczos")
    if source and _crop_upscale(*source) > 1.15:
        chain += ",unsharp=5:5:0.6:5:5:0.0"
    return chain


def reel_point(x: float, y: float, framing: str, focus: float,
               source: tuple[int, int] | None) -> tuple[float, float] | None:
    """A point of the source picture (fractions) → where it lands in the 9:16 reel; None if cropped away."""
    width, height = source or (WIDTH, HEIGHT)
    if width <= 0 or height <= 0:
        return None
    if framing == "fit":
        scale = min(WIDTH / width, HEIGHT / height)
        return ((WIDTH - width * scale) / 2 + x * width * scale) / WIDTH, \
               ((HEIGHT - height * scale) / 2 + y * height * scale) / HEIGHT
    window_w, window_h = min(width, height * WIDTH / HEIGHT), min(height, width * HEIGHT / WIDTH)
    rx = (x * width - (width - window_w) * focus) / window_w
    ry = (y * height - (height - window_h) / 2) / window_h
    return (rx, ry) if 0 <= rx <= 1 and 0 <= ry <= 1 else None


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
    speed: float = 1.0       # 0.5 = slow motion
    freeze: float = 0.0      # seconds the last frame is held (silent)
    mute: bool = False
    stabilize: bool = False
    picture: tuple[int, float, str, float] | None = None   # B-roll: (input, start, framing, focus)

    @property
    def length(self) -> float:
        return (self.end - self.start) / self.speed + self.freeze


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


STEADY_MARGIN = 1.12     # the picture is made this much larger, moved against the shake, and trimmed to size
STEADY_ANGLE = 0.012     # radians it may turn
STEADY_COST = 4          # time a stabilized second takes, in plain ones (for the progress bar)


def _steady_filters(framing: str, focus: float, source: tuple[int, int] | None, moves: str) -> tuple[str, str]:
    """(the chain vidstabdetect looks at, the whole chain that frames and steadies) for a shot, both on the
    reel's frame rate. The picture never moves further than its margin, so no empty edges show. Measured on
    1080p: a hand's shake (1 % of the width) goes down by 3/4, a strong one (3 %) by 2/3; 4K loses no detail."""
    width, height = WIDTH, HEIGHT
    if framing == "fit":                                  # steady the picture, not its blurred background
        scale = min(WIDTH / source[0], HEIGHT / source[1])
        width, height = (2 * round(side * scale / 2) for side in source)
    large = tuple(2 * round(side * STEADY_MARGIN / 2) for side in (width, height))
    frame = (f"scale={large[0]}:{large[1]}:flags=lanczos" if framing == "fit"
             else _frame_filter("crop", focus, source=source, size=large))
    # the format is fixed: next to a white flash ffmpeg would choose RGB here, and vid.stab crashes on it
    first = f"{frame},fps={FPS},setsar=1,format=yuv420p"
    shift = int((min(large[0] - width, large[1] - height) / 2) * 0.8)
    steady = (f"{first},vidstabtransform=input={moves}:smoothing=15:optzoom=0:maxshift={shift}"
              f":maxangle={STEADY_ANGLE},crop={width}:{height},format=yuv420p")
    if framing == "fit":
        steady += "," + _frame_filter("fit", focus, source=source)
    return first, steady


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
               progress: Fraction | None = None, preview: bool = False) -> float:
    """Cut pieces out of one or more inputs (path, has audio, (width, height)), frame each to
    1080x1920@30, join them in order. A piece from a silent input gets silence. Returns the length.

    Every piece is its own small ffmpeg run that seeks straight to its start, then the pieces are joined
    without re-encoding the picture. (One filter graph over all pieces kept the decoded frames of every
    later piece in memory until its turn — gigabytes for a long reel in a new order, and the VPS killed it.)
    Piece edges are snapped to the 30 fps frame grid of the reel, so picture and sound stay in step.

    preview: a small 360x640 file with a keyframe every half second, for the edit screen to jump around in;
    it runs at low priority, because nobody waits for it."""
    encode = ["-preset", CUT_PRESET, "-crf", CUT_CRF]
    if preview:
        encode = ["-preset", "veryfast", "-crf", "28", "-g", "15"]
    if not pieces:
        raise PipelineError("no segments to cut")
    work = out.with_name(out.stem + "_pieces")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    def cost(pc: Piece) -> float:
        return pc.length * (STEADY_COST if pc.stabilize and not preview else 1)

    total = sum(cost(pc) for pc in pieces)
    done, position = 0.0, 0.0
    names = []
    half: dict[int, bool] = {}

    def seek(index: int, start: float, slow: bool) -> list:
        """Input arguments that open a source at `start`."""
        src = Path(inputs[index][0]).resolve()
        if index not in half:
            half[index] = half_decode_ok(src)
        # slow motion needs every frame: half of a 60 fps clip would stutter at half speed
        skip = ["-skip_frame", "noref"] if half[index] and not slow else []
        return [*skip, "-ss", f"{start:.3f}", "-i", src]

    def continues(a: Piece, b: Piece) -> bool:
        """b's sound carries straight on from a's (a shot split for B-roll): no fade between them."""
        return (a.input == b.input and abs(a.end - b.start) < 0.005 and not (a.mute or b.mute)
                and not a.freeze and a.speed == b.speed == 1.0)

    try:
        for i, pc in enumerate(pieces):
            frames = round((position + pc.length) * FPS) - round(position * FPS)
            position += pc.length
            if frames < 1:
                continue
            seconds = frames / FPS
            _, has_audio, size = inputs[pc.input]
            fade = min(0.03, seconds / 4)
            slow = pc.speed != 1.0
            cmd = [*(["nice", "-n", "15"] if preview else []), "ffmpeg", "-nostdin", "-y", "-v", "error"]
            if progress is not None:
                cmd += ["-progress", "pipe:1", "-nostats"]
            cmd += seek(pc.input, pc.start, slow)
            extra = 1
            if not has_audio:
                cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
                extra = 2
            framing, focus, pin, psize = pc.framing, pc.focus, "[0:v]", size
            if pc.picture is not None:
                index, start, framing, focus = pc.picture
                cmd += seek(index, start, slow)
                pin, psize = f"[{extra}:v]", inputs[index][2]
            sound = (pc.end - pc.start) / pc.speed          # before the frozen tail
            timing = ""
            if slow or pc.freeze:       # stop the footage here, so that what follows is the held frame
                timing = f"trim=duration={pc.end - pc.start:.6f},setpts=(PTS-STARTPTS)/{pc.speed:g},"
            plain = _frame_filter(framing, focus, source=psize)
            ways = [plain]                                  # how to frame the picture; the last one never fails
            if pc.stabilize and not preview and psize:
                moves = f"m{i:03d}.trf"
                look, steady = _steady_filters(framing, focus, psize, moves)
                shown = (pc.input, pc.start) if pc.picture is None else pc.picture[:2]
                watch = None if progress is None else (
                    lambda f, d=done, c=cost(pc): progress(min(1.0, (d + f * c / 2) / total)))
                try:
                    run(["ffmpeg", "-nostdin", "-y", "-v", "error",
                         *(["-progress", "pipe:1", "-nostats"] if watch else []), *seek(*shown, slow), "-an", "-vf",
                         f"{timing}{look},vidstabdetect=shakiness=5:accuracy=9:stepsize=12:result={moves}",
                         "-frames:v", str(frames), "-f", "null", "-"],
                        cwd=work, on_line=ffmpeg_progress(seconds, watch), timeout=30 * 60)
                    ways = [steady, plain]
                except MemoryShort:
                    raise
                except PipelineError as exc:
                    log.warning("shot %d is not stabilized: %s", i + 1, exc)
            audio_in = f"[0:a:{audio_stream(inputs[pc.input][0])}]" if has_audio else "[1:a]"
            effects = "".join([",volume=0" if pc.mute else "", f",atrim=0:{sound:.6f}" if slow or pc.freeze else ""])
            fades = ([] if i and continues(pieces[i - 1], pc) else [f"afade=t=in:d={fade:.3f}"])
            if not (i + 1 < len(pieces) and continues(pc, pieces[i + 1])):
                fades.append(f"afade=t=out:st={seconds - fade:.6f}:d={fade:.3f}")
            audio = (f"{audio_in}aresample=48000,aformat=sample_fmts=s16:channel_layouts=stereo{effects},apad,"
                     f"atrim=0:{seconds:.6f},asetpts=PTS-STARTPTS{''.join(',' + f for f in fades)}[a]")
            name = f"p{i:03d}.mov"
            share = 0.5 if len(ways) > 1 else 0.0           # looking for the shake was the first half
            report = None if progress is None else (
                lambda f, d=done, c=cost(pc), s=share: progress(min(1.0, (d + (s + f * (1 - s)) * c) / total)))
            for framed in ways:
                video = (f"{pin}{timing}{framed}"
                         f"{',scale=360:640' if preview else ''},fps={FPS},setsar=1"
                         f"{transition_filter(pc.transition)},format=yuv420p,tpad=stop_mode=clone:stop=-1[v]")
                try:
                    run([*cmd, "-filter_complex", f"{video};{audio}", "-map", "[v]", "-map", "[a]",
                         "-frames:v", str(frames), "-t", f"{seconds:.6f}",
                         "-c:v", "libx264", *encode, "-pix_fmt", "yuv420p",
                         "-video_track_timescale", "15360", "-c:a", "pcm_s16le", name],
                        cwd=work, on_line=ffmpeg_progress(seconds, report), timeout=30 * 60)
                    break
                except MemoryShort:
                    raise
                except PipelineError as exc:
                    if framed is plain:
                        raise
                    log.warning("shot %d is not stabilized: %s", i + 1, exc)
            done += cost(pc)
            names.append(name)
        if not names:
            raise PipelineError("all segments are shorter than a frame")
        (work / "list.txt").write_text("".join(f"file '{n}'\n" for n in names), encoding="utf-8")
        run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", work / "list.txt",
             "-c:v", "copy", "-c:a", "aac", "-b:a", "96k" if preview else "192k", "-ar", "48000", "-movflags", "+faststart",
             out], timeout=30 * 60)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return probe(out).duration


# Speech as it should sound on Instagram: rumble and wind cut, steady noise reduced, then one fixed gain to
# the target loudness (a fixed gain, not a compressor: it cannot pump the wind up in the pauses).
VOICE_FILTER = "highpass=f=100,highpass=f=100,afftdn=nr=15:nf=-30:tn=1"
VOICE_LUFS = -14.0


def clean_voice(video: Path, *, speech: bool) -> None:
    """Clean the footage sound in place (the picture is copied). Without speech only the noise filter."""
    chain = VOICE_FILTER
    if speech:
        report = run(["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-i", video, "-vn",
                      "-af", f"{VOICE_FILTER},ebur128=framelog=quiet", "-f", "null", "-"]).stderr
        found = re.findall(r"I:\s+(-?\d+(?:\.\d+)?) LUFS", report)
        if found and float(found[-1]) > -69:                 # -70 is ebur128's "nothing there"
            gain = min(18.0, max(-6.0, VOICE_LUFS - float(found[-1])))
            chain += f",volume={gain:.1f}dB,alimiter=limit=0.89:level=false"
    out = video.with_name(video.stem + "_voice.mp4")
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", video, "-map", "0:v", "-map", "0:a", "-c:v", "copy",
         "-af", chain, "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", out])
    out.replace(video)


def frame(src: Path, out: Path, at: float, *, framing: str = "crop", focus: float = 0.5,
          source: tuple[int, int] | None = None, label: str = "", arrow: tuple[float, float] | None = None) -> None:
    """One small 9:16 picture of a moment as the reel will frame it (storyboard, cover choice)."""
    vf = f"{_frame_filter(framing, focus, source=source)},scale=360:640"
    if arrow is not None:                    # a marker where the arrow will point
        x, y = arrow[0] * 360, arrow[1] * 640
        vf += (f",drawtext=fontfile={LABEL_FONT}:text='▼':x={x:.0f}-tw/2:y={y:.0f}-th:fontsize=64:"
               "fontcolor=0xFFD400:borderw=4:bordercolor=black")
    if label:
        vf += (f",drawtext=fontfile={LABEL_FONT}:text='{label}':x=10:y=10:fontsize=54:fontcolor=white:"
               "box=1:boxcolor=black@0.7:boxborderw=12")
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", f"{max(0.0, at):.3f}", "-i", src, "-vf", vf,
         "-frames:v", "1", "-q:v", "4", out])


def grid(frames: Sequence[Path], out: Path, columns: int = 4) -> None:
    """Several equal pictures as one, left to right, top to bottom."""
    columns = min(columns, len(frames))
    rows = math.ceil(len(frames) / columns)
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error"]
    for f in frames:
        cmd += ["-i", f]
    # pictures from different clips differ in pixel shape and format: concat needs them alike
    graph = "".join(f"[{i}:v]setsar=1,format=yuv420p[f{i}];" for i in range(len(frames)))
    graph += "".join(f"[f{i}]" for i in range(len(frames)))
    graph += f"concat=n={len(frames)}:v=1:a=0,tile={columns}x{rows}:padding=8:margin=8:color=black[v]"
    run(cmd + ["-filter_complex", graph, "-map", "[v]", "-frames:v", "1", "-q:v", "4", out])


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


def with_footage_sound(video: Path, edit: Path, out: Path, *, duration: float, volume: float) -> None:
    """The finished picture with only the footage's own sound (silence when it has none): for a song that
    Instagram adds by itself."""
    heard = volume > 0.01 and probe(edit).has_audio
    sound = ["-i", edit] if heard else ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", video, *sound, "-map", "0:v:0", "-map", "1:a:0",
         "-c:v", "copy", "-af", f"aresample=48000,volume={volume if heard else 1:.3f},apad", "-t", f"{duration:.3f}",
         "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-movflags", "+faststart", out], timeout=10 * 60)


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

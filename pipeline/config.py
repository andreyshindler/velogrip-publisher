"""Settings from environment variables (with defaults that match the Docker image)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _env(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


WHISPER_PROMPT = "או או, איי איי איי, וואו, יאללה, אחי, סעמק, אוף, וואלה."


def _whisper_prompt() -> str:
    value = _env("WHISPER_PROMPT", WHISPER_PROMPT)
    return "" if value.lower() in ("0", "off", "none") else value


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    jobs_dir: Path
    models_dir: Path
    vendor_dir: Path
    assets_dir: Path
    music_dir: Path       # library/ (named tracks) and next/ (the owner's track for the next reel)
    whisper_bin: str
    whisper_model: str
    whisper_threads: int
    whisper_vad: bool
    whisper_prompt: str   # vocabulary hint for Hebrew clips ("" = none)
    language: str
    alt_language: str     # other languages the clips may be spoken in, "ru,en" ("" = only `language`)
    detect_model_path: Path   # small whisper model that tells which language each sentence is in
    editor: str  # "claude" or "auto" (no LLM, heuristic plan)
    claude_bin: str
    claude_model: str
    claude_timeout: int
    hyperframes_bin: str
    render_workers: str
    render_quality: str
    render_mode: str      # "overlay": Chrome paints only the graphics, ffmpeg puts them on the footage; "full"
    max_seconds: float
    voice_clean: bool = True   # wind noise reduced and speech brought to a steady loudness
    brand: dict = field(default_factory=dict)

    @property
    def whisper_model_path(self) -> Path:
        name = self.whisper_model
        return Path(name) if "/" in name else self.models_dir / f"ggml-{name}.bin"

    @property
    def vad_model_path(self) -> Path:
        return self.models_dir / "ggml-silero-v5.1.2.bin"


def load() -> Settings:
    assets = Path(_env("ASSETS_DIR", str(ROOT / "assets")))
    brand_file = assets / "brand.json"
    brand = json.loads(brand_file.read_text(encoding="utf-8")) if brand_file.exists() else {}
    return Settings(
        jobs_dir=Path(_env("JOBS_DIR", str(ROOT / "jobs"))),
        models_dir=Path(_env("MODELS_DIR", str(ROOT / "models"))),
        vendor_dir=Path(_env("VELOGRIP_VENDOR_DIR", str(ROOT / "vendor"))),
        assets_dir=assets,
        music_dir=Path(_env("MUSIC_DIR", str(ROOT / "music"))),
        whisper_bin=_env("WHISPER_BIN", "whisper-cli"),
        whisper_model=_env("WHISPER_MODEL", "large-v3-turbo-q5_0"),
        whisper_threads=int(_env("WHISPER_THREADS", str(os.cpu_count() or 2))),
        # VAD is faster, but whisper.cpp misplaces the first word after a pause by seconds; off by default
        whisper_vad=_env("WHISPER_VAD", "0").strip().lower() in ("1", "true", "yes"),
        # Without this hint whisper drops the rider's exclamations ("איי איי איי") and hears "סעמק" as "שמר"
        whisper_prompt=_whisper_prompt(),
        language=_env("REEL_LANGUAGE", "he"),
        alt_language=_env("REEL_ALT_LANGUAGE", "ru,en").lower().replace("off", ""),
        detect_model_path=Path(_env("DETECT_MODEL", "/opt/velogrip/models/ggml-base.bin")),
        editor=_env("REEL_EDITOR", "claude"),
        claude_bin=_env("CLAUDE_BIN", "claude"),
        claude_model=_env("CLAUDE_MODEL", ""),
        claude_timeout=int(_env("CLAUDE_TIMEOUT", "420")),
        hyperframes_bin=_env("HYPERFRAMES_BIN", "hyperframes"),
        render_workers=_env("RENDER_WORKERS", "auto"),
        render_quality=_env("RENDER_QUALITY", "looks"),
        render_mode=_env("RENDER_MODE", "overlay").strip().lower(),
        max_seconds=_env_float("REEL_MAX_SECONDS", 90.0),
        voice_clean=_env("VOICE_CLEAN", "1").strip().lower() not in ("0", "false", "no", "off"),
        brand=brand,
    )

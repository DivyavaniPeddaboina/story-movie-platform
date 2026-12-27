"""AI-2 scene narration. Importing this module never starts synthesis."""

import asyncio
import logging
import os
import random
import re
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Iterator, Literal, Protocol
from uuid import uuid4

import aiohttp
import edge_tts
from edge_tts import exceptions as edge_errors
from mutagen import MutagenError
from mutagen.mp3 import MP3
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, computed_field, model_validator

from screenplay_generator import Scene, Screenplay

logger = logging.getLogger(__name__)


class VoiceConfig(BaseModel):
    """Explicit keywords override individual environment settings."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True,
                              hide_input_in_errors=True)
    provider: Literal["edge_tts"] = "edge_tts"
    voice: str = Field(default="en-IN-PrabhatNeural", min_length=1)
    rate: str = Field(default="-10%", pattern=r"^[+-][0-9]+%$")
    pitch: str = Field(default="+0Hz", pattern=r"^[+-][0-9]+Hz$")
    volume: str = Field(default="+0%", pattern=r"^[+-][0-9]+%$")
    audio_format: Literal["mp3"] = "mp3"
    max_attempts: int = Field(default=3, ge=1, le=5)
    timeout_seconds: FiniteFloat = Field(default=60, gt=0, le=120)
    max_concurrency: int = Field(default=2, ge=1, le=3)
    retry_base_delay: FiniteFloat = Field(default=1, gt=0, le=30)
    retry_max_delay: FiniteFloat = Field(default=15, gt=0, le=30)
    media_root: Path = Path("generated_media")

    @model_validator(mode="before")
    @classmethod
    def load_settings(cls, values: dict) -> dict:
        settings = dict(values)
        for name in cls.model_fields:
            key = "MEDIA_ROOT" if name == "media_root" else "TTS_" + name.upper()
            if name not in settings and key in os.environ:
                settings[name] = os.environ[key]
        if not str(settings.get("media_root", ".")).strip():
            raise ValueError("Empty media root")
        return settings

    @model_validator(mode="after")
    def check_delays(self) -> "VoiceConfig":
        if self.retry_base_delay > self.retry_max_delay:
            raise ValueError("Retry base exceeds maximum")
        return self


class SceneAudio(BaseModel):
    scene_order: int = Field(strict=True, ge=1, le=3)
    audio_path: str
    duration_seconds: FiniteFloat = Field(gt=0)


class VoiceGenerationResult(BaseModel):
    story_id: str
    provider: str
    voice: str
    scenes: list[SceneAudio]

    @model_validator(mode="after")
    def check_scenes(self) -> "VoiceGenerationResult":
        if [s.scene_order for s in self.scenes] != [1, 2, 3]:
            raise ValueError("Expected scenes 1, 2, 3")
        return self

    @computed_field
    @property
    def total_duration_seconds(self) -> float:
        return sum(s.duration_seconds for s in self.scenes)


class Failure(StrEnum):
    INVALID_INPUT = "invalid_input"
    COLLISION = "collision"
    STORAGE = "storage"
    INVALID_AUDIO = "invalid_audio"
    TIMEOUT = "timeout"
    TRANSIENT = "transient"
    PROVIDER = "provider"
    INTERNAL = "internal"


class VoiceGenerationError(RuntimeError):
    """Only safe categories cross the application boundary."""

    def __init__(self, category: Failure):
        self.category = category
        super().__init__(f"Voice generation failed ({category.value})")


class TTSProvider(Protocol):
    async def synthesize(self, text: str, output: Path, config: VoiceConfig) -> None:
        """Write one MP3. Signal retryable service errors with Failure.TRANSIENT."""
        ...


class EdgeTTSProvider:
    async def synthesize(self, text: str, output: Path, config: VoiceConfig) -> None:
        """Translate Edge transport failures without forwarding private responses."""
        try:
            request = edge_tts.Communicate(
                text, config.voice, rate=config.rate, pitch=config.pitch,
                volume=config.volume, max_retries=0,
            )
            await request.save(str(output))
            return
        except TimeoutError:
            category = Failure.TIMEOUT
        except aiohttp.ClientResponseError as exc:
            temporary = exc.status in {408, 429, 500, 502, 503, 504}
            category = Failure.TRANSIENT if temporary else Failure.PROVIDER
        except (aiohttp.ClientSSLError, aiohttp.ServerFingerprintMismatch):
            category = Failure.PROVIDER
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError,
                edge_errors.ConnectionClosedBeforeAudio, edge_errors.IncompleteAudio):
            category = Failure.TRANSIENT
        except (ValueError, aiohttp.ClientError, edge_errors.EdgeTTSException):
            category = Failure.PROVIDER
        raise VoiceGenerationError(category)


def _duration(path: Path) -> float:
    """Read MPEG metadata and reject missing or unreliable streams."""
    try:
        if path.is_file() and not path.is_symlink() and path.stat().st_size:
            info = MP3(path).info
            if info.layer == 3 and not info.sketchy and 0 < info.length < float("inf"):
                return info.length
    except (MutagenError, ValueError):
        pass
    raise VoiceGenerationError(Failure.INVALID_AUDIO)


def _validate(scene: Scene) -> None:
    if (type(scene.scene_order) is not int or scene.scene_order not in (1, 2, 3)
            or not isinstance(scene.narration_text, str) or not scene.narration_text.strip()):
        raise VoiceGenerationError(Failure.INVALID_INPUT)


@contextmanager
def _reserve(root: Path, story_id: str) -> Iterator[Path]:
    """Claim a story across processes. Only remove our own empty lock."""
    if (not isinstance(story_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", story_id)
            or re.fullmatch(r"con|prn|aux|nul|(?:com|lpt)[0-9]", story_id, re.I)):
        raise VoiceGenerationError(Failure.INVALID_INPUT)

    directory = root.resolve()
    for part in (story_id, "audio"):
        directory /= part
        if directory.is_symlink() or directory.is_junction() or directory.resolve() != directory:
            raise VoiceGenerationError(Failure.INVALID_INPUT)
        directory.mkdir(parents=True, exist_ok=True)

    lock = directory / ".voice-lock"
    try:
        lock.mkdir()
    except FileExistsError:
        raise VoiceGenerationError(Failure.COLLISION) from None
    try:
        yield directory
    finally:
        lock.rmdir()


async def _render(scene: Scene, target: Path, relative: Path, config: VoiceConfig,
                  provider: TTSProvider) -> SceneAudio:
    """Each attempt gets a fresh private directory on the destination volume."""
    for attempt in range(1, config.max_attempts + 1):
        with TemporaryDirectory(dir=target.parent, prefix=".voice-") as staging:
            temp = Path(staging) / target.name
            try:
                async with asyncio.timeout(config.timeout_seconds):
                    await provider.synthesize(scene.narration_text, temp, config)
            except TimeoutError:
                category = Failure.TIMEOUT
            except ConnectionError:
                category = Failure.TRANSIENT
            except VoiceGenerationError as exc:
                category = exc.category
            except OSError:
                category = Failure.STORAGE
            except Exception:
                category = Failure.INTERNAL
            else:
                audio = SceneAudio(scene_order=scene.scene_order, audio_path=relative.as_posix(),
                                   duration_seconds=_duration(temp))
                # Atomic create-if-absent, including when another writer races us.
                target.hardlink_to(temp)
                return audio

        logger.warning("provider=%s scene=%d attempt=%d category=%s",
                       config.provider, scene.scene_order, attempt, category.value)
        if category not in (Failure.TRANSIENT, Failure.TIMEOUT) or attempt == config.max_attempts:
            raise VoiceGenerationError(category)
        ceiling = min(config.retry_max_delay, config.retry_base_delay * 2 ** (attempt - 1))
        await asyncio.sleep(random.uniform(ceiling / 2, ceiling))
    raise AssertionError("Invalid attempt budget")


async def _generate(scenes: list[Scene], story_id: str, config: VoiceConfig,
                    provider: TTSProvider | None) -> list[SceneAudio]:
    engine = provider if provider is not None else EdgeTTSProvider()
    slots = asyncio.Semaphore(config.max_concurrency)
    root = config.media_root
    prefix = Path() if root.anchor or ".." in root.parts else root
    try:
        with _reserve(root, story_id) as directory:
            targets = [directory / f"scene_{s.scene_order:02d}.mp3" for s in scenes]
            if any(p.exists() or p.is_symlink() for p in targets):
                raise VoiceGenerationError(Failure.COLLISION)

            async def run(scene: Scene, path: Path) -> SceneAudio:
                async with slots:
                    relative = prefix / story_id / "audio" / path.name
                    return await _render(scene, path, relative, config, engine)

            tasks = [asyncio.create_task(run(s, p)) for s, p in zip(scenes, targets)]
            try:
                return await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except FileExistsError:
        category = Failure.COLLISION
    except OSError:
        category = Failure.STORAGE
    except VoiceGenerationError:
        raise
    except Exception:
        category = Failure.INTERNAL
    raise VoiceGenerationError(category)


async def generate_scene_audio(scene: Scene, story_id: str, config: VoiceConfig | None = None,
                               provider: TTSProvider | None = None) -> SceneAudio:
    """Generate a single V1 scene without replacing existing media."""
    _validate(scene)
    return (await _generate([scene], story_id, config or VoiceConfig(), provider))[0]


async def generate_voiceovers(screenplay: Screenplay, story_id: str,
                              config: VoiceConfig | None = None,
                              provider: TTSProvider | None = None) -> VoiceGenerationResult:
    """Generate all three scenes or fail after draining remaining tasks."""
    settings = config or VoiceConfig()
    scenes = list(screenplay.scenes)
    for scene in scenes:
        _validate(scene)
    if [s.scene_order for s in scenes] != [1, 2, 3]:
        raise VoiceGenerationError(Failure.INVALID_INPUT)
    audio = await _generate(scenes, story_id, settings, provider)
    return VoiceGenerationResult(story_id=story_id, provider=settings.provider,
                                 voice=settings.voice, scenes=audio)


def demo_screenplay() -> Screenplay:
    """A character-free fictional story that needs no Gemini request."""
    lines = [
        ("At dusk, a tiny lighthouse blinked awake.", "Lighthouse at dusk"),
        ("Its golden beam swept across the silent bay.", "Light on the water"),
        ("By sunrise, every little boat was home.", "Boats in the harbor"),
    ]
    return Screenplay(title="Harbor Lights", character_sheet=[], scenes=[
        Scene(scene_order=i, character_ids=[], narration_text=line, image_prompt=prompt)
        for i, (line, prompt) in enumerate(lines, 1)
    ])


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Send fictional narration to Edge TTS")
    parser.add_argument("--live", action="store_true", required=True)
    parser.parse_args()
    result = asyncio.run(generate_voiceovers(demo_screenplay(), f"demo_{uuid4().hex}"))
    print(result.model_dump_json(indent=2))

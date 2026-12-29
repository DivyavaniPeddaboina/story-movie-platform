"""AI-3: deterministic prompts, bounded inference and validated JPEG publication."""
import argparse
import asyncio
import base64
import binascii
import io
import json
import logging
import math
import os
import random
import re
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import AsyncIterator, Iterator, Literal, Protocol, Sequence
from uuid import uuid4

import aiohttp
from PIL import Image
from pydantic import (BaseModel, ConfigDict, Field, FiniteFloat, SecretStr,
                      ValidationError, computed_field, model_validator)

from screenplay_generator import Character, Scene, Screenplay, build_scene_image_prompt

logger = logging.getLogger(__name__)
MODEL = "@cf/black-forest-labs/flux-1-schnell"
DIRECTION = (
    "Cinematic 2D anime illustration, refined consistent linework, soft cel shading, "
    "natural facial proportions, detailed environments, cinematic lighting, "
    "coherent character design, no text, no signature, no watermark."
)
MAX_BYTES = 8 * 1024 * 1024
MAX_ENCODED = 4 * ((MAX_BYTES + 2) // 3)
MAX_BODY = MAX_ENCODED + 65536
MAX_PIXELS = 16_000_000


class ImageConfig(BaseModel):
    """Immutable story settings. Credentials are resolved separately by the adapter."""
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    provider: Literal["cloudflare"] = "cloudflare"
    model: Literal["@cf/black-forest-labs/flux-1-schnell"] = MODEL
    steps: int = Field(4, ge=1, le=8)
    output_format: Literal["JPEG"] = "JPEG"
    timeout_seconds: FiniteFloat = Field(60, gt=0, le=120)
    max_attempts: int = Field(2, ge=1, le=5)
    max_concurrency: int = Field(2, ge=1, le=3)
    retry_base_delay: FiniteFloat = Field(1, gt=0, le=30)
    retry_max_delay: FiniteFloat = Field(15, gt=0, le=30)
    media_root: Path = Path("generated_media")
    max_prompt_length: int = Field(2048, ge=1, le=2048)
    estimated_neurons_per_request: FiniteFloat = Field(172.8, gt=0, le=1e9)
    max_attempts_per_story: int = Field(6, ge=1, le=15)
    art_direction: str = Field(DIRECTION, min_length=1, max_length=2048, repr=False)

    @model_validator(mode="before")
    @classmethod
    def settings(cls, values: dict) -> dict:
        data = dict(values)
        for key in cls.model_fields:
            env = "MEDIA_ROOT" if key == "media_root" else "IMAGE_" + key.upper()
            if key not in data and env in os.environ:
                data[key] = os.environ[env]
            if key in data and (isinstance(data[key], bool) or not str(data[key]).strip()):
                raise ValueError("Invalid image setting")
        return data

    @model_validator(mode="after")
    def delays(self) -> "ImageConfig":
        if self.retry_base_delay > self.retry_max_delay:
            raise ValueError("Retry base exceeds maximum")
        return self

    def planned_attempts(self, count: int) -> int:
        return min(count * self.max_attempts, self.max_attempts_per_story)


class Failure(StrEnum):
    INVALID_INPUT = "invalid_input"
    PROMPT_TOO_LONG = "prompt_too_long"
    CONFIG = "invalid_configuration"
    AUTH = "authentication_or_permission"
    REQUEST = "invalid_request"
    TRANSIENT = "transient"
    RATE = "rate_limited"
    QUOTA = "quota_exhausted"
    UNKNOWN = "ambiguous_outcome"
    RESPONSE = "invalid_response"
    IMAGE = "invalid_image"
    STORAGE = "storage"
    COLLISION = "collision"
    BUDGET = "budget_exhausted"
    INTERNAL = "internal"


class ImageGenerationError(RuntimeError):
    """No provider body, prompt, path or credential is carried across this boundary."""
    def __init__(self, category: Failure, retry_after: float | None = None):
        self.category = category
        self.retry_after = retry_after
        self.outbound_attempts = 0
        self.unknown_outcomes = 0
        super().__init__(f"Image generation failed ({category.value})")


class SceneImage(BaseModel):
    scene_order: int = Field(strict=True, ge=1, le=3)
    image_path: str = Field(min_length=1)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    format: Literal["JPEG"] = "JPEG"
    file_size_bytes: int = Field(gt=0, le=MAX_BYTES)
    inference_latency_seconds: FiniteFloat = Field(ge=0)
    reported_neurons: FiniteFloat | None = Field(None, ge=0, le=1e300)
    outbound_attempts: int = Field(ge=1)


class ImageGenerationResult(BaseModel):
    story_id: str
    provider: str
    model: str
    steps: int = Field(ge=1, le=8)
    scenes: list[SceneImage]
    planned_attempts: int = Field(ge=3, le=15)
    estimated_planned_neurons: FiniteFloat = Field(gt=0)
    estimated_attempted_neurons: FiniteFloat = Field(gt=0)
    unknown_outcomes: int = Field(ge=0)

    @model_validator(mode="after")
    def order(self) -> "ImageGenerationResult":
        if [s.scene_order for s in self.scenes] != [1, 2, 3]:
            raise ValueError("Expected scenes 1, 2, 3")
        return self

    @computed_field
    @property
    def outbound_attempts(self) -> int:
        return sum(s.outbound_attempts for s in self.scenes)

    @computed_field
    @property
    def total_reported_neurons(self) -> float | None:
        if self.outbound_attempts != 3 or self.unknown_outcomes:
            return None
        values = [s.reported_neurons for s in self.scenes]
        if None in values:
            return None
        return round(sum(v for v in values if v is not None), 9)


@dataclass(frozen=True)
class ProviderResult:
    image: bytes = field(repr=False)
    reported_neurons: float | None = None
    request_id: str | None = field(default=None, repr=False)


class ImageProvider(Protocol):
    async def generate(self, prompt: str, config: ImageConfig) -> ProviderResult:
        """One inference per invocation. Raise sanitized errors for explicit rejections."""
        ...


def build_image_prompt(scene: Scene, character_sheet: Sequence[Character],
                       config: ImageConfig) -> str:
    """Preserve every AI-1 field. Compact whitespace before rejecting overlength input."""
    try:
        if type(scene.scene_order) is not int or scene.scene_order not in (1, 2, 3):
            raise ValueError
        validated = Scene.model_validate(scene.model_dump())
        sheet = [Character.model_validate(c.model_dump()) for c in character_sheet]
        if len({c.character_id for c in sheet}) != len(sheet):
            raise ValueError
        base = build_scene_image_prompt(validated, sheet)
        prompt = " ".join(f"{base}\n{config.art_direction}".split())
        prompt.encode("utf-8")
    except (ValueError, TypeError, AttributeError):
        raise ImageGenerationError(Failure.INVALID_INPUT) from None
    if len(prompt) > config.max_prompt_length:
        raise ImageGenerationError(Failure.PROMPT_TOO_LONG)
    return prompt


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        if re.fullmatch(r"[0-9]+", value):
            return float(value)
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _decode(status: int, body: bytes, retry: str | None, ray: str | None) -> ProviderResult:
    """Interpret documented Cloudflare errors before generic HTTP status codes."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        data = None
    envelope = data if isinstance(data, dict) else {}
    errors = envelope.get("errors")
    codes = {str(e.get("code")) for e in errors if isinstance(e, dict)} if isinstance(errors, list) else set()
    if "3036" in codes:
        raise ImageGenerationError(Failure.QUOTA)
    if status in (401, 403) or codes & {"3023", "3041"}:
        raise ImageGenerationError(Failure.AUTH)
    if "3040" in codes or status == 429:
        raise ImageGenerationError(Failure.RATE, _retry_after(retry))
    if status in (408, 504) or codes & {"3007", "3008"}:
        raise ImageGenerationError(Failure.UNKNOWN)
    if status >= 500:
        # Gateway failures can mask a completed inference.
        raise ImageGenerationError(Failure.UNKNOWN)
    if not 200 <= status < 300 or envelope.get("success") is False:
        raise ImageGenerationError(Failure.REQUEST)
    if errors is not None and errors != []:
        raise ImageGenerationError(Failure.RESPONSE)
    result = envelope.get("result")
    if envelope.get("success") is not True or not isinstance(result, dict):
        raise ImageGenerationError(Failure.RESPONSE)
    encoded = result.get("image")
    if not isinstance(encoded, str) or not 0 < len(encoded) <= MAX_ENCODED:
        raise ImageGenerationError(Failure.RESPONSE)
    try:
        image = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise ImageGenerationError(Failure.RESPONSE) from None
    if not 0 < len(image) <= MAX_BYTES:
        raise ImageGenerationError(Failure.RESPONSE)
    # The model schema documents image only. Do not infer a usage field.
    return ProviderResult(image, request_id=ray if ray and re.fullmatch(r"[\w-]{1,64}", ray) else None)

@dataclass
class _Attempt:
    sent: bool = False


async def _sent(session: aiohttp.ClientSession, context, params) -> None:
    context.trace_request_ctx.sent = True


class CloudflareImageProvider:
    """Operation-scoped client. The trace distinguishes connection setup from submission."""
    def __init__(self, session: aiohttp.ClientSession, account: SecretStr, token: SecretStr):
        self._session = session
        self._account = account
        self._token = token

    @classmethod
    @asynccontextmanager
    async def open(cls, account_id: SecretStr | None = None,
                   api_token: SecretStr | None = None) -> AsyncIterator["CloudflareImageProvider"]:
        account = account_id if account_id is not None else SecretStr(os.getenv("CLOUDFLARE_ACCOUNT_ID", ""))
        token = api_token if api_token is not None else SecretStr(os.getenv("CLOUDFLARE_API_TOKEN", ""))
        if (not re.fullmatch(r"[0-9a-fA-F]{32}", account.get_secret_value())
                or not re.fullmatch(r"[!-~]{1,4096}", token.get_secret_value())):
            raise ImageGenerationError(Failure.CONFIG)
        trace = aiohttp.TraceConfig()
        trace.on_request_headers_sent.append(_sent)
        async with aiohttp.ClientSession(trace_configs=[trace], auto_decompress=False,
                                         headers={"Accept-Encoding": "identity"}) as session:
            yield cls(session, account, token)

    async def generate(self, prompt: str, config: ImageConfig) -> ProviderResult:
        if not prompt.strip() or len(prompt) > config.max_prompt_length:
            raise ImageGenerationError(Failure.INVALID_INPUT)
        account = self._account.get_secret_value()
        url = f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{MODEL}"
        headers = {"Authorization": "Bearer " + self._token.get_secret_value()}
        attempt = _current.get() or _Attempt()
        attempt.sent = False
        try:
            async with self._session.post(
                url, headers=headers, json={"prompt": prompt, "steps": config.steps},
                allow_redirects=False, trace_request_ctx=attempt,
                timeout=aiohttp.ClientTimeout(total=config.timeout_seconds),
            ) as response:
                attempt.sent = True
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    if len(body) + len(chunk) > MAX_BODY:
                        raise ImageGenerationError(Failure.RESPONSE)
                    body.extend(chunk)
                return await asyncio.to_thread(
                    _decode, response.status, bytes(body), response.headers.get("Retry-After"),
                    response.headers.get("CF-Ray"),
                )
        except (aiohttp.ClientSSLError, aiohttp.ServerFingerprintMismatch):
            category = Failure.AUTH
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError):
            category = Failure.UNKNOWN if attempt.sent else Failure.TRANSIENT
        except aiohttp.ClientError:
            category = Failure.UNKNOWN if attempt.sent else Failure.REQUEST
        raise ImageGenerationError(category)


def _inspect(data: bytes) -> tuple[int, int]:
    """Keep JPEG bytes unchanged. Limit memory before decoding any pixels."""
    try:
        if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
            raise ValueError
        with Image.open(io.BytesIO(data), formats=["JPEG"]) as image:
            if (image.format != "JPEG" or image.width * image.height > MAX_PIXELS
                    or max(image.size) > 8192):
                raise ValueError
            image.verify()
        with Image.open(io.BytesIO(data), formats=["JPEG"]) as image:
            image.load()
            return image.size
    except (Image.DecompressionBombError, OSError, SyntaxError, ValueError, OverflowError):
        raise ImageGenerationError(Failure.IMAGE) from None


@contextmanager
def _reserve(root: Path, story_id: str) -> Iterator[Path]:
    """AI-2 storage convention with a separate lock for images only."""
    if (not isinstance(story_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", story_id)
            or re.fullmatch(r"con|prn|aux|nul|(?:com|lpt)[0-9]", story_id, re.I)):
        raise ImageGenerationError(Failure.INVALID_INPUT)
    directory = root.resolve()
    for part in (story_id, "images"):
        directory /= part
        if directory.is_symlink() or directory.is_junction() or directory.resolve() != directory:
            raise ImageGenerationError(Failure.INVALID_INPUT)
        directory.mkdir(parents=True, exist_ok=True)
    lock = directory / ".image-lock"
    lock.mkdir()
    try:
        yield directory
    finally:
        lock.rmdir()


def _publish(target: Path, data: bytes) -> None:
    with TemporaryDirectory(dir=target.parent, prefix=".image-") as staging:
        temp = Path(staging) / target.name
        if temp.write_bytes(data) != len(data):
            raise OSError
        target.hardlink_to(temp)


@dataclass
class _Budget:
    limit: int
    used: int = 0
    outbound: int = 0
    unknown: int = 0
    stopped: bool = False

    def claim(self) -> None:
        # No await between check and increment on this single event loop.
        if self.stopped or self.used >= self.limit:
            raise ImageGenerationError(Failure.BUDGET)
        self.used += 1


_current: ContextVar[_Attempt | None] = ContextVar("image_attempt", default=None)


async def _infer(prompt: str, order: int, config: ImageConfig, provider: ImageProvider,
                 budget: _Budget) -> tuple[ProviderResult, float, int]:
    sent = 0
    for number in range(1, config.max_attempts + 1):
        budget.claim()
        # Injected providers represent one submission per call unless traced by aiohttp.
        attempt = _Attempt(sent=True)
        marker = _current.set(attempt)
        start = time.monotonic()
        retry = None
        try:
            async with asyncio.timeout(config.timeout_seconds):
                result = await provider.generate(prompt, config)
            attempt.sent = True
            return result, time.monotonic() - start, sent + 1
        except asyncio.CancelledError:
            budget.unknown += int(attempt.sent)
            raise
        except ImageGenerationError as exc:
            category, retry = exc.category, exc.retry_after
        except (TimeoutError, ConnectionError):
            category = Failure.UNKNOWN if attempt.sent else Failure.TRANSIENT
        except Exception:
            category = Failure.INTERNAL
        finally:
            _current.reset(marker)
            sent += int(attempt.sent)
            budget.outbound += int(attempt.sent)

        logger.warning("provider=cloudflare scene=%d attempt=%d category=%s",
                       order, number, category.value)
        if attempt.sent and category in (Failure.UNKNOWN, Failure.RESPONSE, Failure.INTERNAL):
            budget.unknown += 1
        if (category not in (Failure.TRANSIENT, Failure.RATE) or number == config.max_attempts
                or (retry is not None and (not math.isfinite(retry) or retry > config.retry_max_delay))):
            raise ImageGenerationError(category)
        ceiling = min(config.retry_max_delay, config.retry_base_delay * 2 ** (number - 1))
        await asyncio.sleep(max(retry or 0, random.uniform(ceiling / 2, ceiling)))
    raise AssertionError("Invalid attempt limit")


@asynccontextmanager
async def _engine(provider: ImageProvider | None) -> AsyncIterator[ImageProvider]:
    if provider is not None:
        yield provider
    else:
        async with CloudflareImageProvider.open() as client:
            yield client


async def _generate(scenes: Sequence[Scene], sheet: Sequence[Character], story_id: str,
                    config: ImageConfig, provider: ImageProvider | None) -> list[SceneImage]:
    jobs = [(s.scene_order, build_image_prompt(s, sheet, config)) for s in scenes]
    budget = _Budget(config.planned_attempts(len(jobs)))
    if budget.limit < len(jobs):
        raise ImageGenerationError(Failure.BUDGET)
    slots = asyncio.Semaphore(config.max_concurrency)
    root = config.media_root
    prefix = Path() if root.anchor or ".." in root.parts else root

    async def run(order: int, prompt: str, target: Path, engine: ImageProvider) -> SceneImage:
        async with slots:
            try:
                result, elapsed, sent = await _infer(prompt, order, config, engine, budget)
                width, height = await asyncio.to_thread(_inspect, result.image)
                path = prefix / story_id / "images" / target.name
                metadata = SceneImage(
                    scene_order=order, image_path=path.as_posix(), width=width, height=height,
                    file_size_bytes=len(result.image), inference_latency_seconds=elapsed,
                    reported_neurons=result.reported_neurons, outbound_attempts=sent,
                )
                # Only the event loop owns staging and publication, even on cancellation.
                _publish(target, result.image)
                return metadata
            except BaseException:
                budget.stopped = True
                raise

    try:
        with _reserve(root, story_id) as directory:
            targets = [directory / f"scene_{order:02d}.jpg" for order, _ in jobs]
            if any(path.exists() or path.is_symlink() for path in targets):
                raise ImageGenerationError(Failure.COLLISION)
            async with _engine(provider) as engine:
                tasks = [asyncio.create_task(run(order, prompt, path, engine))
                         for (order, prompt), path in zip(jobs, targets)]
                try:
                    return await asyncio.gather(*tasks)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
    except ImageGenerationError as exc:
        category = exc.category
    except FileExistsError:
        category = Failure.COLLISION
    except OSError:
        category = Failure.STORAGE
    except Exception:
        category = Failure.INTERNAL
    error = ImageGenerationError(category)
    error.outbound_attempts = budget.outbound
    error.unknown_outcomes = budget.unknown
    raise error


async def generate_scene_image(scene: Scene, character_sheet: Sequence[Character],
                               story_id: str, config: ImageConfig | None = None,
                               provider: ImageProvider | None = None) -> SceneImage:
    """Generate one missing image without touching other scene files."""
    return (await _generate([scene], character_sheet, story_id, config or ImageConfig(), provider))[0]


async def generate_images(screenplay: Screenplay, story_id: str,
                          config: ImageConfig | None = None,
                          provider: ImageProvider | None = None) -> ImageGenerationResult:
    """Preflight every prompt and return ordered results only after complete success."""
    settings = config or ImageConfig()
    try:
        validated = Screenplay.model_validate(screenplay.model_dump())
    except (ValidationError, AttributeError):
        raise ImageGenerationError(Failure.INVALID_INPUT) from None
    planned = settings.planned_attempts(3)
    estimate = settings.estimated_neurons_per_request
    planned_usage = planned * estimate
    images = await _generate(validated.scenes, validated.character_sheet, story_id, settings, provider)
    return ImageGenerationResult(
        story_id=story_id, provider=settings.provider, model=settings.model, steps=settings.steps,
        scenes=images, planned_attempts=planned, estimated_planned_neurons=planned_usage,
        estimated_attempted_neurons=sum(s.outbound_attempts for s in images) * estimate,
        unknown_outcomes=0,  # Ambiguous outcomes always terminate the batch.
    )


def demo_screenplay() -> Screenplay:
    """Use AI-2's fictional narration with more specific scene compositions."""
    from voice_generator import demo_screenplay as harbor_lights

    script = harbor_lights()
    for scene, description in zip(script.scenes, (
        "A small white lighthouse with a red roof overlooking a peaceful harbor at dusk.",
        "The golden beam of the white, red-roofed lighthouse sweeps across a silent bay at night.",
        "Small boats return to the harbor beside the white, red-roofed lighthouse at sunrise.",
    )):
        scene.image_prompt = description
    return script


def _main() -> None:
    parser = argparse.ArgumentParser(description="Generate the three fictional Harbor Lights images")
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--story-id", default=f"demo_{uuid4().hex}")
    args = parser.parse_args()
    try:
        config = ImageConfig()
        print(config.model_dump_json(exclude={"media_root", "art_direction"}))
        estimate = config.estimated_neurons_per_request
        print(f"Estimated neurons: {3 * estimate:g} first pass, "
              f"{config.planned_attempts(3) * estimate:g} including allowed retries", flush=True)
        result = asyncio.run(generate_images(demo_screenplay(), args.story_id, config))
        print(result.model_dump_json(indent=2))
    except ValidationError:
        parser.exit(1, "Invalid image configuration\n")
    except ImageGenerationError as exc:
        parser.exit(1, f"{exc} outbound_attempts={exc.outbound_attempts} "
                       f"unknown_outcomes={exc.unknown_outcomes}\n")


if __name__ == "__main__":
    _main()

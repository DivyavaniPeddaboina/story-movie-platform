"""Offline AI-3 coverage. All Cloudflare sessions are replaced before generation."""
import asyncio
import base64
import io
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import image_generator as ig
from test_screenplay_generator import _sample_valid_payload


def fixture(fmt="JPEG", size=(32, 20)):
    stream = io.BytesIO()
    Image.new("RGB", size, "teal").save(stream, format=fmt)
    return stream.getvalue()


JPEG = fixture()
OK = ig.ProviderResult(JPEG, 172.8)
BODY = json.dumps({"success": True, "result": {"image": base64.b64encode(JPEG).decode()}}).encode()
F = ig.Failure
Error = ig.ImageGenerationError


def http(status=200, body=BODY, headers=None):
    async def chunks(size):
        yield body[:10]
        yield body[10:]

    response = MagicMock(status=status, headers=headers or {})
    response.content.iter_chunked = chunks
    manager = MagicMock()
    manager.__aenter__.return_value = response
    return manager


class ImageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.directory = self.root / "story" / "images"
        self.script = ig.Screenplay.model_validate(_sample_valid_payload())
        self.fake = AsyncMock(spec=ig.ImageProvider)
        self.fake.generate.return_value = OK
        self.client = self.enterContext(patch.object(ig.aiohttp, "ClientSession"))
        self.session = self.client.return_value.__aenter__.return_value
        self.session.post = MagicMock(return_value=http())
        self.sleep = self.enterContext(patch.object(ig.asyncio, "sleep", new_callable=AsyncMock))

    def config(self, **options):
        return ig.ImageConfig(media_root=self.root, **options)

    async def one(self, story="story", real=False, **options):
        return await ig.generate_scene_image(self.script.scenes[0], self.script.character_sheet,
                                             story, self.config(**options), None if real else self.fake)

    async def batch(self, real=False, **options):
        return await ig.generate_images(self.script, "story", self.config(**options),
                                        None if real else self.fake)

    def credentials(self):
        os.environ.update(CLOUDFLARE_ACCOUNT_ID="a" * 32, CLOUDFLARE_API_TOKEN="private-token")

    def test_precedence(self):
        os.environ.update(IMAGE_STEPS="5", IMAGE_MAX_CONCURRENCY="1")
        self.assertEqual(self.config().steps, 5)
        self.assertEqual(self.config(steps=3).steps, 3)
        self.assertEqual(self.config().max_concurrency, 1)
        self.assertEqual(self.config().max_attempts, 2)

    def test_bad_settings(self):
        for name, value in [
            ("steps", 0), ("steps", 9), ("steps", True), ("provider", "other"),
            ("model", "private-url"), ("max_attempts", 6), ("max_concurrency", 4),
            ("estimated_neurons_per_request", float("nan")), ("timeout_seconds", float("inf")),
            ("max_prompt_length", 2049), ("retry_base_delay", 16), ("output_format", "PNG"),
            ("media_root", ""), ("art_direction", " "), ("max_attempts_per_story", 0),
        ]:
            with self.subTest(name=name), self.assertRaises(ValidationError) as caught:
                ig.ImageConfig(**{name: value})
            self.assertNotIn("private-url", str(caught.exception))

    def test_prompt_identity_style_and_override(self):
        prompts = [ig.build_image_prompt(s, self.script.character_sheet, self.config())
                   for s in self.script.scenes]
        self.assertTrue(all(p.endswith(ig.DIRECTION) for p in prompts))
        self.assertIn("Blue casual college outfit", prompts[0])
        self.assertNotIn("Meera", prompts[1])
        self.assertIn("Cream silk traditional temple saree", prompts[2])
        self.assertNotIn("Blue casual", prompts[2])
        for i in (0, 2):
            self.assertEqual(prompts[i].count("Round glasses"), 1)
            self.assertIn("Long straight black hair", prompts[i])
            self.assertIn(self.script.scenes[i].image_prompt, prompts[i])

    async def test_prompt_overflow_preflight(self):
        self.script.scenes[-1].image_prompt = "private" * 400
        with self.assertRaises(Error) as caught:
            await self.batch()
        self.assertEqual(caught.exception.category, F.PROMPT_TOO_LONG)
        self.assertNotIn("private", str(caught.exception))
        self.fake.generate.assert_not_called()

    async def test_long_identity(self):
        self.script.character_sheet[0].appearance.hair = "x" * 2048
        with self.assertRaises(Error):
            await self.one()
        self.fake.generate.assert_not_called()

    async def test_unknown_character(self):
        self.script.scenes[0].character_ids = ["missing"]
        with self.assertRaises(Error):
            await self.one()
        self.fake.generate.assert_not_called()

    async def test_missing_credentials(self):
        with self.assertRaises(Error) as caught:
            await self.one(real=True)
        self.assertEqual(caught.exception.category, F.CONFIG)
        self.client.assert_not_called()

    async def test_individual_without_credentials(self):
        scene = await self.one()
        self.assertEqual(scene.image_path, "story/images/scene_01.jpg")
        self.assertEqual((scene.width, scene.height, scene.format), (32, 20, "JPEG"))
        self.assertEqual(scene.file_size_bytes, len(JPEG))
        self.assertEqual((self.root / scene.image_path).read_bytes(), JPEG)
        self.client.assert_not_called()

    async def test_rest_contract_and_reuse(self):
        self.credentials()
        result = await self.batch(real=True)
        self.client.assert_called_once()
        self.client.return_value.__aexit__.assert_awaited_once()
        self.assertEqual(self.session.post.call_count, 3)
        call = self.session.post.call_args
        self.assertEqual(call.args[0], "https://api.cloudflare.com/client/v4/accounts/"
                         + "a" * 32 + "/ai/run/" + ig.MODEL)
        self.assertEqual(set(call.kwargs["json"]), {"prompt", "steps"})
        self.assertEqual(call.kwargs["json"]["steps"], 4)
        self.assertFalse(call.kwargs["allow_redirects"])
        self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer private-token")
        self.assertIsNone(result.total_reported_neurons)
        self.assertNotIn("private-token", result.model_dump_json() + repr(self.config()))

    async def test_malformed_responses(self):
        self.credentials()
        for body in (b"bad", b"[]", b"{}", b'{"success":true}', b'{"success":true,"result":{}}',
                     b'{"success":true,"result":{"image":""}}',
                     b'{"success":true,"result":{"image":"$$$"}}'):
            self.session.post.return_value = http(body=body)
            with self.assertRaises(Error) as caught:
                await self.one(real=True)
            self.assertEqual(caught.exception.category, F.RESPONSE)
            self.assertEqual(caught.exception.unknown_outcomes, 1)
        self.assertFalse(list(self.directory.iterdir()))

    async def test_response_limits(self):
        self.credentials()
        for key in ("MAX_BODY", "MAX_ENCODED", "MAX_BYTES"):
            with patch.object(ig, key, 12), self.assertRaises(Error) as caught:
                await self.one(real=True)
            self.assertEqual(caught.exception.category, F.RESPONSE)

    async def test_invalid_images(self):
        for data in (b"", b"corrupt", JPEG[:-30], fixture("PNG"), fixture(size=(8193, 1))):
            self.fake.generate.return_value = ig.ProviderResult(data)
            with self.assertRaises(Error) as caught:
                await self.one()
            self.assertEqual(caught.exception.category, F.IMAGE)
        self.assertFalse(list(self.directory.iterdir()))

    async def test_pixel_limit(self):
        with patch.object(ig, "MAX_PIXELS", 100), self.assertRaises(Error):
            await self.one()

    async def test_order_and_concurrency(self):
        active = peak = 0
        gate = asyncio.Event()
        finished = []

        async def generate(prompt, config):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            if "Blue casual" in prompt:
                await asyncio.wait_for(gate.wait(), 2)
            else:
                gate.set()
            finished.append(prompt)
            active -= 1
            return OK

        self.fake.generate.side_effect = generate
        result = await self.batch()
        self.assertEqual(peak, 2)
        self.assertNotIn("Blue casual", finished[0])
        self.assertEqual([s.scene_order for s in result.scenes], [1, 2, 3])
        self.assertEqual(result.total_reported_neurons, 518.4)
        self.assertEqual(result.outbound_attempts, 3)
        self.assertAlmostEqual(result.estimated_planned_neurons, 1036.8)
        self.assertEqual(json.loads(result.model_dump_json()), result.model_dump())

    async def test_incomplete_usage(self):
        self.fake.generate.side_effect = [OK, ig.ProviderResult(JPEG), OK]
        result = await self.batch()
        self.assertIsNone(result.total_reported_neurons)
        self.assertAlmostEqual(result.estimated_attempted_neurons, 518.4)

    async def test_budget_preflight(self):
        with self.assertRaises(Error) as caught:
            await self.batch(max_attempts_per_story=2)
        self.assertEqual(caught.exception.category, F.BUDGET)
        self.fake.generate.assert_not_called()

    async def test_shared_budget(self):
        self.fake.generate.side_effect = [Error(F.RATE), OK, OK, OK]
        with self.assertRaises(Error) as caught:
            await self.batch(max_attempts_per_story=3)
        self.assertEqual(caught.exception.category, F.BUDGET)
        self.assertEqual(self.fake.generate.await_count, 3)

    async def test_retry_after(self):
        self.credentials()
        self.session.post.side_effect = [
            http(429, b'{"errors":[{"code":3040}]}', {"Retry-After": "5"}), http()]
        scene = await self.one(real=True)
        self.assertEqual(scene.outbound_attempts, 2)
        self.sleep.assert_awaited_once_with(5)

    async def test_excessive_retry_after(self):
        self.credentials()
        self.session.post.return_value = http(429, b"{}", {"Retry-After": "60"})
        with self.assertRaises(Error):
            await self.one(real=True)
        self.sleep.assert_not_called()
        self.session.post.assert_called_once()

    async def test_permanent_http_errors(self):
        self.credentials()
        for status, body, category in [
            (403, b"", F.AUTH), (401, b"{}", F.AUTH), (302, b"", F.REQUEST),
            (200, b'{"success":false}', F.REQUEST), (400, b"{}", F.REQUEST),
            (429, b'{"errors":[{"code":3036}]}', F.QUOTA), (504, b"", F.UNKNOWN),
        ]:
            self.session.post.return_value = http(status, body)
            with self.assertRaises(Error) as caught:
                await self.batch(real=True, max_concurrency=1)
            self.assertEqual(caught.exception.category, category)
            self.assertEqual(caught.exception.outbound_attempts, 1)
        self.sleep.assert_not_called()
        self.assertEqual(self.client.return_value.__aexit__.await_count, 7)

    async def test_exhaustion(self):
        self.fake.generate.side_effect = Error(F.TRANSIENT)
        with self.assertRaises(Error) as caught:
            await self.one()
        self.assertEqual(caught.exception.outbound_attempts, 2)
        self.sleep.assert_awaited_once()

    async def test_before_submission(self):
        self.credentials()
        self.session.post.side_effect = [ig.aiohttp.ClientConnectionError(), http()]
        result = await self.one(real=True)
        self.assertEqual(result.outbound_attempts, 1)
        self.sleep.assert_awaited_once()

    async def test_timeout_after_headers(self):
        self.credentials()

        def hang(*args, **kwargs):
            kwargs["trace_request_ctx"].sent = True
            manager = http()
            manager.__aenter__.side_effect = asyncio.Event().wait
            return manager

        self.session.post.side_effect = hang
        with self.assertRaises(Error) as caught:
            await self.one(real=True, timeout_seconds=0.02)
        self.assertEqual(caught.exception.category, F.UNKNOWN)
        self.assertEqual(caught.exception.unknown_outcomes, 1)
        self.session.post.assert_called_once()
        self.client.return_value.__aexit__.assert_awaited_once()

    async def test_ambiguous_connection(self):
        self.fake.generate.side_effect = ConnectionResetError()
        with self.assertRaises(Error) as caught:
            await self.one()
        self.assertEqual(caught.exception.unknown_outcomes, 1)
        self.fake.generate.assert_awaited_once()

    async def test_invalid_ids(self):
        for story in ("", "../x", r"..\x", "C:evil", "/x", "NUL", "com1", "a."):
            with self.assertRaises(Error):
                await self.one(story)
        self.fake.generate.assert_not_called()

    async def test_preserve_audio_and_existing_images(self):
        audio = self.directory.parent / "audio" / "scene_01.mp3"
        audio.parent.mkdir(parents=True)
        audio.write_bytes(b"existing audio")
        await self.one()
        with self.assertRaises(Error) as caught:
            await self.batch()
        self.assertEqual(caught.exception.category, F.COLLISION)
        self.assertEqual(audio.read_bytes(), b"existing audio")
        self.assertEqual((self.directory / "scene_01.jpg").read_bytes(), JPEG)
        self.fake.generate.assert_awaited_once()

    async def test_publication_race(self):
        async def race(*args):
            (self.directory / "scene_01.jpg").write_bytes(b"other")
            return OK

        self.fake.generate.side_effect = race
        with self.assertRaises(Error):
            await self.one()
        self.assertEqual([p.read_bytes() for p in self.directory.iterdir()], [b"other"])

    async def test_cancellation_and_collision(self):
        self.credentials()
        started = asyncio.Event()

        async def hang():
            started.set()
            await asyncio.Event().wait()

        self.session.post.return_value.__aenter__.side_effect = hang
        task = asyncio.create_task(self.batch(real=True))
        await asyncio.wait_for(started.wait(), 2)
        with self.assertRaises(Error) as caught:
            await self.one()
        self.assertEqual(caught.exception.category, F.COLLISION)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.client.return_value.__aexit__.assert_awaited_once()
        self.assertFalse(list(self.directory.iterdir()))

    async def test_partial_failure(self):
        self.fake.generate.side_effect = [OK, Error(F.QUOTA), OK]
        with self.assertRaises(Error) as caught:
            await self.batch(max_concurrency=1)
        self.assertEqual(caught.exception.category, F.QUOTA)
        self.assertEqual(self.fake.generate.await_count, 2)
        self.assertEqual(list(self.directory.iterdir()), [self.directory / "scene_01.jpg"])

    async def test_privacy(self):
        self.credentials()
        secret = self.script.scenes[0].image_prompt
        self.fake.generate.side_effect = RuntimeError(secret + "private-token")
        with self.assertLogs(ig.logger, "WARNING") as logs, self.assertRaises(Error) as caught:
            await self.one()
        self.assertIsNone(caught.exception.__context__)
        for value in (secret, "private-token", "Meera"):
            self.assertNotIn(value, str(logs.output) + str(caught.exception))
        self.fake.generate.assert_awaited_once()


    async def test_unconfirmed_server_failure(self):
        self.credentials()
        self.session.post.return_value = http(503, b"gateway timeout")
        with self.assertRaises(Error) as caught:
            await self.one(real=True)
        self.assertEqual(caught.exception.unknown_outcomes, 1)
        self.session.post.assert_called_once()

    async def test_image_validation_closes_session(self):
        self.credentials()
        self.session.post.return_value = http(body=b'{"success":true,"result":{"image":"YWJj"}}')
        with self.assertRaises(Error) as caught:
            await self.one(real=True)
        self.assertEqual(caught.exception.category, F.IMAGE)
        self.client.return_value.__aexit__.assert_awaited_once()

    async def test_storage_failure_cleans_staging(self):
        with patch.object(Path, "hardlink_to", side_effect=PermissionError("private")):
            with self.assertRaises(Error) as caught:
                await self.one()
        self.assertEqual(caught.exception.category, F.STORAGE)
        self.assertFalse(list(self.directory.iterdir()))
        self.fake.generate.assert_awaited_once()

    async def test_retries_make_report_incomplete(self):
        self.fake.generate.side_effect = [Error(F.RATE), OK, OK, OK]
        result = await self.batch()
        self.assertEqual(result.outbound_attempts, 4)
        self.assertIsNone(result.total_reported_neurons)
        self.assertAlmostEqual(result.estimated_attempted_neurons, 691.2)

    async def test_harbor_lights_and_portable_root(self):
        from voice_generator import demo_screenplay

        script = ig.demo_screenplay()
        self.assertEqual([s.narration_text for s in script.scenes],
                         [s.narration_text for s in demo_screenplay().scenes])
        from contextlib import chdir
        with chdir(self.root):
            result = await ig.generate_images(script, "demo_01", provider=self.fake)
        self.assertEqual(result.scenes[0].image_path, "generated_media/demo_01/images/scene_01.jpg")
        self.assertEqual([s.image_path[-6:] for s in result.scenes], ["01.jpg", "02.jpg", "03.jpg"])

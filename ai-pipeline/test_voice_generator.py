"""Offline AI-2 tests. No speech service is contacted."""
import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import voice_generator as vg

# MPEG-1 Layer III silence, 128 kbps, 44100 Hz, zero side information
# (no spectral coefficients), unpadded 417-byte frames.
SILENCE = (bytes.fromhex("fffb9000") + bytes(413)) * 10


async def write_audio(text, path, config):
    path.write_bytes(SILENCE)


class VoiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.directory = self.root / "story" / "audio"
        self.config = vg.VoiceConfig(media_root=self.root)
        self.script = vg.demo_screenplay()
        self.scene = self.script.scenes[0]
        self.provider = AsyncMock(spec=vg.TTSProvider)
        self.provider.synthesize.side_effect = write_audio
        self.sleep = self.enterContext(patch("voice_generator.asyncio.sleep", new_callable=AsyncMock))

    async def one(self, story="story"):
        return await vg.generate_scene_audio(self.scene, story, self.config, self.provider)

    async def all_scenes(self):
        return await vg.generate_voiceovers(self.script, "story", self.config, self.provider)

    async def test_single_real_duration(self):
        result = await self.one()
        self.assertEqual(result.audio_path, "story/audio/scene_01.mp3")
        self.assertAlmostEqual(result.duration_seconds, len(SILENCE) * 8 / 128000)
        self.assertEqual((self.root / result.audio_path).read_bytes(), SILENCE)
        self.assertEqual(self.provider.synthesize.call_args.args[0], self.scene.narration_text)

    async def test_concurrency_order_and_total(self):
        active = peak = 0
        finished = []
        ready = asyncio.Event()

        async def render(text, path, config):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if path.name == "scene_01.mp3":
                await asyncio.wait_for(ready.wait(), 2)
            else:
                ready.set()
            path.write_bytes(SILENCE * int(path.stem[-1]))
            finished.append(path.name)
            active -= 1

        self.provider.synthesize.side_effect = render
        result = await self.all_scenes()
        self.assertEqual(peak, 2)
        self.assertEqual(finished[0], "scene_02.mp3")
        self.assertEqual([s.scene_order for s in result.scenes], [1, 2, 3])
        self.assertEqual([s.audio_path for s in result.scenes],
                         [f"story/audio/scene_{i:02}.mp3" for i in range(1, 4)])
        self.assertAlmostEqual(result.total_duration_seconds, 6 * 0.260625)
        self.assertEqual(json.loads(result.model_dump_json()), result.model_dump())
        with self.assertRaises(ValidationError):
            vg.VoiceGenerationResult(**{**result.model_dump(), "scenes": result.scenes[::-1]})

    def test_config_precedence(self):
        os.environ.update(TTS_RATE="+5%", TTS_MAX_CONCURRENCY="1", TTS_VOICE="env")
        config = vg.VoiceConfig(voice="explicit")
        self.assertEqual((config.rate, config.max_concurrency, config.voice, config.pitch),
                         ("+5%", 1, "explicit", "+0Hz"))

    def test_invalid_settings(self):
        for key, value in [("voice", " "), ("provider", "other"), ("rate", "4%"),
                           ("volume", "-1"), ("pitch", "+1%"), ("audio_format", "wav"),
                           ("max_attempts", 6), ("max_concurrency", 0), ("max_concurrency", 4),
                           ("timeout_seconds", 0), ("timeout_seconds", float("nan")),
                           ("timeout_seconds", float("inf")), ("retry_base_delay", 20),
                           ("retry_max_delay", 31), ("media_root", "")]:
            with self.subTest(key=key), self.assertRaises(ValidationError):
                vg.VoiceConfig(**{key: value})

    def test_invalid_durations(self):
        for value in (0, -1, float("inf"), float("nan")):
            with self.assertRaises(ValidationError):
                vg.SceneAudio(scene_order=1, audio_path="a", duration_seconds=value)

    async def test_invalid_scene_preflight(self):
        for text in ("", "   ", None):
            self.script.scenes[-1].narration_text = text
            with self.assertRaises(vg.VoiceGenerationError):
                await self.all_scenes()
        self.scene.scene_order = "../bad"
        with self.assertRaises(vg.VoiceGenerationError):
            await self.one()
        self.provider.synthesize.assert_not_called()

    async def test_traversal(self):
        for story in ("", "..", "../escape", r"..\escape", "CON", "a:b", "/abs", "x.y"):
            with self.assertRaises(vg.VoiceGenerationError):
                await self.one(story)
        self.assertFalse(list(self.root.iterdir()))

    async def test_missing_empty_corrupt(self):
        for data in (None, b"", b"broken"):
            async def corrupt(text, path, config):
                if data is not None:
                    path.write_bytes(data)

            self.provider.synthesize.side_effect = corrupt
            with self.assertRaises(vg.VoiceGenerationError) as caught:
                await self.one()
            self.assertEqual(caught.exception.category, vg.Failure.INVALID_AUDIO)
            self.assertFalse(list(self.directory.iterdir()))

    async def test_edge_retry_then_success(self):
        async def save(path):
            Path(path).write_bytes(SILENCE)
            if request.return_value.save.await_count == 1:
                raise vg.edge_errors.ConnectionClosedBeforeAudio("closed")

        with patch.object(vg.edge_tts, "Communicate") as request:
            request.return_value.save = AsyncMock(side_effect=save)
            await vg.generate_scene_audio(self.scene, "story", self.config)
            self.assertEqual(request.call_count, 2)
            self.assertEqual(request.call_args.kwargs["max_retries"], 0)
            self.sleep.assert_awaited_once()

    async def test_permanent_edge_errors(self):
        for error in (ValueError("voice"), vg.edge_errors.NoAudioReceived("silent"),
                      vg.aiohttp.ClientResponseError(None, (), status=403)):
            with patch.object(vg.edge_tts, "Communicate", side_effect=error) as request:
                with self.assertRaises(vg.VoiceGenerationError) as caught:
                    await vg.generate_scene_audio(self.scene, "story", self.config)
                self.assertEqual(caught.exception.category, vg.Failure.PROVIDER)
                request.assert_called_once()

    async def test_exhaustion(self):
        self.provider.synthesize.side_effect = ConnectionResetError()
        with self.assertRaises(vg.VoiceGenerationError):
            await self.one()
        self.assertEqual(self.provider.synthesize.await_count, 3)
        self.assertEqual(self.sleep.await_count, 2)
        for index, call in enumerate(self.sleep.await_args_list):
            self.assertLessEqual(call.args[0], 2 ** index)

    async def test_timeout(self):
        async def hang(*args):
            await asyncio.Event().wait()

        self.config = vg.VoiceConfig(media_root=self.root, timeout_seconds=0.01, max_attempts=2)
        self.provider.synthesize.side_effect = hang
        with self.assertRaises(vg.VoiceGenerationError) as caught:
            await self.one()
        self.assertEqual(caught.exception.category, vg.Failure.TIMEOUT)
        self.assertEqual(self.provider.synthesize.await_count, 2)
        self.assertFalse(list(self.directory.iterdir()))

    async def test_privacy_and_no_retry(self):
        secret = self.scene.narration_text
        for failure in (PermissionError(secret), RuntimeError(secret)):
            self.provider.synthesize.reset_mock()
            self.provider.synthesize.side_effect = failure
            with self.assertLogs(vg.logger, "WARNING") as logs:
                with self.assertRaises(vg.VoiceGenerationError) as caught:
                    await self.one()
            self.assertNotIn(secret, str(logs.output) + str(caught.exception))
            self.assertIsNone(caught.exception.__context__)
            self.provider.synthesize.assert_awaited_once()

    async def test_collision_during_publication(self):
        async def race(text, path, config):
            path.write_bytes(SILENCE)
            (self.directory / path.name).write_bytes(SILENCE * 2)

        self.provider.synthesize.side_effect = race
        with self.assertRaises(vg.VoiceGenerationError) as caught:
            await self.one()
        self.assertEqual(caught.exception.category, vg.Failure.COLLISION)
        self.assertEqual((self.directory / "scene_01.mp3").read_bytes(), SILENCE * 2)

    async def test_existing_file(self):
        self.directory.mkdir(parents=True)
        existing = self.directory / "scene_03.mp3"
        existing.write_bytes(SILENCE)
        with self.assertRaises(vg.VoiceGenerationError):
            await self.all_scenes()
        self.assertEqual(existing.read_bytes(), SILENCE)
        self.provider.synthesize.assert_not_called()

    async def test_simultaneous_request_and_cancellation(self):
        started = asyncio.Event()

        async def hang(text, path, config):
            path.write_bytes(b"partial")
            started.set()
            await asyncio.Event().wait()

        self.provider.synthesize.side_effect = hang
        task = asyncio.create_task(self.all_scenes())
        await asyncio.wait_for(started.wait(), 2)
        with self.assertRaises(vg.VoiceGenerationError) as caught:
            await self.one()
        self.assertEqual(caught.exception.category, vg.Failure.COLLISION)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(list(self.directory.iterdir()))

    async def test_partial_failure_drains_siblings(self):
        waiting = asyncio.Event()
        stopped = asyncio.Event()

        async def partial(text, path, config):
            path.write_bytes(SILENCE)
            if path.name == "scene_02.mp3":
                await asyncio.wait_for(waiting.wait(), 2)
                raise ValueError()
            if path.name == "scene_03.mp3":
                waiting.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()

        self.provider.synthesize.side_effect = partial
        with self.assertRaises(vg.VoiceGenerationError):
            await self.all_scenes()
        self.assertTrue(stopped.is_set())
        self.assertEqual(list(self.directory.iterdir()), [self.directory / "scene_01.mp3"])

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from google.genai import errors as genai_errors
from pydantic import ValidationError

AI_PIPELINE_DIR = Path(__file__).resolve().parent
if str(AI_PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(AI_PIPELINE_DIR))

from screenplay_generator import (
    ABSOLUTE_MAX_DELAY_SECONDS,
    DEFAULT_BASE_DELAY_SECONDS,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MAX_DELAY_SECONDS,
    MAX_ATTEMPTS,
    Character,
    CharacterAppearance,
    FailureCategory,
    OutfitOverride,
    Scene,
    Screenplay,
    ScreenplayGenerationError,
    _extract_retry_after_seconds,
    _get_model_chain,
    _get_retry_config,
    build_scene_image_prompt,
    generate_screenplay,
)


def _sample_valid_payload() -> dict:
    return {
        "title": "Choosing Myself",
        "character_sheet": [
            {
                "character_id": "character_01",
                "name": "Meera",
                "role": "protagonist",
                "appearance": {
                    "hair": "Long straight black hair",
                    "eyes": "Dark brown eyes",
                    "skin_tone": "Medium brown",
                    "face_shape": "Oval",
                    "body_build": "Petite",
                    "distinctive_features": "Round glasses",
                },
                "default_outfit": "Blue casual college outfit",
            }
        ],
        "scenes": [
            {
                "scene_order": 1,
                "character_ids": ["character_01"],
                "outfit_overrides": [],
                "narration_text": "It began in a sunlit classroom.",
                "image_prompt": "Warm anime-style college classroom during an English presentation.",
            },
            {
                "scene_order": 2,
                "character_ids": [],
                "outfit_overrides": [],
                "narration_text": "Late nights turned into quiet distance.",
                "image_prompt": "Quiet bedroom window with moonlight and a glowing phone screen, anime style.",
            },
            {
                "scene_order": 3,
                "character_ids": ["character_01"],
                "outfit_overrides": [
                    {
                        "character_id": "character_01",
                        "outfit": "Cream silk traditional temple saree",
                    }
                ],
                "narration_text": "I finally chose my own peace.",
                "image_prompt": "Sunset temple courtyard with warm golden light, anime style.",
            },
        ],
    }


class TestScreenplayValidation(unittest.TestCase):
    def test_valid_three_scene_screenplay(self) -> None:
        payload = _sample_valid_payload()
        screenplay = Screenplay.model_validate(payload)
        self.assertEqual(screenplay.title, "Choosing Myself")
        self.assertEqual(len(screenplay.character_sheet), 1)
        self.assertEqual(len(screenplay.scenes), 3)
        self.assertEqual(screenplay.scenes[1].character_ids, [])
        self.assertEqual(
            screenplay.scenes[2].outfit_overrides[0].outfit,
            "Cream silk traditional temple saree",
        )
        dumped = screenplay.model_dump()
        self.assertEqual(dumped["scenes"][0]["character_ids"], ["character_01"])

    def test_missing_character_ids_rejected(self) -> None:
        payload = _sample_valid_payload()
        del payload["scenes"][0]["character_ids"]

        with self.assertRaises(ValidationError):
            Screenplay.model_validate(payload)

    def test_duplicate_character_ids_within_scene_rejected(self) -> None:
        payload = _sample_valid_payload()
        payload["scenes"][0]["character_ids"] = ["character_01", " character_01 "]

        with self.assertRaises(ValidationError) as ctx:
            Screenplay.model_validate(payload)
        self.assertIn("Duplicate character_id", str(ctx.exception))

    def test_empty_character_ids_accepted_for_character_free_scene(self) -> None:
        payload = _sample_valid_payload()
        payload["scenes"][0]["character_ids"] = []
        screenplay = Screenplay.model_validate(payload)
        self.assertEqual(screenplay.scenes[0].character_ids, [])

    def test_duplicate_character_ids_rejected(self) -> None:
        payload = _sample_valid_payload()
        second_char = json.loads(json.dumps(payload["character_sheet"][0]))
        second_char["name"] = "Aarav"
        payload["character_sheet"].append(second_char)

        with self.assertRaises(ValidationError) as ctx:
            Screenplay.model_validate(payload)
        self.assertIn("Duplicate character_id", str(ctx.exception))

    def test_unknown_character_reference_rejected(self) -> None:
        payload = _sample_valid_payload()
        payload["scenes"][0]["character_ids"] = ["character_99"]

        with self.assertRaises(ValidationError) as ctx:
            Screenplay.model_validate(payload)
        self.assertIn("unknown character_id", str(ctx.exception))

    def test_unknown_character_outfit_override_rejected(self) -> None:
        payload = _sample_valid_payload()
        payload["scenes"][0]["outfit_overrides"] = [
            {"character_id": "character_99", "outfit": "Red jacket"}
        ]

        with self.assertRaises(ValidationError):
            Screenplay.model_validate(payload)

    def test_duplicate_outfit_overrides_rejected(self) -> None:
        payload = _sample_valid_payload()
        payload["scenes"][0]["outfit_overrides"] = [
            {"character_id": "character_01", "outfit": "Red jacket"},
            {"character_id": "character_01", "outfit": "Green kurta"},
        ]

        with self.assertRaises(ValidationError) as ctx:
            Screenplay.model_validate(payload)
        self.assertIn("Duplicate character_id", str(ctx.exception))

    def test_incorrect_scene_count_rejected(self) -> None:
        payload = _sample_valid_payload()
        payload["scenes"] = payload["scenes"][:2]

        with self.assertRaises(ValidationError) as ctx:
            Screenplay.model_validate(payload)
        self.assertIn("exactly 3 scenes", str(ctx.exception))

    def test_invalid_scene_ordering_rejected(self) -> None:
        payload = _sample_valid_payload()
        payload["scenes"][1]["scene_order"] = 3
        payload["scenes"][2]["scene_order"] = 2

        with self.assertRaises(ValidationError) as ctx:
            Screenplay.model_validate(payload)
        self.assertIn("[1, 2, 3]", str(ctx.exception))


class TestDeterministicImagePromptHelper(unittest.TestCase):
    def setUp(self) -> None:
        self.character = Character(
            character_id="character_01",
            name="Meera",
            role="protagonist",
            appearance=CharacterAppearance(
                hair="Long straight black hair",
                eyes="Dark brown eyes",
                skin_tone="Medium brown",
                face_shape="Oval",
                body_build="Petite",
                distinctive_features="Round glasses",
            ),
            default_outfit="Blue casual college outfit",
        )

    def test_default_outfit_behavior_preserves_scene_prompt(self) -> None:
        scene = Scene(
            scene_order=1,
            character_ids=["character_01"],
            narration_text="It began in class.",
            image_prompt="Sunlit college classroom during a presentation, anime style.",
        )

        combined = build_scene_image_prompt(scene, [self.character], style="anime")
        self.assertIn("Meera (character_01, protagonist)", combined)
        self.assertIn("Long straight black hair", combined)
        self.assertIn("Round glasses", combined)
        self.assertIn("wearing Blue casual college outfit", combined)
        self.assertIn(scene.image_prompt, combined)
        self.assertEqual(combined.count(scene.image_prompt), 1)

    def test_scene_specific_outfit_override_behavior(self) -> None:
        scene = Scene(
            scene_order=2,
            character_ids=["character_01"],
            outfit_overrides=[
                OutfitOverride(
                    character_id="character_01",
                    outfit="Traditional cream silk saree",
                )
            ],
            narration_text="At the temple.",
            image_prompt="Quiet temple courtyard at dawn, anime style.",
        )

        combined = build_scene_image_prompt(scene, [self.character], style="anime")
        self.assertIn("Long straight black hair", combined)
        self.assertIn("wearing Traditional cream silk saree", combined)
        self.assertNotIn("Blue casual college outfit", combined)

    def test_empty_character_ids_scene_prompt(self) -> None:
        scene = Scene(
            scene_order=2,
            character_ids=[],
            narration_text="Silence filled the room.",
            image_prompt="Moonlit empty desk with an open notebook.",
        )
        combined = build_scene_image_prompt(scene, [], style="anime")
        self.assertIn("Visual style: anime.", combined)
        self.assertIn("Moonlit empty desk with an open notebook.", combined)
        self.assertNotIn("Characters in scene:", combined)


class TestRetryConfigAndRetryAfter(unittest.TestCase):
    @patch.dict(
        os.environ,
        {
            "GEMINI_MAX_ATTEMPTS": "999",
            "GEMINI_RETRY_BASE_DELAY": "500",
            "GEMINI_RETRY_MAX_DELAY": "999",
            "GEMINI_MODEL": "primary-m",
            "GEMINI_FALLBACK_MODELS": "fb-1,fb-2,fb-3,fb-4",
        },
    )
    def test_excessively_large_retry_and_fallback_config_clamped(self) -> None:
        max_attempts, base_delay, max_delay = _get_retry_config()
        self.assertEqual(max_attempts, MAX_ATTEMPTS)
        self.assertEqual(max_delay, ABSOLUTE_MAX_DELAY_SECONDS)
        self.assertLessEqual(base_delay, max_delay)

        models = _get_model_chain()
        self.assertEqual(models, ["primary-m", "fb-1", "fb-2"])

    @patch.dict(
        os.environ,
        {
            "GEMINI_MAX_ATTEMPTS": "not-an-int",
            "GEMINI_RETRY_BASE_DELAY": "nan",
            "GEMINI_RETRY_MAX_DELAY": "inf",
        },
    )
    def test_invalid_and_non_finite_config_values_normalized(self) -> None:
        max_attempts, base_delay, max_delay = _get_retry_config()
        self.assertEqual(max_attempts, DEFAULT_MAX_ATTEMPTS)
        self.assertEqual(base_delay, DEFAULT_BASE_DELAY_SECONDS)
        self.assertEqual(max_delay, DEFAULT_MAX_DELAY_SECONDS)

    def test_numeric_and_http_date_retry_after(self) -> None:
        numeric_exc = SimpleNamespace(response=SimpleNamespace(headers={"Retry-After": "4.5"}))
        self.assertEqual(_extract_retry_after_seconds(numeric_exc), 4.5)

        fixed_now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)
        future_http_date = format_datetime(fixed_now + timedelta(seconds=12), usegmt=True)
        date_exc = SimpleNamespace(
            response=SimpleNamespace(headers={"Retry-After": future_http_date})
        )
        parsed = _extract_retry_after_seconds(date_exc, now=fixed_now)
        self.assertAlmostEqual(parsed, 12.0, places=2)

        expired_http_date = format_datetime(fixed_now - timedelta(seconds=5), usegmt=True)
        expired_exc = SimpleNamespace(
            response=SimpleNamespace(headers={"Retry-After": expired_http_date})
        )
        self.assertIsNone(_extract_retry_after_seconds(expired_exc, now=fixed_now))


class TestLLMResilienceAndPrivacy(unittest.TestCase):
    def setUp(self) -> None:
        self.sample_answers = {
            "how_we_met": "PRIVATE_STORY_TOKEN_MET_IN_COLLEGE",
            "turning_point": "PRIVATE_STORY_TOKEN_LATE_NIGHT_CALL",
            "ending": "PRIVATE_STORY_TOKEN_CHOSE_MYSELF",
        }
        self.valid_json = json.dumps(_sample_valid_payload())

    @patch.dict(
        os.environ,
        {
            "GEMINI_API_KEY": "SECRET_TEST_API_KEY_12345",
            "GEMINI_MODEL": "gemini-3.5-flash-lite",
            "GEMINI_FALLBACK_MODELS": "",
            "GEMINI_MAX_ATTEMPTS": "3",
            "GEMINI_RETRY_BASE_DELAY": "0.01",
            "GEMINI_RETRY_MAX_DELAY": "0.05",
        },
    )
    @patch("screenplay_generator.time.sleep")
    @patch("screenplay_generator._create_genai_client")
    def test_empty_model_response_raises_sanitized_error_and_closes_client(
        self, mock_create_client: MagicMock, mock_sleep: MagicMock
    ) -> None:
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = SimpleNamespace(text="   ")
        mock_create_client.return_value = mock_client

        with self.assertRaises(ScreenplayGenerationError) as ctx:
            generate_screenplay(self.sample_answers)
        self.assertEqual(ctx.exception.category, FailureCategory.EMPTY_RESPONSE)
        mock_sleep.assert_not_called()
        mock_client.close.assert_called_once()

    @patch.dict(
        os.environ,
        {
            "GEMINI_API_KEY": "SECRET_TEST_API_KEY_12345",
            "GEMINI_MODEL": "gemini-3.5-flash-lite",
            "GEMINI_FALLBACK_MODELS": "",
            "GEMINI_MAX_ATTEMPTS": "3",
            "GEMINI_RETRY_BASE_DELAY": "0.01",
            "GEMINI_RETRY_MAX_DELAY": "0.05",
        },
    )
    @patch("screenplay_generator.time.sleep")
    @patch("screenplay_generator._create_genai_client")
    def test_retry_on_simulated_503_then_success_and_closes_client(
        self, mock_create_client: MagicMock, mock_sleep: MagicMock
    ) -> None:
        err_503 = genai_errors.ServerError(
            503, {"error": {"code": 503, "message": "Service unavailable", "status": "UNAVAILABLE"}}
        )
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [
            err_503,
            err_503,
            SimpleNamespace(text=self.valid_json),
        ]
        mock_create_client.return_value = mock_client

        result = generate_screenplay(self.sample_answers)
        self.assertEqual(result.title, "Choosing Myself")
        self.assertEqual(mock_client.models.generate_content.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)
        mock_client.close.assert_called_once()

    @patch.dict(
        os.environ,
        {
            "GEMINI_API_KEY": "SECRET_TEST_API_KEY_12345",
            "GEMINI_MODEL": "gemini-primary",
            "GEMINI_FALLBACK_MODELS": "gemini-fallback",
            "GEMINI_MAX_ATTEMPTS": "3",
            "GEMINI_RETRY_BASE_DELAY": "0.01",
            "GEMINI_RETRY_MAX_DELAY": "1.0",
        },
    )
    @patch("screenplay_generator.time.sleep")
    @patch("screenplay_generator._create_genai_client")
    def test_retry_after_exceeding_budget_stops_retries_and_falls_back(
        self, mock_create_client: MagicMock, mock_sleep: MagicMock
    ) -> None:
        fake_response = SimpleNamespace(headers={"Retry-After": "120"})
        err_429 = genai_errors.ClientError(
            429,
            {"error": {"code": 429, "message": "Rate limit", "status": "RESOURCE_EXHAUSTED"}},
            response=fake_response,
        )
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [
            err_429,
            SimpleNamespace(text=self.valid_json),
        ]
        mock_create_client.return_value = mock_client

        result = generate_screenplay(self.sample_answers)
        self.assertEqual(result.title, "Choosing Myself")
        mock_sleep.assert_not_called()
        called_models = [
            call.kwargs["model"]
            for call in mock_client.models.generate_content.call_args_list
        ]
        self.assertEqual(called_models, ["gemini-primary", "gemini-fallback"])
        mock_client.close.assert_called_once()

    @patch.dict(
        os.environ,
        {
            "GEMINI_API_KEY": "SECRET_TEST_API_KEY_12345",
            "GEMINI_MODEL": "gemini-3.5-flash-lite",
            "GEMINI_FALLBACK_MODELS": "fallback-model-a",
            "GEMINI_MAX_ATTEMPTS": "3",
            "GEMINI_RETRY_BASE_DELAY": "0.01",
            "GEMINI_RETRY_MAX_DELAY": "0.05",
        },
    )
    @patch("screenplay_generator.time.sleep")
    @patch("screenplay_generator._create_genai_client")
    def test_immediate_failure_on_auth_error_no_retry_no_fallback(
        self, mock_create_client: MagicMock, mock_sleep: MagicMock
    ) -> None:
        err_401 = genai_errors.ClientError(
            401,
            {
                "error": {
                    "code": 401,
                    "message": "Invalid SECRET_TEST_API_KEY_12345",
                    "status": "UNAUTHENTICATED",
                }
            },
        )
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = err_401
        mock_create_client.return_value = mock_client

        with self.assertLogs("screenplay_generator", level="ERROR") as logs:
            with self.assertRaises(ScreenplayGenerationError) as ctx:
                generate_screenplay(self.sample_answers)

        self.assertEqual(ctx.exception.category, FailureCategory.AUTH_OR_PERMISSION)
        self.assertEqual(mock_client.models.generate_content.call_count, 1)
        mock_sleep.assert_not_called()
        mock_client.close.assert_called_once()

        combined_logs = "\n".join(logs.output)
        self.assertNotIn("SECRET_TEST_API_KEY_12345", combined_logs)
        self.assertNotIn("PRIVATE_STORY_TOKEN", combined_logs)
        self.assertNotIn("SECRET_TEST_API_KEY_12345", str(ctx.exception))

    @patch.dict(
        os.environ,
        {
            "GEMINI_API_KEY": "SECRET_TEST_API_KEY_12345",
            "GEMINI_MODEL": "gemini-primary",
            "GEMINI_FALLBACK_MODELS": "gemini-fallback",
            "GEMINI_MAX_ATTEMPTS": "3",
            "GEMINI_RETRY_BASE_DELAY": "0.01",
            "GEMINI_RETRY_MAX_DELAY": "0.05",
        },
    )
    @patch("screenplay_generator.time.sleep")
    @patch("screenplay_generator._create_genai_client")
    def test_no_fallback_on_quota_exhausted_failure(
        self, mock_create_client: MagicMock, mock_sleep: MagicMock
    ) -> None:
        err_quota = genai_errors.ClientError(
            429,
            {
                "error": {
                    "code": 429,
                    "message": "You exceeded your current quota, please check billing.",
                    "status": "RESOURCE_EXHAUSTED",
                }
            },
        )
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = err_quota
        mock_create_client.return_value = mock_client

        with self.assertRaises(ScreenplayGenerationError) as ctx:
            generate_screenplay(self.sample_answers)

        self.assertEqual(ctx.exception.category, FailureCategory.QUOTA_EXHAUSTED)
        self.assertEqual(mock_client.models.generate_content.call_count, 1)
        mock_sleep.assert_not_called()
        mock_client.close.assert_called_once()

    @patch.dict(
        os.environ,
        {
            "GEMINI_API_KEY": "SECRET_TEST_API_KEY_12345",
            "GEMINI_MODEL": "gemini-primary",
            "GEMINI_FALLBACK_MODELS": "gemini-fallback",
            "GEMINI_MAX_ATTEMPTS": "3",
            "GEMINI_RETRY_BASE_DELAY": "0.01",
            "GEMINI_RETRY_MAX_DELAY": "0.05",
        },
    )
    @patch("screenplay_generator.time.sleep")
    @patch("screenplay_generator._create_genai_client")
    def test_validation_error_with_private_input_does_not_leak_in_logs_or_exception(
        self, mock_create_client: MagicMock, mock_sleep: MagicMock
    ) -> None:
        invalid_payload = _sample_valid_payload()
        invalid_payload["scenes"][0]["narration_text"] = "PRIVATE_NARRATION_SECRET_XYZ"
        # Break scene count to trigger ValidationError while private text is in payload
        invalid_payload["scenes"] = invalid_payload["scenes"][:2]

        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = SimpleNamespace(
            text=json.dumps(invalid_payload)
        )
        mock_create_client.return_value = mock_client

        with self.assertLogs("screenplay_generator", level="WARNING") as logs:
            with self.assertRaises(ScreenplayGenerationError) as ctx:
                generate_screenplay(self.sample_answers)

        self.assertEqual(
            ctx.exception.category, FailureCategory.INVALID_STRUCTURED_RESPONSE
        )
        self.assertIsNone(ctx.exception.__cause__)
        combined_logs = "\n".join(logs.output)
        self.assertNotIn("PRIVATE_NARRATION_SECRET_XYZ", combined_logs)
        self.assertNotIn("PRIVATE_STORY_TOKEN", combined_logs)
        self.assertNotIn("PRIVATE_NARRATION_SECRET_XYZ", str(ctx.exception))
        mock_client.close.assert_called_once()

    @patch.dict(
        os.environ,
        {
            "GEMINI_API_KEY": "SECRET_TEST_API_KEY_12345",
            "GEMINI_MODEL": "gemini-primary",
            "GEMINI_FALLBACK_MODELS": "gemini-fallback",
            "GEMINI_MAX_ATTEMPTS": "3",
            "GEMINI_RETRY_BASE_DELAY": "0.01",
            "GEMINI_RETRY_MAX_DELAY": "0.05",
        },
    )
    @patch("screenplay_generator.time.sleep")
    @patch("screenplay_generator._create_genai_client")
    def test_configured_fallback_model_used_after_primary_exhausted(
        self, mock_create_client: MagicMock, mock_sleep: MagicMock
    ) -> None:
        err_503 = genai_errors.ServerError(
            503, {"error": {"code": 503, "message": "Overloaded", "status": "UNAVAILABLE"}}
        )
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [
            err_503,
            err_503,
            err_503,
            SimpleNamespace(text=self.valid_json),
        ]
        mock_create_client.return_value = mock_client

        result = generate_screenplay(self.sample_answers)
        self.assertEqual(result.title, "Choosing Myself")
        self.assertEqual(mock_client.models.generate_content.call_count, 4)

        called_models = [
            call.kwargs["model"]
            for call in mock_client.models.generate_content.call_args_list
        ]
        self.assertEqual(
            called_models,
            ["gemini-primary", "gemini-primary", "gemini-primary", "gemini-fallback"],
        )
        mock_client.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()

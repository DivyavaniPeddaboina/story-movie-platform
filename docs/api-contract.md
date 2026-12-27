# API Contract & Data Schema (V1)

This document is the single source of truth between **Frontend**, **Backend**, and **AI Pipeline** for V1 (Walking Skeleton).

---

## 1. Frontend ↔ Backend REST API

### A. Create a New Story Job
`POST /api/v1/stories`

**Request Body (`application/json`):**
```json
{
  "style": "anime",
  "answers": {
    "how_we_met": "During a college English presentation...",
    "turning_point": "One late-night conversation changed everything...",
    "ending": "I chose myself."
  }
}
```

**Response (`202 Accepted`):**
```json
{
  "story_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "status": "queued"
}
```

---

### B. Poll Story Status & Get Final Video
`GET /api/v1/stories/{story_id}`

**Response (`200 OK` - In Progress):**
```json
{
  "story_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "status": "generating_media",
  "video_url": null,
  "error_message": null
}
```

**Response (`200 OK` - Completed):**
```json
{
  "story_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "status": "completed",
  "video_url": "[https://storage.example.com/videos/a1b2c3d4.mp4](https://storage.example.com/videos/a1b2c3d4.mp4)",
  "error_message": null
}
```

**Valid `status` Values:**
- `queued`
- `scripting`
- `generating_media`
- `rendering`
- `completed`
- `failed`

---

## 2. Backend ↔ AI Pipeline Contract

The AI Pipeline receives the `answers` and `style` from the Backend via `generate_screenplay(answers, style="anime")` and **must** return strict JSON matching the `Screenplay` Pydantic schema (enforced via Gemini structured JSON mode + local Pydantic validation):

```json
{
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
        "distinctive_features": "Round glasses"
      },
      "default_outfit": "Blue casual college outfit"
    }
  ],
  "scenes": [
    {
      "scene_order": 1,
      "character_ids": ["character_01"],
      "outfit_overrides": [],
      "narration_text": "It started in a noisy college classroom during an English presentation.",
      "image_prompt": "Warm sunlit college classroom, anime style, golden hour lighting, young woman speaking at a podium, soft depth of field"
    },
    {
      "scene_order": 2,
      "character_ids": ["character_01"],
      "outfit_overrides": [
        {
          "character_id": "character_01",
          "outfit": "Cozy pastel cotton pajamas"
        }
      ],
      "narration_text": "One late-night conversation turned into hours of talking.",
      "image_prompt": "Cozy bedroom at night, soft blue moonlight through window, smartphone screen glowing, anime aesthetic"
    },
    {
      "scene_order": 3,
      "character_ids": ["character_01"],
      "outfit_overrides": [],
      "narration_text": "You can love someone deeply and still choose yourself.",
      "image_prompt": "Young woman walking peacefully along a sunset street, warm orange sky, hopeful expression, anime style"
    }
  ]
}
```

### Schema & Validation Rules (V1)
- **`character_sheet`**: Reusable list of `Character` objects defined once for the entire screenplay:
  - `character_id`: Non-empty, unique, stable identifier (e.g., `"character_01"`).
  - `name`: Character name or fictional alias.
  - `role`: Role in the story (e.g., `"protagonist"`, `"partner"`, `"friend"`).
  - `appearance`: Structured `CharacterAppearance` object containing non-empty `hair`, `eyes`, `skin_tone`, `face_shape`, `body_build`, and `distinctive_features`.
  - `default_outfit`: Default clothing description.
- **`scenes`**: Must contain **exactly 3 scenes** for V1, with unique sequential `scene_order` values `[1, 2, 3]`.
  - `character_ids`: **Explicitly required** list of character IDs appearing in the scene (may be `[]` when no characters are visible). Must contain no duplicate IDs within a scene, and every ID **must** exist in `character_sheet`.
  - `outfit_overrides`: Optional list of `{ "character_id", "outfit" }` objects for scene-specific clothing changes. Each `character_id` must exist in `character_sheet`, must appear in that scene's `character_ids`, must not be duplicated within the scene, and `outfit` must be non-empty.
  - `narration_text`: Non-empty voiceover script for the scene.
  - `image_prompt`: Non-empty scene-specific visual prompt (actions, expressions, surroundings, lighting, atmosphere, composition).

### Deterministic Image-Prompt Helper
To keep characters visually consistent without repeating full physical descriptions in every LLM-generated `image_prompt`, `ai-pipeline/screenplay_generator.py` provides `build_scene_image_prompt(scene, character_sheet, style="anime")`. Downstream image-generation stages should call this helper to deterministically prepend the relevant `character_sheet` physical descriptions (plus any scene-specific `outfit_overrides`, falling back to `default_outfit`) to `scene.image_prompt` without modifying or duplicating the original scene prompt.

---

## 3. Database Schema (V1)

### Table: `stories`
| Column | Type | Notes |
| :--- | :--- | :--- |
| `id` | UUID (PK) | Unique story identifier |
| `status` | Enum / String | Current pipeline state |
| `raw_input` | JSONB | Stores the user's `answers` object |
| `style` | String | Visual style (locked to `"anime"` for V1) |
| `video_url` | String (Nullable) | Final MP4 URL from cloud storage |
| `error_message` | Text (Nullable) | Error details if `status == "failed"` |
| `created_at` | Timestamp | Auto-generated creation time |

### Table: `scenes`
| Column | Type | Notes |
| :--- | :--- | :--- |
| `id` | UUID (PK) | Unique scene identifier |
| `story_id` | UUID (FK) | References `stories.id` |
| `scene_order` | Integer | `1`, `2`, `3` |
| `narration_text` | Text | Voiceover script for this scene |
| `image_prompt` | Text | Prompt sent to the image generator |
| `image_url` | String (Nullable) | Generated image URL |
| `audio_url` | String (Nullable) | Generated TTS audio URL |

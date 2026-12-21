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

The AI Pipeline receives the `answers` and `style` from the Backend and **must** return strict JSON matching this schema (enforced via Pydantic / JSON mode):

```json
{
  "title": "The Girl Who Didn't Care",
  "scenes": [
    {
      "scene_order": 1,
      "narration_text": "It started in a noisy college classroom during an English presentation.",
      "image_prompt": "Warm sunlit Indian college classroom, anime style, golden hour lighting, young woman speaking at a podium, soft depth of field"
    },
    {
      "scene_order": 2,
      "narration_text": "One late-night conversation turned into hours of talking.",
      "image_prompt": "Cozy bedroom at night, soft blue moonlight through window, smartphone screen glowing, anime aesthetic"
    },
    {
      "scene_order": 3,
      "narration_text": "You can love someone deeply and still choose yourself.",
      "image_prompt": "Young woman walking peacefully along a sunset street, warm orange sky, hopeful expression, anime style"
    }
  ]
}
```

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

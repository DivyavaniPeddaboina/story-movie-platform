import sys
import uuid
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, HTTPException
from pydantic import BaseModel

# Python cannot directly import folders with hyphens ("ai-pipeline"),
# so we add it to sys.path first.
ROOT_DIR = Path(__file__).resolve().parent.parent
AI_PIPELINE_DIR = ROOT_DIR / "ai-pipeline"
if str(AI_PIPELINE_DIR) not in sys.path:
    sys.path.append(str(AI_PIPELINE_DIR))

from screenplay_generator import generate_screenplay

app = FastAPI(title="Story Movie Platform API", version="0.1.0")

# Temporary in-memory storage (restarts wipe this; we'll swap in a real DB later)
stories_db: dict[str, dict] = {}


# Request model matching docs/api-contract.md
class StoryAnswers(BaseModel):
    how_we_met: str
    turning_point: str
    ending: str


class StoryCreateRequest(BaseModel):
    style: str = "anime"
    answers: StoryAnswers


# Background job: runs after the API responds so the request doesn't hang
def process_story(story_id: str, answers: dict, style: str) -> None:
    try:
        stories_db[story_id]["status"] = "scripting"
        screenplay = generate_screenplay(answers, style=style)

        stories_db[story_id]["status"] = "completed"
        stories_db[story_id]["screenplay"] = screenplay.model_dump()
    except Exception as exc:
        stories_db[story_id]["status"] = "failed"
        stories_db[story_id]["error_message"] = str(exc)


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.post("/api/v1/stories", status_code=202)
def create_story(request: StoryCreateRequest, background_tasks: BackgroundTasks):
    story_id = str(uuid.uuid4())

    stories_db[story_id] = {
        "story_id": story_id,
        "status": "queued",
        "video_url": None,
        "error_message": None,
        "screenplay": None,  # Temporary field so you can inspect the script before video exists
    }

    background_tasks.add_task(
        process_story,
        story_id,
        request.answers.model_dump(),
        request.style,
    )

    return {"story_id": story_id, "status": "queued"}


@app.get("/api/v1/stories/{story_id}")
def get_story_status(story_id: str):
    story = stories_db.get(story_id)
    if not story:
        raise HTTPException(status_code=404, detail="Story not found")
    return story

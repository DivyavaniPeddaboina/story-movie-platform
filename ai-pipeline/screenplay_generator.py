import os
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel

# 1. Load GEMINI_API_KEY from .env
load_dotenv()
client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

# 2. Enforce the exact JSON structure from docs/api-contract.md
class Scene(BaseModel):
    scene_order: int
    narration_text: str
    image_prompt: str

class Screenplay(BaseModel):
    title: str
    scenes: list[Scene]

# 3. Turn raw memories into a structured 3-scene screenplay
def generate_screenplay(answers: dict, style: str = "anime") -> Screenplay:
    prompt = f"""
    You are an emotional cinematic storyteller.
    Turn these real-life memories into a 3-scene animated movie screenplay.
    Preserve the authentic emotional tone—do not make it generic or cheesy.
    Every image_prompt must explicitly describe the visual in '{style}' style.

    User's Story:
    - How they met: {answers['how_we_met']}
    - Turning point: {answers['turning_point']}
    - Ending: {answers['ending']}
    """

    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=Screenplay,
            temperature=0.7,
        ),
    )

    return Screenplay.model_validate_json(response.text)

# 4. Run a local test with your prototype story
if __name__ == "__main__":
    sample_answers = {
        "how_we_met": "During a college English presentation about Lord Krishna. He noticed me, friends teased us, I didn't care at first.",
        "turning_point": "One late-night conversation changed everything, we grew close, then he slowly stopped noticing my struggles.",
        "ending": "I stopped chasing and chose myself. You can love someone deeply and still choose yourself."
    }

    result = generate_screenplay(sample_answers, style="anime")
    print(result.model_dump_json(indent=2))

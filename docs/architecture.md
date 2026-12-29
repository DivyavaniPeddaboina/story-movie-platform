# Story movie pipeline

AI-1 produces a validated Screenplay. AI-2 consumes that object locally and
returns ordered narration metadata. AI-3 independently creates scene images.
FastAPI integration, FFmpeg composition and publication are planned.
The internal contract and sample JSON are in [api-contract.md](api-contract.md#4-ai-2-internal-voice-generation-implemented-no-rest-changes).

## AI-2 execution

1. The caller awaits generate_voiceovers. This coroutine validates the V1
   sequence and narration before any request. The single-scene entry point
   shares the same storage and synthesis code.
2. A directory created exclusively at MEDIA_ROOT/<story_id>/audio/.voice-lock
   reserves the story across cooperating processes. Existing targets fail
   preflight. The application must own the media tree and protect it from
   concurrent directory replacement by untrusted users. Symlinks and junctions
   below the root are rejected. After a process crash, check for active writers
   before manually recovering a stale lock or abandoned staging directory.
3. Each scene becomes an asyncio task. The event loop runs another ready task
   when a coroutine awaits network I/O or a retry delay. A semaphore limits
   active scenes including those backing off. gather preserves input order.
   On failure or cancellation the caller cancels and awaits siblings before
   releasing the lock. File operations and short metadata reads are synchronous.
4. TTSProvider defines an async synthesize(text, output, config) operation.
   EdgeTTSProvider translates that into Communicate and save. Injection lets
   offline tests supply a fake. A future adapter can reuse storage, retries and
   scheduling after adding its configuration and selection logic.
5. asyncio.timeout bounds each synthesis attempt. Retry timeouts, connection
   interruptions, incomplete streams and HTTP 408, 429, 500, 502, 503, 504.
   Delay is sampled uniformly between half and all of the smaller of the cap
   and base times 2 raised to the zero-based retry index. TLS validation errors,
   ambiguous no-audio responses, invalid requests, disk errors and unexpected
   failures stop immediately. No provider fallback. Edge 7.4.3 configurable
   retries are disabled. Its internal 403 clock adjustment can still replay
   a request, and long text may be chunked. Attempts count synthesis calls.
6. Each attempt writes a private temporary MP3 beside the destination.
   Mutagen reads the MPEG stream, rejecting missing, empty, unparseable,
   suspect or non-Layer-III files and invalid lengths. Metadata parsing cannot
   detect every damaged frame or check spoken content. A same-volume hard link
   publishes validated bytes atomically without replacing a racing writer.
   TemporaryDirectory removes staging on exit, including cancellation.
   Use a hard-link-capable local filesystem such as NTFS.

Duration is playback time in seconds. Bitrate is encoded bits per second.
Sample rate counts audio samples per second per channel. Channels are separate
signals such as left and right. Timing comes from the MP3, independent of word
count. Mutagen needs no FFmpeg installation.

## Privacy and prototype status

Edge TTS sends narration to an external online service. Use fictional input.
Evaluate service terms, commercial suitability, availability, retention and
privacy guarantees before production use. AI-2 logs only scene order, provider,
attempt and category. Keep raw exceptions, validation inputs, credentials,
story text and provider responses out of application logs.

## Local verification (PowerShell from repository root)

The pipeline has its own requirements.txt because the repository had no Python
manifest. It includes AI-1 imports, Edge TTS, aiohttp for transport exceptions
and Mutagen for MP3 inspection. Use Python 3.12.

```powershell
.\.venv\Scripts\python.exe -m pip install -r .\ai-pipeline\requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s ai-pipeline -v
```

Only the next block contacts Edge. The demo builds Harbor Lights locally,
uses a fresh story ID and prints JSON including total seconds. These commands
select the default relative media folder for locating the output.

```powershell
$env:MEDIA_ROOT = 'generated_media'
$json = .\.venv\Scripts\python.exe .\ai-pipeline\voice_generator.py --live
if ($LASTEXITCODE -ne 0) { throw 'Voice demo failed' }
$json
$result = ($json -join [Environment]::NewLine) | ConvertFrom-Json
$result.scenes | Format-Table scene_order, duration_seconds, audio_path
Invoke-Item (Split-Path -Parent $result.scenes[0].audio_path)
```

Open each MP3 in that folder to check pronunciation, pacing and playback.

## AI-3 scene images (implemented)

AI-1 produces the same validated screenplay for two independent consumers.
AI-2 creates timed narration. AI-3 creates ordered JPEGs. Neither requires
the other to run. The manual Harbor Lights fixture reuses the AI-2 script
locally and adds lighthouse details without contacting Gemini or Edge.
Future AI-4 composition can join both results by story ID and scene order,
use measured narration lengths, and decide framing and landscape conversion.
Video rendering, reference conditioning and character training remain future work.

### Execution and ownership

1. Validate the screenplay, resolve AI-1 character and clothing descriptions,
   apply one immutable anime direction and check every prompt and the budget.
2. Reserve MEDIA_ROOT/<story_id>/images/.image-lock and check all targets.
   The same trusted-root, Windows device-name, link, junction and hard-link
   filesystem constraints as AI-2 apply. Images use independent staging
   directories and never touch audio. Keep untrusted writers out of the tree.
3. The default CloudflareImageProvider owns one aiohttp session per invocation.
   ImageProvider isolates transport, authentication and response handling
   so offline fakes and future adapters can reuse the orchestration logic.
   Credentials stay separate from result models and prompt text.
4. Tasks overlap network waits, unlike a sequential loop that completes one
   scene before starting another. A semaphore bounds active scenes including
   backoff. A shared counter claims slots without yielding the event loop.
   The cap applies to this invocation only. Multiple processes and retries
   across separate jobs need future persistent account-level controls.
5. Base64 represents binary bytes as text for JSON transport. It provides
   no secrecy. JSON decoding, Base64 decoding and Pillow inspection run in
   worker threads. Small bounded file operations stay on the event loop so
   a cancelled worker cannot publish after the story lock is released.
6. Publish original validated bytes using a temporary file and a hard link
   that fails if the destination exists. On failure, stop scheduling requests,
   cancel and drain siblings, close the session and release the lock. In-flight
   server work can still consume quota. A hard process crash may leave a stale
   lock or staging directory. Check for active writers before manual recovery.

### Prototype findings and privacy

In the Meera experiment, broad features such as hair, brown eyes, skin tone,
round glasses, environment and outfit colour persisted. Facial geometry, eyes,
brows, glasses and garment design, shading and rendering varied. Repeating
physical traits and art direction helps semantic consistency. Text alone cannot
guarantee identical faces, clothing, style, safe content or absence of lettering.

Cloudflare receives prompts containing character descriptions and scene details.
Use fictional material for testing. Review retention, privacy practices, model
licenses, commercial terms and content policies before deployment. Protect stored
assets too. Avoid logging prompts, tokens, provider bodies and raw validation errors.

Three experimental 1024-square JPEGs took 2.86, 2.95 and 2.02 seconds. The
observed estimate was 172.8 neurons each at four steps. One interrupted request
had unknown usage. The difference from the published tile and step rates is
unresolved. The 518.4 first-pass and 1036.8 six-attempt estimates are planning
figures only. Adjust the estimate when changing settings. The published 10,000
daily free neurons are shared. Only authoritative account data can show what
remains. No billing, plan changes or daily counter are implemented.

References: [model schema](https://developers.cloudflare.com/workers-ai/models/flux-1-schnell/),
[REST API](https://developers.cloudflare.com/api/ai/methods/run-model/),
[errors](https://developers.cloudflare.com/workers-ai/platform/errors/),
[pricing](https://developers.cloudflare.com/workers-ai/platform/pricing/) and
[limits](https://developers.cloudflare.com/workers-ai/platform/limits/).

### Manual AI-3 checks from the repository root

Install the pipeline requirements and run the offline suite as above. Pillow
provides JPEG verification. The next two commands are independent live options.
Each sends three intended prompts to Cloudflare and can consume quota. Run
only the desired command after reviewing the estimate. The --live flag is the
authorization step. Output includes the estimate before requests and safe
metadata after success. No prompt or credentials are printed.

```powershell
# Fresh ID
.\.venv\Scripts\python.exe .\ai-pipeline\image_generator.py --live

# Existing AI-2 story, using the same MEDIA_ROOT
.\.venv\Scripts\python.exe .\ai-pipeline\image_generator.py --live --story-id demo_951a4fac32e744dc9ea0c3de8d53164f
```

Inspect all three files for readability, composition, lighting and continuity.
Existing target images cause a collision before inference. Never rerun an
ambiguous submission without considering possible duplicate usage.

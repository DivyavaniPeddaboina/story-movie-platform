# Story movie pipeline

AI-1 produces a validated Screenplay. AI-2 consumes that object locally and
returns ordered narration metadata. Both modules are implemented independently.
FastAPI integration, scene images, FFmpeg composition and publication are planned.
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

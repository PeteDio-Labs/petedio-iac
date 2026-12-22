"""An OpenAI-shaped speech-to-text server over faster-whisper (PET-1084).

POST /v1/audio/transcriptions takes a multipart upload (file, model, language, response_format, prompt,
temperature) and returns the OpenAI reply shape. One transcription runs at a time, because the CPU is the
shared resource. GET /health reports whether the model loaded. The audio is never stored past the request,
and the transcript is never logged: a log line holds the byte count, the language and the time taken.
"""

import asyncio
import hmac
from contextlib import asynccontextmanager
import os
import tempfile
import time

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse
from faster_whisper import WhisperModel

MAX_BYTES = int(os.environ.get("WHISPER_MAX_AUDIO_BYTES", "26214400"))
TOKEN = os.environ.get("WHISPER_TOKEN", "")
MODEL_NAME = os.environ.get("WHISPER_MODEL", "small")
FORMATS = {"json", "text", "verbose_json"}

_model = None
_gate = asyncio.Semaphore(1)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    load()
    yield


def load() -> None:
    global _model
    _model = WhisperModel(
        MODEL_NAME,
        device=os.environ.get("WHISPER_DEVICE", "cpu"),
        compute_type=os.environ.get("WHISPER_COMPUTE_TYPE", "int8"),
        cpu_threads=int(os.environ.get("WHISPER_CPU_THREADS", "8")),
        download_root=os.environ.get("WHISPER_CACHE"),
    )


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@app.get("/health")
def health() -> JSONResponse:
    ok = _model is not None
    return JSONResponse({"ok": ok, "model": ok}, status_code=200 if ok else 503)


def error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": "invalid_request_error" if status < 500 else "server_error"}}, status_code=status)


def transcribe(path: str, language: str | None, prompt: str | None, temperature: float):
    segments, info = _model.transcribe(path, language=language, initial_prompt=prompt, temperature=temperature, vad_filter=True)
    return list(segments), info


@app.post("/v1/audio/transcriptions")
async def transcriptions(
    request: Request,
    file: UploadFile = File(...),
    model: str = Form(""),
    language: str | None = Form(None),
    response_format: str = Form("json"),
    prompt: str | None = Form(None),
    temperature: float = Form(0.0),
):
    if TOKEN:
        got = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(got.encode(), TOKEN.encode()):
            return error(401, "unauthorized")
    if _model is None:
        return error(503, "the model is not loaded")
    if response_format not in FORMATS:
        return error(400, "response_format must be json, text or verbose_json")
    if not 0.0 <= temperature <= 1.0:
        return error(400, "temperature must be 0 to 1")
    if _gate.locked():
        return error(429, "another transcription is running")
    async with _gate:
        started = time.monotonic()
        size = 0
        with tempfile.NamedTemporaryFile(suffix=".audio") as tmp:
            while chunk := await file.read(1 << 20):
                size += len(chunk)
                if size > MAX_BYTES:
                    return error(413, "audio over the size limit")
                tmp.write(chunk)
            if size == 0:
                return error(400, "file is empty")
            tmp.flush()
            try:
                segments, info = await asyncio.get_running_loop().run_in_executor(None, transcribe, tmp.name, language, prompt, temperature)
            except Exception as e:  # an undecodable file is the caller's fault, anything else is ours
                print(f"whisper: transcription failed: {type(e).__name__}", flush=True)
                return error(400 if type(e).__module__.startswith("av") else 500, "the audio could not be transcribed")
        text = "".join(s.text for s in segments).strip()
        took = time.monotonic() - started
        print(f"whisper: {size} bytes, language {info.language}, {info.duration:.1f}s of audio in {took:.1f}s", flush=True)
    if response_format == "text":
        return PlainTextResponse(text)
    body = {"text": text}
    if response_format == "verbose_json":
        body |= {"language": info.language, "duration": info.duration, "segments": [{"id": i, "start": s.start, "end": s.end, "text": s.text} for i, s in enumerate(segments)]}
    return JSONResponse(body)

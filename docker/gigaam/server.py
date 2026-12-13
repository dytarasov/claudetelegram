"""HTTP-обёртка над GigaAM: POST /transcribe (файл) → {"text": ...}.

Любой формат приводится ffmpeg к 16 кГц моно. Короткое (до ~25 с) — одним
проходом transcribe, длинное — transcribe_longform (свой VAD GigaAM режет по
паузам). Модель грузится один раз при старте; запросы идут по очереди —
CPU-модель параллельно всё равно не ускорить.

POST /transcribe?timestamps=1 — то же плюс "phrases": [{start, end, text}],
фразы со временем от начала файла. Собираются из времени слов (word_timestamps
модели): новая фраза — после паузы, после точки, если фраза уже не короткая,
и при переросте PHRASE_MAX. Нужно видео: речь сверяется с кадрами по времени.
"""
import asyncio
import os
import subprocess
import tempfile
import time

import gigaam
from fastapi import FastAPI, File, HTTPException, UploadFile

MODEL_NAME = os.environ.get("GIGAAM_MODEL", "v4_rnnt")
SHORT_S = 24.0
PAUSE_S = 0.6       # тишина между словами длиннее — новая фраза
PHRASE_MIN = 2.0    # точка рвёт фразу, только если та не короче этого
PHRASE_MAX = 12.0

app = FastAPI()
model = gigaam.load_model(MODEL_NAME, device="cpu")
lock = asyncio.Lock()


def _text(result) -> str:
    """У двухголовых моделей e2e — с пунктуацией и нормализацией, raw — сырой."""
    if isinstance(result, dict):
        result = result.get("e2e") or result.get("raw") or next(iter(result.values()))
    if hasattr(result, "segments"):
        return " ".join(s.text.strip() for s in result.segments if s.text.strip())
    if isinstance(result, list):
        return " ".join((s.get("transcription") or s.get("text") or "").strip()
                        if isinstance(s, dict) else getattr(s, "text", str(s)).strip() for s in result)
    return getattr(result, "text", str(result)).strip()


def _pick(result):
    if isinstance(result, dict):
        return result.get("e2e") or result.get("raw") or next(iter(result.values()))
    return result


def _phrases(result) -> list[dict]:
    """Слова со временем → фразы. Слов нет (модель не дала) — сегменты VAD."""
    result = _pick(result)
    words = list(getattr(result, "words", None) or [])
    if not words:
        return [{"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()}
                for s in getattr(result, "segments", []) if s.text.strip()]
    out: list[dict] = []
    cur: list = []

    def flush():
        if cur:
            out.append({"start": round(cur[0].start, 2), "end": round(cur[-1].end, 2),
                        "text": " ".join(w.text.strip() for w in cur).strip()})
            cur.clear()

    for w in words:
        if cur:
            span = cur[-1].end - cur[0].start
            if (w.start - cur[-1].end > PAUSE_S
                    or (cur[-1].text.rstrip().endswith((".", "!", "?")) and span >= PHRASE_MIN)
                    or w.end - cur[0].start > PHRASE_MAX):
                flush()
        cur.append(w)
    flush()
    return [p for p in out if p["text"]]


def _run(src: str, timestamps: bool = False) -> tuple[str, float, list | None]:
    with tempfile.TemporaryDirectory() as d:
        wav = os.path.join(d, "a.wav")
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", src,
                        "-ac", "1", "-ar", "16000", wav], check=True)
        dur = os.path.getsize(wav) / 32000
        if dur <= SHORT_S:
            result = model.transcribe(wav, word_timestamps=timestamps)
        else:
            result = model.transcribe_longform(wav, word_timestamps=timestamps)
        return _text(result), dur, (_phrases(result) if timestamps else None)


@app.get("/health")
def health():
    return {"ok": True, "model": MODEL_NAME}


@app.post("/transcribe")
async def transcribe(file: UploadFile = File(...), timestamps: int = 0):
    suffix = os.path.splitext(file.filename or "")[1] or ".ogg"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as f:
        f.write(await file.read())
        src = f.name
    try:
        async with lock:
            t0 = time.monotonic()
            text, dur, phrases = await asyncio.to_thread(_run, src, bool(timestamps))
        body = {"text": text, "duration_s": round(dur, 1),
                "elapsed_s": round(time.monotonic() - t0, 2), "model": MODEL_NAME}
        if phrases is not None:
            body["phrases"] = phrases
        return body
    except subprocess.CalledProcessError:
        raise HTTPException(400, "ffmpeg не разобрал файл")
    finally:
        os.unlink(src)

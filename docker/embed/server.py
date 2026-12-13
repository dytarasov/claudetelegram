"""Сервер эмбеддингов: текст (BGE-M3) и картинки (SigLIP2).

POST /v1/embeddings      OpenAI-совместимо: {"model", "input": [..]} → data[].embedding
                         — сюда смотрит EMBEDDINGS_BASE_URL бота, клиент не менялся.
POST /v1/images          multipart files=… → векторы картинок (SigLIP2, нормированы)
POST /v1/images/query    {"input": [..]} → векторы текстовых запросов в пространстве
                         картинок: «меню на столе» ищет фото меню.
GET  /health
"""
from __future__ import annotations

import asyncio
import io
import os
import time

import torch
from fastapi import FastAPI, File, HTTPException, UploadFile
from PIL import Image
from pydantic import BaseModel
from sentence_transformers import SentenceTransformer
from transformers import AutoModel, AutoProcessor

TEXT_MODEL = os.environ.get("TEXT_MODEL", "BAAI/bge-m3")
IMAGE_MODEL = os.environ.get("IMAGE_MODEL", "google/siglip2-base-patch16-256")
torch.set_num_threads(int(os.environ.get("OMP_NUM_THREADS", "6")))

app = FastAPI()
text_model = SentenceTransformer(TEXT_MODEL, device="cpu")
text_model.max_seq_length = 2048
img_model = AutoModel.from_pretrained(IMAGE_MODEL).eval()
img_proc = AutoProcessor.from_pretrained(IMAGE_MODEL)
lock = asyncio.Lock()   # одна модель на CPU — запросы по очереди


class EmbReq(BaseModel):
    input: list[str] | str
    model: str | None = None


def _norm(t) -> list[list[float]]:
    # новые transformers отдают объект вывода, старые — тензор
    if not isinstance(t, torch.Tensor):
        t = t.pooler_output
    return torch.nn.functional.normalize(t, dim=-1).tolist()


@app.get("/health")
def health() -> dict:
    return {"ok": True, "text": TEXT_MODEL, "image": IMAGE_MODEL,
            "text_dim": text_model.get_sentence_embedding_dimension(),
            "image_dim": img_model.config.text_config.hidden_size}


@app.post("/v1/embeddings")
async def embeddings(req: EmbReq) -> dict:
    items = [req.input] if isinstance(req.input, str) else req.input
    t0 = time.monotonic()
    async with lock:
        vecs = await asyncio.to_thread(
            lambda: text_model.encode(items, batch_size=16, normalize_embeddings=True).tolist())
    return {"object": "list", "model": TEXT_MODEL,
            "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vecs)],
            "usage": {"prompt_tokens": 0, "total_tokens": 0},
            "elapsed_s": round(time.monotonic() - t0, 3)}


@app.post("/v1/images")
async def images(files: list[UploadFile] = File(...)) -> dict:
    pics = []
    for f in files:
        try:
            pics.append(Image.open(io.BytesIO(await f.read())).convert("RGB"))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, f"{f.filename}: не картинка ({exc})")

    def run():
        with torch.no_grad():
            inp = img_proc(images=pics, return_tensors="pt")
            return _norm(img_model.get_image_features(**inp))

    async with lock:
        vecs = await asyncio.to_thread(run)
    return {"model": IMAGE_MODEL, "data": [{"index": i, "embedding": v} for i, v in enumerate(vecs)]}


@app.post("/v1/images/query")
async def image_query(req: EmbReq) -> dict:
    items = [req.input] if isinstance(req.input, str) else req.input

    def run():
        with torch.no_grad():
            inp = img_proc(text=[t.lower() for t in items], padding="max_length",
                           max_length=64, truncation=True, return_tensors="pt")
            return _norm(img_model.get_text_features(**inp))

    async with lock:
        vecs = await asyncio.to_thread(run)
    return {"model": IMAGE_MODEL, "data": [{"index": i, "embedding": v} for i, v in enumerate(vecs)]}

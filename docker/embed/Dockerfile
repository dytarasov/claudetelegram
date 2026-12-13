# Локальные эмбеддинги для памяти бота (просьба хозяина 12.12): текст — BGE-M3
# (тот же, что был через OpenRouter, векторы совместимы), картинки — SigLIP2
# (общее пространство «картинка ↔ текст», запросы понимает и по-русски).
# Только CPU.
FROM python:3.12-slim
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu
RUN pip install --no-cache-dir "sentence-transformers>=3" "transformers>=4.49" \
    sentencepiece protobuf pillow fastapi uvicorn python-multipart
ENV TEXT_MODEL=BAAI/bge-m3 IMAGE_MODEL=google/siglip2-base-patch16-256 \
    OMP_NUM_THREADS=6 HF_HOME=/models TOKENIZERS_PARALLELISM=false
COPY server.py /app/server.py
WORKDIR /app
EXPOSE 8000
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]

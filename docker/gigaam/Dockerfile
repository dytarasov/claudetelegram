# GigaAM (Сбер, MIT) — локальное распознавание русской речи для бота.
# Только CPU: torch из CPU-индекса, без CUDA (образ в разы меньше).
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg git \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir torch torchaudio --index-url https://download.pytorch.org/whl/cpu
RUN git clone --depth 1 https://github.com/salute-developers/GigaAM.git /opt/gigaam \
    && pip install --no-cache-dir -e /opt/gigaam fastapi uvicorn python-multipart
ENV GIGAAM_MODEL=v4_rnnt OMP_NUM_THREADS=8
COPY server.py /app/server.py
WORKDIR /app
EXPOSE 8000
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]

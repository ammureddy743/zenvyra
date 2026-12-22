FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Pre-cache every model an engine can select, including the fallback targets in
# models.py. Without this, a memory-pressured container downloads a model mid-
# request while the user waits.
RUN python -c "from rembg import new_session; new_session('u2netp'); new_session('u2net'); new_session('isnet-general-use'); new_session('u2net_human_seg'); new_session('birefnet-general'); new_session('birefnet-general-lite')"

COPY app ./app
COPY bg_engines ./bg_engines

ENV PYTHONUNBUFFERED=1
ENV OMP_NUM_THREADS=1
ENV OPENBLAS_NUM_THREADS=1
ENV NUMBA_CACHE_DIR=/tmp/numba_cache
ENV WEB_CONCURRENCY=1
ENV PORT=8000

EXPOSE 8000

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]

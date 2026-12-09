# Part 4 service image: python 3.13 (onnxruntime/fastembed wheels), user app uid 999, one uvicorn worker.
# ENV set here: PYTHONDONTWRITEBYTECODE=1 (no .pyc), PYTHONUNBUFFERED=1 (live logs), PIP_NO_CACHE_DIR=1 (smaller image).
# Service settings (SERVICE_API_KEYS, MODEL_PROFILE, ...) are not baked in: compose.yaml passes them at run time.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first, so this layer is cached until requirements.txt changes.
COPY requirements.txt .
RUN pip install -r requirements.txt

# Only what the service reads at runtime; secrets, raw data and tests stay out (see .dockerignore).
COPY main.py ./
COPY src ./src
COPY prompts ./prompts
COPY schema ./schema
COPY results/corpus ./results/corpus
COPY data/corpus ./data/corpus
COPY data/corpus_agent ./data/corpus_agent

# Bake the retrieval index and the embedding model into the image (network needed at build time only).
RUN python main.py --ingest \
 && python -c "from src.agent.tools import default_retriever_factory as f; r = f(); print('index built:', len(r.chunks), 'chunks')"

# Run as the unprivileged user app (uid/gid 999, our base-image convention); only data/rag and logs/ (error log, traces) are writable.
RUN groupadd -r -g 999 app \
 && useradd -m --no-log-init -r -u 999 -g app app \
 && mkdir -p /app/logs \
 && chown -R app:app /app/data/rag /app/logs
USER app

EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"

CMD ["uvicorn", "--factory", "src.service.app:create_app", "--host", "0.0.0.0", "--port", "8000"]

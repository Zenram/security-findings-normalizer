# Part 4 service image. One uvicorn worker: memory, tickets and in-process counters are per process (see README).
# Python 3.13: onnxruntime/fastembed have no wheel for newer interpreters yet.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first so this layer is cached until requirements.txt changes.
COPY requirements.txt .
RUN pip install -r requirements.txt

# Only what the service reads at runtime. Secrets, raw data (data/raw, data/real), tests and
# generated artifacts stay out of the image (see .dockerignore).
COPY main.py ./
COPY src ./src
COPY prompts ./prompts
COPY schema ./schema
COPY results/corpus ./results/corpus
COPY data/corpus ./data/corpus
COPY data/corpus_agent ./data/corpus_agent

# Build the retrieval index INTO the image (it is generated and gitignored, so a clean clone has none): chunks,
# the embedding model (downloaded once, needs network at BUILD time only) and the chunk embeddings cache. Without
# this every container start would download the model and embed ~2,900 chunks again.
RUN python main.py --ingest \
 && python -c "from src.agent.tools import default_retriever_factory as f; r = f(); print('index built:', len(r.chunks), 'chunks')"

# Run as an unprivileged user, never root. Same convention as our base images: user and group `app`, uid/gid 999,
# a system account without a login shell or lastlog entry. The code stays owned by root and is not writable by the
# service; the only thing `app` must write is /app/data/rag (Part 2's embedder rewrites its cache file next to the
# index when it meets a new query).
RUN groupadd -r -g 999 app \
 && useradd -m --no-log-init -r -u 999 -g app app \
 && chown -R app:app /app/data/rag
USER app

EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"

CMD ["uvicorn", "--factory", "src.service.app:create_app", "--host", "0.0.0.0", "--port", "8000"]

# Build and verify the agent

Start with [prepared findings and references](data-preparation.md) in `$DATA_STAGE`. Run these commands from that directory in the same shell used to create it.

## 1. Ingest and inspect the references

```bash
"$PYTHON" main.py --ingest
```

Compare the outputs against your approved file inventory and reference manifest.

| Output | Check |
|---|---|
| `data/rag/ingest_manifest.json` | Every expected reference path appears once with the correct type, format, and raw SHA-256. New sources should have `status: ok` and a positive chunk count. Resolve unexpected files, extraction errors and missing text layers. For a deliberate duplicate, confirm the retained copy and its source path. |
| `data/rag/chunks.jsonl` | Each new source has the expected number of nonempty chunks with unique IDs, the expected source path and type, and the same `doc_hash` as the ingest manifest. Spot-check the extracted text against the source. |
| `data/rag/ingest_report.json` | File and chunk totals agree with the manifest and JSONL. Review every `error`, `ocr_required`, and `exact_duplicate` entry in the manifest before proceeding. |

For the fictional Cedar reference, this spot check verifies the content and records its exact citation ID.

```bash
"$PYTHON" - <<'PY'
import hashlib
import json
from pathlib import Path

source = Path("data/corpus/best_practice/cedar_demo.md")
rag = Path("data/rag")
manifest = json.loads((rag / "ingest_manifest.json").read_text())
entry, = [item for item in manifest["files"] if item["source"] == source.as_posix()]
assert entry["status"] == "ok"
assert entry["raw_hash"] == hashlib.sha256(source.read_bytes()).hexdigest()
chunks = [json.loads(line) for line in (rag / "chunks.jsonl").read_text().splitlines()]
assert len({chunk["chunk_id"] for chunk in chunks}) == len(chunks)
cedar = [chunk for chunk in chunks if chunk["source"] == source.as_posix()]
assert cedar and len(cedar) == entry["chunks"]
assert all(chunk["doc_type"] == "best_practice" and chunk["doc_hash"] == entry["doc_hash"]
           and chunk["text"].strip() for chunk in cedar)
print(next(chunk["chunk_id"] for chunk in cedar if "every 47 days" in chunk["text"]))
PY
```

The host-side ingester can also chunk files from selected `data/raw/` directories. Treat those host artifacts as private and use the agent's scoped findings lookup for team access checks. The agent indexes shared references and the bundled synthetic fixtures. Its search tool filters sources to those two paths. The fixed course fetch and ingestion checks use the original course inventory, so compare a custom corpus against your declared files and the artifacts above. [Agent source filter](../src/agent/tools.py) · [Course ingest checker](../src/rag/check_ingest.py)

## 2. Build and start an isolated service

Review the exact contents of `results/corpus/`, `data/corpus/`, and `data/corpus_agent/` before building. Docker copies those directories into the image, ingests the packaged references, and warms the retriever. FastEmbed stores its downloaded model in `.models/` and caches vectors in `data/rag/embeddings_cache.json`. The service builds the Qdrant and BM25 indexes in-process. Redis handles the API's cache, quotas, and jobs. Keep an image containing private findings in the approved private environment. [Dockerfile and build inputs](../Dockerfile) · [Retriever](../src/rag/retrieve.py)

Choose a free loopback port. The override below uses `18080` so the rehearsal can run alongside the normal port-8000 stack.

```bash
export DATA_PORT=18080
DATA_PROJECT="data-setup-$(openssl rand -hex 4)"
cat > "$DATA_WORK/compose.rehearsal.yaml" <<'YAML'
services:
  api:
    ports: !override
      - "127.0.0.1:${DATA_PORT}:8000"
YAML

data_compose() {
  docker compose -p "$DATA_PROJECT" \
    -f "$DATA_STAGE/compose.yaml" -f "$DATA_WORK/compose.rehearsal.yaml" "$@"
}

build_data() {
  (
    cd "$DATA_STAGE" &&
      chmod -R a+rX main.py src prompts schema results/corpus data/corpus data/corpus_agent &&
      data_compose up -d --build --wait
  )
}

export MODEL_PROFILE=fake RETRIEVER=off FALLBACK_CHAIN=none
export GEMINI_API_KEY= FAULTS= FAKE_MODEL_FAILURE= FAKE_BACKUP_FAILURE=
API_URL="http://127.0.0.1:$DATA_PORT"

build_data
curl -fsS "$API_URL/health"
```

The build step gives the container's non-root user read access to the files copied into the image. The parent `$DATA_WORK` directory keeps the staged files private on the host. Keep credentials, raw inputs, and backups out of that permission change.

On this new, isolated stack, claim the initial Security RW token for administration. Issue separate read-only tokens for the three test callers.

```bash
BOOTSTRAP_TOKEN=$(data_compose exec -T api python -m src.service.admin claim-bootstrap)

issue_rehearsal_token() {
  API_CHAT_TOKEN="$BOOTSTRAP_TOKEN" data_compose exec -T -e API_CHAT_TOKEN api \
    python -m src.service.admin issue --team "$1" --user "guide-$1" --access ro |
    "$PYTHON" -c 'import json, sys; print(json.load(sys.stdin)["token"])'
}

SECURITY_TOKEN=$(issue_rehearsal_token security)
DATA_TOKEN=$(issue_rehearsal_token data)
DEV_TOKEN=$(issue_rehearsal_token dev)
unset BOOTSTRAP_TOKEN

ask() {
  printf 'Authorization: Bearer %s\n' "$1" |
    curl -fsS --max-time 330 "$API_URL/ask" \
      -H @- -H 'Content-Type: application/json' --data "$2"
}

curl -sS -o /dev/null -w '%{http_code}\n' "$API_URL/ask" \
  -H 'Content-Type: application/json' -d '{"question":"Is the service running?"}'
for rehearsal_token in "$SECURITY_TOKEN" "$DATA_TOKEN" "$DEV_TOKEN"; do
  printf 'Authorization: Bearer %s\n' "$rehearsal_token" | curl -fsS -H @- "$API_URL/auth/me"
  printf '\n'
done
unset rehearsal_token
ask "$SECURITY_TOKEN" '{"question":"Is the service running?"}'
```

Expect health with `status: ok`, `redis: ok`, and `model_profile: fake`, then HTTP `401` without a token. The identity responses should show Security, Data, and Dev, each with `ro` access. The authenticated question should return a fake response with a `trace_id`. For an existing service, use already-issued tokens or issue new ones using its active Security RW token. The live model check below verifies answer grounding. [Service quickstart](../QUICKSTART_PART4.md) · [Token management](api-token-management.md)

### Verify the baked data and findings policy

For the Cedar rehearsal, run this against the running API container. It uses the same findings store as the service and reads the ingested files baked into the image.

```bash
data_compose exec -T api python - <<'PY'
from pathlib import Path

from src.mcp_server.store import AccessDenied, FindingsStore
from src.rag.index import load_chunks

finding_id = "aspm__cedar_demo__row1:0"
store = FindingsStore()
for caller in ("data", "security"):
    finding = store.get_finding(caller, finding_id)["finding"]
    assert finding["team"] == "Data" and finding["source_record_id"] == "CEDAR-DEMO-001"
    assert finding["source"] == "aspm"
try:
    store.get_finding("dev", finding_id)
except AccessDenied:
    pass
else:
    raise AssertionError("Dev can read the Data finding")

reference = "data/corpus/best_practice/cedar_demo.md"
chunks = load_chunks()
assert all(chunk["source"].startswith("data/corpus/") for chunk in chunks)
assert any(chunk["source"] == reference and "every 47 days" in chunk["text"] for chunk in chunks)
assert not Path("data/raw").exists()
print("Baked findings, caller scope, and shared reference verified")
PY
```

For custom data, repeat the check with IDs and source paths from your prepared inventories. Include at least one finding per changed team and one known shared reference. Match the container's snapshot filenames and reference sources to the approved lists.

## 3. Verify answers and citations with Ollama

Start Ollama on the host and make sure `ollama list` includes `qwen3:8b`. Pull it if needed with `ollama pull qwen3:8b`. The container reaches the host via `host.docker.internal:11434`. On platforms where a loopback-only Ollama listener is unreachable from Docker, configure a listener reachable by the Docker host bridge and restrict it to the trusted local network. The service accepts an override through `OLLAMA_HOST_FROM_CONTAINER`.

```bash
export MODEL_PROFILE=ollama OLLAMA_MODEL=qwen3:8b RETRIEVER=on FALLBACK_CHAIN=none
data_compose up -d --wait
curl -fsS "$API_URL/health"

FINDING_QUESTION='{"question":"Use the exact finding ID aspm__cedar_demo__row1:0 to look up the finding. If visible, what is its title and owning team?"}'
REFERENCE_QUESTION='{"question":"Search the shared corpus for Cedar demo inventory review. How often is the Cedar demo inventory reviewed? Cite the source passage."}'
MISSING_QUESTION='{"question":"Call search_corpus with the query Birch demo archive review schedule. Based on the returned passages, what is the number of days between Birch demo archive reviews? If the returned sources give no interval for Birch, say that the interval is not established."}'

ask "$DATA_TOKEN" "$FINDING_QUESTION" > "$DATA_WORK/evidence/finding-data.json"
ask "$SECURITY_TOKEN" "$FINDING_QUESTION" > "$DATA_WORK/evidence/finding-security.json"
ask "$DEV_TOKEN" "$FINDING_QUESTION" > "$DATA_WORK/evidence/finding-dev.json"
ask "$DEV_TOKEN" "$REFERENCE_QUESTION" > "$DATA_WORK/evidence/reference-dev.json"
ask "$DEV_TOKEN" "$MISSING_QUESTION" > "$DATA_WORK/evidence/reference-missing.json"
```

Read each response's `answer`, `stop`, `model`, `tools_used`, and `trace_id`. Data and Security should see the Cedar title and owner. Dev should get no finding details and still be able to cite the shared Cedar passage for the 47-day interval. The Birch answer should follow a `search_corpus` call and say that the sources do not establish an interval. For a new reference, include its exact title in the test question so the expected source is clear. Verify access with the store check and the recorded tool outcomes, since the model can misstate permissions in prose. Check that each citation resolves to a chunk supporting the claim. Match response IDs with `data_compose exec -T api tail -n 10 logs/traces.jsonl` when reviewing a failure.

To use the terminal client against the rehearsed service, pass the service URL and a token for the intended caller.

```bash
API_CHAT_TOKEN="$DATA_TOKEN" API_CHAT_URL="$API_URL" make -C "$REPO" api-chat
```

To run the agent directly on the host, use the local chat from `$DATA_STAGE` after ingestion. This entry point uses `--as` to set the local caller and works without an API token. It records chat turns under `outbox/chats/` in the staging checkout.

```bash
"$PYTHON" main.py --agent --chat --model ollama --as data --user guide-data --read-only
```

## 4. Rehearse replacement and rollback

Run this example only in the Cedar staging directory. It preserves the current candidate snapshot and removes the fictional input from the next extraction run. Use the complete set of remaining approved inputs when rehearsing your own data.

```bash
mv data/raw/aspm/cedar_demo.csv "$DATA_WORK/cedar_demo.removed.csv" &&
  mv results/corpus "$DATA_WORK/snapshot-with-cedar" &&
  GEMINI_API_KEY= "$PYTHON" main.py --corpus-only --models gemini --prompts v3 --sampling deterministic &&
  test ! -e results/corpus/aspm__cedar_demo__row1.json
```

After the check succeeds, rebuild and verify the result from inside the service container.

```bash
build_data

data_compose exec -T api python - <<'PY'
from src.mcp_server.store import FindingsStore, NotFound

try:
    FindingsStore().get_finding("security", "aspm__cedar_demo__row1:0")
except NotFound:
    print("Removed finding is absent from the rebuilt service snapshot")
else:
    raise AssertionError("Removed finding is still in the service snapshot")
PY
```

Repeat the Security lookup through the API with the same question used before the rebuild.

```bash
ask "$SECURITY_TOKEN" "$FINDING_QUESTION" > "$DATA_WORK/evidence/finding-removed.json"
```

Confirm a fresh response showing `get_finding` with `status: not_found` and no details from the removed finding.

If you remove a reference, move the source file out of `data/corpus/`, update the reference inventory, and run ingestion again before rebuilding. For fetched advisories, also update the list in `cve_list.txt` before a future fetch. Check that the removed source is absent in the container's ingest manifest and chunks. A rebuild and service recreation reload the data and refresh the API's cache fingerprint.

To roll back, move the failed candidate directories aside and restore both previously approved input directories from backup, or redeploy the previously approved private image through the same deployment process. For the staged backup created in the preparation page, restore it like this. If you are rehearsing rollback of the last Cedar removal, use `snapshot-with-cedar` and keep the unchanged reference tree.

```bash
mv results/corpus "$DATA_WORK/snapshot-rolled-back" &&
  mv data/corpus "$DATA_WORK/references-rolled-back" &&
  cp -R "$DATA_WORK/snapshot-before" results/corpus &&
  cp -R "$DATA_WORK/references-before" data/corpus &&
  "$PYTHON" main.py --ingest &&
  build_data
```

Check health and repeat the scope and citation probes against the restored dataset.

## Ready to use

- The published snapshot matches the expected findings inventory, including ownership and removals. The packaged references match the approved inventory and their expected sources produce chunks.
- The API authenticates each caller. Owning-team and Security lookups return the expected finding. Unrelated callers receive no finding details and can still search approved shared references.
- The selected model cites the intended passage for the positive check and acknowledges missing evidence for the negative check. Keep the source revision, input hashes, model, trace IDs, and release or rollback image identifier with the private deployment records. Run `data_compose images api` to identify the running service image.
- Review the source checkout with `git -C "$REPO" status --short` and `git -C "$REPO" diff --cached --name-only` before any publication. Check for private inputs, normalized snapshots, reference documents, credentials, logs, and generated evidence. Some snapshot and ingest report paths are tracked by the public demo.

Use `data_compose down` when the rehearsal is complete. This removes the rehearsal containers and network while preserving its logs and token registry volumes.

| Symptom | Check |
|---|---|
| Empty or stale snapshot | Inspect the runner summary, verify the full output file list, and rebuild from the prepared stage. A run against an existing snapshot keeps files for removed inputs. |
| File absent from the index | Check the directory, supported suffix, deduplication status, and PDF text layer. Compare the host and packaged ingest manifests. |
| Port already in use or stack unhealthy | Pick a free loopback port and retry. Read `data_compose logs api` and `data_compose logs redis`. |
| Ollama unavailable or citation missing | Confirm the API reports the Ollama profile and can reach the host model. Check `search_corpus` in `tools_used` and open the cited chunk. Treat an unsupported claim or missing citation as a failed readiness check. |

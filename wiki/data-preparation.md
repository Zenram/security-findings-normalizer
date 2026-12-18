# Prepare findings and reference data

Run the commands from the disposable staging checkout created in the [data setup guide](README.md#set-up-your-data-for-the-agent). Keep original exports, backups, and inventories in approved private storage. A sanitized copy can still contain restricted evidence, so confirm where the copy, generated snapshot, and built image may be stored or shared.

## 1. Stage and normalize findings

Findings describe your organization's assets and issues. The agent reads them from `results/corpus/` through a store that scopes each lookup to the caller. Record the planned input paths, expected source record identifiers and owners, and any records you intend to retire before running extraction.

| Input | Where to put the sanitized copy | How the loader processes it |
| --- | --- | --- |
| Team report | `data/raw/team_reports/*.txt`, UTF-8 | One input per file. The extraction model handles the report. Keep the source's asset, status, and ownership evidence. |
| Existing LinPEAS output | `data/raw/oss_scanner/linpeas/*.txt`, UTF-8 plain text | One input per file. The extraction model handles the report. Save terminal output as text and keep the LinPEAS banner, relevant evidence, and wording about potential impact. |
| Ox ASPM export | `data/raw/aspm/*.csv`, UTF-8 without a byte-order mark | One input per nonblank data row. Keep comma separators, the export headers on the first row, and populated `Application` and `Issue ID` or `Issue Name` fields. A recognized, standalone Ox record goes through the deterministic parser. |

The findings loader reads files directly in the three directories above. It uses content signatures to route them. A CSV with unrelated headings can fall through to the model. Preserve Ox column names such as `Severity`, `Issue Description`, `Vulnerabilities`, and `Resolved Issue Date` when present. In `Application`, a value like `Data / example-app` carries the explicit owner. Keep important Ox field values on a single line because the parser reads the converted record line by line. [Corpus loader](../src/corpus.py) · [Routing](../src/routing.py) · [Ox parser](../src/parsers/aspm_parser.py)

| Other report location | Current behavior |
| --- | --- |
| `data/raw/oss_scanner/` and additional subdirectories | The findings loader only opens its configured LinPEAS subdirectory. Additional scanner folders need a supported loader and format mapping. |
| `data/raw/oss_scanner/trivy/` and `data/raw/oss_scanner/kubescape/` | These paths hold scanner material for the project. Files here are outside the current findings loader and reference ingestion registry. |
| `data/raw/cnapp/*.csv` (Orca) | Host-side reference ingestion can chunk the CSV for Part 2 exercises. Scoped findings extraction and the agent's shared search exclude this path. |

Ask the maintainer to confirm a new source's report format, field mapping, and ownership rules before incorporating it into the deployed findings snapshot. [Ingestion source registry](../src/rag/ingest.py) · [Agent source filter](../src/agent/tools.py)

### Choose how to stage the snapshot

Choose a workflow before creating raw inputs. The staging checkout starts from the committed snapshot. For an existing custom deployment, first obtain the current approved snapshot and reference tree from that release and use those as your starting copies. Keep their release revision or image tag with the backups.

- **Append.** For a fresh stage with the intended starting snapshot in place, copy it to `"$DATA_WORK/snapshot-before"` using `cp -R results/corpus "$DATA_WORK/snapshot-before"`. Stage only the approved additions. Use distinct file stems for new inputs and check for duplicate source records. Existing snapshots with the same generated document ID are overwritten. Renaming a source or changing Ox CSV row positions can change IDs and leave old results behind.
- **Replace or remove.** Move the current snapshot aside and create an empty directory. Stage the complete desired source set, including any records you want to retain. Reusing a populated snapshot directory leaves old output files in place even when you remove the input. An intentionally empty replacement still needs the directory for the image build.

  ```sh
  mv results/corpus "$DATA_WORK/snapshot-before"
  mkdir -p results/corpus
  ```

Use a fresh `DATA_WORK` per preparation so `snapshot-before` is unused. If only references are changing, leave the current snapshot in place and copy it to `"$DATA_WORK/snapshot-before"` for rollback.

### Copy the approved raw inputs into staging

The source checkout's `$REPO/data/raw/` is Git-ignored, so the staging archive starts without those files. Create the matching directories under `$DATA_STAGE` and copy the approved sanitized files from the checkout or your private export location into them. For an append, copy only the additions. For a replacement, copy every input that should be represented in the new snapshot.

```sh
mkdir -p data/raw/team_reports data/raw/oss_scanner/linpeas data/raw/aspm
```

Extraction turns those files into the scoped `results/corpus/` JSON snapshot. The Docker build packages that snapshot and excludes `data/raw/` from its build context. [Dockerfile](../Dockerfile) · [Docker exclusions](../.dockerignore)

### Rehearse with one fictional finding

Use the replacement workflow for a one-record rehearsal. Skip this fixture when preparing real data.

```sh
mkdir -p data/raw/aspm
cat > data/raw/aspm/cedar_demo.csv <<'CSV'
Application,Issue ID,Issue Name,Issue Description,Severity,Policy
Data / cedar-demo,CEDAR-DEMO-001,Review Cedar demo dependency inventory,Fictional finding for the data setup rehearsal,Medium,Dependencies
CSV

GEMINI_API_KEY= "$PYTHON" main.py --corpus-only --models gemini --prompts v3 --sampling deterministic
```

With an explicitly empty key, the runner reports that Gemini is unavailable and the fixture proceeds through the local parser. Expect `results/corpus/aspm__cedar_demo__row1.json` with `status: ok`, `route: parser`, and one finding with source `aspm`, source record ID `CEDAR-DEMO-001`, owner `Data`, and finding ID `aspm__cedar_demo__row1:0`.

For real runs that contain team reports or LinPEAS outputs, start local Ollama and check `ollama list`. If you use the project's default model and it is missing, run `ollama pull qwen3:8b`. Run extraction with the model, extraction prompt version, and sampling settings specified explicitly.

```sh
OLLAMA_HOST=http://localhost:11434 OLLAMA_MODEL=qwen3:8b \
  "$PYTHON" main.py --corpus-only --models ollama --prompts v3 --sampling deterministic
```

### Review the snapshot

The runner writes one JSON result per input and a separate `results/corpus_summary.json` for the current invocation. On append, that summary covers the new inputs, while `results/corpus/` contains the full snapshot. The runtime loads only `ok` results. The runner can finish while individual inputs are marked `failed`, so inspect the artifacts before continuing. [Snapshot writer](../src/runner.py) · [Finding schema](../schema/finding.py) · [Scoped store](../src/mcp_server/store.py)

```sh
"$PYTHON" -m json.tool results/corpus_summary.json
find results/corpus -maxdepth 1 -type f -name '*.json' -print | LC_ALL=C sort
```

- Compare the complete output file list with your intended snapshot. Account for retained and new files on append. On replacement, confirm every retired ID is absent. Check nonblank Ox row counts and filenames if expected results are missing.
- Open each new or changed result. Resolve failed extractions and investigate unexpected empty results. Check the route, record count, finding IDs (`<doc_id>:<zero-based finding index>`), source and origin, severity, status, and ownership against the sanitized input. Verify that source evidence and asset details are safe for the deployment.
- Use `Data`, `Dev`, or `DevOps` for team ownership. The store scopes matches to the corresponding caller team. Untagged and unmatched owners are visible only to Security. Review unknown ownership instead of guessing it.
- Keep site-specific snapshots, run summaries, and raw inputs out of public commits. The repository tracks bundled demo snapshots, so ignored raw files do not prevent accidental publication of replaced snapshots. Leave the hand-labeled evaluation set in `data/golden/` for evaluation. [Data layout](../data/README.md)

## 2. Stage the shared reference corpus

Every caller team can search approved references. Keep restricted finding evidence in the scoped snapshot. Review the full document, including any text layer, before approving a reference for all teams and for the intended image distribution.

| Material | Where it goes | How to prepare it |
| --- | --- | --- |
| Standards and frameworks | `data/corpus/standard/` | Save the approved edition as a text-bearing `.pdf`, `.html` or `.htm`, `.md`, or plain-text `.txt` file. |
| Guidance, policies, and playbooks | `data/corpus/best_practice/` | Use the same supported formats. Prefer descriptive filenames and section headings. |
| CVE advisories | `data/corpus/cve/` | Put the advisory in a direct child named `CVE-YYYY-NNNN.md`, using the actual CVE ID. Record its publisher and source URL. |

Put sources directly in their directories. Before ingestion, check that a PDF's text layer contains readable text. For an image-only scan, obtain an official text copy or use approved OCR locally and spot-check the extracted text. Check that HTML files contain the actual article rather than a login page or download error. `data/corpus_agent/` holds separately manifested synthetic fixtures loaded by the agent. Use `data/corpus/` for new shared references. [Ingestion source registry](../src/rag/ingest.py) · [Agent corpus](../src/agent/corpus_agent.py)

### Choose how to stage references

If only findings are changing, copy the current references to `"$DATA_WORK/references-before"` for rollback and continue to verification. Otherwise choose one of the following workflows.

- **Append.** Before changes, run `cp -R data/corpus "$DATA_WORK/references-before"`. Add the approved files with distinct filenames. Record any new version that supersedes an existing file and remove the older version from the active tree if it should no longer be searchable.
- **Replace.** To build an approved collection from an empty directory, run the following in a fresh stage. Copy in the full approved set, including any retained documents.

  ```sh
  mv data/corpus "$DATA_WORK/references-before"
  mkdir -p data/corpus/standard data/corpus/best_practice data/corpus/cve
  ```

### Acquire and record reference files

The checkout includes the course references. To verify that untouched set, run `"$PYTHON" scripts/fetch_corpus.py --verify`. The fetcher also restores missing files from its fixed catalog. Its two local standards must already be present or available under `data/raw/standarts/`. [Corpus fetcher](../scripts/fetch_corpus.py)

To add NVD advisories to the bundled corpus, add the CVE IDs to `data/corpus/cve_list.txt`, one ID per line, then run this before adding manual reference files.

```sh
"$PYTHON" scripts/fetch_corpus.py
```

The script fetches missing IDs from NVD, renders one Markdown file per ID in `data/corpus/cve/`, and updates `data/corpus/manifest.json`. It then runs the fixed course checks, which can report an error when the advisory count changes. Confirm that the expected Markdown files and manifest entries were written before validating your custom corpus on the next page. To retire an advisory, remove both its ID from the list and its Markdown file from staging. Ingestion reads the files on disk.

For a fully custom collection, acquire the desired advisory text from approved sources and save it as Markdown. The bundled fetcher would also try to populate its fixed catalog.

For manually acquired material, download or export the approved edition into staging. Keep a reference inventory such as `"$DATA_WORK/reference-sources.tsv"` outside the image build context. Record these fields for each document.

- Path relative to the staging root and type (`standard`, `best_practice`, or `cve`).
- Source URL or original source for locally authored material, edition or version, and acquisition date.
- License or reuse terms, plus who approved the intended audience and distribution.
- SHA-256 of the final staged bytes. Recalculate it after any conversion or edit.

Keep the provenance from the bundled manifest for any retained course sources. For each added source, compare its recorded hash with the ingest manifest's `raw_hash`. The course fetch manifest records the fixed catalogue. The operator inventory tracks the set you actually approve to deploy.

### Rehearse with one fictional reference

Use the append workflow to keep the bundled references during this rehearsal.

```sh
mkdir -p data/corpus/best_practice
cat > data/corpus/best_practice/cedar_demo.md <<'MD'
# Cedar demo inventory review

The fictional Cedar demo requires an inventory review every 47 days. The Data team records each review in the Cedar register. This synthetic reference is for the data setup rehearsal.
MD

"$PYTHON" - <<'PY'
from hashlib import sha256
from pathlib import Path

path = Path("data/corpus/best_practice/cedar_demo.md")
print(sha256(path.read_bytes()).hexdigest(), path)
PY
```

Record the printed digest, local origin, version, and acquisition date in the reference inventory, together with the intended all-team rehearsal audience.

[Continue to ingestion, deployment, and verification](run-and-verify.md).

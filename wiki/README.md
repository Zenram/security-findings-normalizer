# Service wiki

| If you need to | Read |
|---|---|
| Replace or extend the findings and reference datasets | [Set up your data for the agent](#set-up-your-data-for-the-agent) |
| Ask questions from a terminal against the running service | [API terminal chat quickstart](api-chat-quickstart.md) |
| Claim the initial token, issue credentials, rotate them, or revoke them | [Service API token management](api-token-management.md) |
| Run Docker, choose a model profile, or inspect service logs and metrics | [Part 4 service quickstart](../QUICKSTART_PART4.md) |
| Start the local agent chat | [Part 3 agent quickstart](../QUICKSTART_PART3.md) |

The service uses one API worker with Redis and a local token registry. For a local smoke test, use the `fake` profile and the bundled sample data. [Repository walkthrough](../README.md)

## Set up your data for the agent

Use this guide to replace the bundled datasets or add your own findings and references. Start in a private staging directory, validate what the agent will see, then build and verify the service.

| Data | What the agent reads | Who can see it |
|---|---|---|
| Findings from team reports and scanner exports | Normalized JSON under `results/corpus/` | Security sees all findings. Data, Dev, and DevOps each see their own team's findings. |
| Advisories, standards, and guidance | Search chunks built from `data/corpus/`, alongside the project's synthetic agent fixtures | Every caller team can search the shared references. |

### Prerequisites

- A checkout of the revision you plan to build, Git, Python 3.13, and a Bash or Zsh shell.
- Docker and Docker Compose for the service. The first build needs internet access for dependencies and the embedding model. The rehearsal uses an alternate localhost port and a Compose version that supports the `!override` tag.
- A local Ollama server with `qwen3:8b` for model-based extraction and the grounded rehearsal. The synthetic Ox extraction and the fake-profile HTTP smoke test need no model server.
- Sanitized copies of supported exports and approval to share each reference with all caller teams. Use the fictional examples in this guide for the first run.

If you do not have a checkout yet, clone [the repository](https://github.com/Zenram/security-findings-normalizer) and check out the revision containing this guide.

### Create a private staging directory

From the checkout, run the following in a dedicated shell. Keep that shell open for the rest of the guide.

```bash
REPO=$(git rev-parse --show-toplevel)
test -x "$REPO/.venv/bin/python" || python3.13 -m venv "$REPO/.venv"
PYTHON="$REPO/.venv/bin/python"
"$PYTHON" -m pip install -r "$REPO/requirements.txt"

umask 077
DATA_WORK=$(mktemp -d "${TMPDIR:-/tmp}/normalizer-data.XXXXXXXX")
DATA_STAGE="$DATA_WORK/stage"
mkdir "$DATA_STAGE" "$DATA_WORK/evidence"
git -C "$REPO" rev-parse HEAD > "$DATA_WORK/source-revision.txt"
git -C "$REPO" archive HEAD | tar -x -C "$DATA_STAGE"
cd "$DATA_STAGE"
```

The archive starts with the files committed at the recorded revision. If you are extending or replacing a custom deployment, use its last approved snapshot and reference directory as your starting copies. Obtain them from your deployment records or copy the two directories from the previously approved API container. For the command below, set `PRIOR_API_CONTAINER` to that container's name or ID.

```bash
docker cp "${PRIOR_API_CONTAINER:?set the approved API container}:/app/results/corpus" "$DATA_WORK/prior-snapshot" &&
  docker cp "$PRIOR_API_CONTAINER:/app/data/corpus" "$DATA_WORK/prior-references" &&
  mv results/corpus "$DATA_WORK/bundled-snapshot" &&
  mv data/corpus "$DATA_WORK/bundled-references" &&
  mv "$DATA_WORK/prior-snapshot" results/corpus &&
  mv "$DATA_WORK/prior-references" data/corpus
```

Keep original exports, local manifests, rollback copies, credentials, and test evidence private and outside the Docker build context. Leave `data/golden/` and the saved evaluation results in the source checkout for historical comparisons.

1. [Prepare findings and references](data-preparation.md). Choose append or replace for each dataset, normalize the findings, and record the approved reference files.
2. [Build and verify the agent](run-and-verify.md). Ingest the references, build and start the stack, verify scope and citations, and exercise replacement and rollback.

The host-based agent chat runs with a local caller setting. The API terminal chat connects to a running service and reads its caller from a bearer token. [Local agent quickstart](../QUICKSTART_PART3.md) · [API terminal chat quickstart](api-chat-quickstart.md)

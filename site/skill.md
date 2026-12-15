---
name: sursumai
description: Run open models on this machine with SursumAI, the local model server: deploy a model from Hugging Face, watch it come up, read why it failed, chat with it, put several behind a router, make API keys, and call it from code through its OpenAI-compatible API. Use when the user asks to deploy, serve, run, test, benchmark, route or remove a local model, or mentions SursumAI, `sursumai`, localhost:3000 or localhost:8001.
---

# SursumAI

SursumAI runs open models on the user's own machine (and, with Pro, on their
servers and rented GPUs) behind one OpenAI-compatible API. You drive it with
the `sursumai` command; everything it does is also visible in the dashboard at
`http://localhost:3000`, so the user can watch you work.

## Before anything

1. `sursumai status` — are the three services up? If not, run `sursumai`
   (no arguments) to start them. Never use port 8000 for anything.
2. `sursumai whoami` — logged in? If it says "not logged in", **ask the user to
   run `sursumai login` themselves**. Never type, store or echo their password.
3. `sursumai machine` — what this machine has (NVIDIA GPU and VRAM, Docker,
   vLLM) and which runtime it will use.

Every listing command takes `--json`; prefer it when you need to read fields.

## Deploying a model

**A deploy downloads gigabytes and fills GPU or system memory. Confirm with the
user before every deploy** (model, size if you know it, which machine), unless
they named that exact model in this request. A laptop running a model it cannot
hold slows to a crawl or kills the server.

Check first that it fits:

```bash
sursumai machine --model Qwen/Qwen3-8B
```

Then deploy. Model ids are Hugging Face ids, `org/name`:

```bash
sursumai deploy Qwen/Qwen3-8B                         # vLLM on an NVIDIA GPU
sursumai deploy unsloth/Qwen3-8B-GGUF:Q4_K_M          # llama.cpp, a chosen quant
sursumai deploy unsloth/Qwen3-8B-GGUF --max-model-len 8192 --name chat
```

- The runtime is picked for you: a repo with `GGUF` in the name runs on
  llama.cpp, anything else on vLLM. `--runtime llama|vllm` forces it. vLLM
  needs NVIDIA plus Docker (or vLLM installed); GGUF runs anywhere, Mac included.
- `:Q4_K_M` picks a GGUF quantization; without it a sensible default is chosen.
  Smaller quant = less memory, a little less quality. vLLM refuses the suffix.
- `--max-model-len` is the context window in tokens. The default (300) is tiny:
  set 4096–32768 for real work. Several conversations at once share it.
- Optional, leave unset unless asked: `--thinking off|low|medium|xhigh`
  (reasoning models), `--mtp` (faster replies on models with an MTP layer:
  Qwen3.5+, DeepSeek, GLM — refused with a sentence where it cannot work),
  `--parallel N`, `--kv-cache q8_0|q4_0` (less memory), `--gpu-memory 0.9`
  (vLLM's share of the GPU), `--temperature`.
- `--machine <id>` deploys to another machine (Pro); the ids are on the
  dashboard's Machines page.

`sursumai deploy` waits and prints each stage (`checking` → `provisioning` →
`healthy`). A first deploy spends most of its time downloading; that is normal.
Use `--no-wait` to return right away and poll `sursumai list`.

## When something goes wrong

```bash
sursumai list                  # status of every deploy, with its id
sursumai events <id>           # every status change, with the reason
sursumai logs <id> --tail 200  # the runtime's own output
```

Ids can be shortened to any unique prefix, like git. A `failed` deploy carries
a one-line reason in `list` and `events` written for humans ("needs more memory
than this GPU has", "llama.cpp older than this model"). Read it before the
logs, and pass it on to the user in those words. Common fixes: a smaller quant
or model, a lower `--max-model-len`, `--kv-cache q8_0`, or the other runtime.

## Testing a model

```bash
sursumai chat <id> "Reply with one word: ready"
sursumai chat router "Summarize this in one line: ..."     # through a router
```

For anything beyond a one-liner (streaming, JSON output, images, timing), call
the API from code — see below.

## Routers (pools)

A router puts two or more deploys behind one name and picks one per message:

```bash
sursumai pool create assistant --models <small-id>,<large-id> --mode escalation
sursumai pools
sursumai pool delete <pool-id>
```

Order matters: cheapest first, strongest last. Modes: `escalation` (a judge
sends hard questions to the strong model), `classifier` (the judge picks one
of N), `advisor`, `stage` (keyword rules, no judge), `round_robin`.

## Calling it from code

One base URL for everything: `http://localhost:8001/v1` (OpenAI-compatible).
The `model` field chooses who answers: the model's Hugging Face id
(`Qwen/Qwen3-8B`), a deploy's id, a router's name, or `router` for the default
router. The `--name` of a deploy is only a label in the dashboard. `GET
/v1/models` lists what you can call.

Code needs an account key (`sk-sursum-…`):

```bash
sursumai keys --create my-script     # shown once; tell the user to store it
sursumai keys                        # list
sursumai keys --revoke <key-id>
```

Treat the key as a secret: put it in an environment variable or the user's
`.env`, never in a file you commit, a log, or your reply beyond the one time
you hand it over.

```python
from openai import OpenAI
client = OpenAI(base_url="http://localhost:8001/v1", api_key=os.environ["SURSUMAI_API_KEY"])
r = client.chat.completions.create(model="Qwen/Qwen3-8B",
                                   messages=[{"role": "user", "content": "Hello"}])
```

- Streaming, `response_format` (JSON schema), `stop`, `seed`, `top_p`, images
  (`image_url` with a base64 data URL, on vision models) all pass through.
- No thinking for one request: `extra_body={"chat_template_kwargs": {"enable_thinking": False}}`.
- Errors come back as `error.message` in plain words: 404 lists the models that
  exist, 422 means the model is not ready yet (its status is in the message).
- The account key only works on `/v1`. Managing deploys (`/deploys`, `/pools`,
  `/api-keys`) uses the login session, which is what the CLI does for you.

## Removing

```bash
sursumai destroy <id> --yes
```

Destroying stops the model and frees its memory; the downloaded weights stay
cached, so deploying the same model again is fast. Confirm with the user before
destroying a deploy you did not create in this session.

## Keeping it running

- `sursumai restart` / `sursumai stop` — the three services.
- `sursumai service install` — start on boot and restart after crashes.
- `sursumai update --yes` — newest release (`--version vX.Y.Z` for a given one).
  Ask before updating: it restarts the services, and running models stop
  answering for a moment.

## Rules

- Ask before: deploying, destroying something you did not create, updating,
  uninstalling, installing vLLM (`POST /meta/runtimes/vllm`, ~8 GB).
- Never ask for, type or print the user's SursumAI password or Hugging Face
  token. Login is `sursumai login`, run by the user.
- Never set `SURSUMAI_BIND=0.0.0.0` unless the user asks to expose the server on
  the network, and tell them what that exposes.
- Report what you see. If a deploy failed, say it failed and why; do not retry
  the same thing in a loop. Two failures on the same model: stop and ask.

# img-gen-api

OpenAI-compatible image generation API backed by an **authenticated Gemini web
session** (no Gemini API key). FastAPI + Uvicorn, Docker ready.

```
POST /v1/images/generations      -> {data:[{url:"/images/<name>.png"}|{b64_json:"..."}]}
GET  /v1/models
GET  /health
GET  /images/{name}
```

Optional shared secret: set `API_KEY` and send `Authorization: Bearer <key>`.

## How the Gemini web flow works

The Gemini web app is a normal authenticated website. Two requests carry all the
weight, and this service replays exactly those two:

1. **Bootstrap** — `GET https://gemini.google.com/app` with your session cookies.
   The HTML embeds a token `SNlM0e`, which is the `at` parameter authorizing RPCs.
   Login page / captcha / expired cookies -> no token -> 502 with that reason.
2. **Generation** — `POST https://gemini.google.com/_/BardChatUi/data/batchexecute`
   with form fields `f.req` (the RPC payload) and `at` (the token from step 1).
   The reply is JSON-Lines guarded by `)]}'`; inside it sits
   `["wrb.fr", <rpc_id>, "<payload string>", ...]`. The payload contains the
   generated image URLs (`encrypted-tbn0.gstatic.com/...`,
   `lh3.googleusercontent.com/...`), which are then downloaded and stored.

`f.req` is undocumented and rotates without notice, so the service never guesses
it — it replays a **captured** template (`secrets/rpc_profile.json`) with your
prompt substituted for the `__PROMPT__` placeholder.

## Export cookies

Easiest: run the capture script — it walks the whole flow once and writes both
files.

```bash
pip install playwright && python -m playwright install chromium
python scripts/capture_rpc.py
```

A Chromium opens `gemini.google.com/app`, you sign in (once), it types a fixed
capture prompt, intercepts the `batchexecute` POST that carried that prompt, and
writes:

- `secrets/gemini_cookies.json` — session cookies
- `secrets/rpc_profile.json` — replay template + rpc id

`secrets/` is gitignored; never commit it, never paste it anywhere but your own
host. Alternate path: DevTools -> Network -> the image `batchexecute` POST ->
copy the `f.req` body into the template by hand. `scripts/dump_cookies.py`
converts a Playwright `storage_state.json` into the env-var cookie JSON.

When generation starts failing with `rpc payload not found`, Google rotated the
format — re-run the capture script.

## Configure

`.env` (see `.env.example`):

```
GEMINI_PROVIDER=web            # web = real session, mock = offline placeholder
GEMINI_COOKIES_JSON=<pasted JSON array>
GEMINI_RPC_PROFILE_JSON=<pasted profile JSON>      # Render: no persistent disk
API_KEY=<random string>
OUTPUT_DIR=outputs
REQUEST_TIMEOUT_SECONDS=180
```

Env var wins over file for both credentials. `GEMINI_RPC_ID` overrides the rpc id
in the profile; `GEMINI_PREFERRED_HOSTS` tunes image-host ranking.

Requests do not control model or aspect ratio — Gemini picks both from the prompt
text. `size` is advisory only.

## Run

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
curl localhost:8000/health
```

Tests: `python -m pytest -q`.

## Deploy on Render (free plan)

New + -> **Web Service** -> Public Git repository -> this repo. Runtime
**Docker**, `./Dockerfile`, health check `/health`, build/docker commands left
empty (the Dockerfile handles them and reads `$PORT`). Env vars:

```
GEMINI_PROVIDER         = mock      # first deploy: proves the build end to end
OUTPUT_DIR              = /tmp/outputs
REQUEST_TIMEOUT_SECONDS = 180
API_KEY                 = <random>  # secret checkbox
```

Once the service answers `{"status":"ok"}` on `/health`, flip over to the real
session by adding `GEMINI_COOKIES_JSON` + `GEMINI_RPC_PROFILE_JSON` and setting
`GEMINI_PROVIDER=web`, then redeploy.

Free plan notes: no persistent disk (images live in `/tmp` and are cleared on
restart — return `response_format: "b64_json"` if you need them kept), and
Google may challenge requests coming from datacenter IPs with a login/sms
check; a short-lived cookie jar means the same holds for consumer VPNs.
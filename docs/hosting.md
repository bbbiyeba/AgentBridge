# Hosting AgentBridge

[← Back to the README](../README.md)

The web UI runs fine on your own machine as-is, but if you deploy it
somewhere reachable by other people, add auth in front of it (this app has
none) and think about API keys: by default every turn uses whatever key is
set as an env var on the server — meaning any visitor who finds the URL
could trigger turns on your dime.

To stop that, set `require_client_keys: true` in `config.yaml`. When it's
on:

- the web UI shows a "Your API keys" panel where each visitor pastes in
  their own Anthropic/OpenAI key
- keys are kept in that browser's `localStorage` only, sent to the server
  with each turn request, and never logged, stored in the mailboard, or
  written to disk
- the server **never** falls back to its own env-var keys for those
  requests — a turn on `anthropic` or `openai` is refused outright if the
  visitor hasn't supplied a key, so nobody can spend your credits just by
  finding the URL

This only applies to keyed providers (Anthropic, OpenAI). Ollama has no
secret key — the server still needs Ollama itself reachable, which
generally means running it on the same host.

**Prefer a terminal over the browser panel?** The browser panel is
convenient, but the key does sit in that tab's `localStorage` while you're
using it — exposed to browser extensions, clipboard managers, or an XSS bug
if one is ever found in this app or a dependency. If you'd rather your key
never touch a web page at all, send it as a request header instead of
using the UI:

```bash
curl -X POST https://your-host/api/turn \
  -H "content-type: application/json" \
  -H "X-Anthropic-Key: $ANTHROPIC_API_KEY" \
  -d '{"agent": "architect"}'
```

(`X-Openai-Key` works the same way for an OpenAI-backed agent.) The key
comes straight from your own shell's environment variable, goes out over
HTTPS, and is never written to disk, logged, or stored anywhere server-side
— identical handling to the browser panel, just without ever existing
inside a browser tab.

One caveat either way: the key still has to reach the server so *it* can
call Anthropic/OpenAI on your behalf — this app doesn't log or persist it,
but it does transit the network and exist briefly in server memory. For a
setup where your key **never** leaves your own machine at all, see the
worker mode below.

## Zero-trust mode: run the agent yourself with `agentbridge worker`

Instead of sending your key to the hosted server at all, you can run a
turn's provider call on your own machine and only send the (non-secret)
result up to the shared server. The server exposes two endpoints for this:
`GET /api/turn/prepare` returns the prompt for a turn (task, ledger, file
tree — nothing secret), the reply format to ask for and the ledger's current
`version`, and `POST /api/turn/submit` accepts the finished result (message,
files, handoff — also nothing secret) with that `version`, and applies it to
the shared workspace and ledger. Neither endpoint ever sees an API key.

```bash
# macOS/Linux
export ANTHROPIC_API_KEY="sk-ant-..."   # stays on your machine, never sent to the server
python -m agentbridge worker --server https://your-host --agent architect
```

```powershell
# Windows (PowerShell)
$env:ANTHROPIC_API_KEY = "sk-ant-..."   # stays on your machine, never sent to the server
python -m agentbridge worker --server https://your-host --agent architect
```

This polls the hosted server (`GET /api/next`, which returns only whose turn
it is) and, whenever it's `architect`'s turn, fetches the prompt, calls
Anthropic **directly from your machine** using your local key, and posts just
the result back. Add `--once` to run a single turn immediately regardless of
whose turn it currently is (handy for testing, or for scripting a specific
agent's turn from your own shell), or `--poll-interval 10` to change how often
it checks (default: 5 seconds).

Run one worker per agent you want to execute locally — e.g. you run
`--agent architect` on your machine with your Anthropic key, someone else
runs `--agent reviewer` on theirs with their OpenAI key, and the handoffs
between them still flow through the shared server exactly like normal.

The CLI (`agentbridge run`) always keeps using your local env vars
regardless of this setting — it's meant for you, running trusted, not for
public visitors.

**Locking down `/api/turn/submit`:** on a private/local deployment, that
endpoint is left open by default so a worker just works with no setup. On a
public deployment (`require_client_keys: true`), leaving it open would let
any visitor write fake turns straight into the shared workspace, so it's
refused outright unless you set a shared secret:

1. On the server, set the environment variable `WORKER_SUBMIT_TOKEN` to any long
   random string.
2. On your machine, set it to the same string before you start the worker:

```bash
# macOS/Linux
export WORKER_SUBMIT_TOKEN="the same string"
```

```powershell
# Windows (PowerShell)
$env:WORKER_SUBMIT_TOKEN = "the same string"
```

The worker sends it as an `X-Worker-Token` header; it's a shared secret
between you and your own server, not something that ever needs to be
shared with visitors.

## Deploying to PythonAnywhere (free tier)

PythonAnywhere's free tier gives you a real public URL
(`yourname.pythonanywhere.com`) with persistent disk storage — your ledger
and workspace survive restarts — and its free-tier allowlist already
includes `api.anthropic.com` and `api.openai.com`, so both keyed providers
work out of the box. Ollama won't: PythonAnywhere's servers can't reach a
`localhost` Ollama instance running on your own machine, so drop that
agent for a hosted deployment (`config.deploy.yaml`, committed in this
repo, already does — it only has `architect` and `reviewer`, and has
`require_client_keys: true` set so visitors bring their own key).

1. Sign up free at [pythonanywhere.com](https://www.pythonanywhere.com) — no card required.
2. Open a **Bash console** from the Dashboard and clone the repo:
   ```bash
   git clone https://github.com/bbbiyeba/AgentBridge.git
   cd AgentBridge
   python3.11 -m venv .venv   # 3.11 or newer
   .venv/bin/pip install -r requirements.txt
   ```
3. Go to the **Web** tab → **Add a new web app** → **Manual configuration** → pick the same Python version as your venv.
4. On that web app's config page, set:
   - **Source code**: `/home/yourname/AgentBridge`
   - **Working directory**: `/home/yourname/AgentBridge`
   - **Virtualenv**: `/home/yourname/AgentBridge/.venv`
5. Click the **WSGI configuration file** link (PythonAnywhere generates one per web app) and replace its contents with:
   ```python
   import sys
   path = "/home/yourname/AgentBridge"
   if path not in sys.path:
       sys.path.insert(0, path)

   from agentbridge.config import load_config
   from agentbridge.web.app import create_app

   config = load_config(f"{path}/config.deploy.yaml")
   application = create_app(config)
   ```
   (This is the same logic as [wsgi_pythonanywhere.py](../wsgi_pythonanywhere.py) in the repo — PythonAnywhere needs the content pasted into *its* generated file specifically, not a path to ours.)
6. No API keys need setting on the server at all — `require_client_keys: true` means visitors supply their own via the panel or the `X-Anthropic-Key`/`X-Openai-Key` headers.
7. Hit the green **Reload** button on the Web tab, then visit `https://yourname.pythonanywhere.com/app` (the dashboard — `/` redirects to the separate marketing site).

Free-tier web apps go to sleep if untouched for 3 months — the Web tab shows a button to extend that with one click, no action needed otherwise. To ship a code update later: `git pull` in the same Bash console, then hit **Reload** again.

Because this is a stateful app (it reads and writes `workspace/` and
`mailboard.json` on disk), it needs a host with a persistent filesystem and
a long-running process — a small VPS, Render, Railway, or Fly.io ordinarily,
not a serverless platform like Vercel (see the caveat in `config.vercel.yaml`
if you deploy there anyway — the ledger/workspace won't reliably persist,
though saved API keys will, via the feature below).

## Optional: "Sign in with Google" to save keys across devices

By default, keys entered in the panel live in that one browser's
`localStorage` — convenient, but they don't follow you to a different
browser or device. Setting a few extra environment variables turns on
Google sign-in, after which saved keys are stored server-side (encrypted)
and tied to your Google account instead, so they follow you anywhere.

This is a bigger commitment than everything else in this guide: **your
server now holds other people's live API keys**, even encrypted, so treat
`KEY_ENCRYPTION_SECRET` with the same care as an API key itself. If that
tradeoff isn't worth it, skip this section entirely — plain `localStorage`
keys (the default) never touch your server's storage at all.

**1. Register a Google OAuth app** (free, needs a Google account, no billing):
   - Go to [Google Cloud Console](https://console.cloud.google.com/) → create a project (or use an existing one)
   - **APIs & Services → OAuth consent screen**: set it up as "External," add your own email as a test user if it stays in testing mode
   - **APIs & Services → Credentials → Create Credentials → OAuth client ID** → Application type: **Web application**
   - Under **Authorized redirect URIs**, add: `https://<your-deployed-domain>/auth/callback` (must match exactly, including `https://`)
   - Save, then copy the **Client ID** and **Client secret**

**2. Create a free Upstash Redis database** (this is where encrypted keys are stored):
   - Sign up free at [upstash.com](https://upstash.com) — no card required
   - Create a Redis database (any region)
   - From its dashboard, copy the **REST URL** and **REST Token**
   - On Vercel you can skip the copying: **Storage → Create Database → Upstash for Redis**, then connect it to the project. The integration sets `KV_REST_API_URL`/`KV_REST_API_TOKEN`, which AgentBridge reads as well as the two `UPSTASH_` names below.

**3. Set these environment variables on your host** (Vercel: Project Settings → Environment Variables; PythonAnywhere: there's an Environment Variables section on the Web tab):

| Variable | Value |
|---|---|
| `GOOGLE_CLIENT_ID` | from step 1 |
| `GOOGLE_CLIENT_SECRET` | from step 1 |
| `UPSTASH_REDIS_REST_URL` | from step 2 |
| `UPSTASH_REDIS_REST_TOKEN` | from step 2 |
| `KEY_ENCRYPTION_SECRET` | any long random string you generate yourself — e.g. `python -c "import secrets; print(secrets.token_hex(32))"` |
| `FLASK_SECRET_KEY` | another long random string (same command) — signs the login session cookie |
| `WORKER_SUBMIT_TOKEN` | optional — a shared secret between you and your server that gates `POST /api/turn/submit`; see [worker mode](#zero-trust-mode-run-the-agent-yourself-with-agentbridge-worker) above. Required if you want to run workers against a `require_client_keys: true` deployment. |

Redeploy after setting these. The "Sign in with Google" link appears automatically once `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET` are set — nothing to change in `config.yaml`. Without Upstash configured, saved keys just won't persist even if login works; without Google configured, the whole feature stays hidden and everything behaves exactly as before.

Google sign-in here only verifies who someone is, through Google's `tokeninfo`
endpoint. That's fine for tying saved API keys to an account, but don't rely on
it as a hardened login system for anything more sensitive.

## Optional: shared rate limits and provider timeouts

Two environment variables matter mostly on serverless hosts like Vercel:

| Variable | What it does |
|---|---|
| `RATE_LIMIT_STORE=upstash` | Counts rate limits in Upstash Redis, so every server instance shares one count per visitor. By default each instance counts on its own, so the effective limit is "N per instance" and resets on every cold start. It uses the same Upstash credentials as saved keys (`UPSTASH_REDIS_REST_URL`/`TOKEN`, or `KV_REST_API_URL`/`TOKEN` from Vercel's integration). If Upstash is unreachable it falls back to per-instance limits (logged) rather than blocking requests. |
| `PROVIDER_TIMEOUT_SECONDS` | How long to wait for Anthropic, OpenAI or Ollama before giving up. The defaults are 120 s, and 300 s for Ollama. Set it a little below your host's request time limit, so a slow reply ends with a clear "didn't respond" message instead of the platform cutting the request off. Retries count towards it too: a rate limit, a server error or a dropped connection is retried up to twice, after the wait the provider asks for, as long as at least a quarter of this time is left after it. |

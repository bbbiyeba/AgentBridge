# AgentBridge

**Give Claude, ChatGPT and local Ollama models one codebase, and let them take
turns building it.** One agent writes, the next reviews, another adds tests.
Each reads what the others did, so you don't copy and paste between chat windows.

[Website](https://agentbridge-site-pi.vercel.app) ·
[Live dashboard](https://agent-bridge-one.vercel.app/app) ·
[Quick start](#quick-start) ·
[Docs](#documentation)

[![Three agents side by side take turns on a to-do app: the architect writes it, the reviewer fixes a crash, and the tester adds a test](docs/images/demo.gif)](https://agent-bridge-one.vercel.app/app)

<sub>A made-up sample session, simplified: in a real one, each turn appears in a
list once it's finished. To play it yourself, open the
[live dashboard](https://agent-bridge-one.vercel.app/app) and click **Watch the sample**.</sub>

## What it does

- **Mixes models.** Each agent has its own provider, model and role. Let Claude
  design, GPT review and a free local model write the tests.
- **Shows every change.** Each turn is an entry in a timeline, with a message, a
  diff per file and a handoff to the next agent.
- **Replays a session.** Step through it turn by turn to see how the code came
  together.
- **Can keep your API key at home.** With a [worker](docs/hosting.md#zero-trust-mode-run-the-agent-yourself-with-agentbridge-worker),
  the model is called from your own machine, and a shared server only gets the
  result.
- **Protects newer work.** If the workspace changed while an agent was working,
  its result is rejected instead of overwriting the change.
- **Saves tokens.** Agents send small edits instead of whole files, and prompts
  are ordered so that providers can cache them.
- **Stays small.** Flask, PyYAML and `cryptography` are the only dependencies.
  There are no provider SDKs.

![Session replay: stepping through four turns with the slider](docs/images/replay.gif)

## How it works

```mermaid
flowchart LR
    T(["Your task"]) --> P["Prompt: task, files,<br>recent turns"]
    P --> A["Agent whose<br>turn it is"]
    A --> C{"Reply valid?"}
    C -->|yes| W[("Workspace<br>and ledger")]
    C -->|no| E["Error, nothing<br>is written"]
    W -->|hand off to the next agent| P
```

The agents share two things: the code in `workspace/`, and a ledger in
`mailboard.json` that records who did what and whose turn is next. More in
[How a turn works](docs/how-it-works.md).

The dashboard shows the ledger as a timeline:

![The dashboard: a task, then the turns of three agents on three different models, each with a message, a diff and a handoff](docs/images/dashboard.png)

## Quick start

You need Python 3.11 or newer.

**1. Install**

macOS/Linux:

```bash
git clone https://github.com/bbbiyeba/AgentBridge.git
cd AgentBridge
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp config.example.yaml config.yaml
```

Windows (PowerShell):

```powershell
git clone https://github.com/bbbiyeba/AgentBridge.git
cd AgentBridge
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy config.example.yaml config.yaml
```

**2. Choose your agents**

`config.yaml` starts with three: an architect on Anthropic, a reviewer on OpenAI
and a tester on Ollama. Each one has a `name`, a `provider` (`anthropic`,
`openai` or `ollama`), a `model` and a `role`, which is its system prompt.

You don't need all three providers. To use just one, give every agent the same
`provider` and a `model` from it.

**3. Add the API keys you need**

macOS/Linux:

```bash
export ANTHROPIC_API_KEY="sk-ant-..."
export OPENAI_API_KEY="sk-..."
```

Windows (PowerShell):

```powershell
$env:ANTHROPIC_API_KEY = "sk-ant-..."
$env:OPENAI_API_KEY = "sk-..."
```

Ollama needs no key. Start it with `ollama serve`, and download the model once
with `ollama pull llama3`. If it isn't at `http://localhost:11434`, set
`OLLAMA_HOST`.

**4. Start it**

```bash
python -m agentbridge web
```

Open http://127.0.0.1:5050/app, set a task and pick an agent. **auto** gives the
turn to whoever the last agent handed off to.

### From the terminal

```bash
python -m agentbridge run --task "Build a CLI todo app in Python with tests" --turns 6
```

The run stops early if an agent hands off to nobody. Leave out `--task` to go on
with the saved one, and use `--agent reviewer` to choose who starts.

## Good to know

- **Agents write files, they don't run them.** Nothing they write is executed,
  and they can only write inside `workspace/`. Read the code before you run it.
- **Turns cost money** on Anthropic and OpenAI. Each one sends up to 60,000
  characters of your files by default (`max_file_context_chars`).
- **The app has no login in front of it.** On your own machine that's fine.
  Before you put it online, read [Hosting](docs/hosting.md), or anyone who finds
  it could spend your credits.
- **The live dashboard is a demo.** It needs your own API key, and its task and
  files can reset at any time.
- **On Windows**, don't run the web UI and `agentbridge run` at the same time.

## Documentation

| Guide | What's in it |
|---|---|
| [How a turn works](docs/how-it-works.md) | The reply format agents use, overlapping turns, prompt caching |
| [Hosting](docs/hosting.md) | Visitors' own keys, workers, PythonAnywhere, Google sign-in, rate limits and timeouts |
| [Site integrations](docs/integrations.md) | Gmail, Drive, Figma, GitHub and Calendly for the landing site |

## Development

Run the tests. They use fakes, so they need no API key and call no provider:

```bash
python -m unittest discover tests
```

```
agentbridge/
  __main__.py        CLI: run / web / worker / integrations
  orchestrator.py    The turn: prompt building, reply parsing, applying files
  mailboard.py       Reads and writes the ledger, mailboard.json
  providers/         Anthropic, OpenAI and Ollama over plain HTTP
  worker.py          Runs an agent's turns from your own machine
  web/               Flask app and dashboard, served at /app
  config.py          Loads config.yaml
  auth.py            Optional Google sign-in
  keystore.py        Optional encrypted storage for saved API keys
  ratelimit.py       Rate limits per visitor
  upstash.py         Small Upstash Redis client
  integrations/      Services for the landing site
tests/               Unit tests
docs/                Guides
landing/             The website (Vite/React), deployed separately
config.example.yaml  Copy this to config.yaml
config.deploy.yaml   Config for PythonAnywhere
config.vercel.yaml   Config for Vercel
```

## License

[MIT](LICENSE)

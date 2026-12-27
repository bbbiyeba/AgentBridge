# How a turn works

[← Back to the README](../README.md)

1. **Build the prompt.** `agentbridge/orchestrator.py` puts together the reply
   format, the agent's role, the task, the workspace files and the most recent
   ledger entries.
2. **Call the model.** Every agent goes through one function, `chat()` in
   `agentbridge/providers/`. It talks to each provider's HTTP API with `urllib`,
   so there are no SDKs to install. A rate limit, a server error or a dropped
   connection is retried.
3. **Check the reply.** Every file in it is checked before anything is written.
4. **Apply it.** The files are written inside `workspace/`, and an entry with a
   diff per file is added to `mailboard.json`.
5. **Hand off.** The entry names the next agent, or nobody, which ends an
   automatic `run`.

## The agent response contract

Every turn, the orchestrator asks the agent to respond with exactly one JSON
object:

```json
{
  "message": "short summary of what was done, for the ledger",
  "files": [
    {"path": "app.py", "edits": [{"find": "DEBUG = True", "replace": "DEBUG = False"}]},
    {"path": "notes.md", "content": "<full contents of the new file>"}
  ],
  "handoff": "reviewer"
}
```

Each entry in `files` takes one of two forms:

- **`edits`** changes a file that already exists by sending only the parts
  that change. Agents are told to prefer it, because a one-line fix then costs
  a few tokens instead of the whole file. Each `find` must match the current
  file exactly once, whitespace included, and `replace` is the text that takes
  its place (an empty string deletes it). Every `find` is matched against the
  file as it was before the turn, not against the result of another edit, and
  edits can't overlap.
- **`content`** is the **full** contents of the file, not a diff or a snippet.
  It's meant for new files, and for replacing most of an existing one.

All entries are checked before anything is written. If a path isn't allowed,
or a `find` is missing from the file or matches more than once, the whole turn
is rejected with an error that says which entry was at fault, and no file
changes. `POST /api/turn/submit` takes the same `files` entries from
[workers](hosting.md#zero-trust-mode-run-the-agent-yourself-with-agentbridge-worker).

The orchestrator computes and stores the diff itself for the ledger and the
web UI's file viewer. `handoff` names the next agent to act, or `null` to end
an automatic `run`.

The providers are asked to enforce this shape too, so it doesn't depend on the
prompt alone: Anthropic and OpenAI through structured outputs, and Ollama
through its `format` option. If a model doesn't support that, or Ollama is
older than 0.5, the request is sent again without it. A reply that still
arrives with the JSON inside a code block or some prose is parsed the same way
as before.

An enforced reply has every key every time, because OpenAI's strict mode
requires that: both `content` and `edits`, with `null` or `[]` for the unused one, and
`"unique": true` on each edit. That flag changes nothing. It's there because
Anthropic's documentation warns that a list can stop after one item if the
items end in long text.

## When two turns overlap

Turns are applied one at a time, also when several workers, or the web UI and
the CLI, share a `mailboard.json`. On Windows that only holds within one
process, so don't run the web UI and the CLI there at the same time.

If another turn was applied while an agent was working, the agent's result is
rejected with a message to run the turn again, so it can't overwrite newer work:

- **`agentbridge run`** runs it again by itself, as one of its `--turns`.
- **A watching worker** does too, but waits longer after each rejection in a row
  (about 10 seconds, then 20, up to 2 minutes, with the default
  `--poll-interval`), since every try is a paid model call.

What it doesn't catch:

- A result submitted without the `version` from `/api/turn/prepare`, like an
  older worker's, skips the check.
- A new task, or files you change by hand in the meantime, aren't noticed.
- On a host where every server instance has its own ledger, as on Vercel, a
  worker's result is usually rejected too if it reaches another instance than
  its prompt came from.

## Prompt caching

The parts of a prompt that rarely change (reply format, role, task, files nobody
has changed lately) come first, and the parts that change every turn (recently
changed files, ledger entries) come last. Providers charge less for the start of
a prompt they have just seen, so turns that follow each other closely get
cheaper. For Claude it uses Anthropic's
[prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching).

This saves money when turns of the same Claude agent are less than five minutes
apart. With longer gaps it costs slightly more than no caching (up to 25% on the
unchanging part of the prompt), because the stored copy expires before it's used
again.

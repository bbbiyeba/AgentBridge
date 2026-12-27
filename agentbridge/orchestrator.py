"""The turn loop: pick an agent, give it context, apply its writes, log it, repeat."""

import bisect
import difflib
import itertools
import json
import os
import re
import stat
import time
from pathlib import Path

from .config import Config
from .mailboard import Mailboard, ledger_version
from .providers import chat

# Non-greedy and tried block by block: a reply can contain several fenced
# blocks, or file contents that themselves contain ``` fences.
FENCE_RE = re.compile(r"```(?:json)?[ \t]*\n?(.*?)```", re.DOTALL)
NEWLINE_RE = re.compile(r"\r\n|\r|\n")
# Other turns wait while diffs are made. How long that may take for all of a
# turn's files, and how many pairs of equal lines a file may have: a search for
# a match looks at all of them, and can't be stopped halfway.
MAX_DIFF_SECONDS = 1.0
MAX_DIFF_PAIRS = 10_000_000

# Providers that use a secret API key (as opposed to ollama's plain host URL).
# When settings.require_client_keys is on, turns for these providers must
# come with a caller-supplied credential and never fall back to the
# server's own environment variable.
KEYED_PROVIDERS = {"anthropic", "openai"}

RESPONSE_CONTRACT = """
Respond with a single JSON object and nothing else (no prose outside it), matching:
{
  "message": "<a short summary of what you did and why, for the ledger>",
  "files": [
    {"path": "<existing file, relative to the workspace root>", "edits": [{"find": "<exact text from the file>", "replace": "<new text>"}]},
    {"path": "<new file, relative to the workspace root>", "content": "<full file content>"}
  ],
  "handoff": "<name of the next agent that should act, or null to end the run>"
}
Prefer "edits" for a file that already exists, so you only send what changes. Use "content" for a
new file, or to replace most of an existing one: it must be the FULL content, not a diff or a snippet.
Give each file one entry, with "edits" or "content" but not both (null or [] for the unused one).
Copy each "find" exactly from the file contents shown in the prompt, indentation included, with enough
surrounding text that it appears exactly once in that file; you can add "unique": true to an edit to
confirm that you checked. The line breaks next to the <file> and </file> tags aren't part of the file.
Every "find" is looked up in the file as shown, not in the result of your other edits, and edits must
not overlap. An empty "replace" deletes the text. If any "find" is missing from the file or appears
more than once, the whole turn is rejected.
Base your changes on the file contents shown in the prompt. Don't touch a file whose contents
weren't shown (marked "not shown") unless you mean to replace it entirely.
Use forward slashes in paths and never write outside the workspace root.
If you have nothing to change, return an empty "files" list.
"""

# The same contract as a JSON schema, which each provider is asked to enforce
# (see providers/). It sticks to what every provider's strict mode accepts:
# every property required, no extra properties, and null (or an empty list)
# where the contract lets an agent leave something out.
RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "message": {"type": "string"},
        "files": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": ["string", "null"]},
                    "edits": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "find": {"type": "string"},
                                "replace": {"type": "string"},
                                # Not read by apply_edits, which checks for
                                # itself. Anthropic documents that a list whose
                                # items end in long free text can stop after its
                                # first item, which here would silently drop
                                # edits; a short required property at the end is
                                # the documented fix.
                                "unique": {
                                    "type": "boolean",
                                    "description": "whether 'find' appears exactly once in the file, as it must",
                                },
                            },
                            "required": ["find", "replace", "unique"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["path", "content", "edits"],
                "additionalProperties": False,
            },
        },
        "handoff": {"type": ["string", "null"]},
    },
    "required": ["message", "files", "handoff"],
    "additionalProperties": False,
}


# Directories that are tooling noise, not project files. Everything else is
# listed -- including dotfiles an agent wrote (.gitignore, .env.example),
# which other agents previously couldn't see but /api/file still served.
IGNORED_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"}


def scan(root: Path) -> list[Path]:
    """Everything in the workspace, sorted. Ignored directories are never
    opened: node_modules alone can hold more than all the rest together."""
    found = []
    for folder, subfolders, files in os.walk(root):
        subfolders[:] = [name for name in subfolders if name not in IGNORED_DIRS]
        found += [Path(folder, name) for name in subfolders + files if name not in IGNORED_DIRS]
    return sorted(found)


def build_file_tree(root: Path, max_entries: int = 200, paths: list[Path] | None = None) -> str:
    """`paths` is the result of scan(root), if the caller already has it."""
    root = Path(root)
    lines: list[str] = []
    for path in scan(root) if paths is None else paths:
        rel = path.relative_to(root).as_posix()
        try:
            lines.append(f"{rel}/" if path.is_dir() else f"{rel} ({path.stat().st_size} bytes)")
        except OSError:
            continue  # deleted since the scan, or a broken link
        if len(lines) >= max_entries:
            lines.append("... (truncated)")
            break
    return "\n".join(lines) if lines else "(empty)"


def read_files(
    root: Path, budget: int, priority: list[str] | None = None, paths: list[Path] | None = None
) -> tuple[dict[str, str], list[str]]:
    """The workspace's text files, as {path: text}, within `budget`
    characters, and a note on each file left out. Paths in `priority`
    (recently changed) go first so the files an agent is most likely to
    touch are the ones it actually sees. `paths` is as in build_file_tree."""
    root = Path(root)
    paths = scan(root) if paths is None else paths
    files = {p.relative_to(root).as_posix(): p for p in paths if p.is_file()}
    ordered = [r for r in dict.fromkeys(priority or []) if r in files]
    ordered += [r for r in files if r not in ordered]

    shown, omitted, used = {}, [], 0
    for rel in ordered:
        try:
            text = files[rel].read_text(encoding="utf-8")
        except UnicodeDecodeError:
            omitted.append(f"{rel} (binary)")
            continue
        except OSError:
            continue
        if used + len(text) > budget:
            omitted.append(f"{rel} ({len(text)} chars, over the context budget)")
            continue
        used += len(text)
        shown[rel] = text
    return shown, omitted


def _changed_paths(entry) -> list[str]:
    """Forgiving, because it's used on the whole ledger: an odd entry from
    long ago, edited by hand perhaps, mustn't make every turn fail."""
    files = entry.get("files") if isinstance(entry, dict) else None
    paths = [f.get("path") for f in files if isinstance(f, dict)] if isinstance(files, list) else []
    return [path for path in paths if isinstance(path, str)]


def build_ledger_context(entries: list[dict]) -> str:
    if not entries:
        return "(no turns yet)"
    chunks = []
    for e in entries:
        files = ", ".join(f["path"] for f in e.get("files", [])) or "(no files changed)"
        chunks.append(
            f"[{e['timestamp']}] {e['agent']} ({e['provider']}/{e['model']}):\n"
            f"  {e['message']}\n"
            f"  files: {files}\n"
            f"  handoff -> {e.get('handoff') or '(none)'}"
        )
    return "\n\n".join(chunks)


def _json_candidates(text: str):
    yield text
    for match in FENCE_RE.finditer(text):
        yield match.group(1)
    first, last = text.find("{"), text.rfind("}")
    if 0 <= first < last:
        yield text[first : last + 1]


def parse_response(text) -> dict:
    """Extracts and type-checks the agent's JSON reply. Raises ValueError
    (shown to the user) for anything that doesn't fit the contract."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Agent returned an empty response.")
    text = text.strip()
    data, error = None, None
    for candidate in _json_candidates(text):
        try:
            data = json.loads(candidate.strip())
        except json.JSONDecodeError as e:
            error = error or e
            continue
        if isinstance(data, dict) and "message" in data:
            break
    if not isinstance(data, dict):
        reason = f"not valid JSON: {error}" if error and data is None else "JSON, but not an object"
        raise ValueError(f"Agent response was {reason}. Raw response:\n{text[:2000]}")
    if "message" not in data:
        raise ValueError(f"Agent response is missing 'message'. Raw response:\n{text[:2000]}")
    if not isinstance(data["message"], str):
        raise ValueError("Agent response's 'message' must be a string.")
    files = data.get("files")
    if files is None:
        files = []
    if not isinstance(files, list):
        raise ValueError("Agent response's 'files' must be a list.")
    handoff = data.get("handoff")
    if handoff is not None and not isinstance(handoff, str):
        raise ValueError("Agent response's 'handoff' must be an agent name or null.")
    return {"message": data["message"], "files": files, "handoff": handoff or None}


def _preview(text: str, limit: int = 80) -> str:
    return repr(text if len(text) <= limit else text[:limit] + "...")


def apply_edits(text: str, edits, path: str) -> str:
    """`text` with every {"find", "replace"} applied. Each find has to match
    exactly once in `text` itself, not in the result of an earlier edit, so
    an agent's edits are checked against the file it was shown. Anything
    else raises ValueError. Text outside the edits is left exactly as it is."""
    if not isinstance(edits, list):
        raise ValueError(f"{path}: 'edits' must be a list of objects with 'find' and 'replace'")
    # Agents are shown every file with plain \n, whatever it has on disk, so
    # that's the text to search. `crlf` is where in it one \n stands for \r\n.
    shown = NEWLINE_RE.sub("\n", text)
    crlf = [m.start() - n for n, m in enumerate(re.finditer("\r\n", text))]
    # Inserted lines get the ending most of the file uses.
    newline = max(("\n", "\r\n", "\r"), key=NEWLINE_RE.findall(text).count)
    changes = []
    for i, edit in enumerate(edits):
        where = f"{path}: edits[{i}]"
        if not isinstance(edit, dict):
            raise ValueError(f"{where} must be an object with 'find' and 'replace'")
        find, replace = edit.get("find"), edit.get("replace")
        if not isinstance(find, str) or not find:
            raise ValueError(f"{where} needs a non-empty string 'find'")
        if not isinstance(replace, str):
            raise ValueError(f"{where} needs a string 'replace'")
        find = NEWLINE_RE.sub("\n", find)
        start = shown.find(find)
        if start < 0:
            raise ValueError(f"{where}: 'find' text isn't in the file: {_preview(find)}")
        # From one character on, not from the end of the match, so that
        # overlapping matches ("aa" in "aaa") count as ambiguous too.
        if shown.find(find, start + 1) >= 0:
            raise ValueError(f"{where}: 'find' text appears more than once in the file: {_preview(find)}")
        changes.append((start, start + len(find), i, NEWLINE_RE.sub(newline, replace)))

    changes.sort()
    for (_, end, a, _), (start, _, b, _) in zip(changes, changes[1:]):
        if start < end:
            raise ValueError(f"{path}: edits[{min(a, b)}] and edits[{max(a, b)}] change overlapping text")
    parts, position = [], 0
    for start, end, _, replacement in changes:
        start, end = (at + bisect.bisect_left(crlf, at) for at in (start, end))
        parts += [text[position:start], replacement]
        position = end
    return "".join(parts) + text[position:]


class _QuickMatcher(difflib.SequenceMatcher):
    """Only looks at the part between the first and the last change. difflib
    can take many seconds for a huge file, so this stops looking for matches
    when its time is up. What's left then counts as replaced, which makes a
    longer diff but still a correct one."""

    def __init__(self, a: list[str], b: list[str], deadline: float):
        shorter = min(len(a), len(b))
        self.before = next((i for i in range(shorter) if a[i] != b[i]), shorter)
        shorter -= self.before
        self.after = next((i for i in range(shorter) if a[-1 - i] != b[-1 - i]), shorter)
        a, b = (lines[self.before : len(lines) - self.after] for lines in (a, b))
        super().__init__(None, a, b)
        too_much = sum(len(self.b2j.get(line, ())) for line in a) > MAX_DIFF_PAIRS
        self.deadline = 0 if too_much else deadline

    def find_longest_match(self, alo=0, ahi=None, blo=0, bhi=None):
        if time.monotonic() >= self.deadline:
            return difflib.Match(alo, blo, 0)
        return super().find_longest_match(alo, ahi, blo, bhi)

    def get_opcodes(self):
        start, end_a, end_b = self.before, self.before + len(self.a), self.before + len(self.b)
        codes = [("equal", 0, start, 0, start)]
        codes += [(tag, a1 + start, a2 + start, b1 + start, b2 + start) for tag, a1, a2, b1, b2 in super().get_opcodes()]
        codes.append(("equal", end_a, end_a + self.after, end_b, end_b + self.after))
        return [code for code in codes if code[1] < code[2] or code[3] < code[4]]  # without the empty ones


def diff_for(old: str | None, new: str, path: str, deadline: float | None = None) -> str:
    """Like difflib.unified_diff, but it takes no longer than about
    MAX_DIFF_SECONDS, or until `deadline` (on the time.monotonic() clock)."""
    if deadline is None:
        deadline = time.monotonic() + MAX_DIFF_SECONDS
    a, b = (old or "").splitlines(keepends=True), new.splitlines(keepends=True)

    def line_range(start: int, end: int) -> str:
        # One line is just its number; no lines are named after the line before.
        return str(end) if end - start == 1 else f"{start + (end > start)},{end - start}"

    diff = []
    for group in _QuickMatcher(a, b, deadline).get_grouped_opcodes(3):
        diff.append(f"@@ -{line_range(group[0][1], group[-1][2])} +{line_range(group[0][3], group[-1][4])} @@\n")
        for tag, a1, a2, b1, b2 in group:
            if tag == "equal":
                diff += [" " + line for line in a[a1:a2]]
            else:
                diff += ["-" + line for line in a[a1:a2]] + ["+" + line for line in b[b1:b2]]
    return "".join([f"--- a/{path}\n", f"+++ b/{path}\n", *diff]) if diff else ""


class StaleTurnError(ValueError):
    """Another turn was applied after this one's prompt was built."""


class Orchestrator:
    def __init__(self, config: Config, mailboard: Mailboard):
        self.config = config
        self.mailboard = mailboard
        self.workspace = Path(config.settings.workspace_dir)
        self.workspace.mkdir(parents=True, exist_ok=True)

    def _find_agent(self, name):
        if not isinstance(name, str):
            return None
        for agent in self.config.agents:
            if agent.name.lower() == name.strip().lower():
                return agent
        return None

    def _resolve_in_workspace(self, rel_path: str) -> Path:
        root = self.workspace.resolve()
        try:
            target = (self.workspace / rel_path.lstrip("/")).resolve()
            inside = target == root or root in target.parents
            if inside:
                mode = target.stat().st_mode
                if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                    # Reading a named pipe, say, would wait forever.
                    raise OSError(None, "not a regular file")
        except (FileNotFoundError, NotADirectoryError):
            pass  # doesn't exist yet
        except (OSError, ValueError, RuntimeError) as e:
            # A name that's too long, a NUL, half a surrogate pair, or a loop
            # of symlinks (a RuntimeError before Python 3.13).
            reason = getattr(e, "strerror", None) or "invalid name"
            raise ValueError(f"{rel_path!r} can't be used as a path: {reason}") from None
        if not inside:
            raise ValueError(f"Path escapes the workspace root: {rel_path}")
        return target

    def next_up(self) -> str | None:
        """The agent a worker should act as now: the one last handed to, or
        the first agent if nothing has happened yet. None when the last turn
        ended the run."""
        ledger = self.mailboard.state()
        if not ledger.get("entries") and ledger.get("next_agent") is None:
            return self.config.agents[0].name
        return ledger.get("next_agent")

    def prepare_turn(self, agent_name: str | None = None) -> dict:
        """Build the prompt for the next turn, without calling any provider or
        touching the filesystem. Used both by take_turn() and by remote
        workers that want to make the LLM call themselves."""
        # Read once, so that every part of the prompt is from the same moment.
        ledger = self.mailboard.state()
        if agent_name:
            agent = self.config.get_agent(agent_name)
        else:
            # A next_agent saved by an older version (or a since-removed
            # agent) must not wedge every "next in queue" turn.
            agent = self._find_agent(ledger.get("next_agent")) or self.config.agents[0]

        task = ledger.get("task", "")
        entries = (ledger.get("entries") or [])
        recent = entries[-self.config.settings.max_ledger_context :]
        recently_changed = [f["path"] for e in reversed(recent) for f in e.get("files", []) if "path" in f]
        paths = scan(self.workspace)
        shown, omitted = read_files(
            self.workspace, self.config.settings.max_file_context_chars, recently_changed, paths
        )

        # What stays the same from turn to turn comes first, because providers
        # charge much less for the start of a prompt they have just seen, up
        # to the first difference. That includes the files that haven't
        # changed lately, longest unchanged first: a file that stops being
        # recent is then added behind them, not in the middle.
        last_change = {path: i for i, e in enumerate(entries, 1) for path in _changed_paths(e)}
        settled = sorted(shown.keys() - set(recently_changed), key=lambda rel: (last_change.get(rel, 0), rel))
        files = {rel: f'<file path="{rel}">\n{text}\n</file>\n\n' for rel, text in shown.items()}
        stable = [f"TASK:\n{task or '(no task set)'}\n\nCONTENTS OF FILES NOT CHANGED RECENTLY:\n"]
        stable += [files.pop(rel) for rel in settled]
        changing = [
            "" if settled else "(none)\n\n",
            f"CURRENT WORKSPACE FILE TREE ({self.workspace}/):\n{build_file_tree(self.workspace, paths=paths)}\n\n",
            "CONTENTS OF RECENTLY CHANGED FILES (latest change first):\n",
            "".join(files.values()) or "(none)\n\n",
            f"Not shown: {'; '.join(omitted)}\n\n" if omitted else "",
            f"RECENT LEDGER ENTRIES:\n{build_ledger_context(recent)}\n",
        ]
        return {
            "agent": {"name": agent.name, "provider": agent.provider, "model": agent.model},
            "system": f"{RESPONSE_CONTRACT.strip()}\n\n{agent.role.strip()}\n",
            "user_prompt": "".join(stable + changing),
            # Where each stable part of user_prompt ends; see providers.chat.
            "cache_points": list(itertools.accumulate(len(part) for part in stable)),
            # Sent along so that a worker never has its provider enforce a
            # format that this server, perhaps another version, can't apply.
            "schema": RESPONSE_SCHEMA,
            # For apply_turn. From before the files were read, so a turn that
            # was being written at the time counts as a later one.
            "version": ledger_version(ledger),
        }

    def apply_turn(
        self,
        agent_name: str,
        message: str,
        files: list[dict],
        handoff: str | None,
        version: str | None = None,
    ) -> dict:
        """Apply an already-obtained agent response: write files, diff them,
        and append the ledger entry. Used both by take_turn() and by remote
        workers submitting a turn they ran locally. `version` is the one that
        prepare_turn returned with the prompt; if another turn was applied
        since, this one is rejected. None skips that check."""
        agent = self.config.get_agent(agent_name)
        if not isinstance(message, str):
            raise ValueError("'message' must be a string")

        # Models often get the case wrong ("Reviewer"); an unknown name is
        # dropped (and noted) rather than stored, since a stored bad name
        # would make every following "next in queue" turn fail.
        next_agent = self._find_agent(handoff) if handoff else None
        if handoff and next_agent is None:
            message = f"{message}\n(handoff to {handoff!r} ignored: no agent by that name)"
        handoff = next_agent.name if next_agent else None

        # One turn at a time from here on: an edit is worked out from the file
        # as it is, so another turn mustn't be halfway through writing it, or
        # change it before this one does.
        with self.mailboard.locked() as ledger:
            if version is not None and version != ledger_version(ledger):
                raise StaleTurnError(
                    f"The workspace changed while {agent.name} was working, so this turn wasn't applied. "
                    "Run the turn again."
                )
            root = self.workspace.resolve()
            writes, applied = self._validate_files(files), []
            deadline = time.monotonic() + MAX_DIFF_SECONDS
            try:
                for target, rel, content, newline in writes:
                    old_content = target.read_text(encoding="utf-8", errors="replace") if target.exists() else None
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8", newline=newline)
                    if newline is not None:
                        # As read_text did with the old content, or every line of
                        # an edited \r\n file would show up as changed.
                        content = NEWLINE_RE.sub("\n", content)
                    applied.append(
                        {
                            "path": target.relative_to(root).as_posix(),
                            "action": "modified" if old_content is not None else "created",
                            "diff": diff_for(old_content, content, rel, deadline),
                        }
                    )
            finally:
                # Even if a write fails partway (disk full), whatever did land on
                # disk gets a ledger entry, so the workspace never changes
                # without a record of it.
                if applied or not writes:
                    entry = self.mailboard.append(
                        agent=agent.name,
                        provider=agent.provider,
                        model=agent.model,
                        message=message,
                        files=applied,
                        handoff=handoff,
                        ledger=ledger,
                    )
        return entry

    def _validate_files(self, files) -> list[tuple[Path, str, str, str | None]]:
        """Checks every file entry, and works out what each file will hold,
        before anything is written, so a bad entry halfway through can't
        leave a half-applied turn behind. Returns (target, path as given,
        new text, `newline` argument for write_text)."""
        if files is None:
            return []
        if not isinstance(files, list):
            raise ValueError("'files' must be a list")
        root = self.workspace.resolve()
        writes, seen = [], set()
        for i, f in enumerate(files):
            if not isinstance(f, dict):
                raise ValueError(f"files[{i}] must be an object with 'path' and either 'content' or 'edits'")
            rel, content, edits = f.get("path"), f.get("content"), f.get("edits")
            if not isinstance(rel, str) or not rel.strip("/ ."):
                raise ValueError(f"files[{i}] needs a non-empty 'path'")
            # RESPONSE_SCHEMA makes agents send both keys, so an empty one
            # (null, "" or []) next to a filled one means "not used".
            if content and edits:
                raise ValueError(f"files[{i}] ({rel}) has both 'content' and 'edits'; it needs one or the other")
            if not edits and not isinstance(content, str):
                raise ValueError(f"files[{i}] ({rel}) needs string 'content' or a non-empty list of 'edits'")
            target = self._resolve_in_workspace(rel)
            if target == root or target.is_dir():
                raise ValueError(f"{rel} is a directory, not a file")
            if target in seen:
                raise ValueError(f"{rel} appears more than once in this turn")
            if not content and not edits and "edits" in f and target.is_file() and target.stat().st_size:
                # An enforced reply always has both keys, so an agent may well
                # mean "no change" by this.
                raise ValueError(f"files[{i}] ({rel}) has empty 'content' and no 'edits', which would erase the file")
            for parent in target.parents:
                if parent == root:
                    break
                if parent in seen or (parent.exists() and not parent.is_dir()):
                    raise ValueError(f"{rel} would need {parent.relative_to(root).as_posix()} to be a directory, but it's a file")
            seen.add(target)
            newline = None  # full content: the platform's line endings, as ever
            if edits:
                content = self._edited_text(target, rel, edits)
                newline = ""  # an edited file keeps the line endings it has
            try:
                content.encode("utf-8")
            except UnicodeEncodeError:
                # Half of a surrogate pair, from a broken \uXXXX escape.
                # write_text would empty the file before failing on it.
                raise ValueError(f"{rel} would contain characters that can't be saved as UTF-8") from None
            writes.append((target, rel, content, newline))
        for target, rel, *_ in writes:
            if any(target in other.parents for other, *_ in writes):
                raise ValueError(f"{rel} is used as both a file and a directory in this turn")
        return writes

    @staticmethod
    def _edited_text(target: Path, rel: str, edits) -> str:
        if not target.is_file():
            raise ValueError(f"{rel} doesn't exist, so it can't be edited; a new file needs its full 'content'")
        try:
            # Not read_text, which would lose the file's own line endings.
            text = target.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(f"{rel} is a binary file, so it can't be edited as text") from None
        except OSError as e:
            raise ValueError(f"{rel} can't be read, so it can't be edited: {e.strerror or e}") from None
        return apply_edits(text, edits, rel)

    def take_turn(self, agent_name: str | None = None, credentials: dict[str, str] | None = None) -> dict:
        credentials = credentials or {}
        prepared = self.prepare_turn(agent_name)
        agent = prepared["agent"]

        credential = credentials.get(agent["provider"])
        if (
            self.config.settings.require_client_keys
            and agent["provider"] in KEYED_PROVIDERS
            and not credential
        ):
            raise ValueError(
                f"This deployment requires your own {agent['provider']} API key — "
                f"add it above before running '{agent['name']}'."
            )

        raw = chat(
            agent["provider"],
            agent["model"],
            prepared["system"],
            [{"role": "user", "content": prepared["user_prompt"]}],
            credential=credential,
            schema=prepared["schema"],
            cache_points=prepared["cache_points"],
        )
        parsed = parse_response(raw)

        return self.apply_turn(
            agent["name"], parsed["message"], parsed["files"], parsed.get("handoff"), prepared["version"]
        )

    def run(self, max_turns: int | None = None, start_agent: str | None = None, on_turn=None, on_stale=None) -> list[dict]:
        """`on_turn` is called with each turn's ledger entry as it finishes.
        A turn that's rejected because of someone else's is run again, which
        counts towards `max_turns`; `on_stale` is called with that error."""
        if max_turns is None:
            max_turns = self.config.settings.max_turns
        results = []
        # By name from the start, so that a rejected first turn is taken again
        # by the same agent, not by whoever the other turn handed off to.
        queued = self._find_agent(self.mailboard.next_agent) or self.config.agents[0]
        next_agent = start_agent or queued.name
        for turn in range(1, max_turns + 1):
            try:
                entry = self.take_turn(next_agent)
            except StaleTurnError as e:
                if turn == max_turns:
                    raise
                if on_stale:
                    on_stale(e)
                continue
            results.append(entry)
            if on_turn:
                on_turn(entry)
            next_agent = entry.get("handoff")
            if not next_agent:
                break
        return results

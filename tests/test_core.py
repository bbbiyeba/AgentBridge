"""Tests for the core app: mailboard, orchestrator, web routes, keystore,
providers, worker, auth and config.

Run with:  python -m unittest discover tests

No network: urllib's urlopen is replaced wherever a test reaches an
external service, and provider calls are mocked at agentbridge.orchestrator.chat.
"""

import base64
import contextlib
import difflib
import functools
import http.client
import io
import itertools
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest import mock

from agentbridge import auth, config, keystore, mailboard, orchestrator, providers, worker
from agentbridge.__main__ import cmd_run
from agentbridge.config import AgentConfig, Config, Settings
from agentbridge.mailboard import Mailboard, ledger_version
from agentbridge.orchestrator import (
    RESPONSE_CONTRACT,
    RESPONSE_SCHEMA,
    Orchestrator,
    StaleTurnError,
    apply_edits,
    build_file_tree,
    diff_for,
    parse_response,
    read_files,
    scan,
)
from agentbridge.providers import ProviderError, anthropic_provider, ollama_provider, openai_provider
from agentbridge.providers import http as provider_http
from agentbridge.ratelimit import SlidingWindowLimiter
from agentbridge.web import app as app_module
from agentbridge.web.app import create_app


class FakeResp:
    def __init__(self, body, status=200):
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.status = status
        self.headers = {}

    def read(self, *a):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code, body=b"", headers=None):
    message = http.client.HTTPMessage()
    for name, value in (headers or {}).items():
        message[name] = value
    return urllib.error.HTTPError("http://x", code, "err", message, io.BytesIO(body))


def make_config(tmp: Path, require_client_keys=True, budget=60_000) -> Config:
    return Config(
        agents=[AgentConfig("architect", "anthropic", "m1", "r"), AgentConfig("reviewer", "openai", "m2", "r")],
        settings=Settings(tmp / "ws", tmp / "mb.json", 6, 20, require_client_keys, budget),
    )


class TmpDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)


# --------------------------------------------------------------------------- #
# Mailboard
# --------------------------------------------------------------------------- #
class MailboardTests(TmpDirCase):
    def test_concurrent_appends_are_all_kept_with_unique_ids(self):
        mb = Mailboard(self.tmp / "mb.json")
        errors = []

        def writer():
            for _ in range(40):
                try:
                    mb.append("a", "anthropic", "m", "msg", [], None)
                except Exception as e:  # noqa: BLE001 - recorded and asserted below
                    errors.append(e)

        threads = [threading.Thread(target=writer) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        entries = json.loads((self.tmp / "mb.json").read_text())["entries"]
        self.assertEqual(len(entries), 320)
        self.assertEqual(sorted(e["id"] for e in entries), list(range(1, 321)))
        self.assertEqual(list(self.tmp.glob("*.tmp")), [])

    def test_append_sets_next_agent_and_task_round_trips(self):
        mb = Mailboard(self.tmp / "mb.json")
        mb.set_task("build it")
        entry = mb.append("a", "anthropic", "m", "did a thing", [], "reviewer")
        self.assertEqual(entry["id"], 1)
        self.assertEqual(mb.next_agent, "reviewer")
        self.assertEqual(mb.task, "build it")

    def test_existing_ledger_is_not_reset(self):
        Mailboard(self.tmp / "mb.json").append("a", "anthropic", "m", "x", [], None)
        self.assertEqual(len(Mailboard(self.tmp / "mb.json").entries()), 1)


# --------------------------------------------------------------------------- #
# Orchestrator
# --------------------------------------------------------------------------- #
class ParseResponseTests(unittest.TestCase):
    def test_raw_json(self):
        self.assertEqual(
            parse_response('{"message": "hi", "files": [], "handoff": "reviewer"}'),
            {"message": "hi", "files": [], "handoff": "reviewer"},
        )

    def test_fenced_block_containing_fences_in_content(self):
        text = 'Sure!\n```json\n{"message": "a", "files": [{"path": "r.md", "content": "```x```"}]}\n```'
        self.assertEqual(parse_response(text)["files"][0]["content"], "```x```")

    def test_first_of_several_fenced_blocks(self):
        text = '```\n{"message": "one"}\n```\nand\n```\n{"message": "two"}\n```'
        self.assertEqual(parse_response(text)["message"], "one")

    def test_null_files_and_empty_handoff_normalized(self):
        self.assertEqual(parse_response('{"message": "m", "files": null, "handoff": ""}'),
                         {"message": "m", "files": [], "handoff": None})

    def test_rejects_wrong_types_and_shapes(self):
        for bad in ['"a string"', "[1, 2]", '{"files": []}', '{"message": {"x": 1}}',
                    '{"message": "m", "files": {}}', '{"message": "m", "handoff": ["a"]}', "not json", "", None]:
            with self.assertRaises(ValueError, msg=repr(bad)):
                parse_response(bad)


class OrchestratorTests(TmpDirCase):
    def setUp(self):
        super().setUp()
        self.config = make_config(self.tmp)
        self.mb = Mailboard(self.config.settings.mailboard_file)
        self.orch = Orchestrator(self.config, self.mb)
        self.ws = self.config.settings.workspace_dir

    def assert_rejected_without_side_effects(self, files, message="m"):
        before = sorted(p.relative_to(self.ws).as_posix() for p in self.ws.rglob("*"))
        with self.assertRaises(ValueError):
            self.orch.apply_turn("architect", message, files, None)
        self.assertEqual(sorted(p.relative_to(self.ws).as_posix() for p in self.ws.rglob("*")), before)
        self.assertEqual(self.mb.entries(), [])

    def test_bad_entry_anywhere_means_nothing_is_written(self):
        self.assert_rejected_without_side_effects([{"path": "ok.txt", "content": "x"}, {"path": "../evil", "content": "x"}])
        self.assert_rejected_without_side_effects([{"path": "", "content": "x"}])
        self.assert_rejected_without_side_effects([{"path": ".", "content": "x"}])
        self.assert_rejected_without_side_effects([{"path": "a.txt", "content": None}])
        self.assert_rejected_without_side_effects(["not a dict"])
        self.assert_rejected_without_side_effects([{"path": "sub", "content": "x"}, {"path": "sub/f", "content": "y"}])
        self.assert_rejected_without_side_effects([{"path": "sub/f", "content": "y"}, {"path": "sub", "content": "x"}])
        self.assert_rejected_without_side_effects([{"path": "a.txt", "content": "1"}, {"path": "a.txt", "content": "2"}])
        self.assert_rejected_without_side_effects([], message={"not": "a string"})

    def test_writes_files_with_diffs_and_logs_the_turn(self):
        entry = self.orch.apply_turn("architect", "init", [{"path": "src/app.py", "content": "print(1)\n"}], None)
        self.assertEqual((self.ws / "src/app.py").read_text(), "print(1)\n")
        self.assertEqual(entry["files"][0]["action"], "created")
        entry = self.orch.apply_turn("architect", "edit", [{"path": "src/app.py", "content": "print(2)\n"}], None)
        self.assertEqual(entry["files"][0]["action"], "modified")
        self.assertIn("-print(1)", entry["files"][0]["diff"])

    def test_handoff_is_case_insensitive_and_unknown_names_are_dropped(self):
        self.assertEqual(self.orch.apply_turn("architect", "m", [], "Reviewer")["handoff"], "reviewer")
        entry = self.orch.apply_turn("architect", "m", [], "ghost")
        self.assertIsNone(entry["handoff"])
        self.assertIn("'ghost' ignored", entry["message"])
        self.assertIsNone(self.mb.next_agent)

    def test_stale_next_agent_falls_back_to_first_agent(self):
        self.mb._write({**self.mb.state(), "next_agent": "removed-agent"})
        self.assertEqual(self.orch.prepare_turn()["agent"]["name"], "architect")

    def test_prompt_includes_file_contents_recent_first_within_budget(self):
        self.orch.apply_turn("architect", "m", [{"path": "a.py", "content": "A" * 10}], None)
        self.orch.apply_turn("architect", "m", [{"path": "z.py", "content": "Z" * 10}], None)
        prompt = self.orch.prepare_turn("reviewer")["user_prompt"]
        self.assertIn('<file path="z.py">\nZZZZZZZZZZ\n</file>', prompt)
        self.assertLess(prompt.index('path="z.py"'), prompt.index('path="a.py"'))

    def test_file_contents_skips_binary_and_notes_over_budget(self):
        (self.ws / "img.bin").write_bytes(b"\xff\xd8\xff\x00")
        (self.ws / "big.txt").write_text("x" * 50)
        (self.ws / "small.txt").write_text("hi")
        shown, omitted = read_files(self.ws, budget=20)
        self.assertEqual(shown, {"small.txt": "hi"})
        self.assertEqual(omitted, ["big.txt (50 chars, over the context budget)", "img.bin (binary)"])

    def test_agent_written_dotfiles_are_visible_but_tooling_dirs_are_not(self):
        self.orch.apply_turn("architect", "m", [{"path": ".gitignore", "content": "dist/\n"}], None)
        (self.ws / ".git").mkdir()
        (self.ws / ".git" / "HEAD").write_text("ref: refs/heads/main")
        (self.ws / "node_modules" / "pkg").mkdir(parents=True)
        (self.ws / "node_modules" / "pkg" / "index.js").write_text("x")
        tree = build_file_tree(self.ws)
        prompt = self.orch.prepare_turn("reviewer")["user_prompt"]
        self.assertIn(".gitignore", tree)
        self.assertIn('<file path=".gitignore">\ndist/', prompt)
        for noise in (".git/", "HEAD", "node_modules", "refs/heads"):
            self.assertNotIn(noise, tree)
            self.assertNotIn(noise, prompt)

    def test_take_turn_requires_client_key_when_configured(self):
        with self.assertRaisesRegex(ValueError, "requires your own anthropic API key"):
            self.orch.take_turn("architect", credentials={})

    def test_take_turn_end_to_end_with_mocked_provider(self):
        reply = json.dumps({"message": "made it", "files": [{"path": "x.txt", "content": "hi"}], "handoff": "reviewer"})
        with mock.patch("agentbridge.orchestrator.chat", return_value=reply) as chat:
            entry = self.orch.take_turn("architect", credentials={"anthropic": "sk-test"})
        self.assertEqual(chat.call_args.kwargs["credential"], "sk-test")
        self.assertEqual(len(chat.call_args.kwargs["cache_points"]), 1)
        self.assertIn(RESPONSE_CONTRACT.strip(), chat.call_args.args[2])
        self.assertEqual((self.ws / "x.txt").read_text(), "hi")
        self.assertEqual(entry["handoff"], "reviewer")

    def test_run_honors_zero_turns(self):
        self.assertEqual(self.orch.run(max_turns=0), [])


class PromptOrderTests(TmpDirCase):
    """Providers bill the start of a prompt at a fraction of the price while
    it's the same as last time, so what changes every turn has to come last."""

    def setUp(self):
        super().setUp()
        self.config = make_config(self.tmp)
        self.config.settings.max_ledger_context = 2  # a file is "recent" for two turns
        self.orch = Orchestrator(self.config, Mailboard(self.config.settings.mailboard_file))
        self.orch.mailboard.set_task("build it")
        self.ws = self.config.settings.workspace_dir

    def turn(self, **files):
        self.orch.apply_turn("architect", "did it", [{"path": k, "content": v} for k, v in files.items()], None)

    def stable_part(self):
        prepared = self.orch.prepare_turn("reviewer")
        return prepared["user_prompt"][: prepared["cache_points"][-1]]

    def test_parts_come_in_order_of_how_rarely_they_change(self):
        (self.ws / "never.py").write_text("NEVER")
        self.turn(old="OLD")
        self.turn(new1="NEW1")
        self.turn(new2="NEW2")
        prepared = self.orch.prepare_turn("reviewer")
        self.assertLess(prepared["system"].index("Respond with a single JSON object"), prepared["system"].rindex("r"))
        self.assertTrue(prepared["system"].rstrip().endswith("\n\nr"))  # the role make_config gives every agent
        prompt = prepared["user_prompt"]
        order = [prompt.index(part) for part in (
            "TASK:\nbuild it", ">\nNEVER\n<", ">\nOLD\n<", "FILE TREE", "never.py (5 bytes)", ">\nNEW2\n<", ">\nNEW1\n<", "LEDGER", "did it")]
        self.assertEqual(order, sorted(order))
        self.assertTrue(prompt[: prepared["cache_points"][-1]].endswith(">\nOLD\n</file>\n\n"))

    def test_stable_part_is_the_same_until_one_of_its_files_changes(self):
        for name in ("b", "c", "d"):
            (self.ws / name).write_text(name * 5)
        self.turn(a="1")
        self.turn(k="1")
        before = self.stable_part()
        self.turn(k="2")
        self.turn(a="2", k="3")
        self.assertEqual(self.stable_part(), before)
        # Two turns later "a" is no longer recent. It goes behind the files
        # that were already there, not before them as its name would have it.
        self.turn(k="4")
        self.turn(k="5")
        self.assertEqual(self.stable_part(), before + '<file path="a">\n2\n</file>\n\n')
        # Changing "c" leaves everything up to "b" as it was.
        self.turn(c="new")
        self.assertTrue(self.stable_part().startswith(before[: before.index('<file path="c">')]))
        self.assertNotIn('path="c"', self.stable_part())

    def test_budget_still_goes_to_recently_changed_files_first(self):
        self.config.settings.max_file_context_chars = 20
        for name in ("a", "b"):
            (self.ws / name).write_text(name * 10)
        self.turn(z="z" * 10)
        prompt = self.orch.prepare_turn("reviewer")["user_prompt"]
        self.assertIn('<file path="z">', prompt)
        self.assertIn('<file path="a">', prompt)
        self.assertNotIn('<file path="b">', prompt)
        self.assertIn("Not shown: b (10 chars, over the context budget)", prompt)

        self.assertGreater(prompt.index("Not shown: "), prompt.index("FILE TREE"))

    def test_odd_entries_from_long_ago_do_no_harm(self):
        ledger = self.orch.mailboard.state()
        ledger["entries"] = [None, "x", {"files": None}, {"files": 5}, {"files": [None, {"path": None}, {"path": ["a"]}]}]
        self.orch.mailboard.path.write_text(json.dumps(ledger))
        self.turn(a="1")
        self.turn(b="1")
        self.assertIn('<file path="a">', self.orch.prepare_turn("reviewer")["user_prompt"])

    def test_empty_workspace(self):
        prepared = self.orch.prepare_turn("reviewer")
        self.assertEqual(prepared["user_prompt"].count("(none)"), 2)
        self.assertEqual(prepared["cache_points"], [prepared["user_prompt"].index("(none)")])


class WorkspaceScanTests(TmpDirCase):
    def setUp(self):
        super().setUp()
        self.config = make_config(self.tmp)
        self.orch = Orchestrator(self.config, Mailboard(self.config.settings.mailboard_file))
        self.ws = self.config.settings.workspace_dir

    def write(self, *paths):
        for path in paths:
            (self.ws / path).parent.mkdir(parents=True, exist_ok=True)
            (self.ws / path).write_text(path)

    def plain_scan(self):
        """What scan() has to match: list everything, then drop what's ignored."""
        return [p for p in sorted(self.ws.rglob("*")) if not set(p.relative_to(self.ws).parts) & orchestrator.IGNORED_DIRS]

    def test_same_paths_in_the_same_order_as_listing_everything(self):
        self.write("b.py", "a/z.py", "a.py", "a/b/c.py", "a-b/x", "A/x", "src/node_modules/p/i.js", ".git/HEAD", ".gitignore",
                   "docs/venv", "venvs/x", "a/__pycache__/m.pyc")  # docs/venv is a file, hidden like the folder
        (self.ws / "empty").mkdir()
        try:
            (self.ws / "link").symlink_to(self.ws / "a", target_is_directory=True)  # listed, but not entered
        except OSError:
            pass  # Windows without the privilege
        paths = scan(self.ws)
        self.assertEqual(paths, self.plain_scan())
        names = [p.relative_to(self.ws).as_posix() for p in paths]
        self.assertIn("empty", names)
        self.assertNotIn("docs/venv", names)
        self.assertFalse([n for n in names if n.startswith("link/")])

    def test_ignored_folders_are_never_opened(self):
        self.write("app.py", "node_modules/a/b/c.js", "src/.git/objects/x", "src/ok.py")
        opened, real = [], os.scandir
        with mock.patch("os.scandir", side_effect=lambda path: opened.append(Path(path).name) or real(path)):
            self.orch.prepare_turn("architect")
        self.assertEqual(sorted(opened), ["src", "ws"])  # and each of the others once

    def test_tree_is_cut_off_at_the_limit(self):
        self.write("a", "b", "c")
        self.assertEqual(build_file_tree(self.ws, max_entries=4), "a (1 bytes)\nb (1 bytes)\nc (1 bytes)")
        self.assertEqual(build_file_tree(self.ws, max_entries=2), "a (1 bytes)\nb (1 bytes)\n... (truncated)")

    def test_file_deleted_after_the_scan_is_left_out(self):
        self.write("a", "b", "c/d")
        paths = scan(self.ws)
        (self.ws / "a").unlink()
        shutil.rmtree(self.ws / "c")
        self.assertEqual(build_file_tree(self.ws, paths=paths), "b (1 bytes)")
        self.assertEqual(read_files(self.ws, 100, paths=paths), ({"b": "b"}, []))

    def test_ledger_is_read_once_per_prompt(self):
        with mock.patch.object(Mailboard, "_read", autospec=True, side_effect=Mailboard._read) as read:
            self.orch.prepare_turn()
            self.orch.prepare_turn("reviewer")
        self.assertEqual(read.call_count, 2)


class StaleTurnTests(TmpDirCase):
    """A turn is only applied if no other turn was, since its prompt was built."""

    def setUp(self):
        super().setUp()
        self.config = make_config(self.tmp, require_client_keys=False)
        self.mb = Mailboard(self.config.settings.mailboard_file)
        self.orch = Orchestrator(self.config, self.mb)
        self.ws = self.config.settings.workspace_dir
        (self.ws / "a.txt").write_text("0")

    def write(self, text, version=None, handoff=None):
        return self.orch.apply_turn("architect", text, [{"path": "a.txt", "content": text}], handoff, version)

    def messages(self):
        return [e["message"] for e in self.mb.entries()]

    def assert_stale(self, version):
        before = (self.mb.state(), (self.ws / "a.txt").read_text())
        with self.assertRaisesRegex(StaleTurnError, "workspace changed .* Run the turn again"):
            self.write("stale", version, "reviewer")
        self.assertEqual((self.mb.state(), (self.ws / "a.txt").read_text()), before)

    def interrupted_chat(self, *others):
        """A provider during whose calls other turns are applied, for as long
        as there are any in `others`."""
        others = list(others)

        def chat(*args, **kwargs):
            if others:
                self.write(others.pop(0))
            return json.dumps({"message": "mine", "files": [], "handoff": "reviewer"})

        return mock.patch("agentbridge.orchestrator.chat", chat)

    def test_run_takes_a_rejected_turn_again(self):
        stale = []
        with self.interrupted_chat("other 1", "other 2"):
            results = self.orch.run(max_turns=4, start_agent="architect", on_stale=stale.append)
        self.assertEqual([e["agent"] for e in results], ["architect", "reviewer"])
        self.assertEqual(self.messages(), ["other 1", "other 2", "mine", "mine"])
        self.assertEqual([type(e) for e in stale], [StaleTurnError] * 2)

    def test_run_without_a_named_agent_stays_with_the_queued_one(self):
        self.write("0", handoff="reviewer")
        with self.interrupted_chat("other"):  # which leaves nobody queued
            results = self.orch.run(max_turns=2)
        self.assertEqual([e["agent"] for e in results], ["reviewer"])

    def test_command_line_says_that_a_turn_is_run_again(self):
        self.mb.set_task("t")
        args = types.SimpleNamespace(config=None, task=None, turns=2, agent="architect")
        with self.interrupted_chat("other"), mock.patch("agentbridge.__main__.load_config", return_value=self.config), \
             contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            cmd_run(args)
        self.assertEqual(err.getvalue(), "The workspace changed while architect was working, so this turn wasn't applied. Running it again.\n")
        self.assertEqual(out.getvalue(), "[2] architect: mine\n")

    def test_run_that_ends_on_a_rejected_turn_says_so(self):
        with self.interrupted_chat("other 1", "other 2"), self.assertRaises(StaleTurnError):
            self.orch.run(max_turns=2, start_agent="architect")
        self.assertEqual(self.messages(), ["other 1", "other 2"])

    def test_same_version_if_the_ledger_was_only_saved_again(self):
        self.write("1")
        version = ledger_version(self.mb.state())
        self.mb.path.write_text(json.dumps(self.mb.state(), sort_keys=True))
        self.assertEqual(ledger_version(self.mb.state()), version)
        self.assertEqual(ledger_version({"entries": None}), ledger_version({}))
        self.mb.path.write_text('{"entries": null}')
        self.write("2", self.orch.prepare_turn()["version"])
        self.assertEqual(self.messages(), ["2"])

    def test_applied_if_nothing_happened_since(self):
        for text in ("1", "2"):
            self.write(text, self.orch.prepare_turn("architect")["version"])
        self.assertEqual(self.messages(), ["1", "2"])

    def test_rejected_after_another_turn(self):
        version = self.orch.prepare_turn("architect")["version"]
        self.write("1")
        self.assert_stale(version)
        self.orch.apply_turn("reviewer", "only a message", [], None)
        self.assert_stale(self.orch.prepare_turn("architect")["version"][:-1])  # nor is a made-up version accepted
        self.write("2", self.orch.prepare_turn("architect")["version"])
        self.assertEqual(self.messages(), ["1", "only a message", "2"])

    def test_without_a_version_it_is_applied_as_before(self):
        self.write("1")
        self.write("2")
        self.assertEqual(self.messages(), ["1", "2"])

    def test_rejected_after_the_ledger_was_reset(self):
        self.write("1")
        version = self.orch.prepare_turn("architect")["version"]
        self.mb.path.unlink()
        Mailboard(self.mb.path)
        self.assert_stale(version)
        self.write("another first turn")  # the same id again, probably in the same second
        self.assert_stale(version)

    def test_task_can_change_meanwhile(self):
        version = self.orch.prepare_turn("architect")["version"]
        self.mb.set_task("something else")
        self.write("1", version)
        self.assertEqual(self.messages(), ["1"])

    def test_rejected_if_the_other_turn_came_while_the_prompt_was_built(self):
        # The ledger is read before the files, so this prompt has the old
        # ledger with a new file, and mustn't pass for up to date.
        def scan_later(root):
            self.write("1")
            return scan(root)

        with mock.patch.object(orchestrator, "scan", side_effect=scan_later):
            prepared = self.orch.prepare_turn("architect")
        self.assertIn('<file path="a.txt">\n1\n</file>', prepared["user_prompt"])
        self.assert_stale(prepared["version"])

    def test_take_turn_rejects_a_reply_that_comes_too_late(self):
        def slow_chat(*args, **kwargs):
            if not self.mb.entries():
                self.write("1")
            return json.dumps({"message": "from the agent", "files": [{"path": "a.txt", "content": "agent"}]})

        with mock.patch("agentbridge.orchestrator.chat", side_effect=slow_chat):
            with self.assertRaises(StaleTurnError):
                self.orch.take_turn("architect")
            self.assertEqual((self.messages(), (self.ws / "a.txt").read_text()), (["1"], "1"))
            self.orch.take_turn("architect")
        self.assertEqual((self.messages(), (self.ws / "a.txt").read_text()), (["1", "from the agent"], "agent"))

    def test_only_one_of_many_simultaneous_turns_is_applied(self):
        def run(n, version, start, outcomes):
            start.wait()
            try:
                self.write(str(n), version)
                outcomes[n] = "applied"
            except StaleTurnError:
                outcomes[n] = "stale"

        for turn in range(1, 11):
            version, start, outcomes = self.orch.prepare_turn("architect")["version"], threading.Barrier(8), [None] * 8
            threads = [threading.Thread(target=run, args=(n, version, start, outcomes)) for n in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(sorted(outcomes), ["applied"] + ["stale"] * 7)
            self.assertEqual((self.ws / "a.txt").read_text(), str(outcomes.index("applied")))
            self.assertEqual(len(self.mb.entries()), turn)


class EditTests(TmpDirCase):
    """files entries of the form {"path", "edits": [{"find", "replace"}]}."""

    APP = "import os\n\ndef one():\n    return 1\n\ndef two():\n    return 2\n"

    def setUp(self):
        super().setUp()
        self.config = make_config(self.tmp)
        self.mb = Mailboard(self.config.settings.mailboard_file)
        self.orch = Orchestrator(self.config, self.mb)
        self.ws = self.config.settings.workspace_dir
        (self.ws / "app.py").write_text(self.APP)

    def snapshot(self):
        return {p.relative_to(self.ws).as_posix(): p.is_file() and p.read_bytes() for p in self.ws.rglob("*")}

    def assert_rejected(self, files, error):
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, error):
            self.orch.apply_turn("architect", "m", files, "reviewer")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.mb.entries(), [])
        self.assertIsNone(self.mb.next_agent)

    def assert_edits_rejected(self, edits, error):
        self.assert_rejected([{"path": "app.py", "edits": edits}], error)

    def test_edit_changes_only_the_matched_text(self):
        entry = self.orch.apply_turn("architect", "m", [{"path": "app.py", "edits": [{"find": "return 1", "replace": "return 10"}]}], None)
        self.assertEqual((self.ws / "app.py").read_text(), self.APP.replace("return 1", "return 10"))
        self.assertEqual([(f["path"], f["action"]) for f in entry["files"]], [("app.py", "modified")])
        changed = [line for line in entry["files"][0]["diff"].splitlines() if line[0] in "+-" and line[:3] not in ("+++", "---")]
        self.assertEqual(changed, ["-    return 1", "+    return 10"])

    def test_edit_waits_for_a_turn_that_is_halfway_through_writing_the_file(self):
        # It would otherwise find its text in the half that's there already,
        # and save that half as the whole file.
        real, halfway = Path.write_text, threading.Event()

        def slow_write(path, text, **kwargs):
            real(path, text[: len(text) // 2], **kwargs)
            halfway.set()
            time.sleep(0.05)
            return real(path, text, **kwargs)

        with mock.patch.object(Path, "write_text", slow_write):
            other = threading.Thread(target=self.orch.apply_turn, args=(
                "architect", "m", [{"path": "app.py", "content": self.APP + "# end\n"}], None))
            other.start()
            self.assertTrue(halfway.wait(5))
            self.orch.apply_turn("reviewer", "m", [{"path": "app.py", "edits": [{"find": "import os", "replace": "import re"}]}], None)
            other.join()
        self.assertEqual((self.ws / "app.py").read_text(), self.APP.replace("import os", "import re") + "# end\n")
        self.assertEqual([e["agent"] for e in self.mb.entries()], ["architect", "reviewer"])

    def test_simultaneous_edits_of_one_file_all_land(self):
        lines = [f"line {n:02}\n" for n in range(12)]
        (self.ws / "b.txt").write_text("".join(lines))
        start = threading.Barrier(len(lines))

        def edit(line):
            start.wait()
            self.orch.apply_turn("architect", "m", [{"path": "b.txt", "edits": [{"find": line, "replace": line.upper()}]}], None)

        threads = [threading.Thread(target=edit, args=(line,)) for line in lines]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((self.ws / "b.txt").read_text(), "".join(lines).upper())
        self.assertEqual(len(self.mb.entries()), 12)

    @unittest.skipIf(mailboard.fcntl is None, "needs a lock between processes")
    def test_edits_from_separate_processes_all_land(self):
        (self.ws / "b.txt").write_text("".join(f"line {n}-{i}.\n" for n in range(3) for i in range(15)))
        script = """if True:
            import sys
            from pathlib import Path
            from agentbridge.config import AgentConfig, Config, Settings
            from agentbridge.mailboard import Mailboard
            from agentbridge.orchestrator import Orchestrator
            ws, ledger, n = sys.argv[1:]
            config = Config([AgentConfig("a", "ollama", "m", "r")], Settings(Path(ws), Path(ledger), 6, 20, False))
            orch = Orchestrator(config, Mailboard(ledger))
            print("ready", flush=True)
            sys.stdin.readline()
            for i in range(15):
                find = f"line {n}-{i}."
                orch.apply_turn("a", "m", [{"path": "b.txt", "edits": [{"find": find, "replace": find.upper()}]}], None)
        """
        workers = [subprocess.Popen([sys.executable, "-c", script, self.ws, self.mb.path, str(n)], text=True,
                                    cwd=Path(__file__).resolve().parent.parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                   for n in range(3)]
        for w in workers:
            self.assertEqual(w.stdout.readline(), "ready\n")
        for w in workers:
            w.stdin.write("go\n")
            w.stdin.flush()
        for w in workers:
            w.communicate(timeout=30)
            self.assertEqual(w.returncode, 0)
        self.assertEqual((self.ws / "b.txt").read_text().count("LINE"), 45)
        self.assertEqual(len(self.mb.entries()), 45)

    def test_write_that_fails_halfway_is_recorded_and_frees_the_ledger(self):
        real = Path.write_text

        def disk_full(path, *args, **kwargs):
            if path.name == "b.txt":
                raise OSError(28, "No space left on device")
            return real(path, *args, **kwargs)

        files = [{"path": "a.txt", "content": "1"}, {"path": "b.txt", "content": "1"}]
        with mock.patch.object(Path, "write_text", disk_full), self.assertRaises(OSError):
            self.orch.apply_turn("architect", "half", files, None)
        self.assertEqual([f["path"] for f in self.mb.entries()[0]["files"]], ["a.txt"])
        # In a thread, so that a lock that's still held fails the test instead of hanging it.
        again = threading.Thread(target=self.orch.apply_turn, args=("architect", "again", files, None), daemon=True)
        again.start()
        again.join(5)
        self.assertFalse(again.is_alive())
        self.assertEqual([len(e["files"]) for e in self.mb.entries()], [1, 2])

    def test_ledger_that_is_not_one_stops_the_turn(self):
        for text in ("null", "[]", '{"entries": "x"}', '{"entries": {"a": 1}}'):
            self.mb.path.write_text(text)
            with self.assertRaisesRegex(ValueError, "doesn't hold a ledger"):
                self.orch.apply_turn("architect", "m", [{"path": "new.txt", "content": "x"}], None)
            self.assertFalse((self.ws / "new.txt").exists())

    def test_all_diffs_of_a_turn_share_one_time_limit(self):
        old = "".join(f"row {n}\n" for n in range(6000))
        new = "".join(f"new {n}\n" if n % 2 else f"row {n}\n" for n in range(6000))
        names = [f"{n}.txt" for n in range(6)]
        for name in names:
            (self.ws / name).write_text(old)
        started = time.monotonic()
        with mock.patch.object(orchestrator, "MAX_DIFF_SECONDS", 0.2):
            entry = self.orch.apply_turn("architect", "m", [{"path": name, "content": new} for name in names], None)
        self.assertLess(time.monotonic() - started, 1)  # not 6 x 0.2 s
        self.assertEqual(len(entry["files"]), 6)
        self.assertIn("\n@@ -1,6000 +1,6000 @@\n", entry["files"][-1]["diff"])

    def test_diff_shows_the_change_with_the_right_line_numbers(self):
        old = [f"{n}\n" for n in range(1, 41)]
        for new in (old[:19] + ["x\n"] + old[20:], old[:19] + old[20:], old + ["end"], ["start\n"] + old, old[:5] + ["x\n"] + old[5:30], []):
            expected = "".join(difflib.unified_diff(old, new, fromfile="a/f", tofile="b/f"))
            self.assertEqual(diff_for("".join(old), "".join(new), "f"), expected)

    def test_diff_of_tiny_files(self):
        self.assertEqual(diff_for("x\n", "x\nx\n", "f"), "--- a/f\n+++ b/f\n@@ -1 +1,2 @@\n x\n+x\n")
        self.assertEqual(diff_for(None, "x\n", "f"), "--- a/f\n+++ b/f\n@@ -0,0 +1 @@\n+x\n")
        self.assertEqual((diff_for("", "", "f"), diff_for("x\n", "x\n", "f")), ("", ""))

    def test_diff_keeps_the_unchanged_lines_that_patch_tools_need(self):
        # Three on either side, unless the file ends first.
        diff = diff_for("\n" * 5, "\na\na\n" + "\n" * 4, "f")
        self.assertEqual(diff, "--- a/f\n+++ b/f\n@@ -1,4 +1,6 @@\n \n+a\n+a\n \n \n \n")

    def test_diff_of_many_functions_shows_only_what_changed(self):
        old = [line for n in range(2000) for line in (f"def f{n}():\n", f"    return {n}\n", "\n", "\n")]
        diff = diff_for("".join(old), "".join(["def first():\n"] + old[1:-1] + ["# end\n"]), "f")
        self.assertEqual([line for line in diff.splitlines()[2:] if line[0] in "-+"], ["-def f0():", "+def first():", "-", "+# end"])

    def test_diff_of_a_huge_repetitive_file_is_quick(self):
        old = [f"{n % 150}\n" for n in range(100_000)]
        started = time.monotonic()
        self.assertIn("\n@@ -49998,6 +49998,7 @@\n", diff_for("".join(old), "".join(old[:50_000] + ["x\n"] + old[50_000:]), "f"))
        diff = diff_for("".join(old), "".join(["x\n"] + old + ["y\n"]), "f")
        self.assertLess(time.monotonic() - started, 3)
        self.assertIn("\n@@ -1,100000 +1,100002 @@\n-0\n", diff)
        self.assertTrue(diff.endswith("\n+y\n"))
        # Few equal lines, but in an order that takes difflib 20 seconds.
        old = [f"{n % 8500}\n" for n in range(17_000)]
        started = time.monotonic()
        diff = diff_for("".join(old), "".join(sorted(old, key=int)), "f")
        self.assertLess(time.monotonic() - started, 5)
        # As many lines come out as went in, and the sums say which.
        removed, added = (sum(int(line[1:]) for line in diff.splitlines()[2:] if line[0] == sign) for sign in "-+")
        self.assertEqual(removed, added)

    def test_ledger_without_entries_gets_them(self):
        for ledger in ({}, {"entries": None}):
            self.mb.path.write_text(json.dumps(ledger))
            self.assertEqual(self.orch.apply_turn("architect", "m", [{"path": "a.txt", "content": "x"}], None)["id"], 1)

    def test_unusable_path_is_named_and_stops_the_turn(self):
        (self.ws / "loop").symlink_to("loop")
        good = {"path": "good.txt", "content": "x"}
        unusable = ["nul\0", "half a pair \ud800", "x" * 300, "loop"]
        if hasattr(os, "mkfifo"):
            os.mkfifo(self.ws / "pipe")
            unusable.append("pipe")
        for path in unusable:
            with self.subTest(path=path[:20]):
                self.assert_rejected([good, {"path": path, "content": "x"}], re.escape(f"{path!r} can't be used as a path: "))
        with self.assertRaises(ValueError) as caught:
            self.orch._resolve_in_workspace("x" * 300)
        self.assertNotIn(str(self.tmp), str(caught.exception))
        # Nothing outside the workspace is looked at, whatever it's called.
        self.assert_rejected([{"path": "../" + "x" * 300, "content": "x"}], "escapes the workspace")

    def test_edit_of_an_unreadable_file(self):
        with mock.patch.object(Path, "read_bytes", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaisesRegex(ValueError, "app.py can't be read, so it can't be edited: Permission denied"):
                self.orch.apply_turn("architect", "m", [{"path": "app.py", "edits": [{"find": "import os", "replace": ""}]}], None)

    def test_several_edits_are_matched_against_the_original_in_any_order(self):
        # The first edit's replacement contains the second one's find text,
        # and the last edit deletes. None of that may affect the matching.
        self.orch.apply_turn("architect", "m", [{"path": "app.py", "edits": [
            {"find": "return 2", "replace": "return 1 + 1"},
            {"find": "return 1", "replace": "return 1  # one"},
            {"find": "import os\n\n", "replace": ""},
        ]}], None)
        self.assertEqual((self.ws / "app.py").read_text(),
                         "def one():\n    return 1  # one\n\ndef two():\n    return 1 + 1\n")

    def test_edits_and_full_content_in_one_turn(self):
        entry = self.orch.apply_turn("architect", "m", [
            {"path": "app.py", "edits": [{"find": "import os", "replace": "import sys"}]},
            {"path": "docs/new.md", "content": "# New\n"},
        ], None)
        self.assertTrue((self.ws / "app.py").read_text().startswith("import sys\n"))
        self.assertEqual((self.ws / "docs/new.md").read_text(), "# New\n")
        self.assertEqual([f["action"] for f in entry["files"]], ["modified", "created"])

    def test_find_must_match_exactly_once(self):
        self.assert_edits_rejected([{"find": "return 3", "replace": "x"}], r"app\.py: edits\[0\]: 'find' text isn't in the file: 'return 3'")
        self.assert_edits_rejected([{"find": "Return 1", "replace": "x"}], "isn't in the file")  # case matters
        self.assert_edits_rejected([{"find": "   return 1\n    ", "replace": "x"}], "isn't in the file")  # so does whitespace
        self.assert_edits_rejected([{"find": "return", "replace": "x"}], "appears more than once")
        # Text that only exists once an earlier edit has been applied doesn't count.
        self.assert_edits_rejected([{"find": "return 1", "replace": "return ONE"}, {"find": "ONE", "replace": "x"}], r"edits\[1\].*isn't in the file")

    def test_matches_that_overlap_each_other_are_ambiguous(self):
        (self.ws / "app.py").write_text("aaa")
        self.assert_edits_rejected([{"find": "aa", "replace": "b"}], "appears more than once")

    def test_overlapping_edits_are_rejected_and_adjacent_ones_are_not(self):
        self.assert_edits_rejected([{"find": "def one", "replace": "x"}, {"find": "one():", "replace": "y"}], r"edits\[0\] and edits\[1\] change overlapping text")
        self.assert_edits_rejected([{"find": "def one", "replace": "x"}] * 2, "overlapping")
        self.assertEqual(apply_edits("abcd", [{"find": "cd", "replace": "2"}, {"find": "ab", "replace": "1"}], "f"), "12")

    def test_one_bad_entry_means_nothing_is_written(self):
        good = {"path": "app.py", "edits": [{"find": "return 1", "replace": "return 10"}]}
        new = {"path": "new.py", "content": "x"}
        (self.ws / "other.py").write_text("y")
        self.assert_rejected([good, new, {"path": "other.py", "edits": [{"find": "nope", "replace": ""}]}], "other.py")
        self.assert_rejected([good, new, {"path": "../evil", "edits": [{"find": "a", "replace": "b"}]}], "escapes the workspace")
        self.assert_rejected([good, new, {"path": "app.py", "content": "z"}], "more than once in this turn")

    def test_only_existing_text_files_can_be_edited(self):
        edits = [{"find": "a", "replace": "b"}]
        (self.ws / "img.bin").write_bytes(b"a\xff\xd8\x00")
        (self.ws / "folder").mkdir()
        self.assert_rejected([{"path": "missing.py", "edits": edits}], "doesn't exist, so it can't be edited")
        self.assert_rejected([{"path": "img.bin", "edits": edits}], "binary")
        self.assert_rejected([{"path": "folder", "edits": edits}], "is a directory")
        # A file created earlier in the same turn isn't there to edit yet.
        self.assert_rejected([{"path": "a.py", "content": "a"}, {"path": "a.py", "edits": edits}], "more than once in this turn")

    def test_malformed_edits_are_rejected(self):
        for edits, error in [
            ([{"find": "", "replace": "x"}], "non-empty string 'find'"),
            ([{"replace": "x"}], "non-empty string 'find'"),
            ([{"find": 1, "replace": "x"}], "non-empty string 'find'"),
            ([{"find": "return 1"}], "string 'replace'"),
            ([{"find": "return 1", "replace": None}], "string 'replace'"),
            (["return 1"], "must be an object with 'find' and 'replace'"),
            ({"find": "return 1", "replace": "x"}, "must be a list"),
            ("return 1", "must be a list"),
            ([], "needs string 'content' or a non-empty list of 'edits'"),
            (None, "needs string 'content' or a non-empty list of 'edits'"),
        ]:
            with self.subTest(edits=edits):
                self.assert_edits_rejected(edits, error)

    def test_an_entry_uses_content_or_edits_not_both(self):
        edits = [{"find": "return 1", "replace": "return 10"}]
        self.assert_rejected([{"path": "app.py", "content": "x", "edits": edits}], "both 'content' and 'edits'")
        self.assert_rejected([{"path": "app.py"}], "needs string 'content' or")

    def test_unused_key_and_extra_keys_from_the_strict_schema_are_fine(self):
        # What replies look like once a provider enforces RESPONSE_SCHEMA:
        # every entry has both keys, and one of them is empty.
        for unused in (None, ""):
            (self.ws / "app.py").write_text(self.APP)
            self.orch.apply_turn("architect", "m", [
                {"path": "app.py", "content": unused, "edits": [{"find": "return 1", "replace": "return 10", "unique": True}]},
            ], None)
            self.assertEqual((self.ws / "app.py").read_text(), self.APP.replace("return 1", "return 10"))
        for n, (content, unused) in enumerate(itertools.product(("print(1)\n", ""), ([], None))):
            self.orch.apply_turn("architect", "m", [{"path": f"new{n}.py", "content": content, "edits": unused}], None)
            self.assertEqual((self.ws / f"new{n}.py").read_text(), content)

    def test_two_empty_keys_do_not_erase_a_file(self):
        for unused in ([], None):
            self.assert_rejected([{"path": "app.py", "content": "", "edits": unused}], "would erase the file")
        self.orch.apply_turn("architect", "m", [{"path": "app.py", "content": ""}], None)  # what this always meant
        self.assertEqual((self.ws / "app.py").read_text(), "")
        self.orch.apply_turn("architect", "m", [{"path": "app.py", "content": "", "edits": []}], None)  # nothing to erase

    def test_file_text_is_exactly_what_is_between_the_tags(self):
        # The contract tells agents that the line breaks next to the tags
        # aren't part of the file, since a "find" with one too many is refused.
        for text in ("first\nlast", "first\nlast\n"):
            (self.ws / "app.py").write_text(text)
            self.assertIn(f'<file path="app.py">\n{text}\n</file>', self.orch.prepare_turn("architect")["user_prompt"])
        (self.ws / "app.py").write_text("first\nlast")
        self.assert_edits_rejected([{"find": "last\n", "replace": "end\n"}], "isn't in the file")

    def test_repetitive_text_does_not_slow_the_search_down(self):
        start = time.perf_counter()
        with self.assertRaisesRegex(ValueError, "isn't in the file"):
            apply_edits("\n" * 60_000, [{"find": "\n" * 8_000 + "x", "replace": ""}], "f")
        self.assertLess(time.perf_counter() - start, 2)  # milliseconds, but 9 s with a backtracking search

    def test_line_endings_outside_the_edit_are_untouched(self):
        # Agents see every file with \n, so that's what "find" contains.
        (self.ws / "win.txt").write_bytes(b"one\r\ntwo\r\nthree\r\nfour")
        entry = self.orch.apply_turn("architect", "m", [{"path": "win.txt", "edits": [{"find": "two\nthree\n", "replace": "2\n3\n"}]}], None)
        self.assertEqual((self.ws / "win.txt").read_bytes(), b"one\r\n2\r\n3\r\nfour")
        self.assertNotIn("one\n+", entry["files"][0]["diff"])
        self.assertIn("\n one\n-two\n-three\n+2\n+3\n four", entry["files"][0]["diff"])
        (self.ws / "mixed.txt").write_bytes(b"a\r\nb\nc\nd\n")
        self.orch.apply_turn("architect", "m", [{"path": "mixed.txt", "edits": [{"find": "c", "replace": "c1\r\nc2"}]}], None)
        self.assertEqual((self.ws / "mixed.txt").read_bytes(), b"a\r\nb\nc1\nc2\nd\n")
        self.assertEqual(apply_edits("a\rb\rc", [{"find": "b", "replace": "1\n2"}], "f"), "a\r1\r2\rc")
        # The \n inside a \r\n is not a second match for a leading newline.
        self.assertEqual(apply_edits("a\r\nb\r\n", [{"find": "\nb", "replace": "\nB"}], "f"), "a\r\nB\r\n")

    def test_find_is_plain_text_not_a_pattern(self):
        self.assertEqual(apply_edits("a.b a*b $1 \\d", [
            {"find": "a*b", "replace": "\\1"}, {"find": "$1", "replace": "\\g<0>"}, {"find": "\\d", "replace": "\\n"},
        ], "f"), "a.b \\1 \\g<0> \\n")

    def test_text_that_cannot_be_saved_is_rejected_before_writing(self):
        # json.loads accepts half a surrogate pair; writing it to a file fails.
        half = json.loads(r'"\ud83d"')
        self.assert_rejected([{"path": "new.py", "content": "x"}, {"path": "app.py", "content": half}], "can't be saved as UTF-8")
        self.assert_rejected([{"path": "app.py", "edits": [{"find": "return 1", "replace": half}]}], "can't be saved as UTF-8")

    def test_agent_reply_with_edits_end_to_end(self):
        reply = json.dumps({"message": "bump", "handoff": "reviewer", "files": [
            {"path": "app.py", "content": None, "edits": [{"find": "return 1", "replace": "return 10", "unique": True}]},
        ]})
        # Structured or not, parse_response still copes with a fenced reply.
        for text in (reply, f"Here you go:\n```json\n{reply}\n```"):
            (self.ws / "app.py").write_text(self.APP)
            with mock.patch("agentbridge.orchestrator.chat", return_value=text) as chat:
                entry = self.orch.take_turn("architect", credentials={"anthropic": "k"})
            self.assertEqual((self.ws / "app.py").read_text(), self.APP.replace("return 1", "return 10"))
            self.assertEqual(entry["handoff"], "reviewer")
            self.assertEqual(chat.call_args.kwargs["schema"], RESPONSE_SCHEMA)


class ResponseSchemaTests(unittest.TestCase):
    def objects(self, schema):
        if "properties" in schema:
            yield schema
        for child in [*schema.get("properties", {}).values(), *([schema["items"]] if "items" in schema else [])]:
            yield from self.objects(child)

    def test_schema_follows_the_strict_mode_rules(self):
        # Strict structured outputs reject a schema (HTTP 400, so every turn
        # would fail) unless each object requires all of its properties and
        # allows no others.
        found = list(self.objects(RESPONSE_SCHEMA))
        self.assertEqual(len(found), 3)
        for obj in found:
            self.assertEqual(obj["type"], "object")
            self.assertEqual(obj["required"], list(obj["properties"]))
            self.assertIs(obj["additionalProperties"], False)

    def test_contract_tells_agents_when_to_use_edits(self):
        for rule in ('Prefer "edits" for a file that already exists', 'Use "content" for a\nnew file', "appears exactly once",
                     "The line breaks next to the <file> and </file> tags aren't part of the file"):
            self.assertIn(rule, RESPONSE_CONTRACT)

    def test_contract_and_schema_ask_for_the_same_keys(self):
        # Anthropic's docs name a difference between the two as a reason for
        # replies that can't be made to fit the schema.
        in_schema = {key for obj in self.objects(RESPONSE_SCHEMA) for key in obj["properties"]}
        self.assertEqual(set(re.findall(r'"(\w+)": ', RESPONSE_CONTRACT)), in_schema)

    def fits(self, value, schema):
        kinds = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}
        types_ = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if type(value) not in [kinds[t] for t in types_]:
            return False
        if isinstance(value, dict):
            return list(value) == schema["required"] and all(self.fits(v, schema["properties"][k]) for k, v in value.items())
        return not isinstance(value, list) or all(self.fits(v, schema["items"]) for v in value)

    def test_schema_allows_every_kind_of_reply(self):
        edited = {"path": "a", "content": None, "edits": [{"find": "x", "replace": "", "unique": True}]}
        created = {"path": "b", "content": "text", "edits": []}
        for files, handoff in (([edited, created], "reviewer"), ([], None)):  # null ends the run
            self.assertTrue(self.fits({"message": "m", "files": files, "handoff": handoff}, RESPONSE_SCHEMA))
        self.assertFalse(self.fits({"message": "m", "files": edited, "handoff": None}, RESPONSE_SCHEMA))

    def test_edits_do_not_end_in_free_text(self):
        # Anthropic's docs: otherwise a list can stop after its first item.
        edit = RESPONSE_SCHEMA["properties"]["files"]["items"]["properties"]["edits"]["items"]
        self.assertEqual(list(edit["properties"]), ["find", "replace", "unique"])
        self.assertEqual(edit["properties"]["unique"]["type"], "boolean")


# --------------------------------------------------------------------------- #
# Web routes
# --------------------------------------------------------------------------- #
class WebAppTests(TmpDirCase):
    env: dict = {}

    def setUp(self):
        super().setUp()
        for name, limiter in (("_turn_limiter", (20, 60)), ("_task_limiter", (10, 60)), ("_misc_limiter", (120, 60))):
            patcher = mock.patch.object(app_module, name, SlidingWindowLimiter(*limiter))
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, self.env, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.config = make_config(self.tmp)
        self.app = create_app(self.config)
        self.client = self.app.test_client()
        self.ws = self.config.settings.workspace_dir


class RouteTests(WebAppTests):
    def test_state_and_dashboard_headers(self):
        state = self.client.get("/api/state").get_json()
        self.assertTrue(state["ok"])
        self.assertFalse(state["ephemeral_storage"])
        resp = self.client.get("/app")
        self.assertIn("script-src 'self'", resp.headers["Content-Security-Policy"])
        self.assertEqual(resp.headers["X-Frame-Options"], "DENY")

    def test_task_validation_and_rate_limit(self):
        self.assertEqual(self.client.post("/api/task", data='{"task":"x"}', content_type="text/plain").status_code, 400)
        self.assertEqual(self.client.post("/api/task", json={"task": {"a": 1}}).status_code, 400)
        self.assertEqual(self.client.post("/api/task", json={"task": "x" * 20_001}).status_code, 400)
        self.assertEqual(self.client.post("/api/task", json={"task": "build"}).status_code, 200)
        self.assertEqual(self.client.get("/api/state").get_json()["task"], "build")
        codes = [self.client.post("/api/task", json={"task": "t"}).status_code for _ in range(10)]
        self.assertEqual(codes[-1], 429)

    def test_turn_rejects_malformed_bodies(self):
        self.assertEqual(self.client.post("/api/turn", json=[1]).status_code, 400)
        self.assertEqual(self.client.post("/api/turn", json={"keys": ["a"]}).status_code, 400)
        self.assertEqual(self.client.post("/api/turn", json={"agent": 5}).status_code, 400)

    def test_turn_success_and_provider_error(self):
        reply = json.dumps({"message": "ok", "files": []})
        with mock.patch("agentbridge.orchestrator.chat", return_value=reply):
            resp = self.client.post("/api/turn", json={"agent": "architect", "keys": {"anthropic": "k"}})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        with mock.patch("agentbridge.orchestrator.chat", side_effect=ProviderError("upstream down")):
            resp = self.client.post("/api/turn", json={"agent": "architect", "keys": {"anthropic": "k"}})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("upstream down", resp.get_json()["error"])

    def test_ollama_key_from_body_is_never_used(self):
        reply = json.dumps({"message": "ok", "files": []})
        with mock.patch("agentbridge.orchestrator.chat", return_value=reply) as chat:
            self.client.post("/api/turn", json={"agent": "architect", "keys": {"anthropic": "k", "ollama": "http://169.254.169.254"}})
        self.assertEqual(chat.call_args.kwargs["credential"], "k")

    def test_file_endpoint(self):
        (self.ws / "a.txt").write_text("hello")
        (self.ws / "b.bin").write_bytes(b"\xff\x00")
        self.assertEqual(self.client.get("/api/file?path=a.txt").get_json()["content"], "hello")
        self.assertEqual(self.client.get("/api/file?path=b.bin").status_code, 415)
        self.assertEqual(self.client.get("/api/file?path=../mb.json").status_code, 400)
        self.assertEqual(self.client.get("/api/file?path=missing").status_code, 404)

    def test_logout_is_post_only(self):
        self.assertEqual(self.client.get("/auth/logout").status_code, 405)
        self.assertEqual(self.client.post("/auth/logout", json={}).status_code, 200)

    def test_prepare_tells_workers_where_the_stable_parts_end(self):
        (self.config.settings.workspace_dir / "a.py").write_text("x = 1\n")
        body = self.client.get("/api/turn/prepare?agent=architect").get_json()
        self.assertEqual(len(body["cache_points"]), 2)
        self.assertTrue(body["user_prompt"][: body["cache_points"][1]].endswith('<file path="a.py">\nx = 1\n\n</file>\n\n'))

    def test_prepare_includes_the_reply_format_for_workers(self):
        prepared = self.client.get("/api/turn/prepare").get_json()
        # Compared as text: the order of the keys is part of the format, as
        # providers write a reply's keys in that order.
        self.assertEqual(json.dumps(prepared["schema"]), json.dumps(RESPONSE_SCHEMA))

    def test_submit_disabled_on_public_deployment_without_token(self):
        self.assertEqual(self.client.post("/api/turn/submit", json={"agent": "architect"}).status_code, 403)


class PollingTests(WebAppTests):
    def turn(self, handoff=None):
        return Orchestrator(self.config, self.mb).apply_turn("architect", "m", [], handoff)

    def setUp(self):
        super().setUp()
        self.mb = Mailboard(self.config.settings.mailboard_file)

    def state(self, query=""):
        return self.client.get(f"/api/state{query}").get_json()

    def test_since_returns_only_newer_entries(self):
        for _ in range(3):
            self.turn("reviewer")
        full = self.state()
        self.assertEqual([e["id"] for e in full["entries"]], [1, 2, 3])
        self.assertNotIn("since_timestamp", full)  # unchanged without ?since
        for since, expected in ((0, [1, 2, 3]), (1, [2, 3]), (3, [])):
            newer = self.state(f"?since={since}")
            self.assertEqual([e["id"] for e in newer["entries"]], expected)
            timestamp = full["entries"][since - 1]["timestamp"] if since else None
            self.assertEqual(newer, {**full, "entries": full["entries"][since:], "since_timestamp": timestamp, "entry_count": 3})

    def test_since_from_a_ledger_that_was_reset(self):
        self.turn()
        newer = self.state("?since=7")
        self.assertEqual((newer["entries"], newer["since_timestamp"]), ([], None))

    def test_since_after_entries_were_removed_by_hand(self):
        # Entry 2 of 3 is gone, so the next one is number 3 again. A page that
        # has the first number 3 has to notice that there's another.
        times = iter(["t1", "t2", "t3", "t4"])
        with mock.patch("agentbridge.mailboard._now", side_effect=lambda: next(times)):
            for _ in range(3):
                self.turn()
            ledger = self.mb.state()
            del ledger["entries"][1]
            self.mb.path.write_text(json.dumps(ledger))
            self.turn()
        self.assertEqual([(e["id"], e["timestamp"]) for e in self.state()["entries"]], [(1, "t1"), (3, "t3"), (3, "t4")])
        newer = self.state("?since=3")
        self.assertEqual((newer["since_timestamp"], newer["entries"], newer["entry_count"]), ("t4", [], 3))
        # Trimmed at the start, ids even go down: 3 follows 4 and 5.
        ledger["entries"] = [{"id": n, "timestamp": f"u{n}"} for n in (4, 5, 3)]
        self.mb.path.write_text(json.dumps(ledger))
        for since, after in ((4, [5, 3]), (5, [3]), (3, [])):
            self.assertEqual([e["id"] for e in self.state(f"?since={since}")["entries"]], after)

    def test_since_copes_with_entries_edited_by_hand(self):
        entries = [None, "x", {"message": "no id"}, {"id": "2"}, {"id": 5}]
        for ledger, after, timestamp in (({"entries": entries}, [5], None), ({"entries": None}, [], None), ({}, [], None)):
            self.mb.path.write_text(json.dumps(ledger))
            newer = self.state("?since=1")
            self.assertEqual(([e["id"] for e in newer["entries"]], newer["since_timestamp"]), (after, timestamp))
            self.assertEqual(newer["entry_count"], len(ledger.get("entries") or []))
        self.mb.path.write_text(json.dumps({"entries": entries}))
        self.assertIsNone(self.state("?since=5")["since_timestamp"])

    def test_since_has_to_be_a_number(self):
        for bad in ("abc", "", "1.5", "9" * 5000):
            resp = self.client.get(f"/api/state?since={bad}")
            self.assertEqual(resp.status_code, 400, bad[:10])
            self.assertIn("'since' must be", resp.get_json()["error"])

    def test_next_says_whose_turn_it_is_and_nothing_else(self):
        def next_up():
            resp = self.client.get("/api/next")
            self.assertEqual(set(resp.get_json()), {"ok", "next_agent"})
            return resp.get_json()["next_agent"]

        self.assertEqual(next_up(), "architect")  # nothing has happened yet: the first agent
        self.turn("reviewer")
        self.assertEqual(next_up(), "reviewer")
        self.turn(None)
        self.assertIsNone(next_up())  # the run ended, which isn't the first agent's cue
        self.mb.path.write_text(json.dumps({"next_agent": "reviewer", "entries": []}))
        self.assertEqual(next_up(), "reviewer")

    def test_prompt_is_for_the_agent_whose_turn_it_is(self):
        self.turn("reviewer")
        self.assertEqual(Orchestrator(self.config, self.mb).prepare_turn()["agent"]["name"], "reviewer")


class SubmitTokenTests(WebAppTests):
    env = {"WORKER_SUBMIT_TOKEN": "s3cret"}

    def test_token_required_and_checked(self):
        body = {"agent": "architect", "message": "remote turn", "files": [{"path": "w.txt", "content": "w"}]}
        self.assertEqual(self.client.post("/api/turn/submit", json=body).status_code, 401)
        self.assertEqual(self.client.post("/api/turn/submit", json=body, headers={"X-Worker-Token": "nope"}).status_code, 401)
        resp = self.client.post("/api/turn/submit", json=body, headers={"X-Worker-Token": "s3cret"})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual((self.ws / "w.txt").read_text(), "w")

    def test_submit_is_rejected_after_another_turn(self):
        def submit(message, **extra):
            body = {"agent": "architect", "message": message, "files": [{"path": "w.txt", "content": message}], **extra}
            return self.client.post("/api/turn/submit", json=body, headers={"X-Worker-Token": "s3cret"})

        version = self.client.get("/api/turn/prepare?agent=architect").get_json()["version"]
        self.assertEqual(submit("1", version=version).status_code, 200)
        resp = submit("2", version=version)
        self.assertEqual(resp.status_code, 409)
        self.assertRegex(resp.get_json()["error"], "workspace changed .* Run the turn again")
        self.assertEqual((self.ws / "w.txt").read_text(), "1")
        self.assertEqual(submit("2", version="").status_code, 409)
        self.assertEqual(submit("3").status_code, 200)  # an older worker, which sends no version
        self.assertEqual(submit("4", version=None).status_code, 200)
        for bad in (1, ["x"], {}, False):
            resp = submit("5", version=bad)
            self.assertEqual(resp.status_code, 400)
            self.assertIn("'version' must be", resp.get_json()["error"])
        self.assertEqual([e["message"] for e in self.client.get("/api/state").get_json()["entries"]], ["1", "3", "4"])

    def test_turn_on_the_server_is_rejected_after_another_turn(self):
        orch = Orchestrator(self.config, Mailboard(self.config.settings.mailboard_file))

        def slow_chat(*args, **kwargs):
            orch.apply_turn("reviewer", "meanwhile", [], None)
            return '{"message": "too late"}'

        with mock.patch("agentbridge.orchestrator.chat", side_effect=slow_chat):
            resp = self.client.post("/api/turn", json={"agent": "architect", "keys": {"anthropic": "k"}})
        self.assertEqual(resp.status_code, 409)
        self.assertRegex(resp.get_json()["error"], "workspace changed .* Run the turn again")
        self.assertEqual([e["message"] for e in self.client.get("/api/state").get_json()["entries"]], ["meanwhile"])

    def test_submit_accepts_edits_and_explains_a_bad_one(self):
        (self.ws / "app.py").write_text("x = 1\ny = 1\n")

        def submit(edits, **entry):
            body = {"agent": "architect", "message": "m", "files": [{"path": "app.py", "edits": edits, **entry}]}
            return self.client.post("/api/turn/submit", json=body, headers={"X-Worker-Token": "s3cret"})

        resp = submit([{"find": "= 1", "replace": "= 2"}])
        self.assertEqual(resp.status_code, 400)
        self.assertIn("appears more than once", resp.get_json()["error"])
        self.assertEqual(submit("x = 1").status_code, 400)
        self.assertEqual((self.ws / "app.py").read_text(), "x = 1\ny = 1\n")
        self.assertEqual(self.client.get("/api/state").get_json()["entries"], [])

        resp = submit([{"find": "x = 1", "replace": "x = 2"}])
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual((self.ws / "app.py").read_text(), "x = 2\ny = 1\n")
        # The full form, as a worker passes it on from a provider.
        resp = submit([{"find": "x = 2", "replace": "x = 3", "unique": True}], content=None)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual((self.ws / "app.py").read_text(), "x = 3\ny = 1\n")


class LoginGatingTests(TmpDirCase):
    def available(self, env):
        with mock.patch.dict(os.environ, env, clear=True):
            return create_app(make_config(self.tmp)).test_client().get("/api/state").get_json()["google_login_available"]

    def test_login_disabled_without_stable_secret(self):
        with self.assertLogs(level="ERROR"):
            self.assertFalse(self.available({"GOOGLE_CLIENT_ID": "x", "GOOGLE_CLIENT_SECRET": "y"}))
        self.assertTrue(self.available({"GOOGLE_CLIENT_ID": "x", "GOOGLE_CLIENT_SECRET": "y", "FLASK_SECRET_KEY": "s"}))


class SavedKeysRouteTests(WebAppTests):
    env = {"UPSTASH_REDIS_REST_URL": "https://redis.example", "UPSTASH_REDIS_REST_TOKEN": "t",
           "KEY_ENCRYPTION_SECRET": "secret", "FLASK_SECRET_KEY": "s"}

    def sign_in(self):
        with self.client.session_transaction() as sess:
            sess["user"] = {"email": "a@b.c", "sub": "123"}

    def test_requires_sign_in_and_validates_values(self):
        self.assertEqual(self.client.post("/api/keys", json={"keys": {"anthropic": "k"}}).status_code, 401)
        self.sign_in()
        self.assertEqual(self.client.post("/api/keys", json={"keys": {"anthropic": "x" * 301}}).status_code, 400)
        self.assertEqual(self.client.post("/api/keys", json={"keys": {"ollama": "http://x"}}).status_code, 400)
        self.assertEqual(self.client.post("/api/keys", json={"keys": ["a"]}).status_code, 400)

    def test_keystore_failure_is_explained_in_turn_errors(self):
        self.sign_in()
        with mock.patch.object(keystore, "get_keys", side_effect=keystore.KeystoreError("Upstash unreachable")):
            with self.assertLogs(level="WARNING"):
                resp = self.client.post("/api/turn", json={"agent": "architect"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("saved keys couldn't be loaded: Upstash unreachable", resp.get_json()["error"])


# --------------------------------------------------------------------------- #
# Keystore (fake Upstash)
# --------------------------------------------------------------------------- #
class FakeRedis:
    def __init__(self):
        self.data = {}

    def __call__(self, req, timeout=None):
        cmd = json.loads(req.data)
        if cmd[0] == "GET":
            return FakeResp({"result": self.data.get(cmd[1])})
        if cmd[0] == "SET":
            self.data[cmd[1]] = cmd[2]
            return FakeResp({"result": "OK"})
        raise AssertionError(cmd)


class KeystoreTests(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis()
        for p in (
            mock.patch("urllib.request.urlopen", self.redis),
            mock.patch.dict(os.environ, {"UPSTASH_REDIS_REST_URL": "https://r", "UPSTASH_REDIS_REST_TOKEN": "t",
                                         "KEY_ENCRYPTION_SECRET": "one"}),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_round_trip_is_encrypted_at_rest(self):
        keystore.set_keys("u1", {"anthropic": "sk-ant-secret", "evil": "x"})
        self.assertNotIn("sk-ant-secret", json.dumps(self.redis.data))
        self.assertEqual(keystore.get_keys("u1"), {"anthropic": "sk-ant-secret"})
        self.assertEqual(keystore.get_keys("nobody"), {})

    def test_rotated_secret_raises_and_old_ciphertext_is_backed_up(self):
        keystore.set_keys("u1", {"anthropic": "old-key"})
        old_blob = self.redis.data["agentbridge:keys:u1"]
        with mock.patch.dict(os.environ, {"KEY_ENCRYPTION_SECRET": "two"}):
            with self.assertLogs(level="ERROR"), self.assertRaises(keystore.KeystoreError):
                keystore.get_keys("u1")
            with self.assertLogs(level="ERROR"):
                keystore.set_keys("u1", {"anthropic": "new-key"})
            self.assertEqual(keystore.get_keys("u1"), {"anthropic": "new-key"})
        backups = [k for k in self.redis.data if ":undecryptable:" in k]
        self.assertEqual([self.redis.data[k] for k in backups], [old_blob])

    def test_upstash_failures_raise(self):
        cases = [
            lambda req, timeout=None: FakeResp({"error": "WRONGPASS"}),
            mock.Mock(side_effect=TimeoutError()),
            mock.Mock(side_effect=http.client.RemoteDisconnected("x")),
            lambda req, timeout=None: FakeResp(b"<html>"),
        ]
        for effect in cases:
            with mock.patch("urllib.request.urlopen", effect), self.assertRaises(keystore.KeystoreError):
                keystore.get_keys("u1")


# --------------------------------------------------------------------------- #
# Providers, worker, auth, config
# --------------------------------------------------------------------------- #
class ProviderTests(unittest.TestCase):
    def call(self, effect, provider=anthropic_provider):
        with mock.patch("urllib.request.urlopen", effect):
            return provider.chat("m", "s", [{"role": "user", "content": "u"}], credential="k")

    def test_transport_failures_become_provider_errors(self):
        self.enterContext(mock.patch.object(provider_http.time, "sleep"))
        for effect in (mock.Mock(side_effect=TimeoutError()), mock.Mock(side_effect=http.client.RemoteDisconnected("x")),
                       mock.Mock(side_effect=http_error(529, b"overloaded")), lambda *a, **k: FakeResp(b"<html>504</html>")):
            with self.assertRaises(ProviderError):
                self.call(effect)

    def test_anthropic_stop_reasons(self):
        with self.assertRaisesRegex(ProviderError, "cut off"):
            self.call(lambda *a, **k: FakeResp({"stop_reason": "max_tokens", "content": [{"type": "text", "text": "{"}]}))
        with self.assertRaisesRegex(ProviderError, "declined"):
            self.call(lambda *a, **k: FakeResp({"stop_reason": "refusal", "content": []}))
        with self.assertRaisesRegex(ProviderError, "didn't fit the required format"):
            self.call(lambda *a, **k: FakeResp({"stop_reason": "schema_enforcement_failed", "content": [{"type": "text", "text": "{}"}]}))
        reply = {"stop_reason": "end_turn", "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": "{}"}]}
        self.assertEqual(self.call(lambda *a, **k: FakeResp(reply)), "{}")

    def test_anthropic_request_uses_raised_output_limit(self):
        seen = {}

        def capture(req, timeout=None):
            seen.update(json.loads(req.data))
            return FakeResp({"stop_reason": "end_turn", "content": [{"type": "text", "text": "{}"}]})

        self.call(capture)
        self.assertEqual(seen["max_tokens"], anthropic_provider.MAX_TOKENS)
        self.assertGreaterEqual(seen["max_tokens"], 16000)

    def test_openai_null_content_and_length(self):
        with self.assertRaisesRegex(ProviderError, "no content"):
            self.call(lambda *a, **k: FakeResp({"choices": [{"finish_reason": "stop", "message": {"content": None}}]}), openai_provider)
        with self.assertRaisesRegex(ProviderError, "cut off"):
            self.call(lambda *a, **k: FakeResp({"choices": [{"finish_reason": "length", "message": {"content": "{"}}]}), openai_provider)


class RetryTests(unittest.TestCase):
    """The clock is fake: sleeping moves it on, and so does each call."""

    def setUp(self):
        self.now, self.slept, self.requests, self.timeouts = 0.0, [], [], []
        self.enterContext(mock.patch.object(
            provider_http, "time", types.SimpleNamespace(monotonic=lambda: self.now, sleep=self.sleep)))

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def post(self, *outcomes, timeout=60, call_takes=0, optional=None):
        """Calls a provider that answers each attempt with the next outcome:
        an exception to raise or a response."""
        remaining = list(outcomes)
        self.slept, self.requests, self.timeouts = [], [], []

        def urlopen(req, timeout=None):
            self.requests.append(req)
            self.timeouts.append(timeout)
            self.now += call_takes
            outcome = remaining.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with mock.patch("urllib.request.urlopen", urlopen):
            return provider_http.post_json("https://api.test/v1", {"q": 1}, {"x-api-key": "k"}, timeout=timeout, optional=optional)

    @staticmethod
    def breaks_while_reading(error):
        resp = FakeResp({})
        resp.read = mock.Mock(side_effect=error)
        return resp

    def test_transient_failures_are_retried(self):
        for failure in (
            *(http_error(code) for code in (429, 500, 502, 503, 504, 529)),
            http.client.RemoteDisconnected("closed"),
            ConnectionResetError("reset"),
            urllib.error.URLError(ConnectionResetError("reset")),  # while still sending
            urllib.error.URLError(BrokenPipeError()),
            urllib.error.URLError(ssl.SSLEOFError()),
            urllib.error.URLError(ssl.SSLZeroReturnError()),
            self.breaks_while_reading(http.client.IncompleteRead(b"{")),
            self.breaks_while_reading(ConnectionResetError("reset")),
        ):
            with self.subTest(failure=failure):
                self.assertEqual(self.post(failure, FakeResp({"ok": 1})), {"ok": 1})
                self.assertEqual(self.slept, [0.5])

    def test_other_failures_are_not(self):
        for failure in (
            *(http_error(code) for code in (400, 401, 403, 404, 408, 409, 413, 422)),
            http_error(400, headers={"Retry-After": "1"}),
            http_error(500, headers={"x-should-retry": "false"}),
            TimeoutError(),
            urllib.error.URLError(TimeoutError()),
            urllib.error.URLError(ConnectionRefusedError()),  # e.g. Ollama isn't running
            urllib.error.URLError(socket.gaierror()),
        ):
            with self.subTest(failure=failure), self.assertRaises(ProviderError):
                self.post(failure)
            self.assertEqual(self.slept, [])

    def test_gives_up_after_three_attempts(self):
        with self.assertRaisesRegex(ProviderError, r"HTTP 529: busy \(tried 3 times\)"):
            self.post(*(http_error(529, b"busy") for _ in range(3)))
        self.assertEqual(self.slept, [0.5, 1.0])

    def test_a_later_failure_that_is_final_ends_it(self):
        with self.assertRaisesRegex(ProviderError, "HTTP 401"):
            self.post(http_error(503), http_error(401))
        with self.assertRaisesRegex(ProviderError, "didn't respond within 60s"):
            self.post(http_error(503), TimeoutError())

    def test_waits_as_long_as_the_server_asks(self):
        in_nine_seconds = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=9), usegmt=True)
        for header, expected in (("7", 7), ("0.75", 0.75), (in_nine_seconds, 8.5)):
            self.post(http_error(429, headers={"retry-after": header}), FakeResp({}))
            self.assertAlmostEqual(self.slept[0], expected, delta=1, msg=header)
            self.assertGreaterEqual(self.slept[0], 0.5)
        # Nothing usable in it: the normal wait.
        for header in ("0", "-5", "soon", "", "nan", "inf", "Thu, 01 Jan 1970 00:00:00 GMT", "Fri, 99 Foo 2026"):
            self.post(http_error(429, headers={"Retry-After": header}), FakeResp({}))
            self.assertEqual(self.slept, [0.5], header)

    def test_everything_fits_in_one_timeout(self):
        self.post(http_error(500), http_error(500), FakeResp({}), timeout=60, call_takes=10)
        self.assertEqual(self.timeouts, [60, 49.5, 38.5])
        # No time for the wait it asks for, so the error comes back at once.
        with self.assertRaisesRegex(ProviderError, "HTTP 429: slow down.*wait of 90s"):
            self.post(http_error(429, b"slow down", {"Retry-After": "90"}), timeout=60)
        self.assertEqual(self.slept, [])
        # Time for the wait but probably not for an answer.
        with self.assertRaisesRegex(ProviderError, "HTTP 529"):
            self.post(http_error(529), timeout=60, call_takes=45)
        self.assertEqual(self.slept, [])
        self.post(http_error(529), FakeResp({}), timeout=60, call_takes=44)
        self.post(http_error(529), FakeResp({}), timeout=3)

    def test_a_timeout_after_a_retry_still_says_what_went_wrong_first(self):
        with self.assertRaisesRegex(ProviderError, r"didn't respond within 60s \(attempt 2; .*HTTP 429: slow down"):
            self.post(http_error(429, b"slow down", {"Retry-After": "2"}), TimeoutError())

    def test_asking_without_the_option_shares_the_timeout(self):
        with mock.patch.object(provider_http, "_error_body", return_value="q: not supported"):
            self.post(http_error(429), http_error(400), FakeResp({}), timeout=60, call_takes=10, optional="q")
        self.assertEqual(self.timeouts, [60, 49.5, 39.5])
        self.assertEqual([json.loads(r.data) for r in self.requests], [{"q": 1}, {"q": 1}, {}])

    def test_the_option_is_dropped_once_and_leaves_all_retries(self):
        with mock.patch.object(provider_http, "_error_body", return_value="q: not supported"):
            with self.assertRaisesRegex(ProviderError, "HTTP 400"):
                self.post(http_error(400), http_error(400), optional="q")
            self.assertEqual(self.post(http_error(400), http_error(503), http_error(503), FakeResp({"ok": 1}), optional="q"), {"ok": 1})
            with self.assertRaisesRegex(ProviderError, "didn't respond.*q: not supported"):
                self.post(http_error(400), TimeoutError(), optional="q")

    def test_only_an_error_worth_retrying_mentions_the_wait(self):
        with self.assertRaises(ProviderError) as caught:
            self.post(http_error(400, b"bad", {"Retry-After": "5"}))
        self.assertNotIn("wait", str(caught.exception))

    def test_unusable_address_is_not_blamed_on_the_key(self):
        for url in ("http://a..b:1/api/chat", "http://127.0.0.1:1/\u00fc"):
            with self.assertRaisesRegex(ProviderError, "Could not reach http"):
                provider_http.post_json(url, {}, {})

    def test_unusable_key_is_not_shown(self):
        # The real http.client, which rejects the header before sending it.
        with mock.patch("http.client.HTTPSConnection.connect"):
            for key in ("sk-secret\nabc", "sk-secret\u201c"):
                with self.assertRaisesRegex(ProviderError, "The API key has") as caught:
                    provider_http.post_json("https://api.test/v1", {}, {"x-api-key": key})
                self.assertNotIn("secret", str(caught.exception))
                self.assertTrue(caught.exception.__suppress_context__)

    def test_an_error_whose_text_is_cut_off_is_still_that_error(self):
        def cut_off():
            error = http_error(503)
            error.read = mock.Mock(side_effect=ConnectionResetError("reset"))
            return error

        self.assertEqual(self.post(cut_off(), FakeResp({"ok": 1})), {"ok": 1})
        with self.assertRaisesRegex(ProviderError, "HTTP 503"):
            self.post(*(cut_off() for _ in range(3)))

    def test_every_attempt_is_a_new_request(self):
        # Behind a proxy urllib changes a request as it sends it, and a second
        # use would go to the proxy unencrypted, API key included.
        self.post(http_error(500), FakeResp({}))
        first, second = self.requests
        first.set_proxy("proxy:3128", "http")
        second.set_proxy("proxy:3128", "http")
        self.assertEqual((second.type, second._tunnel_host), ("https", "api.test"))
        self.assertEqual((first.data, first.headers), (second.data, second.headers))


class WorkerTests(unittest.TestCase):
    def watch_waits(self, outcomes, poll_interval=5, lowest=False):
        """How long watch() waits after each turn that isn't applied."""
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            if len(waits) == sum(isinstance(o, Exception) for o in outcomes):
                raise KeyboardInterrupt

        with mock.patch.object(worker, "whose_turn", return_value="architect"), \
             mock.patch.object(worker, "run_one_turn", side_effect=outcomes), \
             mock.patch.object(worker.random, "uniform", side_effect=lambda low, high: low if lowest else high) as uniform, \
             mock.patch.object(worker.time, "sleep", sleep), self.assertRaises(KeyboardInterrupt), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            worker.watch("http://h", "architect", poll_interval)
        for call in uniform.call_args_list:
            self.assertEqual(call.args, (0.8, 1))
        return waits

    def test_watch_waits_longer_after_each_rejected_turn(self):
        rejected, failed = worker.WorkerError("changed", status=409), worker.WorkerError("down", status=503)
        applied = {"id": 1, "message": "m", "files": []}
        self.assertEqual(self.watch_waits([rejected] * 7), [10, 20, 40, 80, 120, 120, 120])
        # Only a turn that's applied ends the streak; other failures wait as before.
        self.assertEqual(self.watch_waits([rejected, rejected, failed, rejected, applied, rejected, failed]), [10, 20, 5, 40, 10, 5])
        # Never less than the interval that was asked for.
        for lowest in (False, True):
            self.assertEqual(self.watch_waits([rejected, rejected, failed], 300, lowest), [300, 300, 300])
        self.assertEqual(self.watch_waits([rejected, rejected], lowest=True), [8, 16])
        # Without an interval, there's still a wait after a rejection.
        self.assertEqual(self.watch_waits([rejected, rejected, failed], 0), [2, 4, 0])

    def test_rejection_is_shown_as_the_server_words_it(self):
        error = http_error(409, b'{"ok": false, "error": "The workspace changed. Run the turn again."}')
        with mock.patch("urllib.request.urlopen", side_effect=error), \
             self.assertRaisesRegex(worker.WorkerError, r"HTTP 409: The workspace changed\. Run the turn again\.$"):
            worker.whose_turn("http://h")

    def test_errors_that_are_not_the_servers_own_are_shown_as_they_are(self):
        for body in (b'{"error": {"code": 500}}', b'{"error": null}', b'{"error": ""}', b'["x"]', b"<html>", b"[" * 200_000):
            with mock.patch("urllib.request.urlopen", side_effect=http_error(503, body)), self.assertRaises(worker.WorkerError) as caught:
                worker.whose_turn("http://h")
            self.assertTrue(str(caught.exception).endswith("HTTP 503: " + body.decode()))

    def test_odd_answers_are_worker_errors(self):
        # Anything else would end a watching worker.
        for answer in (b"null", b"[]", b"5", b"<html>"):
            with mock.patch("urllib.request.urlopen", return_value=FakeResp(answer)), self.assertRaises(worker.WorkerError):
                worker.whose_turn("http://h")
        cut_off = http_error(500)
        cut_off.read = mock.Mock(side_effect=http.client.IncompleteRead(b"x"))
        with mock.patch("urllib.request.urlopen", side_effect=cut_off), self.assertRaisesRegex(worker.WorkerError, "HTTP 500"):
            worker.whose_turn("http://h")

    def test_agent_name_is_url_encoded(self):
        seen = []

        def server(req, timeout=None):
            seen.append(req if isinstance(req, str) else req.full_url)
            return FakeResp({"ok": False, "error": "nope"})

        with mock.patch("urllib.request.urlopen", server), self.assertRaises(worker.WorkerError):
            worker.run_one_turn("http://h", "my agent&x=1")
        self.assertEqual(seen[0], "http://h/api/turn/prepare?agent=my+agent%26x%3D1")

    def test_non_json_and_timeouts_are_worker_errors(self):
        for effect in (lambda *a, **k: FakeResp(b"<html>login</html>"), mock.Mock(side_effect=TimeoutError())):
            with mock.patch("urllib.request.urlopen", effect), self.assertRaises(worker.WorkerError):
                worker._get("http://h/api/state")

    def run_turn(self, files, **prepared):
        """One turn against a fake server that answers prepare with `prepared`.
        Returns what was submitted and how the provider was called."""
        posted = {}

        def server(req, timeout=None):
            url = req if isinstance(req, str) else req.full_url
            if "/prepare" in url:
                return FakeResp({"ok": True, "agent": {"name": "architect", "provider": "anthropic", "model": "m"},
                                 "system": "s", "user_prompt": "u", **prepared})
            posted.update(json.loads(req.data))
            return FakeResp({"ok": True, "entry": {"id": 1}})

        with mock.patch("urllib.request.urlopen", server), \
             mock.patch("agentbridge.worker.chat", return_value=json.dumps({"message": "done", "files": files})) as chat, \
             mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "k"}):
            self.assertEqual(worker.run_one_turn("http://h", "architect"), {"id": 1})
        return posted, chat.call_args

    def test_full_turn_against_fake_server(self):
        files = [{"path": "a.py", "content": None, "edits": [{"find": "a", "replace": "b", "unique": True}]}]
        posted, call = self.run_turn(files, schema={"type": "object"}, cache_points=[1], version="v1")
        self.assertEqual(posted["message"], "done")
        self.assertEqual(posted["files"], files)
        self.assertEqual(call.kwargs["schema"], {"type": "object"})
        self.assertEqual(call.kwargs["cache_points"], [1])
        self.assertEqual(posted["version"], "v1")

    def test_older_server_that_only_sends_the_prompt(self):
        # It would write an empty file for {"content": "", "edits": [...]}, so
        # the provider must not be made to reply in that form.
        files = [{"path": "a.py", "content": "x"}]
        posted, call = self.run_turn(files)
        self.assertEqual(posted["files"], files)
        self.assertIsNone(call.kwargs["schema"])
        self.assertIsNone(call.kwargs["cache_points"])
        self.assertIsNone(posted["version"])


class AuthTests(unittest.TestCase):
    def exchange(self, claims):
        responses = iter([FakeResp({"id_token": "tok"}), FakeResp(claims)])
        with mock.patch("urllib.request.urlopen", lambda *a, **k: next(responses)), \
             mock.patch.dict(os.environ, {"GOOGLE_CLIENT_ID": "cid", "GOOGLE_CLIENT_SECRET": "cs"}):
            return auth.exchange_code("code", "https://x/cb")

    def test_valid_token(self):
        claims = {"aud": "cid", "iss": "https://accounts.google.com", "email_verified": "true", "email": "a@b.c", "sub": "1"}
        self.assertEqual(self.exchange(claims), {"email": "a@b.c", "sub": "1"})

    def test_rejects_wrong_audience_issuer_or_unverified_email(self):
        good = {"aud": "cid", "iss": "accounts.google.com", "email_verified": "true", "email": "a@b.c", "sub": "1"}
        for change in ({"aud": "other"}, {"iss": "evil.example"}, {"email_verified": "false"}):
            with self.assertRaises(auth.AuthError, msg=change):
                self.exchange({**good, **change})

    def test_network_failure_is_auth_error(self):
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError()), \
             mock.patch.dict(os.environ, {"GOOGLE_CLIENT_ID": "cid", "GOOGLE_CLIENT_SECRET": "cs"}):
            with self.assertRaises(auth.AuthError):
                auth.exchange_code("code", "https://x/cb")


class ConfigTests(TmpDirCase):
    def load(self, text):
        path = self.tmp / "c.yaml"
        path.write_text(text)
        return config.load_config(path)

    AGENTS = "agents:\n  - {name: a, provider: anthropic, model: m, role: r}\n"

    def test_quoted_false_is_false_and_empty_settings_ok(self):
        self.assertFalse(self.load(self.AGENTS + 'settings:\n  require_client_keys: "false"\n').settings.require_client_keys)
        self.assertTrue(self.load(self.AGENTS + "settings:\n  require_client_keys: true\n").settings.require_client_keys)
        self.assertEqual(self.load(self.AGENTS + "settings:\n").settings.max_turns, 20)

    def test_invalid_bool_is_an_error(self):
        with self.assertRaises(ValueError):
            self.load(self.AGENTS + "settings:\n  require_client_keys: maybe\n")

    def test_committed_configs_load(self):
        root = Path(__file__).resolve().parent.parent
        for name in ("config.example.yaml", "config.deploy.yaml", "config.vercel.yaml"):
            self.assertTrue(config.load_config(root / name).agents, name)


# --------------------------------------------------------------------------- #
# Shared (Upstash) rate limiting
# --------------------------------------------------------------------------- #
class FakeUpstashPipeline:
    """Just enough of Upstash's REST API: POST /pipeline with INCR/EXPIRE."""

    def __init__(self):
        self.counts = {}
        self.calls = 0

    def __call__(self, req, timeout=None):
        assert req.full_url.endswith("/pipeline"), req.full_url
        self.calls += 1
        out = []
        for cmd in json.loads(req.data):
            if cmd[0] == "INCR":
                self.counts[cmd[1]] = self.counts.get(cmd[1], 0) + 1
                out.append({"result": self.counts[cmd[1]]})
            else:
                out.append({"result": 1})
        return FakeResp(out)


class SharedLimiterTests(unittest.TestCase):
    ENV = {"RATE_LIMIT_STORE": "upstash", "UPSTASH_REDIS_REST_URL": "https://r", "UPSTASH_REDIS_REST_TOKEN": "t"}

    def test_two_instances_share_one_count(self):
        from agentbridge.ratelimit import make_limiter

        fake = FakeUpstashPipeline()
        with mock.patch.dict(os.environ, self.ENV), mock.patch("urllib.request.urlopen", fake):
            server_a, server_b = make_limiter("task", 3, 60), make_limiter("task", 3, 60)
            results = [server_a.hit("1.2.3.4"), server_b.hit("1.2.3.4"), server_a.hit("1.2.3.4"), server_b.hit("1.2.3.4")]
            self.assertFalse(make_limiter("task", 3, 60).hit("5.6.7.8"))  # other clients unaffected
        self.assertEqual(results, [False, False, False, True])

    def test_off_by_default_and_fails_open_to_local_limits(self):
        from agentbridge.ratelimit import make_limiter

        with mock.patch.dict(os.environ, {"UPSTASH_REDIS_REST_URL": "https://r", "UPSTASH_REDIS_REST_TOKEN": "t"}), \
             mock.patch("urllib.request.urlopen", side_effect=AssertionError("must not call Upstash")):
            self.assertFalse(make_limiter("x", 1, 60).hit("ip"))
        from agentbridge.ratelimit import SharedLimiter

        SharedLimiter._last_warning = None  # the once-a-minute log throttle is class-wide
        with mock.patch.dict(os.environ, self.ENV), mock.patch("urllib.request.urlopen", side_effect=TimeoutError()):
            limiter = make_limiter("x", 2, 60)
            with self.assertLogs(level="WARNING"):
                results = [limiter.hit("ip") for _ in range(3)]
        self.assertEqual(results, [False, False, True])

    def test_first_failure_is_logged_even_right_after_boot(self):
        from agentbridge.ratelimit import SharedLimiter, make_limiter

        SharedLimiter._last_warning = None
        # A cold-started instance: the monotonic clock is still near zero.
        with mock.patch.dict(os.environ, self.ENV), mock.patch("urllib.request.urlopen", side_effect=TimeoutError()), \
             mock.patch("agentbridge.ratelimit.time.monotonic", return_value=5.0):
            with self.assertLogs(level="WARNING"):
                make_limiter("x", 2, 60).hit("ip")


class UpstashConfigTests(unittest.TestCase):
    def config_with(self, env):
        from agentbridge import upstash

        with mock.patch.dict(os.environ, env, clear=True):
            return upstash.config()

    def test_accepts_vercel_integration_names(self):
        self.assertEqual(self.config_with({"KV_REST_API_URL": "https://kv/", "KV_REST_API_TOKEN": "t"}), ("https://kv", "t"))

    def test_upstash_names_win_and_pairs_never_mix(self):
        both = {"UPSTASH_REDIS_REST_URL": "https://u", "UPSTASH_REDIS_REST_TOKEN": "ut",
                "KV_REST_API_URL": "https://kv", "KV_REST_API_TOKEN": "kt"}
        self.assertEqual(self.config_with(both), ("https://u", "ut"))
        half = {"UPSTASH_REDIS_REST_URL": "https://u", "KV_REST_API_TOKEN": "kt"}
        self.assertIsNone(self.config_with(half))


class ProviderConfigTests(unittest.TestCase):
    def capture(self, provider, reply, credential="k", text="u", **kwargs):
        seen = {}

        def fake(req, timeout=None):
            seen["timeout"] = timeout
            seen["body"] = json.loads(req.data)
            return FakeResp(reply)

        with mock.patch("urllib.request.urlopen", fake):
            provider.chat("m", "s", [{"role": "user", "content": text}], credential=credential, **kwargs)
        return seen

    ANTHROPIC_OK = {"stop_reason": "end_turn", "content": [{"type": "text", "text": "{}"}]}
    OPENAI_OK = {"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}

    def test_each_provider_is_asked_for_the_schema_its_own_way(self):
        schema = {"type": "object", "properties": {"b": {"type": "string"}, "a": {"type": "string"}}}
        body = self.capture(anthropic_provider, self.ANTHROPIC_OK, schema=schema)["body"]
        self.assertEqual(body["output_config"], {"format": {"type": "json_schema", "schema": schema}})
        body = self.capture(openai_provider, self.OPENAI_OK, schema=schema)["body"]
        self.assertEqual(body["response_format"]["type"], "json_schema")
        self.assertEqual(body["response_format"]["json_schema"], {"name": "agent_turn", "schema": schema, "strict": True})
        body = self.capture(ollama_provider, self.OLLAMA_OK, self.OLLAMA_HOST, schema=schema)["body"]
        self.assertEqual(body["format"], schema)
        # Models write properties in schema order, so it has to survive the trip.
        self.assertEqual(list(body["format"]["properties"]), ["b", "a"])

    def test_anthropic_caches_the_stable_part_of_the_prompt(self):
        for points in (1, 2, 3, 4, 5, 9, 250):
            with self.subTest(points=points):
                cache_points = [2 * i for i in range(1, points + 1)]
                text = "ab" * points + "changes every turn"
                body = self.capture(anthropic_provider, self.ANTHROPIC_OK, text=text, cache_points=cache_points)["body"]
                blocks = body["messages"][0]["content"]
                self.assertEqual("".join(b["text"] for b in blocks), text)
                self.assertTrue(all(b["type"] == "text" and b["text"] for b in blocks))
                marked = [i for i, b in enumerate(blocks) if b.get("cache_control") == {"type": "ephemeral"}]
                self.assertEqual(len(marked), min(points, 4))  # more than four is an error
                self.assertEqual(marked[-1], len(blocks) - 2)  # everything up to the last point
                self.assertTrue(all(b - a <= 20 for a, b in zip([-1, *marked], marked)))
                self.assertEqual(blocks[-1], {"type": "text", "text": "changes every turn"})

    def test_a_changed_file_only_loses_the_cache_from_there_on(self):
        # Anthropic's rule: up to each marker, the longest of the last 20
        # block ends that was marked last time.
        def ends(texts):
            points = list(itertools.accumulate(map(len, texts)))
            content = self.capture(anthropic_provider, self.ANTHROPIC_OK, text="".join(texts) + "!",
                                   cache_points=points)["body"]["messages"][0]["content"]
            starts = list(itertools.accumulate(b["text"] for b in content))
            return starts, [i for i, b in enumerate(content) if "cache_control" in b]

        for count in (8, 40, 79, 80, 81, 83, 100, 103, 160, 161, 200, 400):
            files = [f"<{n}>" for n in range(count)]
            before, marked_before = ends(files)
            stored = {before[i] for i in marked_before}
            for changed in (count // 2, count * 9 // 10):
                after, marked = ends(files[:changed] + files[changed + 1 :])
                reused = max((len(after[j]) for i in marked for j in range(max(0, i - 19), i + 1) if after[j] in stored), default=0)
                self.assertGreater(reused / len("".join(files[:changed])), 0.45, (count, changed))

    def test_other_providers_get_the_same_text_as_plain_strings(self):
        for provider, reply, credential in ((openai_provider, self.OPENAI_OK, "k"), (ollama_provider, self.OLLAMA_OK, self.OLLAMA_HOST)):
            body = self.capture(provider, reply, credential, text="same different", cache_points=[5])["body"]
            self.assertEqual(body["messages"][-1], {"role": "user", "content": "same different"})
        for cache_points in (None, []):
            body = self.capture(anthropic_provider, self.ANTHROPIC_OK, cache_points=cache_points)["body"]
            self.assertEqual(body["messages"], [{"role": "user", "content": "u"}])

    def test_no_schema_means_no_format_option(self):
        for provider, reply, credential in ((anthropic_provider, self.ANTHROPIC_OK, "k"), (openai_provider, self.OPENAI_OK, "k"),
                                            (ollama_provider, self.OLLAMA_OK, self.OLLAMA_HOST)):
            body = self.capture(provider, reply, credential)["body"]
            self.assertFalse({"output_config", "response_format", "format"} & set(body))

    def requests_made(self, name, replies, schema):
        """The request bodies sent for one chat() call that gets `replies`,
        and what the call returned or raised."""
        bodies, replies = [], iter(replies)

        def fake(req, timeout=None):
            bodies.append(json.loads(req.data))
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return FakeResp(reply)

        with mock.patch("urllib.request.urlopen", fake):
            try:
                result = providers.chat(name, "m", "s", [{"role": "user", "content": "u"}], credential=self.OLLAMA_HOST,
                                        schema=schema, cache_points=[1])
            except ProviderError as e:
                result = e
        return bodies, result

    def test_asks_without_the_schema_if_the_option_is_refused(self):
        for name, reply, option, refusal in (
            ("anthropic", self.ANTHROPIC_OK, "output_config", b"output_config.format: not supported by this model"),
            ("openai", self.OPENAI_OK, "response_format", b"'response_format' of type 'json_schema' is not supported with this model"),
            ("ollama", self.OLLAMA_OK, "format", b"cannot unmarshal object into Go struct field ChatRequest.format of type string"),
        ):
            bodies, result = self.requests_made(name, [http_error(400, refusal), reply], {"type": "object"})
            self.assertEqual(result, "{}")
            first, second = bodies
            self.assertIn(option, first)
            self.assertEqual("cache_control" in json.dumps(second), name == "anthropic")
            del first[option]
            self.assertEqual(first, second)
            # Any other error is final, and so is this one without a schema.
            for error, schema in ((http_error(400, b"prompt is too long"), {"type": "object"}),
                                  (http_error(401, refusal), {"type": "object"}), (http_error(400, refusal), None)):
                bodies, result = self.requests_made(name, [error, reply], schema)
                self.assertEqual(len(bodies), 1)
                self.assertIsInstance(result, ProviderError)

    def test_dispatcher_passes_everything_on(self):
        for name, reply, option in (("anthropic", self.ANTHROPIC_OK, "output_config"), ("openai", self.OPENAI_OK, "response_format"),
                                    ("ollama", self.OLLAMA_OK, "format")):
            by_name = types.SimpleNamespace(chat=functools.partial(providers.chat, name))
            body = self.capture(by_name, reply, self.OLLAMA_HOST, schema={"type": "object"})["body"]
            self.assertIn(option, body)
            self.assertEqual((body["model"], body["messages"][-1]), ("m", {"role": "user", "content": "u"}))

    def test_timeout_override_applies_to_every_provider(self):
        with mock.patch.dict(os.environ, {"PROVIDER_TIMEOUT_SECONDS": "55"}):
            self.assertEqual(self.capture(openai_provider, self.OPENAI_OK)["timeout"], 55)
            self.assertEqual(self.capture(ollama_provider, self.OLLAMA_OK, self.OLLAMA_HOST)["timeout"], 55)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.capture(ollama_provider, self.OLLAMA_OK, self.OLLAMA_HOST)["timeout"], 300)

    OLLAMA_OK = {"message": {"content": "{}"}}
    OLLAMA_HOST = "http://localhost:11434"

    def test_ollama_host_without_scheme_is_a_provider_error(self):
        # No scheme at all fails while building the request...
        with self.assertRaisesRegex(ProviderError, "Invalid provider URL"):
            ollama_provider.chat("llama3", "s", [], credential="ollama-box")
        # ...while "localhost:11434" parses as an unknown scheme and fails on connect.
        with self.assertRaisesRegex(ProviderError, "Could not reach"):
            ollama_provider.chat("llama3", "s", [], credential="localhost:11434")

    def test_bad_timeout_setting_is_a_clear_error(self):
        for bad in ("2m", "0", "-5"):
            with mock.patch.dict(os.environ, {"PROVIDER_TIMEOUT_SECONDS": bad}), self.assertRaises(ProviderError):
                self.capture(openai_provider, self.OPENAI_OK)

    def test_openai_output_is_capped(self):
        body = self.capture(openai_provider, self.OPENAI_OK)["body"]
        self.assertEqual(body["max_completion_tokens"], openai_provider.MAX_COMPLETION_TOKENS)
        self.assertNotIn("max_tokens", body)


# --------------------------------------------------------------------------- #
# Worker polling loop and CLI
# --------------------------------------------------------------------------- #
class _Stop(Exception):
    pass


class WorkerWatchTests(unittest.TestCase):
    def test_watch_survives_errors_waits_its_turn_and_runs_it(self):
        answers = [
            worker.WorkerError("server down"),  # transient failure: logged, keeps polling
            {"ok": True, "next_agent": "reviewer"},  # not my turn
            {"ok": True, "next_agent": None},  # nobody's turn
            {"ok": True, "next_agent": "architect"},  # my turn
            _Stop(),
        ]
        ran = []
        with mock.patch.object(worker, "_get", side_effect=answers) as get, \
             mock.patch.object(worker, "run_one_turn", side_effect=lambda s, a: ran.append(a) or {"id": 7, "message": "m", "files": []}), \
             mock.patch.object(worker.time, "sleep") as sleep, \
             mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
             mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(_Stop):
                worker.watch("http://h/", "architect", poll_interval=3)
        self.assertEqual(ran, ["architect"])
        self.assertIn("server down", err.getvalue())
        self.assertIn("[7] ran turn", out.getvalue())
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [3, 3, 3])
        self.assertEqual({c.args[0] for c in get.call_args_list}, {"http://h/api/next"})

    def test_server_without_the_next_endpoint(self):
        agents = [{"name": "architect"}, {"name": "reviewer"}]
        for state, expected in (
            ({"next_agent": "reviewer", "entries": [{}], "agents": agents}, "reviewer"),
            ({"next_agent": None, "entries": [], "agents": agents}, "architect"),
            ({"next_agent": None, "entries": [{}], "agents": agents}, None),
        ):
            with mock.patch("urllib.request.urlopen", side_effect=[http_error(404), FakeResp(state)]) as get:
                self.assertEqual(worker.whose_turn("http://h"), expected)
            self.assertEqual([c.args[0] for c in get.call_args_list], ["http://h/api/next", "http://h/api/state"])
        # Any other error isn't a reason to ask for the whole state instead.
        with mock.patch("urllib.request.urlopen", side_effect=[http_error(503)]) as get, self.assertRaises(worker.WorkerError):
            worker.whose_turn("http://h")
        get.assert_called_once()

    def test_failed_turn_is_reported_and_polling_goes_on(self):
        with mock.patch.object(worker, "_get", side_effect=[{"ok": True, "next_agent": "architect"}, _Stop()]), \
             mock.patch.object(worker, "run_one_turn", side_effect=worker.WorkerError("provider down")) as run, \
             mock.patch.object(worker.time, "sleep"), mock.patch("sys.stdout", new_callable=io.StringIO), \
             mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(_Stop):
                worker.watch("http://h", "architect", poll_interval=1)
        run.assert_called_once()
        self.assertIn("turn failed: provider down", err.getvalue())


class CliTests(TmpDirCase):
    def run_cli(self, *argv, env=None):
        from agentbridge.__main__ import main

        code = 0
        with mock.patch("sys.argv", ["agentbridge", *argv]), mock.patch.dict(os.environ, env or {}, clear=True), \
             mock.patch("sys.stdout", new_callable=io.StringIO) as out, mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            try:
                main()
            except SystemExit as e:
                code = e.code or 0
        return code, out.getvalue(), err.getvalue()

    def write_config(self):
        path = self.tmp / "config.yaml"
        path.write_text(
            "agents:\n  - {name: architect, provider: anthropic, model: m, role: r}\n"
            f"settings:\n  workspace_dir: {self.tmp / 'ws'}\n  mailboard_file: {self.tmp / 'mb.json'}\n"
        )
        return str(path)

    def test_run_shows_the_finished_turns_when_a_later_one_is_rejected(self):
        replies = ['{"message": "first", "files": [{"path": "a.txt", "content": "x"}], "handoff": "architect"}',
                   '{"message": "second", "files": [{"path": "a.txt", "edits": [{"find": "y", "replace": "z"}]}]}']
        with mock.patch("agentbridge.orchestrator.chat", side_effect=replies):
            code, out, err = self.run_cli("--config", self.write_config(), "run", "--task", "t")
        self.assertEqual((code, out), (1, "[1] architect: first\n    created: a.txt\n"))
        self.assertRegex(err, "^Error: a.txt: .*isn't in the file")

    def test_integrations_status_hides_secrets(self):
        code, out, _ = self.run_cli("integrations", env={"GITHUB_USERNAME": "bbbiyeba", "FIGMA_TOKEN": "figd_secret"})
        self.assertEqual(code, 0)
        self.assertIn("GitHub [github]: configured", out)
        self.assertIn("bbbiyeba", out)
        self.assertNotIn("figd_secret", out)
        self.assertIn("FIGMA_FILE_KEY                 MISSING", out)

    def test_integrations_env_template_lists_every_setting(self):
        from agentbridge.integrations import REGISTRY

        _, out, _ = self.run_cli("integrations", "--env-template")
        for cls in REGISTRY.values():
            for setting in cls.settings:
                self.assertIn(f"{setting.env}=", out)

    def test_integrations_check_exit_code_reflects_failures(self):
        ok = lambda req, timeout=None: FakeResp(  # noqa: E731
            {"login": "bbbiyeba", "public_repos": 3} if "/users/" in req.full_url else {"rate": {"remaining": 59, "limit": 60}}
        )
        with mock.patch("urllib.request.urlopen", ok):
            code, out, _ = self.run_cli("integrations", "--check", env={"GITHUB_USERNAME": "bbbiyeba"})
        self.assertEqual(code, 0)
        self.assertIn("live check: OK - found bbbiyeba", out)
        with mock.patch("urllib.request.urlopen", side_effect=http_error(404, b"{}")):
            code, out, _ = self.run_cli("integrations", "--check", env={"GITHUB_USERNAME": "nobody"})
        self.assertEqual(code, 1)
        self.assertIn("live check: FAILED", out)

    def test_run_requires_a_task_then_runs_turns(self):
        cfg = self.write_config()
        code, _, err = self.run_cli("--config", cfg, "run")
        self.assertEqual(code, 1)
        self.assertIn("No task set", err)
        reply = json.dumps({"message": "wrote it", "files": [{"path": "a.txt", "content": "x"}], "handoff": None})
        with mock.patch("agentbridge.orchestrator.chat", return_value=reply):
            code, out, _ = self.run_cli("--config", cfg, "run", "--task", "make a.txt", "--turns", "3")
        self.assertEqual(code, 0)
        self.assertIn("[1] architect: wrote it", out)
        self.assertIn("created: a.txt", out)
        self.assertEqual((self.tmp / "ws" / "a.txt").read_text(), "x")

    def test_worker_once_reports_errors_with_exit_code(self):
        with mock.patch("agentbridge.worker.run_one_turn", return_value={"id": 4, "message": "done", "files": []}):
            code, out, _ = self.run_cli("worker", "--server", "http://h", "--agent", "architect", "--once")
        self.assertEqual((code, "[4] ran turn: done" in out), (0, True))
        with mock.patch("agentbridge.worker.run_one_turn", side_effect=worker.WorkerError("no key")):
            code, _, err = self.run_cli("worker", "--server", "http://h", "--agent", "architect", "--once")
        self.assertEqual((code, "Error: no key" in err), (1, True))

    def test_web_builds_the_app_from_the_given_config(self):
        cfg = self.write_config()
        with mock.patch("flask.Flask.run") as run:
            code, _, _ = self.run_cli("--config", cfg, "web", "--port", "5099")
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.kwargs["port"], 5099)


if __name__ == "__main__":
    unittest.main()

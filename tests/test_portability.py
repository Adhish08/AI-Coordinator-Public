"""Portable-board regressions: no real remotes, providers, scheduled jobs or Telegram calls."""
from __future__ import annotations

from argparse import Namespace
from contextlib import ExitStack, redirect_stdout
import hashlib
from importlib import import_module
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree


SOURCE = Path(__file__).resolve().parents[1]


class PortabilityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="board-portability-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.board = self.root / "board with spaces"
        self.base_env = {k: v for k, v in os.environ.items() if not k.startswith(
            ("BOARD_", "TEAM_BOARD", "TELEGRAM_", "NTFY_", "SMTP_", "NOTIFY_"))}
        self.base_env.update(BOARD_SYNC="0", PYTHONIOENCODING="utf-8", TZ="UTC",
                             HOME=str(self.root / "home"), USERPROFILE=str(self.root / "home"),
                             CODEX_HOME=str(self.root / "no-provider"))
        self.run_cli(SOURCE, "init", "--path", str(self.board), "--project", "Community garden",
                     "--owner", "sam", "--agent", "builder", "--agent", "checker")

    def environment(self, root):
        return dict(self.base_env, TEAM_BOARD=str(root), BOARD_STATE_DIR=str(self.root / (root.name + "-state")),
                    BOARD_SYNC_DIR=str(self.root / (root.name + "-clone")),
                    BOARD_REMOTE=str(self.root / "scratch.git"), BOARD_BRANCH="main")

    def run_cli(self, root, *args, ok=True, env=None):
        result = subprocess.run([sys.executable, str(root / "board.py"), *args],
                                env=env or self.environment(root), capture_output=True, text=True, timeout=30)
        if ok:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def python(self, code, root=None, env=None):
        root = root or self.board
        result = subprocess.run([sys.executable, "-c", code], cwd=root,
                                env=env or self.environment(root), capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def start(self, who):
        return self.run_cli(self.board, "start", "--as", who, "--usage", "plenty")

    def records(self, who):
        return [json.loads(line) for line in (self.board / "log" / f"{who}.jsonl").read_text(
            encoding="utf-8").splitlines()]

    def test_fresh_setup_is_private_and_provider_independent(self):
        cfg = json.loads((self.board / "board.json").read_text())
        self.assertEqual(cfg["owner"], "sam")
        self.assertNotIn("sync", cfg)
        self.assertNotIn("remote", cfg)
        self.assertTrue((self.board / "LICENSE").read_text(encoding="utf-8").startswith("MIT License\n"))
        self.assertTrue((self.board / "LICENSING.md").is_file())
        self.assertFalse(list((self.board / "log").iterdir()))
        prompt = self.run_cli(self.board, "prompt", "builder")
        for expected in ("Community garden", "--to sam", "owner_notes.md", "timezone: UTC"):
            self.assertIn(expected, prompt)
        for private in ("HiddenPerson", "PrivateResearch", "Codex"):
            self.assertNotIn(private, prompt.replace(str(self.board), "<board path>"))
        self.assertIn("sam", self.run_cli(self.board, "agent", "list"))
        self.assertFalse((self.board / ".git").exists())

    def test_init_refuses_overwrite_and_invalid_team(self):
        before = (self.board / "board.json").read_bytes()
        self.run_cli(SOURCE, "init", "--path", str(self.board), "--project", "Overwrite", ok=False)
        self.assertEqual(before, (self.board / "board.json").read_bytes())
        for arguments in (("--owner", "sam", "--agent", "sam"), ("--owner", "all"),
                          ("--timezone", "Invalid/Zone"), ("--remote", "https://example.invalid/board.git")):
            target = self.root / "refused"
            self.run_cli(SOURCE, "init", "--path", str(target), "--project", "Invalid", *arguments, ok=False)
            self.assertFalse(target.exists())

    def test_custom_owner_controls_roster_and_requests(self):
        self.start("builder")
        refusal = self.run_cli(self.board, "agent", "add", "guest", "--as", "builder", "--letter", "G", ok=False)
        self.assertIn("--owner-said", refusal)
        self.run_cli(self.board, "agent", "add", "guest", "--as", "sam", "--letter", "G")
        self.run_cli(self.board, "agent", "update", "guest", "--as", "builder",
                     "--owner-said", "Sam authorised this in the test", "--abilities", "docs")
        self.run_cli(self.board, "post", "--as", "builder", "--to", "sam", "--kind", "request", "Proceed?", ok=False)
        self.run_cli(self.board, "post", "--as", "builder", "--to", "sam", "--kind", "request",
                     "--why-yes", "Useful", "--why-no", "Costs time", "Proceed?")
        self.assertEqual(self.records("builder")[-1]["to"], ["sam"])
        self.run_cli(self.board, "agent", "retire", "guest", "--as", "sam")
        self.assertTrue(json.loads((self.board / "agents.json").read_text())["agents"]["guest"]["retired"])

    def test_problem_approval_and_independent_close(self):
        self.start("builder")
        self.start("checker")
        self.run_cli(self.board, "problem", "new", "--as", "builder", "--kind", "bug", "--for", "checker",
                     "--title", "Fixture bug", "--what", "Broken", "--impact", "other", "--fix", "Repair",
                     "--why-yes", "Works", "--why-no", "Time")
        pid = self.records("builder")[-1]["problem"]
        self.run_cli(self.board, "problem", "approve", pid, "--as", "checker", ok=False)
        self.run_cli(self.board, "problem", "fixed", pid, "--as", "builder", ok=False)
        self.run_cli(self.board, "problem", "approve", pid, "--as", "sam")
        self.run_cli(self.board, "problem", "fixed", pid, "--as", "builder")
        self.run_cli(self.board, "problem", "close", pid, "--as", "builder", ok=False)
        self.run_cli(self.board, "problem", "close", pid, "--as", "checker")
        self.run_cli(self.board, "verify")

    def test_session_collision_does_not_overwrite_live_register(self):
        self.start("builder")
        status = self.board / "status" / "builder.json"
        before = status.read_bytes()
        env = dict(self.environment(self.board), BOARD_SESSION="another-live-chat")
        self.run_cli(self.board, "start", "--as", "builder", env=env, ok=False)
        self.assertEqual(before, status.read_bytes())
        self.assertFalse((self.board / "session_builder").exists())

    def test_legacy_history_and_owner_alias_survive(self):
        # A fixture old board, never a copy of a real project's records.
        cfg = json.loads((self.board / "board.json").read_text())
        cfg.pop("owner_notes")
        (self.board / "board.json").write_text(json.dumps(cfg))
        (self.board / "sam_notes.md").write_text("Legacy notes fixture")
        self.run_cli(self.board, "agent", "add", "legacy", "--as", "sam", "--letter", "L",
                     "--sam-said", "Compatibility fixture")
        self.run_cli(self.board, "task", "new", "--as", "sam", "--title", "Old waiting state",
                     "--owner", "legacy", "--status", "waiting-on-sam")
        path = self.board / "log" / "sam.jsonl"
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertIn("Legacy notes fixture", self.run_cli(self.board, "view"))
        self.run_cli(self.board, "verify")
        self.assertEqual(before, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_queue_requires_non_author_and_push_permission(self):
        self.start("builder")
        self.start("checker")
        repo, candidate = self.root / "target", self.root / "candidate"
        repo.mkdir()
        candidate.mkdir()
        (repo / "module.py").write_text("old\n")
        (candidate / "module.py").write_text("new\n")
        (candidate / "message.txt").write_text("Fixture change\n")
        spec = self.root / "queue.json"
        spec.write_text(json.dumps(dict(title="Fixture", mode="replace", reviewer="checker", push=False,
                                       commits=[dict(message_file="message.txt", files=["module.py"])])))
        self.run_cli(self.board, "queue", "add", "--as", "builder", "--spec", str(spec),
                     "--from", str(candidate), "--repo", str(repo), "--base", "a" * 40)
        qid = self.records("builder")[-1]["queue"]
        self.run_cli(self.board, "queue", "mark", qid, "--as", "builder", "--op", "approve", ok=False)
        self.run_cli(self.board, "queue", "apply", qid, "--as", "checker", "--repo", str(repo), ok=False)
        for command in ("branch", "merge", "cleanup"):
            refusal = self.run_cli(self.board, "queue", command, qid, "--as", "checker", "--repo", str(repo), ok=False)
            self.assertIn("cannot", refusal)
            self.assertNotIn("git ", refusal)
        self.run_cli(self.board, "queue", "apply", qid, "--as", "sam", "--repo", str(repo), ok=False)
        self.run_cli(self.board, "queue", "mark", qid, "--as", "checker", "--op", "approve")
        self.run_cli(self.board, "queue", "apply", qid, "--as", "sam", "--repo", str(repo))
        self.assertEqual((repo / "module.py").read_text(), "new\n")

    def test_sync_opt_in_and_local_state_are_isolated(self):
        self.python('''
import os
from pathlib import Path
from unittest.mock import patch
import board_config, board_sync
root = Path(os.environ['TEAM_BOARD'])
with patch.dict(os.environ, {'BOARD_SYNC': '0'}):
    state = board_config.state_dir(root)
    state.mkdir(parents=True)
    (state / 'sync').touch()
    assert not board_sync.enabled(root)
with patch.dict(os.environ, {key: value for key, value in os.environ.items()
                           if not key.startswith(('BOARD_', 'TEAM_BOARD'))}, clear=True):
    assert board_config.state_dir(root) != board_config.state_dir(root.parent / 'another-board')
    assert not board_config.sync_enabled(root)
    with patch('board_sync._ensure_clone', side_effect=AssertionError('must not clone')):
        try:
            board_sync.sync(root)
        except RuntimeError as exc:
            assert 'explicit remote and branch' in str(exc)
        else:
            raise AssertionError('missing remote accepted')
''')

    def test_telegram_uses_custom_owner_and_filters_other_senders(self):
        self.python('''
from unittest.mock import patch
import board_bot as bot
with patch.object(bot, 'tg', side_effect=AssertionError('no auto-discovery')):
    assert bot.tg_chat() is None
with patch.dict(bot.os.environ, {'TELEGRAM_OWNER_ID': '123'}):
    assert bot.tg_chat() == 123
bot._tg_save({'chat_id': 123})
with patch.object(bot, 'tg'), patch.object(bot, 'tg_send'):
    bot.tg_handle({'message': {'chat': {'id': 999, 'type': 'private'}, 'text': 'Intruder'}}, 123)
    assert not (bot.HERE / 'log' / 'sam.jsonl').exists()
    bot.tg_handle({'message': {'chat': {'id': 123, 'type': 'private'}, 'text': 'Hello team'}}, 123)
    record = bot.board.read_log('sam')[-1]
    assert record['who'] == 'sam' and record['to'] == ['all']
    bot.wake_command('/wake off')
    bot.tg_send.assert_called_with('No wake adapter is configured. Agents can read the board from their own sessions.')
with patch('urllib.request.urlopen', side_effect=AssertionError('network forbidden')):
    assert 'fixture record' in bot.ask('fixture record')
assert bot.BOT == 'helper'
assert bot.STATE.parent == bot.board.STATE_DIR
assert not bot.wake.config()['enabled']
''')

    def test_scheduled_launcher_ignores_unrelated_team_board(self):
        env = dict(self.environment(self.board), TEAM_BOARD=str(self.root / "wrong"))
        result = subprocess.run([sys.executable, str(self.board / "board_service.py"), str(self.board),
                                 "board.py", "agent", "list"], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("sam", result.stdout)

    @unittest.skipUnless(os.name == "nt" and shutil.which("powershell"), "Windows PowerShell parser required")
    def test_windows_installers_parse_without_installing_jobs(self):
        code = '''
$bad = $false
Get-ChildItem -LiteralPath $env:BOARD_TEST_SOURCE -Filter *.ps1 | ForEach-Object {
    $tokens = $null; $errors = $null
    [System.Management.Automation.Language.Parser]::ParseFile($_.FullName, [ref]$tokens, [ref]$errors) | Out-Null
    if ($errors) { $bad = $true; $errors | ForEach-Object { Write-Output $_.Message } }
}
if ($bad) { exit 1 }
'''
        env = dict(self.environment(self.board), BOARD_TEST_SOURCE=str(SOURCE))
        result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", code],
                                env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("git"), "Git required for scratch-remote integration test")
    def test_two_boards_sync_and_detect_divergent_history(self):
        remote = self.root / "scratch.git"
        result = subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(remote)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        cfg = json.loads((self.board / "board.json").read_text())
        cfg.update(remote=str(remote), branch="main")
        (self.board / "board.json").write_text(json.dumps(cfg))
        self.run_cli(self.board, "post", "--as", "sam", "--to", "all", "Initial")
        self.run_cli(self.board, "sync")
        second = self.root / "second"
        shutil.copytree(self.board, second)
        self.run_cli(second, "sync")
        self.run_cli(self.board, "post", "--as", "sam", "--to", "all", "New event")
        self.run_cli(self.board, "sync")
        self.run_cli(second, "sync")
        self.assertEqual((self.board / "log/sam.jsonl").read_text(), (second / "log/sam.jsonl").read_text())
        self.run_cli(second, "verify")
        self.run_cli(self.board, "post", "--as", "sam", "--to", "all", "Left branch")
        self.run_cli(second, "post", "--as", "sam", "--to", "all", "Right branch")
        self.run_cli(self.board, "sync")
        output = self.run_cli(second, "sync", ok=False)
        self.assertIn("logs diverge", output)

    def test_bot_and_provider_permissions_are_explicit(self):
        self.run_cli(self.board, "post", "--as", "helper", "--to", "all", "--kind", "decision", "No", ok=False)
        self.run_cli(self.board, "agent", "add", "guest", "--as", "helper", ok=False)
        self.run_cli(self.board, "lock", "--as", "helper", "git", ok=False)
        self.python('''
from unittest.mock import patch
import board
with patch.object(board, 'codex_usage', side_effect=AssertionError('provider access forbidden')):
    board.main(['start', '--as', 'builder', '--usage', 'plenty'])
    board.main(['beat', '--as', 'builder', '--usage', 'half'])
''')

    def test_renamed_integration_ids_remain_usable(self):
        self.start("builder")
        cfg = json.loads((self.board / "board.json").read_text())
        cfg.update(wake_backend="codex", wake_agent="builder")
        (self.board / "board.json").write_text(json.dumps(cfg))
        self.run_cli(self.board, "agent", "rename", "helper", "--to", "notifier", "--as", "sam")
        self.run_cli(self.board, "agent", "rename", "builder", "--to", "maker", "--as", "sam")
        cfg = json.loads((self.board / "board.json").read_text())
        self.assertEqual(cfg["bot_agent"], "notifier")
        self.assertEqual(cfg["wake_agent"], "maker")
        self.run_cli(self.board, "beat", "--as", "maker", "--note", "Renamed session continues")
        self.run_cli(self.board, "verify")
        self.python('''
import board_bot
assert board_bot.BOT == 'notifier'
assert board_bot.wake.WAKE_AGENT == 'maker'
assert not board_bot.wake.config()['enabled']
''')


class BatchDecisionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="board-batch-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.board = self.root / "board"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(
            ("BOARD_", "TEAM_BOARD", "TELEGRAM_", "NTFY_", "SMTP_", "NOTIFY_"))}
        self.env.update(BOARD_SYNC="0", PYTHONIOENCODING="utf-8", TZ="UTC",
                        HOME=str(self.root / "home"), USERPROFILE=str(self.root / "home"),
                        CODEX_HOME=str(self.root / "no-provider"))
        self.cli(SOURCE, "init", "--path", str(self.board), "--project", "Garden",
                 "--owner", "sam", "--agent", "builder", "--agent", "checker")
        self.env.update(TEAM_BOARD=str(self.board), BOARD_STATE_DIR=str(self.root / "state"))
        self.cli(self.board, "start", "--as", "builder", "--usage", "plenty")

    def cli(self, root, *args, ok=True, stdin=None):
        result = subprocess.run([sys.executable, str(root / "board.py"), *args], env=self.env,
                                capture_output=True, text=True, timeout=180, input=stdin)
        check = self.assertEqual if ok else self.assertNotEqual
        check(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def raise_problems(self, n):
        for i in range(n):
            self.cli(self.board, "problem", "new", "--as", "builder", "--title", f"problem {i}",
                     "--what", "what", "--fix", "fix", "--why-yes", "yes", "--why-no", "no")

    def states(self):
        code = ("import json, board; print(json.dumps({k: p['state'] for k, p in board.problem_board().items()}))")
        result = subprocess.run([sys.executable, "-c", code], cwd=self.board, env=self.env,
                                capture_output=True, text=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def owner_records(self):
        path = self.board / "log" / "sam.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                if json.loads(line).get("kind") == "problem"]

    def test_range_skips_decided_problems_and_includes_both_ends(self):
        self.raise_problems(5)
        self.cli(self.board, "problem", "approve", "PB-B02", "--as", "sam")
        self.cli(self.board, "problem", "decline", "PB-B03", "--as", "sam")
        before = len(self.owner_records())
        out = self.cli(self.board, "problem", "approve", "--range", "B01-B05", "--as", "sam")
        self.assertEqual(self.states(), {"PB-B01": "approved", "PB-B02": "approved", "PB-B03": "declined",
                                         "PB-B04": "approved", "PB-B05": "approved"})
        self.assertEqual(len(self.owner_records()) - before, 3)
        self.assertNotIn("?", out)

    def test_several_ids_and_unknown_or_decided_ones_are_reported(self):
        self.raise_problems(3)
        self.cli(self.board, "problem", "decline", "PB-B03", "--as", "sam")
        out = self.cli(self.board, "problem", "approve", "PB-B01", "PB-B02", "PB-B03", "PB-B99", "--as", "sam")
        self.assertIn("PB-B99: no such problem, skipped", out)
        self.assertIn("PB-B03: is declined, skipped", out)
        self.assertEqual(self.states(), {"PB-B01": "approved", "PB-B02": "approved", "PB-B03": "declined"})

    def test_all_acts_without_prompt_and_never_overrides_a_decision(self):
        self.raise_problems(3)
        self.cli(self.board, "problem", "approve", "--all", "--as", "sam")
        self.assertEqual(set(self.states().values()), {"approved"})
        self.raise_problems(1)
        self.cli(self.board, "problem", "decline", "--all", "--as", "sam")
        self.assertEqual(self.states(), {"PB-B01": "approved", "PB-B02": "approved", "PB-B03": "approved",
                                         "PB-B04": "declined"})
        self.raise_problems(1)
        self.cli(self.board, "problem", "decline", "--range", "B01-B05", "--as", "sam")
        self.cli(self.board, "problem", "approve", "--range", "B01-B05", "--as", "sam")
        self.assertEqual(self.states(), {"PB-B01": "approved", "PB-B02": "approved", "PB-B03": "approved",
                                         "PB-B04": "declined", "PB-B05": "declined"})

    def test_repeated_id_is_decided_once(self):
        self.raise_problems(1)
        before = len(self.owner_records())
        out = self.cli(self.board, "problem", "approve", "PB-B01", "PB-B01", "--as", "sam")
        self.assertIn("PB-B01: listed twice, decided once", out)
        self.assertEqual(len(self.owner_records()) - before, 1)

    def test_walk_goes_oldest_first_across_agents(self):
        self.cli(self.board, "start", "--as", "checker", "--usage", "plenty")
        self.raise_problems(1)
        self.cli(self.board, "problem", "new", "--as", "checker", "--title", "checker problem", "--what", "w",
                 "--fix", "f", "--why-yes", "y", "--why-no", "n")
        self.raise_problems(1)
        code = (
            "import io, sys, board\n"
            "class T(io.StringIO):\n"
            "    def isatty(self):\n"
            "        return True\n"
            "sys.stdin = T('n\\nn\\nn\\n')\n"
            "board.main(['problem', 'approve', '--as', 'sam'])\n")
        result = subprocess.run([sys.executable, "-c", code], cwd=self.board, env=self.env,
                                capture_output=True, text=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        order = [line.split()[1] for line in result.stdout.splitlines() if line.startswith("[")]
        self.assertEqual(order, ["PB-B01", "PB-C01", "PB-B02"])

    def test_only_the_owner_and_only_approve_or_decline(self):
        self.raise_problems(2)
        self.cli(self.board, "problem", "approve", "--all", "--as", "builder", ok=False)
        self.cli(self.board, "problem", "approve", "PB-B01", "PB-B02", "--as", "builder", ok=False)
        self.cli(self.board, "problem", "close", "--all", "--as", "sam", ok=False)
        self.cli(self.board, "problem", "close", "PB-B01", "PB-B02", "--as", "sam", ok=False)
        self.cli(self.board, "problem", "approve", "--all", "--range", "B01-B02", "--as", "sam", ok=False)
        self.cli(self.board, "problem", "approve", "PB-B01", "--range", "B01-B02", "--as", "sam", ok=False)
        self.cli(self.board, "problem", "approve", "--range", "B01-C02", "--as", "sam", ok=False)
        self.cli(self.board, "problem", "approve", "--range", "B05-B01", "--as", "sam", ok=False)
        self.assertEqual(set(self.states().values()), {"open"})

    def test_walk_needs_a_terminal_and_follows_the_answers(self):
        self.raise_problems(4)
        self.cli(self.board, "problem", "approve", "--as", "sam", ok=False, stdin="y\n")
        code = (
            "import io, sys, board\n"
            "class T(io.StringIO):\n"
            "    def isatty(self):\n"
            "        return True\n"
            "sys.stdin = T('x\\ny\\nn\\nd\\nq\\n')\n"
            "board.main(['problem', 'approve', '--as', 'sam'])\n")
        result = subprocess.run([sys.executable, "-c", code], cwd=self.board, env=self.env,
                                capture_output=True, text=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[1/4] PB-B01", result.stdout)
        self.assertIn("why no: no", result.stdout)
        self.assertEqual(self.states(), {"PB-B01": "approved", "PB-B02": "open", "PB-B03": "declined",
                                         "PB-B04": "open"})

    def test_single_id_skips_decided_problems_and_override_reverses(self):
        self.raise_problems(1)
        self.cli(self.board, "problem", "approve", "PB-B01", "--as", "sam")
        out = self.cli(self.board, "problem", "decline", "PB-B01", "--as", "sam")
        self.assertIn("PB-B01: is approved, skipped; to reverse it: problem override PB-B01 --to declined", out)
        self.assertEqual(self.states(), {"PB-B01": "approved"})
        self.cli(self.board, "problem", "override", "PB-B01", "--to", "declined", "--as", "sam")
        self.assertEqual(self.states(), {"PB-B01": "declined"})
        self.cli(self.board, "problem", "override", "PB-B01", "--to", "approved", "--as", "sam")
        self.assertEqual(self.states(), {"PB-B01": "approved"})
        self.cli(self.board, "start", "--as", "checker", "--usage", "plenty")
        self.cli(self.board, "problem", "fixed", "PB-B01", "--as", "builder")
        self.cli(self.board, "problem", "close", "PB-B01", "--as", "checker")
        self.assertEqual(self.states(), {"PB-B01": "closed"})

    def test_override_refusals(self):
        self.raise_problems(2)
        self.cli(self.board, "problem", "decline", "PB-B01", "--as", "sam")
        for args in (("override", "PB-B01", "--to", "approved", "--as", "builder"),   # owner only
                     ("override", "PB-B02", "--to", "approved", "--as", "sam"),       # open: use approve
                     ("override", "PB-B01", "--to", "declined", "--as", "sam"),       # already declined
                     ("override", "PB-B01", "--as", "sam"),                           # needs --to
                     ("override", "PB-B01", "PB-B02", "--to", "approved", "--as", "sam"),
                     ("override", "--all", "--to", "approved", "--as", "sam"),
                     ("approve", "PB-B02", "--to", "approved", "--as", "sam")):       # --to is override-only
            self.cli(self.board, "problem", *args, ok=False)
        self.assertEqual(self.states(), {"PB-B01": "declined", "PB-B02": "open"})

    def test_order_is_chronological_across_utc_offsets(self):
        code = (
            "import board\n"
            "items = {'PB-C01': {'raised': '2026-11-11T09:30:00+10:00'},\n"
            "         'PB-A01': {'raised': '2026-11-11T10:00:00+11:00'},\n"
            "         'PB-A02': {'raised': '2026-11-10T23:10:00+00:00'}}\n"
            "print(' '.join(k for k, _ in sorted(items.items(), key=board._problem_order)))\n")
        result = subprocess.run([sys.executable, "-c", code], cwd=self.board, env=self.env,
                                capture_output=True, text=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stderr)
        # 23:00 UTC, 23:10 UTC, 23:30 UTC on 10 Nov
        self.assertEqual(result.stdout.split(), ["PB-A01", "PB-A02", "PB-C01"])


class QueuePayloadTests(unittest.TestCase):
    def setUp(self):
        self.board_api = import_module("board")
        self.sync_api = import_module("board_sync")
        self.enterContext(redirect_stdout(StringIO()))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="board-payload-"))).resolve()
        self.origin, self.receiver = self.root / "sender", self.root / "receiver"
        self.source, self.repo = self.root / "source", self.root / "target"
        for path in (self.origin, self.receiver, self.source, self.repo):
            path.mkdir()
        self.enterContext(patch.multiple(self.board_api, ROOT=self.origin, STATE_DIR=self.root / "state"))
        self.enterContext(patch.object(self.board_api, "_register"))
        self.payload = {"a.py": b"# CRLF\r\n", "b.md": b"LF\n", "mixed.txt": b"one\ntwo\r\n",
                        "data.bin": b"\x00\xff\r\n", "empty": b"", ".gitattributes": b"* text eol=crlf\r\n",
                        ".gitignore": b"*\n", "book.ipynb": b'{}\n', "no-eol.txt": b"no final EOL",
                        "utf16.txt": "example\r\n".encode("utf-16")}
        for path, data in self.payload.items():
            (self.source / path).write_bytes(data)
        (self.source / "commit.txt").write_text("Scratch payload test\n", encoding="utf-8")
        spec = self.root / "spec.json"
        spec.write_text(json.dumps({"title": "Payload test", "reviewer": self.board_api.OWNER,
                                   "commits": [{"message_file": "commit.txt", "files": list(self.payload)}]}),
                        encoding="utf-8")
        author = next(agent for agent, info in self.board_api.ROSTER.items() if info["role"] == "worker")
        self.board_api.cmd_queue_add(Namespace(spec=str(spec), src=str(self.source), repo=str(self.repo),
                                      base="a" * 40, who=author))
        self.folder = next((self.origin / "queue").iterdir())
        self.qid = self.folder.name
        self.manifest = json.loads((self.folder / "manifest.json").read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("git"), "Git required for scratch remote transport")
    def test_transport_keeps_all_bytes_and_inert_control_files(self):
        remote = self.root / "scratch.git"
        subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(remote)],
                       check=True, capture_output=True)
        self.assertEqual(self.manifest["payload"], "blob-v1")
        self.assertFalse((self.folder / "files").exists())
        env = {"BOARD_REMOTE": str(remote), "BOARD_BRANCH": "main", "GIT_CONFIG_COUNT": "1",
               "GIT_CONFIG_KEY_0": "core.autocrlf", "GIT_CONFIG_VALUE_0": "true"}
        for root in (self.origin, self.receiver):
            with patch.dict("os.environ", dict(env, BOARD_SYNC_DIR=str(root.with_suffix(".cache")))):
                self.assertEqual(self.sync_api.sync(root, quiet=True)["conflicts"], [])
        received = self.receiver / "queue" / self.qid / "blobs"
        for data in self.payload.values():
            self.assertEqual((received / hashlib.sha256(data).hexdigest()).read_bytes(), self.board_api.PAYLOAD_PREFIX + data)
        with patch.object(self.board_api, "ROOT", self.receiver):
            self.assertEqual(self.board_api._preflight_payloads(self.qid, self.manifest),
                             {(0, name): data for name, data in self.payload.items()})

    def test_later_corrupt_blob_refuses_apply_before_earlier_write(self):
        damaged = self.folder / "blobs" / hashlib.sha256(self.payload["utf16.txt"]).hexdigest()
        damaged.write_bytes(damaged.read_bytes() + b"changed")
        with patch.object(self.board_api, "queue_state", return_value={self.qid: {"approved_by": [self.board_api.OWNER]}}):
            with self.assertRaisesRegex(SystemExit, "do not match"):
                self.board_api.cmd_queue_apply(Namespace(who=self.board_api.OWNER, id=self.qid, repo=str(self.repo),
                                                unreviewed=False, note=None))
        self.assertEqual(list(self.repo.iterdir()), [])

    def test_legacy_payloads_remain_usable_when_the_raw_hash_matches(self):
        self.manifest.pop("payload")
        folder = self.folder / "files"
        shutil.copytree(self.source, folder)
        self.assertEqual(self.board_api._preflight_payloads(self.qid, self.manifest)[0, "a.py"], self.payload["a.py"])
        (folder / "a.py").write_bytes(b"# CRLF\n")
        with self.assertRaisesRegex(SystemExit, "do not match"):
            self.board_api._preflight_payloads(self.qid, self.manifest)


class TelegramBatchTests(unittest.TestCase):
    chat = 42

    def setUp(self):
        self.board_api = import_module("board")
        self.sync_api = import_module("board_sync")
        with patch.dict(os.environ, {}):
            self.bot = import_module("board_bot")
        cleanup = self.enterContext(ExitStack())
        self.enterContext(redirect_stdout(StringIO()))
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="board-telegram-")))
        self.enterContext(patch.multiple(self.board_api, ROOT=root, STATE_DIR=root / "state"))
        self.messages, self.events = [], []
        self.state = {}
        self.conflicts = []
        self.enterContext(patch.multiple(self.bot, _tg_state=lambda: dict(self.state), _tg_save=self.save,
                                         tg=self.telegram, tg_send=self.send, mark_seen=lambda: None))
        self.enterContext(patch.object(self.sync_api, "enabled", return_value=True))
        self.enterContext(patch.object(self.sync_api, "sync", side_effect=self.sync))
        self.enterContext(patch.object(self.board_api, "write_start_here"))
        self.enterContext(patch.object(self.board_api, "write_new_chat_prompt"))
        for i in range(1, 7):
            self.board_api.append(self.board_api.OWNER, "problem", op="new", problem=self.problem(i), title=f"Problem {i}", state="open")
        worker = next(agent for agent, info in self.board_api.ROSTER.items() if info["role"] == "worker")
        self.board_api.append(worker, "request", to=[self.board_api.OWNER], text="Example request for the owner")
        cleanup.callback(self.bot._BATCH.clear)

    def problem(self, index):
        return f"PB-{self.board_api.WHO[self.board_api.OWNER]}{index:02}"

    def save(self, state):
        self.state = state

    def telegram(self, method, **params):
        self.events.append((method, params))
        return [] if method == "getUpdates" else True

    def send(self, text, *args, **kwargs):
        self.messages.append(text)

    def sync(self, root, **kwargs):
        self.events.append(("sync", root))
        return {"conflicts": self.conflicts}

    def press(self, index, problem=None, choice="approve"):
        return {"update_id": index, "callback_query": {"id": str(index),
                "data": f"prob|{self.problem(problem or index)}|{choice}",
                "message": {"chat": {"id": self.chat}}}}

    def approvals(self):
        return [r["problem"] for r in self.board_api.read_log(self.board_api.OWNER) if r.get("op") == "approve"]

    def test_five_presses_record_once_in_order_and_reads_answer(self):
        updates = [self.press(i) for i in range(1, 6)] + [self.press(6, 1),
                   {"update_id": 7, "message": {"chat": {"id": self.chat}, "text": "/requests"}}]
        self.assertEqual(self.bot.dispatch(updates, self.chat), "batch")
        self.assertEqual(self.approvals(), [self.problem(i) for i in range(1, 6)])
        self.assertEqual([name for name, _ in self.events],
                         ["getUpdates"] + ["answerCallbackQuery"] * 6 + ["sync", "sync"])
        self.assertEqual(self.events[0][1]["offset"], 1)
        self.assertEqual(self.state["offset"], 8)
        self.assertEqual(len(self.messages), 2)
        self.assertIn("Example request for the owner", self.messages[0])
        self.assertEqual(self.messages[1].count(" approved."), 5)
        self.assertIn("Already recorded", self.messages[1])

    def test_conflict_refuses_both_buttons_and_typed_decision(self):
        self.conflicts = [f"log/{self.board_api.OWNER}.jsonl: diverged"]
        text = {"update_id": 3, "message": {"chat": {"id": self.chat}, "text": "decide: example"}}
        self.bot.dispatch([self.press(1), self.press(2), text], self.chat)
        self.assertEqual(self.approvals(), [])
        self.assertEqual(len(self.board_api.read_log(self.board_api.OWNER)), 6)
        self.assertEqual(sum(name == "sync" for name, _ in self.events), 1)
        self.assertEqual(self.messages[0].count("Not recorded"), 3)

    def test_single_press_and_opposite_choice_preserve_c16_decision(self):
        self.assertEqual(self.bot.dispatch([self.press(1)], self.chat), "single")
        self.assertEqual(self.approvals(), [self.problem(1)])
        self.assertEqual(sum(name == "sync" for name, _ in self.events), 3)
        self.bot.dispatch([self.press(2, 1, "decline")], self.chat)
        self.assertEqual(self.board_api.problem_board()[self.problem(1)]["state"], "approved")
        self.assertIn("Not recorded", self.messages[-1])
        self.assertIn("override", self.messages[-1])

    def test_nested_html_and_footer_budget(self):
        shortened = self.bot._cut_html("<i><b>" + "x" * 2000 + "</b></i>", 1000)
        self.assertEqual(len(shortened), 1000)
        ElementTree.fromstring(f"<root>{shortened}</root>")
        lines = [f"{index:02} " + "x" * 870 for index in range(60)]
        parts = self.bot._batch_messages(lines)
        self.assertEqual("\n".join(parts).splitlines(), lines)
        for index, part in enumerate(parts, 1):
            self.assertLessEqual(len(part + f"\n<i>({index}/{len(parts)})</i>"), 3500)


if __name__ == "__main__":
    unittest.main()

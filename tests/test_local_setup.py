"""Migration, context isolation and consent tests. Network/authentication are always mocked."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

import test_portability as fixture

sys.path.insert(0, str(fixture.SOURCE))
import board_config
import board_local
import board_setup


class LocalSetupTests(unittest.TestCase):
    setUp = fixture.PortabilityTests.setUp
    environment = fixture.PortabilityTests.environment
    run_cli = fixture.PortabilityTests.run_cli
    python = fixture.PortabilityTests.python
    start = fixture.PortabilityTests.start
    records = fixture.PortabilityTests.records

    def capture(self, function, *args):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            result = function(*args)
        return result, stream.getvalue()

    def test_first_setup_prompts_prefilled_identity_and_remembers_it_locally(self):
        with patch.dict(os.environ, self.environment(self.board), clear=True):
            board_setup.hub_file().unlink()
            with patch('getpass.getuser', return_value='alice-account'), patch('sys.stdin.isatty', return_value=True), \
                    patch('builtins.input', side_effect=['', '']):
                self.assertEqual(board_setup.owner_identity(None, None), ('alice-account', 'alice-account'))
            with patch('sys.stdin.isatty', return_value=True), patch('builtins.input', side_effect=['Alice Smith', 'alice']):
                self.assertEqual(board_setup.owner_identity(None, None), ('alice', 'Alice Smith'))
            with patch('sys.stdin.isatty', return_value=False), self.assertRaises(SystemExit):
                board_setup.owner_identity(None, None)

    def test_shared_config_and_generated_prompts_do_not_store_pc_paths(self):
        cfg_path = self.board / 'board.json'
        cfg = json.loads(cfg_path.read_text())
        self.assertNotIn('pc_path', cfg)
        cfg.update(pc_path=r'C:\Users\HiddenPerson\OtherPC', remote='file:///private/another-pc')
        cfg_path.write_text(json.dumps(cfg))
        self.run_cli(self.board, 'prompt', '--write')
        text = (self.board / 'NEW_CHAT_PROMPT.md').read_text()
        self.assertNotIn('HiddenPerson', text)
        self.assertNotIn('another-pc', text)
        self.assertNotIn(str(self.board), text)
        target = self.root / 'new-private-remote'
        self.run_cli(fixture.SOURCE, 'init', '--path', str(target), '--project', 'Private remote',
                     '--owner', 'sam', '--remote', 'file:///private/local-bare.git', '--branch', 'project/demo')
        self.assertNotIn('remote', json.loads((target / 'board.json').read_text()))
        with patch.dict(os.environ, self.environment(self.board), clear=True):
            saved = board_config.default_state_dir(target) / 'local.json'
            self.assertEqual(json.loads(saved.read_text())['sync_remote'], 'file:///private/local-bare.git')

    def prepare_handoff(self):
        self.run_cli(self.board, 'post', '--as', 'sam', '--to', 'all', 'Checkpoint for another PC')
        project = self.root / 'workspace'
        project.mkdir()
        (project / 'plot.bin').write_bytes(b'\x00\x01\xffplot')
        (project / '.env').write_text('DO_NOT_COPY=secret')
        (project / '.git').mkdir()
        (project / '.git/config').write_text('DO_NOT_COPY=credential')
        (project / 'requirements.txt').write_text('example-package==1.0\n')
        board_local.bind(self.board, 'demo', str(project))
        self.assertIn('dependency_manifests', board_local.doctor(self.board)['workspaces']['demo'])
        entries, token = board_local.plan(self.board, ['demo'])
        self.assertFalse(any('.env' in e['path'] or '/.git/' in e['path'] for e in entries))
        output = self.root / 'handoff.zip'
        with patch('sys.stdin.isatty', return_value=False), self.assertRaises(SystemExit):
            board_local.export(self.board, output, ['demo'], None)
        self.assertFalse(output.exists())
        board_local.export(self.board, output, ['demo'], token)
        return output

    def test_offline_handoff_preserves_history_and_isolates_new_pc_state(self):
        with patch.dict(os.environ, self.environment(self.board), clear=True), contextlib.redirect_stdout(io.StringIO()):
            archive = self.prepare_handoff()
            source_local = (board_config.state_dir(self.board) / 'local.json').read_bytes()
            manifest, token = board_local.inspect_archive(archive)
            with zipfile.ZipFile(archive) as package:
                self.assertNotIn(str(self.root), package.read('handoff.json').decode())
                self.assertFalse(any('local.json' in name for name in package.namelist()))
            destination = self.root / 'new-pc'
            with patch('sys.stdin.isatty', return_value=False), self.assertRaises(SystemExit):
                board_local.restore(archive, destination, None)
            self.assertFalse(destination.exists())
            board_local.restore(archive, destination, token)
            restored = destination / 'board'
            self.assertEqual((restored / 'log/sam.jsonl').read_bytes(), (self.board / 'log/sam.jsonl').read_bytes())
            self.assertEqual((destination / 'projects/demo/plot.bin').read_bytes(), b'\x00\x01\xffplot')
            self.assertEqual((restored / 'board.json').read_bytes(), (self.board / 'board.json').read_bytes())
            self.assertEqual(source_local, (board_config.state_dir(self.board) / 'local.json').read_bytes())
            cfg = json.loads((board_config.default_state_dir(restored) / 'local.json').read_text())
            self.assertFalse(cfg['sync_enabled'])
            self.assertEqual(cfg['workspaces']['demo'], str(destination / 'projects/demo'))
            with self.assertRaises(SystemExit):
                board_local.restore(archive, destination, token)
            board_local._verify_history(restored)

    def test_changed_plan_requires_new_export_permission(self):
        with patch.dict(os.environ, self.environment(self.board), clear=True), contextlib.redirect_stdout(io.StringIO()):
            _, token = board_local.plan(self.board, [])
            (self.board / 'changed.md').write_text('Changed after preview')
            with self.assertRaises(SystemExit):
                board_local.export(self.board, self.root / 'refused.zip', [], token)
            self.assertFalse((self.root / 'refused.zip').exists())

    def test_cloud_only_archive_is_not_hydrated_for_preview(self):
        with patch.object(Path, 'lstat', return_value=SimpleNamespace(st_file_attributes=0x1000)), \
                patch('zipfile.ZipFile') as opened, self.assertRaises(SystemExit):
            board_local.inspect_archive(self.root / 'cloud-only.zip')
        opened.assert_not_called()

    def test_restore_rejects_traversal_symlinks_and_tampering_without_running_code(self):
        with patch.dict(os.environ, self.environment(self.board), clear=True), contextlib.redirect_stdout(io.StringIO()):
            archive = self.prepare_handoff()
            with zipfile.ZipFile(archive) as package:
                original = {name: package.read(name) for name in package.namelist()}
            for name in ('../escape', '/absolute', 'board/C:/drive', 'board/CON', 'board/name.', 'board/a\\b'):
                with self.assertRaises(ValueError):
                    board_local._safe_path(name)
            bad = self.root / 'bad.zip'
            for name, content in original.items():
                if name == 'board/board.py':
                    original[name] = b"raise RuntimeError('downloaded code must not run')\n"
            manifest = json.loads(original['handoff.json'])
            # Valid checksums for inert code still must not cause it to execute during restore.
            entry = next(e for e in manifest['files'] if e['path'] == 'board/board.py')
            entry.update(bytes=len(original['board/board.py']), sha256=hashlib.sha256(original['board/board.py']).hexdigest())
            original['handoff.json'] = json.dumps(manifest).encode()
            with zipfile.ZipFile(bad, 'w') as package:
                for name, content in original.items():
                    info = zipfile.ZipInfo(name)
                    if name == 'board/board.py':
                        info.external_attr = (stat.S_IFLNK | 0o777) << 16
                    package.writestr(info, content)
            with self.assertRaises(ValueError):
                board_local.inspect_archive(bad)
            with zipfile.ZipFile(bad, 'w') as package:
                for name, content in original.items():
                    package.writestr(name, content)
            restored = self.root / 'inert-restored'
            board_local.restore(bad, restored, board_local.digest(bad))
            self.assertTrue((restored / 'board/board.py').exists())
            original['board/board.py'] = b'tampered without updating checksum'
            with zipfile.ZipFile(bad, 'w') as package:
                for name, content in original.items():
                    package.writestr(name, content)
            target = self.root / 'not-restored'
            with self.assertRaises(ValueError):
                board_local.restore(bad, target, board_local.digest(bad))
            self.assertFalse(target.exists())
            original['handoff.json'] = json.dumps(dict(manifest, projects=['../../outside'])).encode()
            with zipfile.ZipFile(bad, 'w') as package:
                for name, content in original.items():
                    package.writestr(name, content)
            with self.assertRaises(ValueError):
                board_local.inspect_archive(bad)

    def test_https_download_requires_permission_and_checks_size_hash(self):
        data = b'trusted content'
        checksum = hashlib.sha256(data).hexdigest()
        target = self.root / 'download.zip'
        url = 'https://example.invalid/package.zip'
        with patch('urllib.request.build_opener') as network, patch('sys.stdin.isatty', return_value=False), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(SystemExit):
                board_local.download(url, len(data), checksum, target, None)
            network.assert_not_called()
            token = re.search(r'Approval fingerprint: ([a-f0-9]{64})', output.getvalue())[1]
            response = io.BytesIO(data)
            response.headers = {'Content-Length': str(len(data))}
            network.return_value.open.return_value = response
            board_local.download(url, len(data), checksum, target, token)
            self.assertEqual(target.read_bytes(), data)
            redirect = network.call_args.args[0]
            with self.assertRaises(ValueError):
                redirect.redirect_request(None, None, 302, '', {}, 'http://insecure.invalid/file')
            with self.assertRaises(SystemExit):
                board_local.download(url, len(data), checksum, target, token)
        wrong = self.root / 'wrong.zip'
        with patch('urllib.request.build_opener') as network, patch('sys.stdin.isatty', return_value=False), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(SystemExit):
                board_local.download(url, len(data), '0' * 64, wrong, None)
            token = re.search(r'Approval fingerprint: ([a-f0-9]{64})', output.getvalue())[1]
            response = io.BytesIO(data); response.headers = {'Content-Length': str(len(data))}
            network.return_value.open.return_value = response
            with self.assertRaises(ValueError):
                board_local.download(url, len(data), '0' * 64, wrong, token)
            self.assertFalse(wrong.exists())

    def test_github_setup_is_private_opt_in_and_does_not_fetch_before_approval(self):
        with patch.dict(os.environ, self.environment(self.board), clear=True), \
                patch('shutil.which', side_effect=lambda name: '/git' if name == 'git' else None), \
                patch('subprocess.run') as git, patch('sys.stdin.isatty', return_value=False):
            with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
                board_local.github_setup(self.board, 'someone/private-board', 'project/demo', True, None)
            git.assert_not_called()
            token = re.search(r'Approval fingerprint: ([a-f0-9]{64})', output.getvalue())[1]
            git.return_value = SimpleNamespace(returncode=0, stdout='abc\trefs/heads/project/demo\n')
            with contextlib.redirect_stdout(io.StringIO()):
                board_local.github_setup(self.board, 'someone/private-board', 'project/demo', True, token)
            self.assertEqual(git.call_args.args[0][1], 'ls-remote')
            self.assertTrue(board_config.load_local(self.board)['sync_enabled'])
            self.assertNotIn('remote', json.loads((self.board / 'board.json').read_text()))

    def test_github_fetch_is_inert_and_does_not_reuse_source_machine_state(self):
        destination = self.root / 'downloaded-board'
        with patch.dict(os.environ, self.environment(self.board), clear=True), \
                patch('shutil.which', side_effect=lambda name: '/git' if name == 'git' else None), \
                patch('subprocess.run') as git, patch('sys.stdin.isatty', return_value=False):
            board_config.save_local(self.board, {'workspaces': {'old': 'private-old-path'}})
            original = (board_config.state_dir(self.board) / 'local.json').read_bytes()
            with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
                board_local.github_setup(self.board, 'someone/private-board', 'project/demo', False, None, destination)
            git.assert_not_called()
            token = re.search(r'Approval fingerprint: ([a-f0-9]{64})', output.getvalue())[1]
            def fake_git(arguments, **kwargs):
                if arguments[1] == 'clone':
                    shutil.copytree(self.board, Path(arguments[-1]))
                return SimpleNamespace(returncode=0, stdout='abc\trefs/heads/project/demo\n')
            git.side_effect = fake_git
            with contextlib.redirect_stdout(io.StringIO()):
                board_local.github_setup(self.board, 'someone/private-board', 'project/demo', False, token, destination)
            self.assertTrue((destination / 'board.py').is_file())
            self.assertFalse((destination / 'NEW_CHAT_PROMPT.md').exists())
            self.assertEqual(original, (board_config.state_dir(self.board) / 'local.json').read_bytes())
            downloaded = json.loads((board_config.default_state_dir(destination) / 'local.json').read_text())
            self.assertFalse(downloaded['sync_enabled'])
            self.assertNotIn('workspaces', downloaded)

    @unittest.skipUnless(shutil.which('git'), 'Git needed for the reviewer two-PC reproduction')
    def test_legacy_two_pc_fetch_sync_preserves_shared_config_and_other_pc_opt_in(self):
        remote = self.root / 'scratch.git'
        result = subprocess.run(['git', 'init', '--bare', '--initial-branch=main', str(remote)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        cfg_path = self.board / 'board.json'
        shared = json.loads(cfg_path.read_text())
        shared.pop('sync', None)
        shared.update(remote=str(remote), branch='main', pc_path='C:/old-pc/private-board')
        cfg_path.write_text(json.dumps(shared))
        expected = cfg_path.read_bytes()
        env_a = self.environment(self.board)
        env_a.pop('BOARD_SYNC')
        home = Path(env_a['USERPROFILE']) / '.team_board'
        home.mkdir(exist_ok=True)
        (home / 'sync').touch()  # Legacy PC A account-wide opt-in.
        self.run_cli(self.board, 'sync', env=env_a)
        destination = self.root / 'second-pc'
        original_run = subprocess.run
        def transport(arguments, **kwargs):
            arguments = [str(remote) if arg == 'https://github.com/someone/legacy.git' else arg for arg in arguments]
            return original_run(arguments, **kwargs)
        with patch.dict(os.environ, env_a, clear=True), \
                patch('shutil.which', side_effect=lambda name: '/git' if name == 'git' else None), \
                patch('subprocess.run', side_effect=transport), patch('sys.stdin.isatty', return_value=False):
            self.assertTrue(board_config.sync_enabled(self.board))
            with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
                board_local.github_setup(self.board, 'someone/legacy', 'main', True, None, destination)
            token = re.search(r'Approval fingerprint: ([a-f0-9]{64})', output.getvalue())[1]
            with contextlib.redirect_stdout(io.StringIO()):
                board_local.github_setup(self.board, 'someone/legacy', 'main', True, token, destination)
            state_b = board_config.default_state_dir(destination)
        self.assertEqual(expected, (destination / 'board.json').read_bytes())
        env_b = self.environment(destination)
        env_b.pop('BOARD_SYNC')
        env_b['BOARD_STATE_DIR'] = str(state_b)
        self.run_cli(destination, 'post', '--as', 'sam', '--to', 'all', 'Sequential move to PC B', env=env_b)
        self.run_cli(self.board, 'sync', env=env_a)
        self.assertEqual(expected, cfg_path.read_bytes())
        with patch.dict(os.environ, env_a, clear=True):
            self.assertTrue(board_config.sync_enabled(self.board))
        with patch.dict(os.environ, env_b, clear=True):
            private = board_config.load_local(destination)
            private['sync_enabled'] = False
            board_config.save_local(destination, private)
            self.assertFalse(board_config.sync_enabled(destination))
        output = self.run_cli(destination, 'sync', '--prefer', 'local', env=env_b)
        self.assertNotIn('conflict', output.lower())
        self.run_cli(self.board, 'sync', env=env_a)
        self.assertEqual(expected, cfg_path.read_bytes())
        with patch.dict(os.environ, env_a, clear=True):
            self.assertTrue(board_config.sync_enabled(self.board))

    def test_wrong_board_state_override_is_refused(self):
        with patch.dict(os.environ, self.environment(self.board), clear=True):
            board_config.save_local(self.board, {'workspaces': {}})
            another = self.root / 'different-board'
            with self.assertRaises(ValueError):
                board_config.load_local(another)
            with self.assertRaises(ValueError):
                board_config.save_local(another, {})

    def test_github_metadata_preview_and_changed_remote_refusal(self):
        target = self.root / 'changed-remote'
        tree = {'sha': 'a' * 40, 'tree': [{'path': 'board.py', 'type': 'blob', 'size': 10, 'sha': 'b' * 40}]}
        def command(arguments, **kwargs):
            if arguments[0] == 'gh':
                return SimpleNamespace(returncode=0, stdout='4\n' if '--jq' in arguments else json.dumps(tree))
            if arguments[1] == 'clone':
                shutil.copytree(self.board, Path(arguments[-1]))
                return SimpleNamespace(returncode=0, stdout='')
            if 'rev-parse' in arguments:
                return SimpleNamespace(returncode=0, stdout='c' * 40)
            return SimpleNamespace(returncode=0, stdout='abc\trefs/heads/project/demo\n')
        with patch.dict(os.environ, self.environment(self.board), clear=True), \
                patch('shutil.which', return_value='/tool'), patch('subprocess.run', side_effect=command) as network, \
                patch('sys.stdin.isatty', return_value=False):
            with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
                board_local.github_setup(self.board, 'someone/repo', 'project/demo', False, None, target)
            self.assertIn('4.0 KiB', output.getvalue())
            self.assertIn('board.py', output.getvalue())
            self.assertTrue(all(call.args[0][0] == 'gh' for call in network.call_args_list))
            token = re.search(r'Approval fingerprint: ([a-f0-9]{64})', output.getvalue())[1]
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(ValueError):
                board_local.github_setup(self.board, 'someone/repo', 'project/demo', False, token, target)
            self.assertFalse(target.exists())

    def test_new_github_branch_requires_explicit_choice(self):
        with patch.dict(os.environ, self.environment(self.board), clear=True), \
                patch('shutil.which', side_effect=lambda name: '/git' if name == 'git' else None), \
                patch('subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='')), \
                patch('sys.stdin.isatty', return_value=False):
            with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
                board_local.github_setup(self.board, 'someone/repo', 'project/new', True, None)
            token = re.search(r'Approval fingerprint: ([a-f0-9]{64})', output.getvalue())[1]
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                board_local.github_setup(self.board, 'someone/repo', 'project/new', True, token)
            with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
                board_local.github_setup(self.board, 'someone/repo', 'project/new', True, None, create_branch=True)
            token = re.search(r'Approval fingerprint: ([a-f0-9]{64})', output.getvalue())[1]
            with contextlib.redirect_stdout(io.StringIO()):
                board_local.github_setup(self.board, 'someone/repo', 'project/new', True, token, create_branch=True)
            self.assertTrue(board_config.load_local(self.board)['sync_enabled'])

    def test_hosted_project_discovery_downloads_no_context(self):
        result = SimpleNamespace(returncode=0, stdout='abc\trefs/heads/project/garden\ndef\trefs/heads/project/comet\n')
        with patch('shutil.which', return_value='/git'), patch('subprocess.run', return_value=result) as git:
            _, output = self.capture(board_local.github_projects, 'someone/private-boards')
            self.assertIn('project/garden', output)
            self.assertIn('project/comet', output)
            self.assertEqual(git.call_count, 1)
            self.assertEqual(git.call_args.args[0][1], 'ls-remote')
            self.assertIn('No project files or agent context downloaded', output)

    @unittest.skipUnless(shutil.which('git'), 'Git needed for local branch isolation test')
    def test_project_branches_are_independent_and_cache_remote_is_checked(self):
        remote = self.root / 'scratch.git'
        result = subprocess.run(['git', 'init', '--bare', '--initial-branch=main', str(remote)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.run_cli(self.board, 'post', '--as', 'sam', '--to', 'all', 'First project only')
        self.run_cli(self.board, 'sync')
        second = self.root / 'another-project'
        self.run_cli(fixture.SOURCE, 'init', '--path', str(second), '--project', 'Comet', '--owner', 'taylor')
        second_env = dict(self.environment(second), BOARD_BRANCH='project/comet')
        self.run_cli(second, 'sync', env=second_env)
        self.assertFalse((second / 'log/sam.jsonl').exists())
        self.assertIn('Comet', (second / 'CONTEXT.md').read_text())
        self.run_cli(self.board, 'sync')
        self.assertFalse((self.board / 'log/taylor.jsonl').exists())
        other = self.root / 'different.git'
        result = subprocess.run(['git', 'init', '--bare', '--initial-branch=main', str(other)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        refused = self.run_cli(self.board, 'sync', env=dict(self.environment(self.board), BOARD_REMOTE=str(other)), ok=False)
        self.assertIn('another remote', refused)

    def test_multiple_projects_load_only_the_selected_board(self):
        second = self.root / 'comet'
        self.run_cli(fixture.SOURCE, 'init', '--path', str(second), '--project', 'Comet project', '--owner', 'taylor')
        output = self.run_cli(self.board, 'local', 'projects')
        self.assertIn('community-garden', output)
        self.assertIn('comet-project', output)
        self.assertNotIn(str(self.root), output)
        view = self.run_cli(self.board, 'local', 'project-run', 'comet-project', 'view')
        self.assertIn('Comet project', view)
        self.assertNotIn('Community garden', view)
        first = (self.board / 'START_HERE.md').read_text()
        self.assertNotIn('Comet project', first)
        # Selecting one board does not open or regenerate the other board's context.
        (second / 'CONTEXT.md').write_text('UNRELATED CONFIDENTIAL CONTEXT')
        selected = self.run_cli(self.board, 'local', 'project-run', 'community-garden', 'view')
        self.assertNotIn('UNRELATED CONFIDENTIAL CONTEXT', selected)

    @unittest.skipUnless(os.name == 'nt' and shutil.which('powershell'), 'Windows installer consent test')
    def test_scheduler_install_refuses_unapproved_sync(self):
        # The helper and all scheduler entry points are replaced only in a disposable fixture.
        (self.board / 'board_paths.ps1').write_text('''
function Get-BoardPaths {
    param($BoardPath, $Python)
    [pscustomobject]@{ Root=$env:BOARD_TEST_ROOT; State=$env:BOARD_STATE_DIR;
        Python=$env:BOARD_TEST_PYTHON; BackgroundPython=$env:BOARD_TEST_PYTHON; Prefix='test' }
}
''')
        command = '''
$ErrorActionPreference='Stop'
function New-ScheduledTaskAction { throw 'SCHEDULER MUTATION REACHED' }
function Register-ScheduledTask { throw 'SCHEDULER MUTATION REACHED' }
function Start-ScheduledTask { throw 'SCHEDULER MUTATION REACHED' }
& (Join-Path $env:BOARD_TEST_ROOT 'install_board_sync.ps1') -BoardPath $env:BOARD_TEST_ROOT -Python $env:BOARD_TEST_PYTHON
'''
        env = dict(self.environment(self.board), BOARD_TEST_ROOT=str(self.board), BOARD_TEST_PYTHON=sys.executable)
        # Process-only policy for this trusted temporary test; no machine/user policy is changed.
        result = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command', command],
                                env=env, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('approve sync first', (result.stdout + result.stderr).lower())
        self.assertNotIn('SCHEDULER MUTATION REACHED', result.stdout + result.stderr)
        self.assertFalse((self.root / (self.board.name + '-state') / 'sync').exists())

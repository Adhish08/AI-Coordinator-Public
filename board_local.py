"""Local setup and explicit, size-aware PC handoff. No hosted account is required."""
from __future__ import annotations

import hashlib
import argparse
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile

import board_config

FORMAT = "ai-coordinator-handoff/1"
SKIP_DIRS = {".git", ".ssh", ".aws", ".codex", ".agents", "__pycache__", ".venv", "venv",
             "node_modules", "views", ".pytest_cache", ".team_board"}
SKIP_FILES = {"START_HERE.md", "NEW_CHAT_PROMPT.md", ".sync_state.json", "local.json", "telegram.json", "wake.json",
              "wake_state.json", "credentials.json", ".DS_Store"}
CHUNK = 1024 * 1024


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}"
        value /= 1024


def show_files(entries: list[dict], full: bool = False) -> None:
    shown = entries if full else entries[:40]
    for entry in shown:
        label = json.dumps(entry['path'], ensure_ascii=False)[1:-1]
        print(f"  {human_size(entry['bytes']):>12}  {label}")
    if len(shown) < len(entries):
        print(f"  ... {len(entries) - len(shown)} further files; use --full-list to inspect all.")


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for data in iter(lambda: stream.read(CHUNK), b""):
            value.update(data)
    return value.hexdigest()


def cleanup_staging(path: Path, parent: Path, prefix: str) -> None:
    if not path.exists():
        return
    resolved = path.resolve()
    if resolved.parent != parent.resolve() or not path.name.startswith(prefix) or path.is_symlink():
        raise ValueError("Refusing cleanup outside the verified staging parent.")
    def writable(function, filename, error):
        target = Path(filename).resolve()
        if not target.is_relative_to(resolved):
            raise ValueError("Refusing cleanup outside staging.")
        os.chmod(filename, stat.S_IWRITE | stat.S_IREAD)
        function(filename)
    shutil.rmtree(path, onerror=writable)


def approval(token: str | None, expected: str, description: str) -> None:
    print(description)
    print(f"Approval fingerprint: {expected}")
    if token == expected:
        return
    if token is not None:
        raise SystemExit("Approval does not match this exact operation; inspect the new preview first.")
    if sys.stdin.isatty() and input("Proceed? Type yes to approve [no]: ").strip().lower() == "yes":
        return
    raise SystemExit("Nothing transferred. Review the preview, then explicitly approve with --approve <fingerprint>.")


def private_root(root: Path) -> dict:
    return board_config.load_local(root)


def bind(root: Path, name: str, path: str, primary: bool = False) -> None:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{1,30}", name):
        raise SystemExit("Workspace names must be 2-31 lowercase letters, digits, - or _.")
    target = Path(path).expanduser().resolve()
    if not target.is_dir() or target == root or target.is_relative_to(root) or root.is_relative_to(target):
        raise SystemExit("Bind a separate existing project directory, outside the board.")
    cfg = private_root(root)
    cfg.setdefault("workspaces", {})[name] = str(target)
    if primary:
        cfg["repository"] = str(target)
    board_config.save_local(root, cfg)
    print(f"Bound {name!r} on this PC only. No shared config or project files changed.")


def doctor(root: Path) -> dict:
    cfg = private_root(root)
    workspaces = {name: {"available": Path(path).is_dir(), "dependency_manifests": [
        filename for filename in ("pyproject.toml", "requirements.txt", "environment.yml", "package.json")
        if (Path(path) / filename).is_file()]} for name, path in cfg.get("workspaces", {}).items()}
    result = {"os": platform.system(), "python": platform.python_version(),
              "python_supported": sys.version_info >= (3, 10), "git_available": bool(shutil.which("git")),
              "board_available": (root / "board.py").is_file(),
              "local_free_bytes": shutil.disk_usage(root).free, "workspaces": workspaces,
              "sync_configured": bool(cfg.get("sync_remote")),
              "telegram_credentials_present": bool(os.environ.get("TELEGRAM_TOKEN")),
              "download_required_for_core": False,
              "next": "Read START_HERE.md and RULES.md, then start the registered agent. "
                      "No script, agent, model, installer or paid service was started."}
    print(f"Local environment: {result['os']} / Python {result['python']}")
    print(f"Python supported: {'yes' if result['python_supported'] else 'NO: need 3.10+'}")
    print(f"Git: {'available' if result['git_available'] else 'not installed (needed only for Git sync)'}")
    print(f"Free disk: {human_size(result['local_free_bytes'])}; core downloads needed: none")
    print(f"Private sync configured on this PC: {'yes' if result['sync_configured'] else 'no'}")
    if not (root / "agents.json").exists():
        print("This is a tool copy, not an initialised project board. Run init for a new project.")
    for status in (root / "status").glob("*.json"):
        value = json.loads(status.read_text(encoding="utf-8"))
        if value.get("state") == "active" or value.get("locks"):
            print(f"Session/lock to check: {status.stem}, state {value.get('state')}, "
                  f"task {value.get('task') or 'none'}, last heartbeat {value.get('heartbeat') or 'unknown'}.")
    print("A still-live writer must stop, or the owner must authorise takeover; migration never bypasses that guard.")
    for name, state in workspaces.items():
        print(f"Project {name}: {'available locally' if state['available'] else 'MISSING: bind its new location'}")
        if state["dependency_manifests"]:
            print("  Dependency files: " + ", ".join(state["dependency_manifests"]) + "; review before installing, nothing installed.")
    print(result['next'])
    return result


def _safe_path(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    if (not name or "\\" in name or path.is_absolute() or path.as_posix() != name
            or any(part in (".", "..", "") or re.search(r'[\x00-\x1f<>:"|?*]', part) or part.endswith((".", " "))
                   or part.split(".")[0].upper() in reserved for part in path.parts)):
        raise ValueError(f"unsafe portable path: {name!r}")
    return path


def _entries(root: Path, selected: list[str]) -> list[dict]:
    roots = [("board", root)]
    mapped = private_root(root).get("workspaces", {}) if selected else {}
    for name in selected:
        if name not in mapped:
            raise SystemExit(f"Workspace {name!r} is not bound on this PC. Use local bind first.")
        roots.append((f"projects/{name}", Path(mapped[name]).resolve()))
    entries = []
    folded = set()
    for prefix, folder in roots:
        for parent, dirs, files in os.walk(folder, followlinks=False):
            def available(path):
                info = path.lstat()
                # Do not follow links/junctions or hydrate cloud-only placeholders implicitly.
                if getattr(info, "st_file_attributes", 0) & (0x1000 | 0x400000):
                    raise SystemExit("Some selected files are cloud-only. Download them explicitly through "
                                     "your provider before making this local handoff.")
                if path.is_symlink():
                    return False
                if getattr(info, "st_file_attributes", 0) & 0x400:
                    tag = getattr(info, "st_reparse_tag", 0)
                    if tag & ~0x0000F000 != 0x9000001A:  # Only locally available Windows cloud files.
                        return False
                return True
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and available(Path(parent) / d))
            for filename in sorted(files):
                if filename in SKIP_FILES or filename.startswith(".env") or filename.endswith((".tmp", ".pyc", ".pem", ".key", ".remote")):
                    continue
                source = Path(parent) / filename
                if not available(source) or not source.is_file():
                    continue
                rel = prefix + "/" + source.relative_to(folder).as_posix()
                _safe_path(rel)
                if rel.casefold() in folded:
                    raise SystemExit("Selected files have a cross-platform case collision.")
                folded.add(rel.casefold())
                info = source.stat()
                entries.append(dict(path=rel, source=str(source), bytes=info.st_size, modified=info.st_mtime_ns))
    return entries


def plan(root: Path, selected: list[str], full: bool = False) -> tuple[list[dict], str]:
    entries = _entries(root, selected)
    public = [{key: e[key] for key in ("path", "bytes", "modified")} for e in entries]
    token = hashlib.sha256(json.dumps(public, sort_keys=True).encode()).hexdigest()
    print(f"Private project handoff: {len(entries)} files / {human_size(sum(e['bytes'] for e in entries))} before compression")
    show_files(entries, full)
    print("Excluded: Git metadata, environments, caches, known credential files and machine state. "
          "Review selected project files for private content before sharing.")
    print(f"Approval fingerprint: {token}")
    return entries, token


def export(root: Path, output: Path, selected: list[str], token: str | None) -> None:
    output = output.expanduser().resolve()
    if output.exists() or output.is_relative_to(root):
        raise SystemExit("Choose a new archive outside the board.")
    for path in private_root(root).get("workspaces", {}).values():
        if output.is_relative_to(Path(path).resolve()):
            raise SystemExit("Choose an archive outside the selected workspaces.")
    # An active writer or held lock must finish its handover first.
    from datetime import datetime, timedelta, timezone
    for path in (root / "status").glob("*.json"):
        value = json.loads(path.read_text(encoding="utf-8"))
        recent = False
        if value.get("heartbeat"):
            beat = datetime.fromisoformat(value["heartbeat"])
            if beat.tzinfo is None:
                beat = beat.replace(tzinfo=timezone.utc)
            recent = beat > datetime.now(timezone.utc) - timedelta(minutes=30)
        if value.get("locks") or (value.get("state") == "active" and recent):
            raise SystemExit("Stop active sessions and release locks before exporting a consistent handoff.")
    entries, expected = plan(root, selected)
    approval(token, expected, f"Create a new handoff: {len(entries)} files, {sum(e['bytes'] for e in entries)} source bytes. "
             "No installation or task execution. The tool uploads nothing itself; an existing cloud folder may sync through its provider.")
    output.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary_name = tempfile.mkstemp(prefix=".handoff-", dir=output.parent)
    os.close(handle)
    temporary = Path(temporary_name)
    manifest = dict(format=FORMAT, projects=selected, files=[])
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
            for entry in entries:
                value = hashlib.sha256()
                size = 0
                with Path(entry["source"]).open("rb") as source, archive.open(entry["path"], "w", force_zip64=True) as target:
                    for data in iter(lambda: source.read(CHUNK), b""):
                        target.write(data); value.update(data); size += len(data)
                if size != entry["bytes"]:
                    raise RuntimeError("A source file changed while exporting; retry after writers stop.")
                manifest["files"].append(dict(path=entry["path"], bytes=size, sha256=value.hexdigest()))
            archive.writestr("handoff.json", json.dumps(manifest, sort_keys=True))
        if _entries(root, selected) != entries:
            raise RuntimeError("The source changed while exporting; no handoff published.")
        if output.exists():
            raise RuntimeError("The destination appeared while exporting; nothing overwritten.")
        temporary.rename(output)
        print(json.dumps({"archive_bytes": output.stat().st_size, "sha256": digest(output)}, indent=2))
    finally:
        temporary.unlink(missing_ok=True)


def inspect_archive(path: Path, full: bool = False) -> tuple[dict, str]:
    if getattr(path.lstat(), "st_file_attributes", 0) & (0x1000 | 0x400000):
        raise SystemExit("Archive is cloud-only. Approve/download it through your existing provider before inspection; "
                         "this tool will not hydrate it silently.")
    with zipfile.ZipFile(path) as archive:
        if archive.getinfo("handoff.json").file_size > 10 * 1024 * 1024:
            raise ValueError("handoff manifest is too large")
        manifest = json.loads(archive.read("handoff.json"))
        if manifest.get("format") != FORMAT or not isinstance(manifest.get("files"), list):
            raise ValueError("not a supported handoff")
        projects = manifest.get("projects", [])
        if (not isinstance(projects, list) or any(not isinstance(name, str) or not re.fullmatch(
                r"[a-z][a-z0-9_-]{1,30}", name) for name in projects) or len(set(projects)) != len(projects)):
            raise ValueError("invalid logical project names")
        names = set(); folded = set()
        for entry in manifest["files"]:
            name = entry["path"]; parts = _safe_path(name).parts
            if parts[0] not in ("board", "projects") or len(parts) < 2:
                raise ValueError("payload must be under board/ or projects/")
            if parts[0] == "projects" and (len(parts) < 3 or parts[1] not in projects):
                raise ValueError("undeclared project payload")
            if any(part in SKIP_DIRS for part in parts) or parts[-1] in SKIP_FILES or parts[-1].startswith(".env"):
                raise ValueError("machine state or credential paths are not allowed in a handoff")
            if name.casefold() in folded:
                raise ValueError("duplicate/case-colliding payload")
            names.add(name); folded.add(name.casefold())
            info = archive.getinfo(name)
            if (info.file_size != entry["bytes"] or not isinstance(entry["bytes"], int) or entry["bytes"] < 0
                    or stat.S_ISLNK(info.external_attr >> 16)
                    or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])):
                raise ValueError("invalid payload size, type or checksum")
        if len(archive.namelist()) != len(names) + 1 or set(archive.namelist()) != names | {"handoff.json"}:
            raise ValueError("archive has duplicate or undeclared files")
        if "board/board.py" not in names or "board/agents.json" not in names:
            raise ValueError("handoff lacks the board or roster")
    fingerprint = digest(path)
    print(f"Handoff: {len(names)} files, download/copy size {human_size(path.stat().st_size)}, "
          f"disk needed {human_size(sum(e['bytes'] for e in manifest['files']))}")
    show_files(manifest["files"], full)
    print(f"Approval fingerprint: {fingerprint}")
    return manifest, fingerprint


def _verify_history(root: Path) -> None:
    for path in (root / "log").glob("*.jsonl"):
        previous = ""
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            body = {key: value for key, value in record.items() if key != "hash"}
            value = hashlib.sha256((previous + json.dumps(body, sort_keys=True, separators=(",", ":"),
                                                         ensure_ascii=False)).encode()).hexdigest()
            if record.get("prev") != previous or record.get("hash") != value:
                raise ValueError(f"broken history: {path.name}")
            previous = value


def restore(archive_path: Path, destination: Path, token: str | None) -> None:
    destination = destination.expanduser().resolve()
    if destination.exists():
        raise SystemExit("Restore requires a new destination; existing boards are never overwritten.")
    if board_config.default_state_dir(destination / "board").exists():
        raise SystemExit("This destination has previous local board state; choose a new destination.")
    manifest, expected = inspect_archive(archive_path)
    expanded = sum(e["bytes"] for e in manifest["files"])
    parent = destination.parent
    while not parent.exists():
        parent = parent.parent
    if shutil.disk_usage(parent).free < expanded + 10 * CHUNK:
        raise SystemExit("Not enough free disk space for this handoff.")
    approval(token, expected, f"Restore {len(manifest['files'])} files, {expanded} expanded bytes, into a NEW folder. "
             "No downloaded code, hooks, installers or agents will be run.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".restore-", dir=destination.parent))
    try:
        with zipfile.ZipFile(archive_path) as archive:
            for entry in manifest["files"]:
                target = temporary / entry["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                value = hashlib.sha256()
                with archive.open(entry["path"]) as source, target.open("wb") as output:
                    for data in iter(lambda: source.read(CHUNK), b""):
                        output.write(data); value.update(data)
                if value.hexdigest() != entry["sha256"]:
                    raise ValueError("payload checksum mismatch; nothing restored")
        board = temporary / "board"
        _verify_history(board)  # trusted validator; never execute the archive's board.py
        for path in (board / "status").glob("*.json"):
            value = json.loads(path.read_text(encoding="utf-8"))
            value.update(state="idle", session="", locks=[])
            path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
        if digest(archive_path) != expected or destination.exists():
            raise ValueError("Archive/destination changed after preview; nothing restored.")
        temporary.rename(destination)
    finally:
        cleanup_staging(temporary, destination.parent, ".restore-")
    local = {"sync_enabled": False, "workspaces": {
        name: str(destination / "projects" / name) for name in manifest.get("projects", [])}}
    board_config.save_local(destination / "board", local, use_override=False)
    print("Restored. Paths were derived on this PC; credentials, sessions and automatic sync were not copied. "
          "Read the handover and run local doctor before starting registered agents.")


def download(url: str, size: int, checksum: str, output: Path, token: str | None) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.username or parsed.password or not parsed.hostname:
        raise SystemExit("Use an HTTPS URL without embedded credentials.")
    if size < 0 or not re.fullmatch(r"[0-9a-f]{64}", checksum):
        raise SystemExit("A trusted exact byte size and SHA-256 are required before download.")
    output = output.expanduser().resolve()
    if output.exists() or not output.parent.is_dir():
        raise SystemExit("Choose a new file in an existing directory.")
    expected = hashlib.sha256(json.dumps([url, size, checksum, str(output)]).encode()).hexdigest()
    approval(token, expected, f"Download from {parsed.hostname}: exactly {size} bytes, free disk "
             f"{shutil.disk_usage(output.parent).free} bytes. Saves a file only; nothing will be executed.")
    if shutil.disk_usage(output.parent).free < size + CHUNK:
        raise SystemExit("Not enough free disk space.")
    handle, filename = tempfile.mkstemp(prefix=".download-", dir=output.parent)
    os.close(handle); temporary = Path(filename)
    try:
        value = hashlib.sha256(); received = 0
        class SecureRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, request, fp, code, msg, headers, newurl):
                target = urllib.parse.urlsplit(newurl)
                if target.scheme != "https" or target.username or target.password:
                    raise ValueError("Refusing an unsafe redirect before making the new request.")
                return super().redirect_request(request, fp, code, msg, headers, newurl)
        opener = urllib.request.build_opener(SecureRedirect())
        with opener.open(url, timeout=60) as response, temporary.open("wb") as target:
            length = response.headers.get("Content-Length")
            if length is not None and int(length) != size:
                raise ValueError("Server's download size differs from the approved size.")
            while received < size:
                data = response.read(min(CHUNK, size - received))
                if not data:
                    break
                received += len(data)
                value.update(data); target.write(data)
        if received != size or value.hexdigest() != checksum:
            raise ValueError("Downloaded size/checksum does not match; file discarded.")
        if output.exists():
            raise ValueError("Destination appeared; nothing overwritten.")
        temporary.rename(output)
        print("Downloaded and verified. No extraction, installation or script execution performed.")
    finally:
        temporary.unlink(missing_ok=True)


def github_remote(repository: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repository) or repository.split("/")[1] in (".", ".."):
        raise SystemExit("Use an owner/repository name, without a token or URL.")
    return f"https://github.com/{repository}.git"


def github_projects(repository: str) -> None:
    """Discover project branches without downloading their files or contexts."""
    import subprocess
    remote = github_remote(repository)
    if not shutil.which("git"):
        raise ValueError("Install Git first, or inspect project branches on GitHub in your browser.")
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    try:
        result = subprocess.run(["git", "ls-remote", "--heads", remote, "refs/heads/project/*"],
                                capture_output=True, text=True, env=env, timeout=60)
    except subprocess.SubprocessError:
        raise ValueError("Project-list request timed out; nothing was downloaded or changed.")
    if result.returncode:
        raise ValueError("Cannot list private projects. Sign in locally and check access first.")
    rows = [line.split()[-1].removeprefix("refs/heads/") for line in result.stdout.splitlines() if line.split()]
    for name in rows:
        print(json.dumps(name, ensure_ascii=False))
    print(f"{len(rows)} project branch(es). No project files or agent context downloaded.")


def github_setup(root: Path, repository: str, branch: str, enable: bool, token: str | None,
                 destination: Path | None = None, full: bool = False, create_branch: bool = False) -> None:
    """Prepare private hosted sync without creating accounts, repos, invitations or installing tools."""
    import subprocess
    remote = github_remote(repository)
    if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", branch) or ".." in branch or "//" in branch
            or branch == "HEAD" or any(part.startswith(".") or part.endswith((".", ".lock")) for part in branch.split("/"))
            or branch.endswith("/")):
        raise SystemExit("Supply a nonempty Git branch name.")
    if destination is not None:
        destination = destination.expanduser().resolve()
        if destination.exists():
            raise SystemExit("Download requires a new board folder; existing files are never overwritten.")
        if board_config.default_state_dir(destination).exists():
            raise SystemExit("This destination has previous local board state; choose a new board folder.")
    estimate = None
    has_git, has_cli = bool(shutil.which("git")), bool(shutil.which("gh"))
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GH_PROMPT_DISABLED="1")
    def metadata(arguments):
        try:
            return subprocess.run(arguments, capture_output=True, text=True, env=env, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
    # Metadata only; never prints credentials or starts a browser/installer.
    if has_cli:
        result = metadata(["gh", "api", "--hostname", "github.com", f"repos/{repository}", "--jq", ".size"])
        if result is not None and result.returncode == 0 and result.stdout.strip().isdigit():
            estimate = int(result.stdout.strip()) * 1024
    remote_files = None
    remote_tree = None
    if has_cli:
        ref = urllib.parse.quote(branch, safe="")
        result = metadata(["gh", "api", "--hostname", "github.com", f"repos/{repository}/git/trees/{ref}?recursive=1"])
        if result is not None and result.returncode == 0:
            try:
                tree = json.loads(result.stdout)
                if isinstance(tree, dict) and not tree.get("truncated") and isinstance(tree.get("tree"), list):
                    remote_files = [{"path": item["path"], "bytes": item.get("size", 0), "sha": item.get("sha")}
                                    for item in tree.get("tree", []) if item.get("type") == "blob"]
                    remote_tree = tree.get("sha")
            except (ValueError, TypeError, KeyError):
                pass
    summary = {"repository": repository, "branch": branch, "git_available": has_git,
               "github_cli_available": has_cli, "reported_repository_bytes_estimate": estimate,
               "exact_git_transfer_bytes": "unknown until transfer; estimate is not a byte limit",
               "private_access": "An authorised GitHub account is required; no new email is required if you already have one.",
               "storage": "Working board and Git cache stay local; absolute paths and credentials are not shared.",
               "sign_in": "Use Git Credential Manager, or run gh auth login --hostname github.com --web locally.",
               "privacy": "Use a separate private tool-distribution repository; do not invite people to a private project-history repo.",
               "automatic_sync": "Off until you explicitly enable it. Later regular sync is included in that opt-in."}
    expected = hashlib.sha256(json.dumps([remote, branch, estimate, str(destination) if destination else None,
                                        enable, remote_files, remote_tree, create_branch], sort_keys=True).encode()).hexdigest()
    summary["approval"] = expected
    print(f"Private hosted sync: {repository}, branch {branch}")
    print(f"Git: {'available' if has_git else 'not installed'}; GitHub CLI: {'available' if has_cli else 'optional, not installed'}")
    print(f"Repository size estimate: {human_size(estimate) if estimate is not None else 'UNKNOWN'}; actual Git transfer can differ.")
    if remote_files is None:
        print("Remote file list unavailable: authenticate GitHub CLI for a metadata preview, or explicitly approve an unknown-size Git transfer.")
    else:
        print(f"Selected branch file preview: {len(remote_files)} files (metadata only)")
        show_files(remote_files, full)
    for key in ("private_access", "storage", "sign_in", "privacy", "automatic_sync"):
        print(summary[key])
    if destination:
        print(f"Download destination (this PC only): {destination}")
    if create_branch:
        print("If the branch is absent, the first explicitly enabled sync may create a new empty project branch.")
    print(f"Approval fingerprint: {expected}")
    if not enable and destination is None:
        return
    if not has_git:
        raise SystemExit("Install Git from its official site first. No installer was downloaded or run.")
    approval(token, expected, ("Download a working board" if destination else "Enable hosted Git sync") +
             (" and permit subsequent regular sync. " if enable else "; automatic sync stays off. ") +
             f"Reported repository size: {estimate if estimate is not None else 'UNKNOWN'} bytes; actual transfer can differ. "
             "No model, environment package or arbitrary project installer will be run.")
    try:
        result = subprocess.run(["git", "ls-remote", "--heads", remote, branch], capture_output=True,
                                text=True, env=env, timeout=60)
    except subprocess.SubprocessError:
        raise ValueError("GitHub connection check timed out; settings were not changed.")
    if result.returncode or (not result.stdout.strip() and (not create_branch or destination is not None)):
        raise SystemExit("Cannot read the selected branch. Sign in/check access, or explicitly choose --create-branch "
                         "for a new board. Connection settings were not changed.")
    target_root = root
    if destination:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = Path(tempfile.mkdtemp(prefix=".board-fetch-", dir=destination.parent))
        try:
            cache = temporary / "source"
            clone_env = dict(env, GIT_LFS_SKIP_SMUDGE="1")
            result = subprocess.run(["git", "clone", "--single-branch", "--branch", branch, "--", remote, str(cache)],
                                    capture_output=True, text=True, env=clone_env, timeout=900)
            if result.returncode:
                raise RuntimeError("Git download failed. No destination published; check access/network and retry.")
            if remote_tree:
                actual = subprocess.run(["git", "-C", str(cache), "rev-parse", "HEAD^{tree}"], capture_output=True,
                                        text=True, env=clone_env, timeout=30)
                if actual.returncode or actual.stdout.strip() != remote_tree:
                    raise ValueError("Remote files changed after the preview. Review and approve a fresh preview.")
            staged = temporary / "board"
            staged.mkdir()
            for entry in _entries(cache, []):
                target = staged / PurePosixPath(entry["path"]).relative_to("board")
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(entry["source"], target)
            if not (staged / "board.py").is_file() or not (staged / "agents.json").is_file():
                raise ValueError("Selected branch is not an initialised board. Use init for a new project.")
            _verify_history(staged)
            # Existing remote session tokens are not authority on the new PC.
            # Preserve recent active status so start still refuses a live writer;
            # the old PC's agent must stop (or the owner must authorise takeover).
            if destination.exists():
                raise ValueError("Destination appeared; nothing overwritten.")
            staged.rename(destination)
            target_root = destination
        finally:
            cleanup_staging(temporary, destination.parent, ".board-fetch-")
    cfg = {} if destination else private_root(target_root)
    cfg.update(sync_remote=remote, sync_branch=branch, sync_enabled=True)
    cfg["sync_enabled"] = enable
    board_config.save_local(target_root, cfg, use_override=destination is None)
    print("Hosted connection saved on this PC. The old PC need not be awake; only previously pushed work is available. "
          "No downloaded scripts were executed. Review the board, then run board.py start-here and prompt --write there. "
          "Respect any still-live agent session before starting work.")


def add_commands(sub, root: Path) -> None:
    local = sub.add_parser("local", help="local setup, environment check and consent-aware PC handoff")
    actions = local.add_subparsers(dest="local_op", required=True)
    import board_setup
    sp = actions.add_parser("projects", help="list local project ids without loading their boards")
    def projects(a):
        for name, location in sorted(board_setup.load_hub().get("projects", {}).items()):
            print(f"{name}: {'available on this PC' if Path(location).is_dir() else 'missing: locate its board folder'}")
    sp.set_defaults(fn=projects)
    sp = actions.add_parser("project-add"); sp.add_argument("id"); sp.add_argument("path", type=Path)
    def add_project(a):
        target = a.path.expanduser().resolve()
        if not (target / "board.py").is_file() or not (target / "agents.json").is_file():
            raise ValueError("Select an existing board directory.")
        board_setup.register_project(a.id, target)
        print(f"Registered {a.id} on this PC only; no other project data loaded.")
    sp.set_defaults(fn=add_project)
    sp = actions.add_parser("project-run", help="explicitly run a board command in one selected project")
    sp.add_argument("id"); sp.add_argument("arguments", nargs=argparse.REMAINDER)
    def project_run(a):
        import subprocess
        if not a.arguments:
            raise ValueError("Supply the selected project's board command, such as view or agent list.")
        target = board_setup.load_hub().get("projects", {}).get(a.id)
        if not target or not (Path(target) / "board.py").is_file():
            raise ValueError("That project has no available local board.")
        env = {key: value for key, value in os.environ.items() if key not in
               ("BOARD_SESSION", "BOARD_STATE_DIR", "BOARD_SYNC_DIR", "BOARD_REMOTE", "BOARD_BRANCH")}
        env["TEAM_BOARD"] = target
        result = subprocess.run([sys.executable, str(Path(target) / "board.py"), *a.arguments], env=env)
        raise SystemExit(result.returncode)
    sp.set_defaults(fn=project_run)
    sp = actions.add_parser("doctor"); sp.set_defaults(fn=lambda a: doctor(root))
    sp = actions.add_parser("bind"); sp.add_argument("name"); sp.add_argument("path"); sp.add_argument("--primary", action="store_true")
    sp.set_defaults(fn=lambda a: bind(root, a.name, a.path, a.primary))
    sp = actions.add_parser("locate", help="show a workspace's current path on this PC only"); sp.add_argument("name")
    def locate(a):
        path = private_root(root).get("workspaces", {}).get(a.name)
        if not path or not Path(path).is_dir():
            raise ValueError("Workspace unavailable on this PC; bind its local location first.")
        print(Path(path).resolve())
    sp.set_defaults(fn=locate)
    sp = actions.add_parser("plan"); sp.add_argument("--include", action="append", default=[]); sp.add_argument("--full-list", action="store_true")
    sp.set_defaults(fn=lambda a: plan(root, a.include, a.full_list))
    sp = actions.add_parser("export"); sp.add_argument("output", type=Path)
    sp.add_argument("--include", action="append", default=[]); sp.add_argument("--approve")
    sp.set_defaults(fn=lambda a: export(root, a.output, a.include, a.approve))
    sp = actions.add_parser("inspect"); sp.add_argument("archive", type=Path); sp.add_argument("--full-list", action="store_true")
    sp.set_defaults(fn=lambda a: inspect_archive(a.archive, a.full_list))
    sp = actions.add_parser("restore"); sp.add_argument("archive", type=Path)
    sp.add_argument("--path", type=Path, required=True); sp.add_argument("--approve")
    sp.set_defaults(fn=lambda a: restore(a.archive, a.path, a.approve))
    sp = actions.add_parser("download"); sp.add_argument("url"); sp.add_argument("--bytes", type=int, required=True)
    sp.add_argument("--sha256", required=True); sp.add_argument("--path", type=Path, required=True); sp.add_argument("--approve")
    sp.set_defaults(fn=lambda a: download(a.url, a.bytes, a.sha256, a.path, a.approve))
    sp = actions.add_parser("github-setup"); sp.add_argument("repository"); sp.add_argument("--branch", required=True)
    sp.add_argument("--enable", action="store_true"); sp.add_argument("--approve"); sp.add_argument("--fetch-to", type=Path)
    sp.add_argument("--full-list", action="store_true")
    sp.add_argument("--create-branch", action="store_true")
    sp.set_defaults(fn=lambda a: github_setup(root, a.repository, a.branch, a.enable, a.approve, a.fetch_to,
                                            a.full_list, a.create_branch))
    sp = actions.add_parser("github-projects", help="list private hosted project branches, not their files")
    sp.add_argument("repository"); sp.set_defaults(fn=lambda a: github_projects(a.repository))
    sp = actions.add_parser("sync-config"); sp.add_argument("--remote", required=True)
    sp.add_argument("--branch", required=True); sp.add_argument("--enable", action="store_true"); sp.add_argument("--approve")
    def configure(a):
        parsed = urllib.parse.urlsplit(a.remote)
        if parsed.password or parsed.query:
            raise ValueError("Do not embed passwords or tokens in the remote; use the local credential manager.")
        if a.enable:
            expected = hashlib.sha256(json.dumps([a.remote, a.branch]).encode()).hexdigest()
            approval(a.approve, expected, "Enable this machine's Git sync, including initial download and regular updates. "
                     "Transfer size is UNKNOWN; use github-setup for hosted metadata previews. No package installers are run.")
        cfg = private_root(root)
        cfg.update(sync_remote=a.remote, sync_branch=a.branch, sync_enabled=a.enable)
        board_config.save_local(root, cfg)
        print("Sync settings saved on this PC only. GitHub is optional; local/network bare Git remotes also work.")
    sp.set_defaults(fn=configure)

"""Sync the board folder with a private git remote (PB-C06).

Every machine keeps its board folder (outside cloud-drive folders) and a separate hidden git clone
of the remote. `sync` merges the two without ever overwriting history:

  * log/<agent>.jsonl   append-only and hash-chained: the longer chain wins when one is a prefix of
                        the other; two chains that diverge are a conflict, reported and left alone
                        (fix it with `board.py rebase`).
  * status/<agent>.json the newer `updated` wins.
  * everything else     three-way against what the last sync saw (.sync_state.json): a change on one
                        side is taken by the other; a change on both is a conflict, the local file
                        stays and the remote one is saved beside it as <name>.remote.
  * never synced        START_HERE.md and views/ (each machine regenerates them), .sync_state.json,
                        caches, temporary files, half-built queue folders.

Pushes are fast-forward only and retried after a fetch; nothing is ever force-pushed or deleted
remotely. Settings: board.json (remote, branch) or BOARD_REMOTE / BOARD_BRANCH; the hidden clone
is BOARD_SYNC_DIR (default: the board's machine-local state directory / remote).
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
import board_config

DEFAULTS = {"remote": "", "branch": ""}
SKIP_NAMES = {"START_HERE.md", ".sync_state.json", ".gitignore"}
SKIP_DIRS = {"views", "__pycache__", ".git"}


def config(root: Path) -> dict:
    cfg = dict(DEFAULTS)
    p = root / "board.json"
    if p.exists():
        cfg.update(json.loads(p.read_text(encoding="utf-8")))
    private = board_config.load_local(root)
    cfg["remote"] = os.environ.get("BOARD_REMOTE", private.get("sync_remote", cfg["remote"]))
    cfg["branch"] = os.environ.get("BOARD_BRANCH", private.get("sync_branch", cfg["branch"]))
    return cfg


def enabled(root: Path | None = None) -> bool:
    return board_config.sync_enabled(root or Path(os.environ.get("TEAM_BOARD", Path(__file__).resolve().parent)))


#: On Windows a console program started from a background job opens a window; this keeps git invisible.
NO_WINDOW = {"creationflags": 0x08000000} if os.name == "nt" else {}


def _git(d: Path, *args, check=True):
    r = subprocess.run(["git", "-C", str(d), *args], capture_output=True, text=True, **NO_WINDOW)
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()[:300]}")
    return r


def _files(base: Path) -> dict:
    out = {}
    if not base.exists():
        return out
    for p in base.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(base)
        parts = rel.parts
        if parts[0] in SKIP_DIRS or any(x.startswith(".building-") or x == "__pycache__" for x in parts):
            continue
        if rel.name in SKIP_NAMES and len(parts) == 1:
            continue
        if rel.suffix in (".tmp", ".pyc") or rel.name.endswith(".remote"):
            continue
        out[rel.as_posix()] = p
    return out


#: Line endings are normalised only for these; a PDF or image is copied byte for byte.
TEXT_SUFFIXES = {".md", ".txt", ".json", ".jsonl", ".py", ".ps1", ".yaml", ".yml", ".csv", ".html", ".toml"}


def _norm_sha(path: Path | None):
    if path is None:
        return None
    data = path.read_bytes()
    if path.suffix.lower() in TEXT_SUFFIXES:
        data = data.replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def _chain(path: Path | None) -> list:
    if path is None:
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line).get("hash"))
    return out


def _updated(path: Path | None) -> str:
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("updated", "") if path else ""
    except Exception:
        return ""


def _copy(src: Path, dst: Path, lf: bool = False):
    dst.parent.mkdir(parents=True, exist_ok=True)
    data = src.read_bytes()
    if lf and dst.suffix.lower() in TEXT_SUFFIXES:
        data = data.replace(b"\r\n", b"\n")
    tmp = dst.with_name(dst.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dst)


def _ensure_clone(d: Path, cfg: dict):
    # One board/branch only: never seed a new project from another project's main.
    branch = cfg["branch"]
    if subprocess.run(["git", "check-ref-format", f"refs/heads/{branch}"], capture_output=True, **NO_WINDOW).returncode:
        raise RuntimeError("invalid board sync branch")
    probe = subprocess.run(["git", "ls-remote", "--heads", cfg["remote"], f"refs/heads/{branch}"],
                           capture_output=True, text=True, **NO_WINDOW)
    if probe.returncode:
        raise RuntimeError("cannot read the configured board remote; check access/network")
    remote_has = any(line.split()[-1] == f"refs/heads/{branch}" for line in probe.stdout.splitlines() if line.split())
    if not (d / ".git").exists():
        d.parent.mkdir(parents=True, exist_ok=True)
        if remote_has:
            r = subprocess.run(["git", "clone", "-q", "--single-branch", "--no-tags", "--branch", branch,
                                cfg["remote"], str(d)], capture_output=True, text=True, **NO_WINDOW)
            if r.returncode:
                raise RuntimeError(f"clone failed: {r.stderr.strip()[:300]}")
        else:
            d.mkdir(exist_ok=True)
            _git(d, "init", "-q")
            _git(d, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
            _git(d, "remote", "add", "origin", cfg["remote"])
        _git(d, "config", "user.name", "board-sync")
        _git(d, "config", "user.email", "board-sync@users.noreply.github.com")
    origin = _git(d, "remote", "get-url", "origin").stdout.strip()
    def remote_identity(value):
        if "://" not in value and not value.startswith("git@"):
            return os.path.normcase(str(Path(value).resolve()))
        return value
    if remote_identity(origin) != remote_identity(cfg["remote"]):
        raise RuntimeError("sync cache belongs to another remote; choose a fresh BOARD_SYNC_DIR before reconnecting")
    if remote_has:
        _git(d, "fetch", "-q", "--no-tags", "origin", f"refs/heads/{branch}:refs/remotes/origin/{branch}")
        _git(d, "checkout", "-q", "-B", branch, f"origin/{branch}")
    elif _git(d, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode == 0:
        raise RuntimeError("the remote branch disappeared; refusing to recreate it from stale cached history")
    return remote_has


def _check_root(root: Path, own_clone: bool) -> None:
    """Refuse to sync a COPY of the board into the shared clone (a test copy once pushed a fake agent).

    Each board has a separate clone. A custom BOARD_STATE_DIR must not be shared by different
    roots. Test copies must also select a scratch BOARD_REMOTE and BOARD_SYNC_DIR.
    """
    if own_clone:
        return
    marker = board_config.state_dir(root) / "root"
    here = str(root.resolve())
    if marker.exists():
        owner = marker.read_text(encoding="utf-8").strip()
        if owner != here:
            raise RuntimeError(f"refusing to sync {here}: the shared clone belongs to {owner}. A copy of the "
                               "board used for testing must set BOARD_SYNC_DIR (its own clone) and BOARD_REMOTE. "
                               f"If the board really moved, inspect and remove {marker} first.")
    else:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(here + "\n", encoding="utf-8")


def sync(root: Path, quiet: bool = False, dry: bool = False, prefer: str | None = None) -> dict:
    """Merge root <-> remote clone. Returns {'up': [...], 'down': [...], 'conflicts': [...]}"""
    cfg = config(root)
    if not cfg["remote"] or not cfg["branch"]:
        raise RuntimeError("sync requires your explicit remote and branch in board.json or BOARD_REMOTE/BOARD_BRANCH")
    clone = Path(os.environ.get("BOARD_SYNC_DIR", board_config.state_dir(root) / "remote"))
    _check_root(root, "BOARD_SYNC_DIR" in os.environ)
    state_path = root / ".sync_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    result = {"up": [], "down": [], "conflicts": [], "removed": []}
    for attempt in range(3):
        _ensure_clone(clone, cfg)
        local, remote = _files(root), _files(clone)
        result = {"up": [], "down": [], "conflicts": [], "removed": []}
        # tombstones (board.json): files that must not exist anywhere. A sync never deletes, so a file that
        # was removed by hand comes back from any machine that still has it; listing it here removes it
        # on every machine at its next sync and keeps it from being copied again.
        for rel in cfg.get("tombstones", []):
            if rel in local or rel in remote:
                result["removed"].append(rel)
                local.pop(rel, None)
                remote.pop(rel, None)
                if not dry:
                    for base in (root, clone):
                        (base / rel).unlink(missing_ok=True)
        for rel in sorted(set(local) | set(remote)):
            lp, rp = local.get(rel), remote.get(rel)
            if rel.startswith("log/") and rel.endswith(".jsonl"):
                a, b = _chain(lp), _chain(rp)
                if a == b:
                    continue
                if len(a) < len(b) and b[:len(a)] == a:
                    result["down"].append(rel)
                    if not dry:
                        _copy(rp, root / rel)
                elif len(b) < len(a) and a[:len(b)] == b:
                    result["up"].append(rel)
                    if not dry:
                        _copy(lp, clone / rel, lf=True)
                else:
                    result["conflicts"].append(f"{rel}: the two logs diverge (use `board.py rebase`)")
                continue
            if rel.startswith("status/") and rel.endswith(".json"):
                if lp and rp and json.loads(lp.read_text(encoding="utf-8")) == json.loads(rp.read_text(encoding="utf-8")):
                    continue
                if _updated(lp) > _updated(rp):
                    result["up"].append(rel)
                    if not dry:
                        _copy(lp, clone / rel, lf=True)
                elif _updated(rp) > _updated(lp):
                    result["down"].append(rel)
                    if not dry:
                        _copy(rp, root / rel)
                continue
            ls, rs, last = _norm_sha(lp), _norm_sha(rp), state.get(rel)
            if ls == rs:
                continue
            if rs is None:
                take = "up"
            elif ls is None:
                take = "down"
            elif ls == last:
                take = "down"
            elif rs == last:
                take = "up"
            elif prefer in ("local", "remote"):
                take = "up" if prefer == "local" else "down"
            else:
                result["conflicts"].append(f"{rel}: changed on both sides; local kept, remote saved as {rel}.remote")
                if not dry:
                    _copy(rp, root / (rel + ".remote"))
                continue
            result[take].append(rel)
            if dry:
                continue
            if take == "up":
                _copy(lp, clone / rel, lf=True)
            else:
                _copy(rp, root / rel)
        if dry:
            return result
        # save what both sides now agree on
        for rel in set(_files(root)) & set(_files(clone)):
            if not (rel.startswith("log/") or rel.startswith("status/")):
                state[rel] = _norm_sha(root / rel) if _norm_sha(root / rel) == _norm_sha(clone / rel) else state.get(rel)
        state_path.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        if not (result["up"] or result["removed"]):
            break
        _git(clone, "add", "-A")
        if not _git(clone, "status", "--porcelain").stdout.strip():
            break
        who = os.environ.get("TEAM_BOARD_MACHINE") or os.environ.get("COMPUTERNAME") or "board"
        _git(clone, "commit", "-q", "-m", f"board sync from {who}: {len(result['up'])} file(s)"
              + (f", {len(result['removed'])} removed" if result["removed"] else ""))
        r = _git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{cfg['branch']}", check=False)
        if r.returncode == 0:
            break
        if attempt == 2:
            raise RuntimeError(f"push failed: {(r.stderr or r.stdout).strip()[:300]}")
        # someone pushed first: drop our local commit and merge again on top of theirs
        _git(clone, "reset", "-q", "--hard", f"origin/{cfg['branch']}", check=False)
    if not quiet:
        print(f"sync: {len(result['up'])} up, {len(result['down'])} down" +
              (f", {len(result['conflicts'])} conflict(s)" if result["conflicts"] else ""))
        for c in result["conflicts"]:
            print("  conflict: " + c)
    return result


# ---- the run log: small by construction ----------------------------------------------------------------
LOG_MAX_BYTES = 200_000     # rotate to <name>.1 beyond this (one old file kept)
LOG_MAX_DAYS = 14           # the old file is deleted when older than this


def write_log(path, line: str) -> None:
    """Append one line. A line identical to the last one (an error repeating every minute) is not written
    again: the previous line gets a counter instead. The file rotates by size and the old one expires."""
    from datetime import datetime, timedelta
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    old = path.with_name(path.name + ".1")
    if old.exists() and datetime.now() - datetime.fromtimestamp(old.stat().st_mtime) > timedelta(days=LOG_MAX_DAYS):
        old.unlink()
    if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
        if old.exists():
            old.unlink()
        path.rename(old)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.exists() else []
    if lines:
        import re
        last = re.sub(r"^\S+ \S+ ", "", lines[-1])
        last = re.sub(r" \(x\d+, since .*\)$", "", last)
        if last == line:
            m = re.search(r" \(x(\d+), since (.*)\)$", lines[-1])
            n, since = (int(m.group(1)) + 1, m.group(2)) if m else (2, lines[-1].split(" ", 2)[0] + " " + lines[-1].split(" ", 2)[1])
            lines[-1] = f"{stamp} {line} (x{n}, since {since})"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"{stamp} {line}\n")

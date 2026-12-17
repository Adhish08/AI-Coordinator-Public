"""Project configuration and machine-local state shared by the board tools."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path


def load(root: Path) -> dict:
    path = root / "board.json"
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("board.json must contain a JSON object")
    return value


def default_state_dir(root: Path) -> Path:
    identity = os.path.normcase(str(root.resolve())).encode("utf-8")
    return Path.home() / ".team_board" / hashlib.sha256(identity).hexdigest()[:16]


def state_dir(root: Path) -> Path:
    """Keep sessions, transport credentials and caches separate for every board."""
    override = os.environ.get("BOARD_STATE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return default_state_dir(root)


def load_local(root: Path) -> dict:
    path = state_dir(root) / "local.json"
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("machine-local configuration must be an object")
    if value.get("_board_root") and value["_board_root"] != str(root.resolve()):
        raise ValueError("BOARD_STATE_DIR belongs to another board; clear/change that override on this PC.")
    return value


def save_local(root: Path, value: dict, *, use_override: bool = True) -> None:
    path = (state_dir(root) if use_override else default_state_dir(root)) / "local.json"
    if path.exists():
        previous = json.loads(path.read_text(encoding="utf-8"))
        if previous.get("_board_root") and previous["_board_root"] != str(root.resolve()):
            raise ValueError("Refusing to reuse another board's machine-local state.")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(dict(value, _board_root=str(root.resolve())), indent=2) + "\n", encoding="utf-8")
    if os.name != "nt":
        temporary.chmod(0o600)
    os.replace(temporary, path)


def sync_enabled(root: Path) -> bool:
    setting = os.environ.get("BOARD_SYNC")
    if setting is not None:
        return setting.lower() in ("1", "on", "yes", "true")
    private = load_local(root)
    if "sync_enabled" in private:
        return private["sync_enabled"] is True
    if (state_dir(root) / "sync").exists():
        return True
    cfg = load(root)
    if "sync" in cfg:
        return cfg["sync"] is True
    # Old installations used one opt-in flag for the account. Honour it only
    # for an existing board with an explicitly configured remote.
    return bool(cfg.get("remote")) and (Path.home() / ".team_board" / "sync").exists()

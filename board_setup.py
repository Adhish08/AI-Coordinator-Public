"""First-time owner identity, derived on this computer rather than embedded in the tool."""
from __future__ import annotations

import getpass
import json
import os
from pathlib import Path
import re
import sys


def hub_file() -> Path:
    return Path(os.environ.get("BOARD_HUB_DIR", Path.home() / ".team_board")).expanduser() / "projects.json"


def load_hub() -> dict:
    path = hub_file()
    value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(value, dict):
        raise ValueError("Local project selector must contain an object")
    return value


def save_hub(value: dict) -> None:
    path = hub_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    if os.name != "nt":
        temporary.chmod(0o600)
    os.replace(temporary, path)


def suggested_identity() -> tuple[str, str]:
    remembered = load_hub().get("owner", {})
    if remembered.get("name") and re.fullmatch(r"[a-z][a-z0-9_-]{1,20}", remembered.get("id", "")):
        return remembered["name"], remembered["id"]
    try:
        name = getpass.getuser().strip() or "Owner"
    except (OSError, KeyError):
        name = "Owner"
    identifier = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")[:21]
    if not re.fullmatch(r"[a-z][a-z0-9_-]{1,20}", identifier) or identifier == "all":
        identifier = "owner"
    return name, identifier


def owner_identity(identifier: str | None, name: str | None) -> tuple[str, str]:
    if identifier:
        return identifier, (name or identifier).strip()
    if not sys.stdin.isatty():
        raise SystemExit("First setup needs an owner: run in a terminal for the prefilled prompts, "
                         "or supply --owner <board-id> and optionally --owner-name <display-name>.")
    suggested_name, suggested_id = suggested_identity()
    display = (name or input(f"Your name [{suggested_name}]: ").strip() or suggested_name).strip()
    # The name and stable board id are separate: names may contain spaces.
    identifier = input(f"Your board user ID [{suggested_id}]: ").strip() or suggested_id
    return identifier, display


def register_project(identifier: str, root: Path, owner: str | None = None, name: str | None = None) -> None:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{1,30}", identifier):
        raise ValueError("Project selector ids must be 2-31 lowercase letters/digits/-/_")
    hub = load_hub()
    projects = hub.setdefault("projects", {})
    if identifier in projects and projects[identifier] != str(root.resolve()):
        raise ValueError("That project id already names another local board; choose a different id.")
    projects[identifier] = str(root.resolve())
    if owner and name:
        hub["owner"] = dict(id=owner, name=name)
    save_hub(hub)

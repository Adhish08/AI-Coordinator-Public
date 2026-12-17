#!/usr/bin/env python3
"""A shared, append-only coordination board for projects, people and AI agents.

Every file has ONE writer, so OneDrive never has to merge two machines' edits:

    log/<who>.jsonl      append-only records by <who> (messages, handovers, task events, status)
    status/<who>.json    <who>'s register: active or not, machine, task, usage, next active, locks
    views/<who>.md       what <who> last generated with `view --write` (read-only for others)
    owner_notes.md       the owner's free-form notes (only the owner edits it)
    summaries/           the morning summaries (only the scheduled summary run writes there)
    queue/<id>/          a changeset waiting for a commit (written once, by its author)
    CONTEXT.md           the project brief: rules, roles, paths, deadlines (changed only on the owner's say)
    START_HERE.md        GENERATED after every board command: what a new chat reads first
                         (CONTEXT.md + the current plan + the live board). Never edit it by hand.

Problems with the way we work (a board bug, a fault, a mistake, a missing feature that gets in the
way of talking, splitting or finishing work) are records too (`problem`, ids PB-C01, PB-A01, ...):
anyone raises one, only the owner approves or declines the fix, a fix is recorded only after his
approval, and someone other than the fixer closes it. An urgent one goes to the owner's phone at once.

The current plan is a record too (`plan`): the newest one wins, so a new chat always finds the
latest plan and what is left, and the old plans stay in the logs.

Each record carries an id (C-0001 a worker, A-0001 the reviewer, H-0001 the owner), a time with its UTC
offset, and the hash of the record before it. `verify` recomputes the chain, so an edited or
deleted record is detected (OneDrive's version history can then restore it). The tool refuses to
append to a log whose chain is broken.

Standard library only; Python 3.10+. Run `python board.py -h` or `python board.py <command> -h`.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import board_config

ROOT = Path(os.environ.get("TEAM_BOARD", Path(__file__).resolve().parent)).expanduser().resolve()
CONFIG = board_config.load(ROOT)
STATE_DIR = board_config.state_dir(ROOT)
# The roster (agents.json) says who is on the team and what each can do. Without the file, the four
# agents below are used. `agent add / update / retire` edits the file; the logs of retired agents stay.
DEFAULT_ROSTER = {
    "owner": dict(letter="O", role="owner", can_review=True, can_push=True, session=False,
                  abilities=["decide", "review"], access=["everything"]),
    "worker": dict(letter="W", role="worker", can_review=False, can_push=False, session=True,
                   abilities=["code", "docs"], access=["board"]),
    "reviewer": dict(letter="R", role="worker", can_review=True, can_push=False, session=True,
                     abilities=["code", "review"], access=["board"]),
    "helper": dict(letter="B", role="bot", can_review=False, can_push=False, session=False,
                   abilities=["summary", "reminders"], access=["board"]),
}
ROLES = ("worker", "bot", "owner")


def load_roster() -> dict:
    path = ROOT / "agents.json"
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        return data["agents"] if "agents" in data else data
    return json.loads(json.dumps(DEFAULT_ROSTER))


def save_roster(roster: dict) -> None:
    path = ROOT / "agents.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"agents": roster}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


ROSTER = load_roster()
for agent_id, info in ROSTER.items():
    if agent_id == "all" or not re.fullmatch(r"[a-z][a-z0-9_-]{1,20}", agent_id):
        raise SystemExit(f"agents.json: invalid agent id {agent_id!r}")
    if not re.fullmatch(r"[A-Z]", str(info.get("letter", ""))):
        raise SystemExit(f"agents.json: {agent_id} needs one uppercase id letter")
owners = [name for name, info in ROSTER.items() if info.get("role") == "owner" and not info.get("retired")]
if len(owners) != 1:
    raise SystemExit("agents.json must have exactly one active owner")
OWNER = owners[0]
if CONFIG.get("owner", OWNER) != OWNER:
    raise SystemExit("board.json owner must match the owner role in agents.json")
BOT = CONFIG.get("bot_agent") or next((name for name, info in ROSTER.items() if info.get("role") == "bot"), "")
if BOT and (BOT not in ROSTER or ROSTER[BOT].get("role") != "bot"):
    raise SystemExit("bot_agent must name a bot in agents.json")
PROJECT = str(CONFIG.get("project") or "Team board")
OWNER_NOTES = str(CONFIG.get("owner_notes") or
                  (f"{OWNER}_notes.md" if (ROOT / f"{OWNER}_notes.md").exists() else "owner_notes.md"))
if Path(OWNER_NOTES).is_absolute() or ".." in Path(OWNER_NOTES).parts:
    raise SystemExit("owner_notes must be a path inside the board")
WHO = {k: v["letter"] for k, v in ROSTER.items()}
if len(set(WHO.values())) != len(WHO):
    raise SystemExit("agents.json: two agents share an id letter")
#: The bots (board_bot.py) may only read, post messages and keep their own register.
LOCAL_ALLOWED = {"start", "beat", "stop", "post", "ack", "view", "verify", "problem"}
STATES = ("active", "idle", "limited", "offline")
USAGE = ("fresh", "plenty", "half", "low", "exhausted", "unknown")
WAITING_STATES = tuple(dict.fromkeys(("waiting-on-owner", f"waiting-on-{OWNER}")))
TASK_STATES = ("todo", "doing", "review", *WAITING_STATES, "blocked", "done", "dropped")
MESSAGE_KINDS = ("msg", "request", "answer", "decision", "fyi", "handover")
PROBLEM_OPS = ("new", "update", "approve", "decline", "override", "fixed", "close")
IMPACTS = ("communication", "task-split", "task-completion", "other")
def is_bot(who) -> bool:
    return ROSTER.get(who, {}).get("role") == "bot"


def active_agents() -> list:
    return [w for w in WHO if not ROSTER[w].get("retired")]


def can(who, what) -> bool:
    """what: 'review' or 'push'. The owner can do both."""
    info = ROSTER.get(who, {})
    return bool(info.get(f"can_{what}")) and not info.get("retired")


STALE_MINUTES = 90
SESSION_MINUTES = 30        # another session of the same agent counts as live this long after its heartbeat
SESSION_AGENTS = tuple(k for k, v in ROSTER.items() if v.get("session"))


# ---- storage -------------------------------------------------------------------------------------
_TZ_CACHE: dict = {}


def tzinfo():
    """The project's time zone, for every label the board writes (PB-A03).

    ``timezone`` in board.json (e.g. "UTC") wins, then $TZ, then this machine's own zone (None).
    Windows ignores $TZ for Python's local time, which is why a PC could label records with the wrong zone; a
    zone name is therefore resolved with zoneinfo (Windows needs ``pip install tzdata``). If it cannot be loaded, the
    machine's zone is used and the note below is printed. Stored timestamps always carry their offset, so this
    changes the labels, never the meaning of a record.
    """
    if "tz" in _TZ_CACHE:
        return _TZ_CACHE["tz"]
    name = ""
    try:
        name = str(json.loads((ROOT / "board.json").read_text(encoding="utf-8")).get("timezone") or "")
    except (OSError, ValueError):
        pass
    name = name or os.environ.get("TZ", "")
    tz = None
    if name == "UTC":
        tz = timezone.utc
    elif name:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(name)
        except Exception as exc:
            print(f"note: time zone {name!r} cannot be loaded here ({type(exc).__name__}); using this machine's zone. "
                  f"On Windows run: pip install tzdata", file=sys.stderr)
    _TZ_CACHE["tz"] = tz
    return tz


def now_dt() -> datetime:
    tz = tzinfo()
    return datetime.now(tz) if tz else datetime.now().astimezone()


def now() -> str:
    return now_dt().isoformat(timespec="milliseconds")


def local(text: str) -> str:
    """A record's time in the project's zone (tzinfo), to the minute."""
    return when(text).astimezone(tzinfo()).strftime("%Y-%m-%d %H:%M")


def when(text: str) -> datetime:
    t = datetime.fromisoformat(text)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _digest(prev: str, record: dict) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256((prev + canon).encode("utf-8")).hexdigest()


def read_log(who: str) -> list:
    path = ROOT / "log" / f"{who}.jsonl"
    if not path.exists():
        return []
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise SystemExit(f"log/{who}.jsonl line {n} is not JSON ({exc}); restore it from "
                                 "OneDrive version history")
    return out


def chain_problems(who: str) -> list:
    problems, prev, last = [], "", 0
    for rec in read_log(who):
        if rec.get("prev") != prev:
            problems.append(f"{rec.get('id')}: previous-hash link broken (a record before it was "
                            "edited, removed or reordered)")
        if rec.get("hash") != _digest(prev, rec):
            problems.append(f"{rec.get('id')}: contents changed after it was written")
        try:
            num = int(str(rec.get("id", "")).split("-")[1])
        except (IndexError, ValueError):
            num = -1
        if num != last + 1:
            problems.append(f"{rec.get('id')}: id out of sequence (expected {WHO[who]}-{last + 1:04d})")
        last, prev = max(num, last), rec.get("hash", "")
    return problems


def append(who: str, kind: str, **fields) -> dict:
    problems = chain_problems(who)
    if problems:
        raise SystemExit("refusing to append, the log is damaged:\n  " + "\n  ".join(problems))
    log = read_log(who)
    prev = log[-1]["hash"] if log else ""
    rec = {"id": f"{WHO[who]}-{len(log) + 1:04d}", "who": who, "t": now(), "kind": kind,
           "machine": machine(who)}
    rec.update({k: v for k, v in fields.items() if v not in (None, "", [], {})})
    rec["prev"] = prev
    rec["hash"] = _digest(prev, rec)
    path = ROOT / "log" / f"{who}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def machine(who: str) -> str:
    override = os.environ.get("TEAM_BOARD_MACHINE")
    return override or os.environ.get("COMPUTERNAME") or socket.gethostname()


def read_status(who: str) -> dict:
    path = ROOT / "status" / f"{who}.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"who": who, "state": "offline", "read": {}}


def write_status(who: str, status: dict) -> None:
    path = ROOT / "status" / f"{who}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    status["who"], status["updated"] = who, now()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(status, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def all_records() -> list:
    recs = [r for w in WHO for r in read_log(w)]
    # an "add" opens a task or changeset, so it goes first among records stamped in the same instant
    return sorted(recs, key=lambda r: (when(r["t"]), r.get("op") not in ("add", "new"), r["id"]))


# ---- derived views -------------------------------------------------------------------------------
def tasks() -> dict:
    board = {}
    for r in all_records():
        if r["kind"] != "task":
            continue
        t = board.setdefault(r["task"], {"task": r["task"], "history": []})
        for key in ("title", "owner", "status", "blocked_on", "brief", "due", "after", "critical", "next",
                    "needs", "author", "role"):
            if key in r:
                t[key] = r[key]
        t["history"].append(f"{local(r['t'])} {r['who']}: {r.get('op', '')} {r.get('note', '')}".strip())
        t["last"] = r["t"]
    return board


def problem_board() -> dict:
    out = {}
    for r in all_records():
        if r["kind"] != "problem":
            continue
        p = out.setdefault(r["problem"], {"problem": r["problem"], "raised_by": r["who"], "raised": r["t"],
                                          "history": []})
        for key in ("title", "what", "impact", "fix", "urgent", "state", "bug", "for", "why_yes", "why_no"):
            if key in r:
                p[key] = r[key]
        if r.get("op") in ("approve", "decline", "fixed", "close"):
            p[r["op"] + "_by"] = r["who"]
        elif r.get("op") == "override":
            p[("approve" if r.get("state") == "approved" else "decline") + "_by"] = r["who"]
        p["history"].append(f"{local(r['t'])} {r['who']}: {r.get('op', '')} {r.get('note', '')}".strip())
        p["last"] = r["t"]
    return out


# ---- roster, ranking, suggestions --------------------------------------------------------------------
USAGE_RANK = {"fresh": 0, "plenty": 1, "half": 2, "unknown": 2.5, "low": 3, "exhausted": 4}


def agent_now(w: str) -> dict:
    s = dict(read_status(w))
    relay = _relayed_status(w, s)
    if relay:
        s.update({k: relay.get(k, "") for k in ("state", "limit_resets", "next_active")})
        if s.get("state") == "limited":
            s["usage"] = "exhausted"
    return s


def rank_agents(needs=(), exclude=(), want=None, board=None) -> list:
    """Who could take work needing these abilities, best first.

    Only agents that have every needed ability or access tag (and can review / push when ``want`` says so) count;
    bots and the owner are left out (the owner is the fallback). Best = not limited, then most usage
    left, then fewest open tasks. This ranks; the owner of the work still decides."""
    board = board if board is not None else tasks()
    out = []
    for w, info in ROSTER.items():
        if w in exclude or info.get("retired") or info.get("role") in ("bot", "owner"):
            continue
        if any(n not in info.get("abilities", []) and n not in info.get("access", []) for n in needs):
            continue
        if want and not can(w, want):
            continue
        st = agent_now(w)
        usage = st.get("usage") or "unknown"
        limited = st.get("state") == "limited" or usage == "exhausted"
        load = sum(1 for t in board.values() if t.get("owner") == w and t.get("status") in OPEN)
        out.append(dict(who=w, limited=limited, usage=usage, load=load, state=st.get("state", "offline"),
                        back=st.get("limit_resets") or st.get("next_active") or ""))
    out.sort(key=lambda c: (c["limited"], USAGE_RANK.get(c["usage"], 2.5), c["load"], c["who"]))
    return out


def roster_lines() -> list:
    lines = ["| agent | role | can do | can reach | review | push | runs on | state | usage |", "|---|---|---|---|---|---|---|---|---|"]
    for w, info in ROSTER.items():
        st = agent_now(w)
        state = "retired" if info.get("retired") else st.get("state", "offline")
        lines.append(f"| {w} | {info.get('role', '')} | {', '.join(info.get('abilities', []))} | "
                     f"{', '.join(info.get('access', []))} | "
                     f"{'yes' if info.get('can_review') else 'no'} | {'yes' if info.get('can_push') else 'no'} | "
                     f"{info.get('runs_on', '')} | {state} | {st.get('usage', '') or ''} |")
    return lines


def _abilities(text) -> list:
    return [x.strip().lower() for x in (text or "").replace(";", ",").split(",") if x.strip()]


def _suggest(a, board):
    t = board.get(a.id)
    if not t:
        raise SystemExit(f"no task {a.id}")
    needs = list(t.get("needs") or [])
    role = t.get("role") or "work"
    want = {"review": "review", "push": "push"}.get(role)
    if role == "review" and "review" not in needs:
        needs.append("review")
    exclude = {x for x in (t.get("author"),) if x}
    ranked = rank_agents(needs, exclude, want, board)
    print(f"{a.id} {t.get('title', '')}: needs {', '.join(needs) or 'nothing special'}"
          f"{' (' + role + ')' if role != 'work' else ''}; not {', '.join(sorted(exclude)) or 'anyone excluded'}")
    if not ranked:
        print("nobody on the roster qualifies: ask the owner, or `agent update` to add the ability")
        return
    for i, c in enumerate(ranked, 1):
        flag = f"LIMITED, back {c['back']}" if c["limited"] else f"usage {c['usage']}"
        print(f"  {i}. {c['who']}: {flag}; {c['load']} open task(s); {c['state']}")
    top = ranked[0]
    if top["limited"]:
        print("everyone who qualifies is at a limit: the first to be back is the best wait; "
              "or the owner takes it")
    if a.assign:
        if top["limited"]:
            raise SystemExit("not assigning: the best candidate is at a limit (assign by hand if you must)")
        append(a.who, "task", task=a.id, op="update", owner=top["who"],
               note=f"assigned to {top['who']} by task suggest (ability and usage)")
        _register(a.who)
        print(f"assigned {a.id} to {top['who']}")


def _rename_agent(a, roster):
    """Rename an agent and keep its log: the file moves, the id letter and numbering continue.

    Records already written keep their old ``who`` (the hash chain covers it); new ones carry the new
    name. The old name stays in the roster entry as ``former_ids`` so it can still be found.
    """
    new = a.new_name
    if not new or new == "all" or not re.fullmatch(r"[a-z][a-z0-9_-]{1,20}", new) or new in roster:
        raise SystemExit("--to <new id>: a new lower-case id (2-21 letters, digits, - or _) not already used")
    old = a.id
    if roster[old].get("role") == "owner":
        raise SystemExit("the owner cannot be renamed")
    # These integration settings refer to roster ids rather than provider names.
    config = board_config.load(ROOT)
    changed = False
    for key in ("bot_agent", "wake_agent"):
        if config.get(key) == old:
            config[key] = new
            changed = True
    if changed:
        path = ROOT / "board.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
        CONFIG.update(config)
    info = roster.pop(old)
    info["former_ids"] = [old] + [x for x in info.get("former_ids", []) if x != old]
    roster[new] = info
    save_roster(roster)
    ROSTER.pop(old, None); ROSTER[new] = info
    WHO[new] = WHO.pop(old, info.get("letter", new[0].upper()))
    for sub, ext in (("log", ".jsonl"), ("status", ".json")):
        src, dst = ROOT / sub / f"{old}{ext}", ROOT / sub / f"{new}{ext}"
        if src.exists() and not dst.exists():
            os.replace(src, dst)
    session_before, session_after = _session_file(old), _session_file(new)
    if session_before.exists() and not session_after.exists():
        os.replace(session_before, session_after)
    append(new, "agent", op="rename", agent=new, former=old, reason=a.owner_said or "run as the configured owner")
    _register(new)
    print(f"renamed {old} -> {new}: log, status and id letter {WHO[new]} carried over; the old name is "
          f"kept as former_ids. Tell the other clones to run `python board.py sync` (a sync never deletes, "
          f"so delete log/{old}.jsonl and status/{old}.json from the remote by hand if they linger).")


def cmd_agent(a):
    if a.op == "list":
        print("\n".join(roster_lines()))
        return
    if not a.who:
        raise SystemExit("--as <you> is required")
    if a.who != OWNER and not a.owner_said:
        raise SystemExit("the owner decides who joins, changes or leaves: pass --owner-said \"what the owner said, "
                         "and where\" (or run it as the configured owner)")
    if not a.id:
        raise SystemExit("name the agent")
    roster = ROSTER
    yn = {"yes": True, "no": False}
    if a.op == "add":
        if a.id == "all" or a.id in roster or not re.fullmatch(r"[a-z][a-z0-9_-]{1,20}", a.id):
            raise SystemExit(f"{a.id!r}: pick a new lower-case id (2-21 letters, digits, - or _)")
        letter = (a.letter or a.id[0]).upper()
        if not re.fullmatch(r"[A-Z]", letter) or letter in WHO.values():
            raise SystemExit(f"letter {letter!r} is taken or invalid; choose another with --letter")
        role = a.role or "worker"
        if role not in ("worker", "bot"):
            raise SystemExit("role must be worker or bot (only the owner is the owner)")
        info = dict(letter=letter, role=role, abilities=_abilities(a.abilities), access=_abilities(a.access),
                    can_review=yn.get(a.can_review, False), can_push=yn.get(a.can_push, False),
                    session=yn.get(a.session, role == "worker"), runs_on=a.runs_on or "", limit=a.limit or "")
        roster[a.id] = info
        save_roster(roster)
        append(a.who, "agent", op="add", agent=a.id, letter=letter, role=role, abilities=info["abilities"], access=info["access"],
               can_review=info["can_review"], can_push=info["can_push"], reason=a.owner_said)
        # the trial: one small task, and a review of it by the most free able reviewer
        trial = f"T-{letter}01"
        append(a.who, "task", task=trial, op="new", owner=a.id, status="todo",
               title=f"Trial for {a.id}: read START_HERE, `start`, post a hello, do one small task, hand over")
        rev = rank_agents(["review"], {a.id}, "review")
        append(a.who, "task", task=f"T-{letter}02", op="new", status="todo", owner=(rev[0]["who"] if rev else OWNER),
               title=f"Review {a.id}'s trial task", needs=["review"], author=a.id, role="review", after=trial)
        _register(a.who)
        print(f"added {a.id} ({letter}). Join SOP:\n"
              f"  1. {a.id} reads START_HERE.md and runs `python board.py start --as {a.id}`;\n"
              f"  2. it does its trial task {trial} (hello post + one small task + handover);\n"
              f"  3. {(rev[0]['who'] if rev else OWNER)} reviews it (T-{letter}02); real work is assigned after that;\n"
              f"  4. work is assigned with `task suggest <id> [--assign]` by ability and usage.\n"
              f"Its new-chat prompt is the cell headed {a.id} in NEW_CHAT_PROMPT.md "
              f"(or `python board.py prompt {a.id}`).")
        if not info["abilities"]:
            print("note: no abilities yet; `agent update " + a.id + " --abilities code,review,...`")
        return
    if a.id not in roster:
        raise SystemExit(f"no agent {a.id}")
    if a.op == "update":
        info = roster[a.id]
        if a.abilities is not None:
            info["abilities"] = _abilities(a.abilities)
        if a.access is not None:
            info["access"] = _abilities(a.access)
        for key, val in (("can_review", a.can_review), ("can_push", a.can_push), ("session", a.session)):
            if val:
                info[key] = yn[val]
        for key, val in (("runs_on", a.runs_on), ("limit", a.limit)):
            if val is not None:
                info[key] = val
        save_roster(roster)
        append(a.who, "agent", op="update", agent=a.id, abilities=info["abilities"], access=info.get("access"), can_review=info.get("can_review"),
               can_push=info.get("can_push"), reason=a.owner_said)
        _register(a.who)
        print("\n".join(roster_lines()))
        return
    if a.op == "rename":
        _rename_agent(a, roster)
        return
    # retire
    if a.id == OWNER or roster[a.id].get("role") == "owner":
        raise SystemExit("the owner cannot be retired")
    if roster[a.id].get("retired"):
        raise SystemExit(f"{a.id} is already retired")
    board, moved = tasks(), []
    roster[a.id]["retired"] = True
    save_roster(roster)
    for tid, t in board.items():
        if t.get("owner") != a.id or t.get("status") not in OPEN:
            continue
        ranked = rank_agents(t.get("needs") or [], {a.id, t.get("author")}, {"review": "review", "push": "push"}.get(t.get("role")), board)
        new = a.handover_to or (next((c["who"] for c in ranked if not c["limited"]), None)
                                or (ranked[0]["who"] if ranked else OWNER))
        append(a.who, "task", task=tid, op="update", owner=new, note=f"reassigned: {a.id} left the team")
        moved.append(f"{tid}->{new}")
    q_open = [q for q, st in queue_state().items() if st.get("reviewer") == a.id and not st.get("approved_by")
              and not st.get("rejected_by")]
    for qid in q_open:
        author = queue_state()[qid].get("author")
        ranked = rank_agents(["review"], {a.id, author}, "review", board)
        new = ranked[0]["who"] if ranked else OWNER
        tid = f"T-{WHO[a.who]}{len([k for k in tasks() if k.startswith('T-' + WHO[a.who])]) + 1:02d}"
        append(a.who, "task", task=tid, op="new", owner=new, status="todo", needs=["review"], author=author,
               role="review", title=f"Review {qid} (its reviewer {a.id} left)")
        moved.append(f"{qid} review->{new}")
    _register(a.id, state="offline", locks=[], note="retired")
    asked = [r["id"] for r in open_requests() if a.id in r.get("to", [])]
    append(a.id, "handover", to=["all"], done=f"{a.id} left the team (retired by {a.who}; {a.owner_said or 'as the configured owner'})",
           next="; ".join(moved) or "no open tasks", need=None, written_by=a.who,
           text=("open requests to it, answer or re-ask: " + ", ".join(asked)) if asked else None)
    append(a.who, "agent", op="retire", agent=a.id, reason=a.owner_said, moved=moved)
    _register(a.who)
    print(f"retired {a.id}. Reassigned: {', '.join(moved) or 'nothing'}. Its locks are released."
          + (f" Requests addressed to it (re-ask): {', '.join(asked)}." if asked else ""))
    print("Leave SOP: the retiring agent writes its own handover if it still can "
          "(`handover --as " + a.id + "` is still allowed); otherwise the one above stands.")


# ---- the task chain: every task can name the task that follows it (any owner) ------------------------
OPEN = ("todo", "doing", "review", *WAITING_STATES, "blocked")


def _succ(board: dict, tid: str):
    n = board.get(tid, {}).get("next")
    return n if n and n != "none" and n in board else None


def chains(board: dict | None = None) -> list:
    """Each chain as a list of task ids, head first. A head is a task nobody points to; tasks that are
    in no chain are left out. Done and dropped tasks stay in a chain so it shows where it stands."""
    board = board or tasks()
    pointed = {_succ(board, t) for t in board} - {None}
    out = []
    for head in sorted(t for t in board if t not in pointed and _succ(board, t)):
        seq, seen, cur = [], set(), head
        while cur and cur not in seen:
            seq.append(cur); seen.add(cur); cur = _succ(board, cur)
        out.append(seq)
    return out


def _mark(t: dict) -> str:
    st = t.get("status", "")
    return {"done": "✓", "dropped": "✗", "doing": "▶", "review": "▶"}.get(st, "·")


def where_everyone_is(board: dict | None = None) -> list:
    """Per person: the task in hand, and the next tasks of theirs in chain order (with what each waits on)."""
    board = board or tasks()
    order = [t for c in chains(board) for t in c]
    order += sorted(t for t in board if t not in order)
    pred = {_succ(board, t): t for t in board if _succ(board, t)}
    lines = []
    for who in [w for w in active_agents() if not is_bot(w)]:
        mine = [t for t in order if board[t].get("owner") == who and board[t].get("status") in OPEN]
        now_ = [t for t in mine if board[t].get("status") in ("doing", "review")]
        rest = [t for t in mine if t not in now_]
        def desc(t):
            w = pred.get(t)
            wait = (f", after {w} ({board[w].get('owner')})" if w and board[w].get("status") not in ("done", "dropped")
                    else "")
            extra = board[t].get("after") or board[t].get("blocked_on")
            return f"{t} {board[t].get('title', '')}{wait}{f'; {extra}' if extra and not wait else ''}"
        lines.append(f"- **{who}** now: " + ("; ".join(desc(t) for t in now_) or "nothing in hand"))
        lines += [f"  - next: {desc(t)}" for t in rest[:3]]
    return lines


def _num(rec_id: str) -> int:
    return int(rec_id.split("-")[1])


def unread(who: str) -> list:
    cursor = read_status(who).get("read", {})
    out = []
    for other in WHO:
        if other == who:
            continue
        seen = cursor.get(other, "")
        for r in read_log(other):
            to = r.get("to", [])
            if r["kind"] in MESSAGE_KINDS and (who in to or "all" in to):
                if not seen or _num(r["id"]) > _num(seen):
                    out.append(r)
    return sorted(out, key=lambda r: when(r["t"]))


def open_requests() -> list:
    """Requests with no answer yet. An answer that starts with "discuss" (the owner wants to talk it through)
    leaves the request open: the agent raises it in the chat and does not act on it. A plain message that
    mentions the request (kind msg, e.g. from a discussion topic) is part of the talk, not the answer."""
    answered = {r.get("re") for r in all_records()
                if r.get("re") and r["kind"] != "msg" and not str(r.get("text", "")).lower().startswith("discuss")}
    return [r for r in all_records() if r["kind"] == "request" and r["id"] not in answered]


def _relayed_status(who: str, s: dict):
    """The newest status someone else recorded about ``who`` (from the owner, say), if it is newer
    than ``who``'s own register."""
    relayed = [r for r in all_records() if r["kind"] == "status" and r.get("about") == who]
    if not relayed:
        return None
    r = relayed[-1]
    own = s.get("heartbeat") or s.get("updated")
    return r if not own or when(r["t"]) > when(own) else None


def presence(who: str) -> str:
    s = dict(read_status(who))
    relay = _relayed_status(who, s)
    if relay:
        for key in ("state", "limit_resets", "next_active", "note"):
            s[key] = relay.get(key, "")
        s["heartbeat"] = None
        if s["state"] == "limited":
            s["usage"] = "exhausted"
        s["note"] = (s.get("note") or "") + f" [recorded by {relay['who']} at {local(relay['t'])}" + \
            (f", from {relay['relayed_from']}]" if relay.get("relayed_from") else "]")
    state = s.get("state", "offline")
    line = f"**{who}**: {state}"
    beat = s.get("heartbeat")
    if state == "active" and beat:
        age = datetime.now(timezone.utc) - when(beat)
        if age > timedelta(minutes=STALE_MINUTES):
            line += f" (no heartbeat for {int(age.total_seconds() // 60)} min: probably cut off)"
    for key, label in (("machine", "on"), ("task", "task"), ("usage", "usage"),
                       ("usage_detail", "usage detail"), ("limit_resets", "limit resets"),
                       ("next_active", "next active"), ("note", "note")):
        if s.get(key):
            line += f"; {label} {s[key]}"
    if s.get("locks"):
        line += f"; holds {', '.join(s['locks'])}"
    return line


def latest_handover(to: str):
    hs = [r for r in all_records() if r["kind"] == "handover" and to in r.get("to", [])]
    return hs[-1] if hs else None


def fmt(r: dict) -> str:
    head = f"- {r['id']} {local(r['t'])} {r['who']} → {', '.join(r.get('to', []))} [{r['kind']}]"
    if r.get("task"):
        head += f" {r['task']}"
    if r.get("re"):
        head += f" (re {r['re']})"
    if r.get("relayed_from"):
        head += f" (relayed from {r['relayed_from']})"
    body = r.get("text", "")
    if r["kind"] == "plan":
        body = "new plan: " + next((l.strip("# ").strip() for l in body.splitlines() if l.strip()), "")
    if r["kind"] == "handover":
        body = "; ".join(f"{k}: {r[k]}" for k in ("done", "next", "files", "need", "text") if r.get(k))
    return head + (f": {body}" if body else "")


def render(who: str | None) -> str:
    lines = [f"# {PROJECT} ({local(now())}, {now_dt().tzname()})", "", "## Who is where"]
    lines += [f"- {presence(w)}" for w in active_agents()]
    lines += ["", "## Team roster (who can do what; `agent list`, `task suggest <id>`)"] + roster_lines()
    holders = {}
    for w in WHO:
        for lock in read_status(w).get("locks", []):
            holders.setdefault(lock, []).append(w)
    lines += [f"- WARNING: {lock} is held by {' and '.join(ws)}" for lock, ws in holders.items() if len(ws) > 1]
    board_ = tasks()
    lines += ["", "## Where everyone is and what is next (from the task chains)"] + where_everyone_is(board_)
    ch = chains(board_)
    if ch:
        lines += ["", "## Task chains (✓ done, ▶ in hand, · to do; `task new --insert-after <id>` adds a step)"]
        for c in ch:
            lines.append("- " + " → ".join(f"{_mark(board_[t])} {t} ({board_[t].get('owner', '?')})" for t in c))
    notes = ROOT / OWNER_NOTES
    if notes.exists():
        changed = datetime.fromtimestamp(notes.stat().st_mtime).astimezone(tzinfo())
        lines += ["", f"## Owner notes ({OWNER_NOTES}, changed {changed.isoformat(timespec='minutes')})"]
        text = notes.read_text(encoding="utf-8")
        marker = "===== NOTES START HERE ====="
        if marker in text:                      # skip the header and the template
            text = text.rsplit(marker, 1)[1]
        body = [l for l in text.splitlines() if l.strip()][:30]
        lines += body
    if who:
        lines += ["", f"## Unread for {who}"]
        lines += [fmt(r) for r in unread(who)] or ["- nothing"]
        h = latest_handover(who)
        lines += ["", f"## Latest handover to {who}", fmt(h) if h else "- none"]
    req = open_requests()
    lines += ["", "## Open requests (no answer yet)"] + ([fmt(r) for r in req] or ["- none"])
    closed = {x.get("re") for x in all_records()}
    need = [r for r in all_records() if r["id"] not in closed and r["who"] != OWNER and
            (r.get("need") or (OWNER in r.get("to", []) and r["kind"] == "request"))]
    board = tasks()
    need_lines = [fmt(r) + (f" | NEED: {r['need']}" if r.get("need") else "") for r in need]
    need_lines += [f"- {t['task']} {t.get('title', '')}: waiting on the owner" for t in board.values()
                   if t.get("status") in WAITING_STATES]
    lines += ["", f"## Needs from {OWNER} (answer with `post --as {OWNER} --kind answer --re <id>`)"]
    lines += need_lines or ["- none"]
    lines += ["", "## Tasks (! = critical path)", "| id | title | owner | status | blocked on / after | brief |",
              "|---|---|---|---|---|---|"]
    order = {s: i for i, s in enumerate(("doing", "review", *WAITING_STATES, "todo", "blocked",
                                          "done", "dropped"))}
    for t in sorted(board.values(), key=lambda t: (order.get(t.get("status"), 9), t["task"])):
        if t.get("status") in ("done", "dropped") and when(t["last"]) < datetime.now(timezone.utc) - timedelta(days=3):
            continue
        lines.append(f"| {t['task']}{'!' if t.get('critical') else ''} | {t.get('title', '')} | {t.get('owner', '')} | {t.get('status', '')} | "
                     f"{t.get('blocked_on', '') or t.get('after', '')} | {t.get('brief', '')} |")
    probs = [p for p in problem_board().values() if p.get("state") != "closed" or
             when(p["last"]) > datetime.now(timezone.utc) - timedelta(days=3)]
    if probs:
        lines += ["", "## Problems (fixed only after the owner approves; someone else closes)",
                  "| id | urgent | state | impact | title | proposed fix | raised by | for |", "|---|---|---|---|---|---|---|---|"]
        order = {s: i for i, s in enumerate(("open", "approved", "fixed", "declined", "closed"))}
        for p in sorted(probs, key=lambda p: (order.get(p.get("state"), 9), not p.get("urgent"), p["problem"])):
            lines.append(f"| {p['problem']} | {'yes' if p.get('urgent') else ''} | {p.get('state', '')} | "
                         f"{p.get('impact', '')} | {'BUG: ' if p.get('bug') else ''}{p.get('title', '')} | "
                         f"{p.get('fix', '')} | {p['raised_by']} | {', '.join(p.get('for', []))} |")
    queue = queue_state()
    if queue:
        lines += ["", "## Commit queue (independent approval and can_push permission required)",
                  "| id | author | task | state | approved by | title |", "|---|---|---|---|---|---|"]
        for q in queue.values():
            if q.get("state") in ("pushed", "rejected") and len(q["history"]) and False:
                continue
            lines.append(f"| {q['queue']} | {q.get('author', '')} | {q.get('task', '') or ''} | {q.get('state', '')} | "
                         f"{', '.join(q['approved_by']) or '-'} | {q.get('title', '') or ''} |")
    recent = all_records()[-12:]
    lines += ["", "## Last records"] + [fmt(r) if r["kind"] in MESSAGE_KINDS else
                                        f"- {r['id']} {local(r['t'])} {r['who']} [{r['kind']}] "
                                        f"{r.get('task', '')} {r.get('op', '')} {r.get('state', '')} {r.get('note', '')}"
                                        for r in recent]
    return "\n".join(lines) + "\n"


def latest_plan():
    plans = [r for r in all_records() if r["kind"] == "plan"]
    return plans[-1] if plans else None


def changes_since_plan(who: str | None = None) -> list:
    """Task and changeset events newer than the current plan (by ``who`` if given), which the plan
    may no longer describe: a task done, dropped, blocked or handed on, a changeset queued."""
    plan = latest_plan()
    since = when(plan["t"]) if plan else datetime.min.replace(tzinfo=timezone.utc)
    out = []
    for r in all_records():
        if when(r["t"]) <= since or (who and r["who"] != who):
            continue
        if r["kind"] == "task" and (r.get("op") in ("new", "done", "drop") or
                                    r.get("status") in ("done", "dropped", "blocked", "review")):
            st = r.get("status") if r.get("status") not in (None, r.get("op")) else ""
            out.append(f"{r['id']} {r['who']}: {r['task']} {r.get('op')} {st}".strip())
        elif r["kind"] == "queue" and r.get("op") in ("add", "commit", "push", "reject"):
            out.append(f"{r['id']} {r['who']}: {r['queue']} {r['op']}")
    return out


PLAN_REMINDER = ("reminder: the plan no longer matches this change. Before you stop, rewrite it "
                 "(`plan --file`) or say why it still holds (`stop --plan-unchanged \"...\"`).")


NEW_CHAT = """## Starting a session
1. Read this file and RULES.md. Read the latest owner notes, unread messages and handover.
2. Run `python board.py start --as <your roster id> --usage <level>`, then `ack --as <id>`.
3. Run `agent list`. Use your registered abilities and access. Claim an owned, unblocked task.
4. Post decisions and questions on the board. Owner requests include --why-yes and --why-no.
5. Keep milestone notes with `beat`. Independent review is required for changes you author.
6. Finish with a handover, task state, full updated plan when needed, `stop` and lock release.
7. Sync is optional. Configure your own remote and project branch before enabling it.
   Tests use isolated TEAM_BOARD, BOARD_STATE_DIR, BOARD_SYNC_DIR and scratch remotes.
8. A provider, model, app or agent name does not grant permissions. The roster defines them.
"""


def render_start_here() -> str:
    lines = [f"# START HERE: {PROJECT}", "",
             f"_Generated by board.py at {local(now())} from CONTEXT.md, the current plan and the logs. "
             "Do not edit it: every board command rewrites it. Regenerate with "
             "`python board.py start-here`._", "", NEW_CHAT]
    ctx = ROOT / "CONTEXT.md"
    if ctx.exists():
        changed = datetime.fromtimestamp(ctx.stat().st_mtime).astimezone(tzinfo()).isoformat(timespec="minutes")
        body = ctx.read_text(encoding="utf-8").strip().splitlines()
        if body and body[0].startswith("# "):
            body = body[1:]
        lines += [f"## Project context (CONTEXT.md, changed {changed})"]
        lines += [("#" + l if l.startswith("#") else l) for l in body] + [""]
    plan = latest_plan()
    stale = changes_since_plan()
    if plan and stale:
        lines += ["## ⚠ The plan is older than these changes",
                  "The agent that made them rewrites the plan before it stops; until then, trust the "
                  "live board below over the plan."] + [f"- {c}" for c in stale] + [""]
    if plan:
        lines += [f"## Current plan ({plan['id']}, by {plan['who']}, {local(plan['t'])})"]
        lines += [("##" + l if l.startswith("#") else l) for l in plan.get("text", "").strip().splitlines()]
    else:
        lines += ["## Current plan", "- none yet: write one with `plan`"]
    live = render(None).splitlines()[1:]
    lines += ["", f"## Live board ({local(now())})"] + [("#" + l if l.startswith("## ") else l) for l in live]
    return "\n".join(lines).rstrip() + "\n"


def write_start_here() -> Path:
    path = ROOT / "START_HERE.md"
    text = render_start_here()
    tmp = path.with_suffix(".md.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return path


NEW_CHAT_PROMPT = """\
You are @NAME@, a registered agent on @PROJECT@. Coordinate with the team through this board.

Use your local board folder (TEAM_BOARD, or the folder containing board.py). Project timezone: @TIMEZONE@.
Read START_HERE.md completely, then RULES.md. Follow the owner notes in @OWNER_NOTES@.
Run `python board.py start --as @NAME@ --usage <fresh|plenty|half|low>`, read its output,
then `python board.py ack --as @NAME@` and `python board.py agent list`.
If your name is rejected or another session is live, stop and contact @OWNER@.
Do not add yourself or take over an active session without owner authorisation.

Claim an owned, unblocked task. Respect your abilities, access tags, read-only access and rules.
Never approve a change you authored. Commit/push only with can_push, independent approval,
passing gates and the git lock, following README.md. Ask @OWNER@ with:
`post --as @NAME@ --to @OWNER@ --kind request --why-yes "..." --why-no "..." "question"`.
Relay owner decisions with `post --as @NAME@ --to all --kind decision --relayed-from @OWNER@`.
Record milestones with `beat`. Finish with handover, task update, the full plan if changed,
stop (including limit resets if needed), and release your locks.

Optional sync remote: @REPO@. Branch: @BRANCH@. Fresh boards start with sync disabled.
Use your own repository and credentials. Read README.md before enabling sync.
Owner instructions take precedence over the plan and older handovers. RULES.md binds the team.
This protocol works with any agent that can read files and run Python, with no model provider required.
"""

PROMPT_FILE_HEAD = """\
# Starting prompts

Generated from agents.json and board.json. Paste the cell for the registered agent into its
chat or tool. The owner adds agents through `agent add`. Regenerate with `prompt --write`.
"""


def _prompt_cfg() -> dict:
    """Project words for the prompt, from board.json (project, owner, remote, branch)."""
    try:
        cfg = json.loads((ROOT / "board.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    # Shared prompts never embed another computer's absolute path or private remote.
    repo = "<configure this computer with `local github-setup` or `local sync-config`>"
    return {"@PROJECT@": PROJECT, "@OWNER@": OWNER, "@OWNER_NOTES@": OWNER_NOTES,
            "@TIMEZONE@": cfg.get("timezone") or "UTC",
            "@REPO@": repo, "@BRANCH@": cfg.get("branch") or "<not configured>"}


def prompt_for(name: str) -> str:
    text = NEW_CHAT_PROMPT.replace("@NAME@", name)
    for key, val in _prompt_cfg().items():
        text = text.replace(key, str(val))
    return text


def new_chat_prompt_file() -> str:
    parts = [PROMPT_FILE_HEAD]
    for w, info in ROSTER.items():
        if info.get("retired") or info.get("role") in ("owner", "bot") or info.get("session") is False:
            continue
        where = info.get("runs_on", "")
        parts.append(f"## {w}" + (f"  ({where})" if where else "") + "\n\n```\n" + prompt_for(w) + "```\n")
    return "\n".join(parts)


def write_new_chat_prompt() -> bool:
    """Rewrite NEW_CHAT_PROMPT.md only when the roster or the template changed. True if rewritten."""
    path = ROOT / "NEW_CHAT_PROMPT.md"
    text = new_chat_prompt_file()
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    tmp = path.with_suffix(".md.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return True


def cmd_prompt(a):
    if a.write:
        print("NEW_CHAT_PROMPT.md rewritten" if write_new_chat_prompt() else "NEW_CHAT_PROMPT.md already up to date")
        return
    if not a.name:
        print(new_chat_prompt_file())
        return
    if a.name not in ROSTER:
        print(f"note: {a.name} is not on the roster yet; the owner adds it first (`agent add {a.name} ...`), "
              f"otherwise `start` will refuse it.\n")
    print(prompt_for(a.name))


# ---- the commit queue ----------------------------------------------------------------------------
# Work done where git is out of reach (a cloud session, a phone-only day) waits here as a changeset:
# queue/<id>/manifest.json, replacement bytes under queue/<id>/blobs/<sha256>, and one message file
# per commit. Only its author writes the folder, once. Review, approval, commit and push are records
# in the reviewer's and committer's logs, so the folder itself never changes.
def sha(path: Path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


PAYLOAD_FORMAT, PAYLOAD_PREFIX = "blob-v1", b"\0board-payload-v1\n"


def _preflight_payloads(qid: str, manifest: dict) -> dict:
    """Read and verify all replacements before modifying the target tree."""
    if manifest["mode"] != "replace":
        return {}
    layout = manifest.get("payload")
    if layout not in (None, PAYLOAD_FORMAT):
        raise SystemExit(f"{qid}: unknown payload format {layout!r}")
    folder = ROOT / "queue" / qid
    payloads = {}
    for n, commit in enumerate(manifest["commits"]):
        for entry in commit["files"]:
            rel, want = entry["path"], entry["new_sha256"]
            if not re.fullmatch(r"[0-9a-f]{64}", want or ""):
                raise SystemExit(f"{qid}: {rel}: invalid replacement fingerprint")
            if layout == PAYLOAD_FORMAT:
                path = folder / "blobs" / want
                for part in (path, path.parent):
                    if part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction()):
                        raise SystemExit(f"{qid}: {rel}: redirected payload blob")
            else:
                path = folder / "files" / rel
            if not path.is_file():
                raise SystemExit(f"{qid}: {rel}: payload missing")
            data = path.read_bytes()
            if layout == PAYLOAD_FORMAT:
                if not data.startswith(PAYLOAD_PREFIX):
                    raise SystemExit(f"{qid}: {rel}: invalid payload blob header")
                data = data[len(PAYLOAD_PREFIX):]
            if hashlib.sha256(data).hexdigest() != want:
                raise SystemExit(f"{qid}: {rel}: payload bytes do not match new_sha256; nothing applied")
            payloads[n, rel] = data
    return payloads


def queue_state() -> dict:
    out = {}
    for r in all_records():
        if r["kind"] != "queue":
            continue
        q = out.setdefault(r["queue"], {"queue": r["queue"], "history": [], "approved_by": [],
                                        "rejected_by": []})
        op = r.get("op")
        if op == "add":
            q.update(author=r["who"], task=r.get("task"), title=r.get("text"), reviewer=r.get("reviewer"))
        if op == "approve":
            q["approved_by"].append(r["who"])
        if op == "reject":
            q["rejected_by"].append(r["who"])
        if op not in ("note",):
            q["state"] = {"add": "queued", "approve": "approved", "reject": "rejected", "defer": "deferred",
                          "apply": "applied", "branch": "on review branch", "merge": "merged",
                          "commit": "committed", "push": "pushed", "fail": "failed"}.get(op, q.get("state"))
        if r.get("commit"):
            q["commit"] = r["commit"]
        q["history"].append(f"{local(r['t'])} {r['who']} {op} {r.get('commit', '')} {r.get('note', '')}".strip())
    return out


def _manifest(qid: str) -> dict:
    path = ROOT / "queue" / qid / "manifest.json"
    if not path.exists():
        raise SystemExit(f"no changeset {qid}")
    return json.loads(path.read_text(encoding="utf-8"))


def read_git_head(repo: Path):
    """The commit a working tree is on, read from .git without running git (works on a partial copy
    that has .git/HEAD and the ref or packed-refs). None when there is no .git."""
    git = repo / ".git"
    if git.is_file():                                   # a worktree: "gitdir: <path>"
        git = Path(git.read_text(encoding="utf-8").split(":", 1)[1].strip())
    head = git / "HEAD"
    if not head.exists():
        return None
    text = head.read_text(encoding="utf-8").strip()
    if not text.startswith("ref:"):
        return text
    ref = text.split(":", 1)[1].strip()
    for base in (git, git.parent.parent if git.parent.name == "worktrees" else git):
        if (base / ref).exists():
            return (base / ref).read_text(encoding="utf-8").strip()
        packed = base / "packed-refs"
        if packed.exists():
            for line in packed.read_text(encoding="utf-8").splitlines():
                if line.endswith(" " + ref):
                    return line.split()[0]
    return None


def _next_queue_id(who: str) -> str:
    """One more than the highest id this author ever used, in a folder or a record, so an id is never
    reused and a deleted or failed changeset does not shift the next one."""
    used = [int(m.group(1)) for p in (ROOT / "queue").glob(f"Q-{WHO[who]}*")
            if (m := re.fullmatch(rf"Q-{WHO[who]}(\d+)", p.name))]
    used += [int(r["queue"][3:]) for r in read_log(who) if r["kind"] == "queue" and r.get("op") == "add"
             and re.fullmatch(rf"Q-{WHO[who]}\d+", r.get("queue", ""))]
    return f"Q-{WHO[who]}{max(used, default=0) + 1:02d}"


def cmd_queue_add(a):
    spec = json.loads(Path(a.spec).read_text(encoding="utf-8"))
    src, repo = Path(a.src), Path(a.repo)
    mode = spec.get("mode", "replace")
    # 1. check everything before writing anything
    errors = []
    if mode not in ("replace", "in_place"):
        errors.append("mode is 'replace' (new files travel in the changeset) or 'in_place' "
                      "(they are already in the working tree)")
    for key in ("title", "commits"):
        if not spec.get(key):
            errors.append(f"the spec has no '{key}'")
    head = read_git_head(repo)
    if not re.fullmatch(r"[0-9a-f]{7,40}", a.base or ""):
        errors.append("--base must be the commit the target repository is on (git rev-parse HEAD there; a cloud "
                      "session reads <repo>/.git/HEAD and its ref through the bridge)")
    elif head and not head.startswith(a.base) and not a.base.startswith(head):
        errors.append(f"--base {a.base} but {repo} is on {head[:12]}: the changeset would be built on a "
                      "different tree than the one it will be applied to")
    for n, c in enumerate(spec.get("commits", []), 1):
        if not (src / c.get("message_file", "")).is_file():
            errors.append(f"commit {n}: message file {c.get('message_file')!r} not under --from")
        for rel in c.get("files", []):
            if mode == "replace" and not (src / rel).is_file():
                errors.append(f"commit {n}: {rel} not under --from")
            if mode == "in_place" and sha(repo / rel) is None:
                errors.append(f"commit {n}: {rel} is in_place, but it is not in the working tree")
    rev = spec.get("reviewer")
    if rev:
        if rev not in ROSTER or ROSTER[rev].get("retired"):
            errors.append(f"reviewer {rev!r} is not on the roster")
        elif not can(rev, "review"):
            errors.append(f"reviewer {rev} is not able to review (agent list); pick one who can")
        elif rev == a.who:
            errors.append("the author cannot review their own changeset (rule 9)")
    else:
        ranked = rank_agents(["review"], {a.who}, "review")
        rev = (next((c["who"] for c in ranked if not c["limited"]), None)
               or (ranked[0]["who"] if ranked else OWNER))
        print(f"reviewer chosen by ability and usage: {rev}")
    committer = spec.get("committer")
    if committer and not can(committer, "push"):
        errors.append(f"committer {committer!r} cannot push to git (agent list)")
    if not committer:
        committer = rev if can(rev, "push") else None
    if not committer:
        ranked = rank_agents([], {a.who}, "push")
        committer = (next((c["who"] for c in ranked if not c["limited"]), None)
                     or (ranked[0]["who"] if ranked else OWNER))
    if errors:
        raise SystemExit("nothing queued; fix these first:\n  " + "\n  ".join(errors))
    # 2. build it in a temporary folder and move it into place only when complete
    qroot = ROOT / "queue"
    qroot.mkdir(parents=True, exist_ok=True)
    qid = _next_queue_id(a.who)
    tmp = qroot / f".building-{qid}-{secrets.token_hex(3)}"
    try:
        tmp.mkdir()
        commits = []
        if mode == "replace":
            (tmp / "blobs").mkdir()
        for n, c in enumerate(spec["commits"], 1):
            msg = (src / c["message_file"]).read_bytes()
            (tmp / f"message_{n}.txt").write_bytes(msg)
            files = []
            for rel in c["files"]:
                current = sha(repo / rel)
                if mode == "replace":
                    data = (src / rel).read_bytes()
                    new = hashlib.sha256(data).hexdigest()
                    (tmp / "blobs" / new).write_bytes(PAYLOAD_PREFIX + data)
                    files.append({"path": rel, "base_sha256": current, "new_sha256": new})
                else:
                    files.append({"path": rel, "new_sha256": current})
            commits.append({"message": f"message_{n}.txt", "title": msg.decode("utf-8", "replace").splitlines()[0],
                            "files": files})
        manifest = {"id": qid, "author": a.who, "created": now(), "task": spec.get("task"),
                    "title": spec.get("title"), "mode": mode, "reviewer": rev, "committer": committer,
                    "separate_push": committer != rev,
                    "critical": bool(spec.get("critical", False)), "gates": spec.get("gates", []),
                    "push": bool(spec.get("push", True)), "after": spec.get("after"),
                    "base_commit": a.base, "notes": spec.get("notes", ""), "commits": commits}
        if mode == "replace":
            manifest["payload"] = PAYLOAD_FORMAT
        (tmp / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                                           encoding="utf-8")
        if (qroot / qid).exists():
            raise SystemExit(f"{qid} appeared while building; run the command again")
        os.replace(tmp, qroot / qid)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    append(a.who, "queue", op="add", queue=qid, task=spec.get("task"), text=spec.get("title"),
           reviewer=rev, committer=committer, base=a.base)
    _register(a.who)
    print(f"reviewer {rev}; committer {committer}" + (" (review and push are separate)" if committer != rev else ""))
    print(f"queued {qid}: {len(commits)} commit(s), {sum(len(c['files']) for c in commits)} file(s), base {a.base}")
    print(PLAN_REMINDER)


def _check(qid: str, repo: Path):
    m, rows, ok = _manifest(qid), [], True
    for c in m["commits"]:
        for f in c["files"]:
            current = sha(repo / f["path"])
            if current == f["new_sha256"]:
                state = "in place"
            elif m["mode"] == "replace" and current == f.get("base_sha256"):
                state = "ready to apply"
            else:
                state, ok = "CONFLICT: the working tree differs from what the author started from", False
            rows.append((f["path"], state))
    return m, rows, ok


def _git_lines(qid: str, m: dict) -> list:
    folder = (ROOT / "queue" / qid).resolve()
    lines = []
    for c in m["commits"]:
        lines.append("git add " + " ".join(f'"{f["path"]}"' for f in c["files"]))
        lines.append(f'git commit -F "{folder / c["message"]}"')
    if m.get("push", True):
        lines.append("git push")
    return lines


def _base_note(m: dict, repo: Path) -> str:
    head, base = read_git_head(repo), m.get("base_commit")
    if not base:
        return "base: not recorded (queued before 2 Oct's fix)"
    if not head:
        return f"base: {base[:12]} (cannot read {repo}'s HEAD)"
    same = head.startswith(base) or base.startswith(head)
    return f"base: {base[:12]}, working tree on {head[:12]}" + ("" if same else
           "  <- DIFFERENT: the changeset was built against another commit; check before applying")


def cmd_queue_check(a):
    m, rows, ok = _check(a.id, Path(a.repo))
    st = queue_state().get(a.id, {})
    print(f"{a.id} by {m['author']} ({m.get('title')}); state {st.get('state', 'queued')}; "
          f"approved by {', '.join(st.get('approved_by', [])) or 'nobody yet'}")
    print("  " + _base_note(m, Path(a.repo)))
    for path, state in rows:
        print(f"  {path}: {state}")
    print("gates (run before committing):")
    for g in m.get("gates", []):
        print("  " + g)
    print("git (after the gates pass):")
    for line in _git_lines(a.id, m):
        print("  " + line)
    raise SystemExit(0 if ok else 1)


def cmd_queue_apply(a):
    if not can(a.who, "push"):
        raise SystemExit(f"{a.who} cannot push to git, so it does not apply changesets; the committer is the one who can")
    m, rows, ok = _check(a.id, Path(a.repo))
    st = queue_state().get(a.id, {})
    others = [w for w in st.get("approved_by", []) if w != m["author"]]
    if not others and not a.unreviewed:
        raise SystemExit(f"{a.id} has no approval from anyone but its author ({m['author']}); review it "
                         "first (`queue mark --op approve`), or the owner allows it with --unreviewed")
    if a.unreviewed and a.who != OWNER:
        raise SystemExit("only the owner can apply an unreviewed changeset")
    if not ok:
        raise SystemExit("conflicts; nothing applied (post a request to the author)")
    payloads = _preflight_payloads(a.id, m)
    for n, c in enumerate(m["commits"]):
        for f in c["files"]:
            if m["mode"] == "replace" and sha(Path(a.repo) / f["path"]) != f["new_sha256"]:
                dest = Path(a.repo) / f["path"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(payloads[n, f["path"]])
    m2, rows2, ok2 = _check(a.id, Path(a.repo))
    assert ok2 and all(s == "in place" for _, s in rows2)
    append(a.who, "queue", op="apply", queue=a.id, note=a.note)
    _register(a.who)
    print(f"{a.id} applied. Now: take the git lock, run the gates, then:")
    for g in m.get("gates", []):
        print("  " + g)
    for line in _git_lines(a.id, m):
        print("  " + line)
    print(f"and record it: python board.py queue mark {a.id} --as {a.who} --op commit --commit <hash> "
          "(then --op push)")


# ---- review branches: each changeset on its own branch and worktree, merged into main after approval ---
# Local only: review/<id> branches are never pushed. Integration targets the configured project repo.
# The worktrees live outside OneDrive (BOARD_REVIEW_ROOT, default STATE_DIR/reviews), so
# OneDrive never syncs git's internals.
def _git(repo: Path, *args, check=True) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and r.returncode:
        raise SystemExit(f"git {' '.join(args)} failed:\n{(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


def review_root() -> Path:
    return Path(os.environ.get("BOARD_REVIEW_ROOT", STATE_DIR / "reviews")).expanduser().resolve()


def cmd_queue_branch(a):
    """Put a changeset on its own branch review/<id>, in its own worktree, committed as its author
    wrote it, so the review sees a real git diff and main is not touched until the merge."""
    if not can(a.who, "push"):
        raise SystemExit(f"{a.who} cannot commit review branches; ask the changeset's committer")
    m = _manifest(a.id)
    if m["mode"] != "replace":
        raise SystemExit(f"{a.id} is in_place (its files are already in the main working tree): use "
                         "`queue check` and the direct commit lines instead")
    repo = Path(a.repo)
    base = a.base or _git(repo, "rev-parse", "HEAD")
    branch, tree = f"review/{a.id}", review_root() / a.id
    if tree.exists():
        raise SystemExit(f"{tree} exists: the branch is already made (review there), or remove it with "
                         f"`queue cleanup {a.id}`")
    if _git(repo, "branch", "--list", branch):
        raise SystemExit(f"branch {branch} exists; `queue cleanup {a.id}` removes it")
    payloads = _preflight_payloads(a.id, m)
    tree.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-b", branch, str(tree), base)
    made = []
    try:
        for n, c in enumerate(m["commits"]):
            for f in c["files"]:
                current = sha(tree / f["path"])
                if current not in (f.get("base_sha256"), f["new_sha256"]):
                    raise SystemExit(f"{f['path']}: at {base[:12]} it is neither what the author started from "
                                     "nor the new version; the changeset needs rebasing by its author")
                dest = tree / f["path"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(payloads[n, f["path"]])
            _git(tree, "add", "--", *[f["path"] for f in c["files"]])
            _git(tree, "commit", "-F", str((ROOT / "queue" / a.id / c["message"]).resolve()))
            made.append(_git(tree, "rev-parse", "--short", "HEAD"))
    except BaseException:
        _git(repo, "worktree", "remove", "--force", str(tree), check=False)
        _git(repo, "branch", "-D", branch, check=False)
        raise
    note = "" if not m.get("base_commit") or base.startswith(m["base_commit"]) or m["base_commit"].startswith(base) \
        else f" (the author recorded base {m['base_commit'][:12]}; branched from {base[:12]})"
    append(a.who, "queue", op="branch", queue=a.id, branch=branch, base=base, commits=made,
           note=(a.note or "") + note)
    _register(a.who)
    print(f"{a.id} is on {branch} ({len(made)} commit(s): {', '.join(made)}), worktree {tree}{note}")
    print(f"review:  git -C \"{tree}\" diff {base[:12]}..{branch}   (or open the folder)")
    print("gates, run INSIDE the worktree with its own source first on the path (an editable install "
          "points at the main tree):")
    for g in m.get("gates", []):
        print(f"  cd \"{tree}\"; $env:PYTHONPATH=\"{tree / 'src'}\"; {g}")
    print(f"then: queue mark {a.id} --op approve|reject (not the author), and queue merge {a.id}")


def cmd_queue_merge(a):
    if not can(a.who, "push"):
        raise SystemExit(f"{a.who} cannot merge repository changes; ask the changeset's committer")
    m = _manifest(a.id)
    st = queue_state().get(a.id, {})
    if not [w for w in st.get("approved_by", []) if w != m["author"]]:
        raise SystemExit(f"{a.id} is not approved by anyone but its author; review it first")
    branch, repo = f"review/{a.id}", Path(a.repo)
    dirty = _git(repo, "status", "--porcelain", "--untracked-files=no")
    if dirty:
        raise SystemExit("the main working tree has uncommitted changes; commit or stash them first:\n" + dirty)
    before = _git(repo, "rev-parse", "HEAD")
    r = subprocess.run(["git", "-C", str(repo), "merge", "--ff-only", branch], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"main has moved on since {branch} was made, so it cannot fast-forward. Either "
                         f"`git merge --no-ff {branch}` by hand (stop on any conflict and ask the author), or "
                         f"`queue cleanup {a.id}` and `queue branch {a.id}` again from the new main.")
    after = _git(repo, "rev-parse", "--short", "HEAD")
    append(a.who, "queue", op="merge", queue=a.id, commit=after, note=f"main {before[:12]} -> {after}")
    _register(a.who)
    print(f"merged {branch} into main ({before[:7]} -> {after}). Push with `git push` (main only), record "
          f"it with `queue mark {a.id} --op push --commit {after}`, then `queue cleanup {a.id}`.")


def cmd_queue_cleanup(a):
    if not can(a.who, "push"):
        raise SystemExit(f"{a.who} cannot remove review branches; ask the changeset's committer")
    repo, tree, branch = Path(a.repo), review_root() / a.id, f"review/{a.id}"
    if tree.exists():
        _git(repo, "worktree", "remove", "--force", str(tree))
    _git(repo, "worktree", "prune", check=False)
    merged = branch in _git(repo, "branch", "--merged", "HEAD", check=False)
    if _git(repo, "branch", "--list", branch):
        _git(repo, "branch", "-d" if merged else "-D", branch)
    append(a.who, "queue", op="note", queue=a.id, note=f"review branch removed ({'merged' if merged else 'not merged'})")
    print(f"removed {tree} and {branch}")


def cmd_queue_mark(a):
    m = _manifest(a.id)
    if a.op in ("approve", "reject") and a.who == m["author"]:
        raise SystemExit("the author cannot approve or reject their own changeset (rule 9)")
    if a.op in ("approve", "reject") and not can(a.who, "review"):
        raise SystemExit(f"{a.who} is not able to review (agent list); ask {m.get('reviewer') or OWNER}")
    if a.op in ("commit", "push") and not can(a.who, "push"):
        raise SystemExit(f"{a.who} cannot push to git; the committer for {a.id} is {m.get('committer') or OWNER}")
    append(a.who, "queue", op=a.op, queue=a.id, commit=a.commit, note=a.note)
    _register(a.who)
    print(f"{a.id}: {a.op}")


# ---- usage probe (best effort) --------------------------------------------------------------------
def codex_usage() -> str | None:
    """The most recent rate-limit figures Codex wrote to its session logs, if it writes them.

    Codex keeps session logs under ~/.codex/sessions (JSON lines). Recent versions include
    ``rate_limits`` with ``used_percent`` and a reset time in their token-count events. Nothing
    here is guaranteed: if the format differs, this returns None and the agent reports by hand.
    It reads only the newest session file and never the credentials.
    """
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "sessions"
    files = sorted(glob.glob(str(home / "**" / "*.jsonl"), recursive=True), key=os.path.getmtime)
    if not files:
        return None
    found = None
    with open(files[-1], encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if "rate_limits" in line:
                try:
                    found = json.loads(line)
                except json.JSONDecodeError:
                    pass
    if not found:
        return None

    def dig(x):
        if isinstance(x, dict):
            if "rate_limits" in x:
                return x["rate_limits"]
            for v in x.values():
                r = dig(v)
                if r:
                    return r
        return None
    limits = dig(found) or {}
    parts = []
    for name, lim in limits.items():
        if isinstance(lim, dict) and "used_percent" in lim:
            used = float(lim["used_percent"])
            label = {"primary": "5-hour", "secondary": "weekly"}.get(name, name)
            p = f"{label} {used:.0f}% used ({100 - used:.0f}% left)"
            reset = lim.get("resets_in_seconds") or lim.get("resets_at")
            if isinstance(reset, (int, float)) and reset < 1e9:
                p += f", resets {(now_dt() + timedelta(seconds=reset)).isoformat(timespec='minutes')}"
            elif isinstance(reset, (int, float)):
                p += f", resets {datetime.fromtimestamp(reset).astimezone(tzinfo()).isoformat(timespec='minutes')}"
            parts.append(p)
    return "; ".join(parts) or None


# ---- commands ------------------------------------------------------------------------------------
# ---- sessions: one live session per agent (two chats must not write one log) -------------------------
def _session_file(who: str) -> Path:
    return STATE_DIR / f"session_{who}"


def my_session(who: str) -> str:
    env = os.environ.get("BOARD_SESSION")
    if env:
        return env
    f = _session_file(who)
    return f.read_text(encoding="utf-8").strip() if f.exists() else ""


def _live_other_session(who: str):
    """The other session of ``who`` that is still live (active, heartbeat within SESSION_MINUTES), if any."""
    s = read_status(who)
    other, mine = s.get("session", ""), my_session(who)
    if not other or other == mine or s.get("state") != "active":
        return None
    beat = s.get("heartbeat")
    if not beat or when(beat) < datetime.now(timezone.utc) - timedelta(minutes=SESSION_MINUTES):
        return None
    return s


def check_session(who: str, cmd: str):
    if who not in SESSION_AGENTS:
        return
    other = _live_other_session(who)
    if other:
        raise SystemExit(
            f"another {who} session ({other['session']}, on {other.get('machine', '?')}, last heartbeat "
            f"{local(other['heartbeat'])}) is live. Two chats must not write one log. Wait for it to stop, "
            f"or, if it is gone, run `start --as {who} --takeover`.")
    if cmd != "start" and not my_session(who):
        raise SystemExit(f"no session for {who} on this machine: run `python board.py start --as {who}` first")


def _register(who, **changes):
    s = read_status(who)
    s.update({k: v for k, v in changes.items() if v is not None})
    s["heartbeat"] = now()
    s["machine"] = machine(who)
    write_status(who, s)
    return s


def _sync_task(who):
    """Keep status.task honest: clear it when that task is done or dropped (PB-C05)."""
    s = read_status(who)
    cur = s.get("task")
    if not cur:
        return
    board, probs = tasks(), problem_board()
    if cur in board and board[cur].get("status") not in ("done", "dropped"):
        return
    if cur in probs and probs[cur].get("state") not in ("fixed", "closed", "declined"):
        return
    mine = [t for t, v in board.items() if v.get("owner") == who and v.get("status") == "doing"]
    _register(who, task=mine[0] if mine else "")


def _probed_level(detail):
    """The usage level the worst rate-limit window implies (None if no figures).

    Codex reports ``used_percent``: the share of each window already USED, not what is left. The
    level follows the most-used window: 95 % used or more is exhausted, 80 % low, 50 % half."""
    import re
    used = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)% used", detail or "")]
    if not used:
        return None
    worst = max(used)
    return "exhausted" if worst >= 95 else "low" if worst >= 80 else "half" if worst >= 50 else "plenty"


def _usage(a, detail):
    """The reported level, lowered to what the probe shows if the probe is worse."""
    probed = _probed_level(detail)
    rank = {u: i for i, u in enumerate(("fresh", "plenty", "half", "low", "exhausted"))}
    if probed and (a.usage is None or rank.get(probed, 0) > rank.get(a.usage, 0)):
        if a.usage:
            print(f"WARNING: you said usage '{a.usage}', but a limit window shows '{probed}' "
                  f"({detail}). Recording '{probed}'.")
        if probed in ("low", "exhausted"):
            print("WARNING: a usage window is nearly spent. Hand over now (handover + stop "
                  "--limit-resets <its reset time>) before taking on anything long.")
        return probed
    return a.usage


def cmd_start(a):
    displaced = None
    if a.who in SESSION_AGENTS:
        other = _live_other_session(a.who)
        if other and not a.takeover:
            check_session(a.who, "start")          # raises with the explanation
        displaced = other.get("session") if other else None
        session = f"S-{datetime.now(timezone.utc):%m%d%H%M}-{secrets.token_hex(2)}"
        f = _session_file(a.who)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(session, encoding="utf-8")
    else:
        session = None
    detail = codex_usage() if ROSTER.get(a.who, {}).get("usage_probe") == "codex" and a.probe else None
    a.usage = _usage(a, detail)
    _register(a.who, state="active", task=a.task, usage=a.usage, usage_detail=detail or a.usage_detail,
              since=now(), next_active="", limit_resets="", note=a.note or "", session=session)
    _sync_task(a.who)
    append(a.who, "status", state="active", task=a.task, usage=a.usage, note=a.note,
           usage_detail=detail or a.usage_detail, session=session,
           displaced=f"took over from {displaced}" if displaced else None)
    if session:
        print(f"session {session} (kept in {_session_file(a.who)}; BOARD_SESSION overrides)")
    print(render(a.who))


def cmd_beat(a):
    detail = codex_usage() if ROSTER.get(a.who, {}).get("usage_probe") == "codex" and a.probe else None
    a.usage = _usage(a, detail)
    _register(a.who, task=a.task, usage=a.usage, usage_detail=detail or a.usage_detail, note=a.note)
    _sync_task(a.who)
    if a.note or a.task or a.usage:
        append(a.who, "checkpoint", task=a.task, usage=a.usage, note=a.note,
               usage_detail=detail or a.usage_detail)
    print(presence(a.who))


def cmd_stop(a):
    mine = changes_since_plan(a.who)
    if mine and not a.plan_unchanged:
        raise SystemExit("you changed tasks or changesets after the current plan was written:\n  "
                         + "\n  ".join(mine) + "\nRewrite the plan (`plan --as " + a.who + " --file plan.md`), "
                         "or, if it still holds, stop with --plan-unchanged \"why\".")
    if mine:
        append(a.who, "checkpoint", note=f"plan left unchanged: {a.plan_unchanged}")
    state = "limited" if a.limit_resets else a.state
    s = _register(a.who, state=state, next_active=a.next_active or a.limit_resets or "",
                  limit_resets=a.limit_resets or "", note=a.note or "", usage=a.usage)
    _sync_task(a.who)
    if s.get("locks"):
        print(f"note: still holding {', '.join(s['locks'])}; release with `unlock` if you are done")
    append(a.who, "status", state=state, next_active=a.next_active, limit_resets=a.limit_resets,
           usage=a.usage, note=a.note)
    print(presence(a.who))


def _to(values):
    out = []
    for v in values:
        out += [x.strip() for x in v.split(",") if x.strip()]
    bad = [x for x in out if x not in WHO and x != "all"]
    if bad:
        raise SystemExit(f"unknown recipient {bad}; use a roster id or all")
    return out


#: A request longer than this (text plus reasons) travels as a document, not a wall of chat text.
LONG_REQUEST = 700


def _attach_doc(who: str, doc, body: str):
    """Copy ``doc`` into the board's docs/ folder (synced, so the PC bot can send it), or write ``body``
    there as a Markdown file. Returns the path relative to the board folder."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    folder = ROOT / "docs"
    folder.mkdir(exist_ok=True)
    if doc:
        src = Path(doc)
        if not src.is_file():
            raise SystemExit(f"--doc {doc}: no such file")
        dst = folder / f"{stamp}-{who}-{re.sub(r'[^A-Za-z0-9._-]', '_', src.name)}"
        dst.write_bytes(src.read_bytes())
    else:
        dst = folder / f"{stamp}-{who}-request.md"
        dst.write_text(body, encoding="utf-8", newline="\n")
    return dst.relative_to(ROOT).as_posix()


def cmd_post(a):
    text = " ".join(a.text)
    extra = {}
    if a.kind == "request" and OWNER in _to(a.to):
        if not (a.why_yes and a.why_no):
            raise SystemExit("a request to the owner needs both --why-yes and --why-no: the reasons to say yes, and "
                             "the reasons to say no (or what yes costs). The owner decides from the reasons.")
        extra = dict(why_yes=a.why_yes, why_no=a.why_no)
        if a.doc or len(text) + len(a.why_yes) + len(a.why_no) > LONG_REQUEST:
            body = f"# Request from {a.who}\n\n{text}\n\n## Why yes\n\n{a.why_yes}\n\n## Why no\n\n{a.why_no}\n"
            extra["doc"] = _attach_doc(a.who, a.doc, body)
    elif a.doc:
        extra["doc"] = _attach_doc(a.who, a.doc, text)
    rec = append(a.who, a.kind, to=_to(a.to), re=a.re, task=a.task, text=text,
                 relayed_from=a.relayed_from, **extra)
    _register(a.who)
    print(f"posted {rec['id']}")


def cmd_handover(a):
    rec = append(a.who, "handover", to=_to(a.to), task=a.task, done=a.done, next=a.next,
                 files=a.files, need=a.need, text=a.text)
    _register(a.who)
    print(f"posted {rec['id']}")


def cmd_task(a):
    board = tasks()
    if a.op == "suggest":
        return _suggest(a, board)
    if a.op == "new":
        mine = [t for t in board if t.startswith(f"T-{WHO[a.who]}")]
        task = a.id or f"T-{WHO[a.who]}{len(mine) + 1:02d}"
        if task in board:
            raise SystemExit(f"{task} exists")
        status = a.status or "todo"
    else:
        task = a.id
        if task not in board:
            raise SystemExit(f"no task {task}")
        status = a.status or ("done" if a.op == "done" else "doing" if a.op == "claim" else None)
    if status and status not in TASK_STATES:
        raise SystemExit(f"status must be one of {TASK_STATES}")
    owner = a.who if a.op == "claim" else a.owner
    nxt = a.next
    if nxt and nxt != "none" and nxt not in board:
        raise SystemExit(f"--next {nxt}: no such task")
    if a.insert_after:
        if a.insert_after not in board:
            raise SystemExit(f"--insert-after {a.insert_after}: no such task")
        nxt = nxt or board[a.insert_after].get("next")
    if nxt == task:
        raise SystemExit("a task cannot follow itself")
    rec = append(a.who, "task", task=task, op=a.op, title=a.title, owner=owner, status=status,
                 blocked_on=a.blocked_on, brief=a.brief, due=a.due, after=a.after, note=a.note,
                 critical={"yes": True, "no": False}.get(a.critical), next=nxt,
                 needs=_abilities(a.needs), author=a.author, role=a.role)
    if a.insert_after:
        append(a.who, "task", task=a.insert_after, op="update", next=task, note=f"{task} inserted after it")
    if status in ("done", "dropped"):
        b2 = tasks()
        follow = _succ(b2, task)
        if follow:
            f = b2[follow]
            print(f"next in the chain: {follow} {f.get('title', '')} (owner {f.get('owner', '?')})"
                  + ("" if f.get("owner") == a.who else
                     f" -> tell {f.get('owner')}: `handover --to {f.get('owner')} --task {follow} ...`"))
        else:
            print("this task ends its chain")
    if a.op in ("claim",) or (status == "doing" and owner == a.who):
        _register(a.who, task=task)
    _sync_task(a.who)
    print(f"{rec['id']}: {task} {status or ''}")
    if a.op in ("new", "done", "drop") or status in ("done", "dropped", "blocked", "review"):
        print(PLAN_REMINDER)


def cmd_ack(a):
    s = read_status(a.who)
    cursor = s.setdefault("read", {})
    for other in WHO:
        if other != a.who:
            log = read_log(other)
            if log:
                cursor[other] = log[-1]["id"]
    _register(a.who, read=cursor)
    print("read up to " + ", ".join(f"{k} {v}" for k, v in cursor.items()))


def cmd_lock(a):
    s = read_status(a.who)
    locks = set(s.get("locks", []))
    others = [w for w in WHO if w != a.who and a.name in read_status(w).get("locks", [])]
    if a.release:
        locks.discard(a.name)
    else:
        if others and not a.force:
            raise SystemExit(f"{a.name} is held by {', '.join(others)}; wait, ask them, or use --force "
                             "if their session is gone (check `view`)")
        locks.add(a.name)
    _register(a.who, locks=sorted(locks))
    append(a.who, "lock", name=a.name, op="release" if a.release else "take",
           note=f"forced while held by {', '.join(others)}" if (others and not a.release) else None)
    print(presence(a.who))


def cmd_relay(a):
    if a.about == a.who:
        raise SystemExit("use start / beat / stop for your own status")
    state = "limited" if a.limit_resets else a.state
    rec = append(a.who, "status", about=a.about, state=state, limit_resets=a.limit_resets,
                 next_active=a.next_active or a.limit_resets, note=a.note, relayed_from=a.relayed_from)
    _register(a.who)
    print(f"{rec['id']}: {a.about} recorded as {state}")
    print(presence(a.about))


def cmd_view(a):
    text = render(a.who)
    if a.write:
        if not a.who:
            raise SystemExit("--write needs --as (each agent writes only its own view)")
        path = ROOT / "views" / f"{a.who}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    print(text)


#: approve and decline act only on undecided problems, one id or many; an existing approval or decline is
#: reversed only by `problem override` (owner, 11 Nov).
BATCH_FROM = {"approve": ("open",), "decline": ("open",)}


def _batch_targets(board, a):
    """Problem ids a batch decision acts on: listed ids, --range or --all; None when none was given."""
    if a.all and (a.range or a.ids):
        raise SystemExit("--all takes no ids or --range")
    if a.range and a.ids:
        raise SystemExit("give ids or --range, not both")
    allowed = BATCH_FROM[a.op]
    if a.all:
        return [k for k, p in sorted(board.items(), key=_problem_order) if p.get("state") in allowed]
    if a.range:
        m = re.fullmatch(r"(?:PB-)?([A-Z])(\d+)-(?:PB-)?([A-Z])(\d+)", a.range.strip().upper())
        if not m or m.group(1) != m.group(3):
            raise SystemExit(f"--range {a.range!r}: write it as A79-A124 (one letter, both ends included)")
        letter, lo, hi = m.group(1), int(m.group(2)), int(m.group(4))
        if lo > hi:
            raise SystemExit(f"--range {a.range!r}: the first number is larger than the last")
        out = []
        for k, p in sorted(board.items(), key=_problem_order):
            n = re.fullmatch(rf"PB-{letter}(\d+)", k)
            if n and lo <= int(n.group(1)) <= hi and p.get("state") in allowed:
                out.append(k)
        return out
    return None


def _problem_order(item):
    """Oldest first across every agent: the instant the problem was raised (any UTC offset), then its id."""
    key, p = item
    m = re.fullmatch(r"PB-([A-Z])(\d+)", key)
    try:
        raised = when(str(p.get("raised"))).timestamp()
    except (TypeError, ValueError):
        raised = float("inf")
    return (raised, m.group(1) if m else key, int(m.group(2)) if m else 0)


def _record_decision(who, pid, op, note):
    rec = append(who, "problem", problem=pid, op=op, state="approved" if op == "approve" else "declined", note=note)
    print(f"{rec['id']}: {pid} {rec['state']}")


def _walk_problems(board, a):
    """Show each problem the decision can act on, one at a time, and ask y / n / d / q."""
    if not sys.stdin.isatty():
        raise SystemExit(f"`problem {a.op}` with no id walks the problems one by one and needs a terminal; "
                         "give ids, --range A79-A124 or --all instead")
    allowed = BATCH_FROM[a.op]
    todo = [k for k, p in sorted(board.items(), key=_problem_order) if p.get("state") in allowed]
    if not todo:
        print(f"nothing to {a.op}: no problem is {' or '.join(allowed)}")
        return
    keys = "y = approve, n = skip, d = decline, q = stop" if a.op == "approve" else "y = decline, n = skip, q = stop"
    print(f"{len(todo)} problem(s) to go through ({keys})")
    for i, pid in enumerate(todo, 1):
        p = board[pid]
        print(f"\n[{i}/{len(todo)}] {pid} ({p.get('state')}) {p.get('title', '')}")
        for label, field in (("what", "what"), ("fix", "fix"), ("why yes", "why_yes"), ("why no", "why_no")):
            if p.get(field):
                print(f"  {label}: {p[field]}")
        while True:
            answer = input("  > ").strip().lower()[:1]
            if answer in ("y", "n", "q") or (answer == "d" and a.op == "approve"):
                break
            print(f"  ({keys})")
        if answer == "q":
            break
        if answer == "y":
            _record_decision(a.who, pid, a.op, a.note)
        elif answer == "d":
            _record_decision(a.who, pid, "decline", a.note)


def _override(board, a):
    """Reverse one existing decision: approved <-> declined. Owner only; one id; --to names the new state."""
    if a.who != OWNER:
        raise SystemExit("only the owner reverses a decision")
    if a.range or a.all or len(a.ids) != 1:
        raise SystemExit("`problem override` takes exactly one problem id")
    if a.to not in ("approved", "declined"):
        raise SystemExit("`problem override` needs --to approved or --to declined")
    pid = a.ids[0]
    if pid not in board:
        raise SystemExit(f"no problem {pid}")
    state = board[pid].get("state")
    if state not in ("approved", "declined"):
        raise SystemExit(f"{pid} is {state}: override reverses an approval or a decline only "
                         "(an open problem takes approve or decline)")
    if state == a.to:
        raise SystemExit(f"{pid} is already {state}")
    rec = append(a.who, "problem", problem=pid, op="override", state=a.to, note=a.note)
    _register(a.who)
    print(f"{rec['id']}: {pid} {a.to} (was {state})")


def cmd_problem(a):
    board = problem_board()
    if is_bot(a.who) and a.op not in ("new", "update"):
        raise SystemExit("the local helper may only raise or update a problem")
    a.ids = list(a.ids or [])
    if a.op == "override":
        return _override(board, a)
    if a.to:
        raise SystemExit("--to goes with `problem override` only")
    batch = a.op in ("approve", "decline")
    if (a.range or a.all) and a.op not in ("approve", "decline"):
        raise SystemExit("--range and --all work only with approve and decline")
    if batch:
        if a.who != OWNER:
            raise SystemExit("only the owner approves or declines a fix (from the owner's phone: the Telegram buttons)")
        targets = _batch_targets(board, a)
        if a.ids:
            seen = set()
            for pid in a.ids:
                if pid in seen:
                    print(f"{pid}: listed twice, decided once")
                    continue
                seen.add(pid)
                state = board.get(pid, {}).get("state")
                if state is None:
                    print(f"{pid}: no such problem, skipped")
                elif state not in BATCH_FROM[a.op]:
                    hint = (f"; to reverse it: problem override {pid} --to "
                            f"{'approved' if a.op == 'approve' else 'declined'}") if state in ("approved", "declined") else ""
                    print(f"{pid}: is {state}, skipped{hint}")
                else:
                    _record_decision(a.who, pid, a.op, a.note)
        elif targets is None:
            _walk_problems(board, a)
        else:
            if not targets:
                print(f"nothing to {a.op}" + (f" in {a.range}" if a.range else ""))
            for pid in targets:
                _record_decision(a.who, pid, a.op, a.note)
        _register(a.who)
        return
    if a.op != "new" and len(a.ids) != 1:
        raise SystemExit(f"`problem {a.op}` takes one problem id")
    a.id = a.ids[0] if a.ids else None
    if a.op == "new":
        if not (a.title and a.what):
            raise SystemExit("a new problem needs --title and --what (what happened, and what it blocks)")
        mine = [k for k in board if k.startswith(f"PB-{WHO[a.who]}")]
        pid, state = f"PB-{WHO[a.who]}{len(mine) + 1:02d}", "open"
        if not (a.why_yes and a.why_no):
            raise SystemExit("a new problem needs --why-yes and --why-no: why the owner should approve the fix, and why "
                             "he might decline it (or what it costs)")
        _for = _abilities(a.for_agents)
        unknown = [x for x in _for if x not in ROSTER]
        if unknown:
            raise SystemExit(f"--for names {', '.join(unknown)}, who are not on the roster")
    else:
        _for = []
        pid = a.id
        if pid not in board:
            raise SystemExit(f"no problem {pid}")
        p, state = board[pid], board[pid].get("state")
        if a.op in ("approve", "decline"):
            if a.who != OWNER:
                raise SystemExit("only the owner approves or declines a fix (from the owner's phone: the Telegram buttons)")
            if state not in ("open", "approved", "declined"):
                raise SystemExit(f"{pid} is already {state}")
            state = "approved" if a.op == "approve" else "declined"
        elif a.op == "fixed":
            if state != "approved":
                raise SystemExit(f"{pid} is {state}: a fix is recorded only after the owner approves it "
                                 "(raise it with --urgent yes if it cannot wait; that reaches the owner's phone)")
            state = "fixed"
        elif a.op == "close":
            if state not in ("fixed", "declined"):
                raise SystemExit(f"{pid} is {state}: close it once it is fixed (or declined)")
            if state == "fixed" and a.who == p.get("fixed_by") and a.who != OWNER:
                raise SystemExit("the agent that fixed it does not close it: another agent or the owner checks "
                                 "the fix and closes it")
            state = "closed"
    rec = append(a.who, "problem", problem=pid, op=a.op, title=a.title, what=a.what, impact=a.impact,
                 fix=a.fix, urgent={"yes": True, "no": False}.get(a.urgent), state=state, note=a.note,
                 bug=(True if a.op == "new" and a.kind == "bug" else None), **{"for": _for},
                 why_yes=a.why_yes, why_no=a.why_no)
    _register(a.who)
    print(f"{rec['id']}: {pid} {state}")


def cmd_plan(a):
    if bool(a.file) == bool(a.text):
        raise SystemExit("give the plan with --file <markdown> or --text '...' (one of them)")
    body = Path(a.file).read_text(encoding="utf-8") if a.file else " ".join(a.text)
    if len(body.strip()) < 20:
        raise SystemExit("that plan is too short to be useful")
    known = set(queue_state())
    ghosts = sorted(set(re.findall(r"\bQ-[A-Z]\d{2,}\b", body)) - known)
    if ghosts:
        raise SystemExit(f"the plan names {', '.join(ghosts)}, which do not exist yet. Name a changeset "
                         "by its task (e.g. 'brief T changeset, T-C06') until `queue add` gives it an id.")
    rec = append(a.who, "plan", text=body.strip(), note=a.note)
    _register(a.who)
    print(f"posted {rec['id']}: the current plan (START_HERE.md shows it)")


def cmd_start_here(a):
    print(f"wrote {write_start_here()}")


def cmd_rebase(a):
    """A copy of the board was used while the live log moved on (another session wrote to it).
    Re-append this copy's own new records on top of the live log: new ids and hashes, same content,
    each marked with the id it had here. Then copy the result back."""
    live_path, mine_path = Path(a.onto), ROOT / "log" / f"{a.who}.jsonl"
    live = [json.loads(l) for l in live_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    mine = read_log(a.who)
    hashes = {r["hash"] for r in live}
    common = 0
    while common < min(len(live), len(mine)) and mine[common]["hash"] == live[common]["hash"]:
        common += 1
    extra = mine[common:]
    if not extra:
        mine_path.write_text(live_path.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
        print(f"nothing of yours to move; this copy now equals the live log ({len(live)} records)")
        return
    if any(r["hash"] in hashes for r in extra):
        raise SystemExit("the logs interleave in a way this tool does not handle; stop and ask the owner")
    tmp = mine_path.with_suffix(".jsonl.rebase")
    tmp.write_text(live_path.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    os.replace(tmp, mine_path)
    renamed = {}
    for r in extra:
        fields = {k: v for k, v in r.items() if k not in ("id", "who", "t", "kind", "machine", "prev", "hash")}
        if fields.get("re") in renamed:
            fields["re"] = renamed[fields["re"]]
        new = append(a.who, r["kind"], **fields, rebased_from=r["id"])
        renamed[r["id"]] = new["id"]
    print(f"kept {common} shared records, took {len(live) - common} from the live log, re-added "
          f"{len(extra)} of yours: " + ", ".join(f"{k}->{v}" for k, v in renamed.items()))


def cmd_verify(a):
    bad = 0
    for w in WHO:
        problems = chain_problems(w)
        n = len(read_log(w))
        print(f"{w}: {n} records, " + ("chain intact" if not problems else f"{len(problems)} problems"))
        for p in problems:
            print("   ", p)
        bad += len(problems)
    strays = sorted(p.name for p in (ROOT / "log").glob("*.jsonl") if p.stem not in WHO)
    for name in strays:
        print(f"{name}: not on the roster, so it is read-only history and is not loaded (its ids may "
              "repeat a live log's). If it is a renamed agent, use `agent rename` next time.")
    raise SystemExit(1 if bad else 0)


def cmd_usage(a):
    print(codex_usage() or "no rate-limit figures found in ~/.codex/sessions; report usage by hand")


def cmd_sync(a):
    import board_sync
    try:
        res = board_sync.sync(ROOT, quiet=a.quiet or bool(a.log), dry=a.dry_run, prefer=a.prefer)
    except Exception as exc:
        if not a.log:
            raise
        board_sync.write_log(a.log, f"FAILED: {str(exc).splitlines()[0][:200]}")     # no traceback, no spam
        raise SystemExit(1)
    if a.log and (res["up"] or res["down"] or res["conflicts"]):      # a run that changed nothing writes nothing
        board_sync.write_log(a.log, f"{len(res['up'])} up, {len(res['down'])} down"
                             + (f", conflicts: {'; '.join(res['conflicts'])[:300]}" if res["conflicts"] else ""))
    if a.dry_run:
        print(json.dumps(res, indent=1))
    if res["conflicts"]:
        raise SystemExit(1)


def _auto_sync(stage: str, required: bool = False) -> bool:
    """Pull before a command and push after it, when this machine has sync switched on."""
    try:
        import board_sync
        if board_sync.enabled(ROOT):
            res = board_sync.sync(ROOT, quiet=True)
            if res["conflicts"]:
                essential = []
                for conflict in res["conflicts"]:
                    path = conflict.split(":", 1)[0].replace("\\", "/")
                    if path.startswith(("log/", "status/")) or path == "agents.json":
                        essential.append(conflict)
                if required and essential:
                    raise SystemExit("command refused: board sync conflicts: " + "; ".join(essential))
                print("note: board sync conflicts: " + "; ".join(res["conflicts"]))
                return False
    except Exception as exc:
        if required:
            raise SystemExit(f"command refused: board sync ({stage}) failed: {exc}") from exc
        print(f"note: board sync ({stage}) failed: {exc}; the board still works locally")
        return False
    return True


def cmd_init(a):
    """Create a fresh board without copying project history or machine settings."""
    destination = Path(a.path).expanduser().resolve()
    if destination.exists():
        raise SystemExit(f"refusing to overwrite existing path: {destination}")
    if board_config.default_state_dir(destination).exists():
        raise SystemExit("This path has previous machine-local board state. Choose a new path or review/back up that state first.")
    from board_setup import owner_identity
    a.owner, owner_name = owner_identity(a.owner, a.owner_name)
    import board_setup
    project_id = a.project_id or re.sub(r"[^a-z0-9_-]+", "-", a.project.lower()).strip("-_")[:31]
    if not re.fullmatch(r"[a-z][a-z0-9_-]{1,30}", project_id):
        raise SystemExit("Provide --project-id: 2-31 lowercase letters/digits/-/_.")
    previous = board_setup.load_hub().get("projects", {}).get(project_id)
    if previous and previous != str(destination):
        raise SystemExit("This project id already has a local board; choose another --project-id.")
    workers = a.agents or ["worker", "reviewer"]
    names = [a.owner, *workers, a.bot]
    if len(names) != len(set(names)):
        raise SystemExit("owner, agents and bot must have distinct ids")
    if any(name == "all" or not re.fullmatch(r"[a-z][a-z0-9_-]{1,20}", name) for name in names):
        raise SystemExit("ids must be 2-21 lowercase letters, digits, hyphens or underscores; 'all' is reserved")
    if len(names) > 26:
        raise SystemExit("a board supports at most 26 id letters")
    try:
        if a.timezone != "UTC":
            from zoneinfo import ZoneInfo
            ZoneInfo(a.timezone)
    except Exception as exc:
        raise SystemExit(f"invalid/unavailable timezone {a.timezone!r}: {exc}")
    if a.remote and not a.branch:
        raise SystemExit("--remote requires your explicit --branch")
    config = dict(project=a.project, project_id=project_id, owner=a.owner, owner_name=owner_name, bot_agent=a.bot,
                  owner_notes="owner_notes.md", timezone=a.timezone)
    roster = {}
    for index, name in enumerate(names):
        role = "owner" if name == a.owner else "bot" if name == a.bot else "worker"
        reviewer = role == "owner" or (role == "worker" and index > 1)
        roster[name] = dict(letter=chr(65 + index), role=role, session=role == "worker",
                            can_review=reviewer, can_push=role == "owner",
                            abilities=["decide", "review"] if role == "owner" else
                                      ["summary", "reminders"] if role == "bot" else
                                      ["code", "docs"] + (["review"] if reviewer else []),
                            access=["everything"] if role == "owner" else ["board"])
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".board-init-", dir=destination.parent))
    try:
        source = Path(__file__).resolve().parent
        for pattern in ("*.py", "*.ps1", "README.md", "SETUP.md", "LICENSING.md", "RULES.md", "TEMPLATE.md", ".gitignore", "LICENSE"):
            for path in source.glob(pattern):
                if path.is_file():
                    shutil.copy2(path, temporary / path.name)
        for folder in ("providers", "examples"):
            if (source / folder).is_dir():
                shutil.copytree(source / folder, temporary / folder)
        (temporary / "board.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        (temporary / "agents.json").write_text(json.dumps({"agents": roster}, indent=2) + "\n", encoding="utf-8")
        (temporary / "CONTEXT.md").write_text(
            f"# {a.project}\n\nOwner: {owner_name} ({a.owner})\n\nDescribe the goals, scope, repositories, "
            "deadlines and project-specific rules here.\n", encoding="utf-8")
        (temporary / "owner_notes.md").write_text(
            "# Owner notes\n\nOnly the owner edits this file. Newest entries go first.\n\n"
            "===== NOTES START HERE =====\n", encoding="utf-8")
        for folder in ("log", "status", "queue", "docs", "summaries", "views"):
            (temporary / folder).mkdir()
        if destination.exists():
            raise SystemExit(f"refusing to overwrite existing path: {destination}")
        temporary.rename(destination)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    private = dict(sync_enabled=False)
    if a.remote:
        private.update(sync_remote=a.remote, sync_branch=a.branch)
    board_config.save_local(destination, private, use_override=False)
    board_setup.register_project(project_id, destination, a.owner, owner_name)
    env = dict(os.environ, TEAM_BOARD=str(destination), BOARD_SYNC="0")
    for command in (["start-here"], ["prompt", "--write"]):
        subprocess.run([sys.executable, str(destination / "board.py"), *command], env=env, check=True)
    print(f"Created {a.project!r} at {destination}. Owner: {a.owner}. Agents: {', '.join(workers)}.")
    print("Sync and automatic wakes are disabled. Edit CONTEXT.md, RULES.md and roster access for your project.")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("init", help="create a clean, project-independent board in a NEW folder")
    sp.add_argument("--path", required=True)
    sp.add_argument("--project", required=True)
    sp.add_argument("--project-id", help="short local project-selector id; defaults from project name")
    sp.add_argument("--owner", help="stable board id; omitted: ask with the local account prefilled")
    sp.add_argument("--owner-name", help="display name, separate from the board id")
    sp.add_argument("--agent", dest="agents", action="append")
    sp.add_argument("--bot", default="helper")
    sp.add_argument("--timezone", default="UTC")
    sp.add_argument("--remote"); sp.add_argument("--branch")
    sp.set_defaults(fn=cmd_init)

    import board_local
    board_local.add_commands(sub, ROOT)

    def who(sp, required=True):
        sp.add_argument("--as", dest="who", choices=sorted(WHO), required=required)

    sp = sub.add_parser("start", help="begin a session: mark active, show your view"); who(sp)
    sp.add_argument("--task"); sp.add_argument("--usage", choices=USAGE); sp.add_argument("--usage-detail")
    sp.add_argument("--note"); sp.add_argument("--no-probe", dest="probe", action="store_false")
    sp.add_argument("--takeover", action="store_true",
                    help="start although another session of you looks live (it is gone); recorded")
    sp.set_defaults(fn=cmd_start)

    sp = sub.add_parser("beat", help="heartbeat / checkpoint (with --note it is recorded)"); who(sp)
    sp.add_argument("--task"); sp.add_argument("--usage", choices=USAGE); sp.add_argument("--usage-detail")
    sp.add_argument("--note"); sp.add_argument("--no-probe", dest="probe", action="store_false")
    sp.set_defaults(fn=cmd_beat)

    sp = sub.add_parser("stop", help="end a session (idle/offline) or record a usage limit"); who(sp)
    sp.add_argument("--state", choices=("idle", "offline"), default="idle")
    sp.add_argument("--next-active", help="when you expect to be back (ISO time or words)")
    sp.add_argument("--limit-resets", help="usage limit hit; when it resets (ISO time)")
    sp.add_argument("--usage", choices=USAGE); sp.add_argument("--note")
    sp.add_argument("--plan-unchanged", help="why the plan still holds after your task or changeset changes")
    sp.set_defaults(fn=cmd_stop)

    sp = sub.add_parser("post", help="a message: msg, request, answer, decision, fyi"); who(sp)
    sp.add_argument("--to", action="append", required=True, help="roster ids or all (repeat or comma)")
    sp.add_argument("--kind", choices=[k for k in MESSAGE_KINDS if k != "handover"], default="msg")
    sp.add_argument("--re", help="id of the record this answers"); sp.add_argument("--task")
    sp.add_argument("--why-yes", help="request to the owner: the reasons to say yes (required)")
    sp.add_argument("--why-no", help="request to the owner: the reasons to say no, or the cost of yes (required)")
    sp.add_argument("--doc", help="a long request: a document or PDF with the detail; it is sent to the owner's "
                    "phone. Without it, a request over %d characters gets a document made from its text" % LONG_REQUEST)
    sp.add_argument("--relayed-from", choices=sorted(WHO),
                    help="passing on what someone said elsewhere (e.g. the owner, from the owner's phone)")
    sp.add_argument("text", nargs="+")
    sp.set_defaults(fn=cmd_post)

    sp = sub.add_parser("handover", help="hand work to yourself (next session) or to the other agent"); who(sp)
    sp.add_argument("--to", action="append", required=True); sp.add_argument("--task")
    sp.add_argument("--done", required=True); sp.add_argument("--next", required=True)
    sp.add_argument("--files"); sp.add_argument("--need", help="what the owner must do (also address the owner with --to)")
    sp.add_argument("--text")
    sp.set_defaults(fn=cmd_handover)

    sp = sub.add_parser("task", help="new / claim / update / done"); who(sp)
    sp.add_argument("op", choices=("new", "claim", "update", "done", "drop", "suggest"))
    sp.add_argument("id", nargs="?"); sp.add_argument("--title"); sp.add_argument("--owner", choices=sorted(WHO))
    sp.add_argument("--status"); sp.add_argument("--blocked-on"); sp.add_argument("--after")
    sp.add_argument("--brief"); sp.add_argument("--due"); sp.add_argument("--note")
    sp.add_argument("--critical", choices=("yes", "no"), help="on the critical path to a deadline")
    sp.add_argument("--next", help="the task that follows this one (any owner); 'none' ends the chain here")
    sp.add_argument("--insert-after", help="put this task into a chain right after that task")
    sp.add_argument("--needs", help="abilities the work needs, comma separated (see `agent list`)")
    sp.add_argument("--author", help="who made the work under review: never assigned to review it")
    sp.add_argument("--role", choices=("work", "review", "push"), help="what kind of task: work (default), review, push")
    sp.add_argument("--assign", action="store_true", help="suggest: give the task to the best candidate")
    sp.set_defaults(fn=cmd_task)

    sp = sub.add_parser("agent", help="the roster: list / add / update / retire an agent"); who(sp, required=False)
    sp.add_argument("op", choices=("list", "add", "update", "retire", "rename")); sp.add_argument("id", nargs="?")
    sp.add_argument("--to", dest="new_name", help="rename: the new id; its log, status and id letter carry over")
    sp.add_argument("--abilities", help="comma separated, e.g. code,review,writing")
    sp.add_argument("--access", help="comma separated tags for what it can reach, e.g. project-repo,pc-files; "
                                     "a task whose `needs` names a tag goes only to agents that have it")
    sp.add_argument("--role", choices=("worker", "bot")); sp.add_argument("--letter", help="one capital letter for ids")
    sp.add_argument("--can-review", choices=("yes", "no")); sp.add_argument("--can-push", choices=("yes", "no"))
    sp.add_argument("--session", choices=("yes", "no"), help="one live chat at a time (default yes for workers)")
    sp.add_argument("--runs-on"); sp.add_argument("--limit", help="how its usage limits work")
    sp.add_argument("--handover-to", help="retire: give all its open tasks to this agent")
    owner_options = list(dict.fromkeys(("--owner-said", f"--{OWNER}-said")))
    sp.add_argument(*owner_options, dest="owner_said", help="what the owner said, and where (required unless run as the configured owner)")
    sp.set_defaults(fn=cmd_agent)

    sp = sub.add_parser("relay", help="record another person's status (e.g. the owner says the reviewer hit a limit)"); who(sp)
    sp.add_argument("--about", required=True, choices=sorted(WHO))
    sp.add_argument("--state", choices=STATES, default="offline")
    sp.add_argument("--limit-resets"); sp.add_argument("--next-active"); sp.add_argument("--note")
    sp.add_argument("--relayed-from", choices=sorted(WHO))
    sp.set_defaults(fn=cmd_relay)

    sp = sub.add_parser("ack", help="mark every message so far as read"); who(sp); sp.set_defaults(fn=cmd_ack)

    sp = sub.add_parser("lock", help="take (or --release) a shared resource, e.g. git"); who(sp)
    sp.add_argument("name"); sp.add_argument("--release", action="store_true")
    sp.add_argument("--force", action="store_true", help="take it although another register holds it")
    sp.set_defaults(fn=cmd_lock)

    sp = sub.add_parser("view", help="print the board (for one reader with --as)"); who(sp, required=False)
    sp.add_argument("--write", action="store_true", help="also save views/<you>.md"); sp.set_defaults(fn=cmd_view)

    q = sub.add_parser("queue", help="changesets waiting for a commit").add_subparsers(dest="qcmd", required=True)
    sp = q.add_parser("add", help="queue a changeset (author)"); who(sp)
    sp.add_argument("--spec", required=True, help="JSON: title, task, reviewer, gates, mode, commits[{message_file, files}]")
    sp.add_argument("--from", dest="src", required=True, help="folder with the new files at their repo paths, and the messages")
    sp.add_argument("--repo", required=True, help="the working tree the changeset starts from")
    sp.add_argument("--base", required=True, help="the commit the target repository is on (recorded; checked "
                    "against --repo when it has a .git)")
    sp.set_defaults(fn=cmd_queue_add)
    sp = q.add_parser("check", help="compare a changeset with a working tree"); sp.add_argument("id")
    sp.add_argument("--repo", required=True); sp.set_defaults(fn=cmd_queue_check)
    sp = q.add_parser("apply", help="write an approved changeset into the working tree"); who(sp)
    sp.add_argument("id"); sp.add_argument("--repo", required=True); sp.add_argument("--note")
    sp.add_argument("--unreviewed", action="store_true", help="the owner only: apply without a review")
    sp.set_defaults(fn=cmd_queue_apply)
    sp = q.add_parser("branch", help="reviewer: put a changeset on review/<id> in its own worktree"); who(sp)
    sp.add_argument("id"); sp.add_argument("--repo", required=True, help="the target repository working tree")
    sp.add_argument("--base", help="commit to branch from (default: the repo's HEAD)"); sp.add_argument("--note")
    sp.set_defaults(fn=cmd_queue_branch)
    sp = q.add_parser("merge", help="fast-forward main to an approved review branch"); who(sp)
    sp.add_argument("id"); sp.add_argument("--repo", required=True); sp.set_defaults(fn=cmd_queue_merge)
    sp = q.add_parser("cleanup", help="remove a review branch and its worktree"); who(sp)
    sp.add_argument("id"); sp.add_argument("--repo", required=True); sp.set_defaults(fn=cmd_queue_cleanup)
    sp = q.add_parser("mark", help="record approve / reject / defer / commit / push / fail"); who(sp)
    sp.add_argument("id"); sp.add_argument("--op", required=True,
                                           choices=("approve", "reject", "defer", "commit", "push", "fail", "note"))
    sp.add_argument("--commit", help="the commit hash"); sp.add_argument("--note")
    sp.set_defaults(fn=cmd_queue_mark)

    sp = sub.add_parser("problem", help="raise / approve / record the fix of a problem with how we work"); who(sp)
    sp.add_argument("op", choices=PROBLEM_OPS)
    sp.add_argument("ids", nargs="*", metavar="id",
                    help="the problem id; approve and decline take several, or none to go through them one by one")
    sp.add_argument("--range", help="approve/decline: every open problem from A79 to A124 (both ends included); "
                    "ones already decided are skipped. No prompt.")
    sp.add_argument("--all", action="store_true", help="approve/decline: every problem that can take it, at once, "
                    "with no prompt (you have read them all)")
    sp.add_argument("--to", choices=("approved", "declined"),
                    help="override: the decision a decided problem is reversed to")
    sp.add_argument("--title"); sp.add_argument("--what", help="what happened and what it blocks")
    sp.add_argument("--impact", choices=IMPACTS); sp.add_argument("--fix", help="the proposed fix")
    sp.add_argument("--why-yes", help="new problem: why approve the fix")
    sp.add_argument("--why-no", help="new problem: why decline it, or what it costs")
    sp.add_argument("--kind", choices=("problem", "bug"), default="problem",
                    help="bug: a defect in code or results")
    sp.add_argument("--for", dest="for_agents", help="the agents who can fix it, comma separated; name them by "
                    "what they can reach (e.g. a defect goes to agents with access to that repository)")
    sp.add_argument("--urgent", choices=("yes", "no"), help="yes: it reaches the owner's phone at once")
    sp.add_argument("--note"); sp.set_defaults(fn=cmd_problem)

    sp = sub.add_parser("plan", help="replace the current plan (the newest plan record wins)"); who(sp)
    sp.add_argument("--file", help="markdown file with the whole plan"); sp.add_argument("--text", nargs="+")
    sp.add_argument("--note", help="what changed, in a few words"); sp.set_defaults(fn=cmd_plan)

    sp = sub.add_parser("start-here", help="rewrite START_HERE.md (done after every write anyway)")
    sp.set_defaults(fn=cmd_start_here)

    sp = sub.add_parser("prompt", help="print the new-chat prompt for an agent (its name filled in)")
    sp.add_argument("name", nargs="?", help="the agent's name on the roster; none prints every cell")
    sp.add_argument("--write", action="store_true", help="rewrite NEW_CHAT_PROMPT.md from the roster")
    sp.set_defaults(fn=cmd_prompt)

    sp = sub.add_parser("rebase", help="move your records made on a stale copy on top of the live log"); who(sp)
    sp.add_argument("--onto", required=True, help="a fresh copy of the live log/<you>.jsonl")
    sp.set_defaults(fn=cmd_rebase)

    sp = sub.add_parser("sync", help="merge this board folder with the private git remote (board_sync.py)")
    sp.add_argument("--quiet", action="store_true"); sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--log", help="write a one-line note to this file only when something happened "
                    "(size-capped, repeated errors folded)")
    sp.add_argument("--prefer", choices=("local", "remote"), help="first sync only: settle differing files this way")
    sp.set_defaults(fn=cmd_sync)

    sp = sub.add_parser("verify", help="check every log's hash chain"); sp.set_defaults(fn=cmd_verify)
    sp = sub.add_parser("usage", help="print Codex's last recorded rate limits, if any"); sp.set_defaults(fn=cmd_usage)

    a = p.parse_args(argv)
    if is_bot(getattr(a, "who", None)) and a.cmd not in LOCAL_ALLOWED:
        raise SystemExit(f"a bot may not use '{a.cmd}' (allowed: {sorted(LOCAL_ALLOWED)})")
    if is_bot(getattr(a, "who", None)) and a.cmd == "post" and a.kind == "decision":
        raise SystemExit("a bot may not post decisions")
    if ROSTER.get(getattr(a, "who", None), {}).get("retired") and a.cmd not in ("handover", "view", "ack"):
        raise SystemExit(f"{a.who} has left the team (retired); it may only hand over")
    if getattr(a, "cmd", None) == "lock":
        a.name = a.name.lower()
    if a.cmd in WRITES and a.cmd not in ("start", "rebase") and getattr(a, "who", None):
        check_session(a.who, a.cmd)
    if a.cmd in WRITES or a.cmd == "view":
        _auto_sync("before", required=a.cmd in WRITES and a.cmd != "rebase")
    if a.cmd == "local":
        try:
            a.fn(a)
        except (OSError, ValueError, RuntimeError) as exc:
            raise SystemExit(f"Local setup stopped: {exc}")
    else:
        a.fn(a)
    if a.cmd in WRITES:
        try:
            write_start_here()
        except Exception as exc:          # the command itself succeeded; say so, do not fail it
            print(f"note: START_HERE.md not rewritten ({exc}); run `python board.py start-here`")
        try:
            write_new_chat_prompt()
        except Exception as exc:
            print(f"note: NEW_CHAT_PROMPT.md not rewritten ({exc}); run `python board.py prompt --write`")
        _auto_sync("after")


WRITES = {"agent", "start", "beat", "stop", "post", "handover", "task", "relay", "lock", "plan", "queue", "ack", "problem", "rebase"}


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    main()

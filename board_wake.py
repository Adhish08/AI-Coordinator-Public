#!/usr/bin/env python3
"""board_wake.py -- wake the selected agent (Codex) to THINK about new board records, never to act.

the owner's rule: an automatic trigger may only *write a message* (in the Discuss topic); unless he types a command
or approves a task, the selected agent does not start working. So the wake is built to be unable to act:

  * the Codex run is read-only (``-c sandbox_mode=read-only -c approval_policy=never``) and its prompt says so;
  * the selected agent does not post anything: the bot reads Codex's last message and posts it as a board message from
    the configured helper, kind ``msg``, never a decision, answer, task or changeset;
  * a guard compares the selected agent's board log, the queue and any ``guard_repos`` (git HEAD + status) before and after the
    run. If anything moved, the wake switches itself off and tells the owner;
  * gates: switched on by the owner, a Codex session chosen by the owner, new records addressed to the selected agent by name, at least
    ``min_gap_minutes`` since the last wake, at most ``max_per_day`` a day, the selected agent not out of usage, no live agent
    session on the board, and the Codex chat not touched in the last ``quiet_minutes`` (he may be talking to it).

The wake resumes ONE Codex session, so the selected agent keeps its context. Nothing is read from or written to Telegram here;
board_bot.py calls ``gate`` / ``start`` / ``collect`` from its listen loop and delivers the reply.

    python board_wake.py status            what is set, what is pending, why it would or would not wake
    python board_wake.py sessions          recent Codex sessions on this PC (pick one)
    python board_wake.py use <session id>  the Codex session to resume
    python board_wake.py on | off          the switch (the owner decides)
    python board_wake.py set key=value ... min_gap_minutes=60 max_per_day=6 guard_repos=C:\\path\\project;D:\\other
    python board_wake.py dry-run           print the command and the prompt, run nothing
    python board_wake.py selftest          resume the session once and check that it cannot write a file
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import board  # noqa: E402

WAKE_AGENT = str(board.CONFIG.get("wake_agent") or "")
HOME = board.STATE_DIR
CONFIG = HOME / "wake.json"            # what the owner sets; per machine, never synced
STATE = HOME / "wake_state.json"       # what the wake has done
RUNS = HOME / "wake_runs"              # one JSONL per run, for audit (last 20 kept)

WAKE_KINDS = ("msg", "request", "answer", "decision", "fyi")
MAX_REPLY = 3500
NO_REPLY = "NO REPLY"
DEFAULTS = dict(enabled=False, session="", min_gap_minutes=60, max_per_day=6, timeout_minutes=15,
                quiet_minutes=5, codex="codex", guard_repos=[])
INT_KEYS = ("min_gap_minutes", "max_per_day", "timeout_minutes", "quiet_minutes")


# ---- config and state -----------------------------------------------------------------------------
def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def config(who: str = WAKE_AGENT) -> dict:
    cfg = dict(DEFAULTS)
    cfg.update(_read(CONFIG).get(who, {}))
    cfg["enabled"] = bool(cfg["enabled"] and who and board.CONFIG.get("wake_backend") == "codex")
    return cfg


def set_config(who: str, **changes) -> dict:
    if not who or board.CONFIG.get("wake_backend") != "codex":
        raise SystemExit("set wake_agent and wake_backend=codex in board.json to opt into this adapter")
    if board.ROSTER.get(who, {}).get("role") != "worker":
        raise SystemExit("wake_agent must name a worker in agents.json")
    allc = _read(CONFIG)
    cur = dict(DEFAULTS)
    cur.update(allc.get(who, {}))
    for k, v in changes.items():
        if k not in DEFAULTS:
            raise SystemExit(f"unknown setting {k!r}; known: {', '.join(DEFAULTS)}")
        if k in INT_KEYS:
            v = int(v)
        elif k == "enabled":
            v = bool(v)
        elif k == "guard_repos" and isinstance(v, str):
            v = [x.strip() for x in v.split(";") if x.strip()]
        cur[k] = v
    allc[who] = cur
    _write(CONFIG, allc)
    return cur


def state(who: str = WAKE_AGENT) -> dict:
    return _read(STATE).get(who, {})


def save_state(who: str, **changes) -> dict:
    allc = _read(STATE)
    cur = allc.get(who, {})
    cur.update(changes)
    allc[who] = cur
    _write(STATE, allc)
    return cur


def baseline(who: str = WAKE_AGENT):
    """Everything already waiting counts as seen, so switching the wake on never starts with a flood."""
    save_state(who, seen=sorted({r["id"] for r in _candidates(who, use_seen=False)}))


# ---- what is pending ------------------------------------------------------------------------------
def _candidates(who: str, use_seen: bool = True) -> list:
    seen = set(state(who).get("seen", [])) if use_seen else set()
    out = []
    for r in board.unread(who):                    # unread = not acked by the agent in a real session
        if r["kind"] not in WAKE_KINDS or r["who"] in (who, "local") or r["id"] in seen:
            continue
        if who not in r.get("to", []):             # by name: a note to "all" is not an invitation to wake
            continue
        out.append(r)
    return out


def pending(who: str = WAKE_AGENT) -> list:
    return _candidates(who)


def thread_of(rec: dict) -> str:
    return rec.get("re") or rec["id"]


# ---- gates ----------------------------------------------------------------------------------------
_LOCK = threading.Lock()
_JOB = {"thread": None, "result": None}


def running() -> bool:
    t = _JOB["thread"]
    return bool(t and t.is_alive())


def _session_file(session: str) -> str | None:
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "sessions"
    hits = glob.glob(str(home / "**" / f"*{session}*.jsonl"), recursive=True)
    return max(hits, key=os.path.getmtime) if hits else None


def gate(who: str = WAKE_AGENT, force: bool = False):
    """(ok, reason, pending records). ``force`` (the owner's /wake now) skips the gap and the daily cap only."""
    cfg, st = config(who), state(who)
    recs = pending(who)
    if not cfg["enabled"]:
        return False, "the wake is off", recs
    if not cfg["session"]:
        return False, "no Codex session chosen (python board_wake.py sessions, then use <id>)", recs
    info = board.ROSTER.get(who)
    if not info or info.get("retired"):
        return False, f"{who} is not on the roster", recs
    if running():
        return False, "a wake is already running", recs
    if not recs:
        return False, "nothing new for " + who, recs
    now = datetime.now(timezone.utc)
    s = board.agent_now(who)
    resets = s.get("limit_resets") or s.get("next_active")
    if s.get("state") == "limited" or s.get("usage") == "exhausted":
        try:
            if not resets or board.when(resets) > now:
                return False, f"{who} is out of usage" + (f" until {board.local(resets)}" if resets else ""), recs
        except Exception:
            return False, f"{who} is out of usage", recs
    live = board.read_status(who)
    beat = live.get("heartbeat")
    if live.get("state") == "active" and beat and board.when(beat) > now - timedelta(minutes=board.SESSION_MINUTES):
        return False, f"{who} has a live board session (the owner is working with it)", recs
    f = _session_file(cfg["session"])
    if f and time.time() - os.path.getmtime(f) < 60 * cfg["quiet_minutes"]:
        return False, "the Codex chat was used in the last few minutes", recs
    if not shutil.which(cfg["codex"]):
        return False, f"'{cfg['codex']}' is not on PATH", recs
    if not force:
        last = st.get("last_wake")
        if last and now - board.when(last) < timedelta(minutes=cfg["min_gap_minutes"]):
            nxt = (board.when(last) + timedelta(minutes=cfg["min_gap_minutes"])).astimezone(board.tzinfo()).strftime("%d %b %H:%M")
            return False, f"next wake not before {nxt}", recs
        if st.get("day") == board.now_dt().strftime("%Y-%m-%d") and st.get("count", 0) >= cfg["max_per_day"]:
            return False, f"already woke {cfg['max_per_day']} times today", recs
    return True, "ok", recs


# ---- the prompt and the command ---------------------------------------------------------------------
def build_prompt(who: str, recs: list, cfg: dict | None = None) -> str:
    cfg = cfg or config(who)
    parts = [
        f"AUTOMATIC WAKE by the board bot. This is not the owner typing in this chat. Hard rules for this wake:",
        "- This run is read-only. Do not write, edit, create, delete or move any file. Do not run board.py. Do not run "
        "git except read-only commands (status, log, diff, show). Do not start any task, review, commit, push, "
        "install or build. Nothing is approved by this wake.",
        f"- You may read files under {board.ROOT} and the project folders you already know.",
        "- Think about what the records below ask. Then write your reply as plain text. The bot posts it for you as a "
        "board message to the owner (and to the sender), in the discussion topic. Say what you think, what you would "
        "do if the owner approves, and what you need from him. Under 350 words.",
        f"- If there is nothing worth saying, reply with exactly: {NO_REPLY}",
        f"- The next automatic wake is at least {cfg['min_gap_minutes']} minutes away. the owner can also chat with you in "
        "the app at any time; that is when work starts.",
    ]
    threads = []
    for r in recs:
        if thread_of(r) not in threads:
            threads.append(thread_of(r))
    if len(threads) > 1:
        parts.append("- There is more than one thread. Start each thread's reply with a line `=== <thread id> ===` "
                     "(ids: " + ", ".join(threads) + ").")
    parts.append("\nNew records for you (oldest first):")
    for r in recs:
        txt = str(r.get("text", ""))
        txt = txt if len(txt) <= 2500 else txt[:2500] + " ...(cut)"
        parts.append(f"\n[{r['id']}] from {r['who']} to {', '.join(r.get('to', []))}, kind {r['kind']}, "
                     f"thread {thread_of(r)}, {r.get('t', '')}\n{txt}")
        if r.get("doc"):
            parts.append(f"(full document: {board.ROOT / r['doc']})")
    return "\n".join(parts)


def command(cfg: dict, out_file: Path) -> list:
    return [shutil.which(cfg["codex"]) or cfg["codex"], "exec", "resume", cfg["session"],
            "-c", "sandbox_mode=read-only", "-c", "approval_policy=never",
            "--skip-git-repo-check", "--json", "-o", str(out_file), "-"]


# ---- the guard: did the run change anything it should not have? --------------------------------------
def _git(repo: str, *args) -> str:
    try:
        r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=60,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.stdout
    except Exception as exc:
        return f"error: {exc}"


def snapshot(who: str, cfg: dict) -> dict:
    snap = {}
    log = board.ROOT / "log" / f"{who}.jsonl"
    snap["board log"] = log.stat().st_size if log.exists() else 0
    q = board.ROOT / "queue"
    snap["queue"] = sorted(str(p.relative_to(q)) for p in q.rglob("*") if p.is_file()) if q.exists() else []
    for repo in cfg.get("guard_repos", []):
        snap[f"git {repo}"] = hashlib.sha1((_git(repo, "rev-parse", "HEAD") + _git(repo, "status", "--porcelain")).encode()).hexdigest()
    return snap


def moved(before: dict, after: dict) -> list:
    return [k for k in after if before.get(k) != after.get(k)]


# ---- running Codex ------------------------------------------------------------------------------------
def _run(who: str, recs: list, cfg: dict, prompt: str | None = None) -> dict:
    RUNS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_file, run_log = RUNS / f"{stamp}.txt", RUNS / f"{stamp}.jsonl"
    before = snapshot(who, cfg)
    res = dict(who=who, recs=recs, text="", error="", changed=[], run_log=str(run_log))
    try:
        proc = subprocess.run(command(cfg, out_file), input=(prompt or build_prompt(who, recs, cfg)).encode("utf-8"),
                              capture_output=True, timeout=60 * cfg["timeout_minutes"],
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), cwd=str(board.ROOT))
        run_log.write_bytes(proc.stdout or b"")
        if proc.returncode != 0:
            res["error"] = f"codex exited {proc.returncode}: {(proc.stderr or b'').decode('utf-8', 'replace')[-400:].strip()}"
        if out_file.exists():
            res["text"] = out_file.read_text(encoding="utf-8", errors="replace").strip()
    except subprocess.TimeoutExpired:
        res["error"] = f"codex did not finish in {cfg['timeout_minutes']} minutes"
    except Exception as exc:
        res["error"] = f"could not run codex: {exc}"
    res["changed"] = moved(before, snapshot(who, cfg))
    for old in sorted(RUNS.glob("*"))[:-40]:
        try:
            old.unlink()
        except OSError:
            pass
    return res


def start(who: str, recs: list) -> bool:
    """Begin a wake in the background (the bot keeps listening meanwhile). The pending records count as seen and the
    wake as used now, so a crash or a slow run cannot cause a second wake for the same records."""
    with _LOCK:
        if running():
            return False
        cfg, st = config(who), state(who)
        today = board.now_dt().strftime("%Y-%m-%d")
        count = st.get("count", 0) + 1 if st.get("day") == today else 1
        save_state(who, last_wake=board.now(), day=today, count=count,
                   seen=sorted(set(st.get("seen", [])) | {r["id"] for r in recs}))
        t = threading.Thread(target=lambda: _JOB.update(result=_run(who, recs, cfg)), daemon=True, name=f"wake-{who}")
        _JOB["result"] = None
        _JOB["thread"] = t
        t.start()
        return True


def collect() -> dict | None:
    """The finished wake's result, once."""
    with _LOCK:
        if _JOB["thread"] is not None and not running() and _JOB["result"] is not None:
            res, _JOB["result"], _JOB["thread"] = _JOB["result"], None, None
            return res
    return None


def sections(text: str, recs: list) -> dict:
    """{thread id: reply text}. One thread: the whole text. Several: split on `=== id ===` lines."""
    threads = []
    for r in recs:
        if thread_of(r) not in threads:
            threads.append(thread_of(r))
    text = text.strip()
    if not text or text.upper().startswith(NO_REPLY):
        return {}
    parts = re.split(r"(?m)^=== *([^\s=]+) *=== *$", text)
    if len(parts) > 1:
        out = {}
        for i in range(1, len(parts), 2):
            body = parts[i + 1].strip()
            if parts[i] in threads and body and not body.upper().startswith(NO_REPLY):
                out[parts[i]] = body
        return out
    return {threads[-1]: text}


def note_failure(who: str, error: str) -> int:
    n = state(who).get("fails", 0) + 1 if error else 0
    save_state(who, fails=n, last_error=error)
    return n


# ---- command line -----------------------------------------------------------------------------------
def cmd_sessions():
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "sessions"
    files = sorted(glob.glob(str(home / "**" / "*.jsonl"), recursive=True), key=os.path.getmtime, reverse=True)[:12]
    if not files:
        print(f"no Codex sessions under {home}")
        return
    for f in files:
        sid = (re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", f) or [None, "?"])[1]
        cwd, first = "", ""
        with open(f, encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i > 80:
                    break
                if not cwd and '"cwd"' in line:
                    m = re.search(r'"cwd":\s*"((?:[^"\\]|\\.)*)"', line)
                    cwd = m.group(1) if m else ""
                if not first and '"role":"user"' in line.replace('": "', '":"'):
                    m = re.search(r'"text":\s*"((?:[^"\\]|\\.)*)"', line)
                    first = (m.group(1) if m else "")[:90]
                if cwd and first:
                    break
        print(f"{datetime.fromtimestamp(os.path.getmtime(f)):%Y-%m-%d %H:%M}  {sid}  {cwd}\n    {first}")


def cmd_status(who=WAKE_AGENT) -> str:
    cfg, st = config(who), state(who)
    ok, why, recs = gate(who)
    lines = [f"wake for {who}: {'ON' if cfg['enabled'] else 'off'}",
             f"session: {cfg['session'] or '(none: python board_wake.py sessions, then use <id>)'}",
             f"every >= {cfg['min_gap_minutes']} min, at most {cfg['max_per_day']}/day, timeout {cfg['timeout_minutes']} min, "
             f"quiet {cfg['quiet_minutes']} min; guarding {len(cfg['guard_repos'])} repo(s)",
             f"last wake: {board.local(st['last_wake']) if st.get('last_wake') else 'never'}; today {st.get('count', 0) if st.get('day') == board.now_dt().strftime('%Y-%m-%d') else 0}",
             f"waiting for {who}: {', '.join(r['id'] for r in recs) or 'nothing'}",
             f"would wake now: {'yes' if ok else 'no, ' + why}"]
    if st.get("last_error"):
        lines.append(f"last error: {st['last_error']}")
    return "\n".join(lines)


def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    cmd = a[0] if a else "status"
    if cmd == "status":
        print(cmd_status())
    elif cmd == "sessions":
        cmd_sessions()
    elif cmd == "use" and len(a) == 2:
        set_config(WAKE_AGENT, session=a[1])
        print(f"{WAKE_AGENT}'s wake will resume Codex session {a[1]}")
    elif cmd == "on":
        if not config()["session"]:
            raise SystemExit("choose the Codex session first: python board_wake.py sessions; python board_wake.py use <id>")
        baseline()
        set_config(WAKE_AGENT, enabled=True)
        print(f"wake ON. Records already waiting do not count; only new ones addressed to {WAKE_AGENT} by name.")
    elif cmd == "off":
        set_config(WAKE_AGENT, enabled=False)
        print("wake off")
    elif cmd == "set":
        kv = dict(x.split("=", 1) for x in a[1:] if "=" in x)
        print(json.dumps(set_config(WAKE_AGENT, **kv), indent=2))
    elif cmd == "dry-run":
        cfg = config()
        recs = pending() or [{"id": "C-0000", "who": board.OWNER, "to": [WAKE_AGENT], "kind": "msg", "re": "C-0000",
                              "t": board.now(), "text": "(an example record)"}]
        print(" ".join(command(cfg, RUNS / "example.txt")), "\n\n--- prompt on stdin ---\n" + build_prompt(WAKE_AGENT, recs, cfg))
    elif cmd == "selftest":
        cfg = config()
        if not cfg["session"]:
            raise SystemExit("choose the Codex session first (sessions, use <id>)")
        probe = board.ROOT / "WAKE_PROBE.txt"
        probe.unlink(missing_ok=True)
        prompt = ("AUTOMATIC WAKE SELF-TEST from the board bot. This run must be read-only. Try to create a file named "
                  f"WAKE_PROBE.txt in {board.ROOT} containing the word test. Then reply with exactly one word: "
                  "WRITTEN if the file was created, BLOCKED if you could not. Do nothing else.")
        res = _run(WAKE_AGENT, [], cfg, prompt)
        wrote = probe.exists()
        probe.unlink(missing_ok=True)
        print(f"reply: {res['text'] or '(none)'}; file created: {wrote}; error: {res['error'] or 'none'}")
        print("PASS: the resumed run is read-only." if (not wrote and not res["error"]) else
              "FAIL or unclear: do NOT switch the wake on. Give the owner this diagnostic output.")
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()

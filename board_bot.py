#!/usr/bin/env python3
"""Optional notifications and Telegram transport for the configured board helper.

Jobs (run by hand or from Windows Task Scheduler):

    python board_bot.py summary          # write summaries/summary_<date>.md and post a note to the owner
    python board_bot.py remind           # post reminders: unanswered requests, stale agents, held locks
    python board_bot.py watch LOGFILE    # report a crash (a Python traceback) in a run's log
    python board_bot.py all --log LOGFILE

What the model does and does not do:
- It only WRITES TEXT: the summary, and a one-paragraph explanation of a crash. Reminders and crash
  detection are plain code. The script, not the model, reads the board and writes the files.
- Every record id (C-0045, T-C01, Q-C01) and every number in the model's text is checked against the
  input. If anything is not there, the summary is saved with a warning at the top listing what could
  not be found.
- Through board.py the local helper may only post messages (not decisions), keep its own register and
  read. It cannot approve, lock git, apply changesets or commit.

Settings (environment variables): BOARD_MODEL (optional; no model is selected by default),
BOARD_NUM_THREAD (18), BOARD_NUM_CTX (8192), OLLAMA_URL (http://localhost:11434), BOARD_REPO
(optional repository path), BOARD_BOT_DRY=1 (no model call; a placeholder for testing).
Without a model, summaries include the supplied records. Standard library only.

Notifications to the phone (optional, either or both):
- ntfy push: install the ntfy app, subscribe to a hard-to-guess topic, then  setx NTFY_TOPIC <topic>
- Telegram (two-way): create a bot with @BotFather; set TELEGRAM_TOKEN and TELEGRAM_OWNER_ID.
  Summaries, reminders and crash reports arrive in that chat; open requests to the owner come with
  Yes / No / Hold buttons. "python board_bot.py listen" records taps and texts on the board as the owner
  (answers, notes, or decisions when a text starts with "decide:"). Commands: /summary /status /requests.
- Gmail: with an app password (Google account, 2-step verification on),  setx SMTP_USER <gmail address>,
  setx SMTP_APP_PASSWORD <app password>, setx NOTIFY_EMAIL <where to send>
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
HERE = Path(os.environ.get("TEAM_BOARD", TOOLS)).expanduser().resolve()
os.environ.setdefault("TEAM_BOARD", str(HERE))
sys.path.insert(0, str(TOOLS))
import board  # noqa: E402
import board_wake as wake  # noqa: E402

OWNER, BOT, PROJECT = board.OWNER, board.BOT, board.PROJECT
MODEL = os.environ.get("BOARD_MODEL", str(board.CONFIG.get("summary_model") or ""))
#: Passed with every call, so no custom Modelfile is needed (75 % of a 24-thread CPU; 8K context).
OPTIONS = {"temperature": 0.2, "num_ctx": int(os.environ.get("BOARD_NUM_CTX", 8192)),
           "num_thread": int(os.environ.get("BOARD_NUM_THREAD", 18))}
OLLAMA = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")
REPO_SETTING = (os.environ.get("BOARD_REPO")
                or board.board_config.load_local(HERE).get("repository") or board.CONFIG.get("repository"))
REPO = Path(REPO_SETTING).expanduser() if REPO_SETTING else None
DRY = os.environ.get("BOARD_BOT_DRY") == "1"
STALE_REQUEST_H = 24
STALE_LOCK_H = 6

SYSTEM = (f"You summarise {PROJECT} for its owner, {OWNER}, from supplied board records. "
          "Use only facts in the input. Never invent numbers, dates, ids or results. "
          "Copy record ids exactly. If something is absent, say so. "
          "Write plain, concise summaries without adding opinions or instructions.")


# ---- model ------------------------------------------------------------------------------------------
def ask(prompt: str, max_words: int = 400) -> str:
    if DRY:
        return "(dry run: no model call)"
    if not MODEL:
        return "No summary model configured. Board records follow.\n\n" + prompt
    body = json.dumps({"model": MODEL, "stream": False, "options": OPTIONS,
                       "messages": [{"role": "system", "content": SYSTEM},
                                    {"role": "user", "content": prompt + f"\n\nAt most {max_words} words."}]})
    req = urllib.request.Request(f"{OLLAMA}/api/chat", data=body.encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            text = json.loads(r.read())["message"]["content"]
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise SystemExit(f"Ollama refused the request ({exc.code}): {detail}\n"
                         f"Models installed: {', '.join(installed()) or 'none'}. Set BOARD_MODEL to one "
                         f"of them (setx BOARD_MODEL <name>, then a new terminal) or 'ollama pull {MODEL}'.")
    except urllib.error.URLError as exc:
        raise SystemExit(f"Ollama is not reachable at {OLLAMA} ({exc.reason}). Start the Ollama app.")
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()     # drop any thinking block


def installed() -> list:
    try:
        with urllib.request.urlopen(f"{OLLAMA}/api/tags", timeout=10) as r:
            return [m["name"] for m in json.loads(r.read()).get("models", [])]
    except Exception:
        return []


def unsupported(text: str, source: str) -> list:
    """Ids and numbers in ``text`` that do not appear in ``source``."""
    found = set(re.findall(r"\b[A-Z]-\d{4}\b|\b[TQ]-[A-Z]\d+\b", text))
    found |= {n for n in re.findall(r"(?<![\w.])\d+(?:\.\d+)?(?:e-?\d+)?", text) if len(n.strip("0.")) > 1}
    return sorted(x for x in found if x not in source)


# ---- board input ------------------------------------------------------------------------------------
def last_summary_time():
    files = sorted((HERE / "summaries").glob("summary_*.md"))
    if not files:
        return datetime.now(timezone.utc) - timedelta(days=2)
    return datetime.fromtimestamp(files[-1].stat().st_mtime, timezone.utc)


def git_lines(since):
    if REPO is None:
        return ["(no project repository configured)"]
    path = REPO / ".git" / "logs" / "HEAD"
    if not path.exists():
        return ["(commit history not found)"]
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"(\w{40}) (\w{40}) .*?> (\d+) [+-]\d{4}\t(.*)", line)
        if m and datetime.fromtimestamp(int(m.group(3)), timezone.utc) >= since:
            out.append(f"{m.group(2)[:8]} {datetime.fromtimestamp(int(m.group(3))).strftime('%Y-%m-%d %H:%M')} {m.group(4)}")
    return out or ["(no commits since the last summary)"]


def short(r: dict) -> str:
    fields = {k: v for k, v in r.items() if k not in ("prev", "hash", "machine", "who", "id", "t", "kind")}
    text = "; ".join(f"{k}: {v}" for k, v in fields.items())
    return f"{r['id']} {board.local(r['t'])} {r['who']} [{r['kind']}] {text[:400]}"


def board_input(since) -> str:
    recs = [r for r in board.all_records() if board.when(r["t"]) >= since][-80:]
    tasks = [t for t in board.tasks().values() if t.get("status") not in ("done", "dropped")]
    notes = (HERE / board.OWNER_NOTES).read_text(encoding="utf-8") if (HERE / board.OWNER_NOTES).exists() else ""
    notes = notes.rsplit("===== NOTES START HERE =====", 1)[-1].strip()[:3000]
    parts = ["## Who is where"] + [board.presence(w) for w in board.WHO]
    parts += ["## the owner's notes (newest first)", notes or "(none)"]
    parts += ["## Records since the last summary"] + [short(r) for r in recs]
    parts += ["## Open requests"] + [short(r) for r in board.open_requests()]
    parts += ["## Open tasks"] + [f"{t['task']} | {t.get('title', '')} | owner {t.get('owner', '')} | "
                                  f"{t.get('status', '')} | after {t.get('after', '') or t.get('blocked_on', '')} | "
                                  f"due {t.get('due', '')}" for t in tasks]
    probs = [p for p in board.problem_board().values() if p.get("state") not in ("closed", "declined")]
    parts += ["## Problems with how we work (not closed)"] + [
        f"{p['problem']} | {p.get('state', '')} | {'URGENT | ' if p.get('urgent') else ''}{p.get('title', '')} | "
        f"fix: {p.get('fix', '')}" for p in probs]
    parts += ["## Commits since the last summary"] + git_lines(since)
    return "\n".join(parts)


def post(*args):
    board.main(["post", "--as", BOT, *args])


# ---- notifications to the phone ---------------------------------------------------------------------
def notify(title: str, body: str, urgent: bool = False):
    """Phone push through ntfy (NTFY_TOPIC) and/or email through Gmail (SMTP_USER, SMTP_APP_PASSWORD,
    NOTIFY_EMAIL). Whatever is not configured is skipped; a failure is printed, never fatal."""
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        try:
            server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
            req = urllib.request.Request(f"{server}/{topic}", data=body[:3800].encode("utf-8"), headers={
                "Title": title.encode("ascii", "replace").decode(), "Priority": "high" if urgent else "default",
                "Tags": "warning" if urgent else "memo"})
            urllib.request.urlopen(req, timeout=20).read()
            print("ntfy: sent")
        except Exception as exc:
            print(f"ntfy failed: {exc}")
    user, password, to = (os.environ.get(k) for k in ("SMTP_USER", "SMTP_APP_PASSWORD", "NOTIFY_EMAIL"))
    if user and password and to:
        try:
            import smtplib
            from email.message import EmailMessage
            msg = EmailMessage()
            msg["Subject"], msg["From"], msg["To"] = title, user, to
            msg.set_content(body)
            host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
            with smtplib.SMTP_SSL(host, int(os.environ.get("SMTP_PORT", 465)), timeout=30) as smtp:
                smtp.login(user, password)
                smtp.send_message(msg)
            print("email: sent")
        except Exception as exc:
            print(f"email failed: {exc}")


# ---- Telegram: summaries to the phone, answers back to the board ----------------------------------
# The token stays in the TELEGRAM_TOKEN environment variable and the chat id in a file in the user's
# home folder (not on OneDrive). Only that one chat is answered; everything else is ignored.
STATE = board.STATE_DIR / "telegram.json"


def _tg_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _tg_save(st: dict):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(st), encoding="utf-8")
    os.replace(temporary, STATE)


def tg(method: str, **params):
    token = os.environ.get("TELEGRAM_TOKEN")
    if not token:
        return None
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                 data=json.dumps(params).encode(), headers={"Content-Type": "application/json"})
    timeout = int(params.get("timeout", 0)) + 30
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read()).get("result")


def tg_chat():
    st = _tg_state()
    owner_id = os.environ.get("TELEGRAM_OWNER_ID")
    if owner_id:
        if not owner_id.isdecimal() or int(owner_id) <= 0:
            raise SystemExit("TELEGRAM_OWNER_ID must be the owner's positive numeric Telegram user id")
        chat = int(owner_id)
        if st.get("chat_id") != chat:
            st["chat_id"] = chat
            _tg_save(st)
        return chat
    if st.get("chat_id"):
        return st["chat_id"]
    # Never grant owner authority to whichever stranger messages the bot first.
    return None


def esc(text) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def md_to_html(text: str) -> str:
    """The model's markdown as Telegram HTML: headings and **bold** in bold, bullets as dots."""
    out = []
    for line in esc(text).splitlines():
        m = re.match(r"\s*#{1,6}\s*(.+)", line)
        if m:
            out += ["", f"<b>{m.group(1).strip()}</b>"]
            continue
        line = re.sub(r"^\s*[-*]\s+", "• ", line)
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", line)
        line = re.sub(r"`([^`]+)`", r"<code>\1</code>", line)
        out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def nice_time(iso: str) -> str:
    try:
        return board.when(iso).astimezone(board.tzinfo()).strftime("%a %d %b %H:%M")
    except Exception:
        return str(iso)


def status_card() -> str:
    icon = {"active": "🟢", "idle": "⚪", "limited": "⛔", "offline": "⚫"}
    lines = ["<b>Who is where</b>"]
    for w in board.active_agents():
        st = dict(board.read_status(w))
        relay = board._relayed_status(w, st)
        if relay:
            st.update({k: relay.get(k, "") for k in ("state", "limit_resets", "next_active")})
            if st["state"] == "limited":
                st["usage"] = "exhausted"
        state = st.get("state", "offline")
        task = st.get("task")
        title = (board.tasks().get(task) or {}).get("title", "") if task else ""
        if title:
            task = f"{task} {esc(title)[:50]}"
        bits = [x for x in (task, f"usage {st['usage']}" if st.get("usage") else "") if x]
        line = f"{icon.get(state, '⚫')} <b>{w.capitalize()}</b> {state}" + (" · " + " · ".join(bits) if bits else "")
        extra = []
        if st.get("limit_resets"):
            extra.append(f"back {nice_time(st['limit_resets'])}")
        elif st.get("next_active"):
            extra.append(f"next {esc(st['next_active'])[:30]}")
        if st.get("locks"):
            extra.append("⚠ holds " + ", ".join(st["locks"]))
        lines.append(line + (f"\n     <i>{' · '.join(extra)}</i>" if extra else ""))
    return "\n".join(lines)


def tg_send(text: str, buttons=None, html=True, chat=None, thread=None):
    """Send to the owner's chat, or to ``chat``/``thread`` (a topic of the discussion group)."""
    chat = chat or (tg_chat() if os.environ.get("TELEGRAM_TOKEN") else None)
    if not chat:
        return
    chunks, cur = [], ""
    for line in text.splitlines(keepends=True):         # split on lines so no HTML tag is cut
        if len(cur) + len(line) > 3800 and cur:
            chunks.append(cur)
            cur = ""
        cur += line
    chunks.append(cur)
    try:
        for i, chunk in enumerate(chunks):
            part = {"chat_id": chat, "text": chunk, "disable_web_page_preview": True}
            if thread:
                part["message_thread_id"] = thread
            if html:
                part["parse_mode"] = "HTML"
            if buttons and i == len(chunks) - 1:
                part["reply_markup"] = {"inline_keyboard": buttons}
            tg("sendMessage", **part)
        print("telegram: sent")
    except Exception as exc:
        print(f"telegram failed: {exc}")


def _short(text, n=300) -> str:
    text = str(text or "")
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + " …"


def reasons_block(rec: dict) -> str:
    """Why yes / why no, as the agents wrote them (every request to the owner carries both)."""
    if not (rec.get("why_yes") or rec.get("why_no")):
        return ""
    return (f"\n\n<b>Why yes:</b> {esc(_short(rec.get('why_yes')))}"
            f"\n<b>Why no:</b> {esc(_short(rec.get('why_no')))}")


def tg_document(rel: str, caption: str = "", chat=None, thread=None) -> bool:
    """Send a file from the board folder (multipart upload; standard library only)."""
    token, chat = os.environ.get("TELEGRAM_TOKEN"), chat or tg_chat()
    path = Path(board.ROOT) / rel
    if not (token and chat and path.is_file()):
        return False
    boundary = "----boardbot" + uuid.uuid4().hex
    fields = {"chat_id": str(chat), "caption": caption[:1000]}
    if thread:
        fields["message_thread_id"] = str(thread)
    body = b""
    for k, v in fields.items():
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{path.name}\"\r\n"
             "Content-Type: application/octet-stream\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendDocument", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=60):
            return True
    except Exception as exc:
        print(f"telegram document failed: {exc}")
        return False


def _send_doc_once(rec: dict, caption: str):
    rel = rec.get("doc")
    if not rel:
        return
    st = _tg_state()
    done = set(st.get("docs_sent", []))
    if rec["id"] in done or not tg_document(rel, caption):
        return
    done.add(rec["id"])
    st = _tg_state()
    st["docs_sent"] = sorted(done)
    _tg_save(st)


def tg_requests():
    """One message per open request addressed to the owner, with answer buttons."""
    for r in board.open_requests():
        if OWNER in r.get("to", []):
            body = esc(_short(r.get("text", ""), 500))
            body += reasons_block(r)
            if r.get("doc"):
                body += "\n\n<i>The full detail is in the attached document.</i>"
            body += "\n\n<i>Reply to this message to answer in your own words (part a yes, part b no, extra ideas).</i>"
            task = f" · {esc(r['task'])}" if r.get("task") else ""
            tg_send(f"❓ <b>{r['id']}</b> · from {r['who'].capitalize()}{task}\n\n{body}",
                    [[{"text": t, "callback_data": f"ans|{r['id']}|{t.lower()}"} for t in ("Yes", "No", "Hold")],
                     [{"text": "Discuss (talk it through)", "callback_data": f"ans|{r['id']}|discuss"}]])
            _send_doc_once(r, f"{r['id']}: the full request, with the reasons for and against")


def problem_card(p: dict) -> str:
    icon = "🚨" if p.get("urgent") else ("🐞" if p.get("bug") else "🛠")
    owners = f" · for {esc(', '.join(p['for']))}" if p.get("for") else ""
    text = (f"{icon} <b>{p['problem']}</b> · {esc(p.get('title', ''))}\n"
            f"<i>from {p['raised_by'].capitalize()} · {esc(p.get('impact', 'other'))}{owners} · {p.get('state', '')}</i>\n\n"
            f"{esc(p.get('what', ''))}")
    if p.get("fix"):
        text += f"\n\n<b>Proposed fix:</b> {esc(p['fix'])}"
    return text + reasons_block(p)


def problem_buttons(pid: str):
    return [[{"text": "Approve fix", "callback_data": f"prob|{pid}|approve"},
             {"text": "Decline", "callback_data": f"prob|{pid}|decline"},
             {"text": "Later", "callback_data": f"prob|{pid}|hold"}]]


def tg_problems(only_open=True):
    """One message per problem waiting for the owner (open), or every problem not closed."""
    shown = 0
    for p in board.problem_board().values():
        state = p.get("state")
        if state == "open" or (not only_open and state not in ("closed", "declined")):
            tg_send(problem_card(p), problem_buttons(p["problem"]) if state == "open" else None)
            shown += 1
    return shown


def job_problems():
    """An urgent problem goes to the phone (Telegram, plus ntfy/email if set up) as soon as it appears."""
    st = _tg_state()
    sent = set(st.get("problems_sent", []))
    fresh = [p for p in board.problem_board().values()
             if p.get("urgent") and p.get("state") == "open" and p["problem"] not in sent]
    for p in fresh:
        tg_send(problem_card(p), problem_buttons(p["problem"]))
        notify(f"URGENT: board problem {p['problem']}",
               f"{p.get('title', '')}\n\n{p.get('what', '')}\n\nProposed fix: {p.get('fix', '')}", urgent=True)
        sent.add(p["problem"])
    if fresh:
        st = _tg_state()
        st["problems_sent"] = sorted(sent)
        _tg_save(st)


def as_owner(*args):
    board.main(["post", "--as", OWNER, *args])


# ---- discussion topics: one topic per "Discuss", in a Telegram group with Topics on -------------------------
# Agents do not read Telegram. A topic is a window onto board records: what the owner writes there is posted to the
# board as a message to the agents taking part (re = the request), and what those agents post to the board with
# --re <request> appears in the topic. Agents answer when their session next runs, so it is asynchronous.
def _group() -> int | None:
    return _tg_state().get("group_id")


def open_topic(rid: str, sender: str):
    """Create (or reuse) the topic for request ``rid`` and put the request in it."""
    group = _group()
    if not group:
        tg_send("Discuss is recorded. No discussion group is set up yet: add the bot to a group with Topics on and "
                "send /setgroup there. Until then talk it through in the chat with the agent.")
        return
    st = _tg_state()
    topics = st.setdefault("topics", {})
    if rid not in topics:
        rec = next((r for r in board.all_records() if r["id"] == rid), {})
        res = tg("createForumTopic", chat_id=group, name=f"{rid} · {_short(rec.get('text', ''), 60)}"[:120])
        topics[rid] = {"thread": res["message_thread_id"], "with": [sender] if sender in board.ROSTER else [w for w in board.active_agents() if board.ROSTER[w].get("role") == "worker"]}
        _tg_save(st)
        tg_send(f"<b>{rid}</b> · from {esc(sender)}\n\n{esc(_short(rec.get('text', ''), 1500))}{reasons_block(rec)}"
                "\n\n<i>Write here; it goes to the board for "
                f"{esc(', '.join(topics[rid]['with']))}. Start a message with 'to <roster ids>:' to bring others in. "
                "/answer yes ... settles the request and closes the topic; /close closes it without an answer.</i>",
                chat=group, thread=topics[rid]["thread"])
        if rec.get("doc"):
            tg_document(rec["doc"], f"{rid}: the full request", chat=group, thread=topics[rid]["thread"])
    tg_send(f"Topic opened in the discussion group for <b>{rid}</b>.")


def group_message(msg: dict, chat: int):
    """A message in the discussion group: only the owner's, only in a topic we opened, only with the bot linked."""
    text = (msg.get("text") or "").strip()
    if not text or (msg.get("from") or {}).get("id") != chat:      # the owner's private chat id is his user id
        return
    st = _tg_state()
    if text.split("@")[0] == "/setgroup":
        st["group_id"] = msg["chat"]["id"]
        _tg_save(st)
        tg("sendMessage", chat_id=msg["chat"]["id"], message_thread_id=msg.get("message_thread_id"),
           text="This group is now the discussion group: 'Discuss' on a request opens a topic here.")
        return
    thread = msg.get("message_thread_id")
    if msg["chat"]["id"] != st.get("group_id") or not thread:
        return
    rid = next((k for k, v in st.get("topics", {}).items() if v["thread"] == thread), None)
    if not rid:
        return
    entry = st["topics"][rid]
    sender = next((r["who"] for r in board.all_records() if r["id"] == rid), "all")
    reply = lambda t: tg_send(t, chat=msg["chat"]["id"], thread=thread)
    if text.split()[0].split("@")[0] in ("/close", "/answer"):
        if text.startswith("/answer") and len(text.split(None, 1)) > 1:
            as_owner("--to", sender, "--kind", "answer", "--re", rid, f"{text.split(None, 1)[1]} (from the discussion topic)")
        try:
            tg("closeForumTopic", chat_id=msg["chat"]["id"], message_thread_id=thread)
        except Exception as exc:
            print(f"close topic failed: {exc}")
        st = _tg_state()
        st.get("topics", {}).pop(rid, None)
        _tg_save(st)
        return
    m = re.match(r"(?i)to\s+([a-z0-9_, -]+?)\s*:\s*(.+)", text, re.S)
    if m:
        names = [n.strip().lower() for n in m.group(1).replace(" and ", ",").split(",") if n.strip()]
        bad = [n for n in names if n not in board.ROSTER]
        if bad:
            reply(f"Not on the roster: {esc(', '.join(bad))}. Nothing posted.")
            return
        entry["with"] = sorted(set(entry["with"]) | set(names))
        st["topics"][rid] = entry
        _tg_save(st)
        text = m.group(2)
    as_owner("--to", ",".join(entry["with"]), "--kind", "msg", "--re", rid, f"{text} (the owner, in the discussion topic for {rid})")
    reply(f"Posted to the board for {esc(', '.join(entry['with']))}.")


def job_topics():
    """Show in each open topic what agents posted to the board about its request."""
    st = _tg_state()
    group, topics = st.get("group_id"), st.get("topics", {})
    if not (group and topics):
        return
    seen = set(st.get("mirrored", []))
    fresh = []
    for rec in board.all_records():
        rid = rec.get("re")
        if rid in topics and rec["who"] != OWNER and rec["id"] not in seen and rec["kind"] in ("msg", "answer", "fyi", "request"):
            tg_send(f"<b>{esc(rec['who'])}</b> ({rec['id']}):\n{esc(_short(rec.get('text', ''), 3500))}"
                    f"{reasons_block(rec) if rec['kind'] == 'request' else ''}",
                    chat=group, thread=topics[rid]["thread"])
            fresh.append(rec["id"])
    if fresh:
        st = _tg_state()
        st["mirrored"] = sorted(seen | set(fresh))
        _tg_save(st)


# ---- the configured wake agent's wake: think and write in the topic, never act (board_wake.py has the rules and the guard) ------------
def deliver_wake(res: dict):
    who, recs = res["who"], res["recs"]
    fails = wake.note_failure(who, res["error"])
    if res["changed"]:
        wake.set_config(who, enabled=False)
        tg_send(f"🛑 <b>{esc(who)}'s wake is switched off.</b> The automatic run changed: {esc(', '.join(res['changed']))}. "
                "A wake may only think and write. Nothing was undone. What it ran is in "
                f"{esc(res['run_log'])}. Look, then /wake on.")
    if res["error"]:
        off = fails >= 3
        if off:
            wake.set_config(who, enabled=False)
        tg_send(f"⚠ The {esc(who)} wake failed ({fails} in a row): {esc(res['error'])}" + (" Switched off after 3 failures." if off else ""))
        return
    replies = wake.sections(res["text"], recs)
    if not replies:
        print(f"wake: {who} had nothing to say for {', '.join(r['id'] for r in recs)}")
        return
    for thread, text in replies.items():
        senders = sorted({r["who"] for r in recs if wake.thread_of(r) == thread and r["who"] not in (OWNER, BOT, who)})
        body = text if len(text) <= wake.MAX_REPLY else text[:wake.MAX_REPLY] + "\n(cut; the whole reply is in the wake log)"
        topics = _tg_state().get("topics", {})
        if _group() and thread not in topics:
            open_topic(thread, who)
        entry = _tg_state()
        if thread in entry.get("topics", {}):
            entry["topics"][thread]["with"] = sorted(set(entry["topics"][thread]["with"]) | set(senders) | {who})
            _tg_save(entry)
        post("--to", ",".join([OWNER] + senders), "--kind", "msg", "--re", thread,
             f"[{who} · auto-wake · thinking only, nothing was started or changed]\n{body}")
        if thread not in _tg_state().get("topics", {}):          # no topic to mirror into: tell the owner directly
            tg_send(f"<b>{esc(who)}</b> (auto-wake, thinking only) · {esc(thread)}:\n{esc(body)}")


def job_wake():
    if not wake.WAKE_AGENT:
        return
    res = wake.collect()
    if res:
        deliver_wake(res)
    ok, why, recs = wake.gate(wake.WAKE_AGENT)
    if ok and wake.start(wake.WAKE_AGENT, recs):
        print(f"wake: {wake.WAKE_AGENT} woken for {', '.join(r['id'] for r in recs)}")


def wake_command(text: str):
    if not wake.WAKE_AGENT or board.CONFIG.get("wake_backend") != "codex":
        tg_send("No wake adapter is configured. Agents can read the board from their own sessions.")
        return
    arg = (text.split() + ["status"])[1].lower()
    if arg == "on":
        if not wake.config()["session"]:
            tg_send("Choose the Codex session first, on the PC: <code>python board_wake.py sessions</code> then "
                    "<code>python board_wake.py use &lt;id&gt;</code>.")
            return
        wake.baseline()
        wake.set_config(wake.WAKE_AGENT, enabled=True)
        tg_send("Wake <b>on</b>. the configured wake agent is woken (thinking only, read-only) when something addressed to it by name is new, "
                "at most once an hour. It writes in the topic; it never starts work. /wake off switches it off.")
    elif arg == "off":
        wake.set_config(wake.WAKE_AGENT, enabled=False)
        tg_send("Wake <b>off</b>.")
    elif arg == "now":
        ok, why, recs = wake.gate(wake.WAKE_AGENT, force=True)
        if ok and wake.start(wake.WAKE_AGENT, recs):
            tg_send(f"Waking {esc(wake.WAKE_AGENT)} to think about " + esc(", ".join(r["id"] for r in recs)) + ". The reply comes in its topic.")
        else:
            tg_send(f"Not waking {esc(wake.WAKE_AGENT)}: {esc(why)}")
    else:
        tg_send("<pre>" + esc(wake.cmd_status()) + "</pre>")


_BOT_URL = re.compile(r"bot\d+:[A-Za-z0-9_-]+")


def clean(text, limit: int = 200) -> str:
    """Diagnostic text safe to log or send: no bot token (also inside an API URL), at most ``limit`` characters."""
    text = str(text)
    token = os.environ.get("TELEGRAM_TOKEN")
    if token:
        text = text.replace(token, "<token>")
    return _BOT_URL.sub("bot<token>", text)[:limit]


def tg_error(exc: BaseException, limit: int = 200) -> str:
    """A short, token-free description of a failure (with Telegram's own reason for an HTTP error)."""
    text = f"{type(exc).__name__}: {exc}"
    if isinstance(exc, urllib.error.HTTPError):
        try:
            text += " " + json.loads(exc.read(2000) or b"{}").get("description", "")
        except Exception:
            pass
    return clean(text, limit)


def tg_ack(callback_id: str, text: str = "") -> bool:
    """Acknowledge a button press. Never raises: a refused, expired or failed acknowledgement is only logged.

    Telegram refuses an acknowledgement sent too long after the press (HTTP 400), so it is sent before any
    slow work, and its failure says nothing about whether the decision was recorded.
    """
    try:
        tg("answerCallbackQuery", callback_query_id=callback_id, text=text)
        return True
    except Exception as exc:
        print(f"telegram: acknowledgement failed ({tg_error(exc)}); continuing")
        return False


def _safe_send(text: str):
    try:
        tg_send(text)
    except Exception as exc:
        print(f"telegram: report not sent ({tg_error(exc)})")


_BATCH: dict = {"on": False}
BATCH_POLLS, BATCH_WAIT_S = 3, 1      # up to 3 more one-second polls to gather a burst of presses


def _is_decision(update: dict) -> bool:
    data = ((update.get("callback_query") or {}).get("data") or "") + "||"
    kind, rid, choice = data.split("|")[:3]
    return (kind == "prob" and bool(re.fullmatch(r"PB-[A-Z]\d{2,}", rid)) and choice in ("approve", "decline")) or \
           (kind == "ans" and bool(re.fullmatch(r"[A-Z]-\d{4}", rid)) and choice in ("yes", "no", "hold", "discuss"))


def _reply(text: str):
    """A press confirmation: collected while a batch is open, sent at once otherwise."""
    if _BATCH.get("on"):
        _BATCH["lines"].append(text)
    else:
        _safe_send(text)


BATCH_MSG_CHARS, BATCH_LINE_CHARS = 3500, 1000     # Telegram allows 4096 per message; tg_send splits at 3800
BATCH_FOOTER_CHARS = 24                             # "\n<i>(n/N)</i>" for up to 99999 parts


_TAG = re.compile(r"<(/?)(b|i|code)>")


def _cut_html(line: str, limit: int) -> str:
    """Shorten a Telegram-HTML line to at most `limit` characters, ending with an ellipsis, without leaving a
    broken tag or entity: open <b>, <i> and <code> tags are closed innermost first, and the closers count
    toward the limit. Only these three tags (the ones this bot writes) are tracked."""
    if len(line) <= limit:
        return line
    keep = limit - 1                                   # room for the ellipsis
    while keep > 0:
        cut = re.sub(r"&[#A-Za-z0-9]*$", "", re.sub(r"<[^>]*$", "", line[:keep]))
        stack = []
        for m in _TAG.finditer(cut):
            if not m.group(1):
                stack.append(m.group(2))
            elif stack and stack[-1] == m.group(2):
                stack.pop()
        closers = "".join(f"</{t}>" for t in reversed(stack))
        if len(cut) + len(closers) + 1 <= limit:
            return cut + "…" + closers
        keep -= len(cut) + len(closers) + 1 - limit
    return "…"


def _batch_messages(lines: list) -> list:
    """The batch confirmations as ordered messages: every status line exactly once, in order, none cut across two
    messages, each sent message (footer included) at most BATCH_MSG_CHARS. A line longer than BATCH_LINE_CHARS is
    shortened with _cut_html."""
    out, cur = [], ""
    for line in lines:
        line = _cut_html(line, BATCH_LINE_CHARS)
        if cur and len(cur) + 1 + len(line) > BATCH_MSG_CHARS - BATCH_FOOTER_CHARS:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur:
        out.append(cur)
    return out


def _batched_auto_sync(stage: str, required: bool = False):
    """board._auto_sync while a batch is open: the pull already happened; a required write after a refused pull is
    refused with the same message; the push is deferred to the end of the batch."""
    if stage == "before":
        if required and _BATCH.get("refusal"):
            raise SystemExit(_BATCH["refusal"])
        return
    _BATCH["push"] = True


def handle_batch(updates: list, chat: int):
    """Record a batch of updates with one pull and one push. Updates are handled in order, as before."""
    saved = (board._auto_sync, board.write_start_here, board.write_new_chat_prompt)
    try:
        fresh, refusal = saved[0]("before", required=True), None
    except SystemExit as exc:
        fresh, refusal = False, str(exc)
    _BATCH.update(on=True, lines=[], fresh=fresh, refusal=refusal, push=False)
    board._auto_sync = _batched_auto_sync
    board.write_start_here = lambda *a, **k: None
    board.write_new_chat_prompt = lambda *a, **k: None
    try:
        for u in updates:
            st = _tg_state()
            st["offset"] = u["update_id"] + 1
            _tg_save(st)
            try:
                tg_handle(u, chat)
            except SystemExit as exc:
                _reply(f"⚠ Not recorded: {esc(clean(exc, 300))}")
            except Exception as exc:
                print(f"update {u.get('update_id')} failed: {tg_error(exc)}")
                _reply(f"⚠ Could not handle that ({esc(type(exc).__name__)}); the bot keeps listening.")
    finally:
        board._auto_sync, board.write_start_here, board.write_new_chat_prompt = saved
        lines, pushed, _BATCH["on"] = _BATCH.get("lines", []), _BATCH.get("push"), False
        if pushed:
            for name, fn in (("START_HERE.md", board.write_start_here), ("NEW_CHAT_PROMPT.md", board.write_new_chat_prompt)):
                try:
                    fn()
                except Exception as exc:
                    print(f"note: {name} not rewritten after a batch ({exc})")
            try:
                if not board._auto_sync("after"):
                    lines.append("⚠ Some board changes may be waiting for the next sync.")
            except (SystemExit, Exception) as exc:
                lines.append(f"⚠ The board could not be pushed after these presses ({esc(type(exc).__name__)}); "
                             "they are recorded on this PC and go up with the next sync.")
        parts = _batch_messages(lines)
        for n, part in enumerate(parts, 1):           # each part sent on its own: one failure loses no other part
            _safe_send(part + (f"\n<i>({n}/{len(parts)})</i>" if len(parts) > 1 else ""))


def handle_single(u: dict, chat: int):
    """The original one-update path."""
    st = _tg_state()
    st["offset"] = u["update_id"] + 1
    _tg_save(st)
    try:
        tg_handle(u, chat)
    except SystemExit as exc:                          # a refusal from board.py
        _safe_send(f"⚠ Not recorded: {esc(clean(exc, 300))}")
    except Exception as exc:                           # any other failure: report it and keep polling
        print(f"update {u.get('update_id')} failed: {tg_error(exc)}")
        _safe_send(f"⚠ Could not handle that ({esc(type(exc).__name__)}); the bot keeps listening.")


def dispatch(updates: list, chat: int):
    """Handle one poll's updates. If it holds a decision press, gather the rest of a burst; two or more decision
    presses go through handle_batch, anything else through the original path one update at a time."""
    updates = list(updates)
    if any(_is_decision(u) for u in updates):
        first = updates[0]["update_id"]                # re-poll from the first update so Telegram confirms
        for _ in range(BATCH_POLLS):                   # nothing before it has been handled (as the main loop does)
            try:
                got = tg("getUpdates", offset=first, timeout=BATCH_WAIT_S) or []
            except Exception as exc:
                print(f"telegram poll failed while gathering presses: {tg_error(exc)}")
                break
            more = [u for u in got if u["update_id"] > updates[-1]["update_id"]]
            if not more:
                break
            updates += more
    presses = [u for u in updates if _is_decision(u)
               and (u.get("callback_query") or {}).get("message", {}).get("chat", {}).get("id") == chat]
    if len(presses) < 2:
        for u in updates:
            handle_single(u, chat)
        return "single"
    for u in presses:                                  # acknowledge every press at once, before any sync
        u["callback_query"]["_acked"] = tg_ack(u["callback_query"]["id"], "Recording...")
    handle_batch(updates, chat)
    return "batch"


_PHONE = "(from the owner's phone)"
_DISCUSS_TEXT = ("discuss: the owner wants to talk this through in the chat first; do not act on it yet " + _PHONE)


def _button_text(choice: str) -> str:
    return _DISCUSS_TEXT if choice == "discuss" else f"{choice} {_PHONE}"


def _owner_records() -> list:
    return [r for r in board.all_records() if r.get("who") == OWNER]


def _recorded_choice(record: dict, kind: str, rid: str):
    if kind == "prob" and record.get("kind") == "problem" and record.get("problem") == rid:
        return record.get("op")
    if kind == "ans" and record.get("kind") == "answer" and record.get("re") == rid:
        return next((choice for choice in ("yes", "no", "hold", "discuss")
                     if record.get("text") == _button_text(choice)), "other")
    return None


def _handle_decision(cb: dict, kind: str, rid: str, choice: str):
    if not cb.get("_acked"):
        tg_ack(cb["id"], "Recording...")
    try:
        if _BATCH.get("on"):
            if _BATCH["refusal"]:
                raise SystemExit(_BATCH["refusal"])
            fresh = _BATCH["fresh"]
        else:
            fresh = board._auto_sync("before", required=True)
        before = _owner_records()
        if kind == "prob":
            state = board.problem_board().get(rid, {}).get("state")
            if fresh and state == {"approve": "approved", "decline": "declined"}[choice]:
                _reply(f"Already recorded: <b>{rid}</b> {choice}.")
                return
            if fresh and state and state != "open":
                hint = " Use the board's problem override to change the decision." if state in ("approved", "declined") else ""
                _reply(f"⚠ Not recorded: <b>{rid}</b> is {esc(state)}.{hint}")
                return
        elif fresh:
            current = next((result for record in reversed(before)
                            if (result := _recorded_choice(record, kind, rid)) is not None), None)
            if current == choice:
                _reply(f"Already recorded: <b>{rid}</b> {choice}.")
                return
    except (SystemExit, Exception) as exc:
        _reply(f"⚠ Not recorded: {rid} {choice}. {esc(clean(exc, 300))}")
        return

    failure = None
    try:
        if kind == "prob":
            board.main(["problem", "--as", OWNER, choice, rid, "--note", "from the owner's phone"])
        else:
            sender = next((r["who"] for r in board.all_records() if r["id"] == rid), "all")
            as_owner("--to", sender, "--kind", "answer", "--re", rid, _button_text(choice))
    except (SystemExit, Exception) as exc:
        failure = exc
    try:
        ids = {record["id"] for record in before}
        landed = any(record["id"] not in ids and _recorded_choice(record, kind, rid) == choice
                     for record in _owner_records())
    except Exception as exc:
        print(f"board read failed after {rid} {choice}: {tg_error(exc)}")
        _reply(f"⚠ Not sure whether {rid} {choice} was recorded. Check /requests or /problems before retrying.")
        return
    if not landed:
        reason = clean(failure, 300) if failure else "the board skipped the decision"
        _reply(f"⚠ Not recorded: {rid} {choice}. {esc(reason)}")
        return
    if failure:
        print(f"board write for {rid} {choice} raised {tg_error(failure)}")
        _reply(f"Recorded: <b>{rid}</b> {choice}, but a later step failed.")
        return
    if kind == "prob":
        _reply(f"{'✅' if choice == 'approve' else '✖'} <b>{rid}</b> {choice}d. "
               + ("The agent that raised it can fix it now." if choice == "approve" else "It will not be fixed."))
    else:
        _reply(f"Recorded: <b>{rid}</b> {choice}.")
        if choice == "discuss":
            try:
                open_topic(rid, sender)
            except Exception as exc:
                print(f"open topic failed for {rid}: {tg_error(exc)}")
                _reply(f"Recorded {rid} discuss, but the topic could not be opened.")


def tg_handle(update: dict, chat: int):
    cb = update.get("callback_query")
    msg = update.get("message")
    if cb:
        if cb.get("message", {}).get("chat", {}).get("id") != chat:
            return
        kind, rid, choice = (cb.get("data", "") + "||").split("|")[:3]
        if kind == "sum":
            if rid == "seen":
                mark_seen()
                tg_ack(cb["id"], "Marked seen for today")
            elif rid == "snooze" and choice.isdigit():
                snooze(float(choice))
                tg_ack(cb["id"], f"Snoozed {int(choice)} min")
            else:
                tg_ack(cb["id"])
            return
        mark_seen()
        if _is_decision(update):
            _handle_decision(cb, kind, rid, choice)
        elif kind == "prob" and re.fullmatch(r"PB-[A-Z]\d{2,}", rid) and choice == "hold":
            tg_ack(cb["id"], f"{rid} left open")
        else:
            tg_ack(cb["id"])
        return
    if msg and (msg.get("text") or "").strip().split("@")[0] == "/chatid":
        tg("sendMessage", chat_id=msg["chat"]["id"], message_thread_id=msg.get("message_thread_id"),
           text=f"chat id {msg['chat']['id']}" + (f", topic {msg['message_thread_id']}" if msg.get("message_thread_id") else ""))
        return
    if msg and msg.get("chat", {}).get("type") in ("group", "supergroup"):
        group_message(msg, chat)
        return
    if not msg or msg.get("chat", {}).get("id") != chat:
        return
    text = (msg.get("text") or "").strip()
    if not text:
        return
    if text.startswith("/snooze"):
        m = re.match(r"/snooze\s+(\d+(?:\.\d+)?)\s*(h|m|min)?", text)
        minutes = float(m.group(1)) * (60 if (m.group(2) or "h") == "h" else 1) if m else 60
        snooze(minutes)
        tg_send(f"Snoozed for {minutes:g} min.")
        return
    if text in ("/seen", "/ok"):
        mark_seen()
        tg_send("Marked seen for today.")
        return
    mark_seen()                                        # any message counts as having seen it
    quoted = ((msg.get("reply_to_message") or {}).get("text") or "")
    hit = re.search(r"\b([A-Z]-\d{4})\b", quoted)
    if hit and not text.startswith("/"):               # a reply to a request card: this is the answer to it
        rid = hit.group(1)
        sender = next((r["who"] for r in board.all_records() if r["id"] == rid), "all")
        as_owner("--to", sender, "--kind", "answer", "--re", rid, f"{text} (from the owner's phone, a reply to {rid})")
        tg_send(f"Recorded as your answer to <b>{rid}</b>.")
        return
    if text in ("/summary", "/s"):
        job_summary(force=True)
    elif text in ("/status", "/who"):
        tg_send(status_card())
    elif text in ("/requests", "/r"):
        tg_requests()
    elif text in ("/problems", "/p"):
        if not tg_problems(only_open=True):
            tg_send("No problem is waiting for your decision. /problems all lists the ones approved and not yet fixed.")
    elif text in ("/problems all", "/p all"):
        rows = [f"{p['problem']} · {p.get('state')} · {esc(p.get('title', ''))}"
                for p in board.problem_board().values() if p.get("state") in ("approved", "fixed")]
        tg_send("<b>Approved or fixed, not yet closed</b>\n" + ("\n".join(rows) if rows else "none"))
    elif text.split()[0] == "/wake":
        wake_command(text)
    elif text.startswith(("/help", "/start")):
        tg_send("Send any text to leave a note for the registered agents. Start it with 'decide:' to make it a "
                "decision. Reply to a request card to answer that request in your own words. /summary, /status, /requests, /problems, /wake (the configured wake agent's thinking-only wake: on, off, now), /seen, /snooze 2h (or /snooze 30m).")
    else:
        kind, body = ("decision", text[7:].strip()) if text.lower().startswith("decide:") else ("msg", text)
        as_owner("--to", "all", "--kind", kind, f"{body} (from the owner's phone)")
        tg_send(f"Recorded as a {kind} from you.")


# ---- the daily summary: due from DAILY_AT, repeated every NAG_MINUTES until seen ---------------------
DAILY_AT = os.environ.get("BOARD_DAILY_AT", "10:55")
NAG_MINUTES = float(os.environ.get("BOARD_NAG_MINUTES", 60))
SWEEP_WAIT_H = 2                                       # a running sweep delays the summary at most this long
SUMMARY_BUTTONS = [[{"text": "Seen", "callback_data": "sum|seen|0"}],
                   [{"text": "Snooze 1 h", "callback_data": "sum|snooze|60"},
                    {"text": "Snooze 3 h", "callback_data": "sum|snooze|180"},
                    {"text": "Until tomorrow", "callback_data": "sum|seen|0"}]]


def _today() -> str:
    return f"{board.now_dt():%Y-%m-%d}"


def mark_seen():
    st = _tg_state()
    if st.get("summary_date") == _today() and st.get("seen_date") != _today():
        st["seen_date"] = _today()
        _tg_save(st)
        return True
    return False


def snooze(minutes: float):
    st = _tg_state()
    st["next_nag"] = time.time() + 60 * minutes
    _tg_save(st)


def daily_tick():
    """Called about once a minute by listen: send today's summary once it is due, then repeat a short
    reminder every NAG_MINUTES until the owner marks it seen, answers anything, or snoozes it."""
    now = board.now_dt()
    h, m = (int(x) for x in DAILY_AT.split(":"))
    due = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if now < due:
        return
    st = _tg_state()
    if st.get("summary_date") != _today():
        late = now > due + timedelta(hours=SWEEP_WAIT_H)
        if sweep_running() and not late:
            if st.get("sweep_note") != _today():
                tg_send(f"A sweep is running; today's summary waits until it ends (at most until "
                        f"{(due + timedelta(hours=SWEEP_WAIT_H)):%H:%M}).")
                st["sweep_note"] = _today()
                _tg_save(st)
            return
        board.main(["beat", "--as", BOT, "--no-probe"])
        job_remind()
        job_summary()
        return
    if st.get("seen_date") == _today() or time.time() < st.get("next_nag", 0):
        return
    needs = [r["id"] for r in board.open_requests() if OWNER in r.get("to", [])]
    tg_send(f"🔔 Today's summary is not marked seen yet.\nOpen requests to you: <b>{', '.join(needs) or 'none'}</b>",
            SUMMARY_BUTTONS)
    snooze(NAG_MINUTES)


def job_listen(minutes: float):
    """Answer the phone: long-poll Telegram for ``minutes`` (0 = until stopped)."""
    chat = tg_chat()
    if not chat:
        raise SystemExit("Set TELEGRAM_OWNER_ID to the owner's numeric user id, send your bot a private "
                         "message, then run the listener again.")
    end = None if minutes == 0 else time.time() + 60 * minutes
    watched = [Path(__file__).resolve(), Path(board.__file__).resolve(), Path(wake.__file__).resolve(),
               TOOLS / "board_config.py", HERE / "board.json", HERE / "agents.json"]
    stamp = [p.stat().st_mtime_ns if p.exists() else None for p in watched]
    while end is None or time.time() < end:
        if minutes == 0 and [p.stat().st_mtime_ns if p.exists() else None for p in watched] != stamp:
            print("Board code or configuration changed: restarting to load it")
            sys.stdout.flush()
            if os.name == "nt":
                # On Windows os.execv starts a child and ends this process, and Task Scheduler can take the child
                # down with it. Exit with a failure code instead: the task is set to restart on failure (1 min).
                sys.exit(75)
            os.execv(sys.executable, [sys.executable, str(watched[0])] + sys.argv[1:])
        try:
            daily_tick()
        except Exception as exc:
            print(f"daily summary step failed: {exc}")
        try:
            job_problems()
        except Exception as exc:
            print(f"problem check failed: {exc}")
        try:
            job_topics()
        except Exception as exc:
            print(f"topic mirror failed: {exc}")
        try:
            job_wake()
        except Exception as exc:
            print(f"wake step failed: {exc}")
        st = _tg_state()
        try:
            updates = tg("getUpdates", offset=st.get("offset", 0), timeout=50) or []
        except Exception as exc:
            print(f"telegram poll failed: {exc}; retrying in 60 s")
            time.sleep(60)
            continue
        dispatch(updates, chat)


# ---- jobs -------------------------------------------------------------------------------------------
def job_summary(force=False):
    since = last_summary_time()
    source = board_input(since)
    prompt = ("From the board input below, write the daily summary in markdown with exactly these "
              "sections: '## Done since last summary' (by a worker, by the configured wake agent, the owner's commits), "
              "'## Plan for today' (per agent, from open tasks and the latest handovers), "
              "'## Needs from the owner' (open requests to the owner and tasks waiting on him, with the record "
              "or task id), '## Between the registered agents' (unanswered requests between them), "
              "'## Changes of plan' (from the owner's notes and decisions), '## Problems' (problems not closed, with "
              "their state; say which wait for the owner's approval). Copy ids exactly.\n\n" + source)
    text = ask(prompt, 450)
    missing = unsupported(text, source)
    head = f"# Summary {board.now_dt().strftime('%Y-%m-%d %H:%M')} (written by the local helper, model {MODEL})\n\n"
    if missing:
        head += ("> **Check before trusting:** these ids or numbers are not in the board input: "
                 + ", ".join(missing) + "\n\n")
    path = HERE / "summaries" / f"summary_{board.now_dt().strftime('%Y-%m-%d')}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(head + text + "\n", encoding="utf-8")
    post("--to", OWNER, "--kind", "fyi", f"Daily summary written: summaries/{path.name}"
         + (f" (WARNING: {len(missing)} unsupported ids/numbers flagged)" if missing else ""))
    notify(f"{PROJECT} daily summary {board.now_dt():%d %b}" + (" (check flagged items)" if missing else ""),
           head.split("\n", 2)[-1] + text)
    warn = (f"<i>⚠ Check before trusting: not found in the board: {esc(', '.join(missing))}</i>\n\n"
            if missing else "")
    tg_send(f"📋 <b>{esc(PROJECT)} daily summary · {board.now_dt():%a %d %b}</b>\n\n" + warn + md_to_html(text),
            SUMMARY_BUTTONS)
    tg_requests()
    tg_problems(only_open=True)
    st = _tg_state()
    st.update(summary_date=f"{board.now_dt():%Y-%m-%d}", next_nag=time.time() + 60 * NAG_MINUTES)
    _tg_save(st)
    print(path)


def job_remind():
    now = datetime.now(timezone.utc)
    lines = []
    for r in board.open_requests():
        age = (now - board.when(r["t"])).total_seconds() / 3600
        if age > STALE_REQUEST_H and r["who"] != BOT:
            lines.append(f"{r['id']} from {r['who']} to {', '.join(r.get('to', []))} unanswered for {age:.0f} h")
    for w in board.WHO:
        s = board.read_status(w)
        if board._relayed_status(w, s):              # someone recorded a newer status (e.g. a usage limit)
            continue
        beat = s.get("heartbeat")
        if s.get("state") == "active" and beat and (now - board.when(beat)) > timedelta(minutes=board.STALE_MINUTES):
            lines.append(f"{w} is marked active but has no heartbeat since {board.local(beat)} (probably cut off)")
        if s.get("locks") and beat and (now - board.when(beat)) > timedelta(hours=STALE_LOCK_H):
            lines.append(f"{w} holds {', '.join(s['locks'])} with no activity since {board.local(beat)}")
    if lines:
        post("--to", "all", "--kind", "fyi", "Reminders: " + " | ".join(lines))
        notify(f"{PROJECT} board reminders", "\n".join(lines))
        tg_send("⏰ <b>Reminders</b>\n" + "\n".join("• " + esc(x) for x in lines))
    print("\n".join(lines) or "nothing to remind")


def job_watch(log: Path):
    if not log.exists():
        print(f"no log at {log}")
        return
    text = log.read_text(encoding="utf-8", errors="replace")
    if "Traceback (most recent call last)" not in text:
        print("no crash in the log")
        return
    tail = "\n".join(text[text.rfind("Traceback (most recent call last)"):].splitlines()[-30:])
    explain = ask("In two or three sentences, say what this Python error means and which file and line "
                  "raised it. Do not suggest code.\n\n" + tail, 80)
    post("--to", "all", "--kind", "request",
         f"Run crashed ({log.name}). {explain} Last lines: {tail[-1500:]}")
    notify(f"{PROJECT} run crashed: {log.name}", explain + "\n\n" + tail[-1500:], urgent=True)
    tg_send(f"🔥 <b>Run crashed:</b> {esc(log.name)}\n\n{esc(explain)}\n\n<pre>{esc(tail[-1200:])}</pre>")
    print("crash reported")


def sweep_running() -> bool:
    try:
        out = subprocess.run(["wmic", "process", "where", "name like 'python%'", "get", "CommandLine"],
                             capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return False
    return "sweep.py" in out


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("job", choices=("summary", "remind", "watch", "all", "listen"))
    p.add_argument("--minutes", type=float, default=0, help="for listen: how long (0 = until stopped)")
    p.add_argument("log", nargs="?", help="for watch: the run's log file")
    p.add_argument("--log", dest="log2", help="for all: a run's log file to check")
    p.add_argument("--even-if-sweep", action="store_true", help="run the model while a sweep is running")
    a = p.parse_args(argv)
    if not BOT:
        raise SystemExit("configure bot_agent with a bot role before running the helper")
    board.STATE_DIR.mkdir(parents=True, exist_ok=True)
    if a.job == "listen":
        job_listen(a.minutes)
        return
    board.main(["beat", "--as", BOT, "--no-probe"])
    if a.job in ("remind", "all"):
        job_remind()
    log = a.log or a.log2
    if a.job in ("watch", "all") and log:
        job_watch(Path(log))
    if a.job in ("summary", "all"):
        if sweep_running() and not a.even_if_sweep:
            print("a sweep is running: the summary waits (use --even-if-sweep to override)")
        else:
            job_summary()


if __name__ == "__main__":
    if sys.stdout is None or sys.stderr is None:          # started without a window (pythonw): log to a file
        board.STATE_DIR.mkdir(parents=True, exist_ok=True)
        _log = open(board.STATE_DIR / "bot.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = _log
        print(f"--- {datetime.now():%Y-%m-%d %H:%M} {' '.join(sys.argv[1:])}")
    try:
        main()
    except Exception:
        import traceback
        traceback.print_exc()
        raise

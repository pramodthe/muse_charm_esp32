# SPDX-License-Identifier: MIT
"""One conversation with Muse, whether you talk to it or type to it.

Conversation keeps what was said, by you and by Muse, out loud and in the web
app, in chat.json in ~/.config/muse (or MUSE_DATA_DIR). The web app shows it as
one chat; both the voice (muse_voice.py) and the typed chat below are given the
recent part of it, so each knows what happened in the other.

    {"t": 1794400000.0, "who": "you" | "muse", "via": "voice" | "web",
     "text": "..."}            something said or typed
    {"t": ..., "who": "muse", "job": "<id>"}   a background job was started
    {"t": ..., "who": "muse", "lookup": "...", "sources": [{"title", "url", "site"}]}
                                                Muse looked something up (muse_lookup.py)

reply() answers a typed message. It asks Claude through the Anthropic API
(with the same key as the background jobs), with the same tools the voice has
(muse_voice.TOOLS, carried out by muse_voice.run_tool), so a typed "dance for
me" makes the Muse on your desk dance. Only the standard library is used.

MUSE_CHAT_FAKE=1 answers without a model (for testing).
"""

import asyncio
import json
import os
import time
import urllib.error
import urllib.request

import muse_jobs
import muse_lookup
import muse_nodel
import muse_voice
import muse_world

DATA_DIR = os.environ.get("MUSE_DATA_DIR") or os.path.expanduser("~/.config/muse")
CHAT_FILE = os.path.join(DATA_DIR, "chat.json")
API_URL = os.environ.get("MUSE_ANTHROPIC_URL", "https://api.anthropic.com/v1/messages")

KEEP = 300          # entries kept
JOIN_S = 20         # sentences of one spoken reply arrive one by one: join them into one entry
JOB_LEAD_S = 45     # a reply this soon after a job was started belongs above the job
TEXT_MAX = 2000
CONTEXT = 24        # recent entries the typed chat is given
TOOL_ROUNDS = 5

PROMPT = (
    "You are Muse, a tiny, round, cheerful creature who lives on a little screen on the user's desk. "
    "Right now the user is typing to you in your web app, so you answer in writing: warm, playful and "
    "short, one to three sentences of plain text, with no markdown, lists, emojis or stage directions "
    "such as *waves* (your body does the moving, through muse_do). The same "
    "conversation continues when they talk to you out loud; messages marked (said aloud) were spoken. "
    "You still have your body on the desk, and tools to move it. When the user asks you to do "
    "something physical (wave, dance, spin, come closer, go to sleep), do it by calling muse_do, and "
    "never just say you did it. Use muse_show to put a few words on your screen as a sign, and "
    "muse_set when asked to change your brightness or volume. Call muse_status for your battery, "
    "WiFi, how you are sitting and how noisy the room is, and time_now for the time or date; never "
    "guess those. Use timer for a short countdown, and reminder when asked to remind them of something "
    "at a time or on a later day, once or repeating. Use remember when the user tells you "
    "something about themselves worth keeping. For a quick fact from the web (the weather, news, a "
    "score, opening hours, a price, anything that may have changed), call look_up with a complete "
    "question and answer from what comes back; never guess current facts, and do not add links (the "
    "chat shows the sources). When the user wants research, a comparison, options to choose from or "
    "a write-up, call work_on with a complete, self-contained task and tell them you are on it; it "
    "takes a few minutes, the write-up then appears in this chat, and you announce it out loud on the "
    "desk. Call work_status when they ask how that is going or what you found. If the user asks what "
    "Claude Code is doing, call claude_status. Earlier messages show only the words that were said, "
    "not the tool calls behind them: what you said you did then (a reminder set, research started, a "
    "move made) really was done, so never take it back or apologise for it, and do not do it again "
    "unless asked."
)


def log(*args):
    print(time.strftime("%H:%M:%S"), *args, flush=True)


class Conversation:
    """What you and Muse have said to each other, newest last."""

    def __init__(self):
        try:
            with open(CHAT_FILE) as f:
                data = json.load(f)
            self.items = [e for e in data if isinstance(e, dict) and e.get("who") in ("you", "muse")][-KEEP:]
        except (OSError, ValueError):
            self.items = []

    def _save(self):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(CHAT_FILE + ".tmp", "w") as f:
                json.dump(self.items[-KEEP:], f)
            os.replace(CHAT_FILE + ".tmp", CHAT_FILE)
        except OSError as e:
            log("could not save the conversation:", e)

    def say(self, who, via, text):
        """Add something said or typed."""
        text = " ".join(str(text or "").split())[:TEXT_MAX]
        if not text:
            return
        now, at = time.time(), len(self.items)
        if who == "muse":
            # "On it!" comes after the job it is about was started: keep it above the job,
            # which is where the write-up will appear.
            while at and self.items[at - 1].get("job") and now - self.items[at - 1]["t"] < JOB_LEAD_S:
                at -= 1
        last = self.items[at - 1] if at else None
        if (via == "voice" and last and last.get("who") == who and last.get("via") == via and last.get("text")
                and now - last.get("end", last["t"]) < JOIN_S and len(last["text"]) + len(text) < TEXT_MAX):
            last["text"] += " " + text      # the next sentence of the same spoken turn
            last["end"] = now
        else:
            t = now
            if at < len(self.items):        # between what came before and the job
                t = (self.items[at]["t"] + (last["t"] if last else self.items[at]["t"] - 1)) / 2
            self.items.insert(at, {"t": t, "who": who, "via": via, "text": text})
        self.items = self.items[-KEEP:]
        self._save()

    def unsay(self, who, text):
        """Take back the last thing said, if it is this (a typed message that got no answer)."""
        if self.items and self.items[-1].get("who") == who and self.items[-1].get("text") == text:
            self.items.pop()
            self._save()

    def remove(self, times):
        """Take entries out by their time ("t"), as the web app's feed gives it."""
        times = times if isinstance(times, list) else [times]
        times = {float(t) for t in times if isinstance(t, (int, float))}
        before = len(self.items)
        self.items = [e for e in self.items if e.get("t") not in times]
        self._save()
        return {"ok": True, "removed": before - len(self.items)}

    def lookup(self, question, sources):
        """Add that Muse looked something up, with the pages the answer came from."""
        self.items.append({"t": time.time(), "who": "muse", "lookup": " ".join(str(question).split())[:300],
                           "sources": [{k: s.get(k, "") for k in ("title", "url", "site")} for s in sources][:3]})
        self.items = self.items[-KEEP:]
        self._save()

    def job(self, job_id):
        """Add that Muse started a background job."""
        self.items.append({"t": time.time(), "who": "muse", "job": job_id})
        self.items = self.items[-KEEP:]
        self._save()

    def recent(self, n=150):
        return [{k: v for k, v in e.items() if k != "end"} for e in self.items[-n:]]

    def history(self, n, mark_spoken=False):
        """The last `n` things said, as (role, text) for a model."""
        out = []
        for e in self.items[-n:]:
            if not e.get("text"):
                continue
            spoken = " (said aloud)" if mark_spoken and e.get("via") == "voice" and e["who"] == "you" else ""
            out.append(("user" if e["who"] == "you" else "assistant", e["text"][:600] + spoken))
        return out


class HubBody:
    """How a typed conversation reaches Muse: straight away, on every Muse connected."""

    def __init__(self, hub):
        self.hub = hub

    def do(self, moves):
        self.hub.broadcast({"type": "voice", "do": moves})

    def show(self, text, secs):
        self.hub.broadcast({"type": "voice", "show": text, "secs": secs})

    def set(self, chosen):
        self.hub.broadcast({"type": "voice", "set": chosen})

    def status_report(self):
        links = [d for d in self.hub.devices.values() if d.status]
        if not links:
            return {"error": "Muse is not connected right now"}
        return max(links, key=lambda d: d.status_at).status_report()


def tools():
    """The voice's tools, in the form the Anthropic API takes."""
    return [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
            for t in muse_voice.TOOLS]


def messages_from(history):
    """(role, text) pairs as API messages: alternating, starting with the user."""
    out = []
    for role, text in history:
        if out and out[-1]["role"] == role:
            out[-1]["content"] += "\n" + text
        elif out or role == "user":
            out.append({"role": role, "content": text})
    return out


def ask_api(key, model, system, messages):
    # The model thinks a little before it answers, and that counts towards max_tokens: leave room.
    body = json.dumps({"model": model, "max_tokens": 1500, "system": system, "messages": messages,
                       "tools": tools(), "output_config": {"effort": "low"}}).encode()
    req = urllib.request.Request(API_URL, data=body, headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            why = json.loads(e.read()).get("error", {}).get("message", "")
        except ValueError:
            why = ""
        raise RuntimeError("the model answered %d%s" % (e.code, ": " + why[:200] if why else ""))
    except (OSError, ValueError) as e:
        raise RuntimeError("could not reach the model (%s)" % (getattr(e, "reason", None) or type(e).__name__))


async def fake(hub, text):
    """A stand-in for the model, for tests."""
    low = text.lower()
    if "look up" in low:
        found = json.loads(await muse_voice.run_tool_async("look_up", {"question": text}, hub, HubBody(hub), "web"))
        return found.get("answer") or "I could not look that up just now."
    if "dance" in low:
        muse_voice.run_tool("muse_do", {"moves": ["dance"]}, hub, HubBody(hub), "web")
    if "research" in low:
        muse_voice.run_tool("work_on", {"task": text, "title": text[:40]}, hub, HubBody(hub), "web")
    if "fail" in low:
        raise RuntimeError("asked to fail")
    return "Stand-in reply to: " + text[:80]


async def reply(hub, text):
    """Answer a typed message. Returns {"ok": True, "text": ...} or {"ok": False, "error": ...};
    both the message and the answer are added to the conversation."""
    text = " ".join(str(text or "").split())[:TEXT_MAX]
    if not text:
        return {"ok": False, "error": "type something first"}
    key = muse_jobs.anthropic_key()
    if not key and not os.environ.get("MUSE_CHAT_FAKE"):
        return {"ok": False, "error": "typing to Muse is not set up yet: ANTHROPIC_API_KEY is missing from .env"}
    hub.talk.say("you", "web", text)
    try:
        if os.environ.get("MUSE_CHAT_FAKE"):
            answer = await fake(hub, text)
        else:
            answer = await _converse(hub, key)
    except RuntimeError as e:
        log("chat:", e)
        hub.talk.unsay("you", text)     # the page puts it back in the box to send again
        return {"ok": False, "error": str(e)}
    answer = answer.strip() or "Done!"
    hub.talk.say("muse", "web", answer)
    log("chat: you: %s | muse: %s" % (text[:80], answer[:120]))
    return {"ok": True, "text": answer}


async def _converse(hub, key):
    opts = muse_voice.options()
    t = muse_world.time_report(opts["timezone"])
    system = muse_nodel.persona(PROMPT) + " It is %s, %s, around %s." % (t["weekday"], t["date"], t["time"])
    if muse_nodel.TOOL in muse_voice.TOOLS:
        system += muse_nodel.PROMPT
    if muse_voice.muse_phone.TOOL in muse_voice.TOOLS:
        system += muse_voice.muse_phone.PROMPT
    here = muse_lookup.place_name(opts["timezone"], opts["place"])
    if here:
        system += " The user is in or near %s." % here
    notes = muse_world.notes()
    if notes:
        system += " What you remember about the user: " + " ".join("- %s" % n for n in notes)
    messages = messages_from(hub.talk.history(CONTEXT, mark_spoken=True))
    loop, body, said = asyncio.get_event_loop(), HubBody(hub), []
    for _ in range(TOOL_ROUNDS):
        answer = await loop.run_in_executor(None, ask_api, key, opts["chat_model"], system, messages)
        content = answer.get("content") or []
        said += [b.get("text", "") for b in content if b.get("type") == "text"]
        calls = [b for b in content if b.get("type") == "tool_use"]
        if answer.get("stop_reason") != "tool_use" or not calls:
            break
        messages.append({"role": "assistant", "content": content})
        messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": c["id"],
             "content": await muse_voice.run_tool_async(c.get("name"), c.get("input") or {}, hub, body, "web")}
            for c in calls]})
    return " ".join(s.strip() for s in said if s.strip())

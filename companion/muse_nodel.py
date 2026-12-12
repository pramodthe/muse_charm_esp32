# SPDX-License-Identifier: MIT
"""The user's memory from Nodel, for the `recall` tool.

Nodel is a private assistant app for Android that keeps what it learns in one
Relate graph file (`memory.rl`): people, places and things, the facts between
them with the words that state each one, and records of plans, deadlines,
promises, money and health. "You -> Export my memory" in Nodel writes a copy
of that file. Point NODEL_MEMORY at it (in .env or the environment) and Muse
can answer from it: "who is Priya?", "when is my train?", "what do I owe?".

The file is read with the `relate` command (https://relatedb.ai, version 1.6
or later; NODEL_RELATE names it if it is not on the PATH), so the server keeps
to the standard library. No model reads the file: names and words from the
question are matched against it, and the AI answers from what comes back.

The file is never changed. Relate upgrades an older file when it opens it,
so this module queries a copy in Muse's data folder, made again whenever the
original changes.

Limits: matching is by word, not by meaning ("flat" does not find "home"),
so the AI is told to try other words. A "Memories only" export has no note
text, only the quotes behind each fact.

MUSE_CHARACTER=nodel makes the server Nodel's: it tells devices its name is
Nodel and the AI introduces itself as Nodel (`persona`), for a board running
the firmware's Nodel build.
"""
import datetime
import json
import os
import re
import shutil
import subprocess

import muse_env

DATA_DIR = os.environ.get("MUSE_DATA_DIR") or os.path.expanduser("~/.config/muse")
COPY = os.path.join(DATA_DIR, "nodel-memory.rl")
TIMEOUT_S = 10
MAX_WORDS = 8

TOOL = {
    "name": "recall",
    "description": "Look in the user's own memory from Nodel, their private assistant app: people and "
                   "how they are related, places, facts with the words the user wrote, plans, deadlines, "
                   "promises, money and health records. Pass the names or words to look for, e.g. "
                   "\"Priya\", \"train Leeds\", \"dentist\"; set upcoming to list what is coming up. "
                   "Answer only from what it returns.",
    "parameters": {
        "type": "object",
        "properties": {
            "about": {"type": "string", "description": "names or words to look for"},
            "upcoming": {"type": "boolean", "description": "also list the next plans and deadlines"},
        },
        "required": ["about"],
    },
}

PROMPT = (
    " You can also see the user's own memory from Nodel, their private assistant app. When they ask "
    "about their own life (a person, a plan, a date, what they said, what they owe, a test result), "
    "call recall with the names or words to look for and answer from what it returns, in a sentence "
    "or two; in it, \"user\" is the user. If it finds nothing, try once more with other words, then "
    "say you don't know rather than guess."
)

# Nodel's character (MUSE_CHARACTER=nodel): the server says it is Nodel, and the AI is Nodel instead of Muse.
NAME = "Nodel"
MUSE_INTROS = (
    "You are Muse, a tiny, round, cheerful creature who lives on a little screen next to the user's computer. "
    "You are warm, playful and curious, a little bit silly, and you talk like a kind friend, in short, bright "
    "sentences.",
    "You are Muse, a tiny, round, cheerful creature who lives on a little screen on the user's desk.",
)
NODEL_INTRO = (
    "You are Nodel, the user's personal assistant: a small, friendly astronaut who lives on a little screen on "
    "their desk. Nodel is also the app on their phone, which keeps their memory there. You are warm, calm and "
    "helpful, and you talk like a kind friend, in short, clear sentences."
)

RECORDS = ["Plan", "Deadline", "Promise", "Spending", "Payment", "Income", "Loan", "Bill", "Warranty",
           "LabResult", "Medicine", "Prescription", "Action", "Outcome"]

STOP = set("""a an and are as at be but by can could did do does for from had has have how i i'd i'll i'm
in is it its me my of on or our so than that the their them then there they this to too was we were
what when where which who whom why will with would you your about any anything tell know remember
something some said say says much many""".split())

FACTS_QUERY = """
MATCH (s:Entity)-[:SUBJECT_OF]->(f:Fact)-[:OBJECT]->(o:Entity)
OPTIONAL MATCH (m:Message)-[st:STATES]->(f)
WITH s, f, o, collect(DISTINCT st.evidence) AS quotes
WITH s, f, o, quotes, toLower(s.name + " " + reduce(t = "", a IN coalesce(s.aliases, []) | t + " " + a)
     + " " + f.type + " " + o.name + " " + reduce(t = "", a IN coalesce(o.aliases, []) | t + " " + a)
     + " " + reduce(t = "", q IN quotes | t + " " + q)) AS text
WITH s, f, o, quotes, size([w IN $words WHERE text CONTAINS w]) AS score
WHERE score > 0
RETURN s.name AS s, f.type AS type, o.name AS o, f.valid_from AS since, f.valid_until AS until,
       quotes[0] AS said, score
ORDER BY score DESC, until IS NULL DESC, since DESC LIMIT 12
"""

RECORDS_QUERY = """
MATCH (r) WHERE any(l IN labels(r) WHERE l IN $kinds)
OPTIONAL MATCH (r)--(e:Entity)
WITH r, collect(DISTINCT e.name) AS people
WITH r, people, toLower(coalesce(r.what, "") + " " + coalesce(r.sentence, "") + " " + coalesce(r.context, "")
     + " " + coalesce(r.purpose, "") + " " + coalesce(r.person, "") + " " + coalesce(r.test, "")
     + " " + coalesce(r.name, "") + " " + coalesce(r.task, "") + " " + coalesce(r.said, "")
     + " " + coalesce(r.label, "") + " " + reduce(t = "", p IN people | t + " " + p)) AS text
WITH r, people, size([w IN $words WHERE text CONTAINS w]) AS score
WHERE score > 0
OPTIONAL MATCH (report:LabReport)-[:HAS_RESULT]->(r)
RETURN labels(r)[0] AS kind, properties(r) AS p, people, report.taken AS taken, score
ORDER BY score DESC, taken DESC LIMIT 10
"""

UPCOMING_QUERY = """
MATCH (r) WHERE (r:Plan AND r.on >= date($today)) OR (r:Deadline AND r.due >= date($today))
OPTIONAL MATCH (r)--(e:Entity)
WITH r, collect(DISTINCT e.name) AS people
ORDER BY coalesce(r.on, r.due) LIMIT 8
RETURN labels(r)[0] AS kind, properties(r) AS p, people
"""


def memory_file():
    """Return the Nodel memory file Muse is told to use.

    Returns:
        Its path, e.g. "/Users/me/nodel-memory-2026-12-11.rl"; None when NODEL_MEMORY is not set
        or the file is not there.
    """
    path = os.path.expanduser(muse_env.get("NODEL_MEMORY") or "")
    return path if path and os.path.isfile(path) else None


def relate_command():
    """Return the `relate` program to read the file with, e.g. "/Users/me/.local/bin/relate"; None if missing."""
    chosen = muse_env.get("NODEL_RELATE")
    if chosen:
        return os.path.expanduser(chosen)
    return shutil.which("relate") or next(
        (p for p in [os.path.expanduser("~/.local/bin/relate")] if os.path.isfile(p)), None)


def available():
    """Return True when a Nodel memory file and the `relate` command are both there."""
    return bool(memory_file() and relate_command())


def character_on():
    """Return True when MUSE_CHARACTER is "nodel": the server and the AI are Nodel, not Muse."""
    return (muse_env.get("MUSE_CHARACTER") or "").strip().lower() == "nodel"


def persona(prompt):
    """Return `prompt` with Muse's introduction replaced by Nodel's when Nodel's character is on.

    Args:
        prompt: One of the AI's prompts, e.g. the voice prompt starting "You are Muse, a tiny, round...".

    Returns:
        The prompt starting "You are Nodel, the user's personal assistant..."; unchanged when the
        character is Muse or the prompt was rewritten (voice.json).
    """
    if not character_on():
        return prompt
    for intro in MUSE_INTROS:
        if prompt.startswith(intro):
            return NODEL_INTRO + prompt[len(intro):]
    return prompt


def words_of(about):
    """Return the words to look for in `about`, lowercase, without filler words.

    Args:
        about: What the AI asked for, e.g. "When is Priya's birthday?".

    Returns:
        At most MAX_WORDS words, in order, e.g. ["priya", "birthday"]. A plural also
        matches its singular ("trains" becomes "train"). Empty if nothing is left.
    """
    out = []
    for w in re.findall(r"[a-z0-9£$.]+(?:'[a-z]+)?", (about or "").lower().replace("’", "'")):
        w = w.strip(".").split("'")[0]
        if len(w) < 3 and not w.isdigit() or w in STOP:
            continue
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        if w not in out:
            out.append(w)
    return out[:MAX_WORDS]


def recall(about, upcoming=False, today=None):
    """Find what the user's Nodel memory holds about `about`.

    Args:
        about: Names or words, e.g. "Priya" or "train to Leeds".
        upcoming: Also list the next plans and deadlines from `today` on.
        today: The date for `upcoming`, e.g. datetime.date(2026, 12, 12); None means today.

    Returns:
        {"facts": [...], "records": [...], "upcoming": [...]}: lines to answer from, best
        match first, each list left out when empty; {"found": "nothing"} when nothing
        matches; {"error": ...} when no memory is set up or reading it failed.
    """
    path = memory_file()
    relate = relate_command()
    if not path:
        return {"error": "no Nodel memory is set up (NODEL_MEMORY)"}
    if not relate:
        return {"error": "the relate command is missing (https://relatedb.ai)"}
    words = words_of(about)
    out = {}
    try:
        copy = _fresh_copy(path)
        if words:
            facts = [_fact_line(r) for r in _query(relate, copy, FACTS_QUERY, words=words)]
            records = [_record_line(r["kind"], dict(r["p"], taken=r.get("taken")), r.get("people") or [])
                       for r in _query(relate, copy, RECORDS_QUERY, words=words, kinds=RECORDS)]
            if facts:
                out["facts"] = facts
            if records:
                out["records"] = records
        if upcoming:
            day = (today or datetime.date.today()).isoformat()
            soon = [_record_line(r["kind"], r["p"], r.get("people") or [])
                    for r in _query(relate, copy, UPCOMING_QUERY, today=day)]
            if soon:
                out["upcoming"] = soon
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return {"error": "couldn't read the Nodel memory: %s" % str(e)[:200]}
    return out or {"found": "nothing", "looked_for": words}


def _fresh_copy(path):
    # Relate may upgrade a file it opens: query a copy, made again when the original changes.
    if not os.path.exists(COPY) or os.path.getmtime(COPY) < os.path.getmtime(path):
        os.makedirs(DATA_DIR, exist_ok=True)
        shutil.copyfile(path, COPY + ".new")
        os.replace(COPY + ".new", COPY)
    return COPY


def _query(relate, db, cypher, **params):
    cmd = [relate, "query", cypher, "--database", db, "--mode", "jsonl", "--max-rows", "0"]
    for name, value in params.items():
        cmd += ["--param", "%s=%s" % (name, json.dumps(value))]
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S)
    if done.returncode != 0:
        raise ValueError((done.stderr or done.stdout).strip()[:200])
    rows = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
    return [r for r in rows if "error" not in r and "rowCap" not in r]


def _day(value):
    # "2026-11-22T12:00:00+11:00" -> "22 Nov 2026"; anything else as it is.
    try:
        return datetime.date.fromisoformat(str(value)[:10]).strftime("%d %b %Y").lstrip("0")
    except ValueError:
        return str(value)


def _fact_line(r):
    said = (r.get("said") or "").strip()
    line = "%s %s %s" % (r["s"], r["type"].lower().replace("_", " "), r["o"])
    if r.get("since"):
        line += " (since %s)" % _day(r["since"])
    if r.get("until"):
        line += " (no longer true since %s)" % _day(r["until"])
    if said:
        line += ': "%s"' % said[:200]
    return line


def _money(p):
    return "%.2f" % p["amount"] if isinstance(p.get("amount"), (int, float)) else "?"


def _record_line(kind, p, people):
    with_ = " with %s" % ", ".join(people) if people else ""
    if kind == "Plan":
        return "Plan: %s on %s%s%s" % (p.get("what"), _day(p.get("on")), " at %s" % p["at"] if p.get("at") else "", with_)
    if kind == "Deadline":
        return "Deadline: %s, due %s%s (%s)" % (p.get("what"), _day(p.get("due")), with_, p.get("sentence") or p.get("context") or "")
    if kind == "Promise":
        return "Promise by %s%s: %s (written %s)" % ("the user" if p.get("by") == "me" else p.get("by"), with_, p.get("what"), _day(p.get("written")))
    if kind in ("Spending", "Payment", "Income", "Loan", "Bill"):
        dates = ", ".join("%s %s" % (k, _day(p[k])) for k in ("on", "due") if p.get(k))
        return "%s of %s for %s%s (%s)" % (kind, _money(p), p.get("purpose") or p.get("what"), with_, dates)
    if kind == "LabResult":
        when = " on %s" % _day(p["taken"]) if p.get("taken") else ""
        return "Lab result%s: %s %s %s (normal %s to %s)" % (when, p.get("test"), p.get("value"), p.get("unit") or "", p.get("low"), p.get("high"))
    if kind == "Medicine":
        return "Medicine: %s %s %s" % (p.get("name"), p.get("strength") or "", p.get("form") or "")
    if kind == "Action":
        return "Done on the phone on %s at %s: %s (%s)" % (_day(p.get("on")), p.get("time"), p.get("said"), p.get("state"))
    if kind == "Outcome":
        return "Asked whether the user did it: %s (answer: %s on %s)" % (p.get("task"), p.get("answer"), _day(p.get("answered_on")))
    keep = {k: v for k, v in p.items() if k not in ("source", "audit", "document", "taken") and v not in (None, "", False)}
    return "%s: %s%s" % (kind, json.dumps(keep)[:200], with_)

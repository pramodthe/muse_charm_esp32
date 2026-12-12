# SPDX-License-Identifier: MIT
"""The user's phone, linked through the Nodel app, for the `phone` tool.

Nodel (the Android app) can link to this server: it connects to
ws://<this computer>:<port>/phone with the code in NODEL_PHONE_TOKEN (made and
kept in .env the first time it is needed) and stays connected while linked.
The AI's `phone` tool sends it one action at a time, such as "ring_phone" or
"set_alarm" with "time": "6:30 tomorrow", and says what comes back.

The phone decides, with Nodel's own rules, not this server: actions that need
no screen (the flashlight, ringing it to find it, volume, silent mode, the
music) run at once; the rest (alarms, timers, calls, texts, maps, music by
name) wait in a notification on the phone until the user taps it, as Nodel
never calls, texts or sets an alarm from a voice alone. Reading the calendar
or the contacts is not offered here: they stay on the phone.

    to the phone    {"type": "action", "id": "a1", "action": "ring_phone", "args": {}, "said": "find my phone"}
    from the phone  {"type": "hello", "app": "Nodel"}
                    {"type": "result", "id": "a1", "state": "done|tap|clarify|failed", "text": "..."}
"""
import asyncio
import hmac
import itertools
import json
import secrets
import time

import muse_env
import muse_ws as ws

TOKEN_NAME = "NODEL_PHONE_TOKEN"
ANSWER_S = 10      # how long to wait for the phone's answer

# What the phone can be asked, with the details each takes (Nodel's agent/device/DeviceTools.kt). Times, days and
# durations are passed as the user said them; the phone works them out.
ACTIONS = {
    "ring_phone": "ring it loudly for 30 seconds to find it, even on silent",
    "vibrate_phone": "buzz it (duration)",
    "turn_on_flashlight": "",
    "turn_off_flashlight": "",
    "set_flashlight_brightness": "level: low, medium, high, brighter or dimmer",
    "set_volume": "action: up, down, mute, unmute or max; sound: media, ringtone, alarm or notifications",
    "set_ringer_mode": "mode: ring, vibrate or silent",
    "do_not_disturb": "mode: on or off; until (optional)",
    "control_media": "action: play, pause, next or previous",
    "set_brightness": "level: up, down, max, min or a percent",
    "set_auto_rotate": "mode: on or off",
    "battery_status": "",
    "set_timer": "duration; label (optional)",
    "set_alarm": "time, e.g. '6:30 tomorrow'; label (optional)",
    "snooze_alarm": "duration (optional)",
    "dismiss_alarm": "time (optional)",
    "create_calendar_event": "title; datetime; duration and place (optional)",
    "call": "person: a name or a number",
    "send_message": "person; message",
    "send_email": "to; subject; body (optional)",
    "create_contact": "first_name; last_name, phone_number, email (optional)",
    "show_map": "query",
    "get_directions": "destination; mode: driving, walking, bicycling or transit (optional)",
    "play_music": "query; app (optional)",
    "open_app": "app",
    "search_in_app": "app; query",
    "take_photo": "",
    "record_video": "",
    "fill_form": "fill the form on the phone's screen with the user's details from Nodel; they check it and tap Fill",
}

TOOL = {
    "name": "phone",
    "description": "Do something on the user's phone through the Nodel app. Actions and their details: " +
                   "; ".join("%s%s" % (a, " (%s)" % d if d else "") for a, d in ACTIONS.items()) +
                   ". Pass details as the user said them. Some actions happen at once; others wait on the phone "
                   "until the user taps the notification. Say what it returns.",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(ACTIONS)},
            "args": {"type": "object", "description": "the action's details, as text",
                     "additionalProperties": {"type": "string"}},
            "said": {"type": "string", "description": "the user's own words for it"},
        },
        "required": ["action", "said"],
    },
}

PROMPT = (
    " The user's phone is linked to you through the Nodel app. When they ask you to do something on it "
    "(ring it to find it, the flashlight, the volume, silent mode, the music, an alarm or a timer, a call "
    "or a text, directions, filling in the form on its screen), call phone and then say in a few words what it returns. Some actions happen "
    "at once; for the rest the phone shows a notification to tap, so say that. Never say you did "
    "something on the phone unless phone says it is done."
)


def token():
    """Return the code a phone must present to link, making and saving it in .env the first time.

    Returns:
        The code, e.g. "k3Jd9...": 24 random URL-safe characters.
    """
    code = muse_env.get(TOKEN_NAME)
    if not code:
        code = secrets.token_urlsafe(18)
        muse_env.put(TOKEN_NAME, code)
    return code


def authorized(headers):
    """Return True when a connecting phone presented the right code (an `Authorization: Bearer` header)."""
    given = headers.get("authorization", "")
    if given.lower().startswith("bearer "):
        given = given[7:].strip()
    return bool(given) and hmac.compare_digest(given.encode(), token().encode())


class Phone:
    """The linked phone: its websocket and the actions waiting for its answer."""

    def __init__(self):
        self.writer = None
        self.peer = None
        self.linked_at = 0.0
        self.pending = {}                    # id -> future of the phone's answer
        self.ids = itertools.count(1)

    def linked(self):
        """Return True while a phone is connected."""
        return self.writer is not None

    async def serve(self, reader, writer, peer, log):
        """Hold one phone's connection until it closes (a newer phone replaces an older one).

        Args:
            reader: The connection's stream reader, after the websocket handshake.
            writer: Its stream writer.
            peer: Its address, e.g. "192.168.0.42", for the log.
            log: The server's log function.
        """
        if self.writer is not None:
            try:
                self.writer.close()
            except Exception:
                pass
        self.writer, self.peer, self.linked_at = writer, peer, time.time()
        log("phone linked from", peer)
        try:
            while True:
                op, data = await ws.read_message(reader, writer, frame_timeout=90)   # the phone pings every 20 s
                if op == ws.CLOSE:
                    writer.write(ws.frame(ws.CLOSE, data[:2]))
                    break
                if op == ws.TEXT:
                    self._on_text(data, log)
                await writer.drain()
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            if self.writer is writer:
                self.writer = None
                for f in self.pending.values():
                    if not f.done():
                        f.set_result({"state": "failed", "text": "The phone went away before it answered."})
                self.pending = {}
            log("phone left", peer)

    def _on_text(self, data, log):
        try:
            msg = json.loads(data)
        except ValueError:
            return
        if msg.get("type") == "hello":
            log("phone says hello:", {k: v for k, v in msg.items() if k != "type"})
        elif msg.get("type") == "result":
            f = self.pending.pop(str(msg.get("id")), None)
            if f and not f.done():
                f.set_result({"state": str(msg.get("state") or "failed"), "text": str(msg.get("text") or "")[:300]})

    async def ask(self, action, args, said):
        """Send one action to the phone and wait for its answer.

        Args:
            action: One of ACTIONS, e.g. "set_alarm".
            args: Its details as text, e.g. {"time": "6:30 tomorrow"}.
            said: The user's words, e.g. "wake me at half six tomorrow".

        Returns:
            {"state": "done" | "tap" | "clarify" | "failed", "text": what the phone says happened}.
        """
        if action not in ACTIONS:
            return {"state": "failed", "text": "The phone can't do %r from here." % action}
        if not self.linked():
            return {"state": "failed", "text": "The phone isn't linked right now: open Nodel on it, on the same WiFi."}
        key = "a%d" % next(self.ids)
        future = asyncio.get_event_loop().create_future()
        self.pending[key] = future
        clean = {str(k): str(v) for k, v in (args or {}).items() if v not in (None, "")}
        msg = {"type": "action", "id": key, "action": action, "args": clean, "said": str(said or "")[:300]}
        try:
            self.writer.write(ws.frame(ws.TEXT, json.dumps(msg).encode()))
            await self.writer.drain()
            return await asyncio.wait_for(future, ANSWER_S)
        except asyncio.TimeoutError:
            return {"state": "failed", "text": "The phone didn't answer in time."}
        except (ConnectionError, OSError):
            return {"state": "failed", "text": "The phone's connection dropped."}
        finally:
            self.pending.pop(key, None)

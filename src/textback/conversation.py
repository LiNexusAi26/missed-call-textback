"""The text conversation after a missed call, as an explicit state machine.

missed call ─► "Sorry we missed you, what's going on?"
reply ─► triage
    life_safety ─► fixed safety instructions + page on-call now
    urgent      ─► page on-call + tell caller help is coming
    routine     ─► offer 3 real slots ─► caller picks ─► name ─► book via receptionist-mcp ─► confirm
anything unexpected ─► hand to a human, never guess
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .booking import BookingBackend, BookingError
from .triage import Triage, triage

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    phone       TEXT PRIMARY KEY,
    state       TEXT NOT NULL,
    issue       TEXT,
    level       TEXT,
    service_id  TEXT,
    offered     TEXT,
    chosen      TEXT,
    name        TEXT,
    appointment TEXT,
    opted_out   INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, phone TEXT, direction TEXT, body TEXT, at TEXT
);
"""

STOP = {"stop", "stopall", "unsubscribe", "cancel", "end", "quit"}
LIFE_SAFETY_MSG = ("If you smell gas or a CO alarm is going off, or there's smoke or fire: leave the building "
                   "now and call 911 (or your gas company's emergency line) from outside. Don't flip switches. "
                   "We're alerting our on-call technician too.")


@dataclass
class Business:
    name: str
    phone: str
    oncall_phone: str
    timezone: str = "America/New_York"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def speak_time(iso: str) -> str:
    dt = datetime.fromisoformat(iso)
    return dt.strftime("%a %b %-d at %-I:%M %p").replace(":00 ", " ")


class Textback:
    def __init__(self, business: Business, send: Callable[[str, str], None], booking: BookingBackend,
                 db: str | Path = ":memory:", triager: Callable[[str], Triage] = triage) -> None:
        self.biz = business
        self._send = send
        self.booking = booking
        self.triage = triager
        self.db = sqlite3.connect(str(db), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # ---------------------------------------------------------------- plumbing

    def send(self, to: str, body: str) -> None:
        self._send(to, body)
        self.db.execute("INSERT INTO log (phone, direction, body, at) VALUES (?, 'out', ?, ?)", (to, body, _now()))
        self.db.commit()

    def alert(self, body: str) -> None:
        self.send(self.biz.oncall_phone, body)

    def _get(self, phone: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM conversations WHERE phone=?", (phone,)).fetchone()

    def _set(self, phone: str, **fields) -> None:
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE conversations SET {cols} WHERE phone=?", (*fields.values(), phone))
        self.db.commit()

    # ---------------------------------------------------------------- events

    def missed_call(self, phone: str) -> None:
        convo = self._get(phone)
        if convo and convo["opted_out"]:
            return
        if convo and convo["state"] in ("awaiting_issue", "offering", "awaiting_name"):
            return  # already mid-conversation; don't restart it on a second missed call
        known = ""
        try:
            caller = self.booking.lookup(phone)
            if caller.get("known_caller") and caller.get("name"):
                known = f" {caller['name'].split()[0]}"
        except Exception:  # noqa: BLE001 - lookup is a nicety; never block the text
            pass
        self.db.execute("INSERT INTO conversations (phone, state, updated_at) VALUES (?, 'awaiting_issue', ?) "
                        "ON CONFLICT(phone) DO UPDATE SET state='awaiting_issue', issue=NULL, level=NULL, "
                        "service_id=NULL, offered=NULL, chosen=NULL, appointment=NULL, updated_at=excluded.updated_at",
                        (phone, _now()))
        self.db.commit()
        self.send(phone, f"Hi{known}, this is {self.biz.name}. Sorry we missed your call! What's going on? "
                         f"Text us a quick description and we'll get you taken care of. Reply STOP to opt out.")

    def inbound(self, phone: str, body: str) -> None:
        self.db.execute("INSERT INTO log (phone, direction, body, at) VALUES (?, 'in', ?, ?)", (phone, body, _now()))
        self.db.commit()
        text = body.strip()
        convo = self._get(phone)

        if text.lower().strip(" .!") in STOP:
            if convo is None:
                self.db.execute("INSERT INTO conversations (phone, state, updated_at) VALUES (?, 'closed', ?)",
                                (phone, _now()))
            self._set(phone, opted_out=1, state="closed")
            self.send(phone, f"{self.biz.name}: you're unsubscribed. Reply START to resubscribe.")
            return
        if text.lower() == "start" and convo:
            self._set(phone, opted_out=0)
            return
        if convo is None or convo["opted_out"]:
            self.alert(f"Text from {phone} (no open conversation): {body!r}")
            return

        if triage(text).level == "life_safety":  # fixed rules, on every text, not only the first one
            self._on_life_safety(phone, text)
            return

        state = convo["state"]
        if state == "awaiting_issue":
            self._on_issue(phone, text)
        elif state == "offering":
            self._on_choice(phone, convo, text)
        elif state == "awaiting_name":
            self._on_name(phone, convo, text)
        else:  # escalated, handoff, booked, closed: a person handles anything further
            self.alert(f"{phone} ({convo['name'] or 'unknown'}) texted: {body!r}  [state: {state}]")

    # ---------------------------------------------------------------- steps

    def _on_life_safety(self, phone: str, text: str) -> None:
        self.send(phone, LIFE_SAFETY_MSG)
        self.alert(f"LIFE-SAFETY call from {phone}: {text!r}. Caller told to evacuate and call 911. Call them now.")
        self._set(phone, issue=text, level="life_safety", state="escalated")

    def _on_issue(self, phone: str, text: str) -> None:
        t = self.triage(text)
        self._set(phone, issue=text, level=t.level, service_id=t.service_id)
        if t.level == "life_safety":
            self._on_life_safety(phone, text)
            return
        if t.level == "urgent":
            self.alert(f"URGENT from {phone}: {text!r}. Please call them back now.")
            self.send(phone, f"Got it, that sounds urgent. Our on-call technician has been paged and will call "
                             f"you shortly. If it gets worse, call {self.biz.phone}.")
            self._set(phone, state="escalated")
            return
        self._offer(phone, t.service_id)

    def _offer(self, phone: str, service_id: str, prefix: str = "") -> None:
        try:
            slots = self.booking.next_slots(service_id, 3)
        except Exception as exc:  # noqa: BLE001
            slots = []
            self.alert(f"Booking backend error for {phone}: {exc}")
        if not slots:
            self.send(phone, prefix + "Thanks! Someone from our team will text you shortly to find a time.")
            self.alert(f"No open slots to offer {phone}. Please follow up.")
            self._set(phone, state="handoff")
            return
        options = " ".join(f"{i}) {speak_time(s)}" for i, s in enumerate(slots, 1))
        self.send(phone, f"{prefix}We can get a tech out: {options}. Reply 1, 2 or 3, or tell us a better time.")
        self._set(phone, state="offering", offered="|".join(slots))

    def _on_choice(self, phone: str, convo: sqlite3.Row, text: str) -> None:
        slots = (convo["offered"] or "").split("|")
        m = re.fullmatch(r"\s*(?:#|option\s*)?([1-9])\s*[.!)]?\s*", text, re.I)
        if m and int(m.group(1)) <= len(slots):
            chosen = slots[int(m.group(1)) - 1]
            if convo["name"]:
                self._set(phone, chosen=chosen)
                self._book(phone, convo["name"], chosen, convo)
            else:
                self._set(phone, chosen=chosen, state="awaiting_name")
                self.send(phone, f"Great, {speak_time(chosen)}. What name should we put it under?")
            return
        # Anything else (a different time, a question): a person takes over.
        self.send(phone, "No problem. A team member will text you back shortly to sort out a time.")
        self.alert(f"{phone} needs a custom time. Issue: {convo['issue']!r}. They said: {text!r}")
        self._set(phone, state="handoff")

    def _on_name(self, phone: str, convo: sqlite3.Row, text: str) -> None:
        name = re.sub(r"^(it'?s|this is|my name is|name'?s|i'?m)\s+", "", text, flags=re.I).strip(" .!")[:60]
        if not name or len(name) < 2:
            self.send(phone, "Sorry, what name should we put the appointment under?")
            return
        self._set(phone, name=name)
        self._book(phone, name, convo["chosen"], convo)

    def _book(self, phone: str, name: str, starts_at: str, convo: sqlite3.Row) -> None:
        try:
            appt = self.booking.book(phone, name, convo["service_id"], starts_at,
                                     notes=f"Booked by text after missed call. Issue: {convo['issue']}")
        except BookingError as exc:
            self._offer(phone, convo["service_id"], prefix=f"Sorry, {exc.args[0].rstrip('.')}. ")
            return
        self._set(phone, state="booked", appointment=appt.get("appointment_id"))
        self.send(phone, f"You're booked, {name.split()[0]}: {appt.get('service', 'service visit')} on "
                         f"{speak_time(appt['starts_at'])}. We'll text when the tech is on the way. "
                         f"Need to change it? Just reply here.")
        self.alert(f"Booked by text: {name} {phone}, {speak_time(appt['starts_at'])}. Issue: {convo['issue']!r}")

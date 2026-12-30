import base64
import hashlib
import hmac
import shutil
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from textback.app import make_handler
from textback.booking import BookingError
from textback.conversation import Business, Textback
from textback.triage import triage

ONCALL = "+14045550199"
CALLER = "+14045550123"


class FakeBooking:
    def __init__(self, slots=("2026-12-08T09:00-05:00", "2026-12-08T09:30-05:00", "2026-12-08T10:00-05:00")):
        self.slots = list(slots)
        self.booked = []
        self.fail_next = None

    def next_slots(self, service_id, limit=3):
        return self.slots[:limit]

    def book(self, phone, name, service_id, starts_at, notes):
        if self.fail_next:
            msg, self.fail_next = self.fail_next, None
            self.slots.remove(starts_at)
            raise BookingError(msg)
        self.booked.append((phone, name, service_id, starts_at))
        return {"appointment_id": "apt_1", "service": "Diagnostic visit", "starts_at": starts_at}

    def lookup(self, phone):
        return {"known_caller": phone == "+14045550111", "name": "Ana Lopez"}


@pytest.fixture
def env():
    outbox, booking = [], FakeBooking()
    tb = Textback(Business("Acme HVAC", "(404) 555-0100", ONCALL), lambda to, b: outbox.append((to, b)), booking)
    return tb, outbox, booking


def to(outbox, who):
    return [b for t, b in outbox if t == who]


@pytest.mark.parametrize("text,level", [
    ("I smell gas in the basement", "life_safety"), ("CO detector going off", "life_safety"),
    ("there's smoke coming from the vent", "life_safety"), ("sparks from the outdoor unit", "life_safety"),
    ("no heat and it's freezing", "urgent"), ("water pouring through the ceiling", "urgent"),
    ("AC out and I have a newborn", "urgent"),
    ("furnace won't fire up", "urgent"),  # urgent, but must NOT be treated as a fire
    ("need a tune-up before winter", "routine"), ("thinking about a new heat pump", "routine"),
])
def test_triage_levels(text, level):
    assert triage(text).level == level


def test_service_mapping():
    assert triage("quote for a new system").service_id == "install_estimate"
    assert triage("annual maintenance").service_id == "tuneup"
    assert triage("thermostat acting weird").service_id == "diagnostic"


def test_routine_flow_books(env):
    tb, outbox, booking = env
    tb.missed_call(CALLER)
    assert "Sorry we missed your call" in to(outbox, CALLER)[-1] and "STOP" in to(outbox, CALLER)[-1]
    tb.inbound(CALLER, "AC blowing warm air")
    assert "1) Tue Dec 8 at 9 AM" in to(outbox, CALLER)[-1]
    tb.inbound(CALLER, "2")
    tb.inbound(CALLER, "my name is Dana Brooks")
    assert booking.booked == [(CALLER, "Dana Brooks", "diagnostic", "2026-12-08T09:30-05:00")]
    assert "You're booked, Dana" in to(outbox, CALLER)[-1]
    assert "Booked by text" in to(outbox, ONCALL)[-1]


@pytest.mark.parametrize("text", [
    "I'm smelling gas in my basement", "it smells of gas in here", "I smell something like gas",
    "gas is leaking", "I can smell natural gas", "the furnace is smoking", "I see a lot of smoke"])
def test_life_safety_wording_variants(text):
    assert triage(text).level == "life_safety"


@pytest.mark.parametrize("text", ["my gas water heater is leaking water", "do you install gas furnaces",
                                  "do you sell smoke detectors"])
def test_ordinary_gas_and_smoke_questions_are_not_life_safety(text):
    assert triage(text).level != "life_safety"


@pytest.mark.parametrize("earlier", [[], ["AC is blowing warm air"], ["AC is blowing warm air", "2"],
                                     ["AC is blowing warm air", "2", "Dana Brooks"]])
def test_life_safety_is_caught_at_every_step(env, earlier):
    tb, outbox, booking = env
    tb.missed_call(CALLER)
    for text in earlier:
        tb.inbound(CALLER, text)
    booked = len(booking.booked)
    tb.inbound(CALLER, "wait, I'm smelling gas")
    assert "911" in to(outbox, CALLER)[-1]
    assert "LIFE-SAFETY" in to(outbox, ONCALL)[-1]
    assert len(booking.booked) == booked


def test_life_safety_gets_fixed_instructions_and_pages(env):
    tb, outbox, booking = env
    tb.missed_call(CALLER)
    tb.inbound(CALLER, "smells like rotten eggs by the water heater")
    assert "call 911" in to(outbox, CALLER)[-1] and "leave the building" in to(outbox, CALLER)[-1]
    assert "LIFE-SAFETY" in to(outbox, ONCALL)[-1]
    assert not booking.booked
    tb.inbound(CALLER, "ok we're outside")  # further texts go to a human
    assert "we're outside" in to(outbox, ONCALL)[-1]


def test_slot_taken_reoffers(env):
    tb, outbox, booking = env
    tb.missed_call(CALLER)
    tb.inbound(CALLER, "furnace making noise")
    tb.inbound(CALLER, "1")
    booking.fail_next = "That slot was just taken. Check availability again."
    tb.inbound(CALLER, "Dana")
    last = to(outbox, CALLER)[-1]
    assert last.startswith("Sorry, That slot was just taken") and "1) Tue Dec 8 at 9:30 AM" in last
    tb.inbound(CALLER, "1")  # name already known -> books directly
    assert booking.booked[-1][3] == "2026-12-08T09:30-05:00"


def test_custom_time_hands_off(env):
    tb, outbox, _ = env
    tb.missed_call(CALLER)
    tb.inbound(CALLER, "drain is slow")
    tb.inbound(CALLER, "none of those work, can you do saturday?")
    assert "team member will text you" in to(outbox, CALLER)[-1]
    assert "custom time" in to(outbox, ONCALL)[-1]


def test_stop_and_known_caller(env):
    tb, outbox, _ = env
    tb.missed_call("+14045550111")
    assert to(outbox, "+14045550111")[-1].startswith("Hi Ana,")
    tb.inbound(CALLER, "STOP")  # STOP with no conversation still opts out
    n = len(outbox)
    tb.missed_call(CALLER)
    assert len(outbox) == n  # never texted again after STOP


def test_second_missed_call_does_not_restart(env):
    tb, outbox, _ = env
    tb.missed_call(CALLER)
    tb.inbound(CALLER, "AC broken")
    n = len(outbox)
    tb.missed_call(CALLER)
    assert len(outbox) == n


def _sig(token, url, params):
    payload = url + "".join(k + params[k] for k in sorted(params))
    return base64.b64encode(hmac.new(token.encode(), payload.encode(), hashlib.sha1).digest()).decode()


def test_twilio_webhooks(env):
    tb, outbox, _ = env
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(tb, "+14045550000", 20, "tok", None))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"

    def post(path, params, sign=True):
        url = base + path
        headers = {"X-Twilio-Signature": _sig("tok", url, params) if sign else "nope"}
        req = urllib.request.Request(url, urllib.parse.urlencode(params).encode(), headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, ""

    status, xml = post("/voice/incoming", {"From": CALLER})
    assert status == 200 and '<Dial timeout="20" action="/voice/after-dial"' in xml and "+14045550000" in xml
    assert post("/voice/after-dial", {"From": CALLER, "DialCallStatus": "no-answer"}, sign=False)[0] == 403
    assert not outbox
    status, xml = post("/voice/after-dial", {"From": CALLER, "DialCallStatus": "no-answer"})
    assert "<Say>" in xml and "Sorry we missed your call" in outbox[-1][1]
    post("/voice/after-dial", {"From": "+14045550188", "DialCallStatus": "completed"})
    assert all(t != "+14045550188" for t, _ in outbox)  # answered calls get no text
    post("/sms/inbound", {"From": CALLER, "Body": "AC is out"})
    srv.shutdown()


@pytest.mark.skipif(not shutil.which("receptionist-mcp") and __import__("importlib").util.find_spec("receptionist_mcp") is None,
                    reason="receptionist-mcp not installed")
def test_real_receptionist_mcp_over_stdio(tmp_path):
    from textback.booking import ReceptionistMCP

    backend = ReceptionistMCP(f"{sys.executable} -m receptionist_mcp --db {tmp_path / 'r.db'}")
    outbox = []
    tb = Textback(Business("Acme", "1", ONCALL), lambda t, b: outbox.append((t, b)), backend)
    tb.missed_call(CALLER)
    tb.inbound(CALLER, "AC not cooling")
    assert "1)" in outbox[-1][1]
    tb.inbound(CALLER, "1")
    tb.inbound(CALLER, "Dana")
    assert "You're booked, Dana" in outbox[-2][1]
    assert backend.lookup(CALLER)["upcoming_appointments"]  # it's in the shared calendar

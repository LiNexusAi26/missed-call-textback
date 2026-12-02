"""Twilio webhooks.

POST /voice/incoming    ring the business line; if nobody picks up, Twilio calls /voice/after-dial
POST /voice/after-dial  missed? -> text the caller and start the conversation
POST /sms/inbound       caller's replies

    textback serve --port 8080
    textback demo
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

from .booking import ReceptionistMCP
from .conversation import Business, Textback
from .triage import triage, triage_with_claude

MISSED = {"no-answer", "busy", "failed", "canceled"}


def verify_twilio_signature(auth_token: str, url: str, params: dict[str, str], signature: str) -> bool:
    payload = url + "".join(k + params[k] for k in sorted(params))
    expected = base64.b64encode(hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()).decode()
    return hmac.compare_digest(expected, signature or "")


def twilio_sender(account_sid: str, auth_token: str, from_number: str):
    url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"
    auth = base64.b64encode(f"{account_sid}:{auth_token}".encode()).decode()

    def send(to: str, body: str) -> None:
        data = urllib.parse.urlencode({"To": to, "From": from_number, "Body": body}).encode()
        req = urllib.request.Request(url, data=data, headers={"Authorization": f"Basic {auth}"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()

    return send


def twiml(inner: str = "") -> bytes:
    return f'<?xml version="1.0" encoding="UTF-8"?><Response>{inner}</Response>'.encode()


def make_handler(tb: Textback, ring_number: str, ring_seconds: int, auth_token: str | None, public_url: str | None):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", 0))
            params = dict(urllib.parse.parse_qsl(self.rfile.read(length).decode()))
            if auth_token:
                url = (public_url or f"http://{self.headers['Host']}") + self.path
                if not verify_twilio_signature(auth_token, url, params, self.headers.get("X-Twilio-Signature", "")):
                    self.send_error(403, "bad signature")
                    return
            path = self.path.split("?")[0]
            caller = params.get("From", "")
            if path == "/voice/incoming":
                body = twiml(f'<Dial timeout="{ring_seconds}" action="/voice/after-dial" method="POST">'
                             f"<Number>{escape(ring_number)}</Number></Dial>")
            elif path == "/voice/after-dial":
                if params.get("DialCallStatus") in MISSED and caller:
                    tb.missed_call(caller)
                    body = twiml(f"<Say>Sorry we missed you. We just sent you a text message, so you can reply "
                                 f"there and we'll get you scheduled.</Say><Hangup/>")
                else:
                    body = twiml("<Hangup/>")
            elif path == "/sms/inbound":
                if caller:
                    tb.inbound(caller, params.get("Body", ""))
                body = twiml()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/xml")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return Handler


def serve(port: int) -> None:
    env = os.environ
    biz = Business(env.get("BUSINESS_NAME", "Peachtree Comfort HVAC"), env.get("BUSINESS_PHONE", ""),
                   oncall_phone=env["ONCALL_PHONE"])
    sender = twilio_sender(env["TWILIO_ACCOUNT_SID"], env["TWILIO_AUTH_TOKEN"], env["TWILIO_FROM"])
    booking = ReceptionistMCP(env.get("RECEPTIONIST_MCP", "receptionist-mcp"))
    tb = Textback(biz, sender, booking, env.get("TEXTBACK_DB", "textback.db"),
                  triager=triage_with_claude if env.get("ANTHROPIC_API_KEY") else triage)
    handler = make_handler(tb, env["RING_NUMBER"], int(env.get("RING_SECONDS", "20")),
                           env["TWILIO_AUTH_TOKEN"], env.get("PUBLIC_URL"))
    print(f"Listening on 127.0.0.1:{port}. Set your Twilio number's voice webhook to /voice/incoming "
          f"and SMS webhook to /sms/inbound.")
    ThreadingHTTPServer(("127.0.0.1", port), handler).serve_forever()


def demo(receptionist_cmd: str) -> None:
    oncall = "+14045550199"

    def send(to, body):
        who = "ON-CALL TECH" if to == oncall else to
        print(f"  [SMS -> {who}] {body}")

    tb = Textback(Business("Peachtree Comfort HVAC", "(404) 555-0100", oncall), send,
                  ReceptionistMCP(receptionist_cmd))
    script = [
        ("missed", "+14045550123", None), ("in", "+14045550123", "AC is blowing warm air upstairs"),
        ("in", "+14045550123", "2"), ("in", "+14045550123", "It's Dana Brooks"),
        ("missed", "+14045550177", None), ("in", "+14045550177", "I smell gas near the furnace"),
        ("missed", "+14045550166", None), ("in", "+14045550166", "no heat and my mom is elderly"),
    ]
    for kind, phone, text in script:
        if kind == "missed":
            print(f"\n(missed call from {phone})")
            tb.missed_call(phone)
        else:
            print(f"  [{phone} replies] {text}")
            tb.inbound(phone, text)


def main() -> None:
    p = argparse.ArgumentParser(prog="textback")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=8080)
    d = sub.add_parser("demo")
    d.add_argument("--receptionist", default=f"{sys.executable} -m receptionist_mcp --db /tmp/textback-demo.db",
                   help="command (or URL) for receptionist-mcp")
    args = p.parse_args()
    serve(args.port) if args.cmd == "serve" else demo(args.receptionist)


if __name__ == "__main__":
    main()

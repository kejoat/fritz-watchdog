# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 kejoat
"""Login behaviour of the TR-064 client against a fake digest-auth box on the loopback interface.

Counts refused logins (requests with credentials that the box rejects): every one counts towards the
box's lockout. No real box is involved. Run: python -m unittest discover -s tests -v
"""

import hashlib
import http.server
import os
import re
import sys
import threading
import unittest
import urllib.error

os.environ.update(FRITZ_HOST="127.0.0.1", FRITZ_USER="tester", FRITZ_PASSWORD="right-pw", FRITZ_TLS="0")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import fritz_watchdog as fw  # noqa: E402
import tr064  # noqa: E402

REALM, USER, PASSWORD = "fake-box", "tester", "right-pw"
SERVICES = {"Layer3Forwarding1": "Layer3Forwarding:1", "WANIPConnection1": "WANIPConnection:1",
            "WANCommonInterfaceConfig1": "WANCommonInterfaceConfig:1",
            "X_AVM-DE_WANMobileConnection1": "X_AVM-DE_WANMobileConnection:1"}
ANSWERS = {"GetDefaultConnectionService": "<NewDefaultConnectionService>1.WANIPConnection.1</NewDefaultConnectionService>",
           "GetStatusInfo": "<NewConnectionStatus>Connected</NewConnectionStatus><NewUptime>5</NewUptime>",
           "GetCommonLinkProperties": "<NewWANAccessType>Ethernet</NewWANAccessType>",
           "GetInfoEx": "<NewCurrentAccessTechnology>5G</NewCurrentAccessTechnology>"}


def md5(text):
    return hashlib.md5(text.encode()).hexdigest()


class FakeBox:
    """HTTP server with MD5 digest auth on the control URLs (the description files are open, like on a box)."""

    def __init__(self, password=PASSWORD):
        self.password = password
        self.refused = 0         # requests with credentials that were rejected
        self.challenges = 0      # requests without credentials (the normal first step of a login)
        self.served = []         # actions answered
        self.no_right = ()       # actions this user may not call (HTTP 403)
        self.generation = 0      # current nonce is "n<generation>"
        self.expire_next = False  # answer the next valid login with stale=true and a new nonce
        box = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/tr64desc.xml":
                    items = "".join(
                        f"<service><serviceType>urn:dslforum-org:service:{t}</serviceType>"
                        f"<serviceId>urn:{n}-com:serviceId:{n}</serviceId><controlURL>/ctl/{n}</controlURL>"
                        f"<SCPDURL>/scpd/{n}.xml</SCPDURL></service>" for n, t in SERVICES.items())
                    self.reply(200, f'<root xmlns="urn:dslforum-org:device-1-0"><device><serviceList>{items}'
                                    "</serviceList></device></root>")
                else:
                    self.reply(200, '<scpd xmlns="urn:dslforum-org:service-1-0"></scpd>')

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if not box.authorized(self.headers.get("Authorization"), "POST", self.path):
                    nonce = f"n{box.generation}"
                    stale = ", stale=true" if box.stale_pending else ""
                    box.stale_pending = False
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", f'Digest realm="{REALM}", nonce="{nonce}", '
                                     f'qop="auth", algorithm=MD5{stale}')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                action = self.headers["SOAPAction"].strip('"').split("#")[-1]
                if action in box.no_right:
                    self.reply(403, "")
                    return
                box.served.append(action)
                self.reply(200, '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
                                f'<u:{action}Response xmlns:u="x">{ANSWERS.get(action, "")}</u:{action}Response>'
                                "</s:Body></s:Envelope>")

            def reply(self, code, text):
                data = text.encode()
                self.send_response(code)
                self.send_header("Content-Type", "text/xml")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.stale_pending = False
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def authorized(self, header, method, path):
        if not header:
            self.challenges += 1
            return False
        f = dict(re.findall(r'(\w+)="?([^",]+)"?', header))
        ha1 = md5(f"{USER}:{REALM}:{self.password}")
        want = md5(f"{ha1}:{f.get('nonce')}:{f.get('nc')}:{f.get('cnonce')}:auth:{md5(f'{method}:{path}')}")
        if f.get("username") != USER or f.get("response") != want or f.get("nonce") != f"n{self.generation}":
            self.refused += 1
            return False
        if self.expire_next:  # valid login, but the nonce ran out meanwhile
            self.expire_next = False
            self.stale_pending = True
            self.generation += 1
            return False
        return True

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class LoginTests(unittest.TestCase):
    def setUp(self):
        self.box = FakeBox()
        self.addCleanup(self.box.close)
        os.environ["FRITZ_TR064_PORT"] = str(self.box.port)
        os.environ["FRITZ_PASSWORD"] = PASSWORD
        self.addCleanup(os.environ.pop, "FRITZ_TR064_PORT", None)

    def wrong_password(self):
        os.environ["FRITZ_PASSWORD"] = "wrong-pw"

    def test_right_password_works(self):
        res = fw.FritzBox().status()
        self.assertEqual((res["status"], res["access_type"], res["mobile_tech"]), ("Connected", "Ethernet", "5G"))
        self.assertEqual(self.box.refused, 0)

    def test_wrong_password_single_refusal_per_call(self):
        self.wrong_password()
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            tr064.Tr064().call("WANIPConnection1", "GetStatusInfo")
        self.assertEqual(ctx.exception.code, 401)
        self.assertEqual(self.box.refused, 1)

    def test_status_stops_after_first_refusal_auto_service(self):
        self.wrong_password()
        with self.assertRaises(fw.BoxAuthError):
            fw.FritzBox().status()
        self.assertEqual(self.box.refused, 1)
        self.assertEqual(self.box.served, [])

    def test_status_stops_after_first_refusal_fixed_service(self):
        self.wrong_password()
        with self.assertRaises(fw.BoxAuthError):
            fw.FritzBox("WANIPConnection1").status()
        self.assertEqual(self.box.refused, 1)

    def test_missing_right_for_optional_values_keeps_status(self):
        # the watchdog must still be able to reconnect, only these details are missing
        self.box.no_right = ("GetCommonLinkProperties", "GetInfoEx")
        res = fw.FritzBox().status()
        self.assertEqual(res["status"], "Connected")
        self.assertNotIn("access_type", res)
        self.assertNotIn("mobile_tech", res)

    def test_stale_nonce_is_retried_once(self):
        client = tr064.Tr064()
        self.assertEqual(client.call("WANIPConnection1", "GetStatusInfo")["NewUptime"], "5")
        self.box.expire_next = True
        res = client.call("WANIPConnection1", "GetStatusInfo")
        self.assertEqual(res["NewUptime"], "5")
        self.assertEqual(self.box.refused, 0)  # an expired nonce is no wrong login

    def test_repeated_stale_is_not_retried_again(self):
        client = tr064.Tr064()
        client.call("WANIPConnection1", "GetStatusInfo")
        self.box.expire_next = True
        orig = self.box.authorized

        def always_stale(header, method, path):  # the box keeps expiring the nonce
            if header:
                self.box.expire_next = True
            return orig(header, method, path)
        self.box.authorized = always_stale
        before = self.box.refused
        with self.assertRaises(urllib.error.HTTPError):
            client.call("WANIPConnection1", "GetStatusInfo")
        self.assertLessEqual(self.box.refused - before, 1)


class PauseTests(unittest.TestCase):
    """A lasting outage with a wrong password: one query per minute must not keep adding refused logins."""

    def make(self, refuse):
        class Box:
            queries = 0

            def status(self):
                Box.queries += 1
                raise fw.BoxAuthError("HTTP 401 Unauthorized", refused=refuse)

        clock = [1_000_000.0]
        cfg = fw.Config(dry_run=False, fail_rounds=1)
        wd = fw.Watchdog(cfg, Box(), probe=lambda: (False, {}), clock=lambda: clock[0], sleep=lambda s: None)
        return wd, Box, clock

    def test_pause_after_refused_login(self):
        wd, box, clock = self.make(refuse=True)
        for _ in range(20):  # 20 minutes
            self.assertEqual(wd.round(), "box_auth_failed")
            clock[0] += 60
        self.assertEqual(box.queries, 2)  # at 0 min and again after the 10 minute pause

    def test_no_pause_without_login_refusal(self):  # e.g. 503 or 606: asked again every round
        wd, box, clock = self.make(refuse=False)
        for _ in range(5):
            wd.round()
            clock[0] += 60
        self.assertEqual(box.queries, 5)


if __name__ == "__main__":
    unittest.main()

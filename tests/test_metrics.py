# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 kejoat
"""Tests for the metrics endpoint and the box collector, against a fake FRITZ!Box on the loopback interface."""

import contextlib
import hashlib
import http.server
import io
import json
import os
import re
import socket
import sys
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import fritz_common as fc  # noqa: E402
import fritz_watchdog as fw  # noqa: E402
import watchdog_metrics as wm  # noqa: E402

USER, PASSWORD = "watchdog", "correct-horse"
SECRETS = (PASSWORD, "999991234567890", "203.0.113.7", "SERIAL123", "abc123-a2")  # must never be exported

CELLS = """<CellList>
 <Cell><Index>0</Index><Connected>none</Connected><PhysicalId>11</PhysicalId><Rsrq>-8</Rsrq><RSRP>-61</RSRP></Cell>
 <Cell><Index>4</Index><Connected>primary</Connected><CellType>nr5g</CellType><PhysicalId>123</PhysicalId>
  <Distance>1000</Distance><Rsrq>-10</Rsrq><RSRP>-78</RSRP><Cellid>abc123-a2</Cellid></Cell></CellList>"""
ANTENNAS = """<div>203.0.113.7<table id="other"><tr><td>x</td></tr></table>
<table id="uiAntennaTable"><tr><th></th><th></th><th>RSRP</th><th>SINR</th><th>RSRQ</th></tr>
<tr><td>Antenne 1 (rechts)</td><td></td><td>-81 dBm</td><td>5 dB</td><td>-11 dB</td></tr>
<tr><td>Antenna 2 (left)</td><td></td><td>-79 dBm</td><td>-2 dB</td><td>-</td></tr></table></div>"""
OVERVIEW = {"data": {"connectionData": {"middleBox": {"details": [
    {"text": "Cell 1:", "value": "3.6 GHz (n78) / TDD 100 MHz / SISO"},
    {"text": "Cell 2:", "value": "1800 MHz (B3) / FDD 15 MHz / 2x2 MIMO"}]}}}}


class FakeBox(http.server.ThreadingHTTPServer):
    """TR-064 (digest login) and web UI (SID login) of a mobile box. Counts every HTTP request."""

    daemon_threads = True

    def __init__(self, mobile=True, password=PASSWORD, page_right=True):
        super().__init__(("127.0.0.1", 0), FakeBoxHandler)
        self.mobile, self.password, self.page_right = mobile, password, page_right
        self.requests, self.refused, self.web_logins, self.blocktime = 0, 0, 0, 0
        self.sids = set()
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def actions(self):
        out = {"GetDefaultConnectionService": {"NewDefaultConnectionService": "1.WANIPConnection.1"},
               "GetStatusInfo": {"NewConnectionStatus": "Connected", "NewUptime": 100,
                                 "NewLastConnectionError": "ERROR_NONE"},
               "GetTotalBytesReceived": {"NewTotalBytesReceived": 6000000000000},
               "GetTotalBytesSent": {"NewTotalBytesSent": 5000000000000}}
        if self.mobile:
            out["GetInfoEx"] = {
                "NewIMSI": "999991234567890", "NewSerialNumber": "SERIAL123", "NewCurrentAccessTechnology": "5G-SA",
                "NewSignalRSRP0": "rx2=-78,rx3=,main=-78,rx1=-81,cell=4", "NewSignalRSRP1": "rx1=,main=",
                "NewCellList": CELLS}
        return out


class FakeBoxHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, text, code=200, headers=()):
        data = text.encode()
        self.send_response(code)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.server.requests += 1
        if self.path == "/tr64desc.xml":
            names = ["Layer3Forwarding", "WANIPConnection", "WANCommonInterfaceConfig"]
            names += ["X_AVM-DE_WANMobileConnection"] if self.server.mobile else []
            self.reply('<root xmlns="urn:dslforum-org:device-1-0">' + "".join(
                f"<service><serviceType>urn:dslforum-org:service:{n}:1</serviceType><serviceId>urn:x:serviceId:{n}1"
                f"</serviceId><controlURL>/c/{n}</controlURL><SCPDURL>/s.xml</SCPDURL></service>"
                for n in names) + "</root>")
        elif self.path.startswith("/login_sid.lua"):
            self.session_info(fc.INVALID_SID)
        else:
            self.reply("", 404)

    def session_info(self, sid):
        self.reply(f"<SessionInfo><SID>{sid}</SID><Challenge>2$10$5a17$10$5a18</Challenge>"
                   f"<BlockTime>{self.server.blocktime}</BlockTime></SessionInfo>")

    def do_POST(self):
        box = self.server
        box.requests += 1
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        form = dict(urllib.parse.parse_qsl(body))
        if self.path.startswith("/login_sid.lua"):
            box.web_logins += 1
            if form["response"] != fc.pbkdf2_response("2$10$5a17$10$5a18", box.password):
                box.refused += 1
                self.session_info(fc.INVALID_SID)
                return
            sid = f"{box.web_logins:016x}"
            box.sids.add(sid)
            self.session_info(sid)
        elif self.path == "/data.lua":
            if form["sid"] not in box.sids or not box.page_right:
                self.reply("<!DOCTYPE html><html>login</html>")
            else:
                self.reply(ANTENNAS if form["page"] == "lteInfo" else json.dumps(OVERVIEW))
        else:
            self.soap()

    def soap(self):
        sent = dict(re.findall(r'(\w+)="?([^",]+)"?', self.headers.get("Authorization", "")))
        if sent:
            def md5(text):
                return hashlib.md5(text.encode()).hexdigest()
            good = md5(":".join([md5(f"{USER}:box:{self.server.password}"), sent["nonce"], sent["nc"], sent["cnonce"],
                                 sent["qop"], md5(f"POST:{self.path}")]))
            if sent["response"] != good:
                self.server.refused += 1
                sent = None
        if not sent:
            self.reply("", 401, [("WWW-Authenticate", 'Digest realm="box", nonce="abc", algorithm=MD5, qop="auth"')])
            return
        action = self.headers["SOAPAction"].strip('"').split("#")[1]
        result = self.server.actions().get(action)
        if result is None:
            self.reply("<e><errorCode>401</errorCode><errorDescription>Invalid Action</errorDescription></e>", 500)
            return
        inner = "".join(f"<{k}>{str(v).replace('<', '&lt;')}</{k}>" for k, v in result.items())
        self.reply('<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
                   f"<r>{inner}</r></s:Body></s:Envelope>")


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def text_of(collector):
    return wm.render(collector.samples())


class CollectorTests(unittest.TestCase):
    def collector(self, **kwargs):
        box = FakeBox(**kwargs)
        self.addCleanup(box.server_close)
        self.addCleanup(box.shutdown)
        port = box.server_address[1]
        fake = {"FRITZ_HOST": "127.0.0.1", "FRITZ_USER": USER, "FRITZ_PASSWORD": PASSWORD, "FRITZ_TLS": "0",
                "FRITZ_TIMEOUT": "5", "FRITZ_TR064_PORT": str(port)}
        for patch in (mock.patch.object(fc, "setting", lambda name, default=None: fake.get(name, default)),
                      mock.patch.object(fc, "base_url", lambda: f"http://127.0.0.1:{port}")):
            patch.start()
            self.addCleanup(patch.stop)
        self.log = io.StringIO()
        clock = Clock()
        return wm.BoxCollector(fw.Config(), fw, clock=clock), box, clock

    def cycles(self, collector, clock, n=1):
        """Run n cycles; returns the number of box requests of each."""
        box_requests = []
        for _ in range(n):
            before = self.box.requests
            with contextlib.redirect_stdout(self.log):
                collector.collect()
            box_requests.append(self.box.requests - before)
            clock.t += 60
        return box_requests

    def test_values_of_a_mobile_box(self):
        collector, self.box, clock = self.collector()
        self.cycles(collector, clock, 4)
        text = text_of(collector)
        for line in ("fritz_box_up 1.0", "fritz_box_login_refused 0.0", "fritz_box_radio_page_up 1.0",
                     "fritz_box_wan_connected 1.0", "fritz_box_wan_uptime_seconds 100.0",
                     "fritz_box_wan_receive_bytes_total 6000000000000.0",
                     "fritz_box_wan_transmit_bytes_total 5000000000000.0",
                     'fritz_box_mobile_info{technology="5G-SA"} 1.0',
                     'fritz_box_mobile_rsrp_dbm{carrier="1",antenna="1"} -81.0',
                     'fritz_box_mobile_rsrp_dbm{carrier="1",antenna="2"} -78.0',
                     'fritz_box_mobile_sinr_db{antenna="1"} 5.0', 'fritz_box_mobile_sinr_db{antenna="2"} -2.0',
                     'fritz_box_mobile_rsrq_db{antenna="1"} -11.0',
                     'fritz_box_mobile_cell_rsrp_dbm{cell="primary"} -78.0',
                     'fritz_box_mobile_cell_rsrq_db{cell="primary"} -10.0',
                     'fritz_box_mobile_cell_pci{cell="primary"} 123.0',
                     'fritz_box_mobile_carrier_info{carrier="1",band="n78",duplex="TDD",antennas="SISO"} 1.0',
                     'fritz_box_mobile_carrier_info{carrier="2",band="b3",duplex="FDD",antennas="2x2"} 1.0',
                     'fritz_box_mobile_carrier_bandwidth_hertz{carrier="1"} 100000000.0'):
            self.assertIn(line + "\n", text)
        self.assertNotIn('antenna="3"', text)                        # no value from the box, no sample
        self.assertNotIn('fritz_box_mobile_rsrq_db{antenna="2"}', text)
        names = [ln.rpartition(" ")[0] for ln in text.splitlines() if not ln.startswith("#")]
        self.assertEqual(len(names), len(set(names)))                # no duplicate series

    def test_request_budget_and_one_login(self):
        collector, self.box, clock = self.collector()
        requests = self.cycles(collector, clock, 30)
        self.assertLess(max(requests), 10)
        self.assertEqual((self.box.web_logins, self.box.refused), (1, 0))

    def test_expired_session_logs_in_once_more(self):
        collector, self.box, clock = self.collector()
        requests = self.cycles(collector, clock, 4)
        self.box.sids.clear()
        requests += self.cycles(collector, clock, 1)
        self.assertNotIn("sinr", text_of(collector))
        requests += self.cycles(collector, clock, 3)
        self.assertIn("sinr", text_of(collector))
        self.assertLess(max(requests), 10)
        self.assertEqual(self.box.web_logins, 2)

    def test_nothing_private_is_exported_or_logged(self):
        collector, self.box, clock = self.collector()
        self.cycles(collector, clock, 4)
        text = text_of(collector)
        self.assertIn("sinr", text)
        self.box.password = "changed"
        self.cycles(collector, clock, 2)
        for secret in SECRETS:
            self.assertNotIn(secret, text + text_of(collector) + self.log.getvalue())

    def test_refused_login_is_tried_once_then_paused(self):
        collector, self.box, clock = self.collector(password="other")
        self.cycles(collector, clock, 59)
        self.assertEqual(self.box.refused, 1)
        self.assertIn("fritz_box_up 0.0\n", text_of(collector))
        self.assertIn("fritz_box_login_refused 1.0\n", text_of(collector))
        self.cycles(collector, clock, 2)                             # second try after an hour
        self.assertEqual(self.box.refused, 2)
        self.cycles(collector, clock, 115)                           # then two hours
        self.assertEqual(self.box.refused, 2)
        self.cycles(collector, clock, 7 * 24 * 60)                   # in the end once a day
        self.assertLess(self.box.refused, 15)
        self.box.password = PASSWORD
        clock.t += wm.PAUSE_MAX
        self.cycles(collector, clock, 1)
        self.assertIn("fritz_box_up 1.0\n", text_of(collector))
        self.assertIn("fritz_box_login_refused 0.0\n", text_of(collector))

    def test_missing_web_right_keeps_the_tr064_values(self):
        collector, self.box, clock = self.collector(page_right=False)
        self.cycles(collector, clock, 30)
        text = text_of(collector)
        self.assertEqual(self.box.web_logins, 1)
        for line in ("fritz_box_up 1.0", "fritz_box_login_refused 1.0", "fritz_box_radio_page_up 0.0",
                     'fritz_box_mobile_rsrp_dbm{carrier="1",antenna="1"} -81.0'):
            self.assertIn(line + "\n", text)

    def test_block_time_is_respected(self):
        collector, self.box, clock = self.collector()
        self.box.blocktime = 64
        self.cycles(collector, clock, 30)
        self.assertEqual(self.box.web_logins, 0)

    def test_box_without_mobile_radio(self):
        collector, self.box, clock = self.collector(mobile=False)
        requests = self.cycles(collector, clock, 6)
        text = text_of(collector)
        self.assertIn("fritz_box_wan_connected 1.0\n", text)
        self.assertIn("fritz_box_wan_receive_bytes_total", text)
        self.assertNotIn("mobile", text)
        self.assertNotIn("radio", text)
        self.assertEqual(self.box.web_logins, 0)
        self.assertLess(max(requests), 10)

    def test_unreachable_box_leaves_no_stale_values(self):
        collector, self.box, clock = self.collector()
        self.cycles(collector, clock, 3)
        with mock.patch.object(wm.BoxCollector, "_query", side_effect=fw.BoxError("timed out")):
            self.cycles(collector, clock, 5)
        text = text_of(collector)
        self.assertIn("fritz_box_up 0.0\n", text)
        self.assertIn('fritz_box_query_failures_total{reason="error"} 5.0\n', text)
        self.assertNotIn("fritz_box_wan", text)
        events = [json.loads(line)["event"] for line in self.log.getvalue().splitlines()]
        self.assertEqual(events.count("metrics_box_failed"), 1)      # a lasting problem is logged once
        self.cycles(collector, clock, 1)
        self.assertIn("fritz_box_wan_connected 1.0\n", text_of(collector))

    def test_hanging_collector_hides_old_values(self):
        collector, self.box, clock = self.collector()
        self.cycles(collector, clock, 3)
        clock.t += 600
        self.assertNotIn("fritz_box_wan", text_of(collector))


class ParserTests(unittest.TestCase):
    def test_signal_formats(self):
        self.assertEqual(wm.parse_signal("-95"), {"main": -95.0})    # plain number of older firmware
        for nothing in (None, "", "0", "rx1=,main="):
            self.assertEqual(wm.parse_signal(nothing), {})

    def test_garbage_gives_no_samples(self):
        for page in ("", "{}", "[]", "null", '{"data": {"connectionData": null}}', "<html>"):
            self.assertEqual(wm.parse_carriers(page), [])
            self.assertEqual(wm.parse_antennas(page), [])
        self.assertEqual(len(wm.parse_mobile({"NewCellList": "<broken"})), 1)

    def test_probe_labels_hide_login_data(self):
        probes = ["tcp:1.1.1.1:443", "https://me:secret@example.org/a?token=secret", "https://example.org/a?x=2"]
        labels = list(wm.probe_labels(probes).values())
        self.assertEqual(labels, ["tcp:1.1.1.1:443", "https://example.org/a", "https://example.org/a#"])


class Box:
    """Box of the watchdog loop: refuses actions."""

    def status(self):
        return {"service": "WANIPConnection1", "status": "Connected"}

    def action(self, service, action):
        raise fw.BoxError("no")


class EndpointTests(unittest.TestCase):
    def setUp(self):
        self.out = io.StringIO()
        redirect = contextlib.redirect_stdout(self.out)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]

    def watchdog(self, **overrides):
        cfg = fw.Config(dry_run=False, fail_rounds=3, reconnect_settle=0, metrics_port=self.port, **overrides)
        self.online = True

        def probe():
            wd.probe_results.update({cfg.probes[0]: (self.online, 0.0234)})
            return self.online, {}
        wd = fw.Watchdog(cfg, Box(), probe=probe, sleep=lambda s: None)
        return wd

    def get(self, path="/metrics", **kwargs):
        for _ in range(100):
            try:
                with urllib.request.urlopen(
                        urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", **kwargs), timeout=10) as resp:
                    return resp.read().decode()
            except urllib.error.HTTPError:
                raise
            except OSError:
                time.sleep(0.02)
        self.fail("endpoint did not start")

    def wait_for(self, text):
        for _ in range(100):
            if text in self.out.getvalue():
                return
            time.sleep(0.02)
        self.fail(f"{text} not logged: {self.out.getvalue()}")

    def test_watchdog_values(self):
        wd = self.watchdog()
        fw.start_metrics(wd.cfg, wd)
        self.assertNotIn("internet_up", self.get())                  # nothing checked yet
        wd.round()
        text = self.get()
        for line in ("fritz_watchdog_internet_up 1.0", 'fritz_watchdog_state{state="online"} 1.0',
                     'fritz_watchdog_probe_success{probe="tcp:1.1.1.1:443"} 1.0',
                     'fritz_watchdog_probe_duration_seconds{probe="tcp:1.1.1.1:443"} 0.0234',
                     "fritz_watchdog_outages_total 0.0"):
            self.assertIn(line + "\n", text)
        self.assertNotIn("fritz_box", text)                          # METRICS_BOX is off
        self.online = False
        for _ in range(5):
            wd.round()
        text = self.get()
        for line in ("fritz_watchdog_internet_up 0.0", 'fritz_watchdog_state{state="outage"} 1.0',
                     'fritz_watchdog_state{state="online"} 0.0', "fritz_watchdog_fail_streak 5.0",
                     "fritz_watchdog_outages_total 1.0", 'fritz_watchdog_checks_total{result="failed"} 5.0',
                     'fritz_watchdog_actions_total{action="reconnect"} 1.0',
                     'fritz_watchdog_actions_total{action="reboot"} 0.0',
                     "fritz_watchdog_action_failures_total 1.0"):
            self.assertIn(line + "\n", text)
        self.assertNotIn("probe_duration_seconds{", text)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/")
        self.assertEqual(ctx.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get(data=b"x")
        self.assertEqual(ctx.exception.code, 501)

    def test_hanging_box_delays_neither_checks_nor_scrapes(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def hang(collector, sleep=None):
            started.set()
            release.wait(30)
        wd = self.watchdog(metrics_box=True)
        with mock.patch.object(wm.BoxCollector, "run", hang):
            fw.start_metrics(wd.cfg, wd)
            self.assertTrue(started.wait(5))
            begin = time.monotonic()
            self.assertEqual(wd.round(), "online")
            self.assertIn("fritz_box_up 0.0\n", self.get())
            self.assertLess(time.monotonic() - begin, 3)

    def test_stalled_client_does_not_stop_the_watchdog(self):
        wd = self.watchdog()
        with mock.patch.object(wm, "CLIENT_TIMEOUT", 0.5):
            fw.start_metrics(wd.cfg, wd)
            self.get()
        with socket.create_connection(("127.0.0.1", self.port)):     # connects and sends nothing
            self.assertEqual(wd.round(), "online")
            self.assertIn("internet_up 1.0", self.get())             # answered once the stalled one is dropped

    def test_port_in_use_is_only_logged(self):
        with socket.socket() as blocker:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):               # Windows: otherwise both could bind
                blocker.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            blocker.bind(("", self.port))
            blocker.listen()
            wd = self.watchdog()
            fw.start_metrics(wd.cfg, wd)
            self.wait_for("metrics_disabled")
            self.assertEqual(wd.round(), "online")

    def test_missing_file_is_only_logged(self):
        wd = self.watchdog()
        with mock.patch.dict(sys.modules, {"watchdog_metrics": None}):
            fw.start_metrics(wd.cfg, wd)
        self.assertIn("metrics_disabled", self.out.getvalue())

    def test_off_by_default(self):
        with mock.patch.object(fw, "_env", lambda name, default: default):
            cfg = fw.Config.from_env()
        self.assertEqual((cfg.metrics_port, cfg.metrics_box, cfg.metrics_box_interval), (0, False, 60))
        with mock.patch.object(threading.Thread, "start") as thread_start:
            fw.start_metrics(cfg, fw.Watchdog(cfg, Box()))
        thread_start.assert_not_called()

    def test_settings_are_checked(self):
        for name, bad in (("METRICS_PORT", "70000"), ("METRICS_PORT", "x"), ("METRICS_BOX_INTERVAL", "30")):
            with mock.patch.object(fw, "_env", lambda n, default: bad if n == name else default), \
                    self.assertRaises(fw.ConfigError):
                fw.Config.from_env()


if __name__ == "__main__":
    unittest.main()

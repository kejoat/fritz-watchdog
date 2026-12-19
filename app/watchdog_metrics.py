# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 kejoat
"""Optional Prometheus endpoint of fritz-watchdog (GET /metrics). Loaded only when METRICS_PORT is set.

Two daemon threads, both without influence on the watchdog loop: the HTTP server only renders values that are already
in memory, and the box collector (METRICS_BOX=1) asks the box on its own schedule with its own connections. A scrape
never causes a request to the box. Errors end up in metrics and log lines, never in the loop.

Box requests per cycle: at most 9 (a TR-064 call is two HTTP requests because of the digest challenge).
  always           WAN status (2), on mobile boxes also signal and cells (2) and the web page with SINR/RSRQ (1)
  every 2nd cycle  byte counters (4), in the other cycles the web page with the bands (1)
The web session is kept; a new login (2) replaces the byte counters of that cycle.

Never exported: credentials, external IP, SIM and device identifiers, cell ids (only the physical cell id, as a value).
"""

from __future__ import annotations

import hashlib
import html.parser
import http.server
import json
import os
import platform
import re
import socketserver
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import fritz_common as fc
from tr064 import Tr064

MOBILE_SERVICE = "X_AVM-DE_WANMobileConnection1"
STATES = ("starting", "online", "degraded", "outage", "box_auth_failed", "box_unreachable")
CLIENT_TIMEOUT = 5                    # seconds a scraper may stall
PAUSE_FIRST, PAUSE_MAX = 3600, 86400  # after a refused login; repeated failures make the box block all logins

METRICS = {  # name: (type, help)
    "fritz_watchdog_build_info": ("gauge", "Always 1; source = hash of the .py files, changes with every update"),
    "fritz_watchdog_config_info": ("gauge", "Always 1; the main settings as labels"),
    "fritz_watchdog_start_time_seconds": ("gauge", "Unix time of the start (counters begin at 0 here)"),
    "fritz_watchdog_internet_up": ("gauge", "1 if the last check found the internet reachable"),
    "fritz_watchdog_state": ("gauge", "1 for the current state, 0 for the others"),
    "fritz_watchdog_fail_streak": ("gauge", "Failed checks in a row"),
    "fritz_watchdog_last_check_timestamp_seconds": ("gauge", "Unix time of the last finished check"),
    "fritz_watchdog_last_ok_timestamp_seconds": ("gauge", "Unix time of the last successful check"),
    "fritz_watchdog_checks_total": ("counter", "Finished checks by result"),
    "fritz_watchdog_outages_total": ("counter", "Outages (FAIL_ROUNDS failed checks in a row)"),
    "fritz_watchdog_actions_total": ("counter", "Actions on the box, also those only logged with DRY_RUN=1"),
    "fritz_watchdog_action_failures_total": ("counter", "Actions the box refused or did not answer"),
    "fritz_watchdog_probe_success": ("gauge", "1 if the probe succeeded in the last check"),
    "fritz_watchdog_probe_duration_seconds": ("gauge", "Duration of the probe, only if it succeeded"),
    "fritz_box_up": ("gauge", "1 if the last query of the box succeeded"),
    "fritz_box_login_refused": ("gauge", "1 while the box refuses the login or a right (queries are paused)"),
    "fritz_box_radio_page_up": ("gauge", "Mobile boxes: 1 if SINR and RSRQ could be read from the web UI"),
    "fritz_box_query_failures_total": ("counter", "Failed queries of the box by reason"),
    "fritz_box_last_success_timestamp_seconds": ("gauge", "Unix time of the last successful query"),
    "fritz_box_wan_connected": ("gauge", "1 if the box reports its internet connection as connected"),
    "fritz_box_wan_uptime_seconds": ("gauge", "Age of the internet connection; a reset is a reconnect"),
    "fritz_box_wan_receive_bytes_total": ("counter", "Bytes received from the internet"),
    "fritz_box_wan_transmit_bytes_total": ("counter", "Bytes sent to the internet"),
    "fritz_box_mobile_info": ("gauge", "Always 1; access technology such as LTE or 5G-SA"),
    "fritz_box_mobile_rsrp_dbm": ("gauge", "Signal power per carrier and antenna"),
    "fritz_box_mobile_sinr_db": ("gauge", "Signal to noise ratio per antenna"),
    "fritz_box_mobile_rsrq_db": ("gauge", "Signal quality per antenna"),
    "fritz_box_mobile_cell_rsrp_dbm": ("gauge", "Signal power of the connected cell"),
    "fritz_box_mobile_cell_rsrq_db": ("gauge", "Signal quality of the connected cell"),
    "fritz_box_mobile_cell_distance_meters": ("gauge", "Distance to the connected cell as estimated by the box"),
    "fritz_box_mobile_cell_pci": ("gauge", "Physical cell id (0-1007) of the connected cell; a change is a cell change"),
    "fritz_box_mobile_carrier_info": ("gauge", "Always 1; band, duplex and antenna mode per carrier"),
    "fritz_box_mobile_carrier_bandwidth_hertz": ("gauge", "Bandwidth per carrier"),
}


# ------------------------------------------------------------------------------ text format

def _escape(value) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def render(samples: list) -> str:
    """[(name, labels, value)] -> Prometheus text format. Values of None are left out."""
    by_name = {}
    for name, labels, value in samples:
        if value is not None:
            by_name.setdefault(name, []).append((labels, value))
    lines = []
    for name, (kind, text) in METRICS.items():
        if name not in by_name:
            continue
        lines += [f"# HELP {name} {text}", f"# TYPE {name} {kind}"]
        for labels, value in by_name[name]:
            inner = ",".join(f'{k}="{_escape(v)}"' for k, v in labels.items())
            lines.append(f"{name}{{{inner}}} {float(value)!r}" if inner else f"{name} {float(value)!r}")
    return "\n".join(lines) + "\n"


def probe_labels(probes: list) -> dict:
    """Probe -> label. Login data and query strings of URL probes are removed; names stay unique."""
    out = {}
    for probe in probes:
        label = probe
        if not probe.startswith("tcp:"):
            url = urllib.parse.urlsplit(probe)
            label = f"{url.scheme}://{url.netloc.rpartition('@')[2]}{url.path}"
        while label in out.values() and probe not in out:
            label += "#"
        out.setdefault(probe, label)
    return out


def source_hash() -> str:
    """Short hash of the app's .py files: shows which version runs (updates are copied files)."""
    digest = hashlib.sha256()
    folder = os.path.dirname(os.path.abspath(__file__))
    for name in ("fritz_common.py", "fritz_watchdog.py", "tr064.py", "watchdog_metrics.py"):
        with open(os.path.join(folder, name), "rb") as fh:
            digest.update(fh.read())
    return digest.hexdigest()[:8]


# ------------------------------------------------------------------------------ parsing of the radio values

def number(text) -> float | None:
    found = re.search(r"-?\d+(?:\.\d+)?", text or "")
    return float(found.group(0)) if found else None


def parse_signal(text: str | None) -> dict:
    """NewSignalRSRP0/1: 'rx1=-80,rx2=-84,main=-80,cell=4' or a plain number -> {antenna: dBm}."""
    if "=" not in (text or ""):
        value = number(text)
        return {} if not value else {"main": value}
    out = {}
    for part in text.split(","):
        key, _, value = part.partition("=")
        antenna = re.fullmatch(r"rx(\d)", key.strip())
        if antenna and number(value) is not None:
            out[antenna.group(1)] = number(value)
    return out


def parse_mobile(info: dict) -> list:
    """GetInfoEx -> samples: technology, RSRP per antenna, values of the connected cell(s)."""
    out = [("fritz_box_mobile_info", {"technology": info.get("NewCurrentAccessTechnology") or "unknown"}, 1)]
    for carrier, key in (("1", "NewSignalRSRP0"), ("2", "NewSignalRSRP1")):
        out += [("fritz_box_mobile_rsrp_dbm", {"carrier": carrier, "antenna": antenna}, value)
                for antenna, value in sorted(parse_signal(info.get(key)).items())]
    try:
        cells = list(ET.fromstring(info.get("NewCellList") or "<CellList/>").iter("Cell"))
    except ET.ParseError:
        cells = []
    seen = set()
    for cell in cells:
        role = (cell.findtext("Connected") or "").strip().lower()
        if role not in ("primary", "secondary") or role in seen:
            continue
        seen.add(role)
        for name, tag in (("rsrp_dbm", "RSRP"), ("rsrq_db", "Rsrq"), ("distance_meters", "Distance"),
                          ("pci", "PhysicalId")):
            out.append((f"fritz_box_mobile_cell_{name}", {"cell": role}, number(cell.findtext(tag))))
    return out


class _Table(html.parser.HTMLParser):
    """Rows (lists of cell texts) of the table with the given id."""

    def __init__(self, table_id: str):
        super().__init__()
        self.table_id, self.rows, self.active, self.cell = table_id, [], False, False

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.active = dict(attrs).get("id") == self.table_id
        elif self.active and tag == "tr":
            self.rows.append([])
        elif self.active and tag in ("td", "th") and self.rows:
            self.rows[-1].append("")
            self.cell = True

    def handle_endtag(self, tag):
        if tag == "table":
            self.active = False
        elif tag in ("td", "th"):
            self.cell = False

    def handle_data(self, data):
        if self.active and self.cell:
            self.rows[-1][-1] += data


def parse_antennas(page: str) -> list:
    """Web page lteInfo -> SINR and RSRQ per antenna. Only the column names count, they are the same in every language."""
    table = _Table("uiAntennaTable")
    table.feed(page)
    out = []
    if not table.rows:
        return out
    head = [h.strip().lower() for h in table.rows[0]]
    for row in table.rows[1:]:
        antenna = re.search(r"\d+", row[0]) if row else None
        for column, name in (("sinr", "fritz_box_mobile_sinr_db"), ("rsrq", "fritz_box_mobile_rsrq_db")):
            if antenna and column in head and head.index(column) < len(row):
                out.append((name, {"antenna": antenna.group(0)}, number(row[head.index(column)])))
    return [sample for sample in out if sample[2] is not None]


def parse_carriers(page: str) -> list:
    """Web page lteOv (JSON) -> band and bandwidth per carrier, from texts like '3.6 GHz (n78) / TDD 100 MHz / SISO'."""
    out = []
    try:
        details = json.loads(page)["data"]["connectionData"]["middleBox"]["details"]
        texts = [str(d.get("value", "")) for d in details]
    except (ValueError, KeyError, TypeError, AttributeError):
        return out
    for text in texts:
        band = re.search(r"\((n|b)?(\d{1,3})\)", text, re.I)
        if not band:
            continue
        carrier = str(len(out) // 2 + 1)
        width = re.search(r"([FT]DD)\s*(\d+(?:[.,]\d+)?)\s*MHz", text)
        mode = re.search(r"SISO|\d+\s*x\s*\d+|MIMO", text)
        out.append(("fritz_box_mobile_carrier_info", {
            "carrier": carrier, "band": (band.group(1) or "b").lower() + band.group(2),
            "duplex": width.group(1) if width else "", "antennas": mode.group(0).replace(" ", "") if mode else ""}, 1))
        out.append(("fritz_box_mobile_carrier_bandwidth_hertz", {"carrier": carrier},
                    float(width.group(2).replace(",", ".")) * 1e6 if width else None))
    return out


# ------------------------------------------------------------------------------ the box

class _OneTryDigest(urllib.request.HTTPDigestAuthHandler):
    """The standard handler repeats a refused login several times; every one counts towards the box's lockout."""

    def http_error_401(self, req, fp, code, msg, headers):
        if req.has_header("Authorization"):
            return None  # refused: the opener raises HTTPError 401
        return super().http_error_401(req, fp, code, msg, headers)


class _Client(Tr064):
    """TR-064 client with one login attempt per call and without the service descriptions (saves requests)."""

    def __init__(self):
        super().__init__()
        manager = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        manager.add_password(None, self.base, self.user, self.password)
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=fc.ssl_context()),
                                                  _OneTryDigest(manager))

    def scpd(self, svc: dict) -> dict:
        return {"actions": {}, "types": {}}


class _Pause:
    """Time without login attempts after a refusal: 1 hour, doubled each time up to a day."""

    def __init__(self):
        self.until, self.delay = 0.0, PAUSE_FIRST

    def refused(self, now: float, at_least: float = 0) -> float:
        delay = max(self.delay, at_least)
        self.until, self.delay = now + delay, min(self.delay * 2, PAUSE_MAX)
        return delay

    def ok(self) -> None:
        self.until, self.delay = 0.0, PAUSE_FIRST


class BoxCollector:
    """Reads the box every METRICS_BOX_INTERVAL seconds. `fw` is the running fritz_watchdog module."""

    def __init__(self, cfg, fw, client_factory=_Client, clock=time.time):
        self.cfg, self.fw, self.clock = cfg, fw, clock
        self.box = fw.FritzBox(cfg.wan_service, client_factory=client_factory)
        self.service = None         # WAN service, known after the first query
        self.mobile = False
        self.sid = None             # web session, kept between cycles
        self.cycle = 0
        self.login, self.web_login = _Pause(), _Pause()
        self.parts = {}             # latest samples: wan, traffic, mobile, antennas, carriers
        self.up = False
        self.last_success = None
        self.failures = {"auth": 0, "error": 0, "web": 0}
        self.reported = None        # last logged problem, so that a lasting one is logged once

    # -- one cycle
    def collect(self) -> None:
        now = self.clock()
        if now < self.login.until:
            return
        try:
            self._query()
        except self.fw.BoxAuthError as e:
            self._failed("auth", f"{e}; no query for {self.login.refused(now)} s")
        except (Exception, SystemExit) as e:  # noqa: BLE001 - whatever the box answers, only this cycle is lost
            self._failed("error", f"{type(e).__name__}: {e}")
        else:
            self.login.ok()
            self.up, self.last_success = True, self.clock()

    def _failed(self, kind: str, reason: str) -> None:
        self.up, self.service, self.box.client, self.parts = False, None, None, {}
        self.failures[kind] += 1
        self._report(kind, reason)

    def _report(self, kind: str | None, reason: str = "") -> None:
        if kind != self.reported:
            self.reported = kind
            if kind:
                self.fw.log("metrics_box_failed", "warning", kind=kind, reason=reason[:300])
            else:
                self.fw.log("metrics_box_ok", mobile=self.mobile)

    def _query(self) -> None:
        call = self.box._call
        first = self.service is None
        service = self.box.detect_wan_service() if first else self.service
        status = call(service, "GetStatusInfo")
        if first:
            self.service = service
            self.mobile = any(s["id"] == MOBILE_SERVICE for s in self.box.client.services())
        parts = dict(self.parts)
        parts["wan"] = [
            ("fritz_box_wan_connected", {}, int(status.get("NewConnectionStatus") == "Connected")),
            ("fritz_box_wan_uptime_seconds", {}, number(status.get("NewUptime")))]
        if self.mobile:
            parts["mobile"] = self._optional(lambda: parse_mobile(call(MOBILE_SERVICE, "GetInfoEx")))
        self.cycle += 1
        traffic_turn = self.cycle % 2 == 0
        problem = None
        logged_in = False
        if self.mobile and not first:  # the first cycle already has the service discovery
            logged_in = self.sid is None
            problem = self._web(parts, carriers=not traffic_turn)
        if traffic_turn and not logged_in and not first:
            parts["traffic"] = self._optional(lambda: [
                (f"fritz_box_wan_{name}_bytes_total", {},
                 number(call("WANCommonInterfaceConfig1", f"GetTotalBytes{what}").get(f"NewTotalBytes{what}")))
                for name, what in (("receive", "Received"), ("transmit", "Sent"))])
        self.parts = parts
        self._report("web" if problem else None, problem or "")

    def _optional(self, read) -> list:
        """Values a model may not have: leave them out. A refused login still counts as such."""
        try:
            return read()
        except self.fw.BoxAuthError:
            raise
        except self.fw.BoxError:
            return []

    # -- web UI (undocumented pages): SINR, RSRQ and bands
    def _web(self, parts: dict, carriers: bool) -> str | None:
        """Update the web samples; returns the problem, if any. TR-064 values are not affected by it."""
        if self.clock() < self.web_login.until:
            return "web login paused"
        fresh = self.sid is None
        try:
            if fresh:
                self.sid = self._web_login()
            antennas = parse_antennas(self._page("lteInfo"))
            if carriers:
                parts["carriers"] = parse_carriers(self._page("lteOv"))
            self.web_login.ok()
            parts["antennas"] = antennas
            return None if antennas else "no antenna table on the page lteInfo"
        except self.fw.BoxAuthError as e:
            self.sid = None
            parts["antennas"], parts["carriers"] = [], []
            if not fresh:  # session expired or box restarted: log in again in the next cycle
                return None
            self.failures["web"] += 1
            return f"{e}; no web login for {self.web_login.refused(self.clock(), getattr(e, 'block', 0))} s"
        except Exception as e:  # noqa: BLE001 - undocumented pages: anything may come back
            parts["antennas"], parts["carriers"] = [], []
            self.failures["web"] += 1
            return f"{type(e).__name__}: {e}"

    def _web_login(self) -> str:
        info = fc.session_info()
        if info["blocktime"] > 0:  # an earlier login failed somewhere: trying now would only prolong it
            error = self.fw.BoxAuthError(f"web UI blocks logins for {info['blocktime']} s")
            error.block = info["blocktime"]
            raise error
        user, password = fc.credentials(required=False)
        answer = fc.pbkdf2_response if info["challenge"].startswith("2$") else fc.md5_response
        root = fc._session_info({"username": user, "response": answer(info["challenge"], password)})
        sid = root.findtext("SID")
        if not sid or sid == fc.INVALID_SID:
            raise self.fw.BoxAuthError("web UI refused the login")
        return sid

    def _page(self, page: str) -> str:
        body = urllib.parse.urlencode({"xhr": "1", "sid": self.sid, "page": page, "xhrId": "all"}).encode()
        try:
            with fc.http(fc.base_url() + "/data.lua", body,
                         {"Content-Type": "application/x-www-form-urlencoded"}) as resp:
                text = resp.read(2_000_000).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in self.fw.AUTH_HTTP_CODES:
                raise self.fw.BoxAuthError(f"page {page}: HTTP {e.code}") from None
            raise
        if text.lstrip()[:9].upper() == "<!DOCTYPE":  # the login page
            raise self.fw.BoxAuthError(f"page {page} refused: session expired or no right 'FRITZ!Box Settings'")
        return text

    # -- output
    def samples(self) -> list:
        out = [("fritz_box_up", {}, int(self.up)),
               ("fritz_box_login_refused", {},
                int(max(self.login.until, self.web_login.until) > self.clock())),
               ("fritz_box_last_success_timestamp_seconds", {}, self.last_success)]
        out += [("fritz_box_query_failures_total", {"reason": k}, v) for k, v in self.failures.items()]
        fresh = self.last_success and self.clock() - self.last_success < 3 * self.cfg.metrics_box_interval
        if not (self.up and fresh):
            return out  # no stale values
        parts = self.parts
        if self.mobile:
            out.append(("fritz_box_radio_page_up", {}, int(bool(parts.get("antennas")))))
        for part in parts.values():
            out += part
        return out

    def run(self, sleep=time.sleep) -> None:
        sleep(15)  # let the watchdog's own start-up query finish first
        while True:
            started = time.monotonic()
            try:
                self.collect()
            except Exception as e:  # noqa: BLE001
                self._failed("error", f"{type(e).__name__}: {e}")
            sleep(max(10.0, self.cfg.metrics_box_interval - (time.monotonic() - started)))


# ------------------------------------------------------------------------------ watchdog values

def watchdog_samples(wd, labels: dict) -> list:
    cfg = wd.cfg
    out = [("fritz_watchdog_config_info", {
                "check_interval": cfg.check_interval, "fail_rounds": cfg.fail_rounds, "dry_run": int(cfg.dry_run),
                "reboot_enabled": int(cfg.reboot_enabled)}, 1),
           ("fritz_watchdog_fail_streak", {}, wd.fail_streak),
           ("fritz_watchdog_last_check_timestamp_seconds", {}, wd.last_check),
           ("fritz_watchdog_last_ok_timestamp_seconds", {}, wd.last_ok),
           ("fritz_watchdog_outages_total", {}, wd.totals["outages"]),
           ("fritz_watchdog_action_failures_total", {}, wd.totals["action_failures"])]
    if wd.last_check is not None:
        out.append(("fritz_watchdog_internet_up", {}, int(wd.fail_streak == 0)))
    out += [("fritz_watchdog_state", {"state": s}, int(s == wd.state)) for s in STATES]
    out += [("fritz_watchdog_checks_total", {"result": r}, wd.totals[f"checks_{r}"]) for r in ("ok", "failed")]
    out += [("fritz_watchdog_actions_total", {"action": a}, wd.totals[a]) for a in ("reconnect", "connect", "reboot")]
    for probe, (ok, seconds) in list(wd.probe_results.items()):
        label = {"probe": labels.get(probe, probe)}
        out.append(("fritz_watchdog_probe_success", label, int(ok)))
        out.append(("fritz_watchdog_probe_duration_seconds", label, seconds if ok else None))
    return out


# ------------------------------------------------------------------------------ HTTP server

class _Server(http.server.HTTPServer):
    """One request at a time; a client that stalls is dropped after CLIENT_TIMEOUT."""

    def server_bind(self):  # without the reverse DNS lookup of HTTPServer
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        pass  # aborted connections are not worth a traceback


def make_handler(body):
    class Handler(http.server.BaseHTTPRequestHandler):
        timeout = CLIENT_TIMEOUT
        server_version, sys_version = "fritz-watchdog", ""

        def do_GET(self):  # noqa: N802
            if self.path.partition("?")[0] != "/metrics":
                self.send_error(404)
                return
            try:
                data, code = body().encode("utf-8"), 200
            except Exception as e:  # noqa: BLE001
                data, code = f"{type(e).__name__}\n".encode(), 500
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    return Handler


def start(cfg, wd, fw) -> None:
    """Start the threads and return at once."""
    collector = BoxCollector(cfg, fw) if cfg.metrics_box else None
    labels = probe_labels(cfg.probes)
    static = [("fritz_watchdog_build_info", {"source": source_hash(), "python": platform.python_version()}, 1),
              ("fritz_watchdog_start_time_seconds", {}, time.time())]

    def body() -> str:
        return render(static + watchdog_samples(wd, labels) + (collector.samples() if collector else []))

    def serve() -> None:
        try:
            with _Server(("", cfg.metrics_port), make_handler(body)) as server:
                fw.log("metrics_started", port=cfg.metrics_port, box=cfg.metrics_box)
                server.serve_forever()
        except Exception as e:  # noqa: BLE001 - e.g. port in use; the watchdog runs on
            fw.log("metrics_disabled", "error", reason=f"{type(e).__name__}: {e}")

    threading.Thread(target=serve, name="metrics-http", daemon=True).start()
    if collector:
        threading.Thread(target=collector.run, name="metrics-box", daemon=True).start()

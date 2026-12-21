#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
Aurora PM Access Bot  -  plain Python, nothing else to install
==============================================================
Automates the "Aurora Portal PM Access Request" RITMs.

For every PM e-mail listed in ticket.txt it
  1. opens that user's Aurora profile in its own Edge tab,
  2. looks for the Ultimate Billing Client on the profile:
        - client missing          -> Assign New Client (client, role, project, PPG, workspace)
        - client there            -> Assign Project inside that client (project, PPG, workspace)
        - workspace already there -> nothing to change
  3. saves screenshots (profile / filled form / result) for the ServiceNow work notes, one
     combined picture per user, and a report page with a "Copy" button for each picture.

How to start it - no .bat, no .exe, no pip, no admin:
  * double-click aurora_access.py                     (shows a small menu), or
  * open it in IDLE (comes with Python) and press F5  (same menu), or
  * python aurora_access.py [ticket.txt] [--dry-run | --open-only] [--auto]

Only Python's standard library is used. It drives the Microsoft Edge that is already
installed, through Edge's own built-in DevTools connection (127.0.0.1 only).
"""
import argparse
import base64
import csv
import datetime as dt
import html
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
RUNS_DIR = HERE / "runs"
PROFILE_ROOT = HERE / "browser-profile"
LOG_FILE = None
AUTO_ANSWERS = []

DEFAULTS = {
    "TICKET": "ticket",
    "AURORA_URL": "https://us.aurora.consilio.com",
    "ROLE": "Consilio User",
    "PROJECT_PERMISSION_GROUP": "Consilio Advanced User",
    "CLIENT_PERMISSION_GROUP": "",
    "CONFIRM_BEFORE_SAVE": "yes",
    "BROWSER": "msedge",
}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# Text patterns (matched case-insensitively against whitespace-normalised, lower-cased text)
RX_ASSIGN_NEW_CLIENT = r"assign new client"
RX_ASSIGN_PROJECT = r"assign project"
RX_REMOVE_CLIENT = r"remove client"
RX_ADD_CLIENT = r"(^|\s)add client$"
RX_ADD_PROJECT = r"(^|\s)add project$"
RX_DONT_SAVE = r"don.?t save|(^|\s)cancel$"
RX_CHANGE = r"(^|\s)change$"
RX_SELECT = r"(^|\s)select( \(?\d+\)?)?$"
RX_APPLY = r"^(apply|confirm|save|select|done|ok)$"
RX_DISCARD = r"^(discard|yes|leave|ok|confirm)\b"
RX_LBL_CLIENT = r"^client\s*\*?$"
RX_LBL_ROLE = r"^role\s*\*?$"
RX_LBL_PROJECT = r"^project\s*\*?$"
RX_LBL_WORKSPACE = r"^workspace(\(s\)|s)?\s*\*?$"
RX_CPG = r"^client permission group"
RX_PPG = r"^project permission group"
RX_NO_CLIENTS = r"not (been )?assigned to (a|any) client|no clients"

STATUS_TEXT = {
    "CLIENT_ADDED": "client added with the project and workspace",
    "PROJECT_ADDED": "project and workspace assigned under the existing client",
    "ALREADY": "already had access, no change needed",
    "MANUAL": "completed by hand",
    "CHECK": "NEEDS A MANUAL CHECK",
    "DRY_RUN": "dry run, form filled but not saved",
    "NOT_FOUND": "NOT FOUND in Aurora",
    "SKIPPED": "skipped",
    "FAILED": "FAILED, needs a manual check",
    "OPENED": "profile opened",
}
STATUS_COLOR = {
    "CLIENT_ADDED": "#16a34a", "PROJECT_ADDED": "#16a34a", "ALREADY": "#2563eb", "MANUAL": "#16a34a",
    "DRY_RUN": "#7c3aed", "OPENED": "#2563eb", "CHECK": "#d97706", "SKIPPED": "#6b7280",
    "NOT_FOUND": "#dc2626", "FAILED": "#dc2626",
}


class StepError(Exception):
    """A step of the automation could not be completed."""


class UserNotFound(StepError):
    pass


class CDPError(Exception):
    """The browser refused or failed a command (page navigated, tab closed, ...)."""


# ======================================================================================
# Minimal Edge/Chrome remote control (DevTools protocol over a WebSocket), stdlib only
# ======================================================================================
class _WebSocket:
    def __init__(self, host, port, path, timeout=5):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                           f"Sec-WebSocket-Version: 13\r\n\r\n").encode())
        resp = bytearray()
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CDPError("the browser closed the DevTools connection")
            resp += chunk
        head, _, rest = bytes(resp).partition(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0].decode("latin-1")
        if len(status.split()) < 2 or status.split()[1] != "101":
            raise CDPError("the browser refused the DevTools connection: " + status)
        self.buf = bytearray(rest)
        self.sock.settimeout(None)
        self.wlock = threading.Lock()

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(max(65536, n - len(self.buf)))
            if not chunk:
                raise CDPError("the browser connection was closed")
            self.buf += chunk
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data

    def _send(self, opcode, payload):
        n = len(payload)
        hdr = bytearray([0x80 | opcode])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        mask = os.urandom(4)
        hdr += mask
        if n:
            m = (mask * (n // 4 + 1))[:n]
            payload = (int.from_bytes(payload, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big")
        with self.wlock:
            self.sock.sendall(bytes(hdr) + payload)

    def send_text(self, text):
        self._send(0x1, text.encode("utf-8"))

    def recv_text(self):
        parts = []
        while True:
            b1, b2 = self._read(2)
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            data = self._read(n) if n else b""
            if mask and n:
                m = (mask * (n // 4 + 1))[:n]
                data = (int.from_bytes(data, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big")
            op = b1 & 0x0F
            if op == 0x9:
                self._send(0xA, data)
                continue
            if op == 0xA:
                continue
            if op == 0x8:
                raise CDPError("the browser closed the DevTools connection")
            parts.append(data)
            if b1 & 0x80:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        try:
            self._send(0x8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class Browser:
    """One Edge/Chrome instance, driven over its DevTools WebSocket."""

    def __init__(self, ws):
        self.ws = ws
        self.lock = threading.Lock()
        self.seq = 0
        self.waiting = {}
        self.sessions = {}
        self.closed = False
        threading.Thread(target=self._read_loop, daemon=True).start()

    def _read_loop(self):
        try:
            while True:
                msg = json.loads(self.ws.recv_text())
                if "id" in msg:
                    slot = self.waiting.pop(msg["id"], None)
                    if slot:
                        slot[1] = msg
                        slot[0].set()
                else:
                    self._event(msg)
        except Exception:
            pass
        self.closed = True
        for slot in list(self.waiting.values()):
            slot[1] = {"error": {"message": "the browser was closed"}}
            slot[0].set()
        self.waiting.clear()
        for p in list(self.sessions.values()):
            p.closed = True

    def _event(self, msg):
        method, params, sid = msg.get("method"), msg.get("params") or {}, msg.get("sessionId")
        if method == "Target.detachedFromTarget":
            p = self.sessions.pop(params.get("sessionId"), None)
            if p:
                p.closed = True
        elif method == "Page.javascriptDialogOpening" and sid:
            kind, text = params.get("type"), params.get("message", "")
            accept = kind in ("alert", "beforeunload") or (
                kind == "confirm" and re.search(r"discard|leave|unsaved|lose|cancel", text, re.I))
            self.send_nowait("Page.handleJavaScriptDialog", {"accept": bool(accept)}, sid)
            log(f"    (browser pop-up '{text[:90]}' -> {'OK' if accept else 'Cancel'})")

    def send(self, method, params=None, session=None, wait=30):
        if self.closed:
            raise CDPError("the browser was closed")
        with self.lock:
            self.seq += 1
            mid = self.seq
        slot = [threading.Event(), None]
        self.waiting[mid] = slot
        msg = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        try:
            self.ws.send_text(json.dumps(msg))
        except OSError:
            self.waiting.pop(mid, None)
            self.closed = True
            raise CDPError("the browser was closed")
        if not slot[0].wait(wait):
            self.waiting.pop(mid, None)
            raise CDPError(f"the browser did not answer ({method})")
        res = slot[1]
        if "error" in res:
            raise CDPError(f"{method}: {res['error'].get('message')}")
        return res.get("result") or {}

    def send_nowait(self, method, params=None, session=None):
        with self.lock:
            self.seq += 1
            mid = self.seq
        msg = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        try:
            self.ws.send_text(json.dumps(msg))
        except OSError:
            pass

    def attach(self, target_id):
        sid = self.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})["sessionId"]
        page = Page(self, target_id, sid)
        self.sessions[sid] = page
        page.cmd("Page.enable")
        page.cmd("Page.setBypassCSP", enabled=True)
        try:  # behave as if focused even while you work in another window (dropdowns stay open)
            page.cmd("Emulation.setFocusEmulationEnabled", enabled=True)
        except CDPError:
            pass
        return page

    def new_page(self, url="about:blank"):
        return self.attach(self.send("Target.createTarget", {"url": url})["targetId"])

    def blank_page(self):
        """Reuse an empty tab if there is one, otherwise open a new tab."""
        attached = {p.target_id for p in self.sessions.values()}
        for t in self.send("Target.getTargets").get("targetInfos", []):
            if t.get("type") == "page" and t["targetId"] not in attached and \
                    re.match(r"^(about:blank|(edge|chrome)://newtab/?|$)", t.get("url", "")):
                return self.attach(t["targetId"])
        return self.new_page()

    def close(self):
        try:
            self.send("Browser.close", wait=5)
        except CDPError:
            pass
        self.disconnect()

    def disconnect(self):
        self.closed = True
        self.ws.close()


class _Mouse:
    def __init__(self, page):
        self.page = page

    def click(self, x, y):
        p = self.page
        p.cmd("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y, button="none")
        p.cmd("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button="left", buttons=1, clickCount=1)
        p.cmd("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button="left", buttons=0, clickCount=1)


_KEYS = {"Enter": (13, "\r"), "Escape": (27, ""), "Backspace": (8, ""), "Delete": (46, ""),
         "Tab": (9, ""), "ArrowDown": (40, ""), "ArrowUp": (38, "")}


class _Keyboard:
    def __init__(self, page):
        self.page = page

    def press(self, key):
        vk, text = _KEYS[key]
        down = {"type": "keyDown" if text else "rawKeyDown", "key": key, "code": key,
                "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
        if text:
            down.update(text=text, unmodifiedText=text)
        self.page.cmd("Input.dispatchKeyEvent", **down)
        self.page.cmd("Input.dispatchKeyEvent", type="keyUp", key=key, code=key,
                      windowsVirtualKeyCode=vk, nativeVirtualKeyCode=vk)

    def insert_text(self, text):
        self.page.cmd("Input.insertText", text=text)

    def type(self, text):
        for ch in text:
            vk = ord(ch.upper()) if ch.isascii() and ch.isalnum() else 0
            self.page.cmd("Input.dispatchKeyEvent", type="keyDown", key=ch, text=ch, unmodifiedText=ch,
                          windowsVirtualKeyCode=vk)
            self.page.cmd("Input.dispatchKeyEvent", type="keyUp", key=ch, windowsVirtualKeyCode=vk)
            time.sleep(0.01)


class Page:
    """One browser tab."""

    def __init__(self, browser, target_id, session):
        self.browser, self.target_id, self.session = browser, target_id, session
        self.closed = False
        self.mouse = _Mouse(self)
        self.keyboard = _Keyboard(self)

    def cmd(self, method, wait=30, **params):
        if self.closed:
            raise CDPError("the tab was closed")
        return self.browser.send(method, params, self.session, wait)

    def is_closed(self):
        return self.closed or self.browser.closed

    def eval_expr(self, expr, wait=30):
        r = self.cmd("Runtime.evaluate", wait=wait, expression=expr, returnByValue=True, awaitPromise=True)
        if r.get("exceptionDetails"):
            d = r["exceptionDetails"]
            raise CDPError("page script error: " + first_line((d.get("exception") or {}).get("description")
                                                              or d.get("text") or "?"))
        return (r.get("result") or {}).get("value")

    def evaluate(self, fn, arg=None, wait=30):
        return self.eval_expr(f"({fn})({json.dumps(arg)})", wait=wait)

    @property
    def url(self):
        try:
            return self.eval_expr("location.href") or ""
        except CDPError:
            return ""

    def goto(self, url, timeout=60):
        try:
            self.eval_expr("window.__aaNav = 1", wait=5)
        except CDPError:
            pass
        r = self.cmd("Page.navigate", wait=timeout, url=url)
        err = r.get("errorText")
        if err and err != "net::ERR_ABORTED":
            raise CDPError(f"couldn't open {url}: {err}")
        end = time.time() + timeout
        while time.time() < end:
            try:
                if self.eval_expr("!window.__aaNav && document.readyState !== 'loading'", wait=5):
                    return
            except CDPError:
                pass
            time.sleep(0.25)
        raise CDPError(f"{url} did not finish loading")

    def bring_to_front(self):
        self.cmd("Page.bringToFront")

    def ensure_visible(self):
        """A minimized window stops drawing the page (clicks and screenshots would stall): restore it."""
        try:
            if self.eval_expr("document.visibilityState", wait=5) != "hidden":
                return
            self.bring_to_front()
            w = self.browser.send("Browser.getWindowForTarget", {"targetId": self.target_id}, wait=5)
            if (w.get("bounds") or {}).get("windowState") == "minimized":
                log("    (the tool's browser window was minimized - restoring it; it may sit behind other windows)")
                self.browser.send("Browser.setWindowBounds",
                                  {"windowId": w["windowId"], "bounds": {"windowState": "maximized"}}, wait=5)
                time.sleep(0.8)
        except CDPError:
            pass

    def screenshot(self, path=None, clip=None):
        """clip is in viewport coordinates (CSS pixels), like the visible window."""
        self.ensure_visible()
        params = {"format": "png"}
        if clip:
            sx, sy = self.eval_expr("[window.scrollX, window.scrollY]")
            params["clip"] = {"x": clip["x"] + sx, "y": clip["y"] + sy,
                              "width": clip["width"], "height": clip["height"], "scale": 1}
        data = base64.b64decode(self.cmd("Page.captureScreenshot", wait=45, **params)["data"])
        if path:
            Path(path).write_bytes(data)
        return data

    def close(self):
        try:
            self.browser.send("Target.closeTarget", {"targetId": self.target_id}, wait=5)
        except CDPError:
            pass


class El:
    """A reference to an element found by the page helpers (kept in the page's registry)."""

    def __init__(self, page, ref):
        self.page, self.ref = page, ref

    def inner_text(self):
        return js(self.page, "elText", self) or ""

    def bounding_box(self):
        return js(self.page, "elBox", self)

    def scroll_into_view_if_needed(self, timeout=None):
        js(self.page, "reveal", self, False)

    def screenshot(self, path):
        shot_element(self.page, self, path)


class _ElJSON(json.JSONEncoder):
    def default(self, o):
        if isinstance(o, El):
            return {"__el": o.ref}
        return super().default(o)


def find_browser_exe(choice):
    choice = (choice or "msedge").strip().strip('"')
    if os.path.isfile(choice):
        return choice
    rel = {"chrome": r"Google\Chrome\Application\chrome.exe"}.get(choice.lower(),
                                                                   r"Microsoft\Edge\Application\msedge.exe")
    for var in ("PROGRAMFILES(X86)", "PROGRAMFILES", "PROGRAMW6432", "LOCALAPPDATA"):
        base = os.environ.get(var)
        if base and os.path.isfile(os.path.join(base, rel)):
            return os.path.join(base, rel)
    try:
        import winreg
        name = os.path.basename(rel)
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\\" + name) as k:
                    p = winreg.QueryValue(k, None)
                    if p and os.path.isfile(p.strip('"')):
                        return p.strip('"')
            except OSError:
                pass
    except ImportError:
        pass
    raise SystemExit("Couldn't find Microsoft Edge on this computer. "
                     "Put the full path of msedge.exe after BROWSER = in ticket.txt.")


def _try_connect(port_file):
    try:
        lines = port_file.read_text().split()
        return Browser(_WebSocket("127.0.0.1", int(lines[0]), lines[1], timeout=3))
    except (OSError, ValueError, IndexError, CDPError):
        return None


def start_browser(cfg, headless=False):
    """Connect to the tool's browser window if it is still open, otherwise start Edge."""
    exe = find_browser_exe(cfg.get("BROWSER"))
    kind = "chrome" if "chrome" in os.path.basename(exe).lower() else "edge"
    profile = PROFILE_ROOT / (kind + ("-headless" if headless else ""))
    port_file = profile / "DevToolsActivePort"
    b = _try_connect(port_file)
    if b:
        log("Using the browser window that is already open.")
        return b
    profile.mkdir(parents=True, exist_ok=True)
    try:
        port_file.unlink()
    except OSError:
        pass
    args = [exe, f"--user-data-dir={profile}", "--remote-debugging-port=0", "--no-first-run",
            "--no-default-browser-check", "--hide-crash-restore-bubble", "--disable-search-engine-choice-screen",
            # keep drawing the page while other windows cover it (otherwise clicks/screenshots stall)
            "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
            "--disable-background-timer-throttling", "--disable-hang-monitor",
            "--disable-features=CalculateNativeWinOcclusion,IntensiveWakeUpThrottling"]
    args += ["--headless=new", "--window-size=1600,1000"] if headless else ["--start-maximized"]
    args.append("about:blank")
    log(f"Starting {'Edge' if kind == 'edge' else 'Chrome'} ...")
    subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    end = time.time() + 40
    while time.time() < end:
        time.sleep(0.5)
        b = _try_connect(port_file)
        if b:
            return b
    raise SystemExit(
        "\nEdge started but did not accept the remote-control connection.\n"
        "- If an Edge window from an earlier run of this tool is still open, close it and try again.\n"
        "- Otherwise your company may have switched Edge remote control off (policy RemoteDebuggingAllowed).\n"
        "  Tell me and I'll make the version that runs inside the browser instead.\n")


# --------------------------------------------------------------------------------------
# JavaScript helpers injected into the Aurora page. They only read the page, except for the
# small yellow prompt box and the temporary highlight of the workspace code.
# --------------------------------------------------------------------------------------
JS_LIB = r"""
() => {
  if (window.__aa) return true;
  const norm = s => (s || "").replace(/[–—]/g, "-").replace(/\s+/g, " ").trim().toLowerCase();
  const vis = el => {
    if (!el || el.nodeType !== 1 || !el.isConnected) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== "hidden" && cs.display !== "none" && parseFloat(cs.opacity || "1") > 0.05;
  };
  const own = el => norm(Array.from(el.childNodes).filter(n => n.nodeType === 3).map(n => n.nodeValue).join(" "));
  const txt = el => norm(el ? (el.innerText || el.textContent || "") : "");
  const all = root => Array.from((root || document.body).querySelectorAll("*"));
  const BTN = "button, [role=button], a, input[type=button], input[type=submit]";
  const btnText = el => norm(el.innerText || el.value || el.getAttribute("aria-label") || "");
  const rx = src => new RegExp(src, "i");
  const mine = el => !!(el.closest && el.closest("#__aa_banner"));
  const hit = (t, target, mode) => !!t && (mode === "exact" ? t === target : mode === "prefix" ? t.startsWith(target) : t.includes(target));
  const optionish = el => !!el.closest("[role=option],[role=listbox],[role=menu],[role=menuitem],[role=menuitemcheckbox],[role=treeitem],li");
  const styleSig = el => { const cs = getComputedStyle(el); return [el.tagName, cs.fontSize, cs.fontFamily, cs.fontWeight].join("|"); };
  const buttons = (root, src) => { const r = rx(src); return Array.from((root || document.body).querySelectorAll(BTN)).filter(b => !mine(b) && r.test(btnText(b))); };
  const INPUT = "input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=button]):not([type=submit]), textarea";
  let pre = new WeakSet();
  const isNew = e => vis(e) && !pre.has(e) && !mine(e);
  const newMatches = (target, mode) => { const t = norm(target); return all().filter(e => isNew(e) && hit(own(e), t, mode)); };
  const pickBest = list => { if (!list.length) return null; const o = list.filter(optionish); return (o.length ? o : list)[0]; };
  const checkboxIn = el => {
    let a = el;
    for (let i = 0; i < 4 && a; i++, a = a.parentElement) {
      if (a.matches("input[type=checkbox],[role=checkbox]")) return a;
      const cbs = a.querySelectorAll("input[type=checkbox],[role=checkbox]");
      if (cbs.length === 1) return cbs[0];
      if (cbs.length > 1) return null;
    }
    return null;
  };
  // element registry: Python refers to elements as {__el: id}
  const reg = new Map(), ids = new WeakMap(); let seq = 0;
  const ref = el => { let id = ids.get(el); if (!id) { id = ++seq; ids.set(el, id); reg.set(id, el); } return {__el: id}; };
  const deref = x => (x && typeof x === "object" && !Array.isArray(x) && "__el" in x) ? (reg.get(x.__el) || null) : x;
  const A = {
    call(n, args) {
      const v = A[n](...args.map(deref));
      return (v && v.nodeType === 1) ? ref(v) : v;
    },
    ping: () => true,
    elText: el => el ? (el.innerText || el.textContent || "") : "",
    elBox(el) {
      if (!vis(el)) return null;
      const r = el.getBoundingClientRect();
      return {x: r.left, y: r.top, width: r.width, height: r.height};
    },
    reveal(el, top) {
      if (!el) return false;
      const r = el.getBoundingClientRect();
      if (top || r.top < 0 || r.bottom > innerHeight || r.left < 0 || r.right > innerWidth)
        el.scrollIntoView({block: (top || r.height > innerHeight) ? "start" : "center", inline: "nearest", behavior: "instant"});
      return true;
    },
    hitOk(el, x, y) {
      const h = document.elementFromPoint(x, y);
      return !!h && (h === el || el.contains(h) || h.contains(el));
    },
    jsClick(el) { el.click(); return true; },
    focusSelect(el) { el.focus(); if (el.select) el.select(); return true; },
    elValue: el => el ? el.value : null,
    setValue(el, v) {
      const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(proto, "value").set.call(el, v);
      el.dispatchEvent(new Event("input", {bubbles: true}));
      el.dispatchEvent(new Event("change", {bubbles: true}));
      return true;
    },
    shotRect(el, pad) {
      const r = el.getBoundingClientRect(), vw = document.documentElement.clientWidth, vh = innerHeight;
      const x = Math.max(0, r.left - pad), y = Math.max(0, r.top - pad);
      const w = Math.min(vw, r.right + pad) - x, h = Math.min(vh, r.bottom + pad) - y;
      return (w > 2 && h > 2) ? {x, y, width: w, height: h} : null;
    },
    searchBox() {
      const ins = all().filter(e => e.matches(INPUT) && vis(e) && !mine(e));
      const lab = e => {
        const l = e.id ? document.querySelector('label[for="' + CSS.escape(e.id) + '"]') : null;
        return norm([e.getAttribute("aria-label"), e.getAttribute("placeholder"), e.getAttribute("title"),
                     e.getAttribute("name"), l ? l.innerText : ""].join(" "));
      };
      return ins.find(e => /search/.test(lab(e))) || ins.find(e => e.matches("[type=search],[role=searchbox]")) ||
             ins.find(e => e.matches("input[type=text],input:not([type])")) || null;
    },
    snapshot() { pre = new WeakSet(all().filter(vis)); return true; },
    newCount() { return all().filter(e => isNew(e) && own(e)).length; },
    newText() { return all().filter(isNew).map(own).filter(Boolean).join(" | "); },
    newAlerts() {
      return all().filter(e => isNew(e) && e.closest("[role=alert],[role=status],[class*=toast i],[class*=snack i],[class*=notif i],[class*=alert i]"))
        .map(own).filter(Boolean).join(" | ");
    },
    hasNew(target, mode) { return newMatches(target, mode).length > 0; },
    countNew(target, mode) { return newMatches(target, mode).length; },
    findNew(target, mode) { return pickBest(newMatches(target, mode)); },
    hasNewInput() { return all().some(e => e.matches(INPUT) && isNew(e)); },
    newInput() {
      const ins = all().filter(e => e.matches(INPUT) && isNew(e));
      if (ins.length) return ins[0];
      const a = document.activeElement;
      if (a && a.matches && a.matches(INPUT) && vis(a) && !mine(a)) return a;
      return null;
    },
    focusIn(label) {
      const a = document.activeElement;
      if (!a || !a.matches || !a.matches(INPUT)) return false;
      let p = label;
      for (let i = 0; i < 5 && p; i++, p = p.parentElement) { if (p.contains(a)) return true; }
      return false;
    },
    findText(target, mode) { const t = norm(target); return pickBest(all().filter(e => vis(e) && !mine(e) && hit(own(e), t, mode || "exact"))); },
    hasOwnText(target, mode) { return !!A.findText(target, mode); },
    hasText(src) { return rx(src).test(norm(document.body ? document.body.innerText : "")); },
    countButtons(src) { return buttons(null, src).filter(vis).length; },
    findButton(root, src) { return buttons(root, src).filter(vis)[0] || null; },
    findNewButton(src) { return buttons(null, src).filter(isNew)[0] || null; },
    isDisabled(el) {
      if (!el) return true;
      return !!(el.disabled || el.getAttribute("aria-disabled") === "true" || el.closest("[aria-disabled=true],fieldset[disabled]"));
    },
    findLabel(root, src) { const r = rx(src); return all(root).filter(e => vis(e) && !mine(e) && own(e) && r.test(own(e)))[0] || null; },
    fieldBox(label) {
      let a = label;
      for (let i = 0; i < 6 && a; i++, a = a.parentElement) {
        const r = a.getBoundingClientRect();
        if (r.width >= 150 && r.height >= 28 && r.height <= 100) return a;
      }
      return label.parentElement || label;
    },
    checkState(el) {
      const cb = checkboxIn(el);
      if (cb) return cb.matches("input") ? cb.checked : cb.getAttribute("aria-checked") === "true";
      const s = el.closest("[aria-selected]");
      return s ? s.getAttribute("aria-selected") === "true" : null;
    },
    checkboxFor(el) { return checkboxIn(el); },
    clientHeads(name) {
      const t = norm(name);
      return all().filter(e => own(e) === t && vis(e) && !mine(e) && !e.closest("[role=listbox],[role=option],[role=menu],input,textarea,select"));
    },
    clientHeadCount(name) { return A.clientHeads(name).length; },
    clientHead(name) { return A.clientHeads(name)[0] || null; },
    // The client's own block on the profile: the closest ancestor of the client heading that holds
    // exactly one "Assign Project" button and no other heading styled like a client heading.
    clientSection(name) {
      for (const h of A.clientHeads(name)) {
        const sig = styleSig(h);
        let a = h.parentElement;
        while (a && a !== document.body) {
          const peers = all(a).filter(e => e !== h && own(e) && !h.contains(e) && !e.contains(h) && styleSig(e) === sig && vis(e));
          if (peers.length) break;
          const b = buttons(a, "assign project");
          if (b.length === 1) return a;
          if (b.length > 1) break;
          a = a.parentElement;
        }
      }
      return null;
    },
    projectBlock(sec, alpha, project) {
      const a0 = norm(alpha), p = norm(project);
      const h = all(sec).find(e => own(e).includes(a0));
      if (!h) return null;
      let a = h;
      while (a && a !== sec) { if (txt(a).includes(p)) return a; a = a.parentElement; }
      return null;
    },
    formFor(submitSrc, must) {
      const b = buttons(null, submitSrc).filter(vis)[0];
      if (!b) return null;
      let a = b.parentElement;
      while (a && a !== document.body) {
        const t = txt(a);
        if (must.every(m => t.includes(m))) return a;
        a = a.parentElement;
      }
      return null;
    },
    groupBox(root, headSrc) {
      const r = rx(headSrc);
      const h = all(root).find(e => vis(e) && own(e) && r.test(own(e)));
      if (!h) return null;
      let a = h.parentElement;
      for (let i = 0; i < 6 && a && a !== document.body; i++, a = a.parentElement) {
        const ch = buttons(a, "(^|\\s)change$");
        if (ch.length > 1) return null;
        if (ch.length === 1 && /\buser\b/.test(txt(a).replace(own(h), ""))) return a;
        if (a === root) return null;
      }
      return null;
    },
    emailBottom(email) {
      const e = A.findText(email, "exact");
      if (!e) return null;
      return e.getBoundingClientRect().bottom + window.scrollY;
    },
    profileStatus() {
      const e = all().find(x => ["active", "inactive", "invited"].includes(own(x)) && vis(x));
      return e ? own(e) : null;
    },
    scrollTop() {
      window.scrollTo(0, 0);
      all().forEach(e => { if (e.scrollTop > 0 && /auto|scroll/.test(getComputedStyle(e).overflowY)) e.scrollTop = 0; });
      return true;
    },
    highlight(root, word) {
      try {
        if (!(window.CSS && CSS.highlights && window.Highlight)) return 0;
        if (!document.getElementById("__aa_hl")) {
          const s = document.createElement("style"); s.id = "__aa_hl";
          s.textContent = "::highlight(aa-hl){background-color:#ff9632;color:#000}";
          document.head.appendChild(s);
        }
        const w = word.toLowerCase(), ranges = [];
        const tw = document.createTreeWalker(root || document.body, NodeFilter.SHOW_TEXT);
        let n;
        while ((n = tw.nextNode())) {
          const v = n.nodeValue.toLowerCase();
          let i = v.indexOf(w);
          while (i >= 0) { const r = new Range(); r.setStart(n, i); r.setEnd(n, i + w.length); ranges.push(r); i = v.indexOf(w, i + w.length); }
        }
        CSS.highlights.set("aa-hl", new Highlight(...ranges));
        return ranges.length;
      } catch (e) { return 0; }
    },
    clearHighlight() { try { CSS.highlights.delete("aa-hl"); } catch (e) {} return true; },
    ask(msg, btns) {
      window.__aaDecision = null;
      const old = document.getElementById("__aa_banner"); if (old) old.remove();
      const b = document.createElement("div"); b.id = "__aa_banner";
      b.style.cssText = "position:fixed;z-index:2147483647;left:70px;bottom:24px;max-width:580px;background:#fffbeb;color:#1f2937;" +
        "border:2px solid #f59e0b;border-radius:10px;padding:12px 14px;font:14px/1.45 'Segoe UI',Arial,sans-serif;box-shadow:0 8px 28px rgba(0,0,0,.5)";
      const p = document.createElement("div"); p.innerHTML = msg; b.appendChild(p);
      const row = document.createElement("div"); row.style.cssText = "margin-top:10px;display:flex;gap:8px;flex-wrap:wrap";
      for (const [id, label, color] of btns) {
        const x = document.createElement("button"); x.type = "button"; x.textContent = label;
        x.style.cssText = "cursor:pointer;border:0;border-radius:6px;padding:7px 14px;font:600 13px 'Segoe UI',Arial,sans-serif;color:#fff;background:" + (color || "#4f46e5");
        x.addEventListener("click", ev => { ev.stopPropagation(); window.__aaDecision = id; b.remove(); });
        row.appendChild(x);
      }
      b.appendChild(row);
      document.body.appendChild(b);
      return true;
    },
  };
  window.__aa = A;
  return true;
}
"""

# Stacks one user's screenshots into a single picture (runs in the page, on a canvas).
COMPOSE_JS = r"""
async ([title, sub, meta, parts]) => {
  const load = async b64 => {
    const bin = atob(b64), u = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) u[i] = bin.charCodeAt(i);
    return await createImageBitmap(new Blob([u], {type: "image/png"}));
  };
  const imgs = [];
  for (const [label, b64] of parts) imgs.push([label, await load(b64)]);
  const P = 18, W = Math.max(1000, Math.min(2000, Math.max(...imgs.map(([, im]) => im.width)) + 2 * P)), IW = W - 2 * P;
  const sized = imgs.map(([l, im]) => { const s = Math.min(1, IW / im.width); return [l, im, Math.round(im.width * s), Math.round(im.height * s)]; });
  let H = P + 24 + 24 + 22 + P;
  for (const s of sized) H += 34 + s[3] + 2;
  const c = document.createElement("canvas"); c.width = W; c.height = H;
  const g = c.getContext("2d");
  g.fillStyle = "#0f1220"; g.fillRect(0, 0, W, H); g.textBaseline = "top";
  let y = P;
  const text = (s, font, color, dy) => { g.font = font; g.fillStyle = color; g.fillText(s, P, y); y += dy; };
  text(title, "600 17px 'Segoe UI', Arial, sans-serif", "#e5e7eb", 24);
  text(sub, "14px 'Segoe UI', Arial, sans-serif", "#a5b4fc", 24);
  text(meta, "12px 'Segoe UI', Arial, sans-serif", "#9ca3af", 22);
  for (const [l, im, w, h] of sized) {
    y += 12;
    text(l.toUpperCase(), "600 13px 'Segoe UI', Arial, sans-serif", "#fbbf24", 22);
    g.fillStyle = "#374151"; g.fillRect(P - 1, y - 1, w + 2, h + 2);
    g.drawImage(im, P, y, w, h); y += h + 2;
  }
  return c.toDataURL("image/png").slice(22);
}
"""


# --------------------------------------------------------------------------------------
# small utilities
# --------------------------------------------------------------------------------------
def log(msg):
    line = f"[{dt.datetime.now():%H:%M:%S}] {msg}"
    print(line, flush=True)
    if LOG_FILE:
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def norm(s):
    s = (s or "").replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", s).strip().lower()


def yes(v):
    return str(v).strip().lower() in ("y", "yes", "true", "1", "on")


def safe_name(s):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_") or "x"


def first_line(e):
    return str(e).strip().splitlines()[0][:300] if str(e).strip() else e.__class__.__name__


def poll(fn, timeout=10.0, interval=0.25):
    """Call fn until it returns something truthy (errors count as 'not yet')."""
    end = time.time() + timeout
    while True:
        try:
            v = fn()
            if v:
                return v
        except (CDPError, StepError):
            pass
        if time.time() >= end:
            return None
        time.sleep(interval)


def js(page, name, *args):
    """Run one of the injected helpers; elements come back as El objects."""
    payload = json.dumps([name, list(args)], cls=_ElJSON)
    expr = (f"(() => {{ const [n, a] = {payload}; "
            f"return window.__aa ? {{ok: true, v: window.__aa.call(n, a)}} : {{ok: false}}; }})()")
    for attempt in range(4):
        try:
            res = page.eval_expr(expr)
            if res and res.get("ok"):
                v = res.get("v")
                return El(page, v["__el"]) if isinstance(v, dict) and "__el" in v else v
            page.eval_expr(f"({JS_LIB})()")
        except CDPError:
            if page.is_closed() or attempt == 3:
                raise
            time.sleep(0.4)
    raise StepError(f"page helper '{name}' could not run")


def jsh(page, name, *args):
    """Run a helper that returns a DOM element; gives an El or None."""
    v = js(page, name, *args)
    return v if isinstance(v, El) else None


def click(page, el, mode="auto"):
    """Real mouse click in the middle of the element (mode 'mouse' = even if something else is on top)."""
    if el is None:
        raise StepError("nothing to click")
    page.ensure_visible()
    js(page, "reveal", el, False)
    box = None
    for _ in range(8):  # wait until it stops moving (animations)
        b = js(page, "elBox", el)
        if b and box and abs(b["x"] - box["x"]) < 1 and abs(b["y"] - box["y"]) < 1:
            break
        box = b
        time.sleep(0.08)
    if not box:
        raise StepError("the element is not on screen")
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    if mode == "auto" and not js(page, "hitOk", el, x, y):
        js(page, "jsClick", el)  # something is covering it: click it directly
        return
    page.mouse.click(x, y)


def fill(page, el, text):
    js(page, "focusSelect", el)
    if text:
        page.keyboard.insert_text(text)
    else:
        page.keyboard.press("Delete")
    if (js(page, "elValue", el) or "") != text:
        js(page, "setValue", el, text)


def shot_element(page, el, path, pad=2):
    """Screenshot of one element. A tall element gets a temporarily taller viewport, like Playwright."""
    js(page, "reveal", el, False)
    time.sleep(0.2)
    box = js(page, "elBox", el)
    if not box:
        raise CDPError("the element to screenshot is not visible")
    vh = page.evaluate("() => innerHeight")
    override = box["height"] + 2 * pad > vh
    if override:
        page.cmd("Emulation.setDeviceMetricsOverride", width=0, height=int(min(box["height"] + 120, 12000)),
                 deviceScaleFactor=0, mobile=False)
        time.sleep(0.5)
        js(page, "reveal", el, True)
        time.sleep(0.3)
    try:
        r = js(page, "shotRect", el, pad)
        if not r:
            raise CDPError("the element to screenshot is off screen")
        page.screenshot(path, clip=r)
    finally:
        if override:
            try:
                page.cmd("Emulation.clearDeviceMetricsOverride")
            except CDPError:
                pass


# --------------------------------------------------------------------------------------
# ticket file
# --------------------------------------------------------------------------------------
def load_ticket(path):
    if not path.exists():
        raise SystemExit(f"Ticket file not found: {path}")
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    parts = re.split(r"^\s*USERS\s*[:=]?\s*$", text, maxsplit=1, flags=re.M | re.I)
    head, users_txt = parts[0], (parts[1] if len(parts) > 1 else "")
    cfg = dict(DEFAULTS)
    for raw in head.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if v:
            cfg[k.strip().upper().replace(" ", "_")] = v
    seen, emails = set(), []
    for e in EMAIL_RE.findall(users_txt):
        e = e.strip(".'")
        if e.lower() not in seen:
            seen.add(e.lower())
            emails.append(e)
    missing = [k for k in ("CLIENT", "PROJECT", "WORKSPACE") if not cfg.get(k)]
    if missing:
        raise SystemExit(f"Fill in {', '.join(missing)} in {path.name}")
    if not emails:
        raise SystemExit(f"No e-mail addresses found under USERS: in {path.name}")
    m = re.search(r"[A-Za-z]\d{3,}", cfg["WORKSPACE"])
    if not m:
        raise SystemExit("WORKSPACE should be the alpha code, e.g. A33881")
    cfg["WORKSPACE"] = m.group(0).upper()
    cfg["AURORA_URL"] = cfg["AURORA_URL"].rstrip("/")
    return cfg, emails


# --------------------------------------------------------------------------------------
# browser-level steps
# --------------------------------------------------------------------------------------
def ensure_login(page, cfg):
    url = cfg["AURORA_URL"] + "/users"
    try:
        page.goto(url, timeout=60)
    except CDPError as e:
        log(f"(navigation: {first_line(e)})")
    if poll(lambda: js(page, "hasText", r"manage team members"), timeout=20):
        return
    log("Please sign in to Aurora in the browser window (only needed the first time).")
    log("I'll carry on by myself once the Manage Team Members page is showing - waiting up to 10 minutes.")
    end = time.time() + 600
    last_url, since = None, time.time()
    while time.time() < end:
        if page.is_closed():
            raise SystemExit("The browser tab was closed - stopping.")
        try:
            if js(page, "hasText", r"manage team members"):
                log("Signed in.")
                return
            cur = page.url
            if cur != last_url:
                last_url, since = cur, time.time()
            elif cur.startswith(cfg["AURORA_URL"]) and "/users" not in cur and time.time() - since > 8:
                page.goto(url)
                since = time.time()
        except (CDPError, StepError):
            pass
        time.sleep(2)
    raise SystemExit("Never reached the Aurora 'Manage Team Members' page - stopping.")


def ask(page, msg_html, buttons, console=""):
    """Show a yellow prompt box in the page and wait for one of its buttons."""
    if console:
        log(console)
    if AUTO_ANSWERS:  # testing only
        for b in buttons:
            if b[0] in AUTO_ANSWERS:
                log(f"     (test auto-answer: {b[0]})")
                return b[0]
    try:
        page.bring_to_front()
    except CDPError:
        pass
    while True:
        if page.is_closed():
            return "skip"
        try:
            js(page, "ask", msg_html, [list(b) for b in buttons])
            while True:
                d = page.eval_expr("window.__aaDecision || (document.getElementById('__aa_banner') ? '' : '__gone')")
                if d == "__gone":
                    break  # the page navigated or re-rendered: show the box again
                if d:
                    return d
                time.sleep(0.3)
        except (CDPError, StepError):
            if page.is_closed():
                return "skip"
            time.sleep(1)


def recover(page, email, step, err, done_label):
    msg = (f"<b>&#9888; Stuck while {html.escape(step)}</b> for <b>{html.escape(email)}</b><br>"
           f"<span style='color:#9a3412'>{html.escape(first_line(err))}</span><br>"
           "You can finish this user by hand in this tab, then press the green button.")
    return ask(page, msg, [("done", done_label, "#16a34a"),
                           ("retry", "Retry automation", "#4f46e5"),
                           ("skip", "Skip this user", "#6b7280")],
               console=f"   ! stuck while {step}: {first_line(err)}\n"
                       f"     -> waiting for your choice in the yellow box in the browser")


# --------------------------------------------------------------------------------------
# Aurora steps
# --------------------------------------------------------------------------------------
def open_profile(page, cfg, email):
    """Search the user on Manage Team Members and open the profile. Returns the text that
    identifies the user on the profile page (normally the e-mail)."""
    page.goto(cfg["AURORA_URL"] + "/users", timeout=60)
    if not poll(lambda: js(page, "hasText", r"manage team members"), timeout=60):
        raise StepError("the Manage Team Members page didn't load (signed out?)")
    local = email.split("@")[0]
    row, ident = None, email
    # 1) paste the e-mail, 2) type it key by key (some search boxes only react to keys), 3) name part only
    for term, how, wait in ((email, "paste", 20), (email, "keys", 8), (local, "keys", 12)):
        box = poll(lambda: jsh(page, "searchBox"), timeout=20)
        if not box:
            raise StepError("couldn't find the Search box on Manage Team Members")
        click(page, box)
        fill(page, box, "")
        if how == "paste":
            fill(page, box, term)
        else:
            page.keyboard.type(term)
        page.keyboard.press("Enter")
        row = poll(lambda: jsh(page, "findText", email, "exact"), timeout=wait)
        if not row and term == local:
            row = poll(lambda: jsh(page, "findText", local + "@", "prefix"), timeout=3)
            if row:
                ident = row.inner_text().strip()
        if row:
            break
    if not row:
        raise UserNotFound("no user with this e-mail in Manage Team Members")
    click(page, row)
    if not poll(lambda: js(page, "countButtons", RX_ASSIGN_NEW_CLIENT) > 0, timeout=40):
        raise StepError("clicked the user but the profile page didn't open")
    return ident


def wait_profile(page, ident):
    poll(lambda: js(page, "countButtons", RX_ASSIGN_NEW_CLIENT) > 0, timeout=30)
    if not poll(lambda: js(page, "hasOwnText", ident, "exact"), timeout=15):
        raise StepError(f"the profile page doesn't show {ident}")
    poll(lambda: js(page, "countButtons", RX_REMOVE_CLIENT) > 0 or js(page, "hasText", RX_NO_CLIENTS), timeout=12)
    time.sleep(1.5)


def alpha_rx(cfg):
    return re.compile(r"(?<![a-z0-9])" + re.escape(cfg["WORKSPACE"].lower()) + r"(?![a-z0-9])")


def client_state(page, cfg):
    client = cfg["CLIENT"]
    for _ in range(2):
        sec = jsh(page, "clientSection", client)
        if sec:
            t = norm(sec.inner_text())
            if alpha_rx(cfg).search(t):
                return "has_access", sec
            if norm(cfg["PROJECT"]) in t:
                return "project_no_ws", sec
            return "present", sec
        if js(page, "clientHeadCount", client) == 0:
            return "missing", None
        log("    client section looks collapsed - expanding it")
        click(page, jsh(page, "clientHead", client))
        time.sleep(1.2)
    return "unclear", None


def open_dropdown(page, get_form, label_rx, opened, what):
    for strategy in ("label", "right", "center"):
        label = jsh(page, "findLabel", get_form(), label_rx)
        if not label:
            raise StepError(f"couldn't find the {what} field")
        label.scroll_into_view_if_needed()
        js(page, "snapshot")
        if strategy == "label":
            click(page, label, mode="mouse")
        else:
            box_el = jsh(page, "fieldBox", label)
            b = box_el.bounding_box() if box_el else None
            if not b:
                continue
            x = b["x"] + b["width"] - 16 if strategy == "right" else b["x"] + b["width"] / 2
            page.mouse.click(x, b["y"] + b["height"] / 2)
        if poll(lambda: opened() or js(page, "focusIn", label), timeout=2.5):
            return
    raise StepError(f"the {what} dropdown didn't open")


def choose(page, get_form, label_rx, value, what, search=None, mode="exact"):
    log(f"    {what}: {value}")

    def opened():
        return js(page, "hasNew", value, mode) or js(page, "hasNewInput") or js(page, "newCount") >= 2

    open_dropdown(page, get_form, label_rx, opened, what)
    inp = None
    if search:
        inp = jsh(page, "newInput")
        if inp:
            try:
                fill(page, inp, search)
            except CDPError:
                inp = None

    def find():
        el = jsh(page, "findNew", value, mode)
        if el is None and mode == "exact" and js(page, "countNew", value, "prefix") == 1:
            el = jsh(page, "findNew", value, "prefix")
        return el

    opt = poll(find, timeout=15 if inp else 6)
    if not opt and inp and len(search) > 30:
        try:
            fill(page, inp, search[:30])
        except CDPError:
            pass
        opt = poll(find, timeout=10)
    if not opt:
        page.keyboard.press("Escape")
        raise StepError(f"'{value}' is not in the {what} list")
    click(page, opt)
    if not poll(lambda: norm(value) in norm(get_form().inner_text()), timeout=6):
        raise StepError(f"{what} '{value}' did not stick after selecting it")


def ensure_group(page, get_form, head_rx, wanted, what):
    def box_text():
        b = jsh(page, "groupBox", get_form(), head_rx)
        return norm((b or get_form()).inner_text())

    if poll(lambda: norm(wanted) in box_text(), timeout=3):
        log(f"    {what}: {wanted} (already selected)")
        return
    log(f"    {what}: changing to {wanted}")
    b = jsh(page, "groupBox", get_form(), head_rx)
    if not b:
        raise StepError(f"couldn't find the {what} box")
    js(page, "snapshot")
    click(page, jsh(page, "findButton", b, RX_CHANGE))
    opt = poll(lambda: jsh(page, "findNew", wanted, "exact"), timeout=6)
    if not opt:
        raise StepError(f"'{wanted}' is not offered as {what}")
    click(page, opt)
    btn = poll(lambda: jsh(page, "findNewButton", RX_APPLY), timeout=1.5)
    if btn:
        click(page, btn)
    if not poll(lambda: norm(wanted) in box_text(), timeout=5):
        raise StepError(f"couldn't set {what} to '{wanted}'")


def choose_workspace(page, get_form, alpha):
    log(f"    Workspace: {alpha}")

    def find():
        return jsh(page, "findNew", alpha, "prefix") or jsh(page, "findNew", alpha, "contains")

    def opened():
        return js(page, "hasNew", alpha, "contains") or js(page, "newCount") >= 2

    open_dropdown(page, get_form, RX_LBL_WORKSPACE, opened, "Workspace(s)")
    opt = poll(find, timeout=8)
    if not opt:
        page.keyboard.press("Escape")
        raise StepError(f"workspace {alpha} is not offered for this project")
    if js(page, "checkState", opt) is not True:
        click(page, opt)
        time.sleep(0.4)
        again = find()
        if again is not None and js(page, "checkState", again) is False:
            click(page, jsh(page, "checkboxFor", again))
    btn = poll(lambda: jsh(page, "findNewButton", RX_SELECT), timeout=2)
    if btn:
        m = re.search(r"\d+", btn.inner_text() or "")
        if m and m.group(0) == "0":  # our click un-ticked a pre-ticked box
            click(page, find())
        click(page, btn)
    else:  # no Select button: close the list by clicking the form heading
        head = jsh(page, "findLabel", get_form(), r"^project access$")
        if head:
            click(page, head, mode="mouse")
    if not poll(lambda: alpha.lower() in norm(get_form().inner_text()), timeout=6):
        raise StepError(f"workspace {alpha} did not get selected")


def form_getter(page, mode):
    submit_rx = RX_ADD_CLIENT if mode == "client" else RX_ADD_PROJECT
    must = ["client access", "project access"] if mode == "client" else ["project access"]

    def get_form():
        f = jsh(page, "formFor", submit_rx, must)
        if not f:
            raise StepError("the Aurora form is not open")
        return f
    return get_form, submit_rx, must


def fill_form(page, cfg, mode):
    get_form, submit_rx, must = form_getter(page, mode)
    if not poll(lambda: jsh(page, "formFor", submit_rx, must), timeout=12):
        raise StepError("the Assign form did not open")
    if mode == "client":
        choose(page, get_form, RX_LBL_CLIENT, cfg["CLIENT"], "Client", search=cfg["CLIENT"])
        choose(page, get_form, RX_LBL_ROLE, cfg["ROLE"], "Role")
        time.sleep(0.8)
        if cfg.get("CLIENT_PERMISSION_GROUP"):
            ensure_group(page, get_form, RX_CPG, cfg["CLIENT_PERMISSION_GROUP"], "Client Permission Group")
    choose(page, get_form, RX_LBL_PROJECT, cfg["PROJECT"], "Project", search=cfg["PROJECT"])
    time.sleep(0.8)
    ensure_group(page, get_form, RX_PPG, cfg["PROJECT_PERMISSION_GROUP"], "Project Permission Group")
    choose_workspace(page, get_form, cfg["WORKSPACE"])
    return get_form, submit_rx, must


def cancel_open_forms(page):
    for _ in range(2):
        btn = jsh(page, "findButton", None, RX_DONT_SAVE)
        if not btn:
            return
        js(page, "snapshot")
        click(page, btn)
        confirm = poll(lambda: jsh(page, "findNewButton", RX_DISCARD), timeout=1.5)
        if confirm:
            click(page, confirm)
        time.sleep(0.8)


def submit(page, get_form, submit_rx, must):
    def btn():
        return jsh(page, "findButton", get_form(), submit_rx)

    if not poll(lambda: not js(page, "isDisabled", btn()), timeout=10):
        raise StepError("the Add button is greyed out - a required field is still empty")
    js(page, "snapshot")
    click(page, btn())

    def outcome():
        if re.search(r"success", js(page, "newText") or "", re.I):
            return "ok"
        alerts = js(page, "newAlerts") or ""
        if re.search(r"\b(error|failed|unable|went wrong|not allowed|already)\b", alerts, re.I):
            return "error: " + alerts[:250]
        if jsh(page, "formFor", submit_rx, must) is None:
            return "closed"
        return None

    res = poll(outcome, timeout=45, interval=0.4)
    if not res:
        raise StepError("no confirmation from Aurora after clicking Add")
    if res.startswith("error"):
        raise StepError("Aurora says: " + res[7:])


def shot_header(page, ident, path):
    js(page, "scrollTop")
    time.sleep(0.4)
    bottom = js(page, "emailBottom", ident)
    width, vh = page.evaluate("() => [document.documentElement.clientWidth, innerHeight]")
    h = int(min(max((bottom or 330) + 110, 220), vh))
    page.screenshot(path, clip={"x": 0, "y": 0, "width": width, "height": h})


def shoot_result(page, cfg, sec, path):
    js(page, "highlight", sec, cfg["WORKSPACE"])
    target = sec
    try:
        b = sec.bounding_box()
        if b and b["height"] > 1400:
            blk = jsh(page, "projectBlock", sec, cfg["WORKSPACE"], cfg["PROJECT"])
            if blk:
                target = blk
        target.screenshot(path)
    finally:
        js(page, "clearHighlight")


def verify_and_shoot(page, cfg, path, timeout=25):
    rx = alpha_rx(cfg)

    def ok():
        s = jsh(page, "clientSection", cfg["CLIENT"])
        return s if (s and rx.search(norm(s.inner_text()))) else None

    sec = poll(ok, timeout=timeout)
    if not sec:
        if js(page, "clientHeadCount", cfg["CLIENT"]) > 0:  # maybe collapsed
            click(page, jsh(page, "clientHead", cfg["CLIENT"]))
            sec = poll(ok, timeout=5)
    if not sec:
        return False
    try:
        shoot_result(page, cfg, sec, path)
    except CDPError as e:
        log(f"    (result screenshot failed: {first_line(e)})")
        page.screenshot(path)
    return True


def do_access(page, cfg, opts, shots, shot_path):
    state, sec = client_state(page, cfg)
    log(f"    client '{cfg['CLIENT']}': " + {"has_access": "present, workspace already assigned",
                                                 "project_no_ws": "present, project there but not the workspace",
                                                 "present": "present -> Assign Project",
                                                 "missing": "missing -> Assign New Client",
                                                 "unclear": "couldn't tell"}[state])
    if state == "has_access":
        if verify_and_shoot(page, cfg, shot_path("3_result"), timeout=5):
            shots["Result"] = shot_path("3_result")
        return {"status": "ALREADY"}
    if state == "project_no_ws":
        raise StepError(f"the project is already on this user but workspace {cfg['WORKSPACE']} is not - "
                        "add the workspace by hand (pencil icon on the project)")
    if state == "unclear":
        raise StepError("couldn't read the client list on the profile")

    mode = "project" if state == "present" else "client"
    if mode == "project":
        click(page, jsh(page, "findButton", sec, RX_ASSIGN_PROJECT))
    else:
        click(page, jsh(page, "findButton", None, RX_ASSIGN_NEW_CLIENT))
    get_form, submit_rx, must = fill_form(page, cfg, mode)
    try:
        get_form().scroll_into_view_if_needed()
    except (CDPError, StepError):
        pass

    if opts.confirm and not opts.dry_run:
        add_label = "Add Client" if mode == "client" else "Add Project"
        msg = (f"<b>Ready to save</b> for <b>{html.escape(opts.current_email)}</b><br>"
               f"{html.escape(cfg['CLIENT'])} &rarr; {html.escape(cfg['PROJECT'])} &rarr; "
               f"<b>{html.escape(cfg['WORKSPACE'])}</b> ({html.escape(cfg['PROJECT_PERMISSION_GROUP'])})<br>"
               f"Check the form (you can still change it), then:")
        ch = ask(page, msg, [("save", f"Save ({add_label})", "#16a34a"),
                             ("skip", "Don't save - skip this user", "#dc2626")],
                 console="    waiting for you to press Save / Skip in the browser")
        if ch != "save":
            cancel_open_forms(page)
            return {"status": "SKIPPED", "detail": "not saved (your choice)"}

    try:
        get_form().screenshot(shot_path("2_form"))
        shots["Request form"] = shot_path("2_form")
    except (CDPError, StepError) as e:
        log(f"    (form screenshot failed: {first_line(e)})")

    if opts.dry_run:
        cancel_open_forms(page)
        return {"status": "DRY_RUN", "detail": f"would have used {'Assign New Client' if mode == 'client' else 'Assign Project'}"}

    submit(page, get_form, submit_rx, must)
    log("    saved - checking the profile")
    if not verify_and_shoot(page, cfg, shot_path("3_result")):
        raise StepError(f"saved, but {cfg['WORKSPACE']} doesn't show under {cfg['CLIENT']} yet")
    shots["Result"] = shot_path("3_result")
    return {"status": "CLIENT_ADDED" if mode == "client" else "PROJECT_ADDED"}


def process_user(page, cfg, email, idx, run_dir, opts):
    r = {"n": idx, "email": email, "status": "FAILED", "detail": "", "flag": "", "shots": {}, "evidence": None}
    stem = f"{idx:02d}_{safe_name(email.split('@')[0])}"
    shots = r["shots"]

    def shot_path(tag):
        return run_dir / f"{stem}_{tag}.png"

    log(f"[{idx}] {email}")
    opts.current_email = email
    try:
        page.bring_to_front()
    except CDPError:
        pass
    page.ensure_visible()

    # 1) open the profile
    ident = email
    while True:
        try:
            ident = open_profile(page, cfg, email)
            break
        except UserNotFound as e:
            log(f"    NOT FOUND: {e}")
            try:
                page.screenshot(shot_path("not_found"))
                shots["Search"] = shot_path("not_found")
            except CDPError:
                pass
            r.update(status="NOT_FOUND", detail=str(e))
            return r
        except (StepError, CDPError) as e:
            if page.is_closed():
                r.update(status="SKIPPED", detail="the tab was closed")
                return r
            ch = recover(page, email, "opening the profile", e, "Profile is open - continue")
            if ch == "retry":
                continue
            if ch == "skip":
                r.update(status="SKIPPED", detail=f"profile not opened: {first_line(e)}")
                return r
            break  # opened by hand
    if opts.open_only:
        r.update(status="OPENED")
        return r

    try:
        wait_profile(page, ident)
    except StepError as e:
        ch = recover(page, email, "checking the profile", e, "It's the right profile - continue")
        if ch == "skip":
            r.update(status="SKIPPED", detail=first_line(e))
            return r
    status = js(page, "profileStatus")
    if status and status != "active":
        r["flag"] = f"user is {status.upper()} in Aurora"
        log(f"    note: {r['flag']}")
    try:
        shot_header(page, ident, shot_path("1_profile"))
        shots["Profile"] = shot_path("1_profile")
    except (CDPError, StepError) as e:
        log(f"    (profile screenshot failed: {first_line(e)})")

    # 2) assign
    while True:
        try:
            out = do_access(page, cfg, opts, shots, shot_path)
            r.update(status=out["status"], detail=out.get("detail", ""))
            break
        except (StepError, CDPError) as e:
            log(f"    ! {first_line(e)}")
            if page.is_closed():
                r.update(status="CHECK", detail="the tab was closed")
                break
            try:
                page.screenshot(shot_path("error"))
            except CDPError:
                pass
            ch = recover(page, email, "assigning access", e, "I finished it by hand - continue")
            if ch == "retry":
                cancel_open_forms(page)
                continue
            if ch == "skip":
                cancel_open_forms(page)
                r.update(status="SKIPPED", detail=first_line(e))
                break
            ok = verify_and_shoot(page, cfg, shot_path("3_result"), timeout=8)
            if ok:
                shots["Result"] = shot_path("3_result")
            r.update(status="MANUAL" if ok else "CHECK", detail=f"automation stopped at: {first_line(e)}")
            break
    log(f"    -> {STATUS_TEXT[r['status']]}")
    return r


# --------------------------------------------------------------------------------------
# evidence picture / report page
# --------------------------------------------------------------------------------------
def make_evidence(page, out, title, subtitle, meta, parts):
    parts = [(label, base64.b64encode(Path(p).read_bytes()).decode()) for label, p in parts if p and Path(p).exists()]
    if not parts:
        return None
    arg = [title, subtitle, meta, parts]
    try:
        data = page.evaluate(COMPOSE_JS, arg, wait=60)
    except CDPError:  # e.g. the tab was closed: use a temporary tab
        tmp = page.browser.new_page()
        try:
            data = tmp.evaluate(COMPOSE_JS, arg, wait=60)
        finally:
            tmp.close()
    Path(out).write_bytes(base64.b64decode(data))
    return out


def worknote_text(cfg, results, dry_run):
    lines = [f"Aurora PM access - {cfg['TICKET']}" + (" (DRY RUN - nothing saved)" if dry_run else ""),
             f"Client: {cfg['CLIENT']}",
             f"Project: {cfg['PROJECT']}",
             f"Workspace: {cfg['WORKSPACE']}",
             f"Role: {cfg['ROLE']} / Project Permission Group: {cfg['PROJECT_PERMISSION_GROUP']}",
             ""]
    for r in results:
        line = f"- {r['email']}: {STATUS_TEXT[r['status']]}"
        if r.get("flag"):
            line += f" ({r['flag']})"
        lines.append(line)
    return "\n".join(lines) + "\n"


REPORT_JS = r"""
function blobOf(img){const b=atob(img.src.split(',')[1]);const u=new Uint8Array(b.length);
  for(let i=0;i<b.length;i++)u[i]=b.charCodeAt(i);return new Blob([u],{type:'image/png'});}
function done(btn,ok){btn.classList.remove('ok','bad');btn.classList.add(ok?'ok':'bad');
  btn.textContent=ok?'Copied ✓  now Ctrl+V in the RITM':'Copy failed: right-click the picture > Copy image';
  const row=btn.closest('tr');if(ok&&row)row.classList.add('copied');
  setTimeout(()=>{btn.textContent=btn.dataset.label;},4000);}
async function copyImg(btn,id){const img=document.getElementById(id);
  try{await navigator.clipboard.write([new ClipboardItem({'image/png':blobOf(img)})]);done(btn,true);}
  catch(e){try{const r=document.createRange();r.selectNode(img);const s=getSelection();s.removeAllRanges();s.addRange(r);
    const ok=document.execCommand('copy');s.removeAllRanges();done(btn,ok);}catch(e2){done(btn,false);}}}
async function copyText(btn){const t=document.getElementById('note').innerText;
  try{await navigator.clipboard.writeText(t);done(btn,true);}
  catch(e){const a=document.createElement('textarea');a.value=t;document.body.appendChild(a);a.select();
    const ok=document.execCommand('copy');a.remove();done(btn,ok);}}
"""


def write_report(run_dir, cfg, results, dry_run):
    note = worknote_text(cfg, results, dry_run)
    (run_dir / "worknote.txt").write_text(note, encoding="utf-8")
    with open(run_dir / "results.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["#", "email", "status", "result", "note", "detail", "evidence"])
        for r in results:
            w.writerow([r["n"], r["email"], r["status"], STATUS_TEXT[r["status"]], r.get("flag", ""),
                        r.get("detail", ""), Path(r["evidence"]).name if r.get("evidence") else ""])
    rows = []
    for r in results:
        links = " ".join(f'<a href="{html.escape(Path(p).name)}">{html.escape(k)}</a>' for k, p in r["shots"].items())
        ev, btn = "", ""
        if r.get("evidence") and Path(r["evidence"]).exists():
            data = base64.b64encode(Path(r["evidence"]).read_bytes()).decode()
            ev = f'<img id="ev{r["n"]}" src="data:image/png;base64,{data}">'
            btn = (f'<button class="cp" data-label="Copy screenshots of user {r["n"]}" '
                   f'onclick="copyImg(this,\'ev{r["n"]}\')">Copy screenshots of user {r["n"]}</button>')
        rows.append(
            f"<tr><td class='n'>{r['n']}</td><td class='info'><b>{html.escape(r['email'])}</b><br>"
            f"<span class='st' style='background:{STATUS_COLOR[r['status']]}'>{html.escape(STATUS_TEXT[r['status']])}</span>"
            f"{'<br><b style=color:#b45309>' + html.escape(r['flag']) + '</b>' if r.get('flag') else ''}"
            f"<br><small>{html.escape(r.get('detail', ''))}</small><br><small>{links}</small><br>{btn}"
            f"<div class='tick'>&#10003; copied</div></td><td>{ev}</td></tr>")
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>{html.escape(cfg['TICKET'])} - Aurora access report</title>
<style>body{{font:14px 'Segoe UI',Arial,sans-serif;margin:24px;color:#111}} table{{border-collapse:collapse;width:100%}}
td{{border-top:1px solid #ddd;padding:10px;vertical-align:top}} td img{{max-width:900px;border:1px solid #ccc}}
td.n{{font-size:20px;font-weight:700;color:#6b7280}} td.info{{width:330px}}
.st{{color:#fff;border-radius:4px;padding:1px 6px;font-size:12px}} pre{{background:#f4f4f5;padding:12px;border-radius:6px}}
small a{{margin-right:8px}}
.cp{{margin-top:10px;cursor:pointer;border:0;border-radius:6px;padding:9px 14px;font:600 13px 'Segoe UI',Arial,sans-serif;color:#fff;background:#4f46e5}}
.cp.ok{{background:#16a34a}} .cp.bad{{background:#dc2626}}
.tick{{display:none;color:#16a34a;font-weight:700;margin-top:6px}} tr.copied .tick{{display:block}} tr.copied{{background:#f0fdf4}}
</style></head><body>
<h2>{html.escape(cfg['TICKET'])} &mdash; Aurora PM access{' (DRY RUN)' if dry_run else ''}</h2>
<p>For each user: press <b>Copy</b>, then click into the RITM work note and press <b>Ctrl+V</b>.
If a Copy button doesn't work: right-click the picture &rarr; <i>Copy image</i>.</p>
<h3>Work-note text <button class="cp" data-label="Copy text" onclick="copyText(this)">Copy text</button></h3>
<pre id="note">{html.escape(note)}</pre>
<table>{''.join(rows)}</table>
<script>{REPORT_JS}</script></body></html>"""
    (run_dir / "report.html").write_text(page, encoding="utf-8")
    return run_dir / "report.html"


# --------------------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------------------
_BROWSER = None


def get_browser(cfg, headless):
    global _BROWSER
    if _BROWSER is None or _BROWSER.closed:
        _BROWSER = start_browser(cfg, headless)
    return _BROWSER


def run(cfg, emails, args):
    global LOG_FILE
    args.confirm = yes(cfg["CONFIRM_BEFORE_SAVE"]) and not args.auto
    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    suffix = "_DRYRUN" if args.dry_run else ("_TABS" if args.open_only else "")
    run_dir = RUNS_DIR / f"{safe_name(cfg['TICKET'])}_{stamp}{suffix}"
    run_dir.mkdir(parents=True, exist_ok=True)
    LOG_FILE = run_dir / "run.log"

    log("=" * 78)
    log(f"Ticket    : {cfg['TICKET']}")
    log(f"Client    : {cfg['CLIENT']}")
    log(f"Project   : {cfg['PROJECT']}")
    log(f"Workspace : {cfg['WORKSPACE']}   Role: {cfg['ROLE']}   PPG: {cfg['PROJECT_PERMISSION_GROUP']}")
    mode = "OPEN TABS ONLY" if args.open_only else ("DRY RUN (nothing is saved)" if args.dry_run else
                                                    ("ask before each save" if args.confirm else "fully automatic"))
    log(f"Mode      : {mode}")
    log(f"Users     : {len(emails)}  ->  " + ", ".join(emails))
    log(f"Output    : {run_dir}")
    log("=" * 78)

    results = []
    browser = get_browser(cfg, args.headless)
    report = None
    try:
        first = browser.blank_page()
        ensure_login(first, cfg)
        for i, email in enumerate(emails, 1):
            page = first if i == 1 else browser.new_page()
            try:
                r = process_user(page, cfg, email, i, run_dir, args)
            except KeyboardInterrupt:
                raise
            except Exception as e:  # never lose the whole run because of one user
                log(f"    unexpected error: {first_line(e)}")
                log(traceback.format_exc())
                r = {"n": i, "email": email, "status": "FAILED", "detail": first_line(e),
                     "flag": "", "shots": {}, "evidence": None}
            if r["shots"] and not args.open_only:
                try:
                    order = ["Profile", "Request form", "Result", "Search"]
                    parts = sorted(r["shots"].items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else 9)
                    out = run_dir / f"{i:02d}_{safe_name(email.split('@')[0])}_ALL.png"
                    r["evidence"] = make_evidence(
                        page, out, f"{cfg['TICKET']}  -  {email}",
                        STATUS_TEXT[r["status"]] + (f"  ({r['flag']})" if r["flag"] else ""),
                        f"{cfg['CLIENT']}  |  {cfg['PROJECT']}  |  {cfg['WORKSPACE']}  |  "
                        f"{cfg['PROJECT_PERMISSION_GROUP']}  |  {dt.datetime.now():%Y-%m-%d %H:%M}",
                        parts)
                except Exception as e:
                    log(f"    (couldn't build the combined picture: {first_line(e)})")
            results.append(r)
            write_report(run_dir, cfg, results, args.dry_run)
            if browser.closed:
                log("The browser was closed - stopping.")
                break
    except KeyboardInterrupt:
        log("Stopped with Ctrl+C.")
    finally:
        if results:
            report = write_report(run_dir, cfg, results, args.dry_run)
        log("=" * 78)
        for r in results:
            log(f"  {r['email']:<40} {STATUS_TEXT[r['status']]}" + (f"  ({r['flag']})" if r.get("flag") else ""))
        log("=" * 78)
        if report and not args.open_only:
            log(f"Report      : {report}")
            log(f"Screenshots : {run_dir}")
            log("The report is open in a new tab: press Copy for each user, then Ctrl+V in the RITM work note.")
            if not args.headless and not browser.closed:
                try:
                    browser.new_page(report.as_uri())
                except CDPError:
                    pass
        if not args.headless:
            log("All tabs stay open in the browser for you to review.")
    return run_dir


def latest_run():
    runs = sorted((p for p in RUNS_DIR.glob("*") if p.is_dir()), key=lambda p: p.stat().st_mtime)
    return runs[-1] if runs else None


def open_path(p):
    try:
        os.startfile(str(p))
    except (AttributeError, OSError):
        print(f"Open this yourself: {p}")


MENU = """
==========================================================================
  Aurora PM access tool
  Ticket file : {ticket}
  {summary}
==========================================================================
   1   Run the ticket        (fills the forms, asks you before each save)
   2   Dry run               (fills the forms, never saves - for testing)
   3   Open profile tabs only
   4   Open the latest report (Copy buttons for the RITM work notes)
   5   Edit ticket.txt
   6   Open the runs folder
   Q   Quit
"""


def menu(ticket_path):
    while True:
        try:
            cfg, emails = load_ticket(ticket_path)
            summary = (f"{cfg['TICKET']}  |  {cfg['CLIENT']}  |  {cfg['WORKSPACE']}  |  "
                       f"{len(emails)} user(s)")
        except SystemExit as e:
            summary = f"!! {e}"
        print(MENU.format(ticket=ticket_path, summary=summary))
        try:
            choice = input("  Choose 1-6 or Q, then press Enter: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return
        try:
            if choice in ("1", "2", "3"):
                cfg, emails = load_ticket(ticket_path)
                args = argparse.Namespace(dry_run=choice == "2", open_only=choice == "3", auto=False, headless=False)
                run(cfg, emails, args)
            elif choice == "4":
                d = latest_run()
                if d and (d / "report.html").exists():
                    open_path(d / "report.html")
                    print(f"  Opened {d / 'report.html'}")
                else:
                    print("  No report yet - run a ticket first.")
            elif choice == "5":
                open_path(ticket_path)
                print("  Save ticket.txt when you're done, then come back here.")
            elif choice == "6":
                RUNS_DIR.mkdir(parents=True, exist_ok=True)
                open_path(RUNS_DIR)
            elif choice in ("q", "quit", "exit"):
                return
        except SystemExit as e:
            if str(e) and str(e) != "None":
                print(f"\n  {e}")
        except KeyboardInterrupt:
            print("\n  Stopped.")
        except Exception:
            traceback.print_exc()


def main():
    global RUNS_DIR, PROFILE_ROOT, AUTO_ANSWERS
    ap = argparse.ArgumentParser(description="Aurora PM access automation (no arguments = menu)")
    ap.add_argument("ticket", nargs="?", default=None, help="ticket file (default: ticket.txt)")
    ap.add_argument("--dry-run", action="store_true", help="fill every form and screenshot it, but never save")
    ap.add_argument("--auto", action="store_true", help="don't ask before each save")
    ap.add_argument("--open-only", action="store_true", help="only open each user's profile in its own tab")
    ap.add_argument("--headless", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--data-dir", help=argparse.SUPPRESS)  # testing: keep runs/profile elsewhere
    ap.add_argument("--auto-answer", default="", help=argparse.SUPPRESS)  # testing: e.g. "save,skip"
    args = ap.parse_args()
    AUTO_ANSWERS = [a.strip() for a in args.auto_answer.split(",") if a.strip()]
    if args.data_dir:
        RUNS_DIR = Path(args.data_dir) / "runs"
        PROFILE_ROOT = Path(args.data_dir) / "browser-profile"
    if len(sys.argv) == 1:  # double-clicked or started from IDLE
        menu(HERE / "ticket.txt")
        if _BROWSER and not _BROWSER.closed:
            _BROWSER.disconnect()
        return
    cfg, emails = load_ticket(Path(args.ticket or HERE / "ticket.txt"))
    run(cfg, emails, args)
    if _BROWSER:
        _BROWSER.close() if args.headless else _BROWSER.disconnect()


if __name__ == "__main__":
    if sys.version_info < (3, 8):
        print("This tool needs Python 3.8 or newer.")
        input("Press Enter to close...")
        sys.exit(1)
    try:
        main()
    except SystemExit as e:
        if isinstance(e.code, str):
            print(f"\n{e.code}")
            if len(sys.argv) == 1:
                input("Press Enter to close...")
            sys.exit(1)
        raise
    except Exception:
        traceback.print_exc()
        if len(sys.argv) == 1:
            input("\nSomething went wrong (details above). Press Enter to close...")
        sys.exit(1)

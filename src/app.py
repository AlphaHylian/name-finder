#!/usr/bin/env python3
"""
Name Finder - find Minecraft usernames nobody owns yet.

This is the app's server and search engine. The interface lives in ui.html and is
embedded into the PAGE string below by build.py, which produces a single runnable file
(dist/name_finder.py) and, on macOS, "Name Finder.app".

Run the built file:  python3 dist/name_finder.py            (opens in your browser)
                     python3 dist/name_finder.py --window   (own window, needs pywebview)

Needs Python 3.8+ and nothing else (pywebview is optional, for the app window).
"""

import http.server
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timezone

APP_NAME = "Name Finder"
BULK_URL = "https://api.minecraftservices.com/minecraft/profile/lookup/bulk/byname"
LOCKED_URL = "https://mcprofiles.me/api/username/dropping"
LOCKED_CACHE_SECONDS = 300
WORD_LISTS = {
    "all": "https://raw.githubusercontent.com/dwyl/english-words/master/words_alpha.txt",
    "common": "https://raw.githubusercontent.com/first20hours/google-10000-english/master/google-10000-english-no-swears.txt",
}
CACHE_DIR = os.path.join(os.path.expanduser("~"), ".mcnames")
VALID = re.compile(r"^[A-Za-z0-9_]{3,16}$")
HERE = os.path.dirname(os.path.abspath(__file__))

# Mojang documents about 600 lookups per 10 minutes (1 request/second, 10 names each).
# Racing faster than that only gets us cut off, followed by a long slow climb back, so we
# hold a steady pace just under the limit. If Mojang still says "too many", ease off a
# little and return to the steady pace within a few minutes.
GAP_STEADY, GAP_MAX = 1.02, 2.0
_pace = {"gap": GAP_STEADY, "ok_streak": 0, "last": 0.0}
_pace_lock = threading.Lock()

_locked_cache = {"at": 0.0, "names": None}
_locked_lock = threading.Lock()

_lan = {"server": None, "url": None}
_awake = {"proc": None, "activity": None}
_last_ping = [time.time()]
_window = [None]
STATE_FILE = os.path.join(CACHE_DIR, "state.json")
_state_lock = threading.Lock()


# ---------------------------------------------------------------- saved progress
# state.json: settings, starred names, where the search is up to (small, rewritten each batch).
# found.txt:  every free name the current search found, one per line (only ever appended to).
FOUND_FILE = os.path.join(CACHE_DIR, "found.txt")
_last_seq = [0]


def _atomic_write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    if os.path.exists(path):
        try:
            os.replace(path, path + ".bak")
        except OSError:
            pass
    os.replace(tmp, path)


def read_state():
    for path in (STATE_FILE, STATE_FILE + ".bak"):
        try:
            with open(path, "rb") as f:
                state = json.loads(f.read())
            break
        except (OSError, ValueError):
            state = None
    if not isinstance(state, dict):
        return b"{}"
    sess = state.get("session")
    if isinstance(sess, dict) and isinstance(sess.get("found"), list):
        # Older versions kept every found name inside state.json: move them to found.txt once.
        with _state_lock:
            names = [n for n in sess["found"] if isinstance(n, str)]
            os.makedirs(CACHE_DIR, exist_ok=True)
            _atomic_write(FOUND_FILE, ("\n".join(names) + "\n" if names else "").encode())
            sess["found"] = len(names)
            state["version"] = 4
            _atomic_write(STATE_FILE, json.dumps(state).encode())
    _last_seq[0] = max(_last_seq[0], int(state.get("seq") or 0))
    return json.dumps(state).encode()


def read_found():
    try:
        with open(FOUND_FILE, "rb") as f:
            return f.read()
    except OSError:
        return b""


STATE = {}   # settings + starred names (from the window) and the search session (from the engine)


def _persist_state():
    _atomic_write(STATE_FILE, json.dumps(STATE).encode())


def load_state():
    global STATE
    try:
        STATE = json.loads(read_state())
    except ValueError:
        STATE = {}
    STATE["version"] = 5
    return STATE


def write_settings(data):
    """The window saves settings and starred names; the search itself is saved by the engine."""
    incoming = json.loads(data)
    if not isinstance(incoming, dict):
        raise ValueError("bad state")
    os.makedirs(CACHE_DIR, exist_ok=True)
    with _state_lock:
        if isinstance(incoming.get("settings"), dict):
            STATE["settings"] = incoming["settings"]
        if isinstance(incoming.get("saved"), list):
            STATE["saved"] = [n for n in incoming["saved"] if isinstance(n, str)][:100000]
        _persist_state()


def save_session(sess):
    os.makedirs(CACHE_DIR, exist_ok=True)
    with _state_lock:
        STATE["session"] = sess
        _persist_state()


def append_found(names):
    if not names:
        return
    os.makedirs(CACHE_DIR, exist_ok=True)
    with _state_lock:
        with open(FOUND_FILE, "ab") as f:
            f.write(("\n".join(names) + "\n").encode())
            f.flush()
            os.fsync(f.fileno())


def reset_found():
    os.makedirs(CACHE_DIR, exist_ok=True)
    with _state_lock:
        _atomic_write(FOUND_FILE, b"")


# ---------------------------------------------------------------- HTTPS fix
def ensure_certificates():
    """python.org's Python on macOS ships without CA certificates until you run
    'Install Certificates.command'. Fall back to certifi if verification fails."""
    try:
        urllib.request.urlopen("https://raw.githubusercontent.com", timeout=8).close()
        return
    except urllib.error.HTTPError:
        return
    except Exception as e:
        if "CERTIFICATE" not in str(e).upper():
            return
    try:
        import certifi  # noqa
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "--user", "--quiet", "certifi"],
                       capture_output=True)
        try:
            import site
            sys.path.append(site.getusersitepackages())
            import certifi  # noqa
        except ImportError:
            return
    os.environ["SSL_CERT_FILE"] = certifi.where()


# ---------------------------------------------------------------- Mojang
def lookup(names):
    """Return (status, taken_names or None) for up to 10 names."""
    body = json.dumps(names).encode()
    deadline = time.time() + 45
    while True:
        with _pace_lock:
            wait = _pace["last"] + _pace["gap"] - time.time()
            if wait > 0:
                time.sleep(wait)
            _pace["last"] = time.time()
            code = 0
            req = urllib.request.Request(BULK_URL, data=body, method="POST", headers={
                "Content-Type": "application/json", "User-Agent": "name-finder"})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    data = json.loads(r.read() or b"[]")
                _pace["ok_streak"] += 1
                if _pace["ok_streak"] >= 20 and _pace["gap"] > GAP_STEADY:  # recovering: step back
                    _pace["gap"] = max(GAP_STEADY, _pace["gap"] - 0.05)
                    _pace["ok_streak"] = 0
                return 200, [p["name"] for p in data]
            except urllib.error.HTTPError as e:
                code = e.code
            except (urllib.error.URLError, OSError, ValueError):
                code = 0
            if code == 429:
                _pace["gap"] = min(GAP_MAX, _pace["gap"] * 1.25)
                _pace["ok_streak"] = 0
        if time.time() + 5 > deadline:
            return (code or 502), None
        time.sleep(5 if code == 429 else 2)  # 403s from Mojang are random; retry


def locked_names():
    """Names a tracking site says are in their cooldown (look free, can't be claimed yet)."""
    with _locked_lock:
        if _locked_cache["names"] is not None and time.time() - _locked_cache["at"] < LOCKED_CACHE_SECONDS:
            return _locked_cache["names"]
        req = urllib.request.Request(LOCKED_URL, headers={"User-Agent": "name-finder"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read())
        if not isinstance(data, dict) or not isinstance(data.get("names"), list):
            raise ValueError("unexpected response")
        now = datetime.now(timezone.utc).timestamp()
        names = set()
        for item in data["names"]:
            try:
                drop = datetime.fromisoformat(item["dropDate"].replace("Z", "+00:00")).timestamp()
                if drop > now and isinstance(item.get("name"), str):
                    names.add(item["name"].lower())
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        _locked_cache.update(at=time.time(), names=names)
        return names


def word_file(kind):
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, f"words_{kind}.txt")
    if not os.path.exists(path):
        req = urllib.request.Request(WORD_LISTS[kind], headers={"User-Agent": "name-finder"})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read()
        with open(path + ".tmp", "wb") as f:
            f.write(data)
        os.replace(path + ".tmp", path)
    with open(path, "rb") as f:
        return f.read()


# ---------------------------------------------------------------- keep awake
def set_awake(on):
    """Stop the Mac from idling to sleep (and App Nap) during long searches."""
    if on and not _awake["proc"] and sys.platform == "darwin":
        try:
            _awake["proc"] = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        except OSError:
            pass
        try:
            from Foundation import NSProcessInfo
            _awake["activity"] = NSProcessInfo.processInfo().beginActivityWithOptions_reason_(
                0x00FFFFFF, "Checking Minecraft names")
        except Exception:
            pass
    elif not on:
        if _awake["proc"]:
            _awake["proc"].terminate()
            _awake["proc"] = None
        if _awake["activity"] is not None:
            try:
                from Foundation import NSProcessInfo
                NSProcessInfo.processInfo().endActivity_(_awake["activity"])
            except Exception:
                pass
            _awake["activity"] = None


# ---------------------------------------------------------------- phone access
def lan_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # no packet is sent
            ip = s.getsockname()[0]
        return None if ip.startswith("127.") else ip
    except OSError:
        return None


def set_lan(on):
    if on and not _lan["server"]:
        ip = lan_ip()
        if not ip:
            raise RuntimeError("This Mac doesn't seem to be on a Wi-Fi or local network.")
        srv = http.server.ThreadingHTTPServer(("0.0.0.0", free_port(8865)), Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        _lan.update(server=srv, url=f"http://{ip}:{srv.server_address[1]}/")
    elif not on and _lan["server"]:
        _lan["server"].shutdown()
        _lan["server"].server_close()
        _lan.update(server=None, url=None)
    return {"on": bool(_lan["server"]), "url": _lan["url"]}


# ---------------------------------------------------------------- search engine
# The search runs here, in its own thread, so it keeps going at full speed whether
# or not the window is focused, covered or minimised. The window only shows progress.
# Name generators match the page's JavaScript exactly (same seed -> same names in the
# same order), so searches saved by older versions resume at the same spot.
import math
import random as _random

MAX_EXHAUSTIVE = 2_000_000
SAMPLE_MS, MAX_SAMPLES = 30000, 500


def _imul(a, b):
    return (a * b) & 0xFFFFFFFF


def mulberry32(seed):
    st = [seed & 0xFFFFFFFF]

    def r():
        a = (st[0] + 0x6D2B79F5) & 0xFFFFFFFF
        st[0] = a
        t = _imul(a ^ (a >> 15), 1 | a)
        t = ((t + _imul(t ^ (t >> 7), 61 | t)) & 0xFFFFFFFF) ^ t
        return ((t ^ (t >> 14)) & 0xFFFFFFFF) / 4294967296
    return r


def _pick(a, r):
    return a[int(math.floor(r() * len(a)))]


def _rep(s, k):
    return list(s) * k


ONSETS = _rep("bcdfghjklmnprstvwyz", 3) + ["bl", "br", "ch", "cl", "cr", "dr", "fl", "fr", "gl", "gr", "kr", "pl", "pr", "qu", "sh", "sk", "sl", "sm", "sn", "sp", "st", "sw", "th", "tr", "vr", "wr", "zh"]
VOWELS = _rep("aeiou", 6) + ["y", "ai", "ay", "ea", "ee", "ei", "ie", "oa", "oo", "ou", "oy"]
CODAS = _rep("bdgklmnprstxz", 2) + ["ck", "ft", "ld", "lk", "ll", "lt", "mb", "mm", "mp", "nd", "ng", "nk", "nn", "nt", "rk", "rn", "rt", "sh", "sk", "ss", "st", "th", "tt", "zz"]
CL = {o for o in ONSETS if len(o) == 2}
START3 = {"str", "spr", "scr", "spl", "thr", "shr", "chr", "squ"}
END2 = {c for c in CODAS if len(c) == 2} | {"ch", "rd", "rm", "rp", "lf", "lp", "ps", "ts", "ks"}
_CONS = re.compile(r"[^aeiouy]+")


def sayable(n):
    if not re.fullmatch(r"[a-z]+", n) or not re.search(r"[aeiouy]", n):
        return False
    if re.search(r"(.)\1\1", n) or re.search(r"[aeiou]{3,}", n) or re.search(r"q(?!u)", n) or n[-1] in "jvq":
        return False
    if re.match(r"(ee|ie|ea|oa|ue|ay|ey)", n) or re.search(r"[aeiou]y([^aeiouy]{2}|[^aeiouyds]\Z)", n):
        return False
    for m in _CONS.finditer(n):
        r = m.group()
        if len(r) == 1:
            continue
        if m.start() == 0:
            if r not in CL and r not in START3:
                return False
        elif m.end() == len(n):
            if len(r) > 2 or r not in END2:
                return False
        else:
            if len(r) > 3:
                return False
            h = r.find("h", 1)
            if h > 0 and r[h - 1] not in "cstpwz":
                return False
            if len(r) == 3 and not (r[0] == r[1] or (r[0] in "lmnrs" and r[1:] in CL)):
                return False
    return True


def pronounce_score(n):
    score = min(len(re.findall(r"[aeiouy]+", n)), 4) * 2
    if re.match(r"[aeiou]", n):
        score += 1
    if re.search(r"[aeiou]\Z", n):
        score += 2
    if re.search(r"(.)\1", n):
        score -= 2
    if re.search(r"(.)\1\1", n):
        score -= 5
    if re.search(r"q(?!u)", n):
        score -= 5
    for m in _CONS.finditer(n):
        c = m.group()
        if len(c) == 1:
            continue
        if m.start() == 0:
            score += 2 if (c in CL or c in START3) else -len(c) * 2
        elif m.end() == len(n):
            score += 1 if c in END2 else -len(c) * 2
        else:
            score -= len(c) * 2
    if re.search(r"(.)[aeiouy]\1", n):
        score -= 2
    return score


def _range(c):
    if c.get("len") == "exact":
        return int(c["exact"]), int(c["exact"])
    a, b = int(c["min"]), int(c["max"])
    return min(a, b), max(a, b)


def _alphabet(c):
    return "abcdefghijklmnopqrstuvwxyz" + ("0123456789" if c.get("digits") else "") + ("_" if c.get("underscore") else "")


def _fits(n, c):
    mn, mx = _range(c)
    l = n.lower()
    return mn <= len(l) <= mx and l.startswith(c.get("starts", "")) and l.endswith(c.get("ends", "")) and c.get("contains", "") in l


def make_pron(mn, r):
    s = ""
    while len(s) < mn:
        if not s or r() < .75:
            s += _pick(ONSETS, r)
        s += _pick(VOWELS, r)
        if r() < .45:
            s += _pick(CODAS, r)
    return s


def make_random(mn, mx, c, r):
    ch = list(_alphabet(c))
    L = mn + int(math.floor(r() * (mx - mn + 1)))
    return "".join(_pick(ch, r) for _ in range(L))


_word_cache = {}


def word_list(kind):
    if kind not in _word_cache:
        text = word_file(kind).decode("utf-8", "ignore")
        out = (w.strip().lower() for w in text.split("\n"))
        _word_cache[kind] = list(dict.fromkeys(w for w in out if re.fullmatch(r"[a-z]+", w)))
    return _word_cache[kind]


class ListStream:
    def __init__(self, items):
        self.items, self.i = items, 0
        self.size = len(items)

    @property
    def pos(self):
        return self.i

    def next(self):
        if self.i < len(self.items):
            self.i += 1
            return self.items[self.i - 1]
        return None

    def save(self):
        return {"i": self.i}

    def restore(self, st):
        self.i = int(st.get("i", 0))


class ExhaustiveStream:
    def __init__(self, c):
        mn, mx = _range(c)
        self.A = list(_alphabet(c))
        self.pre, self.suf, self.contains = c.get("starts", ""), c.get("ends", ""), c.get("contains", "")
        self.plans = []
        for L in range(mn, mx + 1):
            m = L - len(self.pre) - len(self.suf)
            if m >= 0:
                self.plans.append((m, len(self.A) ** m))
        self.size = sum(p[1] for p in self.plans)
        self.pi = self.idx = self.pos = 0

    def next(self):
        A, n_a = self.A, len(self.A)
        while self.pi < len(self.plans):
            m, size = self.plans[self.pi]
            if self.idx >= size:
                self.pi += 1
                self.idx = 0
                continue
            k = self.idx
            self.idx += 1
            mid = ""
            for _ in range(m):
                mid = A[k % n_a] + mid
                k //= n_a
            self.pos += 1
            n = self.pre + mid + self.suf
            if self.contains in n:
                return n
        return None

    def save(self):
        return {"pi": self.pi, "idx": self.idx, "pos": self.pos}

    def restore(self, st):
        self.pi, self.idx, self.pos = int(st["pi"]), int(st["idx"]), int(st["pos"])


class RandomStream:
    def __init__(self, c, r, real):
        self.c, self.r, self.real = c, r, real
        self.mn, self.mx = _range(c)
        self.seen, self.taken = set(), 0
        self.size, self.pos = math.inf, None

    def next(self):
        c, r = self.c, self.r
        for _ in range(40000):
            n = make_pron(self.mn, r) if c["mode"] == "pron" else make_random(self.mn, self.mx, c, r)
            if n in self.seen or not _fits(n, c):
                continue
            if c["mode"] == "pron" and (not sayable(n) or n in self.real):
                continue
            self.seen.add(n)
            self.taken += 1
            return n
        return None

    def save(self):
        return {"taken": self.taken}

    def restore(self, st):
        while self.taken < int(st.get("taken", 0)) and self.next() is not None:
            pass


def make_stream(c, seed, resume_at=None):
    r = mulberry32(seed)
    if c["mode"] == "words":
        eligible = [n for n in word_list(c.get("list", "all")) if _fits(n, c)]
        common = word_list("common")
        rank = {w: i for i, w in enumerate(common)}
        items = eligible
        top_n = int(c.get("topN") or 0)
        if top_n > 0:
            in_list, picked = set(eligible), set()
            mn, mx = _range(c)
            for length in range(mn, mx + 1):
                count = 0
                for w in common:
                    if len(w) != length or w not in in_list:
                        continue
                    picked.add(w)
                    count += 1
                    if count >= top_n:
                        break
            items = [w for w in eligible if w in picked]
        if c.get("prioritize") or top_n > 0:
            items = sorted(items, key=lambda w: (rank.get(w, math.inf), -pronounce_score(w), w))
        else:
            items = sorted(items)
            for i in range(len(items) - 1, 0, -1):
                j = int(math.floor(r() * (i + 1)))
                items[i], items[j] = items[j], items[i]
        st = ListStream(items)
    elif c["mode"] == "random" and c.get("exhaustive"):
        st = ExhaustiveStream(c)
    else:
        real = set()
        if c["mode"] == "pron":
            try:
                real = set(word_list("all"))
            except Exception:
                pass
        st = RandomStream(c, r, real)
    if resume_at:
        st.restore(resume_at)
    return st


class Search:
    """One search at a time. Owns the session saved in state.json and found.txt."""

    def __init__(self):
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.thread = None
        self.stop_flag = False
        self.sess = None
        self.found = []          # free names, in the order found
        self.phase = "idle"      # starting / checking / throttled / error / paused / done / idle
        self.detail = None       # names being checked, or an error code
        self.run_start = 0.0

    # ---- persistence
    def load(self, state):
        sess = state.get("session")
        if isinstance(sess, dict) and isinstance(sess.get("cfg"), dict):
            if sess.get("status") == "running":
                sess["status"] = "paused"   # the app was closed mid-search
            sess.setdefault("elapsed", 0)
            sess.setdefault("samples", [])
            sess.setdefault("id", sess.get("startedAt") or int(time.time() * 1000))
            self.sess = sess
            text = read_found().decode("utf-8", "ignore")
            self.found = list(dict.fromkeys(x for x in text.split("\n") if x))
            self.phase = sess["status"]

    def persist(self):
        save_session(self.sess)

    # ---- controls
    def start(self, cfg):
        with self.lock:
            self._halt()
            c = json.loads(json.dumps(cfg))
            if c.get("mode") == "random" and c.get("exhaustive"):
                size = ExhaustiveStream(c).size
                if size > MAX_EXHAUSTIVE:
                    raise ValueError("That's over 2 million names. Shorten the length or the character set.")
            self.sess = {"id": int(time.time() * 1000), "cfg": c, "seed": _random.getrandbits(32), "state": None,
                         "queue": [], "found": 0, "checked": 0, "size": None, "pos": 0, "status": "running",
                         "startedAt": int(time.time() * 1000), "elapsed": 0, "samples": []}
            self.found = []
            reset_found()
            self._launch()

    def resume(self):
        with self.lock:
            if not self.sess or self.sess.get("status") != "paused" or self._alive():
                return
            self.sess.setdefault("id", self.sess.get("startedAt") or int(time.time() * 1000))
            self.sess["status"] = "running"
            self._launch()

    def pause(self):
        with self.lock:
            if self._alive():
                self.stop_flag = True
                self.wake.set()

    def clear(self):
        with self.lock:
            self._halt()
            self.sess, self.found, self.phase = None, [], "idle"
            reset_found()
            self.persist()

    # ---- internals
    def _alive(self):
        return self.thread is not None and self.thread.is_alive()

    def _halt(self):
        if self._alive():
            self.stop_flag = True
            self.wake.set()
            self.thread.join(timeout=60)

    def _launch(self):
        self.stop_flag = False
        self.wake.clear()
        self.phase, self.detail = "starting", None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def elapsed_now(self):
        s = self.sess
        if not s:
            return 0
        return s["elapsed"] + (int((time.time() - self.run_start) * 1000) if self.phase not in ("paused", "done", "idle") and self.run_start else 0)

    def _sample(self, force):
        s = self.sess
        h = s.setdefault("samples", [])
        t, checked = s["elapsed"], s["checked"]
        last = h[-1] if h else None
        if last and last[1] == checked:
            return
        if not force and last and t - last[0] < SAMPLE_MS:
            return
        h.append([t, checked, len(self.found)])
        if len(h) > MAX_SAMPLES:
            s["samples"] = [p for i, p in enumerate(h) if i % 2 == 0 or i == len(h) - 1]

    def _tick(self):
        now = time.time()
        self.sess["elapsed"] += int((now - self.run_start) * 1000)
        self.run_start = now

    def _wait(self, seconds):
        self.wake.wait(seconds)
        return not self.stop_flag

    def _run(self):
        s = self.sess
        c = s["cfg"]
        self.run_start = time.time()
        try:
            st = make_stream(c, int(s["seed"]), s.get("state"))
        except Exception as e:
            self.phase, self.detail = "error", "Could not load the word list. Check your internet connection, then press Resume."
            s["status"] = "paused"
            self.persist()
            return
        locked = set()
        if c.get("skipLocked"):
            try:
                locked = locked_names()
            except Exception:
                pass
        s["size"] = st.size if st.size != math.inf else None
        set_awake(True)
        self._sample(True)
        self.persist()
        want = math.inf if c.get("exhaustive") else int(c.get("count") or 20)
        queue = list(s.get("queue") or [])
        ran_out = False
        try:
            while not self.stop_flag and len(self.found) < want:
                while len(queue) < 10:
                    n = st.next()
                    while n is not None and n in locked:
                        n = st.next()
                    if n is None:
                        break
                    if VALID.match(n):
                        queue.append(n)
                if not queue:
                    ran_out = True
                    break
                batch = queue[:10]
                self.phase, self.detail = "checking", batch
                code, taken = lookup(batch)
                if taken is None:
                    if code == 429:
                        self.phase, self.detail = "throttled", None
                        self._tick()
                        if not self._wait(20):
                            break
                    else:
                        self.phase, self.detail = "error", code
                        self._tick()
                        if not self._wait(10):
                            break
                    continue
                del queue[:len(batch)]
                taken = {t.lower() for t in taken}
                fresh = []
                for n in batch:
                    if n.lower() in taken or len(self.found) + len(fresh) >= want:
                        continue
                    shown = n if c["mode"] == "random" else n[:1].upper() + n[1:]
                    fresh.append(shown)
                with self.lock:
                    self.found.extend(fresh)
                    append_found(fresh)
                    s["checked"] += len(batch)
                    s["state"], s["queue"] = st.save(), list(queue)
                    s["pos"] = st.pos or 0
                    s["found"] = len(self.found)
                    self._tick()
                    self._sample(False)
                    self.persist()
        finally:
            set_awake(False)
            with self.lock:
                self._tick()
                s["state"], s["queue"] = st.save(), list(queue)
                s["pos"] = st.pos or 0
                s["found"] = len(self.found)
                if ran_out or len(self.found) >= want:
                    s["status"] = "done"
                    self.phase, self.detail = "done", ("ranout" if ran_out and not c.get("exhaustive") and len(self.found) < want else None)
                else:
                    s["status"] = "paused"
                    if self.phase not in ("error",) or self.stop_flag:
                        self.phase, self.detail = "paused", None
                self._sample(True)
                self.persist()

    # ---- what the window polls
    def snapshot(self, since=0, sid=None):
        with self.lock:
            s = self.sess
            if not s:
                return {"session": None, "phase": "idle"}
            meta = {k: v for k, v in s.items() if k not in ("queue", "state")}
            meta["found"] = len(self.found)
            meta["elapsed"] = self.elapsed_now()
            same = sid is not None and str(sid) == str(s.get("id"))
            start = since if same and 0 <= since <= len(self.found) else 0
            return {"session": meta, "phase": self.phase, "detail": self.detail, "reset": not same,
                    "from": start, "names": self.found[start:start + 50000]}


SEARCH = Search()


# ---------------------------------------------------------------- web server
class Handler(http.server.BaseHTTPRequestHandler):
    def send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def local(self):
        """True only for requests from this Mac itself (not from the phone)."""
        return self.client_address[0] in ("127.0.0.1", "::1") and self.server.server_address[0] == "127.0.0.1"

    def body(self, limit=200000):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(min(n, limit)) or b"{}")

    def do_GET(self):
        _last_ping[0] = time.time()
        if self.path in ("/", "/index.html"):
            return self.send(200, PAGE, "text/html; charset=utf-8")
        if self.path == "/api/ping":
            return self.send(200, {"ok": True, "local": self.local(), "window": _window[0] is not None})
        if self.path == "/api/lan" and self.local():
            return self.send(200, {"on": bool(_lan["server"]), "url": _lan["url"]})
        if self.path == "/api/state" and self.local():
            return self.send(200, read_state())
        if self.path == "/api/found":
            return self.send(200, read_found(), "text/plain; charset=utf-8")
        if self.path.startswith("/api/search"):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            since = int((q.get("since") or ["0"])[0] or 0)
            sid = (q.get("id") or [None])[0]
            return self.send(200, SEARCH.snapshot(since, sid))
        if self.path == "/api/locked":
            try:
                return self.send(200, {"names": sorted(locked_names())})
            except Exception as e:
                return self.send(502, {"error": str(e)})
        m = re.fullmatch(r"/api/words/(all|common)", self.path)
        if m:
            try:
                return self.send(200, word_file(m.group(1)), "text/plain; charset=utf-8")
            except Exception as e:
                return self.send(502, {"error": f"could not download word list: {e}"})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        _last_ping[0] = time.time()
        if self.path == "/api/state":
            if not self.local():
                return self.send(403, {"error": "only available on the Mac"})
            try:
                n = int(self.headers.get("Content-Length", 0))
                write_settings(self.rfile.read(min(n, 50_000_000)))
                return self.send(200, {"ok": True})
            except Exception as e:
                return self.send(400, {"error": str(e)})
        if self.path.startswith("/api/search/"):
            try:
                body = self.body(1_000_000)
            except Exception:
                body = {}
            action = self.path.rsplit("/", 1)[1]
            try:
                if action == "start":
                    SEARCH.start(body.get("cfg") or {})
                elif action == "resume":
                    SEARCH.resume()
                elif action == "pause":
                    SEARCH.pause()
                elif action == "clear":
                    SEARCH.clear()
                else:
                    return self.send(404, {"error": "not found"})
            except ValueError as e:
                return self.send(400, {"error": str(e)})
            return self.send(200, SEARCH.snapshot())
        try:
            data = self.body()
        except Exception:
            return self.send(400, {"error": "bad request"})
        if self.path == "/api/check":
            names = data.get("names")
            if not (isinstance(names, list) and 1 <= len(names) <= 10
                    and all(isinstance(x, str) and VALID.match(x) for x in names)):
                return self.send(400, {"error": "bad request"})
            code, taken = lookup(names)
            if taken is None:
                return self.send(code if code >= 400 else 502, {"error": "mojang"})
            return self.send(200, {"taken": taken, "gap": round(_pace["gap"], 2)})
        if not self.local():
            return self.send(403, {"error": "only available on the Mac"})
        if self.path == "/api/lan":
            try:
                return self.send(200, set_lan(bool(data.get("on"))))
            except Exception as e:
                return self.send(500, {"error": str(e)})
        if self.path == "/api/awake":
            set_awake(bool(data.get("on")))
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})

    def log_message(self, *args):
        pass


def free_port(start):
    for port in range(start, start + 50):
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1" if start == 8765 else "0.0.0.0", port))
                return port
            except OSError:
                continue
    return 0


def already_running(port=8765):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1) as r:
            return json.loads(r.read()).get("ok") is True
    except Exception:
        return False


# ---------------------------------------------------------------- app window
class WindowApi:
    """Functions the page can call when it runs inside the app window."""

    def copy(self, text):
        subprocess.run(["pbcopy"], input=str(text).encode("utf-8"))
        return True

    def save(self, text, filename):
        import webview
        win = _window[0]
        kind = webview.FileDialog.SAVE if hasattr(webview, "FileDialog") else webview.SAVE_DIALOG
        result = win.create_file_dialog(kind, save_filename=str(filename),
                                        directory=os.path.expanduser("~/Downloads"))
        if not result:
            return None
        path = result if isinstance(result, str) else result[0]
        with open(path, "w", encoding="utf-8") as f:
            f.write(str(text))
        return path

    def reveal(self, path):
        subprocess.run(["open", "-R", str(path)])
        return True


def dress_up_app():
    """Give the window our own name and Dock icon instead of 'Python'."""
    try:
        from Foundation import NSBundle
        info = NSBundle.mainBundle().localizedInfoDictionary() or NSBundle.mainBundle().infoDictionary()
        info["CFBundleName"] = APP_NAME
    except Exception:
        pass
    try:
        from AppKit import NSApplication, NSImage
        icon = os.path.join(HERE, "AppIcon.icns")
        if os.path.exists(icon):
            NSApplication.sharedApplication().setApplicationIconImage_(
                NSImage.alloc().initWithContentsOfFile_(icon))
    except Exception:
        pass


def run_window(url):
    import webview
    dress_up_app()
    win = webview.create_window(APP_NAME, url, width=1240, height=880, min_size=(380, 600),
                                js_api=WindowApi(), background_color="#F5F6F1", text_select=True)
    _window[0] = win
    webview.start(private_mode=False, storage_path=os.path.join(CACHE_DIR, "webview"))


def main():
    window = "--window" in sys.argv
    if already_running():
        url = "http://127.0.0.1:8765/"
        if window:
            try:
                return run_window(url)  # second window on the running server
            except Exception:
                pass
        webbrowser.open(url)
        return
    ensure_certificates()
    SEARCH.load(load_state())
    port = free_port(8765)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    url = f"http://127.0.0.1:{server.server_address[1]}/"

    if window:
        try:
            import webview  # noqa
        except ImportError:
            window = False
    if window:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            run_window(url)
        finally:
            SEARCH.pause()
            if SEARCH.thread:
                SEARCH.thread.join(timeout=25)
            set_awake(False)
            set_lan(False)
        return

    print(f"{APP_NAME} is running at {url}")
    print("Close this window or press Ctrl+C to quit.")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    if "--quit-when-idle" in sys.argv:  # launched from the app without a window
        def watchdog():
            while time.time() - _last_ping[0] < 120:
                time.sleep(10)
            os._exit(0)
        threading.Thread(target=watchdog, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        set_awake(False)


PAGE = r"""__PAGE__"""

if __name__ == "__main__":
    main()

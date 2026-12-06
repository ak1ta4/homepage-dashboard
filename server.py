"""Home / System 01 — local agent.

Serves the dashboard from ./web and exposes real machine stats on
http://127.0.0.1:47800/api/stats. Only listens on loopback.

Run:  pythonw server.py   (no console window)
"""
import asyncio
import ctypes
import json
import os
import platform
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import winreg
from ctypes import wintypes
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

def _ensure_user_site():
    """Make the dependencies importable however Windows starts us.

    1. A project-local `.deps` folder (`pip install --target .deps -r requirements.txt`)
       wins: it is visible to every process. Packages installed with `pip install --user`
       from a sandboxed/MSIX app land in that app's private copy of %APPDATA%, which a
       scheduled task or the Startup folder never sees.
    2. Otherwise add %APPDATA%\\Python\\PythonXY\\site-packages explicitly, resolving the
       real Roaming folder even when APPDATA is missing at sign-in."""
    import site
    deps = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".deps")
    if os.path.isdir(deps) and deps not in sys.path:
        site.addsitedir(deps)
        sys.path.remove(deps)
        sys.path.insert(0, deps)
    roots = [os.environ.get("APPDATA")]
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders")
        roots.append(winreg.QueryValueEx(k, "AppData")[0])
    except OSError:
        pass
    roots.append(os.path.join(os.environ.get("USERPROFILE") or os.path.expanduser("~"), "AppData", "Roaming"))
    ver = f"Python{sys.version_info.major}{sys.version_info.minor}"
    for root in filter(None, roots):
        path = os.path.join(root, "Python", ver, "site-packages")
        if os.path.isdir(path) and path not in sys.path:
            site.addsitedir(path)
    if not os.environ.get("APPDATA") and roots[1:2]:
        os.environ["APPDATA"] = roots[1]  # for anything else that relies on it


_ensure_user_site()

try:
    import psutil
except ImportError as _e:  # pythonw shows nothing: leave a trace in %TEMP%\home_agent.log
    with open(os.path.join(os.environ.get("TEMP", "."), "home_agent.log"), "a", encoding="utf-8") as _f:
        _roam = os.path.join(os.environ.get("APPDATA") or "", "Python")
        try:
            _ls = os.listdir(_roam)
        except OSError as _err:
            _ls = f"<{_err}>"
        _f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + f"cannot import psutil ({_e}) with {sys.executable}"
                 f" · APPDATA={os.environ.get('APPDATA')} · {_roam} → {_ls} · user={os.environ.get('USERNAME')}"
                 f" · flags.no_user_site={sys.flags.no_user_site} · sys.path={sys.path}\n")
    raise

PORT = int(os.environ.get("HOME_PORT", "47800"))
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
# Optional extra pages served under /<name>/ (e.g. the AKITA LAB wallpaper in ./akita-lab).
EXTRA_DIRS = {"akita": os.path.join(os.path.dirname(os.path.abspath(__file__)), "akita-lab")}
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
EXT_SCHEMES = ("moz-extension://", "chrome-extension://")


def web_origins():
    """Extra https origins allowed to call the agent (config.json "origins"),
    e.g. the GitHub Pages copy of the dashboard."""
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return {o.rstrip("/") for o in json.load(f).get("origins", [])
                    if isinstance(o, str) and o.startswith("https://")}
    except (OSError, ValueError, AttributeError):
        return set()
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.json")
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
MAX_BODY = 512 * 1024


def load_config():
    """Local, git-ignored settings (see config.example.json). Only the weather block is exposed."""
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            w = json.load(f).get("weather") or {}
        return {"weather": {
            "city": str(w["city"])[:60], "region": str(w.get("region", ""))[:60],
            "lat": float(w["lat"]), "lon": float(w["lon"]),
        }}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


_suggest_cache = {}


def google_suggest(q):
    """Google's public autocomplete endpoint. The page can't call it directly (no CORS)."""
    if q in _suggest_cache:
        return _suggest_cache[q]
    url = "https://suggestqueries.google.com/complete/search?" + urlencode(
        {"client": "firefox", "hl": "es", "ie": "utf-8", "oe": "utf-8", "q": q})
    try:
        with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=2) as r:
            out = [s for s in json.loads(r.read().decode("utf-8", "replace"))[1] if isinstance(s, str)][:8]
    except Exception:
        return []
    if len(_suggest_cache) > 300:
        _suggest_cache.clear()
    _suggest_cache[q] = out
    return out

# ---------- Browser history (autocomplete for the search box) ----------
# Pages can't see the browser's history, so the agent reads it from the browser's own
# history file and hands back the sites and pages you visit most. Auto-detects Chrome, Edge,
# Brave, Vivaldi, Opera and Firefox and uses whichever was written to last; config.json
# "history" can point at a specific file instead, or be false to turn this off.
HISTORY_TTL = 60
_history = {"at": 0.0, "out": None}
_history_lock = threading.Lock()
CHROMIUM_DIRS = {
    "Chrome": r"Google\Chrome\User Data", "Edge": r"Microsoft\Edge\User Data",
    "Brave": r"BraveSoftware\Brave-Browser\User Data", "Vivaldi": r"Vivaldi\User Data",
    "Chromium": r"Chromium\User Data",
}


def history_files():
    """[(browser, path)] of every history file found, most recently written first."""
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            pick = json.load(f).get("history", True)
    except (OSError, ValueError, AttributeError):
        pick = True
    if pick is False:
        return []
    if isinstance(pick, str):
        kind = "Firefox" if pick.lower().endswith("places.sqlite") else "Chromium"
        return [(kind, pick)] if os.path.isfile(pick) else []
    import glob
    local, roam = os.environ.get("LOCALAPPDATA", ""), os.environ.get("APPDATA", "")
    found = []
    for name, sub in CHROMIUM_DIRS.items():
        for p in glob.glob(os.path.join(local, sub, "*", "History")):
            found.append((name, p))
    for sub in ("Opera Stable", "Opera GX Stable"):
        for p in (os.path.join(roam, "Opera Software", sub, "History"),
                  os.path.join(roam, "Opera Software", sub, "Default", "History")):
            if os.path.isfile(p):
                found.append(("Opera", p))
    for p in glob.glob(os.path.join(roam, "Mozilla", "Firefox", "Profiles", "*", "places.sqlite")):
        found.append(("Firefox", p))
    return sorted(found, key=lambda bp: os.path.getmtime(bp[1]), reverse=True)


def _read_history(browser, path):
    """Rows (url, title, visits, typed, last visit as unix time) from a copy of the file:
    the browser keeps the original locked while it runs."""
    import shutil
    import sqlite3
    import tempfile
    tmp = tempfile.mkdtemp(prefix="home_hist_")
    try:
        copy = os.path.join(tmp, "h.sqlite")
        shutil.copyfile(path, copy)
        for ext in ("-wal", "-journal"):  # Firefox keeps recent visits in its WAL
            if os.path.isfile(path + ext):
                shutil.copyfile(path + ext, copy + ext)
        con = sqlite3.connect(copy)
        try:
            if browser == "Firefox":
                sql = ("SELECT url, title, visit_count, typed, last_visit_date / 1000000.0 FROM moz_places"
                       " WHERE hidden = 0 AND visit_count > 0 AND url LIKE 'http%'"
                       " ORDER BY last_visit_date DESC LIMIT 20000")
            else:  # Chromium: microseconds since 1601
                sql = ("SELECT url, title, visit_count, typed_count, last_visit_time / 1000000.0 - 11644473600"
                       " FROM urls WHERE hidden = 0 AND url LIKE 'http%' ORDER BY last_visit_time DESC LIMIT 20000")
            return con.execute(sql).fetchall()
        finally:
            con.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def browser_history():
    """Top sites (for inline autofill: "y" → youtube.com) and top pages (matched by title).
    Score = visits, typed visits counting extra, fading over a month or so."""
    with _history_lock:
        if _history["out"] is not None and time.time() - _history["at"] < HISTORY_TTL:
            return _history["out"]
        out = {"browser": None, "hosts": [], "pages": []}
        for browser, path in history_files()[:1]:
            try:
                rows = _read_history(browser, path)
            except Exception as e:
                agent_log(f"history: cannot read {browser} ({e})")
                break
            now = time.time()
            hosts, pages = {}, []
            for url, title, visits, typed, last in rows:
                u = urlparse(url)
                if u.scheme not in ("http", "https") or not u.hostname or len(url) > 2000:
                    continue
                score = ((visits or 0) + 4 * (typed or 0)) / (1 + max(0.0, now - (last or 0)) / (30 * 86400))
                host = u.netloc.lower()
                host = host[4:] if host.startswith("www.") else host
                root = u.path in ("", "/") and not u.query
                h = hosts.setdefault(host, {"h": host, "u": f"{u.scheme}://{u.netloc}/", "t": "", "s": 0.0, "best": -1.0})
                h["s"] += score
                if root and score > h["best"]:  # the address you actually go to, http/https and www or not
                    h.update(u=f"{u.scheme}://{u.netloc}/", t=(title or "")[:120], best=score)
                if not root and not (u.path == "/search" and "q=" in u.query):  # skip search result pages
                    pages.append({"u": url[:600], "t": (title or "")[:120], "s": score})
            top = sorted(hosts.values(), key=lambda h: -h["s"])[:400]
            out = {
                "browser": browser,
                "hosts": [{"h": h["h"], "u": h["u"], "t": h["t"], "s": round(h["s"], 2)} for h in top],
                "pages": [dict(p, s=round(p["s"], 2)) for p in sorted(pages, key=lambda p: -p["s"])[:600]],
            }
        _history.update(at=time.time(), out=out)
        return out


GB = 1024 ** 3
state = {}
lock = threading.Lock()
data_lock = threading.Lock()


def load_data():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def clean_due(v):
    """A task's reminder as local time, YYYY-MM-DDTHH:MM, or "" when there is none."""
    try:
        v = str(v or "")
        datetime.strptime(v, "%Y-%m-%dT%H:%M")
        return v
    except ValueError:
        return ""


def clean_data(d):
    """Keep only the expected shape so a bad client can't write arbitrary blobs."""
    if not isinstance(d, dict):
        raise ValueError("bad payload")
    s = lambda v, n: str(v)[:n] if v is not None else ""
    marks = [
        {"id": s(b.get("id"), 40), "name": s(b.get("name"), 80), "url": s(b.get("url"), 2000)}
        for b in d.get("bookmarks", [])[:200]
        if isinstance(b, dict) and str(b.get("url", "")).startswith(("http://", "https://"))
    ]
    todos = [
        {"id": s(t.get("id"), 40), "text": s(t.get("text"), 500), "done": bool(t.get("done")),
         "created": int(t.get("created") or 0), "due": clean_due(t.get("due")), "notified": False,
         "doneAt": int(t.get("doneAt") or 0) if t.get("done") else 0}
        for t in d.get("todos", [])[:500]
        if isinstance(t, dict) and str(t.get("text", "")).strip()
    ]
    return {"bookmarks": marks, "todos": todos}


def save_data(d):
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DATA_FILE)


def keep_notified(new, old):
    """`notified` belongs to the agent: a page holding older data can't re-arm a reminder,
    while moving a task to a new date does."""
    sent = {(t.get("id"), t.get("due")) for t in old.get("todos", []) if isinstance(t, dict) and t.get("notified")}
    for t in new["todos"]:
        t["notified"] = bool(t["due"]) and (t["id"], t["due"]) in sent


# ---------- Completed tasks clear out the day after ----------
# A task ticked off today stays visible (struck through) until midnight; from the next day on
# it is gone, for every page that shares data.json. `doneAt` is when it was marked done.
purged_ids = set()  # so a page still holding an old copy can't bring a cleared task back


def stamp_done(new, old):
    """Keeps the time each task was completed; a task just ticked gets the current time."""
    prev = {t.get("id"): t.get("doneAt") for t in old.get("todos", []) if isinstance(t, dict) and t.get("done")}
    now_ms = int(time.time() * 1000)
    for t in new["todos"]:
        if not t["done"]:
            t["doneAt"] = 0
        elif prev.get(t["id"]):
            t["doneAt"] = int(prev[t["id"]])
        elif not t.get("doneAt"):
            t["doneAt"] = now_ms


def purge_done(d):
    """Drops tasks completed before today (local time). Returns True when anything changed."""
    todos = d.get("todos")
    if not isinstance(todos, list):
        return False
    today = datetime.now().date()
    keep, changed = [], False
    for t in todos:
        if isinstance(t, dict) and t.get("done"):
            if not t.get("doneAt"):  # ticked before this existed: counts as done today
                t["doneAt"] = int(time.time() * 1000); changed = True
            elif datetime.fromtimestamp(t["doneAt"] / 1000).date() < today:
                purged_ids.add(t.get("id")); changed = True
                continue
        keep.append(t)
    d["todos"] = keep
    return changed


def purge_loop_step():
    with data_lock:
        d = load_data()
        if d and purge_done(d):
            save_data(d)


# ---------- Task reminders ----------
# The agent's own window rather than a Windows notification: those are dropped silently
# (while reporting success) when notifications are off or Do Not Disturb is on.
def show_popup(title, body, slot):
    """Shows reminder_popup.py; True once it is up and waiting for its click."""
    exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reminder_popup.py")
    try:
        p = subprocess.Popen([exe, script, title, body, str(slot)], creationflags=NO_WINDOW)
        code = p.wait(timeout=2)  # it stays open until clicked, so exiting this soon means it failed
        agent_log(f"reminder window failed with code {code}")
        return False
    except subprocess.TimeoutExpired:
        agent_log("reminder shown")
        return True
    except OSError as e:
        agent_log(f"reminder window failed: {e}")
        return False


def due_todos(d, now):
    out = []
    for t in d.get("todos", []):
        due = clean_due(t.get("due")) if isinstance(t, dict) else ""
        if due and not t.get("done") and not t.get("notified") and datetime.strptime(due, "%Y-%m-%dT%H:%M") <= now:
            out.append(t)
    return out


def check_reminders():
    with data_lock:
        due = due_todos(load_data(), datetime.now())
    if not due:
        return
    if len(due) > 3:  # after a long time off: one summary, not a pile of pop-ups
        ok = show_popup(f"{len(due)} tasks due", " · ".join(t["text"] for t in due)[:200], 0)
    else:
        ok = all([show_popup("Task due", t["text"], i) for i, t in enumerate(due)])
    if not ok:
        return  # marked only once shown: the next pass tries again
    for t in due:
        emit(f"REMINDER // {t['text'].upper()}", "r")
    sent = {(t["id"], t["due"]) for t in due}
    with data_lock:
        d = load_data()
        for t in d.get("todos", []):
            if isinstance(t, dict) and (t.get("id"), t.get("due")) in sent:
                t["notified"] = True
        save_data(d)


def reminder_loop():
    while True:
        try:
            purge_loop_step()
            check_reminders()
        except Exception as e:
            agent_log(f"reminder check failed: {e!r}")
        time.sleep(20)


def cpu_name():
    try:
        k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
        return winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
    except OSError:
        return platform.processor()


def primary_iface():
    """Interface that holds the default route's local IP."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 80))
            ip = s.getsockname()[0]
    except OSError:
        return None, None, 0
    stats = psutil.net_if_stats()
    for name, addrs in psutil.net_if_addrs().items():
        if any(a.address == ip for a in addrs):
            st = stats.get(name)
            return name, ip, (st.speed if st else 0)
    return None, ip, 0


class GpuLoad:
    """GPU % exactly like Task Manager: per-engine utilization summed over
    processes (PDH "GPU Engine" counters), then the busiest engine wins.
    nvidia-smi's utilization.gpu is a different, coarser metric."""

    PDH_FMT_DOUBLE = 0x200
    PDH_MORE_DATA = 0x800007D2
    INST = re.compile(r"luid_(\w+?_\w+?)_phys_(\d+)_eng_(\d+)_engtype_(\w+)", re.I)

    class _Value(ctypes.Structure):
        class _U(ctypes.Union):
            _fields_ = [("long", ctypes.c_long), ("double", ctypes.c_double),
                        ("large", ctypes.c_longlong), ("ptr", ctypes.c_void_p)]
        _fields_ = [("CStatus", wintypes.DWORD), ("u", _U)]

    class _Item(ctypes.Structure):
        pass

    _Item._fields_ = [("szName", wintypes.LPWSTR), ("FmtValue", _Value)]

    def __init__(self):
        self.pdh = ctypes.WinDLL("pdh")
        self.query = ctypes.c_void_p()
        self.counter = ctypes.c_void_p()
        if self.pdh.PdhOpenQueryW(None, 0, ctypes.byref(self.query)):
            raise OSError("PdhOpenQuery failed")
        if self.pdh.PdhAddEnglishCounterW(self.query, r"\GPU Engine(*)\Utilization Percentage", 0,
                                          ctypes.byref(self.counter)):
            raise OSError("GPU Engine counters unavailable")
        self.pdh.PdhCollectQueryData(self.query)  # rate counter: first sample primes it

    def read(self):
        if self.pdh.PdhCollectQueryData(self.query):
            return None
        size, count = wintypes.DWORD(0), wintypes.DWORD(0)
        rc = self.pdh.PdhGetFormattedCounterArrayW(self.counter, self.PDH_FMT_DOUBLE,
                                                   ctypes.byref(size), ctypes.byref(count), None)
        if rc & 0xFFFFFFFF != self.PDH_MORE_DATA:
            return None
        buf = (ctypes.c_byte * size.value)()
        if self.pdh.PdhGetFormattedCounterArrayW(self.counter, self.PDH_FMT_DOUBLE, ctypes.byref(size),
                                                 ctypes.byref(count), buf):
            return None
        items = ctypes.cast(buf, ctypes.POINTER(self._Item))
        engines = {}
        for i in range(count.value):
            it = items[i]
            if it.FmtValue.CStatus not in (0, 1):  # VALID / NEW data only
                continue
            m = self.INST.search(it.szName or "")
            if m:
                key = m.groups()
                engines[key] = engines.get(key, 0.0) + it.FmtValue.u.double
        if not engines:
            return 0.0, None
        (_, _, _, kind), top = max(engines.items(), key=lambda kv: kv[1])
        return min(100.0, top), kind.upper()


def gpu():
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,utilization.gpu,temperature.gpu,memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3, creationflags=NO_WINDOW,
        ).stdout.strip().splitlines()[0]
        name, util, temp, used, total = [x.strip() for x in out.split(",")]
        return {"name": name.replace("NVIDIA GeForce ", ""), "util": int(util), "temp": int(temp),
                "vramUsed": int(used) / 1024, "vramTotal": int(total) / 1024}
    except Exception:
        return None


STATIC = {
    "host": socket.gethostname(),
    "os": f"Windows {platform.release()}",
    "build": platform.version().split(".")[-1],
    "cpuName": cpu_name(),
    "threads": psutil.cpu_count(),
}


QUIET_PROCS = {"system idle process", "idle", "system", "registry", "memory compression", "secure system"}


_ntdll = ctypes.WinDLL("ntdll")
_ntdll.NtQuerySystemInformation.argtypes = [ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
_ntdll.NtQuerySystemInformation.restype = ctypes.c_long
_snap = {"buf": ctypes.create_string_buffer(1 << 20), "prev": {}, "t": 0.0}


def _process_snapshot():
    """Every process in one system call: {(pid, created): (name, cpu_100ns, working_set)}.
    psutil asks for each process separately and needs ~2 ms each for protected ones."""
    ret = ctypes.c_ulong()
    while True:
        buf = _snap["buf"]
        st = _ntdll.NtQuerySystemInformation(5, buf, len(buf), ctypes.byref(ret))  # SystemProcessInformation
        if st & 0xFFFFFFFF != 0xC0000004:  # STATUS_INFO_LENGTH_MISMATCH: grow and retry
            break
        _snap["buf"] = ctypes.create_string_buffer(max(ret.value, len(buf)) * 2)
    if st != 0:
        raise OSError(f"NtQuerySystemInformation failed: {st & 0xFFFFFFFF:#x}")
    mv, base, off, out = memoryview(buf), ctypes.addressof(buf), 0, {}
    while True:
        nxt, = struct.unpack_from("<I", mv, off)
        created, user, kernel = struct.unpack_from("<qqq", mv, off + 32)
        length, = struct.unpack_from("<H", mv, off + 56)
        ptr, = struct.unpack_from("<Q", mv, off + 64)
        pid, = struct.unpack_from("<Q", mv, off + 80)
        ws, = struct.unpack_from("<Q", mv, off + 144)
        name = ctypes.wstring_at(ptr, length // 2) if ptr and length else ""
        out[(pid, created)] = (name, user + kernel, ws)
        if not nxt:
            return out
        off += nxt


def top_processes(n=12):
    """Busiest programs by CPU (normalised to the whole machine), then memory."""
    now, cores = time.time(), psutil.cpu_count() or 1
    snap = _process_snapshot()
    prev, span = _snap["prev"], max(now - _snap["t"], 1e-3) * 1e7 * cores
    _snap["prev"], _snap["t"] = snap, now
    merged = {}
    for (pid, created), (name, cpu, ws) in snap.items():
        if not name or name.lower() in QUIET_PROCS:
            continue
        name = name.removesuffix(".exe")
        old = prev.get((pid, created))
        m = merged.setdefault(name, {"name": name, "pid": pid, "cpu": 0.0, "mem": 0.0, "count": 0})
        m["cpu"] += (cpu - old[1]) / span * 100 if old else 0.0
        m["mem"] += ws / 2 ** 20
        m["count"] += 1
    top = sorted(merged.values(), key=lambda x: (-x["cpu"], -x["mem"]))[:n]
    return [{**x, "cpu": round(max(0.0, x["cpu"]), 1), "mem": round(x["mem"])} for x in top]


def volumes():
    out = []
    for p in psutil.disk_partitions():
        if "cdrom" in p.opts or not p.fstype:
            continue
        try:
            u = psutil.disk_usage(p.mountpoint)
        except OSError:
            continue
        out.append({"name": p.device.rstrip("\\"), "used": u.used / GB, "total": u.total / GB})
    return out


def sample_loop():
    psutil.cpu_percent(interval=None)
    psutil.cpu_percent(interval=None, percpu=True)
    procs_top, disks = [], volumes()
    last = psutil.net_io_counters()
    last_t = time.time()
    tick = 0
    gpu_info = gpu()
    try:
        gpu_load = GpuLoad()
    except OSError:
        gpu_load = None  # fall back to nvidia-smi's utilization
    iface = primary_iface()
    while True:
        time.sleep(1)
        now = time.time()
        net = psutil.net_io_counters()
        dt = max(now - last_t, 1e-6)
        down = (net.bytes_recv - last.bytes_recv) / dt
        up = (net.bytes_sent - last.bytes_sent) / dt
        last, last_t = net, now

        if tick % 5 == 0:  # nvidia-smi is a whole process launch: temperature and VRAM can wait
            gpu_info = gpu() or gpu_info  # a slow nvidia-smi keeps the last good reading
        if tick % 15 == 0:
            iface = primary_iface()
        if tick % 3 == 0:
            try:
                procs_top = top_processes()
            except Exception as ex:  # never let the process list take the whole sampler down
                agent_log(f"top processes failed: {ex!r}")
        tick += 1

        if gpu_info and gpu_load:
            r = gpu_load.read()
            if r:
                gpu_info = {**gpu_info, "util": round(r[0]), "engine": r[1]}

        vm = psutil.virtual_memory()
        if tick % 10 == 1:  # volumes change slowly: no need to stat them every second
            disks = volumes()

        with lock:
            state.update({
                **STATIC,
                "cpu": psutil.cpu_percent(interval=None),
                "cores": psutil.cpu_percent(interval=None, percpu=True),
                "top": procs_top,
                "memUsed": vm.used / GB,
                "memTotal": vm.total / GB,
                "disks": disks,
                "down": down,
                "up": up,
                "uptime": int(now - psutil.boot_time()),
                "procs": len(psutil.pids()),
                "iface": iface[0], "ip": iface[1], "linkMbps": iface[2],
                "gpu": gpu_info,
                "ts": now,
            })


# ---------- System events (SYSLOG) ----------
# Watches the whole machine, not just the dashboard: programs starting and closing, the window
# in front, volumes mounted or ejected, network links, download bursts, CPU/RAM/GPU pressure,
# media changes. Only program names are reported, never window titles or file names.
sys_events, ev_lock, ev_seq = [], threading.Lock(), 0
NOISY = ("svchost", "conhost", "runtimebroker", "backgroundtaskhost", "wmiprvse", "dllhost", "searchprotocolhost",
         "searchfilterhost", "audiodg", "smartscreen", "sihost", "taskhostw", "ctfmon", "msedgewebview2", "crashpad",
         "nvidia-smi", "powershell", "pwsh", "cmd", "python", "pythonw", "wudfhost", "fontdrvhost", "securityhealth",
         "mpcmdrun", "msmpeng", "compattelrunner", "werfault", "sppsvc", "tiworker", "trustedinstaller", "usocoreworker",
         "msiexec", "consent", "backgroundtransferhost", "applicationframehost", "systemsettings", "lsass", "csrss",
         "smss", "wininit", "winlogon", "services", "spoolsv", "dashost", "wlanext", "dwm", "textinputhost", "git",
         "bash", "sh", "node", "mintty", "ssh-agent", "gpg-agent", "rg", "cat", "sed", "grep", "curl", "timeout",
         "sleep", "head", "tail", "ls", "find", "wc", "tr", "cut", "date", "env", "sort", "uniq", "xargs", "which", "tasklist", "where")


def emit(text, lvl=""):
    global ev_seq
    with ev_lock:
        ev_seq += 1
        sys_events.append([ev_seq, round(time.time(), 1), lvl, text[:120]])
        del sys_events[:-200]


def _interesting(name):
    n = name.lower().removesuffix(".exe")
    return bool(n) and not n.startswith(NOISY) and n not in QUIET_PROCS


def _foreground_exe():
    try:
        hwnd = _u32.GetForegroundWindow()
        if not hwnd:
            return ""
        pid = wintypes.DWORD()
        _u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return psutil.Process(pid.value).name().removesuffix(".exe")
    except (psutil.Error, OSError):
        return ""


def event_loop():
    known = {}
    for p in psutil.process_iter(["name"]):
        known[p.pid] = p.info["name"] or ""
    recent = {}
    vols = {p.mountpoint for p in psutil.disk_partitions()}
    links = {n: st.isup for n, st in psutil.net_if_stats().items()}
    fg, hot, last_title, last_play, burst = _foreground_exe(), {}, None, None, False
    emit(f"AGENT ONLINE // WATCHING {len(known)} PROCESSES", "c")
    while True:
        time.sleep(1)
        now = time.time()
        try:
            cur = _foreground_exe()
            if cur and cur != fg and _interesting(cur):
                emit(f"FOCUS -> {cur.upper()}")
            fg = cur or fg

            pids = set(psutil.pids())
            budget = 4
            for pid in pids - known.keys():
                try:
                    name = psutil.Process(pid).name()
                except psutil.Error:
                    continue
                known[pid] = name
                if budget and _interesting(name) and now - recent.get(name, 0) > 20:
                    emit(f"SPAWN {name.removesuffix('.exe').upper()} [PID {pid}]", "c"); recent[name] = now; budget -= 1
            names_now = {known[p] for p in pids if p in known}
            for pid in list(known.keys() - pids):
                name = known.pop(pid)
                if budget and _interesting(name) and name not in names_now and now - recent.get("x" + name, 0) > 20:
                    emit(f"EXIT {name.removesuffix('.exe').upper()} [PID {pid}]"); recent["x" + name] = now; budget -= 1

            slow = int(now) % 3 == 0  # volumes and links: every few seconds is plenty
            v = {p.mountpoint for p in psutil.disk_partitions()} if slow else vols
            for m in v - vols:
                emit(f"VOLUME MOUNTED {m.rstrip(chr(92))}", "c")
            for m in vols - v:
                emit(f"VOLUME EJECTED {m.rstrip(chr(92))}", "r")
            vols = v

            for n, st in (psutil.net_if_stats().items() if slow else ()):
                if n in links and st.isup != links[n] and not n.lower().startswith(("loopback", "vethernet")):
                    emit(f"LINK {'UP' if st.isup else 'DOWN'} // {n.upper()}" + (f" {st.speed} MBPS" if st.isup and st.speed else ""), "" if st.isup else "r")
                links[n] = st.isup

            with lock:
                snap = dict(state)
            def once(key, cond, text, lvl="r", every=90):
                if cond and now - hot.get(key, 0) > every:
                    emit(text, lvl); hot[key] = now
            once("cpu", snap.get("cpu", 0) > 90, f"CPU SATURATION // {round(snap.get('cpu', 0))}%")
            mt = snap.get("memTotal") or 1
            once("mem", snap.get("memUsed", 0) / mt > .9, f"MEMORY PRESSURE // {round(snap.get('memUsed', 0) / mt * 100)}%")
            g = snap.get("gpu") or {}
            once("gpu", g.get("temp", 0) >= 80, f"GPU THERMAL // {g.get('temp')}°C")
            down = snap.get("down", 0)
            if down > 5 * 2 ** 20 and not burst:
                emit(f"NET BURST // {down / 2 ** 20:.1f} MB/S DOWN", "c"); burst = True
            elif down < 2 ** 20:
                burst = False
            m = snap.get("media") or {}
            title = m.get("title") or ""
            if title and title != last_title and last_title is not None:
                emit(f"MEDIA -> {title.upper()}" + (f" // {m.get('artist', '').upper()}" if m.get("artist") else ""))
            elif title and title == last_title and m.get("playing") != last_play and last_play is not None:
                emit("MEDIA RESUMED" if m.get("playing") else "MEDIA PAUSED")
            last_title, last_play = title, m.get("playing")
        except Exception as e:
            agent_log(f"event watch error: {e!r}")


# ---------- Media (Windows global media session) ----------
media_loop = asyncio.new_event_loop()


_mgr = None
PLAYING = 4  # GlobalSystemMediaTransportControlsSessionPlaybackStatus.PLAYING


async def _sessions():
    """Current session first, then the rest. The manager is cached."""
    global _mgr
    if _mgr is None:
        from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M
        _mgr = await M.request_async()
    cur = _mgr.get_current_session()
    rest = [s for s in _mgr.get_sessions()
            if not cur or s.source_app_user_model_id != cur.source_app_user_model_id]
    return ([cur] if cur else []) + rest


def _app_name(aumid):
    name = (aumid or "").split("!")[-1].replace(".exe", "")
    if re.fullmatch(r"[0-9A-F]{16}", name):  # Firefox registers under a hash AUMID
        return "Firefox"
    return {"msedge": "Edge", "chrome": "Chrome"}.get(name.lower(), name)


async def _session_info(s):
    props = await s.try_get_media_properties_async()
    tl = s.get_timeline_properties()
    playing = int(s.get_playback_info().playback_status) == PLAYING
    pos = tl.position.total_seconds() if tl.position else 0
    dur = tl.end_time.total_seconds() if tl.end_time else 0
    upd = tl.last_updated_time
    if playing and upd and upd.year > 1601:
        pos += (datetime.now(timezone.utc) - upd).total_seconds()
    return {
        "title": props.title or "", "artist": props.artist or "", "album": props.album_title or "",
        "app": _app_name(s.source_app_user_model_id), "playing": playing,
        "pos": max(0, min(pos, dur)) if dur else 0, "dur": dur, "source": "smtc",
    }


# --- Spotify fallback: when Spotify doesn't publish to Windows media controls,
# its main window title is "Artist - Song" while playing and "Spotify …" when paused.
user32 = ctypes.WinDLL("user32")
_EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_spotify = {"pids": set(), "pids_at": 0.0, "last": None}


def _window_titles(pids):
    titles = []

    def cb(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            n = user32.GetWindowTextLengthW(hwnd)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                titles.append(buf.value)
        return True

    user32.EnumWindows(_EnumProc(cb), 0)
    return titles


def _spotify_info():
    now = time.time()
    if now - _spotify["pids_at"] > 5:
        _spotify["pids"] = {p.pid for p in psutil.process_iter(["name"])
                            if (p.info["name"] or "").lower() == "spotify.exe"}
        _spotify["pids_at"] = now
    if not _spotify["pids"]:
        _spotify["last"] = None
        return None
    titles = _window_titles(_spotify["pids"])
    track = next((t for t in titles if " - " in t), None)
    if track:
        artist, title = track.split(" - ", 1)
        _spotify["last"] = (title, artist)
        playing = True
    elif any(t.startswith("Spotify") for t in titles) and _spotify["last"]:
        title, artist = _spotify["last"]
        playing = False
    else:
        return None
    return {"title": title, "artist": artist, "album": "", "app": "Spotify", "playing": playing,
            "pos": 0, "dur": 0, "source": "window"}


async def _media_info():
    infos = []
    for s in await _sessions():
        try:
            infos.append(await _session_info(s))
        except Exception:
            pass
    infos = [i for i in infos if i["title"]]
    if not any(i["app"] == "Spotify" for i in infos):
        sp = _spotify_info()
        if sp:
            infos.append(sp)
    # Prefer whatever is actually playing; otherwise the first (current) one.
    return next((i for i in infos if i["playing"]), infos[0] if infos else None)


VK_MEDIA = {"toggle": 0xB3, "next": 0xB0, "prev": 0xB1}


def _media_key(action):
    vk = VK_MEDIA.get(action)
    if vk is None:
        return False
    user32.keybd_event(vk, 0, 1, 0)      # KEYEVENTF_EXTENDEDKEY
    user32.keybd_event(vk, 0, 1 | 2, 0)  # + KEYEVENTF_KEYUP
    return True


async def _media_action(action):
    with lock:
        shown = state.get("media")
    if shown and shown.get("source") == "window":
        return _media_key(action)  # Spotify without media controls → global media keys
    for s in await _sessions():
        if shown and _app_name(s.source_app_user_model_id) != shown.get("app"):
            continue
        fn = {"toggle": s.try_toggle_play_pause_async, "next": s.try_skip_next_async,
              "prev": s.try_skip_previous_async}.get(action)
        return bool(fn and await fn())
    return _media_key(action)


def media_poll():
    asyncio.set_event_loop(media_loop)

    async def loop():
        while True:
            try:
                info = await _media_info()
            except Exception:
                info = None
            with lock:
                state["media"] = info
            await asyncio.sleep(1)

    media_loop.run_until_complete(loop())


def media_action(action):
    fut = asyncio.run_coroutine_threadsafe(_media_action(action), media_loop)
    try:
        return fut.result(timeout=3)
    except Exception:
        return False


# ---------- Keyboard capture for the wallpaper ----------
# Wallpaper Engine forwards the mouse to web wallpapers but never the keyboard.
# When a text field in the wallpaper is focused, the page asks the agent to read
# keystrokes with a low-level hook and stream them back, so you type straight into
# the card. Capture only starts while the desktop (the wallpaper) is the foreground
# window, and ends on focus change, Esc, Win, Alt+Tab, page request or 2 min idle.
# Keys are swallowed while capturing and never stored or logged.
class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p)]


_LRESULT = ctypes.c_ssize_t
_HOOKPROC = ctypes.WINFUNCTYPE(_LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
_u32 = ctypes.WinDLL("user32", use_last_error=True)
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_u32.SetWindowsHookExW.argtypes = [ctypes.c_int, _HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
_u32.SetWindowsHookExW.restype = ctypes.c_void_p
_u32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
_u32.CallNextHookEx.restype = _LRESULT
_u32.GetForegroundWindow.restype = ctypes.c_void_p
_u32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
_u32.GetClassNameW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR, ctypes.c_int]
_u32.GetKeyboardLayout.restype = ctypes.c_void_p
_u32.ToUnicodeEx.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_ubyte), wintypes.LPWSTR,
                             ctypes.c_int, wintypes.UINT, ctypes.c_void_p]
_u32.GetClipboardData.restype = ctypes.c_void_p
_k32.GetModuleHandleW.restype = wintypes.HMODULE
_u32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
_u32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), ctypes.c_void_p, wintypes.UINT, wintypes.UINT, wintypes.UINT]
_u32.MsgWaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, wintypes.DWORD]
_k32.GlobalLock.argtypes = [ctypes.c_void_p]
_k32.GlobalLock.restype = ctypes.c_void_p
_k32.GlobalUnlock.argtypes = [ctypes.c_void_p]

NAMED_KEYS = {0x0D: "Enter", 0x1B: "Escape", 0x08: "Backspace", 0x2E: "Delete", 0x25: "ArrowLeft",
              0x27: "ArrowRight", 0x24: "Home", 0x23: "End", 0x09: "Tab", 0x26: "ArrowUp", 0x28: "ArrowDown"}
MODIFIERS = {0x10, 0xA0, 0xA1, 0x11, 0xA2, 0xA3, 0x12, 0xA4, 0xA5, 0x14}
DESKTOP_CLASSES = {"Progman", "WorkerW"}
WALLPAPER_EXES = {"wallpaper64.exe", "wallpaper32.exe"}


def _clipboard_text():
    if not _u32.OpenClipboard(None):
        return ""
    try:
        h = _u32.GetClipboardData(13)  # CF_UNICODETEXT
        p = _k32.GlobalLock(h) if h else None
        if not p:
            return ""
        try:
            return ctypes.wstring_at(p)[:500]
        finally:
            _k32.GlobalUnlock(h)
    finally:
        _u32.CloseClipboard()


KEYS_LOG = os.path.join(os.environ.get("TEMP", "."), "home_keys.log")


def _keys_log(msg):
    """Diagnostics only: when capture starts/stops and how many keys — never which ones."""
    try:
        with open(KEYS_LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


class KeyCapture:
    IDLE = 120  # seconds without a keystroke before capture ends by itself

    def __init__(self):
        self.cond = threading.Condition()
        self.events, self.seq = [], 0
        self.active, self.fg, self.deadline, self.layout = False, None, 0.0, None
        self.shift = self.ctrl = self.lalt = self.altgr = False
        self.caps = 0
        self._proc = _HOOKPROC(self._hook)  # keep a reference: Windows calls into it
        self._thread = None

    @staticmethod
    def _describe(hwnd):
        buf = ctypes.create_unicode_buffer(64)
        _u32.GetClassNameW(hwnd, buf, 64)
        pid = wintypes.DWORD()
        _u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        try:
            name = psutil.Process(pid.value).name()
        except psutil.Error:
            name = "?"
        return buf.value, name

    def _desktop_in_front(self, hwnd):
        if not hwnd:
            return False
        cls, exe = self._describe(hwnd)
        return cls in DESKTOP_CLASSES or exe.lower() in WALLPAPER_EXES

    def start(self):
        fg = _u32.GetForegroundWindow()
        ok = self._desktop_in_front(fg)
        cls, exe = self._describe(fg) if fg else ("-", "-")
        _keys_log(f"start {'OK' if ok else 'refused'} · foreground {cls} / {exe}")
        if not ok:
            return False, self.seq  # not clicked from the wallpaper: let the page type natively
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
        with self.cond:
            self.active, self.fg = True, fg
            self.deadline = time.time() + self.IDLE
            self.layout = _u32.GetKeyboardLayout(_u32.GetWindowThreadProcessId(fg, None))
            self.caps = _u32.GetKeyState(0x14) & 1
            self.shift = self.ctrl = self.lalt = self.altgr = False
            self._start_seq = self.seq
            self.cond.notify_all()
            return True, self.seq

    def stop(self):
        with self.cond:
            if self.active:
                _keys_log(f"stop · {self.seq - getattr(self, '_start_seq', self.seq)} key events")
            self.active = False
            self.cond.notify_all()

    def poll(self, since, timeout=1.0):
        with self.cond:
            self.cond.wait_for(lambda: self.seq > since or not self.active, timeout)
            return [e for e in self.events if e[0] > since], self.active

    def _emit(self, kind, value):
        with self.cond:
            self.seq += 1
            self.events = self.events[-200:] + [(self.seq, kind, value)]
            self.cond.notify_all()

    def _loop(self):
        # The hook exists only while a capture is running: every keystroke on the machine
        # passes through a low-level hook, so it must not sit there when nobody is typing.
        hook, msg = None, wintypes.MSG()
        while True:
            if self.active and (time.time() > self.deadline or _u32.GetForegroundWindow() != self.fg):
                self.stop()
            if self.active and not hook:
                hook = _u32.SetWindowsHookExW(13, self._proc, _k32.GetModuleHandleW(None), 0)  # WH_KEYBOARD_LL
                if not hook:
                    _keys_log(f"keyboard hook FAILED (error {ctypes.get_last_error()})")
                    self.stop()
            elif not self.active and hook:
                _u32.UnhookWindowsHookEx(hook)
                hook = None
            _u32.MsgWaitForMultipleObjects(0, None, False, 40, 0x04FF)  # QS_ALLINPUT
            while _u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # the hook runs in here
                pass

    def _hook(self, n, wparam, lparam):
        if n < 0 or not self.active:
            return _u32.CallNextHookEx(None, n, wparam, lparam)
        kb = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
        if kb.flags & 0x10:  # injected by software: leave alone
            return _u32.CallNextHookEx(None, n, wparam, lparam)
        vk, down = kb.vkCode, wparam in (0x100, 0x104)

        # Modifiers are tracked and passed through untouched.
        if vk in MODIFIERS:
            if vk in (0x10, 0xA0, 0xA1):
                self.shift = down
            elif vk in (0x11, 0xA2, 0xA3):
                self.ctrl = down
            elif vk in (0x12, 0xA4):
                self.lalt = down
            elif vk == 0xA5:
                self.altgr = down
            elif vk == 0x14 and down:
                self.caps ^= 1
            return _u32.CallNextHookEx(None, n, wparam, lparam)

        # Anything that means "I'm leaving" ends the capture and goes through.
        if (vk in (0x5B, 0x5C) or (self.lalt and not self.altgr) or time.time() > self.deadline
                or _u32.GetForegroundWindow() != self.fg):
            self.stop()
            return _u32.CallNextHookEx(None, n, wparam, lparam)
        if not down:
            return 1
        self.deadline = time.time() + self.IDLE

        if vk in NAMED_KEYS:
            self._emit("key", NAMED_KEYS[vk])
            if vk == 0x1B:
                self.stop()
        elif self.ctrl and not self.altgr:
            if vk == 0x56:  # Ctrl+V
                text = _clipboard_text()
                if text:
                    self._emit("text", text)
            elif vk == 0x41:  # Ctrl+A
                self._emit("key", "SelectAll")
        else:
            state = (ctypes.c_ubyte * 256)()
            if self.shift:
                state[0x10] = 0x80
            if self.caps:
                state[0x14] = 0x01
            if self.altgr:
                state[0x11] = state[0x12] = state[0xA2] = state[0xA5] = 0x80
            buf = ctypes.create_unicode_buffer(8)
            got = _u32.ToUnicodeEx(vk, kb.scanCode, state, buf, 8, 0, self.layout)  # keeps dead-key state (´ + a = á)
            if got > 0:
                text = "".join(ch for ch in buf.value[:got] if ch.isprintable())
                if text:
                    self._emit("text", text)
        return 1  # swallowed: the desktop doesn't get it


keys = KeyCapture()


# ---------- Mouse wheel for the wallpaper ----------
# Wallpaper Engine forwards clicks and movement to web wallpapers but not the wheel.
# Once the wallpaper page asks for it, the agent listens to the mouse through Raw Input
# while the desktop is the foreground window, and reports wheel turns made with the
# cursor over the desktop. Raw Input is only a copy delivered afterwards: unlike a hook,
# it can never hold the cursor back, and nothing is consumed.
class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [("dwType", wintypes.DWORD), ("dwSize", wintypes.DWORD), ("hDevice", ctypes.c_void_p), ("wParam", wintypes.WPARAM)]


class RAWMOUSE(ctypes.Structure):
    _fields_ = [("usFlags", ctypes.c_ushort), ("_pad", ctypes.c_ushort), ("usButtonFlags", ctypes.c_ushort),
                ("usButtonData", ctypes.c_ushort), ("ulRawButtons", ctypes.c_ulong), ("lLastX", ctypes.c_long),
                ("lLastY", ctypes.c_long), ("ulExtraInformation", ctypes.c_ulong)]


class RAWINPUT(ctypes.Structure):
    _fields_ = [("header", RAWINPUTHEADER), ("mouse", RAWMOUSE)]


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [("usUsagePage", ctypes.c_ushort), ("usUsage", ctypes.c_ushort), ("dwFlags", wintypes.DWORD), ("hwndTarget", ctypes.c_void_p)]


_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, ctypes.c_void_p, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", _WNDPROC), ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE), ("hIcon", ctypes.c_void_p), ("hCursor", ctypes.c_void_p),
                ("hbrBackground", ctypes.c_void_p), ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


_u32.WindowFromPoint.argtypes = [wintypes.POINT]
_u32.WindowFromPoint.restype = ctypes.c_void_p
_u32.DefWindowProcW.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_u32.DefWindowProcW.restype = _LRESULT
_u32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
_u32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, wintypes.HINSTANCE, ctypes.c_void_p]
_u32.CreateWindowExW.restype = ctypes.c_void_p
_u32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT]
_u32.GetRawInputData.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, ctypes.POINTER(wintypes.UINT), wintypes.UINT]
_u32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
DESKTOP_SURFACES = DESKTOP_CLASSES | {"SHELLDLL_DefView", "SysListView32"}


class WheelWatch:
    def __init__(self):
        self.cond = threading.Condition()
        self.events, self.seq = [], 0
        self._proc = _WNDPROC(self._wndproc)  # keep a reference: Windows calls into it
        self._thread = None
        self._buf, self._size = RAWINPUT(), wintypes.UINT()
        self._pt, self._cls = wintypes.POINT(), ctypes.create_unicode_buffer(64)
        self._last = (None, False)

    def ensure(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="wheel")
            self._thread.start()

    def _desktop_in_front(self):
        fg = _u32.GetForegroundWindow()
        if fg != self._last[0]:
            self._last = (fg, bool(fg) and keys._desktop_in_front(fg))
        return self._last[1]

    def _register(self, hwnd, on):
        dev = RAWINPUTDEVICE(1, 2, 0x100 if on else 0x1, hwnd if on else None)  # mouse; INPUTSINK / REMOVE
        return _u32.RegisterRawInputDevices(ctypes.byref(dev), 1, ctypes.sizeof(dev))

    def _loop(self):
        hinst = _k32.GetModuleHandleW(None)
        wc = WNDCLASSW(lpfnWndProc=self._proc, hInstance=hinst, lpszClassName="HomeAgentWheel")
        _u32.RegisterClassW(ctypes.byref(wc))
        hwnd = _u32.CreateWindowExW(0, "HomeAgentWheel", None, 0, 0, 0, 0, 0, ctypes.c_void_p(-3), None, hinst, None)  # HWND_MESSAGE
        if not hwnd:
            agent_log(f"wheel window failed (error {ctypes.get_last_error()})")
            return
        listening, msg = False, wintypes.MSG()
        while True:
            want = self._desktop_in_front()
            if want != listening:
                if self._register(hwnd, want):
                    listening = want
            _u32.MsgWaitForMultipleObjects(0, None, False, 250, 0x04FF)  # QS_ALLINPUT
            while _u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                _u32.DispatchMessageW(ctypes.byref(msg))

    def _wndproc(self, hwnd, m, wparam, lparam):
        if m == 0x00FF:  # WM_INPUT
            try:
                self._size.value = ctypes.sizeof(RAWINPUT)
                got = _u32.GetRawInputData(lparam, 0x10000003, ctypes.byref(self._buf), ctypes.byref(self._size), ctypes.sizeof(RAWINPUTHEADER))
                r = self._buf
                if got != 0xFFFFFFFF and r.header.dwType == 0 and r.mouse.usButtonFlags & 0x0400:  # RIM_TYPEMOUSE, RI_MOUSE_WHEEL
                    _u32.GetCursorPos(ctypes.byref(self._pt))
                    _u32.GetClassNameW(_u32.WindowFromPoint(self._pt), self._cls, 64)
                    if self._cls.value in DESKTOP_SURFACES:
                        delta = ctypes.c_short(r.mouse.usButtonData).value
                        with self.cond:
                            self.seq += 1
                            self.events = self.events[-100:] + [(self.seq, delta)]
                            self.cond.notify_all()
            except Exception:
                pass
        return _u32.DefWindowProcW(hwnd, m, wparam, lparam)

    def poll(self, since, timeout=8.0):
        self.ensure()
        with self.cond:
            if since < 0:
                return [], self.seq
            self.cond.wait_for(lambda: self.seq > since, timeout)
            return [e for e in self.events if e[0] > since], self.seq


wheel = WheelWatch()


# ---------- HTTP ----------
class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=WEB_DIR, **kw)

    def translate_path(self, path):
        head = urlparse(path).path.split("/")[1:2]
        extra = EXTRA_DIRS.get(head[0]) if head else None
        if extra and os.path.isdir(extra):
            rest = path[len(head[0]) + 1:] or "/"
            base, self.directory = self.directory, extra
            try:
                return super().translate_path(rest)
            finally:
                self.directory = base
        return super().translate_path(path)

    def log_message(self, *a):
        pass

    def _host_ok(self):
        return self.headers.get("Host", "") in ALLOWED_HOSTS

    def _same_origin(self):
        origin = self.headers.get("Origin")
        return origin is None or origin in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}")

    def _cors(self):
        origin = self.headers.get("Origin", "")
        if origin.startswith(EXT_SCHEMES) or origin in web_origins():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Headers", "X-Home, Content-Type")
            # Chrome asks before a public site may reach 127.0.0.1 (Private Network Access).
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Vary", "Origin")

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT")
        self.end_headers()

    def do_GET(self):
        if not self._host_ok():
            return self.send_error(403)
        if self.path.startswith("/api/stats"):
            with lock:
                return self._json(200, dict(state))
        if self.path.startswith("/api/data"):
            with data_lock:
                d = load_data()
                if d and purge_done(d):
                    save_data(d)
                return self._json(200, d)
        if self.path.startswith("/api/config"):
            return self._json(200, load_config())
        if self.path.startswith("/api/keys"):
            # Keystrokes only ever go to the agent's own page.
            if self.headers.get("X-Home") != "1" or not self._same_origin():
                return self.send_error(403)
            try:
                since = int(parse_qs(urlparse(self.path).query).get("since", ["0"])[0])
            except ValueError:
                since = 0
            events, active = keys.poll(since)
            return self._json(200, {"events": events, "active": active})
        if self.path.startswith("/api/wheel"):
            # Wheel turns over the desktop, only for the agent's own page.
            if self.headers.get("X-Home") != "1" or not self._same_origin():
                return self.send_error(403)
            try:
                since = int(parse_qs(urlparse(self.path).query).get("since", ["-1"])[0])
            except ValueError:
                since = -1
            events, seq = wheel.poll(since)
            return self._json(200, {"events": events, "seq": seq})
        if self.path.startswith("/api/history"):
            # Your browsing history: only for the agent's own page and config.json "origins"
            # (not for any browser extension), and X-Home forces a CORS preflight.
            origin = self.headers.get("Origin")
            if self.headers.get("X-Home") != "1" or not (self._same_origin() or origin in web_origins()):
                return self.send_error(403)
            return self._json(200, browser_history())
        if self.path.startswith("/api/events"):
            try:
                since = int(parse_qs(urlparse(self.path).query).get("since", ["0"])[0])
            except ValueError:
                since = 0
            with ev_lock:
                evs = [e for e in sys_events if e[0] > since] if since else sys_events[-8:]
                return self._json(200, {"seq": ev_seq, "events": evs})
        if self.path.startswith("/api/suggest"):
            q = parse_qs(urlparse(self.path).query).get("q", [""])[0].strip()[:200]
            return self._json(200, google_suggest(q) if q else [])
        return super().do_GET()

    def do_PUT(self):
        if not self._host_ok() or self.headers.get("X-Home") != "1":
            return self.send_error(403)
        if not self.path.startswith("/api/data"):
            return self.send_error(404)
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_BODY:
            return self.send_error(413)
        try:
            d = clean_data(json.loads(self.rfile.read(n)))
        except (ValueError, TypeError, AttributeError):
            return self.send_error(400)
        with data_lock:
            old = load_data()
            keep_notified(d, old)
            d["todos"] = [t for t in d["todos"] if t["id"] not in purged_ids]
            stamp_done(d, old)
            purge_done(d)
            save_data(d)
        return self._json(200, {"ok": True})

    def do_POST(self):
        # Custom header forces a CORS preflight, so random websites can't drive this.
        if not self._host_ok() or self.headers.get("X-Home") != "1":
            return self.send_error(403)
        if self.path.startswith("/api/media/"):
            ok = media_action(self.path.rsplit("/", 1)[-1])
            return self._json(200, {"ok": ok})
        if self.path.startswith("/api/keys/"):
            if not self._same_origin():
                return self.send_error(403)
            if self.path.startswith("/api/keys/start"):
                ok, seq = keys.start()
                return self._json(200, {"ok": ok, "seq": seq})
            keys.stop()
            return self._json(200, {"ok": True})
        self.send_error(404)

    def end_headers(self):
        if not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()


AGENT_LOG = os.path.join(os.environ.get("TEMP", "."), "home_agent.log")


def agent_log(msg):
    """pythonw has no console, so startup and crashes go to %TEMP%\\home_agent.log."""
    try:
        with open(AGENT_LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


def _log_thread_crash(args):
    import traceback
    agent_log(f"thread {args.thread.name} crashed:\n" + "".join(
        traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)))


def watchdog():
    """Started hidden (pythonw, e.g. from the Startup shortcut): run the real agent
    as a child and restart it whenever it exits — including native crashes that
    leave no Python traceback."""
    me = os.path.abspath(__file__)
    while True:
        child = subprocess.Popen([sys.executable, me, "--child"], cwd=os.path.dirname(me), creationflags=NO_WINDOW)
        agent_log(f"watchdog {os.getpid()} → agent pid {child.pid}")
        code = child.wait()
        agent_log(f"agent exited with code {code}; restarting in 5 s")
        time.sleep(5)


def run_agent():
    import traceback
    threading.excepthook = _log_thread_crash
    agent_log(f"start · pid {os.getpid()} · {sys.executable}")
    try:
        threading.Thread(target=sample_loop, daemon=True, name="stats").start()
        threading.Thread(target=media_poll, daemon=True, name="media").start()
        threading.Thread(target=reminder_loop, daemon=True, name="reminders").start()
        threading.Thread(target=event_loop, daemon=True, name="events").start()
        while True:
            try:
                server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
                break
            except OSError as e:  # port busy, or reserved by Windows/Hyper-V at boot
                agent_log(f"cannot bind 127.0.0.1:{PORT} ({e}); retrying in 5 s")
                time.sleep(5)
        agent_log(f"listening on 127.0.0.1:{PORT}")
        server.serve_forever()
    except BaseException:
        agent_log("agent stopped:\n" + traceback.format_exc())
        raise


if __name__ == "__main__":
    hidden = os.path.basename(sys.executable).lower() == "pythonw.exe"
    if hidden and "--child" not in sys.argv:
        watchdog()
    else:
        run_agent()

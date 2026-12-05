import asyncio
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import sys
import threading
import time
import webbrowser
from collections import deque
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import core
from .index import Archive

UI_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui.html")
FRIENDLY = {
    "PhoneNumberInvalidError": "That phone number is not valid. Use the international format, for example +639171234567.",
    "PhoneCodeInvalidError": "That code is not correct.",
    "PhoneCodeExpiredError": "That code has expired. Go back and request a new one.",
    "PasswordHashInvalidError": "That password is not correct.",
    "ApiIdInvalidError": "The API ID and hash are not valid.",
    "PhoneNumberBannedError": "Telegram says this phone number is banned.",
}


def fmt_eta(sec):
    sec = int(max(sec, 0))
    h, rest = divmod(sec, 3600)
    m, s = divmod(rest, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


class Console:

    CODES = {"ok": "32", "err": "31;1", "warn": "33", "info": "36", "dim": "2"}

    def __init__(self):
        self.tty = sys.stdout.isatty()
        self.color = self.tty and not os.environ.get("NO_COLOR")
        self.live = False
        self.last = 0.0

    def paint(self, kind, text):
        return f"\x1b[{self.CODES[kind]}m{text}\x1b[0m" if self.color else text

    def clear(self):
        if self.live:
            sys.stdout.write("\r\x1b[2K")
            self.live = False

    def line(self, kind, text, stamp=True):
        self.clear()
        head = self.paint("dim", time.strftime("%H:%M:%S")) + " " if stamp else ""
        print(head + self.paint(kind, text), flush=True)

    def log(self, text):
        low = text.lower()
        kind = "err" if ("fail" in low or "could not" in low) else "dim"
        self.line(kind, text.rstrip(), stamp=False)

    def render(self, job, paused):
        if not (self.tty and job and job.status == "running"):
            return
        now = time.monotonic()
        if now - self.last < 0.5:
            return
        self.last = now
        pct = job.n / job.total if job.total else 0.0
        bar = "#" * int(pct * 24) + "-" * (24 - int(pct * 24))
        eta = fmt_eta(job.eta) if job.eta is not None else "..."
        text = (f"[{bar}] {pct * 100:5.1f}%  {job.n:,}/{job.total:,} msgs  {job.files} files  "
                f"{core.fmt_size(job.speed)}/s  ETA {eta}  {job.title}")
        if paused:
            text = "PAUSED  " + text
        width = max(40, shutil.get_terminal_size((100, 20)).columns - 1)
        sys.stdout.write("\r\x1b[2K" + self.paint("warn" if paused else "info", text[:width]))
        sys.stdout.flush()
        self.live = True


class ApiError(Exception):

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def friendly(e):
    n = type(e).__name__
    if n == "FloodWaitError":
        return f"Telegram asks you to wait {getattr(e, 'seconds', 'a while')} seconds before trying again."
    return FRIENDLY.get(n, f"{n}: {e}")


def norm_settings(d):
    d = d or {}
    kinds = d.get("kinds", "all")
    if kinds == "all" or kinds is None:
        kinds = sorted(core.ALL_KINDS)
    if not isinstance(kinds, list) or set(kinds) - core.ALL_KINDS:
        raise ApiError("Unknown media kind.")
    try:
        max_mb = float(d.get("max_mb") or 0)
        workers = int(d.get("workers") or 4)
        limit = int(d["limit"]) if d.get("limit") else None
        refresh = int(d.get("refresh_days") or 0)
    except (TypeError, ValueError):
        raise ApiError("Settings must be numbers.")
    if max_mb < 0 or (limit is not None and limit < 1) or not 0 <= refresh <= 36500:
        raise ApiError("A setting is out of range.")
    return {"kinds": sorted(set(kinds)), "max_mb": max_mb, "workers": max(1, min(workers, 8)),
            "limit": limit, "retry": bool(d.get("retry")), "refresh_days": refresh}


class Job:

    def __init__(self, manager, jid, chat_id, title, settings):
        self.manager = manager
        self.id = jid
        self.chat_id = chat_id
        self.title = title
        self.settings = settings
        self.status = "queued"
        self.phase = ""
        self.n = self.total = self.files = 0
        self.speed = 0.0
        self.eta = None
        self.active = []
        self.waiting = 0
        self.logs = deque(maxlen=200)
        self.error = None
        self.started = self.finished = None
        self.task = None

    def log(self, text):
        for line in str(text).splitlines():
            if line.strip():
                self.logs.append(line.rstrip())
                self.manager.console.log(line)
        self.manager.changed()

    def view(self):
        return {"id": self.id, "chat_id": self.chat_id, "title": self.title, "status": self.status,
                "phase": self.phase, "n": self.n, "total": self.total, "files": self.files,
                "speed": self.speed, "eta": self.eta, "active": self.active, "waiting": self.waiting, "error": self.error,
                "started": self.started, "finished": self.finished, "settings": self.settings,
                "log": list(self.logs)[-40:]}


class WebProgress(core.Progress):

    def __init__(self, job, total, slots):
        super().__init__(total, slots)
        self.job = job
        self.hist = deque(maxlen=40)

    def render(self, force=False):
        now = time.time()
        if not force and now - self.last < 0.3:
            return
        self.last = now
        j = self.job
        j.n = min(self.n, self.total)
        j.total = self.total
        j.files = self.files
        j.speed = self._speed(now)
        self.hist.append((now, self.n))
        t0, n0 = self.hist[0]
        rate = (self.n - n0) / (now - t0) if now - t0 >= 2 else 0
        j.eta = (self.total - self.n) / rate if rate > 0 and self.total > self.n else None
        j.active = [{"name": k, "cur": v[0], "tot": v[1]} for k, v in list(self.active.items())[:self.slots]]
        j.waiting = max(self.live_count() - len(self.active), 0)
        j.manager.changed(force)

    def log(self, text):
        self.job.log(text)

    def finish(self):
        self.n = self.total
        self.active.clear()
        self.job.eta = None
        self.render(force=True)


class WebUI:

    def __init__(self, job):
        self.job = job

    def say(self, text):
        self.job.log(text)

    def status(self, text):
        self.job.phase = text.strip()
        self.job.manager.changed()

    def progress(self, total, slots=1):
        self.job.phase = ""
        return WebProgress(self.job, total, slots)


class Manager:

    def __init__(self, out, session, loop):
        self.out = os.path.abspath(out)
        self.session = session
        self.loop = loop
        self.archive = Archive(self.out)
        self.settings_path = os.path.join(self.out, "webui.json")
        self.settings = core.load_json(self.settings_path, {})
        self.creds = core.load_credentials()
        self.client = None
        self.state = "needs_credentials" if not self.creds else "connecting"
        self.login_step = "phone"
        self.phone = self.phone_hash = None
        self.user = None
        self.error = None
        self.dialogs = {}
        self.dialogs_at = 0
        self.jobs = []
        self.next_id = 1
        self.ctl = core.Control()
        self.current = None
        self.subs = set()
        self.last_pub = 0.0
        self.dirty = False
        self.wake = asyncio.Event()
        self.tasks = []
        self.console = Console()

    def run(self, coro, timeout=300):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def publish(self, obj):
        data = json.dumps(obj, ensure_ascii=False)
        for q in list(self.subs):
            try:
                q.put_nowait(data)
            except queue.Full:
                pass

    def changed(self, force=False):
        self.console.render(self.current, self.ctl.paused)
        now = time.monotonic()
        if not force and now - self.last_pub < 0.25:
            self.dirty = True
            return
        self.last_pub = now
        self.dirty = False
        self.publish({"type": "jobs", **self.jobs_view()})

    def jobs_view(self):
        return {"jobs": [j.view() for j in self.jobs[-60:]], "paused": self.ctl.paused}

    def status_view(self):
        return {"state": self.state, "login_step": self.login_step, "user": self.user, "error": self.error,
                "out": self.out, "has_fts": self.archive.fts}

    def save_settings(self):
        core.save_json(self.settings_path, self.settings)

    async def start(self):
        if self.creds:
            await self.start_client()
        self.tasks = [asyncio.ensure_future(self.runner()), asyncio.ensure_future(self.scheduler())]

    async def stop(self):
        if self.current and self.current.task:
            self.current.task.cancel()
            await asyncio.wait({self.current.task}, timeout=10)
        for t in self.tasks:
            t.cancel()
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass

    async def start_client(self):
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass
        self.client = core.TelegramClient(self.session, *self.creds)
        try:
            await self.client.connect()
            if await self.client.is_user_authorized():
                await self.finish_login()
            else:
                self.state, self.login_step = "needs_login", "phone"
        except Exception as e:
            self.state, self.error = "error", friendly(e)
            self.console.line("err", f"Telegram connection failed: {self.error}")
        self.publish({"type": "status", **self.status_view()})

    async def finish_login(self):
        me = await self.client.get_me()
        name = " ".join(p for p in (getattr(me, "first_name", None), getattr(me, "last_name", None)) if p)
        self.user = {"name": name or getattr(me, "username", None) or "Telegram user",
                     "username": getattr(me, "username", None), "id": getattr(me, "id", None)}
        self.state, self.error = "ready", None
        self.dialogs, self.dialogs_at = {}, 0
        self.console.line("ok", f"Logged in to Telegram as {self.user['name']}")

    async def set_credentials(self, api_id, api_hash):
        api_id, api_hash = str(api_id).strip(), str(api_hash).strip()
        if not (api_id.isdigit() and api_hash):
            raise ApiError("The API ID must be a number and the hash must not be empty.")
        core.save_credentials(api_id, api_hash)
        self.creds = (int(api_id), api_hash)
        self.error = None
        await self.start_client()

    def need_client(self):
        if not self.client or self.state != "ready":
            raise ApiError("Log in to Telegram first.", 409)

    async def login_phone(self, phone):
        if not self.client:
            raise ApiError("Enter your API ID and hash first.", 409)
        phone = (phone or "").strip()
        if not phone:
            raise ApiError("Enter your phone number.")
        try:
            r = await self.client.send_code_request(phone)
        except Exception as e:
            raise ApiError(friendly(e))
        self.phone, self.phone_hash, self.login_step = phone, getattr(r, "phone_code_hash", None), "code"
        self.publish({"type": "status", **self.status_view()})

    async def login_code(self, code):
        if not self.phone:
            raise ApiError("Enter your phone number first.", 409)
        try:
            await self.client.sign_in(self.phone, (code or "").strip(), phone_code_hash=self.phone_hash)
        except Exception as e:
            if type(e).__name__ == "SessionPasswordNeededError":
                self.login_step = "password"
                self.publish({"type": "status", **self.status_view()})
                return
            raise ApiError(friendly(e))
        await self.finish_login()
        self.publish({"type": "status", **self.status_view()})

    async def login_password(self, password):
        try:
            await self.client.sign_in(password=password or "")
        except Exception as e:
            raise ApiError(friendly(e))
        await self.finish_login()
        self.publish({"type": "status", **self.status_view()})

    async def reset_login(self):
        if self.state == "needs_login":
            self.login_step, self.phone, self.phone_hash = "phone", None, None
            self.publish({"type": "status", **self.status_view()})

    async def logout(self):
        if self.client:
            try:
                await self.client.log_out()
            except Exception:
                pass
        self.user, self.state, self.login_step, self.dialogs = None, "needs_login", "phone", {}
        await self.start_client()

    async def list_dialogs(self, force=False):
        self.need_client()
        if force or not self.dialogs or time.time() - self.dialogs_at > 120:
            found = {}
            async for d in self.client.iter_dialogs():
                if core.chat_type(d.entity, True):
                    found[d.id] = d
            self.dialogs, self.dialogs_at = found, time.time()
        arch = {c["id"]: c for c in self.archive.chats() if c.get("id") is not None}
        out = []
        for i, d in self.dialogs.items():
            a = arch.get(i)
            out.append({"id": i, "name": d.name or str(i), "type": core.chat_type(d.entity, True),
                        "archived": {"count": a["count"], "synced": a["synced"], "dir": a["dir"]} if a else None})
        return out

    async def get_dialog(self, chat_id):
        if chat_id not in self.dialogs:
            await self.list_dialogs(force=True)
        if chat_id not in self.dialogs:
            raise RuntimeError("This chat is no longer in your Telegram chat list.")
        return self.dialogs[chat_id]

    async def enqueue(self, chat_ids, settings):
        self.need_client()
        settings = norm_settings(settings)
        if not chat_ids or not all(isinstance(c, int) for c in chat_ids):
            raise ApiError("Choose at least one chat.")
        titles = {c["id"]: c["title"] for c in self.archive.chats() if c.get("id") is not None}
        added = []
        for cid in dict.fromkeys(chat_ids):
            if any(j.chat_id == cid and j.status in ("queued", "running") for j in self.jobs):
                continue
            d = self.dialogs.get(cid)
            title = (d.name if d else None) or titles.get(cid) or str(cid)
            job = Job(self, self.next_id, cid, title, settings)
            self.next_id += 1
            self.jobs.append(job)
            added.append(job.id)
        self.changed(True)
        self.wake.set()
        return added

    async def runner(self):
        while True:
            job = next((j for j in self.jobs if j.status == "queued"), None)
            if not job:
                self.wake.clear()
                await self.wake.wait()
                continue
            job.status, job.started, self.current = "running", time.time(), job
            self.console.line("info", f"Started {job.title}")
            self.changed(True)
            job.task = asyncio.ensure_future(self.work(job))
            await asyncio.wait({job.task})
            t = job.task
            if t.cancelled():
                job.status = "cancelled"
            elif t.exception() is not None:
                job.status, job.error = "error", friendly(t.exception())
                job.log("Failed: " + job.error)
            else:
                job.status = "done"
            job.finished, self.current = time.time(), None
            took = fmt_eta(job.finished - job.started)
            if job.status == "done":
                self.console.line("ok", f"Finished {job.title}: {job.total:,} messages, {job.files} files in {took}")
            elif job.status == "cancelled":
                self.console.line("warn", f"Cancelled {job.title} after {took}. Progress is saved.")
            else:
                self.console.line("err", f"Failed {job.title}: {job.error}")
            self.changed(True)
            self.publish({"type": "archive"})

    async def work(self, job):
        s = job.settings
        kinds = set(s["kinds"])
        max_bytes = int(s["max_mb"] * 1024 * 1024)
        dialog = await self.get_dialog(job.chat_id)
        ui = WebUI(job)
        gdir = await core.archive_group(self.client, dialog, self.out, kinds, max_bytes, s["limit"],
                                        s["workers"], self.ctl, ui)
        await core.maintain(self.client, dialog, gdir, kinds, max_bytes, s["workers"], s["retry"],
                            s["refresh_days"], bool(s["refresh_days"]), self.ctl, ui)
        job.phase = "Indexing"
        self.changed(True)
        await self.loop.run_in_executor(None, self.archive.ensure_index, os.path.basename(gdir))
        job.phase = ""

    def pause(self):
        self.ctl.pause()
        self.console.line("warn", "Paused. Files already in progress will finish first.")
        self.changed(True)

    def resume(self):
        self.ctl.resume()
        self.console.line("info", "Resumed.")
        self.changed(True)

    def cancel(self, jid=None):
        for j in self.jobs:
            if jid is not None and j.id != jid:
                continue
            if j.status == "queued":
                j.status, j.finished = "cancelled", time.time()
            elif j.status == "running" and j.task:
                j.task.cancel()
        self.changed(True)

    def clear_finished(self):
        self.jobs = [j for j in self.jobs if j.status in ("queued", "running")]
        self.changed(True)

    def schedule_view(self):
        s = self.settings
        return {"interval": s.get("sync_interval", 0), "max_mb": s.get("sync_max_mb", 0),
                "refresh_days": s.get("sync_refresh_days", 3), "kinds": s.get("sync_kinds", "all"),
                "last_run": s.get("last_run", 0), "next_run": s.get("next_run", 0)}

    def set_schedule(self, d):
        s = norm_settings({"kinds": d.get("kinds", "all"), "max_mb": d.get("max_mb"),
                           "refresh_days": d.get("refresh_days")})
        try:
            interval = int(d.get("interval") or 0)
        except (TypeError, ValueError):
            raise ApiError("The interval must be a number of minutes.")
        if not 0 <= interval <= 10080:
            raise ApiError("The interval must be between 0 and 10080 minutes.")
        self.settings.update({"sync_interval": interval, "sync_max_mb": s["max_mb"],
                              "sync_refresh_days": s["refresh_days"],
                              "sync_kinds": s["kinds"] if d.get("kinds", "all") != "all" else "all",
                              "next_run": time.time() + interval * 60 if interval else 0})
        self.save_settings()
        return self.schedule_view()

    async def scheduler(self):
        while True:
            await asyncio.sleep(1)
            if self.dirty:
                self.changed(True)
            s = self.settings
            iv = s.get("sync_interval", 0)
            busy = any(j.status in ("queued", "running") for j in self.jobs)
            if iv and self.state == "ready" and not busy and time.time() >= s.get("next_run", 0):
                ids = [c["id"] for c in self.archive.chats() if c.get("id") is not None]
                s["last_run"], s["next_run"] = time.time(), time.time() + iv * 60
                self.save_settings()
                if ids:
                    self.console.line("info", f"Automatic sync: queueing {len(ids)} chats")
                    try:
                        await self.enqueue(ids, {"kinds": s.get("sync_kinds", "all"), "max_mb": s.get("sync_max_mb", 0),
                                                 "refresh_days": s.get("sync_refresh_days", 3), "retry": True})
                    except Exception:
                        pass


class Server(ThreadingHTTPServer):

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def int_arg(q, name):
    v = q.get(name, [None])[0]
    try:
        return int(v) if v not in (None, "") else None
    except ValueError:
        raise ApiError(f"{name} must be a number.")


def make_handler(mgr, token):

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "tg-archive"

        def log_message(self, *a):
            pass

        def send_json(self, obj, status=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def send_text(self, text, status=200):
            body = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def host_ok(self):
            return self.headers.get("Host", "") in self.server.allowed_hosts

        def authed(self):
            c = SimpleCookie(self.headers.get("Cookie", ""))
            return "tgtoken" in c and secrets.compare_digest(c["tgtoken"].value, token)

        def origin_ok(self):
            o = self.headers.get("Origin")
            if not o:
                return True
            return o in {"http://" + h for h in self.server.allowed_hosts}

        def read_body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 1 << 20:
                raise ApiError("Request too large.", 413)
            raw = self.rfile.read(n) if n else b""
            if not raw:
                return {}
            try:
                data = json.loads(raw.decode("utf-8"))
            except ValueError:
                raise ApiError("Invalid JSON.")
            if not isinstance(data, dict):
                raise ApiError("Expected a JSON object.")
            return data

        def do_GET(self):
            self.dispatch("GET")

        def do_POST(self):
            self.dispatch("POST")

        def dispatch(self, method):
            try:
                u = urlparse(self.path)
                q = parse_qs(u.query)
                if not self.host_ok():
                    return self.send_text("Bad host.", 403)
                if method == "GET" and u.path == "/" and q.get("t", [""])[0]:
                    if not secrets.compare_digest(q["t"][0], token):
                        return self.send_text("Wrong token.", 403)
                    self.send_response(302)
                    self.send_header("Set-Cookie", f"tgtoken={token}; HttpOnly; SameSite=Strict; Path=/")
                    self.send_header("Location", "/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if not self.authed():
                    return self.send_text("Open the link printed in the terminal where you started the server.", 403)
                if method == "POST":
                    if not self.origin_ok() or "application/json" not in self.headers.get("Content-Type", ""):
                        return self.send_text("Blocked.", 403)
                parts = [unquote(p) for p in u.path.split("/")[1:]]
                if method == "GET" and u.path == "/":
                    return self.send_page()
                if parts[:1] == ["file"]:
                    return self.send_archive_file(parts[1:])
                if parts[:1] == ["api"]:
                    if method == "GET" and parts[1:] == ["events"]:
                        return self.events()
                    body = self.read_body() if method == "POST" else {}
                    return self.send_json(self.api(method, parts[1:], q, body))
                self.send_text("Not found.", 404)
            except ApiError as e:
                self.send_json({"error": str(e)}, e.status)
            except KeyError:
                self.send_json({"error": "Not found."}, 404)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
            except Exception as e:
                try:
                    self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)
                except Exception:
                    self.close_connection = True

        def send_page(self):
            with open(UI_PATH, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                             "img-src 'self' data:; media-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def events(self):
            q = queue.Queue(maxsize=300)
            mgr.subs.add(q)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                first = json.dumps({"type": "hello", "status": mgr.status_view(), **mgr.jobs_view()})
                self.wfile.write(f"data: {first}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        item = q.get(timeout=15)
                        self.wfile.write(f"data: {item}\n\n".encode("utf-8"))
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                mgr.subs.discard(q)

        def send_archive_file(self, parts):
            if len(parts) < 2:
                raise KeyError
            path = mgr.archive.file_path(parts[0], "/".join(parts[1:]))
            size = os.path.getsize(path)
            name = os.path.basename(path)
            ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
            inline = ctype.startswith(("image/", "video/", "audio/")) or ctype == "application/pdf" or name == "export.html"
            if not inline:
                ctype = "application/octet-stream"
            start, end, status = 0, size - 1, 200
            rng = self.headers.get("Range")
            if rng:
                m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
                if not m or (not m.group(1) and not m.group(2)):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:
                    start = max(size - int(m.group(2)), 0)
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Security-Policy", "default-src 'none'; img-src 'self'; media-src 'self'; style-src 'unsafe-inline'; sandbox")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "private, max-age=60")
            if not inline:
                self.send_header("Content-Disposition", "attachment")
            self.end_headers()
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

        def api(self, method, p, q, body):
            a = mgr.archive
            n = len(p)
            if method == "GET":
                if p == ["status"]:
                    return mgr.status_view()
                if p == ["jobs"]:
                    return mgr.jobs_view()
                if p == ["dialogs"]:
                    return {"dialogs": mgr.run(mgr.list_dialogs(q.get("refresh", ["0"])[0] == "1"))}
                if p == ["archive"]:
                    return {"chats": a.chats()}
                if n == 3 and p[0] == "archive" and p[2] == "messages":
                    return a.messages(p[1], before=int_arg(q, "before"), after=int_arg(q, "after"),
                                      around=int_arg(q, "around"), date=q.get("date", [None])[0],
                                      limit=int_arg(q, "limit") or 100)
                if n == 3 and p[0] == "archive" and p[2] == "pins":
                    return {"messages": a.pins(p[1])}
                if n == 3 and p[0] == "archive" and p[2] == "media":
                    return {"messages": a.media(p[1], before=int_arg(q, "before"), limit=int_arg(q, "limit") or 60)}
                if n == 3 and p[0] == "archive" and p[2] == "links":
                    return {"links": a.links(p[1])}
                if p == ["search"]:
                    return {"results": a.search(q.get("q", [""])[0], q.get("chat", [None])[0] or None)}
                if p == ["stats"]:
                    return a.stats(q.get("chat", [None])[0] or None)
                if n == 2 and p[0] == "health":
                    return a.health(p[1])
                if n == 2 and p[0] == "duplicates":
                    return a.duplicates(p[1])
                if p == ["schedule"]:
                    return mgr.schedule_view()
            else:
                if p == ["credentials"]:
                    mgr.run(mgr.set_credentials(body.get("api_id"), body.get("api_hash")))
                    return mgr.status_view()
                if p == ["login", "phone"]:
                    mgr.run(mgr.login_phone(body.get("phone")))
                    return mgr.status_view()
                if p == ["login", "code"]:
                    mgr.run(mgr.login_code(body.get("code")))
                    return mgr.status_view()
                if p == ["login", "reset"]:
                    mgr.run(mgr.reset_login())
                    return mgr.status_view()
                if p == ["login", "password"]:
                    mgr.run(mgr.login_password(body.get("password")))
                    return mgr.status_view()
                if p == ["logout"]:
                    mgr.run(mgr.logout())
                    return mgr.status_view()
                if p == ["jobs"]:
                    return {"added": mgr.run(mgr.enqueue(body.get("chats") or [], body.get("settings")))}
                if p in (["jobs", "pause"], ["jobs", "resume"], ["jobs", "clear"]):
                    mgr.loop.call_soon_threadsafe({"pause": mgr.pause, "resume": mgr.resume, "clear": mgr.clear_finished}[p[1]])
                    return {"ok": True}
                if p == ["jobs", "cancel"]:
                    mgr.loop.call_soon_threadsafe(mgr.cancel, None)
                    return {"ok": True}
                if n == 3 and p[0] == "jobs" and p[2] == "cancel" and p[1].isdigit():
                    mgr.loop.call_soon_threadsafe(mgr.cancel, int(p[1]))
                    return {"ok": True}
                if n == 3 and p[0] == "archive" and p[2] == "delete":
                    if body.get("dir") != p[1]:
                        raise ApiError("Confirmation does not match this chat.")
                    meta = a.meta(p[1])
                    if any(j.chat_id == meta.get("id") and j.status in ("queued", "running") for j in mgr.jobs):
                        raise ApiError("This chat is being downloaded. Cancel its download first.", 409)
                    freed = a.delete_chat(p[1])
                    mgr.console.line("warn", f"Deleted local archive of {meta['title']} ({freed / 1048576:.1f} MB)")
                    mgr.publish({"type": "archive"})
                    return {"deleted": p[1], "bytes": freed}
                if p == ["export"]:
                    fmt = body.get("format")
                    if fmt not in ("html", "csv"):
                        raise ApiError("Format must be html or csv.")
                    name = a.export(body.get("chat"), fmt)
                    return {"file": name, "url": f"/file/{body.get('chat')}/{name}", "path": os.path.join(a.chat_path(body["chat"]), name)}
                if p == ["schedule"]:
                    return mgr.set_schedule(body)
            raise KeyError

    return Handler


async def serve(out, session, port=8765, open_browser=True):
    loop = asyncio.get_running_loop()
    mgr = Manager(out, session, loop)
    token = secrets.token_urlsafe(24)
    server = None
    for p in range(port, port + 20):
        try:
            server = Server(("127.0.0.1", p), make_handler(mgr, token))
            break
        except OSError:
            continue
    if server is None:
        raise SystemExit(f"Could not open a port between {port} and {port + 19}.")
    server.daemon_threads = True
    port = server.server_address[1]
    server.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    await mgr.start()
    url = f"http://127.0.0.1:{port}/?t={token}"
    c = mgr.console
    print()
    c.line("ok", "Telegram Archive is running. Open this link (it only works on this computer):", stamp=False)
    print("\n  " + c.paint("info", url) + "\n")
    c.line("dim", "Press Ctrl+C to stop. Downloads in progress keep their progress.", stamp=False)
    print()
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        await asyncio.Event().wait()
    finally:
        server.shutdown()
        await mgr.stop()
import asyncio
import json
import os
import re
import shutil
import sys
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.extensions import html as tg_html
from telethon.tl.types import Channel, Chat, InputMessagesFilterPinned, MessageMediaWebPage, User

SESSION_NAME = "tg_archive_session"
CONFIG_PATH = "tg_config.json"
ALL_KINDS = {"photo", "video", "video_note", "gif", "voice", "audio", "sticker", "file"}


def safe_name(name, maxlen=80):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name or "").strip(" .")
    return (name or "unnamed")[:maxlen]


def fmt_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def chat_type(entity, channels=False):
    if is_group(entity):
        return "group"
    if isinstance(entity, User) and not entity.bot:
        return "user"
    if channels and isinstance(entity, Channel) and getattr(entity, "broadcast", False):
        return "channel"
    return None


def is_group(entity):
    if isinstance(entity, Chat):
        return True
    return isinstance(entity, Channel) and getattr(entity, "megagroup", False)


def name_of(entity):
    if isinstance(entity, User):
        full = " ".join(p for p in (entity.first_name, entity.last_name) if p)
        return full or entity.username or f"User {entity.id}"
    if entity is not None:
        return getattr(entity, "title", None) or "Unknown"
    return "Unknown"


def fwd_name(m):
    f = m.forward
    if not f:
        return None
    if getattr(f, "from_name", None):
        return f.from_name
    ent = getattr(f, "sender", None) or getattr(f, "chat", None)
    return name_of(ent)


def media_kind(m):
    if m.media is None or isinstance(m.media, MessageMediaWebPage):
        return None
    if m.photo:
        return "photo"
    if m.video_note:
        return "video_note"
    if m.gif:
        return "gif"
    if m.video:
        return "video"
    if m.voice:
        return "voice"
    if m.audio:
        return "audio"
    if m.sticker:
        return "sticker"
    if m.document:
        return "file"
    return None


def other_media_text(m):
    try:
        if m.poll:
            p = m.poll.poll
            q = getattr(p.question, "text", p.question)
            answers = " | ".join(str(getattr(a.text, "text", a.text)) for a in p.answers)
            return f"Poll: {q} ({answers})"
        if m.geo:
            return f"Location: {m.geo.lat}, {m.geo.long}"
        if m.contact:
            c = m.contact
            return f"Contact: {c.first_name or ''} {c.last_name or ''} {c.phone_number or ''}".strip()
    except Exception:
        pass
    return None


def media_filename(m, kind):
    if kind == "photo":
        return f"{m.id}.jpg"
    ext = (m.file.ext or "") if m.file else ""
    orig = m.file.name if m.file and m.file.name else ""
    if orig:
        base = safe_name(orig)
        if ext and not base.lower().endswith(ext.lower()):
            base += ext
        return f"{m.id}_{base}"
    return f"{m.id}{ext or '.bin'}"


def link_info(m):
    wp = getattr(m.media, "webpage", None) if isinstance(m.media, MessageMediaWebPage) else None
    url = getattr(wp, "url", None)
    if not url:
        return None
    return {"url": url, "title": getattr(wp, "title", None),
            "description": getattr(wp, "description", None), "site": getattr(wp, "site_name", None)}


def topic_id(m):
    rt = m.reply_to
    if rt is not None and getattr(rt, "forum_topic", False):
        return getattr(rt, "reply_to_top_id", None)
    return None


def serialize(m, kind, media_rel):
    reactions = []
    if m.reactions and m.reactions.results:
        for r in m.reactions.results:
            emoji = getattr(r.reaction, "emoticon", None) or "\u2728"
            reactions.append([emoji, r.count])

    text = m.raw_text or ""
    rec = {
        "id": m.id,
        "date": m.date.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sender": name_of(m.sender),
        "sender_id": m.sender_id,
        "out": bool(m.out),
        "text": text,
        "html": tg_html.unparse(text, m.entities or []) if text else "",
        "reply_to": m.reply_to_msg_id,
        "fwd": fwd_name(m),
        "edited": m.edit_date.strftime("%Y-%m-%dT%H:%M:%SZ") if m.edit_date else None,
        "views": m.views,
        "reactions": reactions,
        "kind": kind,
        "media": media_rel,
        "file_name": m.file.name if (m.file and kind == "file") else None,
        "size": m.file.size if m.file else None,
        "extra": other_media_text(m),
        "group": str(m.grouped_id) if m.grouped_id else None,
        "link": link_info(m),
        "topic": topic_id(m),
        "service": None,
    }
    if m.action is not None:
        label = type(m.action).__name__.replace("MessageAction", "")
        rec["service"] = re.sub(r"(?<!^)(?=[A-Z])", " ", label).lower()
    return rec


class Progress:

    def __init__(self, total, slots=1):
        self.total = max(total, 1)
        self.slots = slots
        self.n = 0
        self.files = 0
        self.bytes = 0
        self.active = {}
        self.samples = deque()
        self.last = 0.0
        self.live_count = lambda: 0
        self.drawn = False
        self.tty = sys.stdout.isatty()

    def _cols(self):
        return max(shutil.get_terminal_size((100, 20)).columns - 1, 40)

    def _speed(self, now):
        self.samples.append((now, self.bytes))
        while len(self.samples) > 2 and now - self.samples[0][0] > 5:
            self.samples.popleft()
        t0, b0 = self.samples[0]
        return (self.bytes - b0) / (now - t0) if now - t0 > 0.5 else 0

    def _lines(self, now):
        frac = min(self.n / self.total, 1.0)
        fill = int(24 * frac)
        lines = [f"[{'#' * fill}{'-' * (24 - fill)}] {frac * 100:5.1f}% {self.n}/{self.total} msgs"
                 f" | {self.files} files | {fmt_size(self._speed(now))}/s"
                 f" | workers {min(len(self.active), self.slots)}/{self.slots} busy, "
                 f"{max(self.live_count() - len(self.active), 0)} waiting"]
        for name, (cur, tot) in list(self.active.items())[:self.slots]:
            f = min(cur / tot, 1.0) if tot else 0
            lines.append(f"  {name[:28]:<28} [{'#' * int(16 * f)}{'-' * (16 - int(16 * f))}] "
                         f"{f * 100:3.0f}%  {fmt_size(cur)}/{fmt_size(tot)}")
        while len(lines) < 1 + self.slots:
            lines.append("")
        return lines

    def _up(self):
        return f"\x1b[{self.slots}A" if self.drawn and self.slots else ""

    def render(self, force=False):
        now = time.time()
        if not force and now - self.last < (0.15 if self.tty else 5):
            return
        self.last = now
        lines = self._lines(now)
        if not self.tty:
            print(lines[0])
            return
        cols = self._cols()
        sys.stdout.write(self._up() + "\n".join("\r\x1b[2K" + l[:cols] for l in lines))
        sys.stdout.flush()
        self.drawn = True

    def file_progress(self, name, cur, tot):
        self.bytes += cur - self.active.get(name, (0, 0))[0]
        self.active[name] = (cur, tot)
        self.render()

    def file_done(self, name):
        self.active.pop(name, None)

    def log(self, text):
        if self.tty and self.drawn:
            sys.stdout.write(self._up() + "\n".join("\r\x1b[2K" for _ in range(self.slots + 1)) + self._up())
            sys.stdout.write("\r")
            self.drawn = False
        print(text)
        self.render(force=True)

    def finish(self):
        self.n = self.total
        self.active.clear()
        if self.tty and self.drawn:
            line = self._lines(time.time())[0][:self._cols()]
            sys.stdout.write(self._up() + "\r\x1b[2K" + line + "\x1b[J\n")
            sys.stdout.flush()
        else:
            self.render(force=True)
            print()


class Control:

    def __init__(self):
        self.event = asyncio.Event()
        self.event.set()

    async def gate(self):
        await self.event.wait()

    def pause(self):
        self.event.clear()

    def resume(self):
        self.event.set()

    @property
    def paused(self):
        return not self.event.is_set()


class TerminalUI:

    def __init__(self):
        self.open_line = False

    def say(self, text):
        if self.open_line:
            sys.stdout.write("\r\x1b[2K")
            self.open_line = False
        print(text)

    def status(self, text):
        sys.stdout.write("\r" + text)
        sys.stdout.flush()
        self.open_line = True

    def progress(self, total, slots=1):
        return Progress(total, slots)


async def safe_download(m, path, prog):
    name = os.path.basename(path)
    tmp = path + ".part"
    try:
        for _ in range(5):
            try:
                res = await m.download_media(
                    file=tmp, progress_callback=lambda cur, tot: prog.file_progress(name, cur, tot))
                if res:
                    os.replace(tmp, path)
                    return path
                return None
            except FloodWaitError as e:
                prog.log(f"rate limited, sleeping {e.seconds}s")
                await asyncio.sleep(e.seconds + 1)
            except Exception as e:
                prog.log(f"media download failed for message {m.id}: {e}")
                break
        return None
    finally:
        prog.file_done(name)
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass




def chat_folder(dialog, out_root):
    title = dialog.name if (dialog.name or "").strip(" .") else (
        getattr(dialog.entity, "username", None) or f"Chat {abs(dialog.id)}")
    suffix = f"_{abs(dialog.id)}"
    existing = [d for d in os.listdir(out_root) if d.endswith(suffix)] if os.path.isdir(out_root) else []
    return title, os.path.join(out_root, existing[0] if existing else f"{safe_name(title, 60)}{suffix}")


async def chat_avatar(client, dialog, gdir, ui, force=False):
    av = os.path.join(gdir, "avatar.jpg")
    none = os.path.join(gdir, "avatar.none")
    if not force and (os.path.exists(av) or os.path.exists(none)):
        return
    try:
        if await client.download_profile_photo(dialog.entity, file=av):
            return
        open(none, "wb").close()
    except Exception as e:
        ui.say(f"  could not download profile photo: {e}")


async def archive_group(client, dialog, out_root, kinds, max_bytes, limit, workers=4, ctl=None, ui=None):
    ctl = ctl or Control()
    ui = ui or TerminalUI()
    title, gdir = chat_folder(dialog, out_root)
    mdir = os.path.join(gdir, "media")
    os.makedirs(mdir, exist_ok=True)

    state_path = os.path.join(gdir, "state.json")
    state = load_json(state_path, {"last_id": 0, "count": 0})
    save_json(os.path.join(gdir, "meta.json"),
              {"title": title, "id": dialog.id, "type": chat_type(dialog.entity, True)})

    await chat_avatar(client, dialog, gdir, ui)

    total_in_chat = (await client.get_messages(dialog.entity, limit=0)).total
    remaining = max(total_in_chat - state.get("count", 0), 0) if state["last_id"] else total_in_chat
    if limit:
        remaining = min(remaining, limit)

    ui.say(f"\n=== {title}  ({total_in_chat} messages in chat, ~{remaining} to download, "
           f"{workers} parallel downloads)")
    prog = ui.progress(remaining, workers)
    prog.render(force=True)

    sem = asyncio.Semaphore(workers)
    live = set()
    unfinished = deque()
    start_count = state.get("count", 0)
    seq = 0
    last_written = state["last_id"]

    prog.live_count = lambda: len(live)

    async def fetch(m, path):
        await ctl.gate()
        async with sem:
            ok = bool(await safe_download(m, path, prog))
        if ok:
            prog.files += 1
        return ok

    with open(os.path.join(gdir, "messages.jsonl"), "a", encoding="utf-8") as out:

        def on_done(m, kind, task):
            live.discard(task)
            if not task.cancelled() and (task.exception() is not None or not task.result()):
                out.write(json.dumps(serialize(m, kind, None), ensure_ascii=False) + "\n")

        def save():
            while unfinished and unfinished[0][2].done() and not unfinished[0][2].cancelled():
                unfinished.popleft()
            if unfinished:
                mid, pos, _ = unfinished[0]
                last_id, count = mid - 1, start_count + pos - 1
            else:
                last_id, count = last_written, start_count + seq
            out.flush()
            save_json(state_path, {"last_id": last_id, "count": count})

        try:
            async for m in client.iter_messages(
                dialog.entity, reverse=True, min_id=state["last_id"], limit=limit, wait_time=0
            ):
                await ctl.gate()
                kind = media_kind(m)
                rel = None
                if kind and kind in kinds:
                    too_big = (
                        kind != "photo" and max_bytes
                        and m.file and m.file.size and m.file.size > max_bytes
                    )
                    if not too_big:
                        fname = media_filename(m, kind)
                        path = os.path.join(mdir, fname)
                        rel = "media/" + fname
                        if os.path.exists(path):
                            prog.files += 1
                        else:
                            task = asyncio.create_task(fetch(m, path))
                            live.add(task)
                            unfinished.append((m.id, seq + 1, task))
                            task.add_done_callback(lambda t, m=m, kind=kind: on_done(m, kind, t))

                out.write(json.dumps(serialize(m, kind, rel), ensure_ascii=False) + "\n")
                seq += 1
                last_written = m.id
                prog.n = min(seq, prog.total)
                prog.render()
                if seq % 100 == 0:
                    save()

                while len(live) >= workers * 2:
                    await asyncio.wait(set(live), return_when=asyncio.FIRST_COMPLETED)

            if live:
                await asyncio.wait(set(live))
        finally:
            pending = [t for t in live if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                try:
                    await asyncio.gather(*pending, return_exceptions=True)
                except BaseException:
                    pass
            save()

    prog.finish()
    ui.say(f"  done: {seq} new messages, {prog.files} files")

    try:
        pins = [m.id async for m in client.iter_messages(dialog.entity, filter=InputMessagesFilterPinned)]
        save_json(os.path.join(gdir, "pins.json"), pins)
        ui.say(f"  pinned messages: {len(pins)}")
    except Exception as e:
        ui.say(f"  could not read pinned messages: {e}")
    return gdir


def read_list(path):
    items = []
    try:
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                line = re.sub(r"(^|\s)#.*$", "", line).strip()
                if line:
                    items.append(line)
    except OSError as e:
        raise SystemExit(f"Cannot read {path}: {e}")
    return items


def write_list(path, chats, channels):
    if os.path.exists(path):
        raise SystemExit(f"{path} already exists. Choose another name or delete it first.")
    sections = [("chat", "user"), ("group", "group")]
    if channels:
        sections.append(("channel", "channel"))
    lines = []
    for label, kind in sections:
        rows = [d for d in chats if chat_type(d.entity, channels) == kind]
        if not rows:
            continue
        lines.append(f"# {label}")
        for d in rows:
            lines.append(f"{d.id}  # {' '.join((d.name or '').split())}")
        lines.append("")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines))
    print(f"Wrote {path}. Delete the lines you do not want, then run with --file {path}")


def parse_kinds(s):
    s = s.lower().strip()
    if s == "all":
        return set(ALL_KINDS)
    if s == "none":
        return set()
    kinds = {x.strip() for x in s.split(",") if x.strip()}
    bad = kinds - ALL_KINDS
    if bad:
        raise SystemExit(f"Unknown media kinds: {', '.join(sorted(bad))}")
    return kinds


def load_credentials():
    api_id = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    if not (api_id and api_hash):
        cfg = load_json(CONFIG_PATH, {})
        api_id = api_id or str(cfg.get("api_id", "")).strip()
        api_hash = api_hash or str(cfg.get("api_hash", "")).strip()
    if api_id.isdigit() and api_hash:
        return int(api_id), api_hash
    return None


def save_credentials(api_id, api_hash):
    save_json(CONFIG_PATH, {"api_id": int(api_id), "api_hash": api_hash})
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass


def get_credentials():
    found = load_credentials()
    if found:
        return found
    if not sys.stdin.isatty():
        raise SystemExit("Set TG_API_ID and TG_API_HASH, or run once in a terminal to enter them.")
    print("Get your API ID and hash at https://my.telegram.org under 'API development tools'.")
    api_id = input("API ID: ").strip()
    api_hash = input("API hash: ").strip()
    if not (api_id.isdigit() and api_hash):
        raise SystemExit("The API ID must be a number and the hash must not be empty.")
    save_credentials(api_id, api_hash)
    print(f"Saved to {CONFIG_PATH}. Keep that file private.\n")
    return int(api_id), api_hash


def read_records(path):
    records = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                records[r["id"]] = r
    except OSError:
        pass
    return records


def write_records(path, records):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for k in sorted(records):
            f.write(json.dumps(records[k], ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def needs_media(r, gdir, kinds, max_bytes):
    kind = r.get("kind")
    if not kind or kind not in kinds or r.get("service"):
        return False
    rel = r.get("media")
    if rel and os.path.exists(os.path.join(gdir, rel)):
        return False
    if kind != "photo" and max_bytes and r.get("size") and r["size"] > max_bytes:
        return False
    return True


async def retry_media(client, dialog, gdir, records, kinds, max_bytes, workers, ctl=None, ui=None):
    ctl = ctl or Control()
    ui = ui or TerminalUI()
    ids = sorted(i for i, r in records.items() if needs_media(r, gdir, kinds, max_bytes))
    if not ids:
        ui.say("  retry: nothing to download")
        return False
    mdir = os.path.join(gdir, "media")
    os.makedirs(mdir, exist_ok=True)
    ui.say(f"  retry: {len(ids)} messages with missing media")
    prog = ui.progress(len(ids), workers)
    prog.render(force=True)
    sem = asyncio.Semaphore(workers)
    state = {"fixed": 0}
    jpath = os.path.join(gdir, "messages.jsonl")

    async def one(m):
        try:
            kind = media_kind(m)
            if not kind or kind not in kinds:
                return
            if kind != "photo" and max_bytes and m.file and m.file.size and m.file.size > max_bytes:
                return
            fname = media_filename(m, kind)
            path = os.path.join(mdir, fname)
            ok = os.path.exists(path)
            if not ok:
                await ctl.gate()
                async with sem:
                    ok = bool(await safe_download(m, path, prog))
                if ok:
                    prog.files += 1
            if ok:
                r = records[m.id]
                r["kind"] = kind
                r["media"] = "media/" + fname
                r["size"] = m.file.size if m.file else r.get("size")
                state["fixed"] += 1
        finally:
            prog.n += 1
            prog.render()

    try:
        for b, start in enumerate(range(0, len(ids), 100)):
            await ctl.gate()
            batch = ids[start:start + 100]
            msgs = await client.get_messages(dialog.entity, ids=batch)
            present = [m for m in msgs if m]
            prog.n += len(batch) - len(present)
            await asyncio.gather(*(one(m) for m in present))
            if b % 5 == 4:
                write_records(jpath, records)
    finally:
        write_records(jpath, records)
    prog.finish()
    ui.say(f"  retry: {state['fixed']} files recovered, {len(ids) - state['fixed']} still missing")
    return True


async def refresh_records(client, dialog, gdir, records, days, ctl=None, ui=None):
    ctl = ctl or Control()
    ui = ui or TerminalUI()
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    seen = changed = gone = 0
    alive = set()
    jpath = os.path.join(gdir, "messages.jsonl")
    fields = ("text", "html", "edited", "views", "reactions", "extra", "link", "group", "topic")
    try:
        async for m in client.iter_messages(dialog.entity, wait_time=0):
            if m.date < cutoff:
                break
            await ctl.gate()
            seen += 1
            alive.add(m.id)
            old = records.get(m.id)
            if old is None:
                continue
            new = serialize(m, old.get("kind"), old.get("media"))
            if old.pop("deleted", None):
                changed += 1
            if any(old.get(k) != new[k] for k in fields):
                if new["text"] != old.get("text") and old.get("text"):
                    old.setdefault("history", []).append(
                        {"text": old.get("text"), "edited": old.get("edited")})
                for k in fields:
                    old[k] = new[k]
                changed += 1
            if seen % 500 == 0:
                ui.status(f"  refresh: checked {seen} messages, {changed} updated")
        if seen:
            cut = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            for r in records.values():
                if r["id"] not in alive and not r.get("deleted") and (r.get("date") or "") >= cut:
                    r["deleted"] = now
                    gone += 1
            changed += gone
    finally:
        if changed:
            write_records(jpath, records)
    ui.say(f"  refresh: checked {seen} messages, {changed} updated, {gone} newly deleted on Telegram")
    return changed > 0


async def fetch_sender_avatars(client, dialog, gdir, ctl):
    records = read_records(os.path.join(gdir, "messages.jsonl"))
    ids = {r.get("sender_id") for r in records.values() if r.get("sender_id")}
    me = (await client.get_me()).id
    os.makedirs(os.path.join(gdir, "avatars"), exist_ok=True)
    for sid in ids:
        base = os.path.join(gdir, "avatars", str(sid))
        if os.path.exists(base + ".jpg") or os.path.exists(base + ".none"):
            continue
        await ctl.gate()
        try:
            ent = await client.get_input_entity("me" if sid == me else sid)
            ok = await client.download_profile_photo(ent, file=base + ".jpg", download_big=False)
        except Exception:
            continue
        if not ok:
            open(base + ".none", "wb").close()


async def maintain(client, dialog, gdir, kinds, max_bytes, workers, retry, refresh_days,
                   refresh_avatar, ctl=None, ui=None):
    ui = ui or TerminalUI()
    if refresh_avatar:
        await chat_avatar(client, dialog, gdir, ui, True)
    await fetch_sender_avatars(client, dialog, gdir, ctl or Control())
    if not (retry or refresh_days):
        return
    records = read_records(os.path.join(gdir, "messages.jsonl"))
    if not records:
        return
    if refresh_days:
        await refresh_records(client, dialog, gdir, records, refresh_days, ctl, ui)
    if retry:
        await retry_media(client, dialog, gdir, records, kinds, max_bytes, workers, ctl, ui)
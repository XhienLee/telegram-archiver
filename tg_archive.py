import argparse
import asyncio
import json
import os
import re
import shutil
import sqlite3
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


async def archive_group(client, dialog, out_root, kinds, max_bytes, limit, workers=4):
    title = dialog.name if (dialog.name or "").strip(" .") else (
        getattr(dialog.entity, "username", None) or f"Chat {abs(dialog.id)}")
    suffix = f"_{abs(dialog.id)}"
    existing = [d for d in os.listdir(out_root) if d.endswith(suffix)] if os.path.isdir(out_root) else []
    gdir = os.path.join(out_root, existing[0] if existing else f"{safe_name(title, 60)}{suffix}")
    mdir = os.path.join(gdir, "media")
    os.makedirs(mdir, exist_ok=True)

    state_path = os.path.join(gdir, "state.json")
    state = load_json(state_path, {"last_id": 0, "count": 0})
    save_json(os.path.join(gdir, "meta.json"),
              {"title": title, "id": dialog.id, "type": chat_type(dialog.entity)})

    total_in_chat = (await client.get_messages(dialog.entity, limit=0)).total
    remaining = max(total_in_chat - state.get("count", 0), 0) if state["last_id"] else total_in_chat
    if limit:
        remaining = min(remaining, limit)

    print(f"\n=== {title}  ({total_in_chat} messages in chat, ~{remaining} to download, "
          f"{workers} parallel downloads)")
    prog = Progress(remaining, workers)
    prog.render(force=True)

    sem = asyncio.Semaphore(workers)
    live = set()
    unfinished = deque()
    start_count = state.get("count", 0)
    seq = 0
    last_written = state["last_id"]

    prog.live_count = lambda: len(live)

    async def fetch(m, path):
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
    print(f"  done: {seq} new messages, {prog.files} files")

    try:
        pins = [m.id async for m in client.iter_messages(dialog.entity, filter=InputMessagesFilterPinned)]
        save_json(os.path.join(gdir, "pins.json"), pins)
        print(f"  pinned messages: {len(pins)}")
    except Exception as e:
        print(f"  could not read pinned messages: {e}")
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


def get_credentials():
    api_id = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    if not (api_id and api_hash):
        cfg = load_json(CONFIG_PATH, {})
        api_id = api_id or str(cfg.get("api_id", "")).strip()
        api_hash = api_hash or str(cfg.get("api_hash", "")).strip()
    if not (api_id and api_hash):
        if not sys.stdin.isatty():
            raise SystemExit("Set TG_API_ID and TG_API_HASH, or run once in a terminal to enter them.")
        print("Get your API ID and hash at https://my.telegram.org under 'API development tools'.")
        api_id = input("API ID: ").strip()
        api_hash = input("API hash: ").strip()
        if not (api_id.isdigit() and api_hash):
            raise SystemExit("The API ID must be a number and the hash must not be empty.")
        save_json(CONFIG_PATH, {"api_id": int(api_id), "api_hash": api_hash})
        try:
            os.chmod(CONFIG_PATH, 0o600)
        except OSError:
            pass
        print(f"Saved to {CONFIG_PATH}. Keep that file private.\n")
    if not api_id.isdigit():
        raise SystemExit("The API ID must be a number.")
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


async def retry_media(client, dialog, gdir, records, kinds, max_bytes, workers):
    ids = sorted(i for i, r in records.items() if needs_media(r, gdir, kinds, max_bytes))
    if not ids:
        print("  retry: nothing to download")
        return False
    mdir = os.path.join(gdir, "media")
    os.makedirs(mdir, exist_ok=True)
    print(f"  retry: {len(ids)} messages with missing media")
    prog = Progress(len(ids), workers)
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
    print(f"  retry: {state['fixed']} files recovered, {len(ids) - state['fixed']} still missing")
    return True


async def refresh_records(client, dialog, gdir, records, days):
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    seen = changed = 0
    jpath = os.path.join(gdir, "messages.jsonl")
    try:
        async for m in client.iter_messages(dialog.entity, wait_time=0):
            if m.date < cutoff:
                break
            seen += 1
            old = records.get(m.id)
            if old is None:
                continue
            new = serialize(m, old.get("kind"), old.get("media"))
            fields = ("text", "html", "edited", "views", "reactions", "extra", "link", "group", "topic")
            if any(old.get(k) != new[k] for k in fields):
                for k in fields:
                    old[k] = new[k]
                changed += 1
            if seen % 500 == 0:
                print(f"\r  refresh: checked {seen} messages, {changed} updated", end="", flush=True)
    finally:
        if changed:
            write_records(jpath, records)
    print(f"\r  refresh: checked {seen} messages, {changed} updated" + " " * 10)
    return changed > 0


async def maintain(client, dialog, gdir, kinds, max_bytes, workers, retry, refresh_days, refresh_avatar):
    av = os.path.join(gdir, "avatar.jpg")
    if refresh_avatar or not os.path.exists(av):
        try:
            await client.download_profile_photo(dialog.entity, file=av)
        except Exception as e:
            print(f"  could not download profile photo: {e}")
    if not (retry or refresh_days):
        return
    records = read_records(os.path.join(gdir, "messages.jsonl"))
    if not records:
        return
    if refresh_days:
        await refresh_records(client, dialog, gdir, records, refresh_days)
    if retry:
        await retry_media(client, dialog, gdir, records, kinds, max_bytes, workers)


async def main():
    ap = argparse.ArgumentParser(description="Download Telegram groups and personal chats")
    ap.add_argument("--list", action="store_true", help="list your chats and exit")
    ap.add_argument("--write-list", metavar="FILE",
                    help="write all your chats to a template list file (edit it, then use --file) and exit")
    ap.add_argument("--all", action="store_true", help="all groups and personal chats")
    ap.add_argument("--all-groups", action="store_true")
    ap.add_argument("--all-users", action="store_true", help="all personal chats with people")
    ap.add_argument("--channels", action="store_true",
                    help="also include broadcast channels (in --list, --all and name matching)")
    ap.add_argument("--chats", "--groups", dest="chats",
                    help="comma-separated chat IDs or (partial) names")
    ap.add_argument("--file", "-f", help="text file with one chat ID or name per line (# starts a comment)")
    ap.add_argument("--out", default="archive", help="output folder (default: archive)")
    ap.add_argument("--limit", type=int, default=None, help="max new messages per chat")
    ap.add_argument("--media", default="all", help="media kinds to download (default: all)")
    ap.add_argument("--max-file-mb", type=float, default=0,
                    help="skip non-photo files larger than this (0 = no limit)")
    ap.add_argument("--retry-media", action="store_true",
                    help="download media that failed, was skipped by size or kind settings, or is missing")
    ap.add_argument("--refresh", type=int, default=0, metavar="DAYS",
                    help="re-check messages from the last DAYS days for edits, reactions and views "
                         "(a large number such as 36500 re-checks everything)")
    ap.add_argument("--session", default=SESSION_NAME,
                    help="session file name (use a different one only if you log in separately)")
    ap.add_argument("--workers", type=int, default=4,
                    help="parallel media downloads (default 4, 1 = one at a time, max 8)")
    args = ap.parse_args()
    args.workers = max(1, min(args.workers, 8))
    args.refresh = max(0, args.refresh)

    if os.name == "nt":
        os.system("")

    try:
        import cryptg
    except ImportError:
        print("Tip: downloads are much faster with cryptg.  pip install cryptg\n")

    api_id, api_hash = get_credentials()

    queries = [q.strip() for q in (args.chats or "").split(",") if q.strip()]
    if args.file:
        queries += read_list(args.file)
    kinds = parse_kinds(args.media)
    max_bytes = int(args.max_file_mb * 1024 * 1024)

    async with TelegramClient(args.session, api_id, api_hash) as client:
        chats = [d async for d in client.iter_dialogs() if chat_type(d.entity, args.channels)]

        if args.write_list:
            write_list(args.write_list, chats, args.channels)
            return

        if args.list or not (args.all or args.all_groups or args.all_users or queries):
            print("Your chats:")
            for d in chats:
                print(f"  {chat_type(d.entity, args.channels):<7} {d.id:>16}  {d.name}")
            return

        targets = []
        for d in chats:
            t = chat_type(d.entity, args.channels)
            if (args.all or (args.all_groups and t == "group") or (args.all_users and t == "user")
                    or any(str(d.id) == q or q.lower() in d.name.lower() for q in queries)):
                targets.append(d)
        if not targets:
            raise SystemExit("No matching chats. Use --list to see names/IDs.")

        for d in targets:
            gdir = await archive_group(client, d, args.out, kinds, max_bytes, args.limit, args.workers)
            await maintain(client, d, gdir, kinds, max_bytes, args.workers,
                           args.retry_media, args.refresh, bool(args.refresh))
    print("\nDone. Open index.html and select the '%s' folder." % args.out)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except sqlite3.OperationalError as e:
        print(f"\nSession file problem: {e}\n"
              "Another copy of this script (or a sync/antivirus tool) is probably using the session file.\n"
              "Run only ONE copy at a time; to download several chats, put them in one command:\n"
              "  --chats=111,222,333\n"
              "Your downloaded messages and files are already saved.")
    except KeyboardInterrupt:
        print("\nInterrupted. Progress is saved; re-run to continue.")

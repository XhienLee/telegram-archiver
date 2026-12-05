import csv
import hashlib
import html
import json
import os
import re
import shutil
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

SAFE_FILES = ("avatar.jpg", "export.html", "export.csv")
COLS = "id, date, sender, kind, out, text, media, size, grp, reply_to, service, json"


class Archive:

    def __init__(self, root):
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)
        self.db_path = os.path.join(self.root, "index.sqlite")
        self.lock = threading.RLock()
        self.fts = False
        with self.connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE IF NOT EXISTS files(chat TEXT PRIMARY KEY, size INTEGER, mtime REAL, n INTEGER, bad INTEGER)")
            con.execute("CREATE TABLE IF NOT EXISTS messages(chat TEXT, id INTEGER, date TEXT, sender TEXT, kind TEXT, out INTEGER,"
                        " text TEXT, media TEXT, size INTEGER, grp TEXT, reply_to INTEGER, service TEXT, json TEXT,"
                        " PRIMARY KEY(chat, id)) WITHOUT ROWID")
            con.execute("CREATE INDEX IF NOT EXISTS messages_grp ON messages(chat, grp)")
            try:
                con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS msgs_fts USING fts5(text, chat UNINDEXED, id UNINDEXED)")
                self.fts = True
            except sqlite3.OperationalError:
                self.fts = False

    def connect(self):
        con = sqlite3.connect(self.db_path, timeout=30)
        con.row_factory = sqlite3.Row
        return con

    def chat_dirs(self):
        out = []
        for d in sorted(os.listdir(self.root)):
            if os.path.isfile(os.path.join(self.root, d, "messages.jsonl")):
                out.append(d)
        return out

    def chat_path(self, d):
        if not d or d in (".", "..") or "/" in d or "\\" in d or "\x00" in d:
            raise KeyError(d)
        p = os.path.join(self.root, d)
        if not os.path.isfile(os.path.join(p, "messages.jsonl")):
            raise KeyError(d)
        return p

    def file_path(self, d, rel):
        base = os.path.realpath(self.chat_path(d))
        rel = rel.replace("\\", "/")
        if not (rel.startswith(("media/", "avatars/")) or rel in SAFE_FILES):
            raise KeyError(rel)
        p = os.path.realpath(os.path.join(base, rel))
        if not p.startswith(base + os.sep) or not os.path.isfile(p):
            raise KeyError(rel)
        return p

    def meta(self, d):
        p = self.chat_path(d)
        try:
            with open(os.path.join(p, "meta.json"), encoding="utf-8") as f:
                m = json.load(f)
        except (OSError, json.JSONDecodeError):
            m = {}
        m["dir"] = d
        m.setdefault("title", d)
        m.setdefault("type", "group")
        m["avatar"] = os.path.isfile(os.path.join(p, "avatar.jpg"))
        return m

    def chats(self):
        out = []
        with self.connect() as con:
            counts = {r["chat"]: r["n"] for r in con.execute("SELECT chat, n FROM files")}
        for d in self.chat_dirs():
            m = self.meta(d)
            st = os.path.join(self.root, d, "state.json")
            try:
                with open(st, encoding="utf-8") as f:
                    cnt = json.load(f).get("count", 0)
                mt = os.path.getmtime(st)
            except (OSError, json.JSONDecodeError):
                cnt, mt = 0, 0
            m["count"] = counts.get(d, cnt)
            m["synced"] = mt
            out.append(m)
        out.sort(key=lambda x: str(x["title"]).lower())
        return out

    def delete_chat(self, d):
        p = self.chat_path(d)
        freed = 0
        for root, _, names in os.walk(p):
            for n in names:
                try:
                    freed += os.path.getsize(os.path.join(root, n))
                except OSError:
                    pass
        with self.lock:
            with self.connect() as con:
                con.execute("DELETE FROM messages WHERE chat=?", (d,))
                if self.fts:
                    con.execute("DELETE FROM msgs_fts WHERE chat=?", (d,))
                con.execute("DELETE FROM files WHERE chat=?", (d,))
                con.commit()
            shutil.rmtree(p)
        return freed

    def ensure_index(self, d):
        p = os.path.join(self.chat_path(d), "messages.jsonl")
        st = os.stat(p)
        with self.lock:
            with self.connect() as con:
                row = con.execute("SELECT size, mtime FROM files WHERE chat=?", (d,)).fetchone()
                if row and row["size"] == st.st_size and abs(row["mtime"] - st.st_mtime) < 1e-6:
                    return False
                records, bad = {}, 0
                with open(p, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            r = json.loads(line)
                            records[r["id"]] = r
                        except (json.JSONDecodeError, KeyError, TypeError):
                            bad += 1
                con.execute("DELETE FROM messages WHERE chat=?", (d,))
                if self.fts:
                    con.execute("DELETE FROM msgs_fts WHERE chat=?", (d,))
                rows, frows = [], []
                for k in sorted(records):
                    r = records[k]
                    text = r.get("text") or ""
                    rows.append((d, k, r.get("date") or "", r.get("sender") or "", r.get("kind"), 1 if r.get("out") else 0,
                                 text, r.get("media"), r.get("size"), r.get("group"), r.get("reply_to"),
                                 r.get("service"), json.dumps(r, ensure_ascii=False)))
                    if text:
                        frows.append((text, d, k))
                con.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
                if self.fts and frows:
                    con.executemany("INSERT INTO msgs_fts(text, chat, id) VALUES (?,?,?)", frows)
                con.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?)", (d, st.st_size, st.st_mtime, len(rows), bad))
                con.commit()
                return True

    def ensure_all(self):
        for d in self.chat_dirs():
            self.ensure_index(d)

    def _page(self, con, d, rows):
        by = {}
        for r in rows:
            by[r["id"]] = r
        if by:
            ids = sorted(by)
            for g in {by[ids[0]]["grp"], by[ids[-1]]["grp"]} - {None}:
                for r in con.execute(f"SELECT {COLS} FROM messages WHERE chat=? AND grp=?", (d, g)):
                    by[r["id"]] = r
        ids = sorted(by)
        msgs = [json.loads(by[i]["json"]) for i in ids]
        refs = {}
        want = {m["reply_to"] for m in msgs if m.get("reply_to")} - set(ids)
        for rid in want:
            r = con.execute("SELECT id, sender, text, kind FROM messages WHERE chat=? AND id=?", (d, rid)).fetchone()
            if r:
                refs[str(rid)] = {"id": r["id"], "sender": r["sender"], "text": (r["text"] or "")[:120], "kind": r["kind"]}
        more_before = more_after = False
        if ids:
            more_before = con.execute("SELECT 1 FROM messages WHERE chat=? AND id<? LIMIT 1", (d, ids[0])).fetchone() is not None
            more_after = con.execute("SELECT 1 FROM messages WHERE chat=? AND id>? LIMIT 1", (d, ids[-1])).fetchone() is not None
        return {"messages": msgs, "refs": refs, "has_before": more_before, "has_after": more_after}

    def messages(self, d, before=None, after=None, around=None, date=None, limit=100):
        self.ensure_index(d)
        limit = max(1, min(int(limit or 100), 300))
        with self.connect() as con:
            if date:
                r = con.execute("SELECT id FROM messages WHERE chat=? AND date>=? ORDER BY id LIMIT 1", (d, date)).fetchone()
                around = r["id"] if r else None
                if around is None:
                    before = None
            if around is not None:
                half = limit // 2
                a = con.execute(f"SELECT {COLS} FROM messages WHERE chat=? AND id<=? ORDER BY id DESC LIMIT ?", (d, around, half + 1)).fetchall()
                b = con.execute(f"SELECT {COLS} FROM messages WHERE chat=? AND id>? ORDER BY id LIMIT ?", (d, around, half)).fetchall()
                rows = list(a) + list(b)
            elif after is not None:
                rows = con.execute(f"SELECT {COLS} FROM messages WHERE chat=? AND id>? ORDER BY id LIMIT ?", (d, after, limit)).fetchall()
            elif before is not None:
                rows = con.execute(f"SELECT {COLS} FROM messages WHERE chat=? AND id<? ORDER BY id DESC LIMIT ?", (d, before, limit)).fetchall()
            else:
                rows = con.execute(f"SELECT {COLS} FROM messages WHERE chat=? ORDER BY id DESC LIMIT ?", (d, limit)).fetchall()
            return self._page(con, d, rows)

    def pins(self, d):
        self.ensure_index(d)
        try:
            with open(os.path.join(self.chat_path(d), "pins.json"), encoding="utf-8") as f:
                ids = [int(x) for x in json.load(f)]
        except (OSError, ValueError, json.JSONDecodeError):
            ids = []
        out = []
        with self.connect() as con:
            for i in sorted(ids, reverse=True):
                r = con.execute("SELECT json FROM messages WHERE chat=? AND id=?", (d, i)).fetchone()
                if r:
                    out.append(json.loads(r["json"]))
        return out

    def media(self, d, before=None, limit=60):
        self.ensure_index(d)
        limit = max(1, min(int(limit or 60), 200))
        q = "SELECT json FROM messages WHERE chat=? AND media IS NOT NULL AND kind IN ('photo','video','gif')"
        args = [d]
        if before is not None:
            q += " AND id<?"
            args.append(before)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self.connect() as con:
            return [json.loads(r["json"]) for r in con.execute(q, args)]

    def links(self, d, limit=150):
        self.ensure_index(d)
        out = []
        with self.connect() as con:
            for r in con.execute("SELECT id, text FROM messages WHERE chat=? AND text LIKE '%http%' ORDER BY id DESC LIMIT 600", (d,)):
                for u in re.findall(r"https?://[^\s<>\"]+", r["text"] or ""):
                    out.append({"url": u, "id": r["id"]})
                    if len(out) >= limit:
                        return out
        return out

    def search(self, q, d=None, limit=100):
        q = (q or "").strip()
        if len(q) < 2:
            return []
        dirs = [d] if d else self.chat_dirs()
        for x in dirs:
            self.ensure_index(x)
        titles = {x: self.meta(x)["title"] for x in dirs}
        limit = max(1, min(int(limit or 100), 300))
        rows = []
        with self.connect() as con:
            toks = re.findall(r"\w+", q)
            if self.fts and toks:
                match = " ".join('"%s"' % t for t in toks[:-1]) + (" " if len(toks) > 1 else "") + '"%s"*' % toks[-1]
                sql = ("SELECT m.chat, m.id, m.date, m.sender, m.kind, m.text FROM msgs_fts f JOIN messages m "
                       "ON m.chat=f.chat AND m.id=f.id WHERE msgs_fts MATCH ?")
                args = [match]
                if d:
                    sql += " AND f.chat=?"
                    args.append(d)
                sql += " ORDER BY m.date DESC LIMIT ?"
                args.append(limit)
                try:
                    rows = con.execute(sql, args).fetchall()
                except sqlite3.OperationalError:
                    rows = []
            if not rows:
                like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                sql = "SELECT chat, id, date, sender, kind, text FROM messages WHERE text LIKE ? ESCAPE '\\'"
                args = [like]
                if d:
                    sql += " AND chat=?"
                    args.append(d)
                sql += " ORDER BY date DESC LIMIT ?"
                args.append(limit)
                rows = con.execute(sql, args).fetchall()
        return [{"dir": r["chat"], "title": titles.get(r["chat"], r["chat"]), "id": r["id"], "date": r["date"],
                 "sender": r["sender"], "kind": r["kind"], "text": (r["text"] or "")[:300]} for r in rows]

    def stats(self, d=None):
        dirs = [d] if d else self.chat_dirs()
        for x in dirs:
            self.ensure_index(x)
        if not dirs:
            return {"total": 0}
        ph = ",".join("?" * len(dirs))
        with self.connect() as con:
            def one(sql, *extra):
                return con.execute(sql.replace("{IN}", ph), (*dirs, *extra)).fetchall()
            tot = one("SELECT COUNT(*) c, MIN(date) a, MAX(date) b, COUNT(DISTINCT sender) s FROM messages WHERE chat IN ({IN}) AND service IS NULL")[0]
            since = (datetime.now(timezone.utc) - timedelta(days=60)).strftime("%Y-%m-%d")
            months = one("SELECT substr(date,1,7) k, COUNT(*) c FROM messages WHERE chat IN ({IN}) AND service IS NULL GROUP BY k ORDER BY k DESC LIMIT 36")
            days = one("SELECT substr(date,1,10) k, COUNT(*) c FROM messages WHERE chat IN ({IN}) AND service IS NULL AND date>=? GROUP BY k ORDER BY k", since)
            hours = one("SELECT substr(date,12,2) k, COUNT(*) c FROM messages WHERE chat IN ({IN}) AND service IS NULL GROUP BY k ORDER BY k")
            wdays = one("SELECT strftime('%w', substr(date,1,10)) k, COUNT(*) c FROM messages WHERE chat IN ({IN}) AND service IS NULL GROUP BY k ORDER BY k")
            senders = one("SELECT sender k, COUNT(*) c FROM messages WHERE chat IN ({IN}) AND service IS NULL GROUP BY k ORDER BY c DESC LIMIT 10")
            kinds = one("SELECT kind k, COUNT(*) c, COALESCE(SUM(size),0) s FROM messages WHERE chat IN ({IN}) AND kind IS NOT NULL GROUP BY k ORDER BY c DESC")
        disk = 0
        for x in dirs:
            md = os.path.join(self.chat_path(x), "media")
            if os.path.isdir(md):
                for e in os.scandir(md):
                    if e.is_file():
                        disk += e.stat().st_size
        return {
            "total": tot["c"], "first": tot["a"], "last": tot["b"], "senders": tot["s"], "disk": disk,
            "months": [{"k": r["k"], "c": r["c"]} for r in reversed(months)],
            "days": [{"k": r["k"], "c": r["c"]} for r in days],
            "hours": [{"k": r["k"], "c": r["c"]} for r in hours],
            "weekdays": [{"k": r["k"], "c": r["c"]} for r in wdays],
            "top_senders": [{"k": r["k"] or "Unknown", "c": r["c"]} for r in senders],
            "kinds": [{"k": r["k"], "c": r["c"], "size": r["s"]} for r in kinds],
        }

    def health(self, d):
        self.ensure_index(d)
        p = self.chat_path(d)
        with self.connect() as con:
            rows = con.execute("SELECT id, kind, media FROM messages WHERE chat=? AND kind IS NOT NULL AND service IS NULL", (d,)).fetchall()
            f = con.execute("SELECT n, bad FROM files WHERE chat=?", (d,)).fetchone()
        total = len(rows)
        not_downloaded = missing_file = 0
        refs = set()
        for r in rows:
            if not r["media"]:
                not_downloaded += 1
            elif os.path.isfile(os.path.join(p, r["media"])):
                refs.add(r["media"])
            else:
                missing_file += 1
        orphan_files = orphan_bytes = part_files = 0
        md = os.path.join(p, "media")
        if os.path.isdir(md):
            for e in os.scandir(md):
                if not e.is_file():
                    continue
                if e.name.endswith(".part"):
                    part_files += 1
                elif "media/" + e.name not in refs:
                    orphan_files += 1
                    orphan_bytes += e.stat().st_size
        return {"messages": f["n"] if f else 0, "bad_lines": f["bad"] if f else 0, "media_messages": total,
                "not_downloaded": not_downloaded, "missing_file": missing_file, "orphan_files": orphan_files,
                "orphan_bytes": orphan_bytes, "part_files": part_files}

    def duplicates(self, d):
        md = os.path.join(self.chat_path(d), "media")
        by_size = {}
        if os.path.isdir(md):
            for e in os.scandir(md):
                if e.is_file() and not e.name.endswith(".part"):
                    s = e.stat().st_size
                    if s > 0:
                        by_size.setdefault(s, []).append(e.path)
        groups, wasted = [], 0
        for size, paths in by_size.items():
            if len(paths) < 2:
                continue
            by_hash = {}
            for pth in paths:
                h = hashlib.sha1()
                with open(pth, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                by_hash.setdefault(h.hexdigest(), []).append(os.path.basename(pth))
            for names in by_hash.values():
                if len(names) > 1:
                    groups.append({"size": size, "files": sorted(names)})
                    wasted += size * (len(names) - 1)
        groups.sort(key=lambda g: -g["size"] * len(g["files"]))
        return {"groups": groups[:200], "group_count": len(groups), "wasted": wasted}

    def export(self, d, fmt):
        self.ensure_index(d)
        p = self.chat_path(d)
        meta = self.meta(d)
        if fmt == "csv":
            out = os.path.join(p, "export.csv")
            with self.connect() as con, open(out + ".tmp", "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(["id", "date_utc", "sender", "text", "reply_to", "forwarded_from", "kind", "media", "size", "views", "edited"])
                for r in con.execute("SELECT json FROM messages WHERE chat=? ORDER BY id", (d,)):
                    m = json.loads(r["json"])
                    text = m.get("text") or (m.get("service") and "[" + m["service"] + "]") or m.get("extra") or ""
                    w.writerow([m["id"], m.get("date"), m.get("sender"), text, m.get("reply_to"), m.get("fwd"),
                                m.get("kind"), m.get("media"), m.get("size"), m.get("views"), m.get("edited")])
            os.replace(out + ".tmp", out)
            return "export.csv"
        out = os.path.join(p, "export.html")
        esc = html.escape
        with self.connect() as con, open(out + ".tmp", "w", encoding="utf-8") as f:
            f.write('<!doctype html><html lang="en"><head><meta charset="utf-8"><title>%s</title><style>'
                    'body{font:15px/1.5 system-ui,sans-serif;max-width:760px;margin:2rem auto;padding:0 1rem;color:#15202b}'
                    '.m{border-bottom:1px solid #ddd;padding:8px 0;break-inside:avoid}.w{font-weight:600}.t{color:#667;font-size:.8rem}'
                    '.x{white-space:pre-wrap;overflow-wrap:anywhere}.s{color:#667;text-align:center;font-size:.85rem;padding:6px}'
                    'img,video{max-width:100%%;max-height:360px;display:block;margin:4px 0}'
                    '@media print{video,audio{display:none}}</style></head><body><h1>%s</h1><p class="t">Exported from the archive. Times are UTC.</p>'
                    % (esc(meta["title"]), esc(meta["title"])))
            for r in con.execute("SELECT json FROM messages WHERE chat=? ORDER BY id", (d,)):
                m = json.loads(r["json"])
                if m.get("service"):
                    f.write('<div class="s">%s · %s · %s</div>' % (esc(m.get("date", "")), esc(m.get("sender") or ""), esc(m["service"])))
                    continue
                f.write('<div class="m"><span class="w">%s</span> <span class="t">%s</span>' % (esc(m.get("sender") or "Unknown"), esc(m.get("date", "")) ))
                if m.get("fwd"):
                    f.write('<div class="t">Forwarded from %s</div>' % esc(m["fwd"]))
                rel = m.get("media")
                if rel and os.path.isfile(os.path.join(p, rel)):
                    href = html.escape(rel, quote=True)
                    k = m.get("kind")
                    if k == "photo" or (k == "sticker" and rel.lower().endswith((".webp", ".png"))):
                        f.write('<img src="%s" alt="%s">' % (href, esc(k)))
                    elif k in ("video", "video_note", "gif"):
                        f.write('<video src="%s" controls preload="none"></video>' % href)
                    elif k in ("voice", "audio"):
                        f.write('<audio src="%s" controls preload="none"></audio>' % href)
                    else:
                        f.write('<div><a href="%s">%s</a></div>' % (href, esc(m.get("file_name") or os.path.basename(rel))))
                elif m.get("kind"):
                    f.write('<div class="t">[%s not downloaded]</div>' % esc(m["kind"]))
                if m.get("text"):
                    f.write('<div class="x">%s</div>' % esc(m["text"]))
                if m.get("extra"):
                    f.write('<div class="t">%s</div>' % esc(m["extra"]))
                f.write("</div>\n")
            f.write("</body></html>")
        os.replace(out + ".tmp", out)
        return "export.html"
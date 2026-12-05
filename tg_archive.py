import argparse
import asyncio
import os
import sqlite3

from tgarchive import core


async def main():
    ap = argparse.ArgumentParser(description="Download Telegram groups and personal chats")
    ap.add_argument("--web", action="store_true", help="start the local web interface instead of the command line")
    ap.add_argument("--port", type=int, default=8765, help="port for --web (default 8765)")
    ap.add_argument("--no-browser", action="store_true", help="with --web, do not open the browser automatically")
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
    ap.add_argument("--watch", type=int, nargs="?", const=300, default=0, metavar="SECONDS",
                    help="keep running and check for new messages every SECONDS (default 300, minimum 30)")
    ap.add_argument("--session", default=core.SESSION_NAME,
                    help="session file name (use a different one only if you log in separately)")
    ap.add_argument("--workers", type=int, default=4,
                    help="parallel media downloads (default 4, 1 = one at a time, max 8)")
    args = ap.parse_args()
    args.workers = max(1, min(args.workers, 8))
    args.refresh = max(0, args.refresh)
    args.watch = max(30, args.watch) if args.watch else 0

    if os.name == "nt":
        os.system("")

    try:
        import cryptg
    except ImportError:
        print("Tip: downloads are much faster with cryptg.  pip install cryptg\n")

    if args.web:
        from tgarchive import web
        await web.serve(args.out, args.session, args.port, not args.no_browser)
        return

    api_id, api_hash = core.get_credentials()

    queries = [q.strip() for q in (args.chats or "").split(",") if q.strip()]
    if args.file:
        queries += core.read_list(args.file)
    kinds = core.parse_kinds(args.media)
    max_bytes = int(args.max_file_mb * 1024 * 1024)

    async with core.TelegramClient(args.session, api_id, api_hash) as client:
        chats = [d async for d in client.iter_dialogs() if core.chat_type(d.entity, args.channels)]

        if args.write_list:
            core.write_list(args.write_list, chats, args.channels)
            return

        if args.list or not (args.all or args.all_groups or args.all_users or queries):
            print("Your chats:")
            for d in chats:
                print(f"  {core.chat_type(d.entity, args.channels):<7} {d.id:>16}  {d.name}")
            return

        def pick(dialogs):
            found = []
            for d in dialogs:
                t = core.chat_type(d.entity, args.channels)
                if (args.all or (args.all_groups and t == "group") or (args.all_users and t == "user")
                        or any(str(d.id) == q or q.lower() in d.name.lower() for q in queries)):
                    found.append(d)
            return found

        targets = pick(chats)
        if not targets:
            raise SystemExit("No matching chats. Use --list to see names/IDs.")

        while True:
            for d in targets:
                try:
                    gdir = await core.archive_group(client, d, args.out, kinds, max_bytes, args.limit, args.workers)
                    await core.maintain(client, d, gdir, kinds, max_bytes, args.workers,
                                        args.retry_media, args.refresh, bool(args.refresh))
                except Exception as e:
                    if not args.watch:
                        raise
                    print(f"  {d.name}: {e}; will try again next round")
            if not args.watch:
                break
            print(f"\nWatching: next check in {args.watch}s. Ctrl+C to stop.")
            await asyncio.sleep(args.watch)
            chats = [d async for d in client.iter_dialogs() if core.chat_type(d.entity, args.channels)]
            targets = pick(chats) or targets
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
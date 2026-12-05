# Telegram Archive

Save your Telegram groups, personal chats and channels (messages and media) to a local folder. Use the command line, or the local web interface that downloads, browses, searches and exports everything in your browser.

## Setup

1. Install the dependencies (`cryptg` makes downloads much faster):

   ```
   pip install -r requirements.txt
   ```

2. Get an API ID and hash at https://my.telegram.org under "API development tools".

3. Give them to the script in one of three ways, checked in this order:

   - Environment variables. Linux / macOS:
     ```
     export TG_API_ID=123456
     export TG_API_HASH=abcdef1234567890
     ```
     Windows (PowerShell):
     ```
     $env:TG_API_ID="123456"
     $env:TG_API_HASH="abcdef1234567890"
     ```
   - A `tg_config.json` file next to the script: `{"api_id": 123456, "api_hash": "abcdef1234567890"}`
   - Nothing set: the script asks for them in the terminal the first time and saves them to `tg_config.json`.

The first run asks for your phone number and login code. The login is stored in `tg_archive_session.session`. Keep that file and `tg_config.json` private. Both are in `.gitignore`.

## Web interface

```
python tg_archive.py --web
```

This starts a small server that only your own computer can reach, prints a link, and opens it in your browser. Press Ctrl+C in the terminal to stop it. It needs no extra packages.

- **Download:** enter your API ID and hash once, log in with phone, code and two-step password, tick the chats you want, choose media types, size limit, parallel downloads and options, and press Download. You get live progress per chat and per file, pause and resume, cancel, and a log. Errors and Telegram's rate limits show up in the log instead of looking like a freeze.
- **Archive:** the viewer, built in. Messages load a page at a time, so even very large chats open fast. It has albums, replies, link previews, chat photos, pinned messages, media and links, jump to date, and light and dark themes. It works without being logged in to Telegram.
- **Search:** fast full-text search over every archived chat, from a SQLite index that is built and updated automatically.
- **Stats:** messages per month and day, busiest hours and weekdays, top senders, media by type, and disk use.
- **Tools:** check that every file is present and download the missing ones, find duplicate files, export a chat to HTML or CSV, and turn on automatic sync on a schedule.
- **Delete:** the Delete button in the chat header (and in Tools) removes one chat's local archive, after you type the chat's name. Your Telegram chat is not touched. A chat that is being downloaded cannot be deleted until you cancel it.

Options: `--port 9000` to change the port (default 8765), `--no-browser` to not open the browser, `--out folder` to choose the archive folder.

Safety:

- The server listens on `127.0.0.1` only. The link contains a random token that changes every time you start it. It is turned into a cookie, and every request must carry it, so other websites open in your browser cannot use the server.
- The API hash and session stay on disk. They are never sent to the page.
- Only files inside the archive's media folders, chat photos and exports are served, and files that could run scripts are sent as downloads.
- Do not run the command-line script at the same time as `--web`. They share one Telegram session file.

## Command line

List your chats with their IDs:

```
python tg_archive.py --list
```

Write all your chats to a list file, then delete the lines you do not want:

```
python tg_archive.py --write-list chats.txt
python tg_archive.py --file chats.txt
```

Download:

```
python tg_archive.py --all
python tg_archive.py --all-groups
python tg_archive.py --all-users
python tg_archive.py --chats=-1001111111111,123456789,Maya
python tg_archive.py --file chats.txt
```

Use `--chats=...` with an equals sign. Group IDs start with `-`, and without the `=` they are read as options.

Options can be combined. `--chats` and `--file` add to each other and to `--all*`.

| Option | Meaning |
| --- | --- |
| `--list` | Show your chats and exit |
| `--write-list` | Write your chats to a list file (`ID  # name` per line, split into sections) and exit |
| `--channels` | Also include broadcast channels in `--list`, `--all` and name matching |
| `--all` | Every group and personal chat |
| `--all-groups` | Every group |
| `--all-users` | Every personal chat |
| `--chats` | Comma-separated IDs or part of a name |
| `--file`, `-f` | Text file with one ID or name per line |
| `--out` | Output folder (default `archive`) |
| `--limit` | Maximum new messages per chat in this run |
| `--media` | `all`, `none`, or a list of kinds (see below) |
| `--max-file-mb` | Skip non-photo files larger than this (0 = no limit) |
| `--retry-media` | Download media that failed, was skipped by `--media` or `--max-file-mb`, or is missing |
| `--refresh` | Re-check messages from the last N days for edits, reactions, views, albums and link previews |
| `--watch` | Keep running and check for new messages every N seconds (default 300, minimum 30) |
| `--workers` | Parallel downloads, 1 to 8 (default 4) |
| `--session` | Session file name |

Media kinds: `photo`, `video`, `video_note`, `gif`, `voice`, `audio`, `sticker`, `file`.

Example: `python tg_archive.py --all --media photo,video --max-file-mb 100 --workers 6`

## Retrying and refreshing

- `--retry-media` goes through the saved messages and downloads every file that is not on disk but should be, using the current `--media` and `--max-file-mb` values. After a failed run, or after raising the size limit, run the same command with `--retry-media`.
- `--refresh 30` re-checks the last 30 days and updates text, edits, reactions and views. Use `--refresh 36500` to re-check everything once. This is also how an archive made with an older version gets album grouping and link previews.
- Both can be combined with a normal download. Neither changes the resume point.

## Keeping a chat mirrored

```
python tg_archive.py --all --watch
python tg_archive.py --chats=Maya --watch 60 --refresh 3
```

`--watch` runs the same download again every N seconds, so new messages and their media are saved soon after they arrive. Add `--refresh 3` to also pick up recent edits and reactions. If a check fails, for example because the internet dropped, it prints the error and tries again next round. New chats that match `--all` are picked up automatically. Press Ctrl+C to stop; progress is saved. Do not run `--web` at the same time.

## Chat list file

Put the chats you want in a text file, one ID or name per line, and pass it with `--file`.

```
# chat
Maya
123456789

# group
-1001111111111
Family Group
```

- Lines starting with `#` are ignored, and so are blank lines. Everything works without comments.
- A name matches any chat whose title contains it, ignoring case.
- Copy `chats.example.txt` to `chats.txt` and edit it. `chats.txt` is listed in `.gitignore` so your chat list stays private.

## Viewing the archive without the web interface

You can also use the plain offline viewer: open `index.html` in a browser, click **Open archive folder**, and choose the output folder (`archive` by default), the one that holds a subfolder per chat. Everything is read inside the browser and nothing is uploaded.

The viewer shows photo albums as one message, link previews and chat photos. It has chat filtering, search in one chat or all chats, a media and links panel, pinned messages, jump to date, reply jumping, and a light/dark theme.

## Output layout

```
archive/
  <chat>_<id>/
    meta.json        title, id, type (group or user)
    pins.json        IDs of currently pinned messages
    avatar.jpg       chat or profile photo, if there is one
    messages.jsonl   one JSON message per line
    state.json       resume point
    media/           downloaded files
    export.html      created by Tools, Export (also export.csv)
  index.sqlite       search and paging index, rebuilt automatically
  webui.json         web interface settings (automatic sync)
```

The index can be deleted at any time. `messages.jsonl` is the real data.

## Notes

- Re-running only fetches new messages. If a run is interrupted, run it again to continue. Unfinished files are never treated as complete.
- Run only one copy of the script at a time, including `--web`, because they share the session file. To download several chats from the command line, put them all in one command or in one list file.
- Automatic sync runs only while `--web` is running and you are logged in.
- PDF export is not built in. Open the HTML export and use your browser's Print, then Save as PDF.
- Edits to old messages are picked up only by `--refresh`. The text before each edit that a refresh sees is kept, and the viewer shows it under "edited".
- Forum topic IDs are saved in `messages.jsonl`, but the viewer does not show topics yet.
- Deleted messages stay in the archive. A `--refresh` marks messages from its time window that no longer exist on Telegram as "deleted on Telegram" in the viewer. Messages deleted before they were ever downloaded cannot be recovered.
- Bots are never included. Channels are included only with `--channels`.
- Duplicate files are reported, never deleted.
- Never share or commit `*.session` files. They give full access to your Telegram account.

## Project files

```
tg_archive.py        command line and --web entry point
tgarchive/core.py    downloading, retry, refresh, list files
tgarchive/index.py   SQLite index, search, stats, health, export
tgarchive/web.py     local server, login, queue, scheduler
tgarchive/ui.html    the web interface
index.html           plain offline viewer (folder picker)
```
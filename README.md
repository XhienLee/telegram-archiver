# Telegram Archive

Save your Telegram groups and personal chats (messages and media) to a local folder, then browse them offline in a browser with `index.html`.

## Setup

1. Install the dependency (and `cryptg` for much faster downloads):

   ```
   pip install telethon cryptg
   ```

2. Get an API ID and hash at https://my.telegram.org under "API development tools".

3. Set them as environment variables.

   Linux / macOS:
   ```
   export TG_API_ID=123456
   export TG_API_HASH=abcdef1234567890
   ```

   Windows (PowerShell):
   ```
   $env:TG_API_ID="123456"
   $env:TG_API_HASH="abcdef1234567890"
   ```

The first run asks for your phone number and login code. The login is stored in `tg_archive_session.session`. Keep that file private.

## Usage

List your chats with their IDs:

```
python telegram_downloader.py --list
```

Download:

```
python telegram_downloader.py --all
python telegram_downloader.py --all-groups
python telegram_downloader.py --all-users
python telegram_downloader.py --chats=-1001111111111,123456789,Maya
python telegram_downloader.py --file chats.txt
```

Use `--chats=...` with an equals sign. Group IDs start with `-`, and without the `=` they are read as options.

Options can be combined. `--chats` and `--file` add to each other and to `--all*`.

| Option | Meaning |
| --- | --- |
| `--list` | Show your chats and exit |
| `--all` | Every group and personal chat |
| `--all-groups` | Every group |
| `--all-users` | Every personal chat |
| `--chats` | Comma-separated IDs or part of a name |
| `--file`, `-f` | Text file with one ID or name per line |
| `--out` | Output folder (default `archive`) |
| `--limit` | Maximum new messages per chat in this run |
| `--media` | `all`, `none`, or a list of kinds (see below) |
| `--max-file-mb` | Skip non-photo files larger than this (0 = no limit) |
| `--workers` | Parallel downloads, 1 to 8 (default 4) |
| `--session` | Session file name |

Media kinds: `photo`, `video`, `video_note`, `gif`, `voice`, `audio`, `sticker`, `file`.

Example: `python telegram_downloader.py --all --media photo,video --max-file-mb 100 --workers 6`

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

## Viewing the archive

Open `index.html` in a browser, click **Open archive folder**, and choose the output folder (`archive` by default), the one that holds a subfolder per chat. Everything is read inside the browser and nothing is uploaded.

The viewer has chat filtering, search in one chat or all chats, a media and links panel, pinned messages, jump to date, reply jumping, and a light/dark theme.

## Output layout

```
archive/
  <chat>_<id>/
    meta.json        title, id, type (group or user)
    pins.json        IDs of currently pinned messages
    messages.jsonl   one JSON message per line
    state.json       resume point
    media/           downloaded files
```

## Notes

- Re-running only fetches new messages. If a run is interrupted, run it again to continue. Unfinished files are never treated as complete.
- Run only one copy of the script at a time, because they share the session file. To download several chats, put them all in one command or in one list file.
- Edits made to old messages after they were archived are not updated.
- Bots and channels are not included, only groups and personal chats.
- Never share or commit `*.session` files. They give full access to your Telegram account.
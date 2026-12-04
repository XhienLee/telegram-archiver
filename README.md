# Telegram Archive

Save your Telegram groups and personal chats (messages and media) to a local folder, then browse them offline in a browser with `index.html`.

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

## Usage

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
| `--workers` | Parallel downloads, 1 to 8 (default 4) |
| `--session` | Session file name |

Media kinds: `photo`, `video`, `video_note`, `gif`, `voice`, `audio`, `sticker`, `file`.

Example: `python tg_archive.py --all --media photo,video --max-file-mb 100 --workers 6`

## Retrying and refreshing

- `--retry-media` goes through the saved messages and downloads every file that is not on disk but should be, using the current `--media` and `--max-file-mb` values. After a failed run, or after raising the size limit, run the same command with `--retry-media`.
- `--refresh 30` re-checks the last 30 days and updates text, edits, reactions and views. Use `--refresh 36500` to re-check everything once. This is also how an archive made with an older version gets album grouping and link previews.
- Both can be combined with a normal download. Neither changes the resume point.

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
```

## Notes

- Re-running only fetches new messages. If a run is interrupted, run it again to continue. Unfinished files are never treated as complete.
- Run only one copy of the script at a time, because they share the session file. To download several chats, put them all in one command or in one list file.
- Edits to old messages are picked up only by `--refresh`.
- Forum topic IDs are saved in `messages.jsonl`, but the viewer does not show topics yet.
- Deleted messages stay in the archive.
- Bots are never included. Channels are included only with `--channels`.
- Never share or commit `*.session` files. They give full access to your Telegram account.

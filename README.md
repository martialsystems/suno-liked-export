# suno-liked-export

Personal backup of **your own** liked Suno clips as flat MP3s. Login once in Camoufox, probe the like list, download with resume, verify by clip id.

Not affiliated with Suno. Not SunoSync. Not the stock `suno-agent-toolkit` folder-per-song layout.

Suno workspaces are optional folders. If you never created one, everything lives in **Main**. This tool treats that as the normal case.

## How to decide the source

| What you have | What to run |
|---------------|-------------|
| Never created a workspace (library is just Main) | `python suno_liked.py probe` |
| One named workspace you want | `python suno_liked.py probe --workspace WID` |
| Several named workspaces | `probe` with no flag lists them; then re-run with `--workspace` |
| Named workspace missing from `/api/project/me` | Pass the URL: `--workspace 'https://suno.com/me?wid=YOUR_ID'` |
| You want the tool to watch the browser until you open a workspace | `python suno_liked.py probe --wait-workspace` |

`--workspace` accepts:

- a workspace UUID
- a full `https://suno.com/me?wid=YOUR_ID` URL
- a `https://suno.com/project/YOUR_ID` URL

`--compare-feed` samples account-wide `/api/feed/v2?is_liked=true`. Use it as a count check only. It is not the download source when you passed a named workspace.

## Install (once)

Needs **Python 3.11 or 3.12**. System 3.9 is too old. Camoufox does not like 3.14.

macOS with Homebrew:

```bash
brew install python@3.12
git clone https://github.com/martialsystems/suno-liked-export.git
cd suno-liked-export
/opt/homebrew/bin/python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m camoufox fetch
```

`python -m camoufox fetch` downloads the Camoufox browser. That is required for login.

## How to: first login and like list

```bash
source .venv/bin/activate
cd suno-liked-export
python suno_liked.py probe
```

1. A Camoufox window opens. Log in to suno.com (Google/Discord/email).
2. Keep **that terminal** open. Do not start a second `probe`.
3. After login you should see `page N: +20 total=…`. Those numbers are the like list, not MP3s.
4. Probe writes `state/liked-manifest.json` and stops. No audio yet.

If you never made a workspace, the log will say it is using **main library likes**. That is correct.

Later probes can add `--headless` once `.profile/` already has the session.

### Named workspace

In the Suno UI, open the workspace. The address bar usually has `?wid=`. Then:

```bash
python suno_liked.py probe --workspace 'https://suno.com/me?wid=PASTE-THE-ID'
```

If `probe` with no flag prints several workspaces, copy the id of the one you want (the one with the clip count you expect, often ~thousands) and pass `--workspace` that id.

Likes are **per the API filter** on that workspace, not “every clip in the 17k library.”

## How to: download

Default destination is `./Liked` in the current directory. Point it at a drive if you want the files there.

This machine’s flash drive:

```bash
python suno_liked.py download --max 10 --library "/Volumes/Suno MP3/Liked"
python suno_liked.py download --library "/Volumes/Suno MP3/Liked"
```

Anywhere else:

```bash
python suno_liked.py download --max 10 --library ~/Music/SunoLiked
python suno_liked.py download --library ~/Music/SunoLiked
```

`--max 10` is the dry run. A second `--max 10` should download nothing if the first ten are already on disk.

`--delay` is seconds between files (default **3**). `1` is faster. `0` is harder on Suno’s CDN. Sequential only: do not run two downloaders.

Stop: `Ctrl+C`, or `kill` the `suno_liked.py download` PID. Progress is saved after each file.

Resume: run the same `download` command again. It skips clip ids already on disk.

```bash
pgrep -lf suno_liked.py
# kill <pid>
```

## How to: verify

```bash
python suno_liked.py verify --library "/Volumes/Suno MP3/Liked"
```

Compares `state/liked-manifest.json` to MP3s in the library. You want `missing=0` and `tiny=0`. Extra files that are not in the manifest are reported, not deleted.

## Layout

On the Mac (gitignored):

```
suno-liked-export/
  .profile/                 login session
  state/liked-manifest.json like list
  state/progress.json       download resume map
```

On disk:

```
Liked/
  Some Title-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.mp3
  _manifest.json
```

Names strip `<>:"/\|?*`, drop trailing dots and spaces (FAT32-safe), and keep the full clip UUID. Verify does not parse titles.

No per-song folders. No sidecar `.txt` / `.jpg`. Title, artist, and cover go in ID3 (`--no-id3` to skip tags).

## Flags

**Global**

| Flag | Meaning |
|------|---------|
| `--library DIR` | MP3 destination (default `./Liked`) |
| `--state DIR` | manifest / progress (default `./state`) |
| `--profile DIR` | Camoufox profile (default `./.profile`) |
| `--headless` | no browser window (after first login) |

**probe**

| Flag | Meaning |
|------|---------|
| `--workspace WID_OR_URL` | named workspace; omit for Main |
| `--expected N` | expected like count for the gap check (default 3500) |
| `--fresh` | ignore a half-finished probe checkpoint |
| `--compare-feed` | sample account-wide feed likes |
| `--wait-workspace` | keep the browser open until a `wid` appears |

**download**

| Flag | Meaning |
|------|---------|
| `--max N` | only the first N manifest rows (dry run: 10) |
| `--delay SEC` | pause between files (default 3) |
| `--no-id3` | skip tags |
| `--refresh-urls` | open Camoufox if a CDN URL fails |

## Troubleshooting

- **Window closes, no page counts:** you started a second probe, or an old version exited when `/api/project/me` was empty. Use this repo. One terminal. Main-library likes do not need a workspace.
- **Google login loop:** finish login in Camoufox. A Clerk handshake token is not enough; the tab must be back on `suno.com`.
- **`A probe is already running`:** do not rerun. Watch the first terminal. If that process is dead, delete `state/probe.pid`.
- **Count short of the UI (for example 3321 vs 3500):** the feed stopped with `has_more=false`. The UI number can include likes the list API does not return. Download what is in the manifest.
- **`http_429` / `http_403` in the download log:** raise `--delay` (try 3 or 5) and resume.
- **Flash drive not found:** `--library` parent must exist. Plug the stick in first.
- **FAT32:** fine for MP3s. Do not put `state/` or `.profile/` on the stick.

## Tests

```bash
source .venv/bin/activate
python -m unittest discover -s tests -v
```

## Disclaimer

For personal backup of content from **your** Suno account. Unofficial. Suno can change or rate-limit these endpoints. Do not point this at someone else’s library.

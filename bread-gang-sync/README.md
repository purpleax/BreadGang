# Bread Gang Plus → Plex sync

A small Docker container that periodically logs in to Bread Gang Plus, finds
every Dropbox link on the members-only `/uncut` page, downloads any episode it
has not seen before into a Plex-friendly TV-show folder on your NAS, and goes
back to sleep.

```
MEDIA_PATH/
└── Bread Gang Uncut/
    └── Season 01/
        ├── Bread Gang Uncut - s01e01 - Rio $1000 a day PATREON.mp4
        ├── ...
        ├── Bread Gang Uncut - s01e27 - $1000 a Day in Mykonos.mp4
        └── Bread Gang Uncut - s01e32 - Juzzy's Bachelor Party in Medellin.mp4
```

How it works:

1. Headless Chromium (Playwright) opens the page. If the Wix login dialog
   appears it logs in with your email/password and saves the session, so later
   runs normally skip the login.
2. The `/uncut` page is a blog feed: one post per episode. Each post links to
   a Dropbox *folder* that holds the episode's video. New posts are opened to
   read that link; posts already read are remembered in `state/state.json`
   and not opened again.
3. Each folder it has not fully handled yet is opened as a public Dropbox page
   (no Dropbox account needed) to list the video files inside, including
   subfolders. Empty folders (a post published before the video was uploaded)
   are checked again on every run.
4. Each new file is downloaded straight from Dropbox in 32 MB pieces over 8
   connections at once, because Dropbox caps each single connection at about
   10 MB/s. Finished pieces are recorded next to the `.part` file, so an
   interrupted download resumes where it stopped. A download is refused up
   front if the disk doesn't have room for it.
5. The episode title is the post title. A folder holding many videos (the
   "The Archives" post) yields one episode per file, titled by file name.
   Episodes are numbered oldest post first.

Timing: the first run reads every post, which takes a few minutes. After that
a run only reads the feed and any new posts, typically under two minutes
before downloading starts.

## Setup

Requirements: Docker + Docker Compose on the NAS (Container Manager on
Synology, Docker on Unraid/QNAP/TrueNAS, or any Linux box that can reach the
NAS share).

1. Copy this folder to the NAS, e.g. `/volume1/docker/bread-gang-sync`.
2. Create the config:

   ```bash
   cp .env.example .env
   ```

   Edit `.env` and set at least `SITE_EMAIL`, `SITE_PASSWORD` and
   `MEDIA_PATH` (the folder your Plex TV library points at). Set `PUID`/`PGID`
   to the user that owns your media files (`id -u`, `id -g` over SSH).
3. Do a dry run first so you can see what it finds without downloading:

   ```bash
   docker compose build
   DRY_RUN=1 DEBUG_DUMP=1 RUN_ONCE=1 docker compose run --rm bread-gang-sync
   ```

   The log lists every link it found and the file name each would get.
   `state/debug/` gets the rendered HTML, a full-page screenshot and a
   `*.found.json` of the links, which is what to look at if the list is empty
   or the titles look wrong.
4. If the list looks right, start it for real:

   ```bash
   docker compose up -d
   ```

   The first run backfills everything. Episode numbers are assigned oldest
   first (the site lists newest first; flip `PAGE_ORDER` if that is wrong).
   Later runs only download new links. Use `MAX_DOWNLOADS_PER_RUN` if you want
   to pace the initial backfill.
5. Watch it:

   ```bash
   docker compose logs -f
   ```

## Plex

Create a **TV Shows** library pointed at `MEDIA_PATH` and, under Advanced,
set the agent to **Personal Media Shows**. That agent takes the show, season
and episode title from the file name, which is what you want for content that
is not in TheTVDB. If you already have a TV library using the normal agent,
add the folder as a separate library instead, otherwise Plex will try (and
fail) to match "Bread Gang Uncut" online.

Plex notices new files on its own if "Scan my library automatically" is on;
otherwise set a periodic scan or trigger one after the container's interval.

Naming options (`NAMING` in `.env`):

- `sequential` (default): `Show - s01e07 - Title.mp4`, numbered by post
  publish date on the initial backfill, then in order of appearance.
- `date`: `Show - 2026-10-28 - Title.mp4` in a `Season 2026` folder, using
  the post's publish date. Not recommended here: the archive post holds many
  videos under one date, and Plex merges same-date files into one episode.

## Cookie login (Google / Facebook accounts)

Only email/password login is automated. If your Bread Gang Plus account signs
in through Google or Facebook:

1. In your desktop browser, log in to breadgangplus.com.au.
2. Export cookies for that site in Netscape `cookies.txt` format (for example
   with the "Get cookies.txt LOCALLY" extension).
3. Save it as `state/cookies.txt`. Leave `SITE_EMAIL`/`SITE_PASSWORD` empty.

The container imports the cookies on its first run and keeps the session in
`state/storage.json` after that. If the session eventually expires, delete
`state/storage.json`, export a fresh `cookies.txt`, and restart.

## Troubleshooting

- **"Login did not complete"**: wrong credentials, or Wix showed a captcha.
  Run once with `DEBUG_DUMP=1` and look at the screenshot in `state/debug/`.
  Cookie login (above) sidesteps the login form entirely.
- **"Redirected to /paywall"**: the account has no active plan.
- **Found 0 links**: check `state/debug/*.found.json` and the HTML dump. The
  links may be on a sub-page the follower does not recognise; the pattern it
  follows is `FOLLOW_PATH_RE` near the top of `sync.py`, or set
  `START_URL` to the page that actually holds the links.
- **Dropbox returned a web page instead of a file**: the share link was
  removed or password-protected.
- **"Dropbox folder is empty"**: the post went up before the video did. The
  folder is re-checked every run, so nothing to do.
- **A folder lists 0 files but you can see one on Dropbox**: its extension is
  not in `VIDEO_EXTS`; add it in `.env`.
- **Files owned by root on the NAS**: set `PUID`/`PGID` in `.env`.
- **Wrong titles or numbering**: edit `state/state.json` (it is plain JSON),
  rename the file on disk to match, and Plex will pick up the change.
- **Re-download everything**: stop the container, delete `state/state.json`,
  start it again.
- **A post was edited and now has a different Dropbox link**: run once with
  `RESCAN_POSTS=1` to re-read every post.
- **Downloads slower than expected**: Dropbox caps each connection, so raise
  `DOWNLOAD_CONNECTIONS` (e.g. 12). If the NAS struggles, lower it.
- **"not enough disk space"**: free up space on the media share; the download
  is retried on the next run.

## A note on terms of use

This downloads content you already pay for, for your own viewing. Most
membership sites' terms technically forbid downloading, so keep the files
private and do not share them.

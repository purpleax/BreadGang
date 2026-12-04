# Bread Gang Plus sync

A Docker container with a small web UI that logs in to Bread Gang Plus, finds
every episode on the members-only `/uncut` page, and downloads them from
Dropbox or YouTube into one folder on your NAS:

```
DOWNLOAD_PATH/
├── 2024-11-30-Bread Gang Uncut - $20 vs $1000 Bangkok UNCUT.mp4
├── 2025-02-10-Bread Gang Uncut - Bali Giveaway #2 results! + $3500 giveaway!.mp4
├── ...
└── 2026-10-25-Bread Gang Uncut - JUZZYS MEDELLIN BACHELOR PARTY!.mp4
```

The date is when the video was added to Dropbox, as Dropbox shows it under
"Modified", in your time zone (`TZ`). The Archives post and the "Hall of Fame"
reposts went up long after their videos, so their post dates would be wrong.
For new episodes the two dates match. A YouTube video gets the date it went
up on YouTube. Settings can switch to the post date, and the name pattern can
be changed there too.

## The web UI

Open `http://<nas-address>:8080`.

- **Episodes**: every video of every post, in the order of the site's feed
  (newest post first), with its status: New, Queued, Downloading, Downloaded,
  Skipped, Duplicate, Already downloaded, Failed, or File missing. Tick episodes and press **Download**, or **Skip** the ones you
  never want, so automatic downloads leave them alone. **Reset** makes a
  downloaded episode look never downloaded. You can keep its file, which a
  later download replaces, or delete it. **Check now** looks at
  the site straight away; **Stop** halts the current download, keeping what
  has arrived so it resumes later.
- **Settings**: login, schedule, file naming and download options. Changes
  apply from the next check or download. Changing the file name pattern,
  show name or subfolder renames the files already downloaded to match.
- **Activity**: the live log.

Schedule options: check every few hours, or at set times each day in your
time zone, or only when you press Check now. With **Download new episodes
automatically** off, checks only add new episodes to the list for you to
pick from.

## How it works

1. Headless Chromium (Playwright) opens the page. If the Wix login dialog
   appears it logs in with your email/password and saves the session, so later
   checks normally skip the login.
2. The `/uncut` page is a blog feed with one post per episode. A post links
   to a Dropbox folder holding the video, straight to a Dropbox file, to a
   YouTube video, or to a YouTube playlist. Each post is opened to read its
   links and remembered in `state/state.json`. A post is read again on every
   check for its first two weeks, because some are edited after they go up
   (the "Around the World in 30 Days" post gets a new link each day). After
   that it is left alone.
3. Each Dropbox folder not fully handled yet is opened as a public Dropbox page
   (no Dropbox account needed) to list the videos inside, scrolling long
   folders and going into nested folders. "The Archives" post is one folder
   holding 45 older episodes, each in its own subfolder. Those are titled by
   their subfolder name. Once every video in a folder is downloaded, skipped
   or a duplicate, later checks don't open that folder again.
4. A new video is downloaded straight from Dropbox in 32 MB pieces over 8
   connections, because Dropbox caps each connection at about 10 MB/s.
   Finished pieces are recorded next to the `.part` file, so a stopped or
   interrupted download resumes. A download is refused up front if the disk
   lacks room.
5. **Duplicates**: when two posts lead to the same video (the same Dropbox
   link, or a file with the same name, date and size), each post still gets
   its own entry in the list, but only one is downloaded. For example, "Hall
   of Fame: Bangkok" links a video that is also in The Archives. The earlier
   post's entry is the one downloaded. The later one shows as Already
   downloaded (or Duplicate until then), under the Skipped filter, and can
   still be downloaded by hand.
6. **YouTube**: a YouTube playlist is listed again on every check, and each
   video in it becomes an episode named after its YouTube title. Videos are
   downloaded with yt-dlp at the best quality YouTube offers and saved as
   `.mkv`. A link to a single video that is also in a playlist is downloaded
   once.
7. **Zips**: Dropbox hands out a folder as a zip, and some posts link zip
   files. Any download that turns out to be a zip, whether by name, by type,
   or by its first bytes, is unzipped. Its video is saved under the episode's
   name, and the zip is deleted. A zip holding several videos becomes
   `... - pt1.mp4`, `... - pt2.mp4`. A zip with no video in it is left in
   place and reported as Failed.

## Setup

Requirements: Docker + Docker Compose on the NAS (Container Manager on
Synology, Docker on Unraid/QNAP/TrueNAS, or any Linux box that can reach the
NAS share).

1. Copy this folder to the NAS, e.g. `/volume1/docker/bread-gang-sync`.
2. Create the config:

   ```bash
   cp .env.example .env
   ```

   In `.env`, set `DOWNLOAD_PATH` to the folder the episodes should go in, and
   set `WEB_PASSWORD`, because the web UI can see your site login. The rest
   can be set in the web UI.
3. Start it:

   ```bash
   docker compose up -d --build
   ```

4. Open `http://<nas-address>:8080`, fill in Settings, and press
   **Check now**. With automatic downloads on, the first check queues the
   whole back catalog: about 60 episodes of 5 to 12 GB each, several hundred GB in all. To pick episodes
   yourself, turn automatic downloads off first, or set **Most downloads per
   check** to pace it.

Settings live in `state/settings.json`, which the UI writes and which is
readable only by its owner. Values there override `.env`. `DOWNLOAD_PATH`,
`WEB_PORT` and `WEB_PASSWORD` stay in `.env`, because Docker reads them when
the container starts.

To change where files go, edit `DOWNLOAD_PATH` and run
`docker compose up -d` again. Move the existing files across yourself.

## Plex

Plex's **TV Shows** libraries expect the show name first and a season folder,
so date-first files in one folder won't match there. Two options:

- Add the folder as an **Other Videos** library, which lists each file by its
  name. This fits the default naming.
- Use a TV Shows library with the **Personal Media Shows** agent, and set the
  file name pattern to `{show} - {date} - {title}` with Subfolder set to
  `Bread Gang Uncut`. Plex then reads each file as a date-based episode.

## Command-line runs

For testing without the UI, one check plus downloads, then exit:

```bash
RUN_ONCE=1 docker compose run --rm bread-gang-sync
```

To list what would be downloaded without downloading or saving anything:

```bash
DRY_RUN=1 RUN_ONCE=1 docker compose run --rm bread-gang-sync
```

## Cookie login (Google / Facebook accounts)

Only email/password login is automated. If your Bread Gang Plus account signs
in through Google or Facebook:

1. In your desktop browser, log in to breadgangplus.com.au.
2. Export cookies for that site in Netscape `cookies.txt` format (for example
   with the "Get cookies.txt LOCALLY" extension).
3. Save it as `state/cookies.txt` and leave the email/password empty.

The cookies are imported on the next check, and the session is kept in
`state/storage.json` after that. If the session eventually expires, delete
`state/storage.json`, export a fresh `cookies.txt`, and check again.

## Troubleshooting

- **"Login did not complete"**: wrong credentials, or Wix showed a captcha.
  Turn on **Save page dumps** in Settings, check again, and look at the
  screenshot in `state/debug/`. Cookie login (above) skips the form entirely.
- **"Redirected to /paywall"**: the account has no active plan.
- **An episode is missing**: turn on **Re-read every post** and **Re-open
  finished Dropbox folders**, check again, then turn them back off.
- **YouTube downloads fail** while Dropbox ones work: YouTube changes often
  and yt-dlp has to keep up. Rebuild to get the newest yt-dlp:
  `docker compose build --no-cache && docker compose up -d`.
- **"Dropbox folder is empty"** in Activity: the post went up before the
  video did. It's checked again every time.
- **A folder has a video in a format that isn't picked up**: add its
  extension to **Video file types**.
- **Files owned by root on the NAS**: set the owner user and group IDs in
  Settings.
- **Downloads slower than expected**: raise **Connections per download**,
  e.g. to 12. If the NAS struggles, lower it.
- **"not enough disk space"**: free up space; the episode shows as Failed and
  can be downloaded again from the list. A zip needs room for itself and its
  video until it's unzipped.
- **File missing**: the downloaded file was moved or deleted. Tick it and
  press Download to fetch it again.
- **Dates a day out**: set `TZ` (Settings → Time zone) to where you are.
  Dropbox stores the time in UTC, and the date depends on the time zone.

## A note on terms of use

This downloads content you already pay for, for your own viewing. Most
membership sites' terms technically forbid downloading, so keep the files
private and do not share them.

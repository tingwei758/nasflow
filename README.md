# nasflow

nasflow watches qBittorrent for finished downloads, works out what each one is
(using its own parser and TMDB), and **hardlinks** it into a staging folder
already named the way Plex expects:

```
staging/Movies/飞驰人生 (2019)/飞驰人生 (2019).mkv
staging/TV Shows/黑镜 (2011)/Season 6/黑镜 - S06E01.mkv
```

When nasflow isn't sure, it stops and asks you on a board instead of guessing.
You then move finished folders into your library yourself, in File Station.

Hardlinks take no extra space and appear instantly. qBittorrent keeps seeding
the originals, which nasflow never renames, moves, or modifies.

## The board

Open `http://192.168.4.126:9987` (the address and port in `docker-compose.yml`).

| Column | Meaning |
|---|---|
| Downloaded | qBittorrent finished it; nasflow hasn't looked yet |
| Identifying | nasflow is looking it up |
| Needs you | nasflow stopped. Click **Choose…** to see why, pick the right match (or search), check the exact paths it will create, then **Confirm & link**, or mark it **Not media** |
| Ready to move | linked into staging, waiting for you to move it |

A torrent nasflow hasn't decided about yet — most often the backlog it meets
on its first run — has no column here at all; it's parked as **Awaiting
decision** on the Torrents page below until you send or skip it.

A card leaves the board once its folder is gone from staging, so there is
nothing to mark as done.

## The Torrents page

A link next to **Board** opens **Torrents**: every torrent nasflow knows
about, searchable, with four tabs — **Awaiting decision**, **Filed**,
**Skipped**, **All**. A row that's in flight on the board (Downloaded,
Identifying, Needs you, Ready to move) only shows up under **All**; the other
three tabs are for torrents that have left the board. The board's nav link
carries a count whenever something is awaiting a decision.

Each row shows the release name, a movie/TV guess, size, file count, when it
finished, and its status. A torrent with no video file in it — an `.iso`, say,
or a folder of PDFs — shows `—` for the guess and `0 B` / `0` for size and
count: nasflow read it and found nothing to file. A row nasflow couldn't read
at all, because its folder has moved or gone, shows `—` for all three. Either
way, that's your signal to skip it.

Select rows (or tick **Select all N matching**, which covers every row the tab
and the filter box match, not only the ones you've scrolled past) and either
**Send** or **Skip**:

- **Send** puts a row through identify-and-link on the next poll, same as a
  download finishing normally. It works from almost any state, including one
  already **Filed** — if you change your mind about a title, send it again.
  Sending forgets the old answer first, so nasflow asks again rather than
  silently re-filing to the same place. If you pick the same title again it
  re-files to the same folder, no conflict; if you pick a different one, the
  old copy is left wherever you last left it — still in staging if you hadn't
  moved it yet, already in the library if you had — for you to delete
  yourself. nasflow can't see your library, so it can't warn you that a
  duplicate might already be there. Sending a large batch is identified one
  at a time by the regular poll loop, so it takes a while and the board fills
  up gradually.
- **Skip** settles a row as not wanted, now or later. It's refused for a row
  that's **Ready to move**: its hardlinks are already in staging, and
  skipping it would abandon a folder nothing else tracks. Move it, or send it
  again instead.

Either way, the decision is asked once and never again: restarting nasflow
does not re-ask about a row you've already sent or skipped. The page doesn't
refresh itself — that would wipe out a half-made selection — so use the
**Refresh** button to see new arrivals; every action reloads the page for you.

## The lights

Along the top of the board is one light per thing nasflow depends on:
qBittorrent, TMDB, the staging folder, the database, and nasflow's own polling.
Green means the last check worked, grey means it hasn't run yet, and red shows
the reason beside it — "login rejected: check qb_password" rather than a number
to look up. nasflow can be running perfectly and filing nothing when one of
these is broken, which is what the lights are for.

qBittorrent, staging, the database, and polling are re-checked every 5 minutes;
TMDB every 15, to be polite to someone else's API. The staging light also turns
red when free space drops below `health_min_free_gb` (20 GB by default). The
checks only report: nothing nasflow does depends on what they find.

On a first run the polling light can go red for a while and then clear on its
own: parking a few hundred torrents means walking a few hundred folders before
that first poll finishes, and the light goes red when no poll has finished in
the last few minutes.

Some things to expect:

- **The board starts empty, but the backlog isn't skipped.** The first time
  nasflow reaches qBittorrent, it parks every already-finished torrent as
  **awaiting a decision** on the Torrents page below, filing nothing and
  skipping nothing on its own. You decide each one from there. Downloads that
  finish while nasflow is running go straight into identify-and-link as
  normal; this first pass is only for torrents nasflow meets already
  finished with no history. If qBittorrent is still checking or moving its
  torrents (as it does after a restart), nasflow waits for it to finish
  first. If that first pass is cut short — a reboot, a `docker restart` — the
  next start picks it up where it stopped, leaving every row it had already
  parked or you had already decided alone. A database that already has items
  in it is left exactly as it is.
- **A card stops once and waits.** When nasflow stops because it isn't sure, it
  doesn't ask TMDB again until you act. It *does* retry stops that can clear
  on their own: TMDB being unreachable, or a destination already being taken.
- **A second copy of something already in staging stops** with a destination
  conflict, because nasflow never overwrites. A 4K re-download is one example.
  Move the first copy to the library and the second one links on the next
  poll. Sending the *same* title again from the Torrents page is not this
  case: the destination is already a hardlink to that very file, which nasflow
  takes as nothing to do, so it re-files to the same folder without conflict.
- **Seasons from separate downloads share a show folder.** If Season 1 and
  Season 2 are both in staging, both cards stay in Ready until the show
  folder is gone. Move each `Season N` folder, or the whole show folder.
- **Films or extras inside a TV pack are not filed as episodes.** A series
  pack that also contains the films is one example. The card stops and names
  them; confirming links the episodes only.
- **Startup refuses a broken setup** instead of silently failing every link.
  It checks that downloads and staging don't overlap, and makes one test
  hardlink (`staging/.nasflow-link-probe`), which it removes straight away.

## The one manual step: move into the library with File Station

Move finished folders from `docker/qb/staging/Movies` and
`docker/qb/staging/TV Shows` into `Media/Movies` and `Media/TV Shows` **using
File Station**.

> ⚠️ **Don't use `mv` in a shell.** `docker` and `Media` are separate shared
> folders, so a shell `mv` silently does a full multi-gigabyte **copy** and
> then deletes the original. File Station's move between shares on the same
> volume is a btrfs clone: instant, and it takes no extra space.

When a show's folder already exists in the library (a new season, say), move
the `Season N` folder rather than the show folder, so nothing already in the
library is up for replacement.

## Install (Synology Container Manager)

Everything lives in one folder, `/volume1/docker/nasflow`: the code at its top,
and your settings and database in its `data/` subfolder.

```
/volume1/docker/nasflow/
├── docker-compose.yml, Dockerfile, src/, …   code: replace it to update
└── data/
    ├── config.toml                              your settings
    └── nasflow.db                               created on first start
```

1. **Copy this repository** to `/volume1/docker/nasflow`.
2. **Create `data/config.toml`** from `config.example.toml`. Fill in:
   - `qb_password`: the qBittorrent WebUI password
   - `tmdb_api_key`: the same key nastool uses (`rmt_tmdbkey` under `app:` in
     `/volume1/docker/nastools/config/config.yaml`). nasflow keeps its own copy and
     does not depend on nastool at runtime.
3. **Create the staging folder** `/volume1/docker/qb/staging`. It and `data/` must
   be writable by UID/GID `911`, the owner of qBittorrent's files.
4. **Check `docker-compose.yml`.** It holds the few values Docker needs before
   nasflow starts: the shared qB folder, the `data/` folder, the NAS's LAN
   address and port, and the user (`911:911`). Edit them in place if yours
   differ.
5. **Container Manager → Project → Create**, point it at `/volume1/docker/nasflow`
   (it picks up `docker-compose.yml`), and start it.

To update, replace everything in `/volume1/docker/nasflow` **except `data/`**, then
rebuild the project.

### Redeploying over an older nasflow

`data/config.toml` and `data/nasflow.db` both live in the bind mount, so they
survive `docker rm` and an ordinary update leaves them alone. If you're
redeploying onto this version for the first time, do two things to `data/`
before you start it:

- **Delete the `skip_existing_on_first_run` line from `config.toml`**, if it's
  still there. That setting no longer exists, and `Config` refuses to start on
  a key it doesn't recognise rather than silently ignoring it.
- **Delete `nasflow.db`.** nasflow only parks a backlog for you to triage when
  it finds a database with nothing in it, or one whose first pass it never
  finished. Keep the old database and it already tracks items — including,
  under the previous version's behaviour, torrents marked `done` without ever
  being filed — so the whole backlog pass is skipped and nothing from before
  is offered to you on the Torrents page.

### Why one mount, and why it isn't read-only

Linux refuses to hardlink across mount points (`EXDEV`). That includes two
bind mounts of the *same* folder, and it includes a read-only mount on the
source side. So `docker-compose.yml` mounts `/volume1/docker/qb` (the folder holding
both `downloads/` and `staging/`) **once, read-write, at the same path** as on
the host.

That means the kernel doesn't stop nasflow from writing to downloads, so nasflow's
code does:

- the linker refuses any destination that resolves outside `staging_root`
  (including via `..` or symlinks);
- the test suite fails if any other module makes a filesystem write.

The media library is not mounted at all.

## Configuration

Everything (paths, folder and file name templates, file extensions,
thresholds) lives in `config.toml`. See `config.example.toml` for every option
with comments. Notable settings:

- `score_accept` / `score_gap`: how sure nasflow must be before linking on its own.
- `require_english_title`: Chinese-only release names (e.g. `龙门飞甲.2011…`)
  have nothing to cross-check the match against, so they stop for you by
  default.
- `[layout]`: the naming convention. The defaults match the existing library:
  `Season 1`, not `Season 01`; specials go in `Season 0`.

## Development

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest
```

`scripts/dryrun.py` shows what nasflow *would* do with a downloads folder,
without linking anything.

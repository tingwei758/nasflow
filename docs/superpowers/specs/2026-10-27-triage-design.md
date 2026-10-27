# triage the backlog — design

_2026-10-27_

## Intent and why

nasflow's first poll against an empty database writes every torrent
qBittorrent has already finished straight to `done` with the reason "finished
before nasflow started" (`pipeline.py:162`). That was built to stop a fresh
install from filing years of history, and it does — but it also throws away the
only chance to file anything that finished while nasflow wasn't running. On a
first install that is the entire library. The owner's words: *downloads happen
while this docker isn't running.*

This replaces the silent skip with a decision the owner makes, per torrent, in
the web UI. A finished torrent is left alone only if:

- the owner said skip, or
- it already went through the pipeline.

Nothing else skips anything, ever.

The same screen doubles as a way to put a torrent *back* through the pipeline
after it has been filed, which today is impossible without editing SQLite by
hand.

## Goals

- On a first run, every already-finished torrent becomes a row awaiting the
  owner's decision. Nothing is filed and nothing is skipped until they say so.
- The decision is durable. A restart reads it back and asks nothing again.
  Rows still awaiting a decision stay awaiting a decision across restarts —
  they are not auto-skipped and not auto-filed.
- Torrents that finish while nasflow is running keep flowing straight into
  identify-and-link, exactly as they do today. Triage is only for torrents
  nasflow meets already-finished with no history.
- Bulk decisions: filter, select many, send or skip in one action. A 200-row
  backlog is a few clicks, not 200.
- Anything nasflow has settled can be pushed back through the pipeline.
- Deciding costs nothing until it's decided: no TMDB request is spent on a row
  awaiting triage.

## Non-goals

- Changing identification, scoring, layout, linking, or the board. The four
  board columns and the Choose… dialog are untouched.
- Deleting anything. nasflow still removes nothing but empty directories.
- A continuous "is every torrent accounted for" reconciliation. Triage is a
  one-time pass over what exists on the first poll.
- Migrating an existing database. The owner is deleting the container and
  redeploying from scratch; nothing digs the old `done` rows back out.
- Authentication, pagination, sorting by column, or any view of the media
  library. nasflow cannot see the library.

## Anti-goals

These would make this a failure even if it worked:

- **Asking again.** A re-confirmation prompt on every restart is worse than
  the silent skip it replaces. The decision lives in SQLite, keyed by hash.
- **Auto-filing the backlog by accident.** The failure mode of a bug here is
  hundreds of folders appearing in staging unasked. Until the owner acts, a
  pending row must be inert: the poll loop must not identify it, link it, or
  settle it.
- **Burning the TMDB budget on triage.** 200 searches for rows that may all be
  skipped, each one capable of producing a "Needs you" stop for something the
  owner never wanted filed.
- **Losing a selection mid-sweep.** The board auto-refreshes every 4s. A table
  that does the same wipes checkboxes out from under a hand halfway through
  selecting.
- **Leaving an untracked folder in staging.** Skipping an item nasflow has
  already linked would abandon a folder in staging that nothing then tracks,
  so that is refused rather than allowed.

## Constraints

- `Config` rejects unknown TOML keys (`config.py:111`), and `config.toml` lives
  in the `/volume1/docker/nasflow/data` bind mount, which survives deleting the
  container. Removing a setting is therefore a breaking change for a running
  install, accepted here by explicit decision (see Deployment).
- `nasflow.db` lives in the same bind mount and also survives the container.
- One `Store` connection behind one lock; the poll thread and the web
  threadpool share it. Item-changing pipeline operations serialise on
  `Pipeline._lock`.
- Column and status labels come from the server. The front end renders what it
  is given and holds no copy — `tests/test_web_static.py` asserts this.
- Only `api.js` may call `fetch`, also asserted by that test file.
- Zero front-end dependencies: ES modules, no build step.
- `scan_content` walks the filesystem. It must not run once per row per HTTP
  request.

## Approaches

The owner chose **C**, then layout **A** within it.

**A. A fifth board column.** Add a `pending` state and a leftmost "Decide"
column with Skip/Send on each card. Smallest change, nothing new to navigate.
Rejected: the board is a card layout, and 200+ cards in one column is unusable;
`done` and `ignored` have no column at all, so re-push would still need a
second surface.

**B. Reuse `needs_you`.** Pre-existing torrents land in `needs_you` with a
distinguishing reason, and the existing Choose… dialog gains a skip/send step.
Cheapest — no new state, no new page. Rejected: it conflates "nasflow can't
tell what this is" with "do you even want this filed", and that dialog is built
around TMDB candidates this design deliberately does not fetch.

**C. A second view, `/torrents.html`** *(chosen)*. A new `pending` state plus a
table listing everything nasflow knows, with a search box, checkboxes, and two
bulk actions. The board is untouched. Triage and re-push become the same
screen: pending rows to triage, settled rows to re-push. A table holds hundreds
of rows; cards don't. Costs one new page and three endpoints.

Within C, two layouts were mocked up:

- **A, one table with filter tabs** *(chosen)* — Awaiting decision / Filed /
  Skipped / All. One mental model; re-push is the same table under a different
  tab.
- **B, triage section on top of a collapsed history.** Makes the one-time job
  visibly one-time, but puts two selection scopes on one page and demotes the
  history that re-push needs.

## The decided design

### State

One new state, `pending`, added to `db.STATES`. Its only source is the
first-poll backlog pass. Meaning: *nasflow has never done anything with this
and will not until a human says so.*

`skip` reuses the existing `ignored` state. "Skipped by you" and "marked not
media" are the same outcome — not filed — and are distinguished only by the
`reason` text. No new vocabulary for an existing state.

### The first-poll backlog pass

`pipeline._take_baseline` becomes `_mark_backlog`, keyed off a renamed flag
(`backlog_marked` rather than `baseline_taken`; the old name's semantics are
gone and no migration is wanted). The unconditional guard — the pass runs only
while the flag is unset, and nothing else is processed in that poll — is kept,
because anything processed before the pass completes would escape it.

Both existing short-circuits are kept verbatim in behaviour:

- **A non-empty database sets the flag and marks nothing.** Its rows carry real
  states and human decisions.
- **qBittorrent still checking or moving** (`qbit.settling()`) defers the pass.
  Torrents missing from that first list would otherwise be met later as new
  and filed without being asked about.

What changes is the per-torrent body: instead of `set_state(..., "done")`, each
torrent is recorded, scanned once, and set to `pending`.

After the flag is set, a torrent nasflow has no row for is `discovered` and
flows through the pipeline unchanged. `pending` is never assigned again.

The poll loop must leave `pending` rows alone — the same treatment `done`,
`ready` and `ignored` get today (`_SETTLED`, `pipeline.py:36`). A pending row
is re-`upsert_discovered`d on every poll, which by existing invariant does not
clobber state.

### Scan once, at discovery

The table shows a movie/TV guess, a size, and a video-file count so that an
`.iso` or a 0-video torrent is obvious at a glance. Those come from
`scan_content`, which walks the filesystem, so they are computed once during
the backlog pass and persisted: three new columns via the existing
`_MIGRATIONS` mechanism (`db.py:45`) — `video_count` (NULL = never scanned),
`total_bytes`, and `completed_on`. `kind` already exists. `/api/torrents` is
then a pure database read, cheap to re-fetch.

The pass takes `Pipeline._lock` per torrent, not for the whole sweep, so a few
hundred filesystem walks on a first poll don't hold the web threads out.

`completed_on` comes from qBittorrent and is already parsed into `Torrent`
(`qbit.py:42`) but thrown away today. It is stored, shown as a compact date
column, and is the table's default sort, newest first — my call, and not
something the mockup showed. When a whole backlog is discovered in one instant
`discovered_at` orders nothing, and "when did this finish" is the strongest
signal for a bulk decision: everything from three years ago is usually one
sweep of Skip.

A torrent whose `content_path` doesn't map into `downloads_root`
(`to_host_path` raises) or no longer exists on disk cannot be scanned. Its row
is still created as `pending` with `video_count` NULL, rendered as "—" for
guess, size and files; the mapping error surfaces as a normal retryable stop if
and when it is sent. A row nasflow cannot read is exactly a row the owner
should be deciding about, not one nasflow hides.

### The two actions

**Send to pipeline** resets a row to `discovered` and lets the next poll
identify it. It does not identify inline: 214 rows must not become 214 TMDB
searches inside one HTTP request, and the board already visualises the work as
cards moving through Downloaded → Identifying.

Send clears the stored answer: `chosen_tmdb_id`, `candidates`, `dest_root`,
`reason`, `retry`. The usual reason to re-push something already filed is that
the last answer was wrong, so nasflow must ask again rather than silently
re-file to the same place.

Allowed from every state except `identifying`, which is mid-flight. A row
stranded in `identifying` by a crash is not a dead end: `identifying` is absent
from the poll loop's skip set today, so the next poll re-processes it and it
leaves that state on its own.

**Re-pushing an already-linked row never deletes its staging folder.** This was
the owner's explicit choice over having nasflow remove the links it made.
nasflow forgets `dest_root`, and whether that leaves an orphan depends on the
new answer:

- **Same answer: nothing is orphaned.** `execute_links` treats a destination
  that is already a hardlink to the same source as a no-op success
  (`linker.py:70`), so the row re-files to the same folder and lands back on
  `ready`. A same-answer re-push is idempotent. *(Corrected during
  implementation: this design first claimed a `LinkConflict` here, which the
  linker's existing no-op rule makes false. The `LinkConflict` path is real
  only for a genuinely different file at the destination — the documented 4K
  re-download case.)*
- **Different answer: the first folder is orphaned.** The new name gets its own
  folder, the old one stays on disk, and nasflow no longer tracks it. The owner
  deletes it in File Station. This is the case the UI must state plainly.
- A copy may also already be in the library. nasflow cannot see the library, so
  it cannot warn about that specifically; what it can do is show what it last
  did with the row ("moved to the library", "skipped by you").

**Skip** sets `ignored` with reason "skipped by you".

Refused for `ready` and `identifying`. A `ready` row has hardlinks in staging;
marking it ignored would abandon a folder that nothing tracks, which is an
anti-goal. The honest moves for a ready row are to move it or to re-push it.

Both actions are bulk-first: they take a list of hashes, apply what they can,
and report per-hash rejections rather than failing the whole request. A poll
can legitimately move a row between the page's last fetch and the click.

`Pipeline.ignore` keeps its `_require_waiting` guard for the board's Choose…
dialog. Skip is a separate, looser operation; the dialog's contract doesn't
change.

### API

- `GET /api/torrents?status=<tab>&q=<substring>` → the rows for the selected
  tab. Tabs: `pending` ("Awaiting decision"), `filed` (`done`), `skipped`
  (`ignored`), `all`. Rows for states that are on the board (`discovered`,
  `identifying`, `needs_you`, `ready`) appear only under All, carrying their
  board status — my call; the four tabs are what was chosen in the mockup, and
  a fifth "on the board" tab duplicates the board.
- `GET /api/counts` → `[{key, label, count}]`, one entry per tab, in tab order.
  One cheap grouped query. Both pages use it: the Torrents page for its tab
  labels and counts, and the board — which polls every 4s — for the pending
  count in its nav. Labels live here with the tab keys, for the same reason
  `/api/meta` owns the column labels.
- `POST /api/torrents/send` `{hashes: [...]}` → `{sent: [...], rejected:
  [{hash, reason}]}`
- `POST /api/torrents/skip` `{hashes: [...]}` → the same shape.

A send of the whole backlog is one request carrying a few hundred hashes, and
the next poll then identifies all of them in one sequential pass — minutes of
TMDB lookups, the board filling as it goes, and a long tail of "Needs you"
cards. Accepted, not throttled: the poll loop is already sequential, a bulk
send is a deliberate act, and those stops are the owner's job either way.

Each row carries `status`, a server-supplied `status_label`, `reason`,
`can_send`, and `can_skip`. The eligibility rules above are policy, so they are
decided server-side and the front end only enables buttons; `routes.py` stays
"no business logic" by delegating to the pipeline for the actions and to a
single predicate for the flags.

Secrets: rows carry no path except `dest_root`, which the board already
exposes. `redact` continues to cover any error text that becomes a reason.

### The page

A second static page, `/torrents.html`, with `torrents.js`; `board.js` is not
touched. Both headers get the same two-link nav (Board · Torrents), and the
board's header shows a count linking across whenever anything is pending — a
backlog the owner never visits is the one way this feature fails quietly.

Layout, per the chosen mockup: filter tabs with counts; a name filter box; a
bulk action bar showing the selection count with Send to pipeline / Skip; then
the table — checkbox, name (monospace, the full release name), guess, size,
files, finished date, status, and per-row Send / Skip.

The page opens on Awaiting decision when anything is pending, and on All when
nothing is. Landing on an empty tab while the content sits elsewhere is a poor
welcome on a settled install.

**The page does not auto-poll.** It fetches on load and after every action, and
offers an explicit Refresh. Re-rendering under a half-made selection is an
anti-goal. The board keeps its 4s refresh.

The health lights stay on the board only.

### Config

`skip_existing_on_first_run` is deleted — from `Config`, from
`config.example.toml`, and from the README. Triage replaces what it did: to
file the lot, select all and send; to skip the lot, select all and skip. The
owner chose outright removal over keeping a dead key accepted.

## Deployment

Both of these are in the `data/` bind mount and survive `docker rm`:

1. **Delete the `skip_existing_on_first_run` line from
   `/volume1/docker/nasflow/data/config.toml`.** nasflow refuses to start with
   an unknown key, and that is deliberate — a silently ignored setting is
   worse.
2. **Delete `/volume1/docker/nasflow/data/nasflow.db`.** Keeping it means the
   existing rows are already `done`, the non-empty-database guard sets the flag,
   and the whole history stays skipped — correct behaviour, but not what is
   wanted here.

## Tests

- **Backlog pass:** a first poll on an empty database marks every finished
  torrent `pending`, links nothing, and spends no TMDB request; it defers while
  `settling()`; a non-empty database sets the flag and marks nothing.
- **Pending is inert:** repeated polls over a pending row never identify,
  link, or settle it, and the row survives a `Store` reopen.
- **New torrents still flow:** a torrent appearing after the flag is set is
  `discovered` and filed as it is today.
- **Send:** clears the stored answer and sets `discovered`; the next poll files
  it; refused for `identifying`; from `ready` it forgets `dest_root` and deletes
  nothing — the existing hardlink survives, still sharing its inode with the
  source, and a same-answer re-push re-files to the same folder.
- **Skip:** sets `ignored`; refused for `ready` and `identifying`; durable
  across a reopen.
- **Bulk:** a mixed list applies the eligible hashes and reports the rest; an
  unknown hash is a rejection, not a 500.
- **Scan caching:** the backlog pass scans each torrent once; `/api/torrents`
  performs no filesystem walk.
- **API:** `/api/counts` matches the states present and carries its labels;
  `q` filters by name substring; `can_send`/`can_skip` match the rules per
  state; a row whose content path is unmappable still appears, with no guess,
  size or file count.
- **Static:** `/torrents.html` and `torrents.js` are served, `torrents.js`
  calls no `fetch` and hardcodes no status label, and both pages carry the nav.
- **Config:** a TOML file containing `skip_existing_on_first_run` is rejected
  with a message naming the key.

## Left to the builder

- Exact SQL for the tab counts (one grouped query or several), and whether `q`
  filters in SQL or in Python over `all_items()`.
- Whether `_SETTLED` is extended or a second frozenset is introduced for
  "states the poll loop leaves alone"; its comment needs to stop saying
  "nasflow is finished with this" either way.
- The shape of the shared nav and whether the two pages share a header
  partial (there is no templating; duplication of a two-link nav is fine).
- Table styling within the existing `style.css` idiom, and the empty states
  for each tab.
- Whether select-all means "every row in this tab" or "every row currently
  matching the filter" — the latter is the useful one; make the label say which.

## Known limits

- No pagination. A few hundred rows render fine; a few thousand would want
  server-side paging, which is left until someone has that problem.
- Triage is first-poll only. If nasflow is ever stopped for a long time with
  its database intact, torrents that finish meanwhile are filed automatically,
  because by then nasflow has a history with them — which is the behaviour
  asked for.

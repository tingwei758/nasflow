# Deploying triage to the NAS

What to do, in order, and what to watch for. Everything in `data/` survives
`docker rm`, so the two deletions below are the whole migration.

## Before you start the container

1. **Delete the `skip_existing_on_first_run` line** from
   `/volume1/docker/nasflow/data/config.toml`. The setting is gone, and nasflow
   refuses to start on a config key it doesn't recognise — deliberately, because
   a setting that is silently ignored is worse than one that stops you.
2. **Delete `/volume1/docker/nasflow/data/nasflow.db`.** Keeping it means every
   existing row is already `done`, nasflow reads the database as one it has
   acted on, and your whole history stays skipped. That is correct behaviour,
   but it isn't what you want from this change.
3. **Glance at qBittorrent for completed torrents sitting in `error` or
   `missingFiles`.** They aren't in the finished list, so they are never parked;
   if they recover later they are met as new and filed automatically. This is
   the one remaining way something reaches staging without being asked about.

## First boot

**Let the first sweep finish before you click anything or restart anything.**
It walks every finished torrent's folder, so a few hundred torrents takes a
while. It's done when the log says:

```
first run: N already-finished torrents await your decision
```

An interrupted sweep is safe — it resumes, and nothing gets filed unasked. But
waiting is simpler than relying on that.

The **Polling light may be red** during the sweep, saying no poll has finished
since startup. Expected: the check wants a poll every few minutes and the first
one now does real work. It goes green when the sweep ends.

## Then check these, in this order

1. **The Finished column.** If every row reads `1/1/1970`, your qBittorrent
   build reports the completion time under a name nasflow doesn't read, and the
   newest-first ordering is dead. Check this *before* making any bulk decision
   based on age — it's the column the "everything from three years ago is one
   sweep of Skip" workflow depends on. nasflow reads both known spellings, so
   this is unlikely, but it's unverified against your build.
2. **How many rows show `—` for guess, size and videos.** A handful is right —
   a path that has moved. *All* of them means `container_downloads_prefix`
   doesn't match what qBittorrent reports, so nasflow can't see any of your
   downloads: triage still works but you'd be deciding blind, and everything you
   send would stop. An `.iso` shows `—` for the guess but a real size and `0`
   videos; that's not the same thing.
3. **Send exactly one known movie and watch it land**, before any bulk send. It
   exercises park → send → identify → link in one pass. A bulk send of 200 is
   minutes of sequential TMDB with no undo.
4. **Try Skip on a Ready-to-move card** from the All tab, deliberately. The
   button should be disabled, and if you force it the status line should say
   `is already linked into staging: move it, or send it again`. That refusal is
   what stops you abandoning a staging folder nothing tracks.
5. **Pull the server down with the page open.** Rows and your selection should
   survive, with the error in the status line.

## Things worth knowing

- **The page does not auto-refresh.** It would wipe a half-made selection. Use
  Refresh; it also reloads after every action.
- **Select all means every row matching your current filter**, not just what's
  on screen, and not just the tab.
- **A decision is asked once.** Restarts don't re-ask, and a skipped row stays
  skipped until you send it again from the Skipped tab.
- **Nothing is ever deleted.** Re-sending something already filed and picking a
  *different* title creates the new folder and leaves the old copy wherever it
  is — still in staging if you hadn't moved it, already in your library if you
  had. nasflow can't see your library, so it can't warn you about a duplicate.
  Picking the *same* title again just re-files to the same folder.

## Known rough edges, deliberately left

- Keyboard multi-select is impractical: the table redraws on each tick and focus
  returns to the top of the page. Mouse selection is fine.
- Selection survives a filter change, so after narrowing the filter the "N
  selected" count can include rows no longer on screen — and an action applies
  to them. The count is honest; the rows just aren't visible.
- A row you send that qBittorrent no longer lists is reported as sent and then
  sits in Downloaded forever. It stays visible and you can skip it.

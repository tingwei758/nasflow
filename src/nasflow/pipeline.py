"""Orchestration: wires the pure core to the I/O shells.

Deliberately thin. The stop-or-proceed rule lives in `decide.py` and is not
duplicated here — no threshold comparison appears in this file. What this
module owns is sequencing and the handling of things that can fail: TMDB being
down, a destination being occupied, a torrent vanishing mid-poll.
"""

from __future__ import annotations

import functools
import logging
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path

from .config import Config
from .db import Store
from .decide import decide
from .layout import plan_links
from .linker import LinkConflict, OutsideStaging, execute_links, prune_empty_dirs
from .models import Candidate, Identification
from .naming import parse_release_name
from .pathmap import to_host_path
from .qbit import QbitUnavailable
from .redact import redact
from .scan import scan_content
from .tmdb import TmdbUnavailable

log = logging.getLogger(__name__)

# Set once the first poll has parked everything qBittorrent had already
# finished, for a human to triage.
BACKLOG_FLAG = "backlog_marked"

# Set at the moment that sweep begins. Together the two flags say which of the
# three things a flagless-`BACKLOG_FLAG` database is: never triaged, mid-sweep,
# or already done. The row states cannot say it — the owner can decide a row
# while the sweep is still running, and one `ignored` row with no `pending`
# left beside it is indistinguishable from a database written before triage.
BACKLOG_STARTED = "backlog_started"

# States the poll loop leaves alone. Three of them are outcomes nasflow has
# reached; "pending" is the opposite — nothing has happened to it yet, and
# nothing may until a human sends it.
_POLL_SKIPS = frozenset({"pending", "ready", "done", "ignored"})

# Why a bulk action refuses a row, in the words the page shows.
_UNKNOWN_ITEM = "unknown item"
_MID_FLIGHT = "is being identified"
_LINKED_INTO_STAGING = "is already linked into staging: move it, or send it again"


class NotWaiting(Exception):
    """A human acted on an item that is no longer waiting for them."""


@dataclass(frozen=True)
class BulkResult:
    """What a bulk action did, hash by hash.

    A poll can legitimately move a row between the page's last fetch and the
    click, so part of a selection being refused is normal rather than an error.
    """

    applied: list[str]
    rejected: list[tuple[str, str]]


def _send_refusal(state: str) -> str | None:
    """Why `send` refuses this state, or None. The one spelling of the rule."""
    return _MID_FLIGHT if state == "identifying" else None


def _skip_refusal(state: str) -> str | None:
    """Why `skip` refuses this state, or None. The one spelling of the rule."""
    if state == "identifying":
        return _MID_FLIGHT
    if state == "ready":
        # Its hardlinks are in staging, and `dest_root` is the only record of
        # them: marking it ignored would abandon a folder nothing tracks.
        return _LINKED_INTO_STAGING
    return None


def can_send(state: str) -> bool:
    """Whether the Torrents page should offer Send for a row in this state."""
    return _send_refusal(state) is None


def can_skip(state: str) -> bool:
    """Whether the Torrents page should offer Skip for a row in this state."""
    return _skip_refusal(state) is None


def _serialized(method):
    """One item-changing operation at a time.

    The poll loop and the board's request threads both drive the pipeline. A
    poll that finished after a human's resolve would overwrite their choice.
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


class Pipeline:
    def __init__(self, config: Config, store: Store, qbit, tmdb):
        self.cfg = config
        self.store = store
        self.qbit = qbit
        self.tmdb = tmdb
        self._lock = threading.RLock()
        # When the last poll finished, for the board's polling light. None until
        # the first one completes; nothing reads it to make a decision.
        self.last_poll_at: float | None = None

    # ---- driving ---------------------------------------------------------

    def poll_once(self) -> None:
        """Ask qBittorrent what has finished, and process anything new."""
        self._poll_once()
        # Only after a pass that did not raise: a stale timestamp is what tells
        # the board the loop has wedged.
        self.last_poll_at = time.time()

    def _poll_once(self) -> None:
        try:
            torrents = self.qbit.completed_torrents()
        except QbitUnavailable as exc:
            log.warning("qBittorrent unavailable: %s", exc)
            return

        if not self.store.get_flag(BACKLOG_FLAG):
            # Until the backlog is parked (it may wait on qBittorrent), nothing
            # is processed: anything processed now would escape the pass.
            self._mark_backlog(torrents)
            return

        for torrent in torrents:
            self.store.upsert_discovered(torrent)

        for torrent in torrents:
            # Locked per item, not per poll: a human's click waits for at most
            # one item's TMDB lookup, and sees the state as it is after it.
            with self._lock:
                item = self.store.get(torrent.hash)
                if item is not None and item.state in _POLL_SKIPS:
                    continue
                if item is not None and item.state == "needs_you" and not item.retry:
                    continue  # waiting for a human; re-asking TMDB changes nothing
                try:
                    self.process(torrent.hash)
                except Exception as exc:
                    # One bad item becomes one stopped card, never a stuck
                    # pipeline that skips every torrent after it.
                    log.exception("processing %s failed", torrent.name)
                    self.store.set_state(
                        torrent.hash,
                        "needs_you",
                        reason=self._redact(f"unexpected error: {type(exc).__name__}: {exc}"),
                        retry=True,
                    )

    @_serialized
    def process(self, hash_: str) -> None:
        """Identify one item and either file it or stop for a human."""
        item = self.store.get(hash_)
        if item is None:
            return

        self.store.set_state(hash_, "identifying")

        try:
            source = to_host_path(
                item.content_path, self.cfg.container_downloads_prefix, self.cfg.downloads_root
            )
        except ValueError as exc:
            self.store.set_state(hash_, "needs_you", reason=str(exc), retry=True)
            return

        content = scan_content(source, self.cfg.media)
        # The Torrents page reads these from the database and never walks the
        # filesystem, so the walk this item is already doing is where they have
        # to be recorded. A scan that cannot classify the content says nothing
        # new about it: keep the guess the row already carries.
        #
        # Nothing is recorded for a source that isn't there. `scan_content`
        # reports a missing path as content with no videos, and writing that
        # down would tell the page nasflow read the folder and found it empty,
        # where it could not read it at all — two different rows there, and the
        # triage sweep draws the same line (`_scan_for_triage`).
        if source.exists():
            self.store.set_scan(
                hash_,
                content.kind if content.kind != "unknown" else item.kind,
                len(content.videos),
                sum(video.size for video in content.videos),
            )

        parsed = parse_release_name(item.name)

        # A human has already answered this one; honour it without re-asking.
        if item.chosen_tmdb_id is not None:
            self._link_chosen(hash_, content, item.chosen_tmdb_id)
            return

        try:
            kind = content.kind if content.kind != "unknown" else "movie"
            candidates = self.tmdb.search(parsed, kind)
        except TmdbUnavailable as exc:
            self.store.set_state(hash_, "needs_you", reason=f"TMDB unavailable: {exc}", retry=True)
            return

        self.store.set_candidates(hash_, candidates)

        decision = decide(content, parsed, candidates, self.cfg)
        if decision.action == "stop":
            self.store.set_state(hash_, "needs_you", reason=decision.reason)
            return

        self._link(hash_, content, Identification(decision.candidate, content.kind))

    def _mark_backlog(self, torrents) -> None:
        """Park everything finished before nasflow's first run as `pending`.

        Files nothing: each one is a decision only the owner can make. Parks
        nothing while qBittorrent is still checking or moving torrents, because
        those are missing from `torrents` and would otherwise be met on a later
        poll as new, and filed without ever being asked about.

        Resumable, because a sweep of a few hundred folders is long enough to
        be interrupted: with BACKLOG_STARTED set and BACKLOG_FLAG not, the
        sweep begins again and skips the rows it already reached.
        """
        if not self.store.get_flag(BACKLOG_STARTED) and self.store.counts_by_state():
            # Rows but no sweep ever started: this database predates triage,
            # so every row in it carries a state nasflow reached and a decision
            # the owner may have made. Nothing here was parked, and nothing is.
            self.store.set_flag(BACKLOG_STARTED)
            self.store.set_flag(BACKLOG_FLAG)
            log.info("database already tracks items: no backlog to triage")
            return

        try:
            settling = self.qbit.settling()
        except QbitUnavailable as exc:
            log.warning("qBittorrent unavailable: %s", exc)
            return
        if settling:
            log.info("first run: qBittorrent is still checking torrents; the backlog pass waits")
            return

        # Its own commit, before the first park: a hard stop from here on must
        # leave behind the fact that a sweep was under way, because no set of
        # row states can be read back as "this one was interrupted".
        self.store.set_flag(BACKLOG_STARTED)
        for torrent in torrents:
            # Locked per torrent, not for the whole sweep: a few hundred
            # filesystem walks must not hold the board's threads out.
            with self._lock:
                parked = self.store.get(torrent.hash)
                if parked is not None:
                    # A row this sweep already parked, or one the owner decided
                    # between two of its folder walks. Either way it has been
                    # accounted for, and re-parking it would ask a second time
                    # or throw their decision away. Only the facts the owner
                    # judges by are worth filling in, and only while the row is
                    # still waiting on them: a stop caught between a park and
                    # its scan would otherwise leave a readable folder dashed
                    # on the page as one nasflow could not read.
                    if parked.state == "pending" and parked.video_count is None:
                        self._scan_for_triage(torrent)
                    continue
                self.store.park_pending(torrent, reason="finished before nasflow started")
                self._scan_for_triage(torrent)
        self.store.set_flag(BACKLOG_FLAG)
        # Counted from the rows, not from `torrents`: a resumed sweep sees
        # torrents it parked last time and ones the owner has since decided.
        waiting = self.store.counts_by_state().get("pending", 0)
        log.info("first run: %d already-finished torrents await your decision", waiting)

    def _scan_for_triage(self, torrent) -> None:
        """Record the guess, size and video count the Torrents page shows, once,
        so that reading the page never walks the filesystem.

        A torrent nasflow cannot read is exactly one the owner should be
        deciding about, so an unreadable path leaves `video_count` NULL — never
        scanned, which is a different fact from a scan that counted zero — and
        the row is still parked.
        """
        try:
            source = to_host_path(
                torrent.content_path, self.cfg.container_downloads_prefix, self.cfg.downloads_root
            )
            readable = source.exists()
        except (ValueError, OSError) as exc:
            log.debug("not scanning %s: %s", torrent.name, exc)
            return
        if not readable:
            log.debug("not scanning %s: %s is gone", torrent.name, source)
            return

        content = scan_content(source, self.cfg.media)
        kind = content.kind if content.kind != "unknown" else None
        self.store.set_scan(
            torrent.hash, kind, len(content.videos), sum(video.size for video in content.videos)
        )

    # ---- human actions ---------------------------------------------------

    @_serialized
    def resolve(self, hash_: str, tmdb_id: int) -> None:
        """File this item as the entry the human picked."""
        item = self.store.get(hash_)
        if item is None:
            return
        self._require_waiting(item)
        self.store.set_resolution(hash_, tmdb_id)

        try:
            source = to_host_path(
                item.content_path, self.cfg.container_downloads_prefix, self.cfg.downloads_root
            )
        except ValueError as exc:
            self.store.set_state(hash_, "needs_you", reason=str(exc), retry=True)
            return

        self._link_chosen(hash_, scan_content(source, self.cfg.media), tmdb_id)

    @_serialized
    def search(self, hash_: str, query: str) -> list[Candidate]:
        """A human's manual TMDB search; its results replace the candidates."""
        item = self.store.get(hash_)
        if item is None:
            return []
        if item.state == "pending":
            # Awaiting triage, not yet a human's decision to make: no TMDB
            # request may be spent on it.
            raise NotWaiting(f"item is {item.state}, not waiting for you")
        parsed = replace(parse_release_name(item.name), title_en=query, title_zh=None)
        found = self.tmdb.search(parsed, item.kind or "movie")
        self.store.set_candidates(hash_, found)
        return found

    @_serialized
    def send(self, hashes: list[str]) -> BulkResult:
        """Reset rows to `discovered` and let the next poll identify them.

        Nothing is identified inline: a few hundred rows must not become a few
        hundred TMDB searches inside one request. The stored answer is cleared
        too, because the usual reason to re-push something already filed is
        that the last answer was wrong — nasflow must ask again rather than
        silently re-file to the same place. The links it already made stay
        where they are; only `dest_root` is forgotten.
        """

        def push(hash_: str) -> None:
            self.store.clear_decision(hash_)
            self.store.set_state(hash_, "discovered")

        return self._bulk(hashes, _send_refusal, push)

    @_serialized
    def skip(self, hashes: list[str]) -> BulkResult:
        """Settle rows the owner does not want filed, now or ever.

        Reuses `ignored`: "skipped by you" and "marked not media" are the same
        outcome, and only the reason text tells them apart.
        """

        def settle(hash_: str) -> None:
            self.store.set_state(hash_, "ignored", reason="skipped by you")

        return self._bulk(hashes, _skip_refusal, settle)

    def _bulk(self, hashes, refusal, apply) -> BulkResult:
        """Apply what is eligible and report the rest per hash.

        Partial success, never an exception: one stale or unknown hash in a
        selection of hundreds must not cost the owner the other decisions.
        """
        applied: list[str] = []
        rejected: list[tuple[str, str]] = []
        for hash_ in hashes:
            item = self.store.get(hash_)
            reason = _UNKNOWN_ITEM if item is None else refusal(item.state)
            if reason is not None:
                rejected.append((hash_, reason))
                continue
            apply(hash_)
            applied.append(hash_)
        return BulkResult(applied=applied, rejected=rejected)

    @_serialized
    def ignore(self, hash_: str) -> None:
        item = self.store.get(hash_)
        if item is None:
            return
        self._require_waiting(item)
        self.store.set_state(hash_, "ignored", reason="marked not media")

    @staticmethod
    def _require_waiting(item) -> None:
        # Checked under the lock: the board saw the card before a poll may have
        # filed it, and acting on a filed item would make a second folder
        # (resolve) or leave an untracked one in staging (ignore).
        if item.state != "needs_you":
            raise NotWaiting(f"item is {item.state}, not waiting for you")

    # ---- staging reconciliation -----------------------------------------

    @_serialized
    def reconcile_staging(self) -> None:
        """Notice what the human has moved out, without being told.

        Watching staging for *disappearance* is safe, unlike watching downloads
        for appearance: a folder only leaves staging because a human moved it.
        """
        # Prune first: moving only a season folder leaves its show folder empty,
        # and the show folder is what `dest_root` records.
        prune_empty_dirs(self.cfg.staging_root)
        for item in self.store.items_in(["ready"]):
            if item.dest_root and not Path(item.dest_root).exists():
                self.store.set_state(item.hash, "done", reason="moved to the library")

    # ---- internals -------------------------------------------------------

    def _link_chosen(self, hash_: str, content, tmdb_id: int) -> None:
        kind = content.kind if content.kind != "unknown" else "movie"
        candidates = [c for c in self.store.get_candidates(hash_) if c.tmdb_id == tmdb_id]
        candidate = candidates[0] if candidates else None

        if candidate is None:
            try:
                candidate = self.tmdb.get(tmdb_id, kind)
            except TmdbUnavailable as exc:
                self.store.set_state(
                    hash_, "needs_you", reason=f"TMDB unavailable: {exc}", retry=True
                )
                return

        if candidate is None:
            self.store.set_state(hash_, "needs_you", reason=f"TMDB id {tmdb_id} not found")
            return

        self._link(hash_, content, Identification(candidate, kind))

    def _redact(self, text: str) -> str:
        # Exception text reaches the board; no secret may ride along with it.
        return redact(text, (self.cfg.tmdb_api_key, self.cfg.qb_password))

    def _link(self, hash_: str, content, ident: Identification) -> None:
        if ident.candidate.year is None:
            # Also guards a human's pick: decide() already stops on these.
            reason = "the TMDB entry has no year, so its folder can't be named"
            self.store.set_state(hash_, "needs_you", reason=reason)
            return
        links = plan_links(content, ident, self.cfg.staging_root, self.cfg.layout)
        if not links:
            self.store.set_state(hash_, "needs_you", reason="nothing to link")
            return

        try:
            execute_links(links, self.cfg.staging_root)
        except OutsideStaging as exc:
            # A symlink inside staging points elsewhere; retrying cannot fix that.
            self.store.set_state(hash_, "needs_you", reason=f"refused: {exc}")
            return
        except LinkConflict as exc:
            self.store.set_state(
                hash_, "needs_you", reason=f"destination conflict: {exc}", retry=True
            )
            return

        self.store.set_linked(hash_, str(_title_root(links, self.cfg.staging_root)))


def _title_root(links, staging_root: Path) -> Path:
    """The folder a human will move: the show or movie directory, not a season.

    Every layout is `<kind dir>/<title dir>/...` under the staging root, so the
    title folder is the first two components of any planned destination.
    """
    relative = links[0].dest.relative_to(staging_root)
    return staging_root / relative.parts[0] / relative.parts[1]

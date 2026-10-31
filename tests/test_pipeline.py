import shutil
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from nasflow.config import Config
from nasflow.db import Store
from nasflow.models import Candidate
from nasflow.pipeline import BACKLOG_FLAG, BACKLOG_STARTED, BulkResult, NotWaiting, Pipeline
from nasflow.qbit import QbitUnavailable, Torrent
from nasflow.tmdb import TmdbUnavailable

PEGASUS = "飞驰人生.Pegasus.2019.BluRay.1080p.x265.10bit.MNHD-FRDS"
LONGMEN = "龙门飞甲.2011.HKG.1080p.国粤双语.简繁中字￡CMCT星辰"
BM_S06 = "黑镜.Black.Mirror.S06.2023.1080p.NF.WEB-DL.H264.DDP5.1.Atmos-OurTV"
JUNK = "CE教学实例应用-由浅入深学习游戏修改 [全十课]"


class FakeQbit:
    def __init__(self, torrents=()):
        self.torrents = list(torrents)
        self.fail = False
        self.checking = False
        self.version = "v4.6.5"
        self.calls = []  # health probes only

    def app_version(self):
        self.calls.append("app_version")
        if self.fail:
            raise QbitUnavailable("down")
        return self.version

    def completed_torrents(self):
        if self.fail:
            raise QbitUnavailable("down")
        return list(self.torrents)

    def settling(self):
        if self.fail:
            raise QbitUnavailable("down")
        return self.checking


class FakeTmdb:
    def __init__(self, results=None):
        self.results = results or {}
        self.fail = False
        self.calls = []  # health probes only
        self.searches = []  # every query asked of TMDB, spent or not

    def search(self, parsed, kind):
        query = parsed.title_en or parsed.title_zh
        self.searches.append(query)
        if self.fail:
            raise TmdbUnavailable("down")
        return list(self.results.get(query, []))

    def get(self, tmdb_id, kind):
        for cands in self.results.values():
            for c in cands:
                if c.tmdb_id == tmdb_id:
                    return replace(c, score=1.0, reason="chosen by you")
        return None

    def ping(self):
        self.calls.append("ping")
        if self.fail:
            raise TmdbUnavailable("down")

    def restore(self):
        self.fail = False


def cand(tmdb_id, title_zh, title_en, year, score, kind="movie"):
    return Candidate(
        tmdb_id=tmdb_id, kind=kind, title_zh=title_zh, title_en=title_en, year=year,
        overview="", poster_path=None, score=score, reason="title exact · year exact",
    )


def make_movie(downloads: Path, name: str) -> Torrent:
    folder = downloads / name
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / f"{name}.mkv", "wb") as fh:
        fh.truncate(8_000_000_000)
    return Torrent(name, name, f"/downloads/{name}", "/downloads/", "seeding", 1.0, 0)


def make_season(downloads: Path, name: str, episodes: int = 3) -> Torrent:
    folder = downloads / name
    folder.mkdir(parents=True, exist_ok=True)
    for ep in range(1, episodes + 1):
        with open(folder / f"黑镜.Black.Mirror.S06E0{ep}.2023.mkv", "wb") as fh:
            fh.truncate(2_000_000_000)
    return Torrent(name, name, f"/downloads/{name}", "/downloads/", "seeding", 1.0, 0)


def make_junk(downloads: Path, name: str) -> Torrent:
    folder = downloads / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "lesson01.pdf").write_bytes(b"x")
    return Torrent(name, name, f"/downloads/{name}", "/downloads/", "seeding", 1.0, 0)


@pytest.fixture
def env(tmp_path):
    downloads = tmp_path / "downloads"
    staging = tmp_path / "staging"
    downloads.mkdir()
    staging.mkdir()
    cfg = Config(
        downloads_root=downloads, staging_root=staging, db_path=tmp_path / "nasflow.db",
        qb_url="http://qb", qb_username="u", qb_password="p", tmdb_api_key="k",
    )
    store = Store(cfg.db_path)
    # These fixtures test processing; the backlog pass has its own tests. A
    # store carrying the flag is what an already-triaged install looks like.
    store.set_flag(BACKLOG_FLAG)
    qbit = FakeQbit()
    tmdb = FakeTmdb()
    return cfg, store, qbit, tmdb, downloads, staging


@pytest.fixture
def untriaged(env):
    """`env` over a database that has never run the backlog pass.

    That is what a fresh deploy looks like, and the one condition under which
    the pass runs; `env`'s own store carries BACKLOG_FLAG.
    """
    cfg, _, qbit, tmdb, downloads, staging = env
    cfg = replace(cfg, db_path=cfg.db_path.with_name("untriaged.db"))
    return cfg, Store(cfg.db_path), qbit, tmdb, downloads, staging


def build(cfg, store, qbit, tmdb):
    return Pipeline(cfg, store, qbit, tmdb)


def test_confident_movie_links_without_asking(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    build(cfg, store, qbit, tmdb).poll_once()
    assert store.get(t.hash).state == "ready"
    assert (staging / "Movies/飞驰人生 (2019)/飞驰人生 (2019).mkv").exists()


def test_tv_season_links_every_episode(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_season(downloads, BM_S06)
    qbit.torrents = [t]
    tmdb.results = {"Black Mirror": [cand(2, "黑镜", "Black Mirror", 2011, 0.96, "tv")]}
    build(cfg, store, qbit, tmdb).poll_once()
    season = staging / "TV Shows/黑镜 (2011)/Season 6"
    assert {p.name for p in season.iterdir()} == {
        "黑镜 - S06E01.mkv", "黑镜 - S06E02.mkv", "黑镜 - S06E03.mkv"
    }


def test_links_are_hardlinks_to_the_original(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    build(cfg, store, qbit, tmdb).poll_once()
    src = downloads / PEGASUS / f"{PEGASUS}.mkv"
    dest = staging / "Movies/飞驰人生 (2019)/飞驰人生 (2019).mkv"
    assert src.stat().st_ino == dest.stat().st_ino


def test_source_files_never_modified_end_to_end(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    src = downloads / PEGASUS / f"{PEGASUS}.mkv"
    before = src.stat().st_mtime
    build(cfg, store, qbit, tmdb).poll_once()
    assert src.exists() and src.stat().st_mtime == before


def test_low_score_stops_in_needs_you(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.40)]}
    build(cfg, store, qbit, tmdb).poll_once()
    assert store.get(t.hash).state == "needs_you"
    assert not any(staging.rglob("*.mkv"))


def test_close_top_two_stops(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [
        cand(1, "飞驰人生", "Pegasus", 2019, 0.91),
        cand(2, "飞驰人生2", "Pegasus 2", 2024, 0.88),
    ]}
    build(cfg, store, qbit, tmdb).poll_once()
    assert store.get(t.hash).state == "needs_you"


def test_chinese_only_name_stops_despite_high_score(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, LONGMEN)
    qbit.torrents = [t]
    tmdb.results = {"龙门飞甲": [cand(3, "龙门飞甲", "Dragon Gate", 2011, 0.94)]}
    build(cfg, store, qbit, tmdb).poll_once()
    assert store.get(t.hash).state == "needs_you"


def test_no_video_files_stops_with_reason(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_junk(downloads, JUNK)
    qbit.torrents = [t]
    build(cfg, store, qbit, tmdb).poll_once()
    item = store.get(t.hash)
    assert item.state == "needs_you" and "no video files" in item.reason


def test_tmdb_unavailable_stops_and_is_retried(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    tmdb.fail = True
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    assert store.get(t.hash).state == "needs_you"
    assert "unavailable" in store.get(t.hash).reason.lower()
    tmdb.restore()
    p.process(t.hash)
    assert store.get(t.hash).state == "ready"


def test_qbit_unavailable_does_not_raise_out_of_poll(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    qbit.fail = True
    build(cfg, store, qbit, tmdb).poll_once()  # must not raise
    assert store.all_items() == []


def test_resolve_links_using_human_choice(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, LONGMEN)
    qbit.torrents = [t]
    tmdb.results = {"龙门飞甲": [cand(72113, "龙门飞甲", "Dragon Gate", 2011, 0.94)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    assert store.get(t.hash).state == "needs_you"
    p.resolve(t.hash, 72113)
    assert store.get(t.hash).state == "ready"
    assert (staging / "Movies/龙门飞甲 (2011)/龙门飞甲 (2011).mkv").exists()


def test_already_resolved_item_does_not_ask_again(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, LONGMEN)
    qbit.torrents = [t]
    tmdb.results = {"龙门飞甲": [cand(72113, "龙门飞甲", "Dragon Gate", 2011, 0.94)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    p.resolve(t.hash, 72113)
    p.process(t.hash)
    assert store.get(t.hash).state == "ready"


def test_ignore_marks_item_and_links_nothing(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_junk(downloads, JUNK)
    qbit.torrents = [t]
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    p.ignore(t.hash)
    assert store.get(t.hash).state == "ignored"
    assert not any(staging.rglob("*"))


def test_ignored_item_is_not_reprocessed(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    store.set_state(t.hash, "ignored")
    p.poll_once()
    assert store.get(t.hash).state == "ignored"


def test_ready_item_is_not_relinked_on_next_poll(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    p.poll_once()
    assert store.get(t.hash).state == "ready"


def test_reconcile_marks_done_when_folder_disappears(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    shutil.rmtree(staging / "Movies/飞驰人生 (2019)")
    p.reconcile_staging()
    assert store.get(t.hash).state == "done"


def test_reconcile_leaves_untouched_items_ready(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    p.reconcile_staging()
    assert store.get(t.hash).state == "ready"


def test_reconcile_prunes_empty_dirs(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    (staging / "Movies/飞驰人生 (2019)/飞驰人生 (2019).mkv").unlink()
    p.reconcile_staging()
    assert not (staging / "Movies/飞驰人生 (2019)").exists()


def test_link_conflict_stops_rather_than_overwriting(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    blocker = staging / "Movies/飞驰人生 (2019)/飞驰人生 (2019).mkv"
    blocker.parent.mkdir(parents=True)
    blocker.write_bytes(b"someone elses file")
    build(cfg, store, qbit, tmdb).poll_once()
    assert store.get(t.hash).state == "needs_you"
    assert blocker.read_bytes() == b"someone elses file"


def test_candidates_are_stored_for_the_resolve_panel(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, LONGMEN)
    qbit.torrents = [t]
    tmdb.results = {"龙门飞甲": [cand(3, "龙门飞甲", "Dragon Gate", 2011, 0.94)]}
    build(cfg, store, qbit, tmdb).poll_once()
    assert [c.tmdb_id for c in store.get_candidates(t.hash)] == [3]


def test_tv_dest_root_is_the_show_folder_not_the_season(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_season(downloads, BM_S06)
    qbit.torrents = [t]
    tmdb.results = {"Black Mirror": [cand(2, "黑镜", "Black Mirror", 2011, 0.96, "tv")]}
    build(cfg, store, qbit, tmdb).poll_once()
    assert store.get(t.hash).dest_root == str(staging / "TV Shows/黑镜 (2011)")


def test_movie_dest_root_is_the_movie_folder(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    build(cfg, store, qbit, tmdb).poll_once()
    assert store.get(t.hash).dest_root == str(staging / "Movies/飞驰人生 (2019)")


def test_moving_only_the_season_folder_still_reaches_done(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_season(downloads, BM_S06)
    qbit.torrents = [t]
    tmdb.results = {"Black Mirror": [cand(2, "黑镜", "Black Mirror", 2011, 0.96, "tv")]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    shutil.rmtree(staging / "TV Shows/黑镜 (2011)/Season 6")
    p.reconcile_staging()
    assert store.get(t.hash).state == "done"


def test_human_resolve_is_not_overwritten_by_a_concurrent_poll(env):
    """A poll mid-way through an item must not clobber a choice made meanwhile."""
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, LONGMEN)
    qbit.torrents = [t]
    tmdb.results = {"龙门飞甲": [cand(72113, "龙门飞甲", "Dragon Gate", 2011, 0.94)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()  # -> needs_you, candidates stored
    store.set_state(t.hash, "discovered")  # make the next poll pick it up again

    entered, release = threading.Event(), threading.Event()
    real_search = tmdb.search

    def slow_search(parsed, kind):
        entered.set()
        release.wait(5)
        return real_search(parsed, kind)

    tmdb.search = slow_search
    poller = threading.Thread(target=p.poll_once)
    poller.start()
    assert entered.wait(5)

    resolver = threading.Thread(target=p.resolve, args=(t.hash, 72113))
    resolver.start()
    resolver.join(0.3)
    release.set()
    poller.join(5)
    resolver.join(5)

    assert store.get(t.hash).state == "ready"
    assert store.get(t.hash).chosen_tmdb_id == 72113


def test_one_item_crashing_does_not_block_the_rest_of_the_poll(env, monkeypatch):
    cfg, store, qbit, tmdb, downloads, staging = env
    bad = make_movie(downloads, LONGMEN)
    good = make_movie(downloads, PEGASUS)
    qbit.torrents = [bad, good]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    real_search = tmdb.search

    def explode_on_longmen(parsed, kind):
        if parsed.title_zh == "龙门飞甲":
            raise KeyError("boom")
        return real_search(parsed, kind)

    tmdb.search = explode_on_longmen
    build(cfg, store, qbit, tmdb).poll_once()
    assert store.get(bad.hash).state == "needs_you"
    assert "unexpected error" in store.get(bad.hash).reason
    assert store.get(good.hash).state == "ready"


# ---- review: only stops that can clear by themselves are retried -------------


def test_judgement_stop_is_not_reprocessed_every_poll(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, LONGMEN)
    qbit.torrents = [t]
    tmdb.results = {"龙门飞甲": [cand(3, "龙门飞甲", "Dragon Gate", 2011, 0.94)]}
    calls = []
    real = tmdb.search
    tmdb.search = lambda parsed, kind: calls.append(1) or real(parsed, kind)
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    p.poll_once()
    p.poll_once()
    assert len(calls) == 1 and store.get(t.hash).state == "needs_you"


def test_tmdb_outage_is_retried_by_the_next_poll(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    tmdb.fail = True
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    assert store.get(t.hash).state == "needs_you"
    tmdb.restore()
    p.poll_once()
    assert store.get(t.hash).state == "ready"


def test_destination_conflict_is_retried_once_the_old_folder_is_gone(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    blocker = staging / "Movies/飞驰人生 (2019)/飞驰人生 (2019).mkv"
    blocker.parent.mkdir(parents=True)
    blocker.write_bytes(b"older release, not yet moved")
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    assert store.get(t.hash).state == "needs_you"
    blocker.unlink()  # the human moved the older version to the library
    p.poll_once()
    assert store.get(t.hash).state == "ready"


def test_manual_search_replaces_candidates_under_the_pipeline(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, LONGMEN)
    qbit.torrents = [t]
    tmdb.results = {
        "龙门飞甲": [cand(3, "龙门飞甲", "Dragon Gate", 2011, 0.94)],
        "Dragon Inn": [cand(5, "龙门客栈", "Dragon Inn", 1967, 0.5)],
    }
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    found = p.search(t.hash, "Dragon Inn")
    assert [c.tmdb_id for c in found] == [5]
    p.poll_once()
    assert [c.tmdb_id for c in store.get_candidates(t.hash)] == [5]


# ---- review 2: human actions re-check the state under the pipeline lock -----

def _retryable_stop_then_slow_poll(env):
    """An item stopped for a TMDB outage, and a poll now re-processing it slowly."""
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    tmdb.fail = True
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    assert store.get(t.hash).state == "needs_you"
    tmdb.restore()

    entered, release = threading.Event(), threading.Event()
    real_search = tmdb.search

    def slow_search(parsed, kind):
        entered.set()
        release.wait(5)
        return real_search(parsed, kind)

    tmdb.search = slow_search
    poller = threading.Thread(target=p.poll_once)
    poller.start()
    assert entered.wait(5)
    return p, t, poller, release


def _run_blocked(action, release, poller):
    errors = []

    def call():
        try:
            action()
        except Exception as exc:  # collected for the assertion
            errors.append(exc)

    worker = threading.Thread(target=call)
    worker.start()
    worker.join(0.3)
    blocked = worker.is_alive()
    release.set()
    poller.join(5)
    worker.join(5)
    return blocked, errors


def test_ignore_waits_for_an_in_flight_poll(env):
    cfg, store, *_ , staging = env
    p, t, poller, release = _retryable_stop_then_slow_poll(env)
    blocked, errors = _run_blocked(lambda: p.ignore(t.hash), release, poller)
    assert blocked, "ignore must not change the item while a poll is filing it"
    # The poll filed it first; ignoring a filed item is refused, not half-applied.
    assert store.get(t.hash).state == "ready"
    assert [type(e) for e in errors] == [NotWaiting]


def test_resolve_after_the_poll_filed_it_is_refused_not_filed_twice(env):
    cfg, store, *_ , staging = env
    p, t, poller, release = _retryable_stop_then_slow_poll(env)
    _, errors = _run_blocked(lambda: p.resolve(t.hash, 1), release, poller)
    assert [type(e) for e in errors] == [NotWaiting]
    assert store.get(t.hash).chosen_tmdb_id is None
    assert len(list((staging / "Movies").iterdir())) == 1


def test_ignore_of_a_waiting_item_still_works(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, LONGMEN)
    qbit.torrents = [t]
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    p.ignore(t.hash)
    assert store.get(t.hash).state == "ignored"


# ---- review 2: stops that can never clear, yearless picks, secrets -----------

def test_a_link_escaping_staging_stops_without_retrying(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    elsewhere = downloads.parent / "elsewhere"
    elsewhere.mkdir()
    (staging / "Movies").symlink_to(elsewhere)
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    item = store.get(t.hash)
    assert item.state == "needs_you" and "outside" in item.reason and item.retry is False
    assert not any(elsewhere.iterdir())


def test_resolving_to_a_yearless_entry_stops_instead_of_naming_a_none_folder(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", None, 0.95)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    assert store.get(t.hash).state == "needs_you"
    p.resolve(t.hash, 1)
    item = store.get(t.hash)
    assert item.state == "needs_you" and "year" in item.reason
    assert not any(staging.rglob("*.mkv"))


def test_unexpected_error_text_never_carries_a_secret(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    cfg = replace(cfg, tmdb_api_key="tmdb-secret-123", qb_password="qb-secret-456")
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]

    def leaky(parsed, kind):
        raise RuntimeError("GET https://api/search?api_key=tmdb-secret-123 pw=qb-secret-456")

    tmdb.search = leaky
    build(cfg, store, qbit, tmdb).poll_once()
    reason = store.get(t.hash).reason
    assert "tmdb-secret-123" not in reason and "qb-secret-456" not in reason
    assert "RuntimeError" in reason


def test_filing_a_torrent_records_what_the_scan_saw(env):
    # The Torrents page reads the guess, size and count from the database, so
    # a filed row that never recorded them renders as a row nasflow could not
    # read -- which is what the Filed tab, the re-push surface, is made of.
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_season(downloads, BM_S06, episodes=3)
    qbit.torrents = [t]
    tmdb.results = {"Black Mirror": [cand(2, "黑镜", "Black Mirror", 2011, 0.96, "tv")]}
    build(cfg, store, qbit, tmdb).poll_once()
    item = store.get(t.hash)
    assert item.state == "ready" and item.kind == "tv"
    assert item.video_count == 3
    assert item.total_bytes == sum(p.stat().st_size for p in (downloads / BM_S06).iterdir())


def test_filing_keeps_a_guess_a_later_scan_cannot_confirm(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_junk(downloads, JUNK)
    store.upsert_discovered(t)
    store.set_scan(t.hash, "movie", 1, 8_000_000_000)  # what triage saw
    qbit.torrents = [t]
    build(cfg, store, qbit, tmdb).poll_once()
    item = store.get(t.hash)
    assert item.kind == "movie"  # a scan finding no video says nothing new
    assert item.video_count == 0 and item.total_bytes == 0


def test_filing_a_source_that_is_gone_records_no_scan_facts(env):
    # "nasflow couldn't read it" and "nasflow read it and found nothing" are
    # different rows on the Torrents page -- three dashes against 0 B / 0 --
    # and a path that isn't there is the first of those. `scan_content` reports
    # it as content with no videos, so only not recording keeps the row honest.
    cfg, store, qbit, tmdb, downloads, staging = env
    gone = Torrent("G", "Gone.2019.1080p", "/downloads/Gone.2019.1080p", "/downloads/",
                   "seeding", 1.0, 0)
    store.upsert_discovered(gone)  # sent by the owner; its folder has since left
    qbit.torrents = [gone]
    build(cfg, store, qbit, tmdb).poll_once()
    item = store.get("G")
    assert item.state == "needs_you" and item.reason  # it still stops, with a reason
    assert item.video_count is None and item.total_bytes == 0


# ---- the first-poll backlog pass: parked for a human, never filed unasked ----

def test_first_poll_parks_existing_torrents_as_pending(untriaged):
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    old = make_movie(downloads, PEGASUS)
    qbit.torrents = [old]
    build(cfg, store, qbit, tmdb).poll_once()
    item = store.get(old.hash)
    assert item.state == "pending" and "before" in item.reason
    assert not any(staging.rglob("*.mkv"))


def test_the_backlog_pass_scans_each_torrent_once(untriaged):
    # the guess, size and count the table shows, without a walk per request
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    old = make_season(downloads, BM_S06, episodes=3)
    qbit.torrents = [old]
    build(cfg, store, qbit, tmdb).poll_once()
    item = store.get(old.hash)
    assert item.kind == "tv" and item.video_count == 3 and item.total_bytes > 0


def test_a_pending_row_stays_inert_over_many_polls(untriaged):
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    old = make_movie(downloads, PEGASUS)
    qbit.torrents = [old]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.99)]}
    p = build(cfg, store, qbit, tmdb)
    for _ in range(3):
        p.poll_once()
    assert store.get(old.hash).state == "pending"
    assert not any(staging.rglob("*.mkv"))
    assert tmdb.searches == []  # no TMDB request is spent on a row awaiting triage


def test_an_unreadable_torrent_still_becomes_a_pending_row(untriaged):
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    gone = Torrent("G", "Gone.2019.1080p", "/elsewhere/Gone.2019.1080p", "/elsewhere/",
                   "seeding", 1.0, 1700000000)
    qbit.torrents = [gone]
    build(cfg, store, qbit, tmdb).poll_once()
    item = store.get("G")
    assert item.state == "pending" and item.video_count is None


def test_torrents_finishing_after_the_backlog_pass_are_filed(untriaged):
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()  # nothing finished yet: the backlog is empty, but marked
    new = make_movie(downloads, PEGASUS)
    qbit.torrents = [new]
    p.poll_once()
    assert store.get(new.hash).state == "ready"


def test_the_backlog_pass_waits_for_qbittorrent_to_answer(untriaged):
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    p = build(cfg, store, qbit, tmdb)
    qbit.fail = True
    p.poll_once()
    qbit.fail = False
    old = make_movie(downloads, PEGASUS)
    qbit.torrents = [old]
    p.poll_once()
    assert store.get(old.hash).state == "pending"


def test_the_backlog_pass_runs_once_per_database(untriaged):
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    build(cfg, store, qbit, tmdb).poll_once()
    new = make_movie(downloads, PEGASUS)
    qbit.torrents = [new]
    build(cfg, store, qbit, tmdb).poll_once()  # e.g. after a container restart
    assert store.get(new.hash).state == "ready"


def test_the_backlog_pass_waits_while_qbittorrent_is_still_checking(untriaged):
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    p = build(cfg, store, qbit, tmdb)
    early = make_movie(downloads, PEGASUS)
    qbit.torrents, qbit.checking = [], True  # just restarted: nothing counts as completed yet
    p.poll_once()
    assert store.get(early.hash) is None
    qbit.torrents, qbit.checking = [early], False
    p.poll_once()
    assert store.get(early.hash).state == "pending"
    assert not any(staging.rglob("*.mkv"))


def test_upgrading_an_existing_database_keeps_every_item_as_it_was(untriaged):
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    ready = make_movie(downloads, PEGASUS)
    ignored = make_movie(downloads, "Not.A.Movie.2020.1080p")
    waiting = make_movie(downloads, "Some.Unknown.Film.2021.1080p")
    for t in (ready, ignored, waiting):
        store.upsert_discovered(t)
    store.set_state(ready.hash, "ready")
    store.set_state(ignored.hash, "ignored", reason="marked not media")
    store.set_resolution(waiting.hash, 1)
    store.set_state(waiting.hash, "needs_you", reason="2 close matches")
    qbit.torrents = [ready, ignored, waiting]
    build(cfg, store, qbit, tmdb).poll_once()
    assert store.get(ready.hash).state == "ready"
    assert store.get(ignored.hash).state == "ignored"
    assert store.get(waiting.hash).state == "needs_you"
    assert store.get(waiting.hash).chosen_tmdb_id == 1
    assert store.get_flag(BACKLOG_FLAG) is True


@pytest.mark.parametrize("state", ["identifying", "needs_you", "ready", "done", "ignored"])
def test_a_database_holding_any_acted_on_row_is_left_alone(untriaged, state):
    # these states mean nasflow has already done something with the row, so
    # the pass marks nothing and files nothing
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    existing = make_movie(downloads, LONGMEN)
    store.upsert_discovered(existing)
    store.set_state(existing.hash, state)
    newcomer = make_movie(downloads, PEGASUS)
    qbit.torrents = [existing, newcomer]
    build(cfg, store, qbit, tmdb).poll_once()
    assert store.get_flag(BACKLOG_FLAG) is True
    assert store.get(existing.hash).state == state
    assert store.get(newcomer.hash) is None  # the pass marked nothing


def test_a_database_that_never_started_a_sweep_predates_triage(untriaged):
    # Rows, but no sweep ever begun: nasflow wrote these before triage existed,
    # so whatever state they are in is one it reached rather than a park. The
    # started flag is the only thing that tells this apart from a sweep that
    # was interrupted -- the row states cannot, and a "discovered" row is the
    # case where they look identical.
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    existing = make_movie(downloads, LONGMEN)
    store.upsert_discovered(existing)  # mid-flight when the old version stopped
    newcomer = make_movie(downloads, PEGASUS)
    qbit.torrents = [existing, newcomer]
    build(cfg, store, qbit, tmdb).poll_once()
    assert store.get_flag(BACKLOG_FLAG) is True
    assert store.get(existing.hash).state == "discovered"
    assert store.get(newcomer.hash) is None  # the pass parked nothing


def test_a_discovered_row_from_a_mid_sweep_send_is_left_alone(untriaged):
    # The owner sends a parked row while the sweep is still walking folders,
    # which leaves it "discovered". Re-parking it on resume would ask about
    # something they have already answered and forget the push.
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    sent = make_movie(downloads, PEGASUS)
    unreached = make_movie(downloads, LONGMEN)
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.99)]}
    store.set_flag(BACKLOG_STARTED)  # the sweep had begun
    store.upsert_discovered(sent)  # and `send` left this behind
    qbit.torrents = [sent, unreached]

    p = build(cfg, store, qbit, tmdb)
    p.poll_once()  # the sweep resumes
    assert store.get(sent.hash).state == "discovered"
    assert store.get(unreached.hash).state == "pending"
    assert store.get_flag(BACKLOG_FLAG) is True

    p.poll_once()  # the push is honoured, and nothing else is filed
    assert store.get(sent.hash).state == "ready"
    assert store.get(unreached.hash).state == "pending"


def test_a_resumed_sweep_keeps_a_decision_made_while_it_ran(untriaged):
    # Skip is reachable between two of the sweep's folder walks, because the
    # sweep takes the lock per torrent. The resume must park what it never
    # reached without touching what the owner settled in the meantime.
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    skipped = make_movie(downloads, PEGASUS)
    unreached = make_movie(downloads, LONGMEN)
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.99)]}
    qbit.torrents = [skipped, unreached]
    p = build(cfg, store, qbit, tmdb)

    store.set_flag(BACKLOG_STARTED)
    store.park_pending(skipped, reason="finished before nasflow started")
    p.skip([skipped.hash])

    p.poll_once()  # the sweep resumes
    assert store.get(skipped.hash).state == "ignored"
    assert "skipped by you" in store.get(skipped.hash).reason
    assert store.get(unreached.hash).state == "pending"
    assert store.get_flag(BACKLOG_FLAG) is True

    p.poll_once()
    assert store.get(skipped.hash).state == "ignored"
    assert not any(staging.rglob("*.mkv"))
    assert tmdb.searches == []


def test_a_resumed_sweep_does_not_walk_a_folder_it_already_scanned(untriaged):
    # Leaving a row alone covers what the sweep recorded about it, not just its
    # state: re-walking is the expensive half of a sweep, and the guess, size
    # and count are what the Torrents page shows for it.
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    scanned = make_movie(downloads, PEGASUS)
    unreached = make_movie(downloads, LONGMEN)
    qbit.torrents = [scanned, unreached]

    store.set_flag(BACKLOG_STARTED)
    store.park_pending(scanned, reason="finished before nasflow started")
    store.set_scan(scanned.hash, "tv", 14, 63_000_000_000)  # what its walk found

    build(cfg, store, qbit, tmdb).poll_once()  # the sweep resumes

    item = store.get(scanned.hash)
    assert (item.kind, item.video_count, item.total_bytes) == ("tv", 14, 63_000_000_000)
    assert store.get(unreached.hash).video_count == 1  # and the rest were walked


def test_an_interrupted_backlog_pass_carries_on_with_the_rest(untriaged):
    # A crash partway through a long sweep leaves rows and the started flag
    # behind, but no end flag. The torrents it never reached must not then be
    # met as new and filed: that is the one outcome this feature exists to
    # prevent.
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    swept = make_movie(downloads, LONGMEN)
    unswept = make_movie(downloads, PEGASUS)
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.99)]}
    store.set_flag(BACKLOG_STARTED)
    store.upsert_discovered(swept)
    store.set_state(swept.hash, "pending", reason="finished before nasflow started")
    qbit.torrents = [swept, unswept]

    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    p.poll_once()  # a pass that gave up would have filed the unswept row here

    assert store.get(unswept.hash).state == "pending"
    assert store.get(swept.hash).state == "pending"
    assert store.get_flag(BACKLOG_FLAG) is True
    assert not any(staging.rglob("*.mkv"))
    assert tmdb.searches == []


def test_a_resumed_sweep_scans_the_row_its_stop_caught_mid_park(untriaged):
    # The row a hard stop caught between its park and its scan is parked but
    # unscanned, and the page dashes an unscanned row as one nasflow could not
    # read. Left that way it reads as "skip me" when the folder is fine, so a
    # resumed sweep fills in the facts without touching the decision.
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    caught = make_movie(downloads, LONGMEN)
    store.set_flag(BACKLOG_STARTED)
    store.park_pending(caught, reason="finished before nasflow started")
    qbit.torrents = [caught]

    p = build(cfg, store, qbit, tmdb)
    p.poll_once()

    item = store.get(caught.hash)
    assert item.state == "pending"
    assert item.video_count == 1
    assert item.total_bytes == 8_000_000_000
    assert tmdb.searches == []


def test_a_crash_mid_scan_still_leaves_its_row_pending(untriaged, monkeypatch):
    # Stands in for a hard process stop (container restart, OOM kill, NAS
    # reboot) landing inside the filesystem walk itself, which is where
    # almost all of the sweep's wall-clock time goes. scan_content never
    # raises in production (os.walk swallows errors), so this is not an
    # exception-handling test -- raising here is only the available way to
    # simulate "the sweep did not get past this torrent" in-process.
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    crashing = make_movie(downloads, LONGMEN)
    unswept = make_movie(downloads, PEGASUS)
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.99)]}
    qbit.torrents = [crashing, unswept]

    def crash(self, torrent):
        raise RuntimeError("process died")

    monkeypatch.setattr(Pipeline, "_scan_for_triage", crash)

    p = build(cfg, store, qbit, tmdb)
    with pytest.raises(RuntimeError):
        p.poll_once()

    # The park is a single commit, and it runs before the walk.
    assert store.get(crashing.hash).state == "pending"
    assert store.get(unswept.hash) is None  # the sweep never reached it

    monkeypatch.undo()  # the restarted process resumes with a working scan
    p.poll_once()

    assert store.get(unswept.hash).state == "pending"
    assert store.get(crashing.hash).state == "pending"
    assert store.get_flag(BACKLOG_FLAG) is True
    assert not any(staging.rglob("*.mkv"))
    assert tmdb.searches == []


def test_a_hard_stop_cannot_leave_a_backlog_row_half_parked(untriaged, monkeypatch):
    # The sweep parks a row in one statement. Recording it as "discovered" and
    # then updating it to "pending" would be two commits, and a hard stop in
    # the gap leaves a durable "discovered" row behind; refusing `set_state`
    # stands in for dying there.
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    old = make_movie(downloads, PEGASUS)
    qbit.torrents = [old]

    def refuse(*args, **kwargs):
        raise AssertionError("the backlog pass must park a row in one statement")

    monkeypatch.setattr(Store, "set_state", refuse)
    build(cfg, store, qbit, tmdb).poll_once()

    assert store.get(old.hash).state == "pending"


def test_a_skip_during_an_unfinished_sweep_keeps_the_rest_unfiled(untriaged, monkeypatch):
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    first = make_movie(downloads, LONGMEN)
    unswept = make_movie(downloads, PEGASUS)
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.99)]}
    qbit.torrents = [first, unswept]
    p = build(cfg, store, qbit, tmdb)

    def skip_then_die(self, torrent):   # the owner skips a row, then the NAS reboots
        self.skip([torrent.hash])
        raise RuntimeError("process died")

    monkeypatch.setattr(Pipeline, "_scan_for_triage", skip_then_die)
    with pytest.raises(RuntimeError):
        p.poll_once()
    monkeypatch.undo()

    p.poll_once()  # restart: the gate used to see "ignored" and set the flag
    p.poll_once()  # and this used to file everything the sweep never reached
    assert store.get(unswept.hash).state == "pending"
    assert not any(staging.rglob("*.mkv"))


# ---- the two decisions: send into the pipeline, or skip for good ------------

def test_send_resets_a_pending_row_and_the_next_poll_files_it(untriaged):
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    old = make_movie(downloads, PEGASUS)
    qbit.torrents = [old]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.99)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    assert p.send([old.hash]) == BulkResult(applied=[old.hash], rejected=[])
    assert store.get(old.hash).state == "discovered"
    p.poll_once()
    assert store.get(old.hash).state == "ready"
    assert (staging / "Movies/飞驰人生 (2019)/飞驰人生 (2019).mkv").exists()


def test_send_forgets_a_previous_answer(env):
    # a filed item re-pushed must be asked about again, not re-filed to the
    # same place on the strength of the answer that was wrong
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, LONGMEN)
    qbit.torrents = [t]
    tmdb.results = {"龙门飞甲": [cand(72113, "龙门飞甲", "Dragon Gate", 2011, 0.94)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    p.resolve(t.hash, 72113)
    assert store.get(t.hash).state == "ready"
    p.send([t.hash])
    assert store.get(t.hash).chosen_tmdb_id is None and store.get(t.hash).dest_root is None
    assert store.get_candidates(t.hash) == []


def test_sending_a_ready_item_leaves_its_staging_folder_alone(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    folder = staging / "Movies/飞驰人生 (2019)"
    link = folder / "飞驰人生 (2019).mkv"
    source = downloads / PEGASUS / f"{PEGASUS}.mkv"
    p.send([t.hash])
    assert store.get(t.hash).state == "discovered" and store.get(t.hash).dest_root is None
    p.poll_once()
    assert tmdb.searches == ["Pegasus", "Pegasus"]  # genuinely asked again
    # nasflow deletes nothing: the link it made is still the same name for the
    # same bytes, so re-identifying to the same title just re-files the row.
    assert link.stat().st_ino == source.stat().st_ino
    assert store.get(t.hash).state == "ready"
    assert store.get(t.hash).dest_root == str(folder)


def test_send_refuses_an_item_being_identified(env):
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    store.set_state(t.hash, "identifying")
    result = p.send([t.hash])
    assert result.applied == [] and result.rejected[0][0] == t.hash
    assert "identified" in result.rejected[0][1]
    assert store.get(t.hash).state == "identifying"


def test_searching_a_pending_row_is_refused_and_spends_nothing(untriaged):
    # a pending hash is on the Torrents page, so it is discoverable; no TMDB
    # request may be spent on a row awaiting the owner's decision
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    old = make_movie(downloads, PEGASUS)
    qbit.torrents = [old]
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    with pytest.raises(NotWaiting):
        p.search(old.hash, "Pegasus")
    assert tmdb.searches == []
    assert store.get_candidates(old.hash) == []


def test_searching_a_waiting_row_still_works(env):
    # the board's Choose… dialog contract: the guard is for `pending` only
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, LONGMEN)
    qbit.torrents = [t]
    tmdb.results = {"Dragon Inn": [cand(5, "龙门客栈", "Dragon Inn", 1967, 0.5)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    assert store.get(t.hash).state == "needs_you"
    assert [c.tmdb_id for c in p.search(t.hash, "Dragon Inn")] == [5]


def test_skip_settles_a_pending_row(untriaged):
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    old = make_movie(downloads, PEGASUS)
    qbit.torrents = [old]
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    assert p.skip([old.hash]).applied == [old.hash]
    assert store.get(old.hash).state == "ignored" and "skipped by you" in store.get(old.hash).reason


def test_skip_refuses_a_ready_item(env):
    # its hardlinks are in staging; ignoring it would abandon an untracked folder
    cfg, store, qbit, tmdb, downloads, staging = env
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    result = p.skip([t.hash])
    assert result.applied == [] and "staging" in result.rejected[0][1]
    assert store.get(t.hash).state == "ready"


def test_a_bulk_action_applies_what_it_can_and_reports_the_rest(untriaged):
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    waiting = make_movie(downloads, PEGASUS)
    mid_flight = make_movie(downloads, LONGMEN)
    qbit.torrents = [waiting, mid_flight]
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    store.set_state(mid_flight.hash, "identifying")
    result = p.send([waiting.hash, mid_flight.hash, "no-such-hash"])
    assert result.applied == [waiting.hash]
    assert sorted(h for h, _ in result.rejected) == sorted([mid_flight.hash, "no-such-hash"])


def test_a_decision_survives_a_restart(untriaged):
    # the point of the whole feature: never ask twice
    cfg, store, qbit, tmdb, downloads, staging = untriaged
    a = make_movie(downloads, LONGMEN)
    b = make_movie(downloads, PEGASUS)
    qbit.torrents = [a, b]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.99)]}
    p = build(cfg, store, qbit, tmdb)
    p.poll_once()
    p.skip([a.hash])
    p.send([b.hash])
    store.close()

    reopened = Store(cfg.db_path)
    assert reopened.get(a.hash).state == "ignored"
    build(cfg, reopened, qbit, tmdb).poll_once()
    assert reopened.get(a.hash).state == "ignored"
    assert reopened.get(b.hash).state == "ready"


def test_last_poll_at_is_none_until_the_first_poll(env):
    cfg, store, qbit, tmdb, _, _ = env
    assert build(cfg, store, qbit, tmdb).last_poll_at is None


def test_last_poll_at_is_set_after_a_poll(env):
    cfg, store, qbit, tmdb, _, _ = env
    pipeline = build(cfg, store, qbit, tmdb)
    pipeline.poll_once()
    assert pipeline.last_poll_at is not None


def test_last_poll_at_is_set_even_when_qbittorrent_is_down(env):
    cfg, store, qbit, tmdb, _, _ = env
    qbit.fail = True
    pipeline = build(cfg, store, qbit, tmdb)
    pipeline.poll_once()
    assert pipeline.last_poll_at is not None  # the loop ran; qB has its own light

import shutil

from nasflow.db import STATES
from nasflow.qbit import Torrent
from nasflow.web.schemas import STATUS_LABELS

from .test_pipeline import cand, make_junk, make_movie

LONGMEN = "龙门飞甲.2011.HKG.1080p.国粤双语.简繁中字￡CMCT星辰"
PEGASUS = "飞驰人生.Pegasus.2019.BluRay.1080p.x265.10bit.MNHD-FRDS"
JUNK = "CE教学实例应用-由浅入深学习游戏修改 [全十课]"


def seed_needs_you(api) -> Torrent:
    client, pipeline, store, qbit, tmdb, downloads, staging = api
    t = make_movie(downloads, LONGMEN)
    qbit.torrents = [t]
    tmdb.results = {"龙门飞甲": [cand(72113, "龙门飞甲", "Dragon Gate", 2011, 0.94)]}
    pipeline.poll_once()
    return t


def test_board_groups_items_by_column(api):
    client = api[0]
    body = client.get("/api/board").json()
    assert set(body) == {"downloaded", "identifying", "needs_you", "ready"}


def test_needs_you_item_includes_candidates_and_reason(api):
    client = api[0]
    t = seed_needs_you(api)
    item = client.get("/api/board").json()["needs_you"][0]
    assert item["hash"] == t.hash
    assert item["reason"]
    assert item["candidates"][0]["reason"]
    assert item["candidates"][0]["tmdb_id"] == 72113


def test_needs_you_item_includes_planned_paths(api):
    client = api[0]
    seed_needs_you(api)
    item = client.get("/api/board").json()["needs_you"][0]
    assert item["planned_paths"]
    assert "龙门飞甲 (2011)" in item["planned_paths"][0]


def test_resolve_links_and_moves_card_to_ready(api):
    client, _, store, _, _, _, staging = api
    t = seed_needs_you(api)
    assert client.post(f"/api/items/{t.hash}/resolve", json={"tmdb_id": 72113}).status_code == 200
    assert client.get("/api/board").json()["ready"]
    assert (staging / "Movies/龙门飞甲 (2011)/龙门飞甲 (2011).mkv").exists()


def test_ignore_removes_from_needs_you(api):
    client = api[0]
    t = seed_needs_you(api)
    assert client.post(f"/api/items/{t.hash}/ignore").status_code == 200
    assert client.get("/api/board").json()["needs_you"] == []


def test_resolve_unknown_hash_returns_404(api):
    client = api[0]
    assert client.post("/api/items/nope/resolve", json={"tmdb_id": 1}).status_code == 404


def test_ignore_unknown_hash_returns_404(api):
    client = api[0]
    assert client.post("/api/items/nope/ignore").status_code == 404


def test_manual_search_proxies_tmdb(api):
    client, _, _, _, tmdb, _, _ = api
    t = seed_needs_you(api)
    tmdb.results["Dragon Inn"] = [cand(5, "龙门客栈", "Dragon Inn", 1967, 0.5)]
    body = client.get(f"/api/items/{t.hash}/search", params={"q": "Dragon Inn"}).json()
    assert [c["tmdb_id"] for c in body["candidates"]] == [5]


def test_manual_search_unknown_hash_returns_404(api):
    client = api[0]
    assert client.get("/api/items/nope/search", params={"q": "x"}).status_code == 404


def test_manual_search_of_a_pending_row_returns_409(api):
    client, pipeline, store, qbit, tmdb, downloads, staging = api
    t = make_movie(downloads, PEGASUS)
    store.upsert_discovered(t)
    store.set_state(t.hash, "pending", reason="finished before nasflow started")
    assert client.get(f"/api/items/{t.hash}/search", params={"q": "x"}).status_code == 409
    assert tmdb.searches == []


def test_board_never_exposes_secrets(api):
    client = api[0]
    seed_needs_you(api)
    text = client.get("/api/board").text
    assert "super-secret" not in text and "key-123" not in text


def test_discovered_items_appear_under_downloaded(api):
    client, pipeline, store, qbit, tmdb, downloads, staging = api
    t = make_junk(downloads, JUNK)
    store.upsert_discovered(t)
    assert client.get("/api/board").json()["downloaded"][0]["hash"] == t.hash


def test_done_and_ignored_do_not_appear_on_the_board(api):
    client, pipeline, store, qbit, tmdb, downloads, staging = api
    t = seed_needs_you(api)
    pipeline.ignore(t.hash)
    board = client.get("/api/board").json()
    assert all(not column for column in board.values())


def test_board_item_carries_its_release_name(api):
    client = api[0]
    t = seed_needs_you(api)
    assert client.get("/api/board").json()["needs_you"][0]["name"] == t.name


def test_resolve_refuses_an_item_that_is_not_waiting_for_you(api):
    client, pipeline, store, qbit, tmdb, downloads, staging = api
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    pipeline.poll_once()
    assert store.get(t.hash).state == "ready"
    assert client.post(f"/api/items/{t.hash}/resolve", json={"tmdb_id": 1}).status_code == 409


def test_manual_search_survives_the_next_poll(api):
    client, pipeline, store, qbit, tmdb, downloads, staging = api
    t = seed_needs_you(api)
    tmdb.results["Dragon Inn"] = [cand(5, "龙门客栈", "Dragon Inn", 1967, 0.5)]
    client.get(f"/api/items/{t.hash}/search", params={"q": "Dragon Inn"})
    pipeline.poll_once()
    assert client.get(f"/api/items/{t.hash}/preview", params={"tmdb_id": 5}).status_code == 200


def test_ignore_refuses_an_item_that_is_not_waiting_for_you(api):
    client, pipeline, store, qbit, tmdb, downloads, staging = api
    t = seed_needs_you(api)
    client.post(f"/api/items/{t.hash}/resolve", json={"tmdb_id": 72113})
    assert client.post(f"/api/items/{t.hash}/ignore").status_code == 409
    assert store.get(t.hash).state == "ready"


def test_health_before_any_check_has_run_is_ok_and_unknown(api):
    body = api[0].get("/api/health").json()
    assert body["ok"] is True
    assert {c["status"] for c in body["checks"]} == {"unknown"}
    assert all(c["checked_at"] is None for c in body["checks"])


def test_health_reflects_recorded_results(api, health):
    health.record("qbittorrent", "fail", "login rejected: check qb_password", 1761500000.0)
    body = api[0].get("/api/health").json()
    assert body["ok"] is False
    qb = next(c for c in body["checks"] if c["name"] == "qbittorrent")
    assert qb == {"name": "qbittorrent", "label": "qBittorrent", "status": "fail",
                  "detail": "login rejected: check qb_password", "checked_at": 1761500000.0}


def test_health_endpoint_runs_no_probe(api):
    client, _, _, qbit, tmdb, _, _ = api
    client.get("/api/health")
    assert qbit.calls == [] and tmdb.calls == []


def test_health_exposes_no_secret(api, health):
    health.record("qbittorrent", "fail", "login as u:super-secret rejected", 1.0)
    health.record("tmdb", "fail", "GET /configuration?api_key=key-123 failed", 2.0)
    response = api[0].get("/api/health")
    assert "super-secret" not in response.text and "key-123" not in response.text


def test_health_labels_come_from_the_server(api):
    labels = [c["label"] for c in api[0].get("/api/health").json()["checks"]]
    assert "qBittorrent" in labels and "TMDB" in labels


# ---- the Torrents page: pending rows, tab counts, send/skip -----------------


def seed_pending(api) -> Torrent:
    """A fresh install meeting one finished torrent: the backlog pass parks it."""
    client, pipeline, store, qbit, tmdb, downloads, staging = api
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    pipeline.poll_once()
    return t


def seed_ready(api) -> Torrent:
    """A fresh install whose backlog pass has already run, with a filed item."""
    client, pipeline, store, qbit, tmdb, downloads, staging = api
    pipeline.poll_once()  # nothing finished yet: marks the (empty) backlog
    t = make_movie(downloads, PEGASUS)
    qbit.torrents = [t]
    tmdb.results = {"Pegasus": [cand(1, "飞驰人生", "Pegasus", 2019, 0.95)]}
    pipeline.poll_once()
    return t


def test_every_state_has_a_status_label():
    # the All tab serves every state in STATES, and the row builder looks each
    # one's label up by key: an eighth state would 500 the tab, not render odd
    assert set(STATUS_LABELS) == set(STATES)


def test_torrents_defaults_to_the_pending_tab(triage_api):
    client = triage_api[0]
    t = seed_pending(triage_api)
    rows = client.get("/api/torrents").json()
    assert [row["hash"] for row in rows] == [t.hash]


def test_a_pending_row_carries_its_guess_size_and_count(triage_api):
    client = triage_api[0]
    seed_pending(triage_api)
    row = client.get("/api/torrents").json()[0]
    assert row["kind"] == "movie" and row["video_count"] == 1 and row["total_bytes"] > 0
    assert row["status"] == "pending" and row["status_label"] == "Awaiting decision"
    assert row["can_send"] is True and row["can_skip"] is True


def test_counts_are_returned_in_tab_order_with_labels(triage_api):
    client = triage_api[0]
    seed_pending(triage_api)
    body = client.get("/api/counts").json()
    assert [c["key"] for c in body] == ["pending", "filed", "skipped", "all"]
    assert [c["label"] for c in body][0] == "Awaiting decision"
    counted = {c["key"]: c["count"] for c in body}
    assert counted == {"pending": 1, "filed": 0, "skipped": 0, "all": 1}


def test_the_q_parameter_filters_by_name(triage_api):
    client, pipeline, store, qbit, tmdb, downloads, staging = triage_api
    qbit.torrents = [make_movie(downloads, PEGASUS), make_movie(downloads, LONGMEN)]
    pipeline.poll_once()
    rows = client.get("/api/torrents", params={"q": "飞驰"}).json()
    assert [row["name"] for row in rows] == [PEGASUS]


def test_an_unknown_tab_is_a_404(triage_api):
    client = triage_api[0]
    assert client.get("/api/torrents", params={"status": "bogus"}).status_code == 404


def test_board_items_appear_only_under_all(triage_api):
    client, pipeline, store, qbit, tmdb, downloads, staging = triage_api
    pipeline.poll_once()  # nothing finished yet: marks the (empty) backlog
    t = make_movie(downloads, LONGMEN)
    qbit.torrents = [t]
    tmdb.results = {"龙门飞甲": [cand(72113, "龙门飞甲", "Dragon Gate", 2011, 0.94)]}
    pipeline.poll_once()
    assert store.get(t.hash).state == "needs_you"
    assert client.get("/api/torrents", params={"status": "pending"}).json() == []
    assert len(client.get("/api/torrents", params={"status": "all"}).json()) == 1


def test_a_ready_row_cannot_be_skipped(triage_api):
    client, pipeline, store, qbit, tmdb, downloads, staging = triage_api
    t = seed_ready(triage_api)
    assert store.get(t.hash).state == "ready"
    rows = client.get("/api/torrents", params={"status": "all"}).json()
    row = next(r for r in rows if r["hash"] == t.hash)
    assert row["can_send"] is True and row["can_skip"] is False


def test_send_returns_what_it_applied_and_what_it_refused(triage_api):
    client = triage_api[0]
    t = seed_pending(triage_api)
    body = client.post("/api/torrents/send", json={"hashes": [t.hash, "nope"]}).json()
    assert body["applied"] == [t.hash]
    assert body["rejected"] == [{"hash": "nope", "reason": "unknown item"}]


def test_skip_moves_a_pending_row_to_the_skipped_tab(triage_api):
    client = triage_api[0]
    t = seed_pending(triage_api)
    body = client.post("/api/torrents/skip", json={"hashes": [t.hash]}).json()
    assert body == {"applied": [t.hash], "rejected": []}
    assert client.get("/api/torrents", params={"status": "pending"}).json() == []
    skipped = client.get("/api/torrents", params={"status": "skipped"}).json()
    assert [row["hash"] for row in skipped] == [t.hash]


def test_an_empty_hash_list_is_a_200_with_nothing_applied(triage_api):
    client = triage_api[0]
    response = client.post("/api/torrents/send", json={"hashes": []})
    assert response.status_code == 200
    assert response.json() == {"applied": [], "rejected": []}


def test_torrents_needs_no_filesystem(triage_api):
    # the rows are a database read; a vanished downloads folder must not 500
    client, pipeline, store, qbit, tmdb, downloads, staging = triage_api
    seed_pending(triage_api)
    shutil.rmtree(downloads)
    assert client.get("/api/torrents").status_code == 200

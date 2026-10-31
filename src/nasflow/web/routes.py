"""HTTP handlers. No business logic — every action delegates to Pipeline."""

from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, HTTPException

from ..health import HealthRegistry
from ..layout import plan_links
from ..models import Identification
from ..naming import parse_release_name
from ..pathmap import to_host_path
from ..pipeline import NotWaiting, can_send, can_skip
from ..scan import scan_content
from ..tmdb import TmdbUnavailable
from .schemas import (
    COLUMN_LABELS,
    COLUMNS,
    STATE_TO_COLUMN,
    STATUS_LABELS,
    TAB_LABELS,
    TAB_STATES,
    TABS,
    BulkOut,
    CandidateOut,
    ColumnOut,
    CountOut,
    HashesIn,
    HealthCheckOut,
    HealthOut,
    ItemOut,
    MetaOut,
    PreviewOut,
    RejectionOut,
    ResolveIn,
    SearchOut,
    TorrentRowOut,
)


def build_router(pipeline, store, cfg, health: HealthRegistry | None = None) -> APIRouter:
    router = APIRouter()
    registry = health if health is not None else HealthRegistry(())

    def _require(hash_: str):
        item = store.get(hash_)
        if item is None:
            raise HTTPException(status_code=404, detail="unknown item")
        return item

    def _content_for(item):
        try:
            source = to_host_path(
                item.content_path, cfg.container_downloads_prefix, cfg.downloads_root
            )
        except ValueError:
            return None
        return scan_content(source, cfg.media)

    def _preview_paths(item, content, candidate) -> list[str]:
        """What filing this item as `candidate` would create. Plans only; links nothing."""
        if candidate is None or content is None or content.kind == "unknown":
            return []
        kind = item.kind or content.kind
        links = plan_links(content, Identification(candidate, kind), cfg.staging_root, cfg.layout)
        return [str(link.dest) for link in links]

    def _to_out(item, *, detailed: bool) -> ItemOut:
        candidates = store.get_candidates(item.hash) if detailed else []
        content = _content_for(item) if detailed else None
        parsed = parse_release_name(item.name) if detailed else None
        return ItemOut(
            hash=item.hash,
            name=item.name,
            state=item.state,
            kind=item.kind,
            reason=item.reason,
            chosen_tmdb_id=item.chosen_tmdb_id,
            dest_root=item.dest_root,
            candidates=[CandidateOut(**_candidate_fields(c)) for c in candidates],
            planned_paths=(
                _preview_paths(item, content, candidates[0] if candidates else None)
                if detailed
                else []
            ),
            video_count=len(content.videos) if content else 0,
            total_bytes=sum(v.size for v in content.videos) if content else 0,
            classification_reason=content.reason if content else "",
            parsed_title_en=parsed.title_en if parsed else None,
            parsed_title_zh=parsed.title_zh if parsed else None,
            parsed_year=parsed.year if parsed else None,
        )

    @router.get("/api/meta")
    def meta() -> MetaOut:
        return MetaOut(
            columns=[ColumnOut(key=key, label=COLUMN_LABELS[key]) for key in COLUMNS],
            poster_base=cfg.tmdb_image_base,
        )

    @router.get("/api/health")
    def health_() -> HealthOut:
        """The checker's last snapshot. Probes nothing, so this is free to poll."""
        return HealthOut(
            ok=registry.overall_ok,
            checks=[HealthCheckOut(**asdict(result)) for result in registry.snapshot()],
        )

    @router.get("/api/board")
    def board() -> dict[str, list[ItemOut]]:
        grouped: dict[str, list[ItemOut]] = {column: [] for column in COLUMNS}
        for item in store.all_items():
            column = STATE_TO_COLUMN.get(item.state)
            if column is None:
                continue
            grouped[column].append(_to_out(item, detailed=column == "needs_you"))
        return grouped

    @router.get("/api/torrents")
    def torrents(status: str = "pending", q: str = "") -> list[TorrentRowOut]:
        """A database read only: the guess, size and count were persisted by
        the backlog scan, so this path never touches the filesystem."""
        if status not in TAB_STATES:
            raise HTTPException(status_code=404, detail="unknown tab")
        return [_torrent_row(item) for item in store.items_for(TAB_STATES[status], q)]

    @router.get("/api/counts")
    def counts() -> list[CountOut]:
        by_state = store.counts_by_state()
        return [
            CountOut(
                key=tab,
                label=TAB_LABELS[tab],
                count=sum(by_state.get(state, 0) for state in TAB_STATES[tab]),
            )
            for tab in TABS
        ]

    @router.post("/api/torrents/send")
    def send_torrents(body: HashesIn) -> BulkOut:
        return _bulk_out(pipeline.send(body.hashes))

    @router.post("/api/torrents/skip")
    def skip_torrents(body: HashesIn) -> BulkOut:
        return _bulk_out(pipeline.skip(body.hashes))

    @router.post("/api/items/{hash_}/resolve")
    def resolve(hash_: str, body: ResolveIn) -> dict[str, str]:
        _require(hash_)
        try:
            pipeline.resolve(hash_, body.tmdb_id)
        except NotWaiting as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"state": store.get(hash_).state}

    @router.post("/api/items/{hash_}/ignore")
    def ignore(hash_: str) -> dict[str, str]:
        _require(hash_)
        try:
            pipeline.ignore(hash_)
        except NotWaiting as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"state": store.get(hash_).state}

    @router.get("/api/items/{hash_}/preview")
    def preview(hash_: str, tmdb_id: int) -> PreviewOut:
        item = _require(hash_)
        matches = [c for c in store.get_candidates(hash_) if c.tmdb_id == tmdb_id]
        if not matches:
            raise HTTPException(status_code=404, detail="not one of this item's candidates")
        return PreviewOut(paths=_preview_paths(item, _content_for(item), matches[0]))

    @router.get("/api/items/{hash_}/search")
    def search(hash_: str, q: str) -> SearchOut:
        _require(hash_)
        try:
            found = pipeline.search(hash_, q)
        except NotWaiting as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except TmdbUnavailable as exc:
            raise HTTPException(status_code=503, detail=f"TMDB unavailable: {exc}") from exc
        return SearchOut(candidates=[CandidateOut(**_candidate_fields(c)) for c in found])

    return router


def _candidate_fields(candidate) -> dict:
    fields = asdict(candidate)
    fields.pop("kind", None)
    return fields


def _torrent_row(item) -> TorrentRowOut:
    return TorrentRowOut(
        hash=item.hash,
        name=item.name,
        kind=item.kind,
        video_count=item.video_count,
        total_bytes=item.total_bytes,
        completed_on=item.completed_on,
        status=item.state,
        status_label=STATUS_LABELS[item.state],
        reason=item.reason,
        dest_root=item.dest_root,
        can_send=can_send(item.state),
        can_skip=can_skip(item.state),
    )


def _bulk_out(result) -> BulkOut:
    return BulkOut(
        applied=result.applied,
        rejected=[RejectionOut(hash=h, reason=reason) for h, reason in result.rejected],
    )

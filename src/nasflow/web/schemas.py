"""Response models for the board API.

Deliberately explicit rather than serializing internal dataclasses: the board
should only ever see what it needs, so a secret or an internal path cannot
leak by someone adding a field to `Config` or `Item`.
"""

from __future__ import annotations

from pydantic import BaseModel

from ..db import STATES

# The Torrents page's filter tabs, and the states behind each one. "all"
# spans every state the board also shows, so a row in flight never vanishes.
TABS: tuple[str, ...] = ("pending", "filed", "skipped", "all")

TAB_LABELS = {
    "pending": "Awaiting decision",
    "filed": "Filed",
    "skipped": "Skipped",
    "all": "All",
}

TAB_STATES: dict[str, list[str]] = {
    "pending": ["pending"],
    "filed": ["done"],
    "skipped": ["ignored"],
    "all": list(STATES),
}

# One label per persisted state, so the same row reads the same way on the
# board and in the Torrents table. `done`/`ignored` reuse the tab wording
# above because they are each exactly one tab's states.
STATUS_LABELS = {
    "discovered": "Downloaded",
    "pending": "Awaiting decision",
    "identifying": "Identifying",
    "needs_you": "Needs you",
    "ready": "Ready to move",
    "done": "Filed",
    "ignored": "Skipped",
}

# Internal state -> board column. `done` and `ignored` have no column: they
# have left the board.
STATE_TO_COLUMN = {
    "discovered": "downloaded",
    "identifying": "identifying",
    "needs_you": "needs_you",
    "ready": "ready",
}

COLUMNS = ("downloaded", "identifying", "needs_you", "ready")

# Display text lives with the column keys, so the front end renders whatever
# the server sends and never carries its own copy.
COLUMN_LABELS = {
    "downloaded": "Downloaded",
    "identifying": "Identifying",
    "needs_you": "Needs you",
    "ready": "Ready to move",
}


class CandidateOut(BaseModel):
    tmdb_id: int
    title_zh: str | None
    title_en: str
    year: int | None
    overview: str
    poster_path: str | None
    score: float
    reason: str


class ItemOut(BaseModel):
    hash: str
    name: str
    state: str
    kind: str | None
    reason: str
    chosen_tmdb_id: int | None
    dest_root: str | None
    candidates: list[CandidateOut] = []
    planned_paths: list[str] = []
    video_count: int = 0
    total_bytes: int = 0
    classification_reason: str = ""
    parsed_title_en: str | None = None
    parsed_title_zh: str | None = None
    parsed_year: int | None = None


class ResolveIn(BaseModel):
    tmdb_id: int


class SearchOut(BaseModel):
    candidates: list[CandidateOut]


class ColumnOut(BaseModel):
    key: str
    label: str


class MetaOut(BaseModel):
    columns: list[ColumnOut]
    poster_base: str


class PreviewOut(BaseModel):
    paths: list[str]


class HealthCheckOut(BaseModel):
    name: str
    label: str
    status: str  # "ok" | "fail" | "unknown"
    detail: str
    checked_at: float | None


class HealthOut(BaseModel):
    # False only on an actual failure: a check nobody has run yet is not red.
    ok: bool
    checks: list[HealthCheckOut]


class TorrentRowOut(BaseModel):
    hash: str
    name: str
    kind: str | None
    video_count: int | None
    total_bytes: int
    completed_on: int
    status: str
    status_label: str
    reason: str
    dest_root: str | None
    can_send: bool
    can_skip: bool


class CountOut(BaseModel):
    key: str
    label: str
    count: int


class HashesIn(BaseModel):
    hashes: list[str]


class RejectionOut(BaseModel):
    hash: str
    reason: str


class BulkOut(BaseModel):
    applied: list[str]
    rejected: list[RejectionOut]

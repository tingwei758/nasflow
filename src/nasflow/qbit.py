"""qBittorrent WebUI client.

nasflow polls this rather than using qBittorrent's AutoRun hook, for two reasons:
the hook would run inside qBittorrent's own container and depend on whatever
binaries that image ships, and — more importantly — the filesystem cannot tell
a finished download from an unfinished one. Partial files carry no marker, and
a multi-file torrent is moved one file at a time. Only the API knows.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

_TIMEOUT = httpx.Timeout(15.0)

# States meaning "all data is written and settled". `moving` and `checking*`
# are excluded: the files are still in flight.
_FINISHED_STATES = frozenset(
    {
        "uploading",
        "stalledUP",
        "pausedUP",
        "stoppedUP",
        "queuedUP",
        "forcedUP",
        "seeding",
    }
)

# States where qBittorrent is still settling a torrent's data: rechecking it
# (including the recheck of every torrent after a restart) or moving it.
_IN_FLIGHT_PREFIXES = ("checking", "moving")


class QbitUnavailable(RuntimeError):
    """qBittorrent could not be reached or refused us. Retryable."""


@dataclass(frozen=True)
class Torrent:
    hash: str
    name: str
    content_path: str
    save_path: str
    state: str
    progress: float
    completed_on: int


class QbitClient:
    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        client: httpx.Client | None = None,
    ):
        self._base = base_url.rstrip("/")
        self._username = username
        self._password = password
        self._client = client or httpx.Client(timeout=_TIMEOUT)
        self._authenticated = False

    def _login(self) -> None:
        try:
            response = self._client.post(
                f"{self._base}/api/v2/auth/login",
                data={"username": self._username, "password": self._password},
                headers={"Referer": self._base},
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise QbitUnavailable(f"login request failed: {exc}") from exc

        if "Ok." not in response.text:
            raise QbitUnavailable("login rejected: check qb_username / qb_password")
        self._authenticated = True

    def _get(self, path: str, what: str) -> httpx.Response:
        try:
            return self._client.get(f"{self._base}{path}")
        except httpx.HTTPError as exc:
            raise QbitUnavailable(f"{what} request failed: {exc}") from exc

    def _authenticated_get(self, path: str, what: str) -> httpx.Response:
        """GET `path`, logging in first and re-logging in once on a 403."""
        if not self._authenticated:
            self._login()

        response = self._get(path, what)
        if response.status_code == 403:
            # Session expired. One re-login, then give up.
            self._authenticated = False
            self._login()
            response = self._get(path, what)
        return response

    def _list(self) -> list[dict]:
        response = self._authenticated_get("/api/v2/torrents/info", "torrent list")

        try:
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise QbitUnavailable(f"could not read torrent list: {exc}") from exc

        if not isinstance(payload, list):
            raise QbitUnavailable("torrent list was not a list")
        return payload

    def completed_torrents(self) -> list[Torrent]:
        """Every torrent whose data is fully written and settled."""
        return [
            _to_torrent(raw)
            for raw in self._list()
            if float(raw.get("progress", 0)) >= 1.0 and raw.get("state") in _FINISHED_STATES
        ]

    def app_version(self) -> str:
        """qBittorrent's version string, as a health probe.

        Authenticated on purpose: it proves the WebUI is reachable *and* that
        the credentials still work, which is the failure worth catching. It
        touches no torrent.
        """
        response = self._authenticated_get("/api/v2/app/version", "version")
        try:
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise QbitUnavailable(f"could not read the version: {exc}") from exc
        return response.text.strip()

    def settling(self) -> bool:
        """Whether any torrent is still being checked or moved.

        Right after qBittorrent starts, every torrent is rechecked and none of
        them counts as completed yet, so a list taken then is not the whole set.
        """
        states = (str(raw.get("state", "")) for raw in self._list())
        return any(state.startswith(_IN_FLIGHT_PREFIXES) for state in states)


def _to_torrent(raw: dict) -> Torrent:
    return Torrent(
        hash=raw.get("hash", ""),
        name=raw.get("name", ""),
        content_path=raw.get("content_path", ""),
        save_path=raw.get("save_path", ""),
        state=raw.get("state", ""),
        progress=float(raw.get("progress", 0.0)),
        completed_on=_finished_at(raw),
    )


def _finished_at(raw: dict) -> int:
    """When qBittorrent finished the torrent, or 0 if it didn't say.

    Both spellings are read rather than one being chosen: the documented
    property is `completion_on`, and which name a given build sends cannot be
    checked from here. This is the Torrents page's Finished column and its
    default sort, so a wrong guess doesn't fail — it quietly dates the whole
    backlog to 1970, costing the owner the clearest signal for a bulk skip.
    """
    for key in ("completion_on", "completed_on"):
        value = raw.get(key)
        if value is not None:
            return int(value)
    return 0

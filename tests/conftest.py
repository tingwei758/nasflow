"""Fixtures shared across test modules."""

import pytest
from fastapi.testclient import TestClient

from nasflow.config import Config
from nasflow.db import Store
from nasflow.health import HealthRegistry, build_checks
from nasflow.pipeline import BACKLOG_FLAG, Pipeline
from nasflow.web.app import create_app

from .test_pipeline import FakeQbit, FakeTmdb


@pytest.fixture
def web_cfg(tmp_path):
    downloads = tmp_path / "downloads"
    staging = tmp_path / "staging"
    downloads.mkdir()
    staging.mkdir()
    return Config(
        downloads_root=downloads, staging_root=staging, db_path=tmp_path / "nasflow.db",
        qb_url="http://qb", qb_username="u", qb_password="super-secret", tmdb_api_key="key-123",
    )


@pytest.fixture
def web_pipeline(web_cfg):
    store = Store(web_cfg.db_path)
    # These fixtures test processing; the backlog pass has its own tests. A
    # store carrying the flag is what an already-triaged install looks like.
    store.set_flag(BACKLOG_FLAG)
    return Pipeline(web_cfg, store, FakeQbit(), FakeTmdb())


@pytest.fixture
def health(web_cfg, web_pipeline):
    """The registry the board reads. Nothing has probed it, so every check is unknown."""
    return HealthRegistry(
        build_checks(web_cfg, web_pipeline.store, web_pipeline), secrets=web_cfg.secrets()
    )


@pytest.fixture
def api(web_cfg, web_pipeline, health):
    client = TestClient(
        create_app(web_pipeline, web_pipeline.store, web_cfg, health=health)
    )
    return (
        client,
        web_pipeline,
        web_pipeline.store,
        web_pipeline.qbit,
        web_pipeline.tmdb,
        web_cfg.downloads_root,
        web_cfg.staging_root,
    )


@pytest.fixture
def triage_api(web_cfg):
    """`api` over a store that has never run the backlog pass.

    `web_pipeline` sets BACKLOG_FLAG so the board tests never see a backlog
    sweep; the triage tests need exactly the opposite starting point.
    """
    store = Store(web_cfg.db_path)
    pipeline = Pipeline(web_cfg, store, FakeQbit(), FakeTmdb())
    client = TestClient(create_app(pipeline, store, web_cfg))
    return (
        client,
        pipeline,
        store,
        pipeline.qbit,
        pipeline.tmdb,
        web_cfg.downloads_root,
        web_cfg.staging_root,
    )

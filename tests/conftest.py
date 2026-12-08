"""Shared pytest fixtures."""

from __future__ import annotations

import pytest

from pdci.config import ControllerSettings
from pdci.controller import db


@pytest.fixture
def settings(tmp_path) -> ControllerSettings:
    return ControllerSettings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        auth_token="test-token",
        stale_after_s=20,
        offline_after_s=40,
    )


@pytest.fixture
def engine(settings):
    db.reset_engine()
    db.init_engine(settings.database_url)
    yield
    db.reset_engine()

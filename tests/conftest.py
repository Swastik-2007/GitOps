"""Pytest fixtures isolating SQLite incident store per test."""

import pytest

from agent.main import reset_store


@pytest.fixture(autouse=True)
def isolated_incident_db(tmp_path, monkeypatch):
    """Give each test an isolated temporary SQLite database."""
    db_file = tmp_path / "test_incidents.db"
    monkeypatch.setenv("INCIDENT_DB_PATH", str(db_file))
    reset_store()
    yield
    reset_store()

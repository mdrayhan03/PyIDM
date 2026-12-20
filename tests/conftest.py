import pytest

from core.config_db import ConfigDB


@pytest.fixture
def db(tmp_path):
    """Isolated temporary SQLite database for each test."""
    db_path = tmp_path / "test_idm_config.db"
    config_db = ConfigDB(str(db_path))
    yield config_db
    if hasattr(config_db, "close"):
        config_db.close()

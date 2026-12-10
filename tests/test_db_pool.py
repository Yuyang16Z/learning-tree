from sqlalchemy import create_engine, text

from app.db import POOL_SIZE, _engine_options


def test_file_database_never_waits_for_a_pooled_connection(tmp_path):
    """Requests hold a connection until FastAPI closes their session after the
    response; a capped pool once left every worker thread waiting on one another."""
    url = f"sqlite:///{tmp_path / 'pool.db'}"
    engine = create_engine(url, pool_timeout=1, **_engine_options(url))
    held = [engine.connect() for _ in range(POOL_SIZE * 3)]  # A cap would raise here.
    try:
        assert all(c.execute(text("SELECT 1")).scalar() == 1 for c in held)
        mode = held[0].exec_driver_sql("PRAGMA synchronous").scalar()
        assert mode == 1  # NORMAL: WAL commits skip the extra fsync.
    finally:
        for connection in held:
            connection.close()
        engine.dispose()


def test_in_memory_database_keeps_its_default_pool():
    assert "poolclass" not in _engine_options("sqlite://")

"""The request-log middleware must never wait for a connection that only its own request can give back.

BaseHTTPMiddleware holds the inner app (and with it get_db's close) until the outer response is sent, so when
the middleware writes its audit row the request's own session is still checked out.  Writing it from the
request pool, on the event loop, froze the whole process for pool_timeout once the pool was full (2026-11-09:
15 connections "idle in transaction", QueuePool limit of size 5 overflow 10 reached, login timing out).
"""
import os
import tempfile
import time

_TEST_ROOT = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_ROOT}/skip.db"
os.environ["FILE_STORAGE_PATH"] = f"{_TEST_ROOT}/files"
os.environ["INITIAL_ADMIN_PASSWORD"] = "correct-horse-battery-staple"
os.environ["APP_ENV"] = "test"

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import QueuePool

from app import db as app_db
from app.main import REQUEST_TRANSACTION_ACTION, app
from app.models import AuditLog

POOL_TIMEOUT = 2
ADMIN = {"username": "admin", "password": "correct-horse-battery-staple"}


def _one_connection_engine():
    return create_engine(os.environ["DATABASE_URL"], poolclass=QueuePool, pool_size=1, max_overflow=0,
                         pool_timeout=POOL_TIMEOUT, connect_args={"check_same_thread": False})


def test_request_log_write_does_not_wait_on_the_requests_own_connection():
    request_engine = _one_connection_engine()
    app_db.Base.metadata.create_all(request_engine)
    app_db.SessionLocal.configure(bind=request_engine)
    log_factory = getattr(app_db, "RequestLogSessionLocal", None)
    if log_factory is not None:
        log_factory.configure(bind=_one_connection_engine())
    try:
        with TestClient(app) as client:
            assert client.post("/api/v1/auth/login", json=ADMIN).status_code == 200
            # /auth/me ends on a read, so its session still holds its connection when the middleware runs.
            started = time.monotonic()
            response = client.get("/api/v1/auth/me")
            elapsed = time.monotonic() - started
        assert response.status_code == 200, response.text
        assert request_engine.pool.checkedout() == 0
        with app_db.SessionLocal() as db:
            logged = db.query(AuditLog).filter(AuditLog.action == REQUEST_TRANSACTION_ACTION,
                                               AuditLog.target_id == response.headers["X-Request-ID"]).count()
        assert elapsed < POOL_TIMEOUT, f"request blocked {elapsed:.1f}s waiting for a second pooled connection"
        assert logged == 1, "the request-log row was dropped because the pool was exhausted"
    finally:
        app_db.SessionLocal.configure(bind=app_db.engine)
        if log_factory is not None:
            log_factory.configure(bind=app_db.request_log_engine)


def test_a_failed_request_log_write_does_not_change_the_response(monkeypatch):
    """The log pool timing out (or any error writing the row) is a warning, never a 500 for the caller."""
    from sqlalchemy.exc import TimeoutError as PoolTimeout
    import app.main as main

    def pool_exhausted(*_args, **_kwargs):
        raise PoolTimeout("QueuePool limit of size 1 overflow 2 reached, connection timed out, timeout 2.00")

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post("/api/v1/auth/login", json=ADMIN).status_code == 200
        monkeypatch.setattr(main, "record_request_transaction", pool_exhausted)
        response = client.get("/api/v1/auth/me")
    assert response.status_code == 200, response.text
    assert response.json()["username"] == "admin"
    assert response.headers.get("X-Request-ID")


def test_an_exhausted_log_pool_still_answers_200():
    """Every log-pool connection held elsewhere: the row is dropped after the log pool's timeout, the request is not."""
    log_engine = create_engine(os.environ["DATABASE_URL"], poolclass=QueuePool, pool_size=1, max_overflow=0,
                               pool_timeout=0.5, connect_args={"check_same_thread": False})
    app_db.RequestLogSessionLocal.configure(bind=log_engine)
    held = log_engine.connect()
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            assert client.post("/api/v1/auth/login", json=ADMIN).status_code == 200
            response = client.get("/api/v1/auth/me")
        assert response.status_code == 200, response.text
    finally:
        held.close()
        app_db.RequestLogSessionLocal.configure(bind=app_db.request_log_engine)

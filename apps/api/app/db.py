from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


def engine_for(url: str | None = None, **pool):
    settings = get_settings()
    url = url or settings.database_url
    if url.startswith("sqlite"):
        return create_engine(url, future=True, connect_args={"check_same_thread": False})
    connect_args = {}
    if settings.db_idle_in_transaction_timeout_ms > 0:
        # Postgres ends a session left idle inside a transaction, so a leaked session cannot pin a connection forever.
        connect_args["options"] = f"-c idle_in_transaction_session_timeout={settings.db_idle_in_transaction_timeout_ms}"
    options = {"pool_pre_ping": True, "pool_recycle": 1800, "pool_timeout": settings.db_pool_timeout_seconds, **pool}
    return create_engine(url, future=True, connect_args=connect_args, **options)


# Room for services.CONCURRENT_RETRIEVALS searches of five channels each, plus ten for everything else. Postgres allows
# 100 connections in total and LightRAG takes up to 20 of them.
API_POOL = {"pool_size": 10, "max_overflow": 20}
engine = engine_for(**API_POOL)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

# The HTTP middleware writes its request-log row while the request's own session still holds its connection:
# BaseHTTPMiddleware keeps the inner app, and get_db's close, waiting until the outer response is sent. Taking
# that row from the request pool made every request need two connections, so a full pool waited on itself.
request_log_engine = engine_for(pool_size=1, max_overflow=2, pool_timeout=2)
RequestLogSessionLocal = sessionmaker(bind=request_log_engine, autoflush=False, expire_on_commit=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

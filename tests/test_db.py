from app.db import normalize_db_url


def test_neon_url_converted_for_asyncpg():
    url = "postgresql://u:p@ep-x.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
    assert normalize_db_url(url) == "postgresql+asyncpg://u:p@ep-x.aws.neon.tech/neondb?ssl=require"


def test_heroku_style_scheme():
    assert normalize_db_url("postgres://u:p@h/db").startswith("postgresql+asyncpg://")


def test_sqlite_untouched():
    assert normalize_db_url("sqlite+aiosqlite:///./x.db") == "sqlite+aiosqlite:///./x.db"

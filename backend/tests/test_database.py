from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.dialects import mysql, sqlite

from app import database
from app.models import Issue


def test_issue_content_supports_large_mysql_digest():
    # Hundreds of articles exceed MySQL TEXT's 65,535-byte capacity.
    assert Issue.__table__.c.content.type.compile(dialect=mysql.dialect()) == "LONGTEXT"
    assert Issue.__table__.c.content.type.compile(dialect=sqlite.dialect()) == "TEXT"


@pytest.mark.parametrize("existing_type", [mysql.TEXT(), mysql.MEDIUMTEXT(), mysql.LONGTEXT(),
                                          mysql.TEXT(collation="utf8mb4_unicode_ci"),
                                          mysql.LONGTEXT(collation="utf8mb4_unicode_ci")])
def test_upgrade_existing_issue_content(db, monkeypatch, existing_type):
    inspector = inspect(database.engine)
    real_columns = inspector.get_columns

    def columns(table):
        result = real_columns(table)
        if table == "issues":
            for col in result:
                if col["name"] == "content":
                    col["type"] = existing_type
        return result

    monkeypatch.setattr(inspector, "get_columns", columns)
    monkeypatch.setattr(database, "inspect", lambda engine: inspector)
    engine = MagicMock()
    engine.dialect = mysql.dialect()
    monkeypatch.setattr(database, "engine", engine)
    database.add_missing_columns()
    conn = engine.begin.return_value.__enter__.return_value
    if isinstance(existing_type, mysql.LONGTEXT):
        conn.exec_driver_sql.assert_not_called()
    else:
        conn.exec_driver_sql.assert_called_once_with(
            "ALTER TABLE `issues` MODIFY COLUMN `content` LONGTEXT NULL")


def test_checked_upgrade_sqlite(monkeypatch):
    engine = create_engine("sqlite://")
    monkeypatch.setattr(database, "engine", engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE articles (id VARCHAR(64) PRIMARY KEY, title TEXT, crawled BIGINT, first_issue INTEGER)")
        conn.exec_driver_sql("INSERT INTO articles (id, title, crawled) VALUES ('old', '旧文章', 1)")
    database.add_missing_columns()
    database.add_missing_columns()
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT title, checked FROM articles").one() == ("旧文章", None)


def test_checked_upgrade_mysql(db, monkeypatch):
    inspector = inspect(database.engine)
    columns = inspector.get_columns
    monkeypatch.setattr(inspector, "get_columns", lambda table: [c for c in columns(table) if c["name"] != "checked"])
    monkeypatch.setattr(database, "inspect", lambda engine: inspector)
    engine = MagicMock()
    engine.dialect = mysql.dialect()
    monkeypatch.setattr(database, "engine", engine)
    database.add_missing_columns()
    conn = engine.begin.return_value.__enter__.return_value
    conn.exec_driver_sql.assert_any_call("ALTER TABLE `articles` ADD COLUMN `checked` BIGINT NULL")

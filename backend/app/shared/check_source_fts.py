"""Build-time check for the exact SQLite operations used on both sides."""

import sqlite3


def check() -> None:
    db = sqlite3.connect(":memory:")
    try:
        db.execute("""CREATE VIRTUAL TABLE ft USING fts5(x,content='',contentless_delete=1,
                    detail=none,tokenize='trigram case_sensitive 1')""")
        db.execute("INSERT INTO ft(rowid,x) VALUES(1,'中文测试')")
        query = "SELECT rowid FROM ft WHERE ft MATCH '中文测'"
        assert db.execute(query).fetchall() == [(1,)]
        db.execute("DELETE FROM ft WHERE rowid=1")
        assert not db.execute(query).fetchall()
    finally:
        db.close()


if __name__ == "__main__":
    check()

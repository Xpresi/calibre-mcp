"""Direct SQLite writes must queue the affected books in metadata_dirtied.

Calibre regenerates a book's metadata.opf only when the book is listed in
metadata_dirtied. The write tools bypass Calibre and never listed anything, so
the OPF files kept the pre-merge names forever: 892 stale files in a
67,862-book library, 891 of them with an old author name. Restoring the library
from its OPFs would have brought every one of those names back.

The follow-up steps made it worse by sending people to embed_metadata, which
rewrites the metadata inside the book files and leaves metadata.opf untouched.
"""

import json
import sqlite3
from types import SimpleNamespace

import pytest

from calibre_mcp.tools import report, write
from calibre_mcp.tools.bulk import (
    cleanup_orphan_links,
    find_orphaned_metadata,
    fix_author_sort,
    fix_book_paths,
    fix_series_numbers,
    merge_authors,
    normalize_uppercase,
    rename_author,
)
from calibre_mcp.tools.write import (
    backup_metadata_opf,
    bulk_set_metadata,
    remove_books,
    set_book_metadata,
)

from .test_remove_and_paths import SCHEMA
from .test_review_followups import _make_backend

DATA = """
INSERT INTO authors (id, name, sort) VALUES
    (1, 'Ana Ruiz', 'Ruiz, Ana'), (2, 'RUIZ, ANA', 'RUIZ, ANA'), (3, 'Otro', 'Otro');
INSERT INTO series (id, name, sort) VALUES (1, 'SAGA MAYOR', 'SAGA MAYOR'), (2, 'Otra', 'Otra');
INSERT INTO tags (id, name) VALUES (1, 'NOVELA NEGRA'), (2, 'Ensayo');
INSERT INTO publishers (id, name) VALUES (1, 'EDITORIAL GRANDE'), (2, 'Otra');
INSERT INTO books (id, title, author_sort, series_index, path) VALUES
    (1, 'Uno',              'Ruiz, Ana', 1, 'Ana Ruiz/Uno (1)'),
    (2, 'EL TITULO GRITADO', 'RUIZ, ANA', 2, 'RUIZ, ANA/EL TITULO GRITADO (2)'),
    (3, 'Tres',             'Otro',      1, 'Otro/Tres (3)');
INSERT INTO books_authors_link    (book, author)    VALUES (1, 1), (2, 2), (3, 3);
INSERT INTO books_series_link     (book, series)    VALUES (1, 1), (2, 1), (3, 2);
INSERT INTO books_tags_link       (book, tag)       VALUES (1, 1), (2, 1), (3, 2);
INSERT INTO books_publishers_link (book, publisher) VALUES (1, 1), (2, 1), (3, 2);
"""


@pytest.fixture
def lib(tmp_path):
    db = tmp_path / "metadata.db"
    conn = sqlite3.connect(str(db))
    # One transaction: a commit per CREATE TABLE costs seconds on a slow disk.
    conn.executescript(f"BEGIN; {SCHEMA} {DATA} COMMIT;")
    conn.close()
    return _make_backend(db)


def _exec(backend, sql, params=()):
    conn = sqlite3.connect(str(backend.db_path))
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def _dirty(backend):
    return [r["book"] for r in backend.query_db("SELECT book FROM metadata_dirtied ORDER BY book")]


# ── every write that changes OPF content queues exactly the affected books ──


@pytest.mark.parametrize("fields", [
    {"title": "Nuevo"},
    {"authors": "Otro"},
    {"series": "Serie nueva"},
    {"series": ""},
    {"series_index": "4"},
    {"publisher": "Pub"},
    {"tags": "a, b"},
    {"comments": "texto"},
    {"languages": "spa"},
    {"identifiers": "isbn:123"},
    {"pubdate": "2001-01-01"},
], ids=lambda f: "-".join(f"{k}={v}" for k, v in f.items()))
def test_set_book_metadata_queues_the_book(lib, fields):
    res = set_book_metadata(lib, 1, fields, dry_run=False)
    assert res["status"] == "success", res
    assert _dirty(lib) == [1]


def test_bulk_set_metadata_queues_every_updated_book(lib):
    updates = [{"book_id": 1, "fields": {"title": "A"}},
               {"book_id": 3, "fields": {"tags": "x"}},
               {"book_id": 99, "fields": {"title": "no existe"}}]
    assert bulk_set_metadata(lib, updates, dry_run=False)["applied"] == 2
    assert _dirty(lib) == [1, 3]


def test_fetch_metadata_apply_queues_the_book(lib, monkeypatch):
    _exec(lib, "DELETE FROM books_publishers_link WHERE book=1")
    monkeypatch.setattr(report, "_query_openlibrary", lambda t, a: {
        "source": "openlibrary", "title": "Uno", "authors": ["Ana Ruiz"],
        "publisher": "Sudamericana", "subjects": [],
    })
    res = report.fetch_metadata(lib, [1], apply=True, dry_run=False)
    assert res["applied"] == 1, res
    assert _dirty(lib) == [1]


def test_merge_authors_queues_the_variant_books(lib):
    assert merge_authors(lib, 1, [2], dry_run=False)["status"] == "completed"
    assert _dirty(lib) == [2]


def test_rename_author_queues_all_their_books(lib):
    _exec(lib, "INSERT INTO books_authors_link (book, author) VALUES (3, 1)")  # co-author
    assert rename_author(lib, 1, "Ana R.", dry_run=False)["status"] == "completed"
    assert _dirty(lib) == [1, 3]


@pytest.mark.parametrize("item_type,expected", [
    ("titles", [2]), ("tags", [1, 2]), ("publishers", [1, 2]), ("series", [1, 2]),
])
def test_normalize_uppercase_queues_books_using_the_item(lib, item_type, expected):
    res = normalize_uppercase(lib, item_type, dry_run=False)
    assert res["total_changes"] == 1, res
    assert _dirty(lib) == expected


def test_normalize_series_merge_queues_only_the_moved_books(lib):
    """'SAGA MAYOR' folds into an existing series: that one's books are unchanged."""
    _exec(lib, "INSERT INTO series (id, name, sort) VALUES (9, 'Saga Mayor', 'Saga Mayor')")
    _exec(lib, "UPDATE books_series_link SET series=9 WHERE book=3")
    # name_to_id is keyed on lower(): the uppercase row must not shadow id 9.
    res = normalize_uppercase(lib, "series", dry_run=False)
    assert res.get("merges") == 1, res
    assert _dirty(lib) == [1, 2]


def test_fix_series_numbers_queues_only_changed_books(lib):
    fix_series_numbers(lib, 1, [{"book_id": 1, "index": 1.0}, {"book_id": 2, "index": 7.0}],
                       dry_run=False)
    assert _dirty(lib) == [2]


def test_fix_author_sort_queues_the_fixed_books(lib):
    _exec(lib, "UPDATE books SET author_sort='viejo' WHERE id=3")
    assert fix_author_sort(lib, dry_run=False)["fixed"] == 1
    assert _dirty(lib) == [3]


# ── fix_book_paths: the path is not in the OPF, but Calibre queues it too ───


def test_fix_book_paths_queues_moved_books(lib, tmp_path):
    """Calibre's own update_path() marks the book. A stale path also means the
    title or author changed at some point without the OPF being rewritten."""
    _exec(lib, "UPDATE books SET path='Viejo/Tres (3)' WHERE id=3")
    (tmp_path / "Viejo" / "Tres (3)").mkdir(parents=True)

    res = fix_book_paths(lib, book_ids=[1, 3], dry_run=False)

    assert res["details"] == [3], res
    assert _dirty(lib) == [3]


def test_fix_book_paths_does_not_queue_failed_moves(lib):
    _exec(lib, "UPDATE books SET path='Viejo/Tres (3)' WHERE id=3")  # nothing on disk
    res = fix_book_paths(lib, book_ids=[3], dry_run=False)
    assert res["errors"] == 1
    assert _dirty(lib) == []


# ── transaction, idempotence, and writes that must not queue anything ──────


def test_queueing_is_rolled_back_with_the_write(lib):
    _exec(lib, "CREATE TRIGGER boom BEFORE UPDATE OF author_sort ON books "
               "BEGIN SELECT RAISE(ABORT, 'boom'); END")
    assert set_book_metadata(lib, 1, {"title": "X", "authors": "Otro"}, dry_run=False)["status"] == "error"
    assert rename_author(lib, 1, "X", dry_run=False)["status"] == "error"
    assert _dirty(lib) == []
    assert lib.query_db("SELECT title FROM books WHERE id=1")[0]["title"] == "Uno"


def test_a_failure_to_queue_undoes_the_write(lib):
    """Same transaction in both directions: no silent OPF drift."""
    _exec(lib, "CREATE TRIGGER boom BEFORE INSERT ON metadata_dirtied "
               "BEGIN SELECT RAISE(ABORT, 'boom'); END")
    assert set_book_metadata(lib, 1, {"title": "X"}, dry_run=False)["status"] == "error"
    assert lib.query_db("SELECT title FROM books WHERE id=1")[0]["title"] == "Uno"


def test_already_queued_books_are_not_duplicated(lib):
    set_book_metadata(lib, 1, {"title": "X"}, dry_run=False)
    set_book_metadata(lib, 1, {"title": "Y"}, dry_run=False)
    assert _dirty(lib) == [1]


def test_dry_runs_queue_nothing(lib):
    set_book_metadata(lib, 1, {"title": "X"})
    bulk_set_metadata(lib, [{"book_id": 1, "fields": {"title": "X"}}])
    merge_authors(lib, 1, [2])
    rename_author(lib, 1, "X")
    normalize_uppercase(lib, "titles")
    fix_book_paths(lib)
    assert _dirty(lib) == []


def test_unknown_fields_queue_nothing(lib):
    set_book_metadata(lib, 1, {"no_such_field": "x"}, dry_run=False)
    assert _dirty(lib) == []


def test_orphan_cleanups_queue_nothing_and_removal_clears_the_queue(lib, tmp_path):
    _exec(lib, "INSERT INTO tags (name) VALUES ('sin libros')")
    _exec(lib, "INSERT INTO books_tags_link (book, tag) VALUES (999, 2)")
    find_orphaned_metadata(lib, dry_run=False)
    cleanup_orphan_links(lib, dry_run=False)
    assert _dirty(lib) == []

    set_book_metadata(lib, 3, {"title": "X"}, dry_run=False)
    assert remove_books(lib, [3], dry_run=False)["status"] == "success"
    assert _dirty(lib) == []


# ── backup_metadata_opf(only_pending=...) ──────────────────────────────────


@pytest.fixture
def launched(lib, monkeypatch):
    """Capture the calibredb command line instead of running it."""
    lib.calibredb, lib.library = "calibredb", str(lib.config.library_path)
    commands = []

    def fake_popen(cmd, **kwargs):
        commands.append(cmd)
        kwargs["stdout"].close()
        return SimpleNamespace(pid=1234)

    monkeypatch.setattr(write.subprocess, "Popen", fake_popen)
    return commands


def test_opf_backup_still_covers_everything_by_default(lib, launched):
    res = backup_metadata_opf(lib)
    assert res["status"] == "started"
    assert "--all" in launched[0]


def test_opf_backup_only_pending_omits_all(lib, launched):
    set_book_metadata(lib, 1, {"title": "X"}, dry_run=False)
    res = backup_metadata_opf(lib, only_pending=True)
    assert res["status"] == "started"
    assert res["pending_books"] == 1
    assert launched == [["calibredb", "backup_metadata", "--with-library", lib.library]]


def test_opf_backup_only_pending_with_nothing_queued(lib, launched):
    assert backup_metadata_opf(lib, only_pending=True)["status"] == "no_action"
    assert launched == []


def test_server_exposes_only_pending(monkeypatch):
    import asyncio

    from calibre_mcp import server

    tool = next(t for t in server.TOOLS if t.name == "backup_metadata_opf")
    assert "only_pending" in tool.inputSchema["properties"]

    seen = {}
    monkeypatch.setattr(server.write, "backup_metadata_opf",
                        lambda backend, **kw: seen.update(kw) or {"status": "started"})
    asyncio.run(server.call_tool("backup_metadata_opf", {"only_pending": "true"}))
    assert seen == {"only_pending": True}


# ── the advice given to the caller ─────────────────────────────────────────


@pytest.mark.parametrize("call", [
    lambda b: set_book_metadata(b, 1, {"title": "X"}, dry_run=False),
    lambda b: bulk_set_metadata(b, [{"book_id": 1, "fields": {"authors": "Otro"}}], dry_run=False),
    lambda b: merge_authors(b, 1, [2], dry_run=False),
    lambda b: rename_author(b, 1, "X", dry_run=False),
    lambda b: normalize_uppercase(b, "titles", dry_run=False),
    lambda b: normalize_uppercase(b, "tags", dry_run=False),
], ids=["set", "bulk_set", "merge", "rename", "titles", "tags"])
def test_next_steps_point_to_the_tool_that_writes_opfs(lib, call):
    steps = json.dumps(call(lib)["next_steps"])
    assert "backup_metadata_opf(only_pending=true)" in steps
    assert "embed_metadata" not in steps

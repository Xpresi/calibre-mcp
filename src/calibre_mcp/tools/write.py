"""Write operations for the Calibre library via calibredb CLI (Hito 3)."""

import logging
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger("calibre_mcp")


# ── SQLite helpers for fast metadata writes ────────────────────────────────

from ..backend import (  # noqa: E402
    BOOK_CHILD_TABLES,
    METADATA_TABLES,
    OPF_NEXT_STEP,
    UnsafeLibraryPath,
    mark_metadata_dirty,
    resolve_book_dir,
    _calibre_title_sort as _compute_title_sort,
)

_RELATIONAL_FIELDS = {"authors", "series", "publisher", "tags", "languages"}

# Fields that feed the on-disk directory name ("Author/Title (id)"). Writing
# them via SQLite updates the DB but leaves books.path — and the directory —
# stale, which is the drift that started Incidente 1. The bulk tools already
# said so; set_book_metadata and bulk_set_metadata are the ones people actually
# use to edit titles and authors, and they said nothing.
_PATH_AFFECTING_FIELDS = {"title", "authors"}


def _path_drift_next_steps(book_ids: list[int]) -> dict[str, Any]:
    """Follow-up steps for writes that make books.path stale."""
    return {
        "next_steps": [
            "Run fix_book_paths(dry_run=true) to rename book directories on disk",
            "Run verify_file_integrity to confirm files still resolve after the path update",
            OPF_NEXT_STEP,
        ],
        "affected_book_ids": book_ids,
        "warning": (
            "title/authors changed: books.path and the directory on disk are now "
            "stale. Run the next_steps before any orphan-file cleanup."
        ),
    }


_AUTHOR_SUFFIXES = {"jr", "jr.", "sr", "sr.", "ii", "iii", "iv"}


def _author_sort_key(name: str) -> str:
    """
    'Stephen King' → 'King, Stephen'; 'Martin Luther King Jr.' → 'King, Martin Luther Jr.'.
    Names already in 'Last, First' form or single-token names are kept as-is.
    New authors used to get sort = display name, which put every author
    created through this tool under its first name.
    """
    name = name.strip()
    if "," in name:
        return name
    tokens = name.split()
    suffix = []
    while len(tokens) > 2 and tokens[-1].lower() in _AUTHOR_SUFFIXES:
        suffix.insert(0, tokens.pop())
    if len(tokens) < 2:
        return name
    return " ".join([f"{tokens[-1]},", *tokens[:-1], *suffix])


def _set_metadata_sqlite(backend, book_id: int, fields: dict, cleanup_orphans: bool = True) -> dict:
    """
    Apply metadata changes directly via SQLite.
    Much faster than calibredb for large libraries (no library scan).
    Handles: title, authors, series, series_index, publisher.

    Args:
        cleanup_orphans: If True (default), prune orphan rows from authors/series/
            tags/publishers/languages after the write. Set to False when called in
            a tight loop (bulk_set_metadata) and run a single global cleanup at the
            end instead.
    """
    conn = None  # must be initialised before try so except/finally can reference it safely
    touched_relational = bool(_RELATIONAL_FIELDS & fields.keys())
    try:
        conn = backend.connect_write(timeout=15)
        conn.execute("BEGIN")
        changed = []

        if "title" in fields:
            title = fields["title"]
            title_sort = _compute_title_sort(title)
            conn.execute(
                "UPDATE books SET title=?, sort=? WHERE id=?",
                (title, title_sort, book_id),
            )
            changed.append(f"title → {title}")

        if "authors" in fields:
            author_val = fields["authors"]

            # Accept both a single string and a list of strings
            if isinstance(author_val, str):
                author_names = [author_val]
            else:
                author_names = [str(a) for a in author_val]

            author_ids: list[int] = []
            author_sort_keys: list[str] = []

            for aname in author_names:
                # Find existing author by sort key or exact name
                # Exact name wins over a sort-key match; without the ORDER BY
                # the LIMIT 1 picked whichever row SQLite happened to return.
                row = conn.execute(
                    "SELECT id, name, sort FROM authors "
                    "WHERE name=? OR sort=? ORDER BY (name=?) DESC, id LIMIT 1",
                    (aname, aname, aname),
                ).fetchone()

                if row:
                    aid, aname_canon, asort = row
                else:
                    # Create new author entry
                    asort = _author_sort_key(aname)
                    conn.execute(
                        "INSERT INTO authors(name, sort, link) VALUES(?,?,'')",
                        (aname, asort),
                    )
                    aid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                    aname_canon = aname

                author_ids.append(aid)
                author_sort_keys.append(asort)

            # Re-link book → authors (replace all existing links)
            conn.execute("DELETE FROM books_authors_link WHERE book=?", (book_id,))
            for aid in author_ids:
                conn.execute(
                    "INSERT INTO books_authors_link(book, author) VALUES(?,?)",
                    (book_id, aid),
                )

            # Update denormalized author_sort: Calibre joins multiple with " & "
            combined_sort = " & ".join(author_sort_keys)
            conn.execute(
                "UPDATE books SET author_sort=? WHERE id=?",
                (combined_sort, book_id),
            )
            changed.append(f"authors → {author_names} (sort: {combined_sort})")

        if "series" in fields:
            series_name = fields["series"]
            if series_name:
                # Find or create series
                row = conn.execute(
                    "SELECT id FROM series WHERE name=? LIMIT 1",
                    (series_name,),
                ).fetchone()
                if row:
                    series_id = row[0]
                else:
                    conn.execute(
                        "INSERT INTO series(name, sort) VALUES(?,?)",
                        (series_name, series_name),
                    )
                    series_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                # Re-link book → series
                conn.execute("DELETE FROM books_series_link WHERE book=?", (book_id,))
                conn.execute(
                    "INSERT INTO books_series_link(book, series) VALUES(?,?)",
                    (book_id, series_id),
                )
                changed.append(f"series → {series_name}")
            else:
                # Empty string = remove series
                conn.execute("DELETE FROM books_series_link WHERE book=?", (book_id,))
                changed.append("series → (removed)")

        if "series_index" in fields:
            idx = float(fields["series_index"])
            conn.execute(
                "UPDATE books SET series_index=? WHERE id=?",
                (idx, book_id),
            )
            changed.append(f"series_index → {idx}")

        if "publisher" in fields:
            pub_name = fields["publisher"]
            if pub_name:
                row = conn.execute(
                    "SELECT id FROM publishers WHERE name=? LIMIT 1",
                    (pub_name,),
                ).fetchone()
                if row:
                    pub_id = row[0]
                else:
                    conn.execute(
                        "INSERT INTO publishers(name, sort) VALUES(?,?)",
                        (pub_name, pub_name),
                    )
                    pub_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                conn.execute("DELETE FROM books_publishers_link WHERE book=?", (book_id,))
                conn.execute(
                    "INSERT INTO books_publishers_link(book, publisher) VALUES(?,?)",
                    (book_id, pub_id),
                )
                changed.append(f"publisher → {pub_name}")
            else:
                conn.execute("DELETE FROM books_publishers_link WHERE book=?", (book_id,))
                changed.append("publisher → (removed)")

        if "tags" in fields:
            tag_val = fields["tags"]
            # Remove existing tags
            conn.execute("DELETE FROM books_tags_link WHERE book=?", (book_id,))
            if tag_val:
                tag_names = [t.strip() for t in tag_val.split(",") if t.strip()]
                for tname in tag_names:
                    row = conn.execute(
                        "SELECT id FROM tags WHERE name=? LIMIT 1", (tname,),
                    ).fetchone()
                    if row:
                        tag_id = row[0]
                    else:
                        conn.execute(
                            "INSERT INTO tags(name) VALUES(?)", (tname,),
                        )
                        tag_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                    conn.execute(
                        "INSERT OR IGNORE INTO books_tags_link(book, tag) VALUES(?,?)",
                        (book_id, tag_id),
                    )
                changed.append(f"tags → {tag_names}")
            else:
                changed.append("tags → (removed)")

        if "comments" in fields:
            comment_text = fields["comments"]
            conn.execute("DELETE FROM comments WHERE book=?", (book_id,))
            if comment_text:
                conn.execute(
                    "INSERT INTO comments(book, text) VALUES(?,?)",
                    (book_id, comment_text),
                )
                changed.append(f"comments → (set, {len(comment_text)} chars)")
            else:
                changed.append("comments → (removed)")

        if "languages" in fields:
            lang_val = fields["languages"]
            conn.execute("DELETE FROM books_languages_link WHERE book=?", (book_id,))
            if lang_val:
                lang_codes = [l.strip() for l in lang_val.split(",") if l.strip()]
                for lcode in lang_codes:
                    row = conn.execute(
                        "SELECT id FROM languages WHERE lang_code=? LIMIT 1", (lcode,),
                    ).fetchone()
                    if row:
                        lang_id = row[0]
                    else:
                        conn.execute(
                            "INSERT INTO languages(lang_code) VALUES(?)", (lcode,),
                        )
                        lang_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                    conn.execute(
                        "INSERT OR IGNORE INTO books_languages_link(book, lang_code) VALUES(?,?)",
                        (book_id, lang_id),
                    )
                changed.append(f"languages → {lang_codes}")
            else:
                changed.append("languages → (removed)")

        if "identifiers" in fields:
            id_val = fields["identifiers"]
            if id_val:
                # Format: "type:value" or "type:value,type2:value2"
                pairs = [p.strip() for p in id_val.split(",") if p.strip()]
                for pair in pairs:
                    if ":" in pair:
                        id_type, id_value = pair.split(":", 1)
                        # Remove existing identifier of this type
                        conn.execute(
                            "DELETE FROM identifiers WHERE book=? AND type=?",
                            (book_id, id_type),
                        )
                        conn.execute(
                            "INSERT INTO identifiers(book, type, val) VALUES(?,?,?)",
                            (book_id, id_type, id_value),
                        )
                changed.append(f"identifiers → {id_val}")

        if "pubdate" in fields:
            pubdate = fields["pubdate"]
            conn.execute(
                "UPDATE books SET pubdate=? WHERE id=?",
                (pubdate, book_id),
            )
            changed.append(f"pubdate → {pubdate}")

        if changed:
            mark_metadata_dirty(conn, [book_id])

        conn.execute("COMMIT")
        logger.info(f"SQLite updated book {book_id}: {changed}")

        # Prune orphan rows that may have been left behind when relational
        # fields (series/publisher/tags/languages/authors) were re-linked. Without
        # this, swapping a book's only series leaves the old series row dangling
        # in the `series` table, which then drifts forever (matches the
        # "El Millonario del Mes" case found by the post-mortem DB diff).
        if cleanup_orphans and touched_relational:
            try:
                _cleanup_orphans(conn)
            except Exception:
                logger.exception(f"orphan cleanup failed after set_metadata for book {book_id}")

        return {"status": "success", "changes": changed}
    except Exception:
        if conn is not None:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass  # ignore rollback errors — connection may already be broken
        raise
    finally:
        if conn is not None:
            conn.close()


def _remove_books_sqlite(backend, books: list[dict]) -> tuple[list[dict], dict]:
    """
    Remove books directly via SQLite + filesystem.
    Returns (removed_books, orphan_cleanup_result).
    Faster than calibredb remove for large libraries.

    Order matters: ALL database rows are deleted and COMMITTED before any
    file is touched. If a file removal then fails, the failure mode is an
    orphan directory on disk (harmless — contents intact, detected by
    find_orphan_files), never a ghost book. The previous interleaving
    (trash inside the transaction loop) meant a mid-loop failure rolled the
    DB back while earlier books' directories were already in the Recycle
    Bin — DB rows pointing at deleted files.

    Sends book directories to the OS Recycle Bin (send2trash); falls back to
    permanent deletion only if send2trash is not installed. Per-book file
    removal failures are reported via "file_removal_error" on the entry.

    Every path is re-validated with resolve_book_dir before it is touched, even
    though remove_books already screened them — this is the last line before an
    irreversible filesystem call, so it does not trust the caller.
    """
    import shutil

    try:
        from send2trash import send2trash as _send2trash
        _use_trash = True
    except ImportError:
        _use_trash = False
        logger.warning("send2trash not installed — deleted files will NOT go to Recycle Bin")

    library_path = Path(backend.config.library_path)

    # Phase 1: delete all DB rows in one transaction. No filesystem side
    # effects yet, so a failure here rolls back cleanly with nothing lost.
    conn = backend.connect_write(timeout=15)
    try:
        conn.execute("BEGIN")
        for book in books:
            book_id = book["id"]
            # Delete from every per-book child table (see backend.BOOK_CHILD_TABLES).
            for table, col in BOOK_CHILD_TABLES:
                conn.execute(f"DELETE FROM {table} WHERE {col}=?", (book_id,))
            conn.execute("DELETE FROM books WHERE id=?", (book_id,))
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        conn.close()
        raise

    # Phase 2: DB rows are committed — now remove the directories. A failure
    # here leaves an orphan dir with its files intact (recoverable).
    removed = []
    for book in books:
        entry = {
            "id": book["id"],
            "title": book["title"],
            "author_sort": book["author_sort"],
        }
        try:
            book_dir = resolve_book_dir(library_path, book["path"])
        except UnsafeLibraryPath as exc:
            logger.error(f"Refusing to remove files for book {book['id']}: {exc}")
            entry["file_removal_error"] = f"unsafe path, files left untouched: {exc}"
            removed.append(entry)
            continue

        if book_dir.exists():
            try:
                if _use_trash:
                    _send2trash(str(book_dir))
                    logger.info(f"Sent to Recycle Bin: {book_dir}")
                else:
                    shutil.rmtree(book_dir)
                    logger.info(f"Deleted permanently: {book_dir}")
            except Exception as exc:
                logger.exception(f"File removal failed for {book_dir}")
                entry["file_removal_error"] = str(exc)
        removed.append(entry)

    # Orphan cleanup is best-effort and reports its own status.
    try:
        orphan_result = _cleanup_orphans(conn)
    except Exception as exc:
        logger.exception("orphan cleanup failed after successful book removal")
        orphan_result = {"status": "error", "error": str(exc), "cleaned": {}, "total": 0}
    finally:
        conn.close()

    return removed, orphan_result


def _cleanup_orphans(conn: "sqlite3.Connection") -> dict:
    """
    Delete orphaned rows from series/authors/tags/publishers/languages.

    An entity with no linked books is always safe to remove — if new books are
    added later for that author/series/language, Calibre will recreate the record.
    Missing this step causes "Foreign key violation: language is still referenced"
    in Calibre GUI when the GUI tries to clean up a language after deleting a book.

    Uses NOT EXISTS, not NOT IN: a single NULL in the link column makes
    `id NOT IN (SELECT ...)` evaluate to NULL for every row, so the DELETE
    silently matches nothing and the cleanup quietly stops working.
    """
    cleaned: dict[str, int] = {}
    for table, link_col, link_table, _display in METADATA_TABLES:
        cursor = conn.execute(
            f"DELETE FROM {table} WHERE NOT EXISTS ("
            f"  SELECT 1 FROM {link_table} l WHERE l.{link_col} = {table}.id)"
        )
        cleaned[table] = cursor.rowcount if cursor.rowcount >= 0 else 0

    conn.commit()
    return {
        "status": "cleaned",
        "cleaned": cleaned,
        "total": sum(cleaned.values()),
    }


def remove_books(
    backend,
    book_ids: list[int],
    dry_run: bool = True,
) -> dict[str, Any]:
    """
    Remove books from the library (deletes files from disk too).

    Args:
        book_ids: List of book IDs to remove
        dry_run: If True, only show what would be removed without doing it
    """
    if not book_ids:
        return {"status": "no_action", "message": "No book IDs provided."}

    # First, get details of books to be removed
    placeholders = ",".join("?" * len(book_ids))
    books = backend.query_db(f"""
        SELECT b.id, b.title, b.author_sort, b.path
        FROM books b WHERE b.id IN ({placeholders})
    """, tuple(book_ids))

    found_ids = {b["id"] for b in books}
    missing_ids = [bid for bid in book_ids if bid not in found_ids]

    # Screen every path BEFORE deleting anything. A single unusable books.path
    # aborts the whole call: a book whose path is empty or escapes the library
    # would otherwise aim send2trash at the library root itself.
    unsafe = []
    for b in books:
        try:
            resolve_book_dir(backend.config.library_path, b["path"])
        except UnsafeLibraryPath as exc:
            unsafe.append({"id": b["id"], "title": b["title"],
                           "path": b["path"], "reason": str(exc)})

    if unsafe:
        return {
            "status": "aborted_unsafe_path",
            "unsafe_paths": unsafe,
            "message": (
                f"{len(unsafe)} book(s) have a books.path that does not name a "
                "directory inside the library. Nothing was removed — not even "
                "database rows. Fix these paths (fix_book_paths, or repair them "
                "in Calibre) before retrying."
            ),
        }

    if dry_run:
        return {
            "status": "dry_run",
            "would_remove": [
                {"id": b["id"], "title": b["title"], "author_sort": b["author_sort"],
                 "directory": str(resolve_book_dir(backend.config.library_path, b["path"]))}
                for b in books
            ],
            "missing_ids": missing_ids,
            "message": f"Would remove {len(books)} books. Set dry_run=false to execute.",
        }

    # Execute removal via direct SQLite + filesystem (avoids calibredb timeout)
    try:
        removed, orphan_result = _remove_books_sqlite(backend, books)
        logger.info(f"Removed books: {[b['id'] for b in books]}")
        result = {
            "status": "success",
            "removed": removed,
            "missing_ids": missing_ids,
            "orphans_cleaned": orphan_result,
        }
        file_errors = [r for r in removed if r.get("file_removal_error")]
        if file_errors:
            result["status"] = "partial_success"
            result["file_removal_errors"] = len(file_errors)
            result["warning"] = (
                f"{len(file_errors)} book director(ies) could not be removed from disk; "
                "their DB records are already deleted. The leftover directories keep "
                "their files intact — list them with find_orphan_files and remove them "
                "manually once verified."
            )
        return result
    except Exception as e:
        return {"status": "error", "message": str(e)}


def set_book_metadata(
    backend,
    book_id: int,
    fields: dict[str, str],
    dry_run: bool = True,
) -> dict[str, Any]:
    """
    Set metadata fields on a book via direct SQLite writes (fast — avoids the
    calibredb full-library scan that times out on large libraries).

    Args:
        book_id: ID of the book to modify
        fields: Dict of field_name -> new_value. Supported fields:
                title, authors, series, series_index, tags, publisher,
                pubdate, comments, languages, identifiers
        dry_run: If True, only show what would change
    """
    if not fields:
        return {"status": "no_action", "message": "No fields provided."}

    # Get current values
    current = backend.query_db("""
        SELECT b.id, b.title, b.author_sort
        FROM books b WHERE b.id = ?
    """, (book_id,))

    if not current:
        return {"status": "error", "message": f"Book ID {book_id} not found."}

    if dry_run:
        return {
            "status": "dry_run",
            "book_id": book_id,
            "current_title": current[0]["title"],
            "changes": fields,
            "message": f"Would update {len(fields)} field(s). Set dry_run=false to execute.",
        }

    # Use direct SQLite writes (fast — avoids calibredb library scan timeout)
    try:
        result = _set_metadata_sqlite(backend, book_id, fields)
        result["book_id"] = book_id
        if _PATH_AFFECTING_FIELDS & fields.keys():
            result.update(_path_drift_next_steps([book_id]))
        return result
    except Exception as e:
        return {"status": "error", "message": str(e)}


def bulk_set_metadata(
    backend,
    updates: list[dict[str, Any]],
    dry_run: bool = True,
) -> dict[str, Any]:
    """
    Apply metadata changes to multiple books in a single operation.

    Instead of calling set_book_metadata N times, this batches all changes
    and applies them in one pass — useful for series disambiguation, bulk
    renames, etc.

    Args:
        updates:  List of {"book_id": int, "fields": dict} objects.
                  Same fields accepted as set_book_metadata.
        dry_run:  If True, only show what would change
    """
    if not updates:
        return {"status": "no_action", "message": "No updates provided."}

    book_ids = [u["book_id"] for u in updates if "book_id" in u]
    if not book_ids:
        return {"status": "error", "message": "Every update must include a 'book_id'."}

    placeholders = ",".join("?" * len(book_ids))
    existing = backend.query_db(
        f"SELECT id, title FROM books WHERE id IN ({placeholders})",
        tuple(book_ids),
    )
    existing_map = {r["id"]: r["title"] for r in existing}
    missing = [bid for bid in book_ids if bid not in existing_map]
    valid_updates = [u for u in updates if u.get("book_id") in existing_map]

    if dry_run:
        return {
            "status": "dry_run",
            "total": len(updates),
            "valid": len(valid_updates),
            "missing_ids": missing,
            "preview": [
                {
                    "book_id": u["book_id"],
                    "title": existing_map.get(u["book_id"], "?"),
                    "fields": u.get("fields", {}),
                }
                for u in valid_updates[:20]
            ],
            "message": (
                f"Would update {len(valid_updates)} book(s)"
                + (f" ({len(missing)} IDs not found)." if missing else ".")
                + " Set dry_run=false to execute."
            ),
        }

    applied, errors = [], []
    touched_relational_any = False
    path_affected_ids: list[int] = []
    for u in valid_updates:
        try:
            fields = u.get("fields", {})
            if _RELATIONAL_FIELDS & fields.keys():
                touched_relational_any = True
            if _PATH_AFFECTING_FIELDS & fields.keys():
                path_affected_ids.append(u["book_id"])
            # Skip per-row cleanup; we run a single global cleanup at the end
            # so the cost is paid once instead of N times.
            result = _set_metadata_sqlite(backend, u["book_id"], fields, cleanup_orphans=False)
            applied.append({
                "book_id": u["book_id"],
                "title": existing_map[u["book_id"]],
                "changes": result.get("changes", []),
            })
        except Exception as exc:
            errors.append({"book_id": u["book_id"], "error": str(exc)})

    # Single post-bulk orphan sweep — see _set_metadata_sqlite for rationale.
    orphans_cleaned = None
    if touched_relational_any and applied:
        try:
            conn = backend.connect_write(timeout=15)
            try:
                orphans_cleaned = _cleanup_orphans(conn)
            finally:
                conn.close()
        except Exception as exc:
            logger.exception("orphan cleanup failed after bulk_set_metadata")
            orphans_cleaned = {"status": "error", "error": str(exc)}

    result = {
        "status": "completed",
        "applied": len(applied),
        "errors": len(errors),
        "missing_ids": missing,
        "error_details": errors,
    }
    if orphans_cleaned is not None:
        result["orphans_cleaned"] = orphans_cleaned
    applied_ids = {a["book_id"] for a in applied}
    drifted = [bid for bid in path_affected_ids if bid in applied_ids]
    if drifted:
        result.update(_path_drift_next_steps(drifted))
    return result


def backup_database(backend, suffix: str | None = None) -> dict[str, Any]:
    """Create a backup copy of metadata.db (full SQLite file)."""
    try:
        backup_path = backend.backup_database(suffix)
        return {
            "status": "success",
            "backup_path": str(backup_path),
            "size_mb": round(backup_path.stat().st_size / 1024 / 1024, 1),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def vacuum_database(backend) -> dict[str, Any]:
    """Compact the database after bulk operations."""
    try:
        msg = backend.vacuum_database()
        return {"status": "success", "message": msg}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ── New tools using real calibredb commands ─────────────────────────────

def check_library(backend) -> dict[str, Any]:
    """
    Run calibredb check_library to detect integrity issues.
    This is Calibre's native integrity checker — finds:
    - Books without formats on disk
    - Extra files not in the database
    - Missing cover files
    - Invalid book directories
    """
    try:
        output = backend.run_calibredb("check_library", timeout=300)
        # Parse the output into structured categories
        result = {
            "status": "success",
            "raw_output": output.strip(),
            "issues": _parse_check_library_output(output),
        }
        total = sum(len(v) for v in result["issues"].values())
        result["total_issues"] = total
        return result
    except Exception as e:
        return {"status": "error", "message": str(e)}


def _parse_check_library_output(output: str) -> dict[str, list[str]]:
    """Parse calibredb check_library output into categories."""
    issues: dict[str, list[str]] = {}
    current_category = None

    for line in output.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        # Category headers end with ":"
        if line.endswith(":") and not line.startswith(" "):
            current_category = line.rstrip(":")
            issues[current_category] = []
        elif current_category is not None:
            issues[current_category].append(line)

    # If no categories were parsed, return the raw output as one block
    if not issues and output.strip():
        issues["uncategorized"] = [l.strip() for l in output.strip().splitlines() if l.strip()]

    return issues


def embed_metadata(
    backend,
    book_ids: list[int] | None = None,
    only_formats: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """
    Embed metadata from the Calibre database into the actual book files.
    After changing titles/authors via set_metadata, the .epub/.fb2 files
    still contain old metadata internally. This syncs them.

    Does NOT touch the per-book metadata.opf — that is backup_metadata_opf.

    Uses: calibredb embed_metadata

    Args:
        book_ids: Specific book IDs to process. If None, processes ALL books.
        only_formats: Comma-separated format list (e.g., "epub,fb2"). If None, all formats.
        dry_run: If True, only show what would be processed.
    """
    if dry_run:
        if book_ids:
            placeholders = ",".join("?" * len(book_ids))
            books = backend.query_db(f"""
                SELECT b.id, b.title, b.author_sort,
                       (SELECT GROUP_CONCAT(d.format, ', ') FROM data d WHERE d.book = b.id) as formats
                FROM books b WHERE b.id IN ({placeholders})
            """, tuple(book_ids))
        else:
            total = backend.query_db_scalar("SELECT COUNT(*) FROM books")
            return {
                "status": "dry_run",
                "scope": "all_books",
                "total_books": total,
                "only_formats": only_formats,
                "message": (
                    f"Would embed metadata into files for ALL {total:,} books. "
                    f"This is a long operation. Set dry_run=false to execute."
                ),
            }
        return {
            "status": "dry_run",
            "books": [{"id": b["id"], "title": b["title"], "formats": b["formats"]} for b in books],
            "only_formats": only_formats,
            "message": f"Would embed metadata into {len(books)} book(s). Set dry_run=false to execute.",
        }

    # Build args
    args = []
    if only_formats:
        args.extend(["--only-formats", only_formats])
    if book_ids:
        args.append(",".join(str(bid) for bid in book_ids))

    try:
        output = backend.run_calibredb("embed_metadata", args, timeout=600)
        return {
            "status": "success",
            "scope": f"{len(book_ids)} books" if book_ids else "all books",
            "only_formats": only_formats,
            "calibredb_output": output.strip(),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def backup_metadata_opf(backend, only_pending: bool = False) -> dict[str, Any]:
    """
    Export per-book metadata to OPF files using calibredb backup_metadata.
    Creates/updates .opf files inside each book's directory.

    Args:
        only_pending: If True, rewrite only the books queued in metadata_dirtied
            (every write tool here queues the books it changes); calibredb empties
            the queue as it goes. If False (default), rewrite all of them.

    This is different from backup_database — it's per-book OPF, useful as
    a safety net against database corruption.

    Runs as a detached background process to avoid MCP timeouts on large
    libraries (can take 10-30 min for 70k books). Returns immediately with
    the PID and log file path; check the log file to confirm completion.
    """
    try:
        pending = None
        if only_pending:
            pending = backend.query_db(
                "SELECT COUNT(*) AS n FROM metadata_dirtied"
            )[0]["n"]
            if not pending:
                return {
                    "status": "no_action",
                    "pending_books": 0,
                    "message": "No books are waiting for their metadata.opf to be rewritten.",
                }

        log_path = Path(backend.config.library_path) / "_backup_metadata.log"
        cmd = [
            backend.calibredb,
            "backup_metadata",
            "--with-library", backend.library,
        ]
        if not only_pending:
            cmd.append("--all")
        log_file = open(log_path, "w", encoding="utf-8")
        kwargs: dict = {
            "stdout": log_file,
            "stderr": subprocess.STDOUT,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = (
                subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            )
        else:
            kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **kwargs)
        if only_pending:
            return {
                "status": "started",
                "pid": proc.pid,
                "log_file": str(log_path),
                "pending_books": pending,
                "message": (
                    f"calibredb backup_metadata running in background (PID {proc.pid}) "
                    f"for {pending} pending book(s). Output is being written to: {log_path}. "
                    "It is done when raw_sql_query('SELECT COUNT(*) FROM metadata_dirtied') "
                    "returns 0; do not launch it again before that."
                ),
            }
        return {
            "status": "started",
            "pid": proc.pid,
            "log_file": str(log_path),
            "message": (
                f"calibredb backup_metadata running in background (PID {proc.pid}). "
                f"Output is being written to: {log_path}. "
                "Allow 10-30 min for large libraries. "
                "Check the log file's last lines to confirm completion."
            ),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def export_catalog(
    backend,
    output_file: str = "catalog.csv",
    fields: str | None = None,
) -> dict[str, Any]:
    """
    Export the library catalog using calibredb catalog.
    Produces a CSV file with the specified fields.

    Args:
        output_file: Output filename (default: catalog.csv).
                     Supported extensions: .csv, .xml, .epub, .mobi
        fields: Comma-separated field list (default: all fields).
                Example: "title,authors,series,tags,formats"
    """
    # Output path next to the library
    out_path = Path(backend.config.library_path) / output_file

    args = [str(out_path)]
    if fields:
        args.extend(["--fields", fields])

    try:
        output = backend.run_calibredb("catalog", args, timeout=300)
        size = out_path.stat().st_size if out_path.exists() else 0
        return {
            "status": "success",
            "output_file": str(out_path),
            "size_kb": round(size / 1024, 1),
            "calibredb_output": output.strip(),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def fts_index(
    backend,
    action: str = "status",
) -> dict[str, Any]:
    """
    Manage the full-text search index.

    Args:
        action: 'enable' to start indexing, 'disable' to remove index,
                'reindex' to rebuild, 'status' to check state.
    """
    action_map = {
        "status":  (["indexing", "status"], 120),
        "enable":  (["enable"], 120),
        "disable": (["disable"], 120),
        "reindex": (["reindex"], 600),
    }

    if action not in action_map:
        return {"status": "error", "message": f"Unknown action: {action}. Use 'status', 'enable', 'disable', or 'reindex'."}

    args, timeout = action_map[action]
    try:
        output = backend.run_calibredb("fts_index", args, timeout=timeout)
        return {"status": "success", "action": action, "output": output.strip()}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def fts_search(
    backend,
    query: str,
    limit: int = 50,
) -> dict[str, Any]:
    """
    Full-text search inside book contents.
    Requires FTS index to be enabled (use fts_index action=enable first).

    Args:
        query: Search query string
        limit: Maximum results to return
    """
    try:
        output = backend.run_calibredb("fts_search", [query], timeout=120)
        # Parse output — calibredb fts_search returns matched book IDs and snippets
        lines = [l.strip() for l in output.strip().splitlines() if l.strip()]

        results = []
        for line in lines[:limit]:
            results.append(line)

        return {
            "status": "success",
            "query": query,
            "raw_results": results,
            "count": len(results),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}

"""Safe SQLite reader/writer for Cursor's state.vscdb databases."""

import json
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Optional


def _decode_sqlite_text(val: Any) -> Optional[str]:
    """Decode a SQLite TEXT/BLOB value to str, or None if it cannot be decoded."""
    if val is None:
        return None
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    if isinstance(val, str):
        return val
    return str(val)


def is_subagent_composer(composer_id: str, composer_data: Optional[dict] = None) -> bool:
    """Return True when a composer should be classified as a subagent.

    Matches Cursor 3.32+/3.35+ composerHeaders.isSubagent:
    0 if isBestOfNSubcomposer is truthy; else 1 if composerId starts with
    "task-" or subagentInfo.parentComposerId is truthy; else 0.
    """
    data = composer_data if isinstance(composer_data, dict) else {}
    if data.get("isBestOfNSubcomposer"):
        return False
    if composer_id.startswith("task-"):
        return True
    parent_id = (data.get("subagentInfo") or {}).get("parentComposerId")
    return bool(parent_id)


def extract_conversation_headers(
    composer_data: Optional[dict],
    conv_headers: Optional[dict[str, Any]] = None,
) -> list[dict]:
    """Combine fullConversationHeadersOnly and sharded composerConvHeaders.

    Keeps only dict items. When both sources are non-empty, deduplicates by
    bubbleId while preserving first-seen order and keeping dicts without
    bubbleId.
    """
    full: list[dict] = []
    if isinstance(composer_data, dict):
        raw_full = composer_data.get("fullConversationHeadersOnly") or []
        if isinstance(raw_full, list):
            full = [h for h in raw_full if isinstance(h, dict)]

    sharded: list[dict] = []
    if isinstance(conv_headers, dict):
        for suffix in sorted(conv_headers.keys()):
            chunk = conv_headers[suffix]
            if isinstance(chunk, list):
                sharded.extend(h for h in chunk if isinstance(h, dict))

    if full and sharded:
        seen: set[str] = set()
        combined: list[dict] = []
        for header in full + sharded:
            bubble_id = header.get("bubbleId")
            if bubble_id:
                if bubble_id in seen:
                    continue
                seen.add(bubble_id)
            combined.append(header)
        return combined
    if full:
        return full
    return sharded


def get_conversation_message_count(
    composer_data: Optional[dict],
    conv_headers: Optional[dict[str, Any]] = None,
) -> int:
    """Return the unified conversation header count."""
    return len(extract_conversation_headers(composer_data, conv_headers))


def get_conversation_header_bubble_ids(
    composer_data: Optional[dict],
    conv_headers: Optional[dict[str, Any]] = None,
) -> set[str]:
    """Return bubble IDs present in the unified conversation headers."""
    return {
        h["bubbleId"]
        for h in extract_conversation_headers(composer_data, conv_headers)
        if h.get("bubbleId")
    }


def _composer_header_row_values(header_entry: dict) -> Optional[tuple]:
    """Map a header dict to the 10 composerHeaders column values."""
    composer_id = header_entry.get("composerId")
    if not composer_id:
        return None

    workspace_id = (header_entry.get("workspaceIdentifier") or {}).get("id")
    created_at = header_entry.get("createdAt")
    last_updated_at = header_entry.get("lastUpdatedAt")
    is_archived = 1 if header_entry.get("isArchived") else 0
    is_subagent = 0 if header_entry.get("isBestOfNSubcomposer") else (
        1 if is_subagent_composer(composer_id, header_entry) else 0
    )
    base = last_updated_at if last_updated_at is not None else (
        created_at if created_at is not None else 0
    )
    if is_archived == 1:
        recency = max(base, header_entry.get("archivedAt") or 0)
    else:
        recency = base
    checkpoint_at = header_entry.get("conversationCheckpointLastUpdatedAt")
    subagent_type_name = (header_entry.get("subagentInfo") or {}).get("subagentTypeName") or ""
    value = json.dumps(header_entry, separators=(",", ":"))
    return (
        composer_id,
        workspace_id,
        created_at,
        last_updated_at,
        is_archived,
        is_subagent,
        recency,
        checkpoint_at,
        subagent_type_name,
        value,
    )


class CursorDB:
    """Safe interface to a Cursor state.vscdb database.

    All reads are performed on a temporary copy of the database to avoid
    locking conflicts with a running Cursor instance. Writes operate on
    the original file and require Cursor to be closed.
    """

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._tmp_path: Optional[Path] = None
        self._conn: Optional[sqlite3.Connection] = None

    def _ensure_read_copy(self) -> sqlite3.Connection:
        """Copy the database to a temp file and open a read-only connection."""
        if self._conn is not None:
            return self._conn

        if not self.db_path.exists():
            raise FileNotFoundError(f"Database not found: {self.db_path}")

        # Copy the main db file and any WAL/SHM files
        tmp_dir = tempfile.mkdtemp(prefix="cursaves-")
        tmp_db = Path(tmp_dir) / "state.vscdb"
        shutil.copy2(self.db_path, tmp_db)

        # Also copy WAL and SHM if they exist (needed for recent writes)
        for suffix in ("-wal", "-shm"):
            wal_file = self.db_path.parent / (self.db_path.name + suffix)
            if wal_file.exists():
                shutil.copy2(wal_file, Path(tmp_dir) / (tmp_db.name + suffix))

        self._tmp_path = tmp_db
        self._conn = sqlite3.connect(str(tmp_db))
        # Checkpoint WAL into main db for consistent reads
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass  # Not in WAL mode, that's fine
        return self._conn

    def close(self):
        """Close connections and clean up temp files."""
        if self._conn:
            self._conn.close()
            self._conn = None
        if hasattr(self, "_write_conn") and self._write_conn:
            self._write_conn.close()
            self._write_conn = None
        if self._tmp_path:
            shutil.rmtree(self._tmp_path.parent, ignore_errors=True)
            self._tmp_path = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    # ── Read operations (on temp copy) ──────────────────────────────

    def get_item(self, key: str, table: str = "ItemTable") -> Optional[str]:
        """Get a value from the key-value store."""
        conn = self._ensure_read_copy()
        try:
            row = conn.execute(
                f"SELECT value FROM {table} WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            val = row[0]
            if isinstance(val, bytes):
                return val.decode("utf-8", errors="replace")
            return val
        except sqlite3.OperationalError:
            return None

    def get_item_binary(self, key: str, table: str = "ItemTable") -> Optional[bytes]:
        """Get a raw binary value from the key-value store."""
        conn = self._ensure_read_copy()
        try:
            row = conn.execute(
                f"SELECT value FROM {table} WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            val = row[0]
            if isinstance(val, str):
                return val.encode("utf-8")
            return val
        except sqlite3.OperationalError:
            return None

    def get_disk_kv(self, key: str) -> Optional[str]:
        """Get a value from the cursorDiskKV table."""
        return self.get_item(key, table="cursorDiskKV")

    def list_keys(self, prefix: str = "", table: str = "cursorDiskKV") -> list[str]:
        """List all keys in a table, optionally filtered by prefix."""
        conn = self._ensure_read_copy()
        try:
            if prefix:
                rows = conn.execute(
                    f"SELECT key FROM {table} WHERE key LIKE ?", (prefix + "%",)
                ).fetchall()
            else:
                rows = conn.execute(f"SELECT key FROM {table}").fetchall()
            return [r[0] for r in rows]
        except sqlite3.OperationalError:
            return []

    def count_keys_by_chat_prefix(
        self, key_type: str, table: str = "cursorDiskKV"
    ) -> dict[str, int]:
        """Count keys grouped by chat ID for a given key type prefix.

        For example, key_type="bubbleId" counts all keys like
        "bubbleId:<uuid>:..." and returns {<uuid>: count, ...}.

        Uses a single SQL query — efficient even on large databases.
        """
        conn = self._ensure_read_copy()
        result: dict[str, int] = {}
        try:
            prefix = key_type + ":"
            rows = conn.execute(
                f"""SELECT SUBSTR(key, {len(prefix) + 1}, 36) AS cid, COUNT(*)
                    FROM {table}
                    WHERE key LIKE ?
                    GROUP BY cid""",
                (prefix + "%",),
            ).fetchall()
            for cid, count in rows:
                if cid and len(cid) == 36:
                    result[cid] = count
        except sqlite3.OperationalError:
            pass
        return result

    def get_json(self, key: str, table: str = "cursorDiskKV") -> Optional[Any]:
        """Get and parse a JSON value."""
        raw = self.get_item(key, table=table)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    def has_table(self, table_name: str) -> bool:
        """Return True if the named table exists in the database."""
        conn = self._ensure_read_copy()
        try:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table_name,),
            ).fetchone()
            return row is not None
        except sqlite3.OperationalError:
            return False

    def get_composer_headers(self, include_subagents: bool = False) -> list[dict]:
        """Read composer header entries from the composerHeaders table.

        When include_subagents is False, rows with COALESCE(isSubagent, 0) = 0
        are returned. Results are ordered by recency DESC, composerId ASC.
        Malformed or non-dict JSON values are skipped.
        """
        conn = self._ensure_read_copy()
        try:
            if include_subagents:
                rows = conn.execute(
                    "SELECT composerId, workspaceId, value FROM composerHeaders "
                    "ORDER BY recency DESC, composerId ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT composerId, workspaceId, value FROM composerHeaders "
                    "WHERE COALESCE(isSubagent, 0) = 0 "
                    "ORDER BY recency DESC, composerId ASC"
                ).fetchall()
        except sqlite3.OperationalError:
            return []

        headers: list[dict] = []
        for composer_id, workspace_id, value in rows:
            raw = _decode_sqlite_text(value)
            if raw is None:
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            entry.setdefault("composerId", composer_id)
            if workspace_id:
                wi = entry.get("workspaceIdentifier")
                if not isinstance(wi, dict):
                    entry["workspaceIdentifier"] = {"id": workspace_id}
                elif not wi.get("id"):
                    wi["id"] = workspace_id
            headers.append(entry)
        return headers

    def get_subagent_composer_ids(self) -> set[str]:
        """Return composer IDs marked isSubagent=1 in composerHeaders."""
        if not self.has_table("composerHeaders"):
            return set()
        conn = self._ensure_read_copy()
        try:
            rows = conn.execute(
                "SELECT composerId FROM composerHeaders "
                "WHERE COALESCE(isSubagent, 0) = 1"
            ).fetchall()
            return {row[0] for row in rows if row[0]}
        except sqlite3.OperationalError:
            return set()

    def get_conv_header_chunks(self, composer_id: str) -> dict[str, list[dict]]:
        """Read sharded composerConvHeaders chunks for one composer.

        Returns {chunk_suffix: parsed_list} for each valid JSON list value.
        """
        conn = self._ensure_read_copy()
        prefix = f"composerConvHeaders:{composer_id}:"
        result: dict[str, list[dict]] = {}
        try:
            rows = conn.execute(
                "SELECT key, value FROM cursorDiskKV WHERE key LIKE ? ORDER BY key ASC",
                (prefix + "%",),
            ).fetchall()
        except sqlite3.OperationalError:
            return {}

        for key, value in rows:
            raw = _decode_sqlite_text(value)
            if raw is None:
                continue
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, list):
                continue
            suffix = key[len(prefix):] if isinstance(key, str) and key.startswith(prefix) else None
            if suffix is None:
                decoded_key = _decode_sqlite_text(key)
                if not decoded_key or not decoded_key.startswith(prefix):
                    continue
                suffix = decoded_key[len(prefix):]
            result[suffix] = parsed
        return result

    def get_all_conv_header_counts(self) -> dict[str, int]:
        """Sum composerConvHeaders list lengths grouped by composer ID."""
        conn = self._ensure_read_copy()
        counts: dict[str, int] = {}
        try:
            rows = conn.execute(
                "SELECT key, value FROM cursorDiskKV WHERE key LIKE ?",
                ("composerConvHeaders:%",),
            ).fetchall()
        except sqlite3.OperationalError:
            return {}

        for key, value in rows:
            decoded_key = _decode_sqlite_text(key)
            if not decoded_key or decoded_key.count(":") < 2:
                continue
            composer_id = decoded_key.split(":", 1)[1].rsplit(":", 1)[0]
            if not composer_id:
                continue
            raw = _decode_sqlite_text(value)
            if raw is None:
                continue
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, list):
                continue
            counts[composer_id] = counts.get(composer_id, 0) + len(parsed)
        return counts

    # ── Write operations (on original file) ─────────────────────────

    def _get_write_conn(self) -> sqlite3.Connection:
        """Get or create a connection for write operations on the ORIGINAL database."""
        if not hasattr(self, "_write_conn") or self._write_conn is None:
            self._write_conn = sqlite3.connect(str(self.db_path))
        return self._write_conn

    def write_item(self, key: str, value: str, table: str = "ItemTable"):
        """Write a value to the key-value store on the ORIGINAL database.

        This operates directly on the original file, not the temp copy.
        Caller must ensure Cursor is not running.
        """
        conn = self._get_write_conn()
        conn.execute(
            f"INSERT OR REPLACE INTO {table} (key, value) VALUES (?, ?)",
            (key, value),
        )
        conn.commit()

    def write_disk_kv(self, key: str, value: str):
        """Write a value to cursorDiskKV on the ORIGINAL database."""
        self.write_item(key, value, table="cursorDiskKV")

    def write_json(self, key: str, data: Any, table: str = "cursorDiskKV"):
        """Write a JSON value to the ORIGINAL database."""
        self.write_item(key, json.dumps(data, separators=(",", ":")), table=table)

    def write_batch(self, items: list[tuple[str, str]], table: str = "cursorDiskKV"):
        """Write multiple key-value pairs in a single transaction.

        Much faster than calling write_item() in a loop -- uses one
        connection and one transaction for all items.
        """
        conn = self._get_write_conn()
        conn.execute("BEGIN")
        try:
            conn.executemany(
                f"INSERT OR REPLACE INTO {table} (key, value) VALUES (?, ?)",
                items,
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def write_json_batch(self, items: list[tuple[str, Any]], table: str = "cursorDiskKV"):
        """Write multiple JSON key-value pairs in a single transaction."""
        serialized = [
            (key, json.dumps(data, separators=(",", ":")))
            for key, data in items
        ]
        self.write_batch(serialized, table=table)

    def delete_keys(self, keys: list[str], table: str = "cursorDiskKV") -> int:
        """Delete multiple keys in a single transaction on the ORIGINAL database.

        Returns the number of rows deleted.
        """
        if not keys:
            return 0
        conn = self._get_write_conn()
        conn.execute("BEGIN")
        try:
            total = 0
            for batch_start in range(0, len(keys), 500):
                batch = keys[batch_start:batch_start + 500]
                placeholders = ",".join("?" for _ in batch)
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE key IN ({placeholders})", batch
                )
                total += cur.rowcount
            conn.execute("COMMIT")
            return total
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def delete_keys_by_prefix(self, prefix: str, table: str = "cursorDiskKV") -> int:
        """Delete all keys matching a prefix on the ORIGINAL database.

        Returns the number of rows deleted.
        """
        conn = self._get_write_conn()
        cur = conn.execute(
            f"DELETE FROM {table} WHERE key LIKE ?", (prefix + "%",)
        )
        conn.commit()
        return cur.rowcount

    def _bump_composer_headers_version(self, conn: sqlite3.Connection) -> None:
        """Bump ItemTable composer.composerHeaders.version as a change signal."""
        try:
            conn.execute(
                "INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)",
                (
                    "composer.composerHeaders.version",
                    f"{int(time.time() * 1000)}-1",
                ),
            )
        except sqlite3.OperationalError:
            pass

    def upsert_composer_header(self, header_entry: dict, *, bump_version: bool = True) -> None:
        """Insert or update a single composerHeaders row."""
        self.upsert_composer_headers_batch([header_entry], bump_version=bump_version)

    def upsert_composer_headers_batch(
        self, header_entries: list[dict], *, bump_version: bool = True
    ) -> None:
        """Insert or update composerHeaders rows in one transaction."""
        rows = []
        for entry in header_entries:
            if not isinstance(entry, dict):
                continue
            values = _composer_header_row_values(entry)
            if values is not None:
                rows.append(values)
        if not rows:
            return

        conn = self._get_write_conn()
        conn.execute("BEGIN")
        try:
            conn.executemany(
                """
                INSERT INTO composerHeaders (
                    composerId, workspaceId, createdAt, lastUpdatedAt, isArchived,
                    isSubagent, recency, checkpointAt, subagentTypeName, value
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(composerId) DO UPDATE SET
                    workspaceId = excluded.workspaceId,
                    createdAt = excluded.createdAt,
                    lastUpdatedAt = excluded.lastUpdatedAt,
                    isArchived = excluded.isArchived,
                    isSubagent = excluded.isSubagent,
                    recency = excluded.recency,
                    checkpointAt = excluded.checkpointAt,
                    subagentTypeName = excluded.subagentTypeName,
                    value = excluded.value
                """,
                rows,
            )
            if bump_version:
                self._bump_composer_headers_version(conn)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def delete_composer_header(self, composer_id: str, *, bump_version: bool = True) -> int:
        """Delete a single composerHeaders row. Returns the number of rows deleted."""
        return self.delete_composer_headers([composer_id], bump_version=bump_version)

    def delete_composer_headers(
        self, composer_ids: list[str], *, bump_version: bool = True
    ) -> int:
        """Delete composerHeaders rows in batches of 500. Returns total deleted."""
        if not composer_ids:
            return 0
        conn = self._get_write_conn()
        conn.execute("BEGIN")
        try:
            total = 0
            for batch_start in range(0, len(composer_ids), 500):
                batch = composer_ids[batch_start:batch_start + 500]
                placeholders = ",".join("?" for _ in batch)
                cur = conn.execute(
                    f"DELETE FROM composerHeaders WHERE composerId IN ({placeholders})",
                    batch,
                )
                total += cur.rowcount
            if total > 0 and bump_version:
                self._bump_composer_headers_version(conn)
            conn.execute("COMMIT")
            return total
        except Exception:
            conn.execute("ROLLBACK")
            raise



def backup_db(db_path: Path, keep: int = 2) -> Path:
    """Create a timestamped backup of a database file.

    Keeps only the most recent `keep` backups (default 2) and deletes
    older ones to prevent unbounded disk usage. The global DB can be
    multi-GB, so even a handful of stale backups can fill a disk.

    Returns the path to the new backup.
    """
    from datetime import datetime

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = db_path.parent / f"{db_path.stem}.backup_{timestamp}{db_path.suffix}"
    shutil.copy2(db_path, backup_path)

    for suffix in ("-wal", "-shm"):
        wal = db_path.parent / (db_path.name + suffix)
        if wal.exists():
            shutil.copy2(wal, db_path.parent / (backup_path.name + suffix))

    # Clean up old backups, keeping only the newest `keep`
    pattern = f"{db_path.stem}.backup_*{db_path.suffix}"
    old_backups = sorted(
        db_path.parent.glob(pattern),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for stale in old_backups[keep:]:
        stale.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            sidecar = stale.parent / (stale.name + suffix)
            sidecar.unlink(missing_ok=True)

    return backup_path

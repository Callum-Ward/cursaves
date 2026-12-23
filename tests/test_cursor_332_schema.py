"""Tests for Cursor 3.32+/3.35+ composerHeaders and composerConvHeaders support."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from cursor_saves import cli, db, export, importer, paths


COMPOSER_HEADERS_DDL = """
CREATE TABLE composerHeaders (
    composerId TEXT PRIMARY KEY,
    workspaceId TEXT,
    createdAt INTEGER,
    lastUpdatedAt INTEGER,
    isArchived INTEGER,
    isSubagent INTEGER,
    recency INTEGER,
    checkpointAt INTEGER,
    subagentTypeName TEXT,
    value TEXT
);
CREATE INDEX idx_composerHeaders_0 ON composerHeaders (workspaceId, isSubagent, isArchived, recency);
CREATE INDEX idx_composerHeaders_1 ON composerHeaders (recency, composerId);
"""


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE IF NOT EXISTS ItemTable (key TEXT UNIQUE, value BLOB)")
    conn.execute("CREATE TABLE IF NOT EXISTS cursorDiskKV (key TEXT UNIQUE, value BLOB)")
    return conn


def create_cursor_335_db(db_path: Path) -> None:
    """Create a Cursor 3.32+/3.35+ global DB with composerHeaders."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = _connect(db_path)
    conn.executescript(COMPOSER_HEADERS_DDL)
    conn.execute(
        "INSERT OR REPLACE INTO cursorDiskKV (key, value) VALUES (?, ?)",
        ("composer.composerHeaders.migratedToTable", "1"),
    )
    conn.commit()
    conn.close()


def create_legacy_db(db_path: Path) -> None:
    """Create a pre-3.32 global DB without composerHeaders."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = _connect(db_path)
    conn.commit()
    conn.close()


def create_workspace_db(db_path: Path, selected_ids: list[str] | None = None) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = _connect(db_path)
    payload = {
        "selectedComposerIds": list(selected_ids or []),
        "hasMigratedComposerData": True,
        "hasMigratedMultipleComposers": True,
    }
    conn.execute(
        "INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)",
        ("composer.composerData", json.dumps(payload, separators=(",", ":"))),
    )
    conn.commit()
    conn.close()


def put_kv(db_path: Path, key: str, value, table: str = "cursorDiskKV") -> None:
    conn = sqlite3.connect(str(db_path))
    raw = value if isinstance(value, (str, bytes)) else json.dumps(value, separators=(",", ":"))
    conn.execute(
        f"INSERT OR REPLACE INTO {table} (key, value) VALUES (?, ?)",
        (key, raw),
    )
    conn.commit()
    conn.close()


def get_kv(db_path: Path, key: str, table: str = "cursorDiskKV"):
    conn = sqlite3.connect(str(db_path))
    row = conn.execute(f"SELECT value FROM {table} WHERE key = ?", (key,)).fetchone()
    conn.close()
    if row is None:
        return None
    val = row[0]
    if isinstance(val, bytes):
        val = val.decode("utf-8")
    try:
        return json.loads(val)
    except (json.JSONDecodeError, TypeError):
        return val


def insert_composer_header_row(
    db_path: Path,
    composer_id: str,
    workspace_id: str,
    entry: dict,
    *,
    created_at=None,
    last_updated_at=None,
    is_archived: int = 0,
    is_subagent: int = 0,
    recency: int = 0,
    subagent_type_name: str = "",
) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        INSERT OR REPLACE INTO composerHeaders (
            composerId, workspaceId, createdAt, lastUpdatedAt, isArchived,
            isSubagent, recency, checkpointAt, subagentTypeName, value
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            composer_id,
            workspace_id,
            created_at,
            last_updated_at,
            is_archived,
            is_subagent,
            recency,
            None,
            subagent_type_name,
            json.dumps(entry, separators=(",", ":")),
        ),
    )
    conn.commit()
    conn.close()


def fetch_composer_header_row(db_path: Path, composer_id: str) -> dict | None:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM composerHeaders WHERE composerId = ?", (composer_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def count_composer_header_rows(db_path: Path, composer_id: str) -> int:
    conn = sqlite3.connect(str(db_path))
    row = conn.execute(
        "SELECT COUNT(*) FROM composerHeaders WHERE composerId = ?", (composer_id,)
    ).fetchone()
    conn.close()
    return int(row[0]) if row else 0


def linux_workspace_id(project_path: str) -> str:
    norm_path = os.path.normpath(project_path)
    st = os.stat(norm_path)
    return hashlib.md5((norm_path + str(st.st_ino)).encode("utf-8")).hexdigest()


def make_workspace(ws_storage: Path, ws_id: str, project_path: str, selected_ids=None) -> Path:
    ws_dir = ws_storage / ws_id
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "workspace.json").write_text(
        json.dumps({"folder": "file://" + os.path.normpath(project_path)})
    )
    create_workspace_db(ws_dir / "state.vscdb", selected_ids=selected_ids)
    return ws_dir


def header_chunk(bubble_ids: list[str], tool_path: str | None = None) -> list[dict]:
    headers = []
    for i, bid in enumerate(bubble_ids):
        item = {"bubbleId": bid, "type": 1, "createdAt": 1000 + i}
        if tool_path:
            item["grouping"] = {"toolDisplayPath": tool_path}
        headers.append(item)
    return headers


class CursorSchemaTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.user_dir = self.root / "Cursor" / "User"
        self.global_db = self.user_dir / "globalStorage" / "state.vscdb"
        self.ws_storage = self.user_dir / "workspaceStorage"
        self.ws_storage.mkdir(parents=True)
        self.snapshots_dir = self.root / "snapshots"
        self.snapshots_dir.mkdir()
        self.project_dir = self.root / "project"
        self.project_dir.mkdir()
        self.project_path = str(self.project_dir)

        self._patches = [
            patch.object(paths, "get_global_db_path", return_value=self.global_db),
            patch.object(paths, "get_workspace_storage_dir", return_value=self.ws_storage),
            patch.object(paths, "get_snapshots_dir", return_value=self.snapshots_dir),
        ]
        for p in self._patches:
            p.start()
        paths.invalidate_headers_cache()

    def tearDown(self):
        paths.invalidate_headers_cache()
        for p in self._patches:
            p.stop()
        self._tmp.cleanup()

    def _write_snapshot(self, snapshot: dict) -> Path:
        path = self.root / f"{snapshot['composerId']}.json"
        path.write_text(json.dumps(snapshot))
        return path

    def _base_snapshot(
        self,
        composer_id: str,
        *,
        name: str = "Sharded chat",
        bubble_ids: list[str] | None = None,
        source_path: str | None = None,
        last_updated_at=None,
        created_at: int = 111,
        include_last_updated: bool = False,
        conv_headers: dict | None = None,
        full_headers: list | None = None,
    ) -> dict:
        bubble_ids = bubble_ids or ["b1", "b2"]
        composer_data = {
            "composerId": composer_id,
            "name": name,
            "createdAt": created_at,
            "fullConversationHeadersOnly": full_headers if full_headers is not None else [],
            "unifiedMode": "agent",
        }
        if include_last_updated:
            composer_data["lastUpdatedAt"] = last_updated_at
        snapshot = {
            "version": 3,
            "exportedAt": "2026-01-01T00:00:00+00:00",
            "sourceMachine": "test-machine",
            "sourceProjectPath": source_path or self.project_path,
            "projectIdentifier": "project",
            "composerId": composer_id,
            "composerData": composer_data,
            "contentBlobs": {},
            "bubbleEntries": {bid: {"text": f"msg {bid}", "bubbleId": bid} for bid in bubble_ids},
            "checkpoints": {},
            "agentBlobs": {},
            "messageContexts": {},
        }
        if conv_headers is not None:
            snapshot["convHeaders"] = conv_headers
        return snapshot


class TestRequirement1ExportAndDiscovery(CursorSchemaTestCase):
    def test_335_discovery_export_and_meta_count(self):
        create_cursor_335_db(self.global_db)
        ws_id = "ws335discovery000000000000000001"
        ws_dir = make_workspace(self.ws_storage, ws_id, self.project_path)

        chat_id = "11111111-1111-1111-1111-111111111111"
        sub_id = "task-22222222-2222-2222-2222-222222222222"
        chat_entry = {
            "composerId": chat_id,
            "name": "Visible chat",
            "createdAt": 100,
            "workspaceIdentifier": {"id": ws_id},
        }
        sub_entry = {
            "composerId": sub_id,
            "name": "Subagent chat",
            "createdAt": 90,
            "workspaceIdentifier": {"id": ws_id},
        }
        insert_composer_header_row(
            self.global_db, chat_id, ws_id, chat_entry, created_at=100, recency=100
        )
        insert_composer_header_row(
            self.global_db,
            sub_id,
            ws_id,
            sub_entry,
            created_at=90,
            recency=90,
            is_subagent=1,
        )

        put_kv(
            self.global_db,
            f"composerData:{chat_id}",
            {
                "composerId": chat_id,
                "name": "Visible chat",
                "createdAt": 100,
                "fullConversationHeadersOnly": [],
                "headerLog": {"chunkSize": 256, "chunkCount": 2, "count": 3},
            },
        )
        put_kv(
            self.global_db,
            f"composerConvHeaders:{chat_id}:000000",
            header_chunk(["b1", "b2"]),
        )
        put_kv(
            self.global_db,
            f"composerConvHeaders:{chat_id}:000001",
            header_chunk(["b3"]),
        )
        put_kv(self.global_db, f"bubbleId:{chat_id}:b1", {"bubbleId": "b1"})
        put_kv(self.global_db, f"bubbleId:{chat_id}:b2", {"bubbleId": "b2"})
        put_kv(self.global_db, f"bubbleId:{chat_id}:b3", {"bubbleId": "b3"})

        headers = paths.get_global_composer_headers()
        ids = {h.get("composerId") for h in headers}
        self.assertIn(chat_id, ids)
        self.assertNotIn(sub_id, ids)

        ws_ids = paths.get_workspace_composer_ids(ws_dir / "state.vscdb")
        self.assertIn(chat_id, ws_ids)
        self.assertNotIn(sub_id, ws_ids)

        snapshot = export.export_conversation(self.project_path, chat_id)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["version"], 3)
        self.assertIn("convHeaders", snapshot)
        self.assertEqual(set(snapshot["convHeaders"].keys()), {"000000", "000001"})

        saved = export.save_snapshot(snapshot, self.snapshots_dir)
        meta = json.loads((saved.parent / f"{chat_id}.meta.json").read_text())
        self.assertEqual(meta["messageCount"], 3)
        self.assertGreater(meta["messageCount"], 0)

        listed = export.list_conversations(self.project_path, workspace_dir=ws_dir)
        match = next(c for c in listed if c["id"] == chat_id)
        self.assertEqual(match["messageCount"], 3)


class TestRequirement2ImportAndRewrite(CursorSchemaTestCase):
    def test_import_rewrites_paths_and_upserts_composer_headers(self):
        create_cursor_335_db(self.global_db)
        source_dir = self.root / "source-project"
        source_dir.mkdir()
        source_path = str(source_dir)
        target_path = self.project_path

        composer_id = "33333333-3333-3333-3333-333333333333"
        conv_headers = {
            "000000": header_chunk(["b1", "b2"], tool_path=source_path + "/src/app.py"),
        }
        snapshot = self._base_snapshot(
            composer_id,
            bubble_ids=["b1", "b2"],
            source_path=source_path,
            created_at=555,
            conv_headers=conv_headers,
        )
        snapshot["checkpoints"] = {"cp1": {"path": source_path + "/README.md"}}
        snap_path = self._write_snapshot(snapshot)

        ok = importer.import_snapshot(snap_path, target_path, skip_backup=True)
        self.assertTrue(ok)

        expected_ws_id = linux_workspace_id(target_path)
        ws_dir = self.ws_storage / expected_ws_id
        self.assertTrue(ws_dir.is_dir())

        written = get_kv(self.global_db, f"composerData:{composer_id}")
        self.assertEqual(written["workspaceIdentifier"]["id"], expected_ws_id)

        chunk = get_kv(self.global_db, f"composerConvHeaders:{composer_id}:000000")
        self.assertEqual(
            chunk[0]["grouping"]["toolDisplayPath"],
            target_path + "/src/app.py",
        )
        self.assertIsNotNone(get_kv(self.global_db, f"bubbleId:{composer_id}:b1"))
        self.assertIsNotNone(get_kv(self.global_db, f"checkpointId:{composer_id}:cp1"))

        row = fetch_composer_header_row(self.global_db, composer_id)
        self.assertIsNotNone(row)
        self.assertEqual(row["workspaceId"], expected_ws_id)
        self.assertEqual(row["createdAt"], 555)
        self.assertIsNone(row["lastUpdatedAt"])
        self.assertEqual(row["recency"], 555)
        self.assertEqual(row["isSubagent"], 0)
        self.assertEqual(row["subagentTypeName"], "")
        value = json.loads(row["value"])
        self.assertEqual(value["workspaceIdentifier"]["id"], expected_ws_id)
        self.assertNotIn("lastUpdatedAt", value)

        version = get_kv(self.global_db, "composer.composerHeaders.version", table="ItemTable")
        self.assertIsInstance(version, str)
        self.assertTrue(version.endswith("-1"))

    def test_linux_prefers_md5_workspace_over_legacy_uuid(self):
        create_cursor_335_db(self.global_db)
        expected_ws_id = linux_workspace_id(self.project_path)
        legacy_id = uuid.uuid4().hex
        legacy_dir = make_workspace(self.ws_storage, legacy_id, self.project_path)
        md5_dir = make_workspace(self.ws_storage, expected_ws_id, self.project_path)
        os.utime(legacy_dir, (legacy_dir.stat().st_atime, legacy_dir.stat().st_mtime + 50))

        chosen = importer.find_or_create_workspace(self.project_path)
        self.assertEqual(chosen, md5_dir)
        self.assertNotEqual(chosen, legacy_dir)


class TestRequirement3ConflictDetection(CursorSchemaTestCase):
    def _seed_local(self, composer_id: str, bubble_ids: list[str], chunks: dict):
        create_cursor_335_db(self.global_db)
        put_kv(
            self.global_db,
            f"composerData:{composer_id}",
            {
                "composerId": composer_id,
                "name": "Conflict chat",
                "createdAt": 1,
                "fullConversationHeadersOnly": [],
            },
        )
        for bid in bubble_ids:
            put_kv(self.global_db, f"bubbleId:{composer_id}:{bid}", {"bubbleId": bid})
        for suffix, headers in chunks.items():
            put_kv(self.global_db, f"composerConvHeaders:{composer_id}:{suffix}", headers)

    def test_five_conflict_states_with_sharded_headers(self):
        composer_id = "44444444-4444-4444-4444-444444444444"
        self._seed_local(
            composer_id,
            ["b1", "b2"],
            {"000000": header_chunk(["b1", "b2"])},
        )

        self.assertEqual(
            importer._check_conflict(
                self.global_db, "missing-id", {"b1"}, {"b1"}
            ),
            "new",
        )
        self.assertEqual(
            importer._check_conflict(
                self.global_db, composer_id, {"b1", "b2"}, {"b1", "b2"}
            ),
            "identical",
        )
        self.assertEqual(
            importer._check_conflict(
                self.global_db, composer_id, {"b1", "b2", "b3"}, {"b1", "b2", "b3"}
            ),
            "incoming_newer",
        )
        self.assertEqual(
            importer._check_conflict(
                self.global_db, composer_id, {"b1"}, {"b1"}
            ),
            "local_ahead",
        )
        self.assertEqual(
            importer._check_conflict(
                self.global_db, composer_id, {"b1", "b3"}, {"b1", "b3"}
            ),
            "diverged",
        )

    def test_incoming_newer_clears_stale_chunks(self):
        composer_id = "55555555-5555-5555-5555-555555555555"
        ws_id = "wsconflict0000000000000000000001"
        make_workspace(self.ws_storage, ws_id, self.project_path)
        self._seed_local(
            composer_id,
            ["b1"],
            {
                "000000": header_chunk(["b1"]),
                "000001": header_chunk(["stale"]),
            },
        )
        snapshot = self._base_snapshot(
            composer_id,
            bubble_ids=["b1", "b2"],
            conv_headers={"000000": header_chunk(["b1", "b2"])},
        )
        snap_path = self._write_snapshot(snapshot)
        ok = importer.import_snapshot(
            snap_path, self.project_path, target_workspace_dir=self.ws_storage / ws_id,
            skip_backup=True,
        )
        self.assertTrue(ok)
        self.assertIsNone(get_kv(self.global_db, f"composerConvHeaders:{composer_id}:000001"))
        chunk = get_kv(self.global_db, f"composerConvHeaders:{composer_id}:000000")
        self.assertEqual([h["bubbleId"] for h in chunk], ["b1", "b2"])

    def test_diverged_writes_chunks_under_new_id(self):
        composer_id = "66666666-6666-6666-6666-666666666666"
        ws_id = "wsdiverged0000000000000000000001"
        make_workspace(self.ws_storage, ws_id, self.project_path)
        self._seed_local(
            composer_id,
            ["b1", "local-only"],
            {"000000": header_chunk(["b1", "local-only"])},
        )
        snapshot = self._base_snapshot(
            composer_id,
            bubble_ids=["b1", "incoming-only"],
            conv_headers={"000000": header_chunk(["b1", "incoming-only"])},
        )
        snap_path = self._write_snapshot(snapshot)
        ok = importer.import_snapshot(
            snap_path, self.project_path, target_workspace_dir=self.ws_storage / ws_id,
            skip_backup=True,
        )
        self.assertTrue(ok)

        conn = sqlite3.connect(str(self.global_db))
        keys = [
            r[0]
            for r in conn.execute(
                "SELECT key FROM cursorDiskKV WHERE key LIKE 'composerConvHeaders:%'"
            ).fetchall()
        ]
        conn.close()
        new_keys = [k for k in keys if composer_id not in k]
        self.assertTrue(new_keys)
        new_id = new_keys[0].split(":")[1]
        self.assertNotEqual(new_id, composer_id)
        self.assertIsNotNone(get_kv(self.global_db, f"composerConvHeaders:{new_id}:000000"))
        self.assertIsNotNone(get_kv(self.global_db, f"composerData:{composer_id}"))


class TestRequirement4IdenticalRepair(CursorSchemaTestCase):
    def test_identical_repairs_missing_composer_headers_despite_selected_ids(self):
        create_cursor_335_db(self.global_db)
        composer_id = "77777777-7777-7777-7777-777777777777"
        ws_id = "wsrepair000000000000000000000001"
        ws_dir = make_workspace(
            self.ws_storage, ws_id, self.project_path, selected_ids=[composer_id]
        )
        put_kv(
            self.global_db,
            f"composerData:{composer_id}",
            {
                "composerId": composer_id,
                "name": "Repair me",
                "createdAt": 42,
                "fullConversationHeadersOnly": [],
            },
        )
        put_kv(self.global_db, f"bubbleId:{composer_id}:b1", {"bubbleId": "b1"})
        put_kv(self.global_db, f"bubbleId:{composer_id}:b2", {"bubbleId": "b2"})
        put_kv(
            self.global_db,
            f"composerConvHeaders:{composer_id}:000000",
            header_chunk(["b1", "b2"]),
        )
        self.assertIsNone(fetch_composer_header_row(self.global_db, composer_id))

        snapshot = self._base_snapshot(
            composer_id,
            name="Repair me",
            bubble_ids=["b1", "b2"],
            created_at=42,
            conv_headers={"000000": header_chunk(["b1", "b2"])},
        )
        snap_path = self._write_snapshot(snapshot)

        backups_before = list(self.global_db.parent.glob("state.backup_*"))
        ok = importer.import_snapshot(
            snap_path, self.project_path, target_workspace_dir=ws_dir, skip_backup=True
        )
        self.assertTrue(ok)
        backups_after = list(self.global_db.parent.glob("state.backup_*"))
        self.assertEqual(backups_before, backups_after)

        row = fetch_composer_header_row(self.global_db, composer_id)
        self.assertIsNotNone(row)
        self.assertEqual(row["workspaceId"], ws_id)
        written = get_kv(self.global_db, f"composerData:{composer_id}")
        self.assertEqual(written["workspaceIdentifier"]["id"], ws_id)
        self.assertEqual(count_composer_header_rows(self.global_db, composer_id), 1)

        paths.invalidate_headers_cache()
        ok_again = importer.import_snapshot(
            snap_path, self.project_path, target_workspace_dir=ws_dir, skip_backup=True
        )
        self.assertTrue(ok_again)
        self.assertEqual(count_composer_header_rows(self.global_db, composer_id), 1)

    def test_identical_repair_honors_skip_backup_false(self):
        create_cursor_335_db(self.global_db)
        composer_id = "88888888-8888-8888-8888-888888888888"
        ws_id = "wsbackup000000000000000000000001"
        ws_dir = make_workspace(
            self.ws_storage, ws_id, self.project_path, selected_ids=[composer_id]
        )
        put_kv(
            self.global_db,
            f"composerData:{composer_id}",
            {
                "composerId": composer_id,
                "name": "Backup me",
                "createdAt": 7,
                "fullConversationHeadersOnly": [],
            },
        )
        put_kv(self.global_db, f"bubbleId:{composer_id}:b1", {"bubbleId": "b1"})
        put_kv(
            self.global_db,
            f"composerConvHeaders:{composer_id}:000000",
            header_chunk(["b1"]),
        )
        snapshot = self._base_snapshot(
            composer_id,
            name="Backup me",
            bubble_ids=["b1"],
            created_at=7,
            conv_headers={"000000": header_chunk(["b1"])},
        )
        snap_path = self._write_snapshot(snapshot)
        ok = importer.import_snapshot(
            snap_path, self.project_path, target_workspace_dir=ws_dir, skip_backup=False
        )
        self.assertTrue(ok)
        global_backups = list(self.global_db.parent.glob("state.backup_*"))
        ws_backups = list((ws_dir).glob("state.backup_*"))
        self.assertTrue(global_backups)
        self.assertTrue(ws_backups)


class TestRequirement5UnnamedShardedChat(CursorSchemaTestCase):
    def test_unnamed_chat_with_conv_headers_is_imported(self):
        create_cursor_335_db(self.global_db)
        composer_id = "99999999-9999-9999-9999-999999999999"
        ws_id = "wsunnamed00000000000000000000001"
        ws_dir = make_workspace(self.ws_storage, ws_id, self.project_path)
        snapshot = self._base_snapshot(
            composer_id,
            name="",
            bubble_ids=["b1"],
            conv_headers={"000000": header_chunk(["b1"])},
            full_headers=[],
        )
        snap_path = self._write_snapshot(snapshot)
        ok = importer.import_snapshot(
            snap_path, self.project_path, target_workspace_dir=ws_dir, skip_backup=True
        )
        self.assertTrue(ok)
        self.assertIsNotNone(get_kv(self.global_db, f"composerData:{composer_id}"))
        self.assertIsNotNone(fetch_composer_header_row(self.global_db, composer_id))


class TestRequirement6SecondaryCallers(CursorSchemaTestCase):
    def _seed_sharded_chat(self, composer_id: str, ws_id: str) -> Path:
        create_cursor_335_db(self.global_db)
        ws_dir = make_workspace(
            self.ws_storage, ws_id, self.project_path, selected_ids=[composer_id]
        )
        entry = {
            "composerId": composer_id,
            "name": "Secondary chat",
            "createdAt": 20,
            "workspaceIdentifier": {"id": ws_id},
        }
        insert_composer_header_row(
            self.global_db, composer_id, ws_id, entry, created_at=20, recency=20
        )
        put_kv(
            self.global_db,
            f"composerData:{composer_id}",
            {
                "composerId": composer_id,
                "name": "Secondary chat",
                "createdAt": 20,
                "fullConversationHeadersOnly": [],
            },
        )
        put_kv(
            self.global_db,
            f"composerConvHeaders:{composer_id}:000000",
            header_chunk(["b1", "b2"]),
        )
        put_kv(self.global_db, f"bubbleId:{composer_id}:b1", {"bubbleId": "b1"})
        put_kv(self.global_db, f"bubbleId:{composer_id}:b2", {"bubbleId": "b2"})
        paths.invalidate_headers_cache()
        return ws_dir

    def test_counts_sync_copy_doctor_migrate_purge_and_cli(self):
        composer_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        ws_id = "wssecondary000000000000000000001"
        ws_dir = self._seed_sharded_chat(composer_id, ws_id)

        snapshot = export.export_conversation(self.project_path, composer_id)
        snap_path = self.snapshots_dir / "project" / f"{composer_id}.json"
        snap_path.parent.mkdir(parents=True, exist_ok=True)
        snap_path.write_text(json.dumps(snapshot))
        meta = importer.read_snapshot_meta(snap_path)
        self.assertEqual(meta["messageCount"], 2)

        with db.CursorDB(self.global_db) as cdb:
            opens_before = True
            status = importer.get_sync_status_for_snapshot(composer_id, 2, _cdb=cdb)
            self.assertEqual(status, "up_to_date")
            self.assertTrue(opens_before)
            meta_path = self.snapshots_dir / "project" / f"{composer_id}.meta.json"
            meta_path.write_text(json.dumps({"messageCount": 2}))
            with patch.object(paths, "get_snapshots_dir", return_value=self.snapshots_dir):
                push_status = importer.get_push_status_for_conversation(
                    composer_id, "project", _cdb=cdb
                )
            self.assertEqual(push_status, "up_to_date")

        listed = export.list_conversations(self.project_path, workspace_dir=ws_dir)
        self.assertEqual(listed[0]["messageCount"], 2)

        sized = importer.list_all_chats_with_sizes()
        sized_match = next(c for c in sized if c["composerId"] == composer_id)
        self.assertEqual(sized_match["messageCount"], 2)

        args = Namespace(id=composer_id, project=self.project_path, workspace=None)
        with patch("sys.stdout"):
            cli.cmd_export(args)
        saved_meta = json.loads(
            (self.snapshots_dir / "project" / f"{composer_id}.meta.json").read_text()
        )
        self.assertEqual(saved_meta["messageCount"], 2)

        target_project = self.root / "copy-target"
        target_project.mkdir()
        target_ws = make_workspace(
            self.ws_storage, "wscopytarget0000000000000000001", str(target_project)
        )
        success, failure = importer.copy_between_workspaces(
            [composer_id],
            ws_dir,
            target_ws,
            source_path=self.project_path,
            target_path=str(target_project),
            force=True,
        )
        self.assertEqual(success, 1)
        self.assertEqual(failure, 0)
        conn = sqlite3.connect(str(self.global_db))
        copied_keys = [
            r[0]
            for r in conn.execute(
                "SELECT key FROM cursorDiskKV WHERE key LIKE 'composerConvHeaders:%'"
            ).fetchall()
        ]
        header_ids = [
            r[0] for r in conn.execute("SELECT composerId FROM composerHeaders").fetchall()
        ]
        conn.close()
        new_ids = {k.split(":")[1] for k in copied_keys} - {composer_id}
        self.assertEqual(len(new_ids), 1)
        new_id = next(iter(new_ids))
        self.assertIn(new_id, header_ids)
        copied_chunk = get_kv(self.global_db, f"composerConvHeaders:{new_id}:000000")
        self.assertEqual(len(copied_chunk), 2)

        sub_id = "task-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        insert_composer_header_row(
            self.global_db,
            sub_id,
            ws_id,
            {"composerId": sub_id, "name": "Hidden subagent", "createdAt": 1},
            created_at=1,
            recency=1,
            is_subagent=1,
        )
        put_kv(
            self.global_db,
            f"composerData:{sub_id}",
            {
                "composerId": sub_id,
                "name": "Hidden subagent",
                "createdAt": 1,
                "fullConversationHeadersOnly": [],
                "subagentInfo": {"parentComposerId": composer_id},
            },
        )
        put_kv(
            self.global_db,
            f"composerConvHeaders:{sub_id}:000000",
            header_chunk(["sb1"]),
        )
        audit = importer.doctor_audit()
        orphan_ids = {o["composerId"] for o in audit["orphaned"]}
        self.assertNotIn(sub_id, orphan_ids)
        self.assertNotIn(composer_id, orphan_ids)

        orphan_id = "cccccccc-cccc-cccc-cccc-cccccccccccc"
        put_kv(
            self.global_db,
            f"composerData:{orphan_id}",
            {
                "composerId": orphan_id,
                "name": "Orphan sharded",
                "createdAt": 3,
                "fullConversationHeadersOnly": [],
            },
        )
        put_kv(
            self.global_db,
            f"composerConvHeaders:{orphan_id}:000000",
            header_chunk(["o1", "o2", "o3"]),
        )
        audit = importer.doctor_audit()
        orphan = next(o for o in audit["orphaned"] if o["composerId"] == orphan_id)
        self.assertEqual(orphan["messageCount"], 3)

        migrate_id = "dddddddd-dddd-dddd-dddd-dddddddddddd"
        migrate_ws = make_workspace(
            self.ws_storage,
            "wsmigrate00000000000000000000001",
            self.project_path,
            selected_ids=[migrate_id],
        )
        put_kv(
            self.global_db,
            f"composerData:{migrate_id}",
            {
                "composerId": migrate_id,
                "name": "Needs migrate",
                "createdAt": 8,
                "fullConversationHeadersOnly": [],
            },
        )
        put_kv(
            self.global_db,
            f"composerConvHeaders:{migrate_id}:000000",
            header_chunk(["m1"]),
        )
        migrated, _already = importer.migrate_to_global_headers(force=True)
        self.assertGreaterEqual(migrated, 1)
        self.assertIsNotNone(fetch_composer_header_row(self.global_db, migrate_id))
        self.assertIsNone(get_kv(self.global_db, "composer.composerHeaders", table="ItemTable"))

        deleted, _keys = importer.purge_chats([composer_id], force=True)
        self.assertEqual(deleted, 1)
        self.assertIsNone(fetch_composer_header_row(self.global_db, composer_id))
        self.assertIsNone(get_kv(self.global_db, f"composerConvHeaders:{composer_id}:000000"))
        self.assertIsNone(get_kv(self.global_db, f"composerData:{composer_id}"))
        self.assertTrue(migrate_ws.exists())


class TestRequirement7LegacyRegression(CursorSchemaTestCase):
    def test_legacy_discover_export_import_migrate_purge(self):
        create_legacy_db(self.global_db)
        composer_id = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
        ws_id = "wslegacy000000000000000000000001"
        ws_dir = make_workspace(self.ws_storage, ws_id, self.project_path)
        header_entry = {
            "composerId": composer_id,
            "name": "Legacy chat",
            "createdAt": 15,
            "lastUpdatedAt": 16,
            "workspaceIdentifier": {"id": ws_id},
        }
        put_kv(
            self.global_db,
            "composer.composerHeaders",
            {"allComposers": [header_entry]},
            table="ItemTable",
        )
        put_kv(
            self.global_db,
            f"composerData:{composer_id}",
            {
                "composerId": composer_id,
                "name": "Legacy chat",
                "createdAt": 15,
                "lastUpdatedAt": 16,
                "fullConversationHeadersOnly": [
                    {"bubbleId": "lb1", "type": 1},
                    {"bubbleId": "lb2", "type": 2},
                ],
            },
        )
        put_kv(self.global_db, f"bubbleId:{composer_id}:lb1", {"bubbleId": "lb1"})
        put_kv(self.global_db, f"bubbleId:{composer_id}:lb2", {"bubbleId": "lb2"})
        paths.invalidate_headers_cache()

        headers = paths.get_global_composer_headers()
        self.assertEqual(headers[0]["composerId"], composer_id)
        ws_ids = paths.get_workspace_composer_ids(ws_dir / "state.vscdb")
        self.assertIn(composer_id, ws_ids)

        snapshot = export.export_conversation(self.project_path, composer_id)
        self.assertEqual(snapshot["version"], 3)
        self.assertNotIn("convHeaders", snapshot)
        saved = export.save_snapshot(snapshot, self.snapshots_dir)
        meta = json.loads((saved.parent / f"{composer_id}.meta.json").read_text())
        self.assertEqual(meta["messageCount"], 2)

        listed = export.list_conversations(self.project_path, workspace_dir=ws_dir)
        self.assertEqual(listed[0]["messageCount"], 2)

        target = self.root / "legacy-target"
        target.mkdir()
        snap_path = self._write_snapshot(
            {
                "version": 3,
                "composerId": composer_id,
                "sourceProjectPath": self.project_path,
                "composerData": snapshot["composerData"],
                "bubbleEntries": snapshot["bubbleEntries"],
                "contentBlobs": {},
                "checkpoints": {},
                "agentBlobs": {},
                "messageContexts": {},
            }
        )
        # Import into a fresh target DB/workspace
        if self.global_db.exists():
            self.global_db.unlink()
        create_legacy_db(self.global_db)
        paths.invalidate_headers_cache()
        ok = importer.import_snapshot(snap_path, str(target), skip_backup=True)
        self.assertTrue(ok)
        written = get_kv(self.global_db, f"composerData:{composer_id}")
        self.assertEqual(len(written["fullConversationHeadersOnly"]), 2)
        legacy_headers = get_kv(self.global_db, "composer.composerHeaders", table="ItemTable")
        self.assertTrue(
            any(c.get("composerId") == composer_id for c in legacy_headers["allComposers"])
        )

        # Diff/conflict on legacy headers
        self.assertEqual(
            importer._check_conflict(
                self.global_db, composer_id, {"lb1", "lb2"}, {"lb1", "lb2"}
            ),
            "identical",
        )

        migrate_id = "ffffffff-ffff-ffff-ffff-ffffffffffff"
        make_workspace(
            self.ws_storage,
            "wslegacymigrate00000000000000001",
            str(target),
            selected_ids=[migrate_id],
        )
        put_kv(
            self.global_db,
            f"composerData:{migrate_id}",
            {
                "composerId": migrate_id,
                "name": "Legacy migrate",
                "createdAt": 4,
                "fullConversationHeadersOnly": [{"bubbleId": "lm1"}],
            },
        )
        migrated, _ = importer.migrate_to_global_headers(force=True)
        self.assertGreaterEqual(migrated, 1)
        legacy_headers = get_kv(self.global_db, "composer.composerHeaders", table="ItemTable")
        migrated_ids = {c.get("composerId") for c in legacy_headers["allComposers"]}
        self.assertIn(migrate_id, migrated_ids)

        deleted, _ = importer.purge_chats([composer_id], force=True)
        self.assertEqual(deleted, 1)
        self.assertIsNone(get_kv(self.global_db, f"composerData:{composer_id}"))
        legacy_headers = get_kv(self.global_db, "composer.composerHeaders", table="ItemTable")
        remaining = {c.get("composerId") for c in legacy_headers["allComposers"]}
        self.assertNotIn(composer_id, remaining)


class TestHelpersAndNullTimestamp(CursorSchemaTestCase):
    def test_extract_headers_dedupes_and_counts(self):
        composer_data = {
            "fullConversationHeadersOnly": [
                {"bubbleId": "a"},
                {"bubbleId": "b"},
                {"type": 1},
            ]
        }
        conv_headers = {
            "000001": [{"bubbleId": "c"}],
            "000000": [{"bubbleId": "b"}, {"bubbleId": "d"}],
        }
        headers = db.extract_conversation_headers(composer_data, conv_headers)
        bubble_ids = [h.get("bubbleId") for h in headers]
        self.assertEqual(bubble_ids, ["a", "b", None, "d", "c"])
        self.assertEqual(db.get_conversation_message_count(composer_data, conv_headers), 5)

    def test_bytes_values_decode_in_header_readers(self):
        create_cursor_335_db(self.global_db)
        composer_id = "12121212-1212-1212-1212-121212121212"
        entry = {"composerId": composer_id, "name": "Bytes", "createdAt": 1}
        conn = sqlite3.connect(str(self.global_db))
        conn.execute(
            """
            INSERT INTO composerHeaders (
                composerId, workspaceId, createdAt, lastUpdatedAt, isArchived,
                isSubagent, recency, checkpointAt, subagentTypeName, value
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                composer_id,
                "ws",
                1,
                None,
                0,
                0,
                1,
                None,
                "",
                json.dumps(entry).encode("utf-8"),
            ),
        )
        conn.execute(
            "INSERT INTO cursorDiskKV (key, value) VALUES (?, ?)",
            (
                f"composerConvHeaders:{composer_id}:000000",
                json.dumps([{"bubbleId": "z1"}]).encode("utf-8"),
            ),
        )
        conn.commit()
        conn.close()

        with db.CursorDB(self.global_db) as cdb:
            headers = cdb.get_composer_headers()
            self.assertEqual(headers[0]["composerId"], composer_id)
            chunks = cdb.get_conv_header_chunks(composer_id)
            self.assertEqual(chunks["000000"][0]["bubbleId"], "z1")
            counts = cdb.get_all_conv_header_counts()
            self.assertEqual(counts[composer_id], 1)


if __name__ == "__main__":
    unittest.main()

"""Durable receipts and an OS lock shared by reloads of the same instance."""

from contextlib import contextmanager
from pathlib import Path, PurePosixPath
import json
import math
import os
import re
import sqlite3
import time
import uuid

from .domain import batch_name, Awaiting
from .activity import changes, notice_text, event
from .media import migrate_identity, notification_media
from .database import CONNECT_TIMEOUT, database_operation, is_busy


class Store:
    @database_operation
    def __init__(self, directory: Path, event_sink=None):
        self.event_sink = event_sink
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "batches.sqlite3"
        self.lock_path = directory / "worker.lock"
        with self.connect() as db:
            try:
                # WAL lets concurrent notice/UI readers proceed without blocking worker writes.
                db.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError as error:
                if is_busy(error):
                    raise
            db.executescript("""
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS batches (
                    id TEXT PRIMARY KEY, source_key TEXT UNIQUE NOT NULL,
                    body TEXT NOT NULL, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS activity (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, batch TEXT NOT NULL,
                    at REAL NOT NULL, body TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS activity_batch ON activity(batch, seq);
                CREATE TABLE IF NOT EXISTS notices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, batch TEXT NOT NULL,
                    scope TEXT NOT NULL, at REAL NOT NULL, body TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
                    submitted_at REAL NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS notices_due ON notices(submitted_at, next_at);
                CREATE TABLE IF NOT EXISTS incoming_transfers (
                    history_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 1,
                    received_at REAL NOT NULL, next_at REAL NOT NULL DEFAULT 0,
                    context TEXT NOT NULL DEFAULT '{}', attempts INTEGER NOT NULL DEFAULT 0,
                    missing INTEGER NOT NULL DEFAULT 0);
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(batches)")}
            if not {"state", "next_check"}.issubset(columns):
                # SQLite DDL otherwise starts outside Python's implicit DML
                # transaction. Migrate atomically and repair a partial old attempt.
                db.execute("BEGIN IMMEDIATE")
                if "state" not in columns:
                    db.execute("ALTER TABLE batches ADD COLUMN state TEXT NOT NULL DEFAULT 'waiting'")
                if "next_check" not in columns:
                    db.execute("ALTER TABLE batches ADD COLUMN next_check REAL NOT NULL DEFAULT 0")
                for identifier, body in db.execute("SELECT id, body FROM batches").fetchall():
                    job = json.loads(body)
                    db.execute("UPDATE batches SET state=?, next_check=? WHERE id=?",
                               (job["state"], job.get("next_check", 0), identifier))
            db.execute("CREATE INDEX IF NOT EXISTS batches_due ON batches(state, next_check, updated)")
        # V3 media identity lives in the same batches.sqlite3. It is a data
        # transform only: no file hash, receipt, cursor, cooldown, upload journal
        # or terminal state is rebuilt. An active worker keeps its snapshot.
        with self._file_lock(self.lock_path) as acquired:
            if acquired:
                self._migrate_media_identity()

    MEDIA_IDENTITY_MARKER = "schema_media_identity_v3"
    PRUNABLE_ACTIVITY_KINDS = (
        "instant_protocol",
        "instant_start",
        "instant_miss",
        "hash_progress",
        "normal_part",
    )
    VACUUM_MIN_FREELIST_BYTES = 8 * 1024 * 1024

    @staticmethod
    def _media_nodes(job):
        media = job.get("media")
        if isinstance(media, dict):
            yield media
        for key in ("media_files", "files", "inventory_files",
                    "owned_candidates", "excluded_attachments", "superseded_files"):
            rows = job.get(key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                # engine._sync_candidates persists media_files FLAT as
                # {**media, "file": relative}; older/other containers nest it.
                if key == "media_files" and any(k in row for k in (
                        "title", "type", "tmdbid", "media_source", "media_id")):
                    yield row
                if isinstance(row.get("media"), dict):
                    yield row["media"]

    @classmethod
    def _migrate_job(cls, job):
        for media in cls._media_nodes(job):
            migrate_identity(media)
        return job

    def _migrate_media_identity(self):
        """Idempotent, transactional, backed-up identity backfill.

        The persistent marker is written in the same transaction as the batch
        bodies. Any failure rolls every row back, leaving the marker absent so
        the next initialization retries; legacy records are never erased.
        """
        with self.connect() as db:
            marker = db.execute("SELECT value FROM meta WHERE key=?",
                                (self.MEDIA_IDENTITY_MARKER,)).fetchone()
            if marker:
                return
            rows = db.execute("SELECT id, body FROM batches").fetchall()
            planned, changed = [], False
            for identifier, body in rows:
                job = json.loads(body)
                migrated = self._migrate_job(json.loads(json.dumps(job)))
                if migrated != job:
                    planned.append((identifier, migrated))
                    changed = True
        if not changed:
            with self.connect() as db:
                db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                           (self.MEDIA_IDENTITY_MARKER, json.dumps({"at": time.time(), "changed": 0})))
            return
        # SQLite's backup API captures a consistent database before the first
        # data mutation (including any WAL content).
        backup_path = self.path.with_name(self.path.name + ".pre-v3-media-identity.bak")
        source = sqlite3.connect(self.path, timeout=CONNECT_TIMEOUT)
        try:
            target = sqlite3.connect(backup_path, timeout=CONNECT_TIMEOUT)
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for identifier, job in planned:
                db.execute("UPDATE batches SET body=? WHERE id=?",
                           (json.dumps(job, ensure_ascii=False), identifier))
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                       (self.MEDIA_IDENTITY_MARKER,
                        json.dumps({"at": time.time(), "changed": len(planned)})))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=CONNECT_TIMEOUT)
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    @database_operation
    def meta(self, key, default=None):
        with self.connect() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    @database_operation
    def set_meta(self, key, value):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, json.dumps(value)))

    @database_operation
    def extend_cloud_cooldown(self, until, reason):
        """A shorter/later callback must never erase an account's active cooldown."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM meta WHERE key='u115_cloud_cooldown'").fetchone()
            current = json.loads(row[0]) if row else {}
            if float(until) > float(current.get("until", 0)):
                current = {"until": float(until), "reason": str(reason), "at": time.time()}
                db.execute("INSERT OR REPLACE INTO meta VALUES ('u115_cloud_cooldown', ?)",
                           (json.dumps(current, ensure_ascii=False),))
            return current

    @database_operation
    def extend_transient_pause(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT value FROM meta WHERE key='u115_transient_pause'").fetchone()
            old = json.loads(row[0]) if row else {}
            now = time.time()
            if old.get('until', 0) > now:
                return old
            failures = old.get('failures', 0) + 1 if now - old.get('until', 0) < 600 else 1
            result = {'until': now + min(600, 60 * 2 ** min(failures - 1, 4)),
                      'failures': failures, 'at': now}
            db.execute("INSERT OR REPLACE INTO meta VALUES ('u115_transient_pause',?)", (json.dumps(result),))
            return result

    @database_operation
    def receive_transfer(self, history_id, context=None):
        """Durable, short intake; never changes a media worker's batch snapshot."""
        with self.connect() as db:
            db.execute("INSERT INTO incoming_transfers(history_id, received_at, context) VALUES (?, ?, ?) "
                       "ON CONFLICT(history_id) DO UPDATE SET revision=revision+1, next_at=0, missing=0, attempts=0",
                       (int(history_id), time.time(), json.dumps(context or {}, ensure_ascii=False)))

    @database_operation
    def pending_transfers(self, limit=100):
        with self.connect() as db:
            rows = db.execute("SELECT history_id, revision, context, next_at FROM incoming_transfers WHERE missing=0 "
                              "ORDER BY received_at, history_id LIMIT ?", (limit,)).fetchall()
        pending, now = [], time.time()
        for identifier, revision, context, next_at in rows:
            # A later record may belong to the same torrent under newer settings.
            # Until the earlier record is resolved, it owns the first route choice.
            if next_at > now:
                break
            pending.append((identifier, revision, json.loads(context)))
        return pending

    @database_operation
    def transfer_result(self, history_id, revision, success):
        with self.connect() as db:
            if success:
                db.execute("DELETE FROM incoming_transfers WHERE history_id=? AND revision=?",
                           (history_id, revision))
            else:
                db.execute("UPDATE incoming_transfers SET next_at=?, attempts=attempts+1 WHERE history_id=? AND revision=?",
                           (time.time() + 60, history_id, revision))

    @database_operation
    def incoming_count(self):
        with self.connect() as db:
            return db.execute("SELECT COUNT(*) FROM incoming_transfers WHERE missing=0").fetchone()[0]

    @database_operation
    def stalled_transfers(self):
        with self.connect() as db:
            rows = db.execute("SELECT history_id, revision, context, attempts FROM incoming_transfers "
                              "WHERE missing=0 ORDER BY received_at, history_id LIMIT 100").fetchall()
        stalled = []
        for identifier, revision, context, attempts in rows:
            if attempts < 2:
                break
            stalled.append((identifier, revision, json.loads(context)))
        return stalled

    @database_operation
    def missing_transfer(self, identifier, revision):
        """Keep the original context after a full host-history read confirms deletion."""
        with self.connect() as db:
            db.execute("UPDATE incoming_transfers SET missing=1 WHERE history_id=? AND revision=?",
                       (identifier, revision))

    @database_operation
    def missing_transfer_count(self):
        with self.connect() as db:
            return db.execute("SELECT COUNT(*) FROM incoming_transfers WHERE missing=1").fetchone()[0]

    @database_operation
    def observe(self, *, instance: str, download_hash: str, downloader: str,
                title: str, history_id: int, routing: dict, route_name: str = "默认路线", cleanup_local=False,
                inventory_files=None, media=None, handoff_layout="legacy"):
        # A retry/replayed event resolves to the same batch, including after handoff.
        # Routing changes must not make a replayed event look like a new download.
        source_key = json.dumps([downloader, download_hash or f"manual:{history_id}"])
        now = time.time()
        identifier = batch_name(instance, uuid.uuid4().hex)
        job = {"id": identifier, "download_hash": download_hash, "downloader": downloader,
               "title": title, "history_id": history_id, "routing": routing,
               "route_name": route_name, "media": media or {},
               "cleanup_local": bool(cleanup_local),
               "state": "waiting", "message": "等待视频与字幕整理完成", "files": [],
               "created": now, "updated": now, "attempts": 0, "next_check": 0}
        job["origin"] = "inventory" if inventory_files is not None else "transfer"
        if handoff_layout in ('date', 'work'):
            job['handoff_layout'] = handoff_layout
        if inventory_files is not None:
            job["inventory_files"] = inventory_files
            job["message"] = "已接管现存整理文件，等待核对并上传"
        with self.connect() as db:
            inserted = db.execute("INSERT OR IGNORE INTO batches(id, source_key, body, updated) VALUES (?, ?, ?, ?)",
                       (identifier, source_key, json.dumps(job, ensure_ascii=False), now))
            existing = json.loads(db.execute("SELECT body FROM batches WHERE source_key=?", (source_key,)).fetchone()[0])
            old = json.loads(json.dumps(existing))
            last_sealed_history = max(existing.get("history_ids") or [existing["history_id"]])
            if existing["state"] == "handed_off" and history_id > last_sealed_history:
                late_ids = existing.setdefault("late_history_ids", [])
                if history_id not in late_ids:
                    late_ids.append(history_id)
                    existing.update(message="移交后收到新的整理记录，请人工核对；不会单独补送字幕或重复移交", updated=now)
                    db.execute("UPDATE batches SET body=?, updated=? WHERE id=?",
                               (json.dumps(existing, ensure_ascii=False), now, existing["id"]))
            items = self._record(db, existing, changes(None if inserted.rowcount else old, existing))
        self._emit(existing, items)
        return existing

    @database_operation
    def restore_origin(self, job):
        """Migrate pre-1.4.1 imports from durable events, without changing sealed jobs."""
        if job.get("origin"):
            return
        with self.connect() as db:
            imported = any(json.loads(row[0]).get("kind") == "imported" for row in
                           db.execute("SELECT body FROM activity WHERE batch=?", (job["id"],)))
        job["origin"] = "inventory" if imported and not job.get("files") and not job.get("move_requested") else "transfer"
        self.save(job)

    @database_operation
    def save(self, job):
        if job['state'] in ('handed_off', 'cancelled'):
            job.pop('retry_requested', None)
            job.pop('disposal_plan', None)
        job["updated"] = time.time()
        with self.connect() as db:
            row = db.execute("SELECT body FROM batches WHERE id=?", (job["id"],)).fetchone()
            if row is None:
                raise KeyError("Unknown batch")
            old = json.loads(row[0])
            db.execute("UPDATE batches SET body=?, updated=?, state=?, next_check=? WHERE id=?",
                       (json.dumps(job, ensure_ascii=False), job["updated"], job["state"],
                        job.get("next_check", 0), job["id"]))
            if job["state"] in ("handed_off", "cancelled"):
                self._delete_terminal_content_proof(db, job)
            items = self._record(db, job, changes(old, job))
        self._emit(job, items)

    @staticmethod
    def _delete_terminal_content_proof(db, job):
        """Reclaim cached torrent piece proof once no active batch references the hash."""
        dl_hash = str(job.get("download_hash") or "").strip().lower()
        if len(dl_hash) != 40 or any(c not in "0123456789abcdef" for c in dl_hash):
            return
        proof_key = "content-proof:" + dl_hash
        # Fast PK lookup avoids scanning `batches` on subsequent terminal housekeeping/cleanup saves.
        if db.execute("SELECT 1 FROM meta WHERE key=?", (proof_key,)).fetchone() is None:
            return
        active = db.execute(
            "SELECT 1 FROM batches WHERE state NOT IN ('handed_off','cancelled') "
            "AND trim(lower(COALESCE(json_extract(body,'$.download_hash'),'')))=? LIMIT 1",
            (dl_hash,),
        ).fetchone()
        if not active:
            db.execute("DELETE FROM meta WHERE key=?", (proof_key,))

    @database_operation
    def prune_storage(
        self,
        *,
        activity_retention_days: int = 30,
        keep_per_batch: int = 20,
        vacuum: bool = True,
        force_vacuum: bool = False,
        stop=None,
        now: float | None = None,
    ):
        """Idempotently prune orphan content proofs and aged terminal chatter without touching batch/dedup/baseline state."""
        ts = time.time() if now is None else float(now)
        cutoff = ts - max(0, int(activity_retention_days)) * 86400
        keep = max(1, int(keep_per_batch))
        deleted_proofs = 0
        deleted_activity = 0
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            active_hashes = {
                str(row[0]).strip().lower()
                for row in db.execute(
                    "SELECT DISTINCT trim(lower(COALESCE(json_extract(body,'$.download_hash'),''))) "
                    "FROM batches WHERE state NOT IN ('handed_off','cancelled')"
                )
                if row[0]
            }
            proof_keys = [
                row[0]
                for row in db.execute("SELECT key FROM meta WHERE key LIKE 'content-proof:%'")
            ]
            orphan_keys = [
                key for key in proof_keys
                if key.split(":", 1)[1].strip().lower() not in active_hashes
            ]
            if orphan_keys:
                db.executemany("DELETE FROM meta WHERE key=?", [(k,) for k in orphan_keys])
                deleted_proofs = len(orphan_keys)

            eligible_batches = [
                row[0]
                for row in db.execute(
                    "SELECT id FROM batches WHERE state IN ('handed_off','cancelled') "
                    "AND updated <= ? AND COALESCE(json_extract(body,'$.origin'),'') != ''",
                    (cutoff,),
                )
            ]
            placeholders = ",".join("?" for _ in self.PRUNABLE_ACTIVITY_KINDS)
            for batch_id in eligible_batches:
                boundary = db.execute(
                    "SELECT seq FROM activity WHERE batch=? ORDER BY seq DESC LIMIT 1 OFFSET ?",
                    (batch_id, keep - 1),
                ).fetchone()
                if not boundary:
                    continue
                cur = db.execute(
                    f"DELETE FROM activity WHERE batch=? AND seq < ? "
                    f"AND COALESCE(json_extract(body,'$.kind'),'') IN ({placeholders})",
                    (batch_id, boundary[0], *self.PRUNABLE_ACTIVITY_KINDS),
                )
                deleted_activity += max(0, cur.rowcount)

        vacuumed = False
        vacuum_needed = False
        checkpoint_busy = False
        reclaimable_bytes = 0
        stopped = bool(stop is not None and stop.is_set())
        if vacuum and not stopped:
            conn = sqlite3.connect(self.path, timeout=max(CONNECT_TIMEOUT, 2.0), isolation_level=None)
            try:
                page_size = conn.execute("PRAGMA page_size").fetchone()[0]
                freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
                reclaimable_bytes = int(page_size) * int(freelist)
                vacuum_needed = bool(force_vacuum or reclaimable_bytes >= self.VACUUM_MIN_FREELIST_BYTES)
                if vacuum_needed:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    conn.execute("VACUUM")
                    vacuumed = True
                    try:
                        chk = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                        checkpoint_busy = bool(chk and chk[0])
                    except sqlite3.OperationalError as chk_err:
                        if is_busy(chk_err):
                            checkpoint_busy = True
                        else:
                            raise
                else:
                    try:
                        chk = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                        checkpoint_busy = bool(chk and chk[0])
                    except sqlite3.OperationalError as chk_err:
                        if is_busy(chk_err):
                            checkpoint_busy = True
                        else:
                            raise
            except sqlite3.OperationalError as error:
                if not is_busy(error):
                    raise
            finally:
                conn.close()

        summary = {
            "at": ts,
            "deleted_proofs": deleted_proofs,
            "deleted_activity": deleted_activity,
            "reclaimable_bytes": reclaimable_bytes,
            "vacuum_needed": vacuum_needed,
            "vacuumed": vacuumed,
            "checkpoint_busy": checkpoint_busy,
        }
        # Only advance full 24h cooldown when VACUUM wasn't needed or succeeded; retry busy/stopped VACUUM in 1h.
        next_stamp = ts - 82800 if (vacuum_needed and not vacuumed) or stopped else ts
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("storage_prune_at", json.dumps(next_stamp)))
            db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("storage_prune_last", json.dumps(summary, ensure_ascii=False)))
        return summary

    def _record(self, db, job, items):
        now = time.time()
        for item in items:
            item["at"] = now
            db.execute("INSERT INTO activity(batch,at,body) VALUES (?,?,?)",
                       (job["id"], now, json.dumps(item, ensure_ascii=False)))
            if not item.get("notice"):
                continue
            scope = item["scope"]
            # One fallback notice per file, one successful handoff per batch.
            # A persistent issue reminds daily, never once per scheduler tick.
            recent = db.execute("SELECT at FROM notices WHERE batch=? AND scope=? ORDER BY id DESC LIMIT 1",
                                (job["id"], scope)).fetchone()
            if recent and (scope != "issue" or now - recent[0] < 86400):
                continue
            text = (
                "\n".join(
                    notification_media(job, item)[0]
                    + [f"路线：{job.get('route_name', '默认路线')}", item["message"]]
                    + ([f"文件：{item['file']}"] if item.get("file") else [])
                    + ["批次：" + job["id"]]
                )
                if item.get("kind") == "truncated_rejected"
                else notice_text(job, item)
            )
            payload = {"title": "115秒传助手 · " + item["notice"], "text": text}
            image = notification_media(job, item)[1]
            if image:
                payload["image"] = image
            db.execute("INSERT INTO notices(batch,scope,at,body) VALUES (?,?,?,?)",
                       (job["id"], scope, now, json.dumps(payload, ensure_ascii=False)))
        return items

    @database_operation
    def record(self, job, item):
        with self.connect() as db:
            items = self._record(db, job, [item])
        self._emit(job, items)

    def _emit(self, job, items):
        if self.event_sink:
            for item in items:
                try:
                    self.event_sink(job, item)
                except Exception:
                    # Telemetry must not turn a committed upload into a failed upload.
                    pass

    @database_operation
    def events(self, batch, page=0, limit=30):
        with self.connect() as db:
            return [json.loads(r[0]) for r in db.execute(
                "SELECT body FROM activity WHERE batch=? ORDER BY seq DESC LIMIT ? OFFSET ?",
                (batch, limit, page * limit))]

    @database_operation
    def pending_notices(self, limit=20):
        with self.connect() as db:
            return [{"id": r[0], "batch": r[1], "attempts": r[2], "scope": r[3], **json.loads(r[4])} for r in db.execute(
                "SELECT n.id,n.batch,n.attempts,n.scope,n.body FROM notices n JOIN batches b ON b.id=n.batch "
                "WHERE n.submitted_at=0 AND n.next_at<=? AND (b.state!='cancelled' OR n.scope LIKE 'truncated_rejected%') ORDER BY n.id LIMIT ?",
                (time.time(), limit))]

    @database_operation
    def notice_result(self, item, success, *, at=None, fingerprint=None):
        now = time.time() if at is None else at
        with self.connect() as db:
            row = db.execute("SELECT batch,body,attempts,submitted_at FROM notices WHERE id=?", (item["id"],)).fetchone()
            if not row or row[0] != item['batch']:
                raise ValueError("通知回执与原队列记录不一致，已停止发送")
            if fingerprint is not None:
                from .delivery import notice_fingerprint
                if notice_fingerprint(json.loads(row[1])) != fingerprint:
                    raise ValueError("通知回执内容与原队列记录不一致，已停止发送")
            if row[3] or (not success and row[2] != item["attempts"]):
                return  # Commit may have succeeded before its acknowledgement was lost.
            if success:
                db.execute("UPDATE notices SET submitted_at=? WHERE id=?", (now, item["id"]))
            else:
                delay = min(1800, 60 * 2 ** min(item["attempts"], 5))
                db.execute("UPDATE notices SET attempts=attempts+1,next_at=? WHERE id=?", (now + delay, item["id"]))
            message = "通知已提交 MP 通知队列" if success else "通知提交失败，将自动重试"
            db.execute("INSERT INTO activity(batch,at,body) VALUES (?,?,?)", (item["batch"], now, json.dumps(
                {"kind": "notification", "message": message, "level": "info" if success else "warning", "at": now}, ensure_ascii=False)))

    @database_operation
    def page_jobs(self, page=0, limit=12):
        with self.connect() as db:
            return [json.loads(r[0]) for r in db.execute(
                "SELECT body FROM batches ORDER BY CASE WHEN state IN ('review','retrying') "
                "OR COALESCE(json_extract(body,'$.attempts'),0)>0 "
                "OR COALESCE(json_array_length(body,'$.late_history_ids'),0)>0 "
                "OR COALESCE(json_extract(body,'$.cleanup_error'),'')!='' "
                "OR EXISTS(SELECT 1 FROM json_each(body,'$.files') f WHERE json_extract(f.value,'$.instant_error_since') IS NOT NULL) "
                "OR (state='waiting' AND ?-json_extract(body,'$.created')>=86400) THEN 0 "
                "WHEN state!='handed_off' THEN 1 ELSE 2 END, updated DESC, id LIMIT ? OFFSET ?",
                (time.time(), limit, page * limit))]

    @database_operation
    def counts(self):
        with self.connect() as db:
            return dict(db.execute("SELECT state,COUNT(*) FROM batches GROUP BY state"))

    @database_operation
    def board(self, *, route="", status="all", page=0, limit=12):
        """One read snapshot for route counts, exclusive status buckets and rows.

        Route identity is the pinned local root, never a possibly duplicated label.
        Filters run before pagination so an older issue cannot disappear off-page.
        """
        attention_sql = """state IN ('review','retrying')
            OR COALESCE(json_extract(body,'$.disposal_error'),'')!=''
            OR COALESCE(json_extract(body,'$.retry_requested'),0)>0
            OR COALESCE(json_extract(body,'$.attempts'),0)>0
            OR COALESCE(json_array_length(body,'$.late_history_ids'),0)>0
            OR COALESCE(json_extract(body,'$.cleanup_error'),'')!=''
            OR COALESCE(json_extract(body,'$.inbox_cleanup.error'),'')!=''
            OR EXISTS(SELECT 1 FROM json_each(body,'$.files') f
                WHERE COALESCE(json_extract(f.value,'$.instant_error_since'),0)!=0)
            OR (state='waiting' AND ?-json_extract(body,'$.created')>=86400)
            OR (state NOT IN ('handed_off','cancelled')
                AND COALESCE(json_extract(body,'$.blocked_by.since'),0)>0
                AND ?-json_extract(body,'$.blocked_by.since')>=1800)"""
        cte = f"""WITH board AS (SELECT *,
            COALESCE(json_extract(body,'$.routing.local_root'),'') AS route,
            CASE WHEN state='cancelled' THEN 'closed' WHEN {attention_sql} THEN 'attention'
                 WHEN state='handed_off' THEN 'done' ELSE 'active' END AS bucket
            FROM batches) """
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN")
            routes = db.execute("SELECT json_extract(body,'$.routing.local_root'), "
                                "MAX(json_extract(body,'$.route_name')), COUNT(*) "
                                "FROM batches GROUP BY json_extract(body,'$.routing.local_root')").fetchall()
            counts = dict(db.execute(cte + "SELECT bucket,COUNT(*) FROM board WHERE (?='' OR route=?) GROUP BY bucket",
                                     (now, now, route, route)))
            total = sum(counts.values()) if status == "all" else counts.get(status, 0)
            page = min(max(0, page), max(0, (total - 1) // limit))
            rows = db.execute(cte + "SELECT body FROM board WHERE (?='' OR route=?) "
                              "AND (?='all' OR bucket=?) ORDER BY CASE bucket WHEN 'attention' THEN 0 "
                              "WHEN 'active' THEN 1 ELSE 2 END, updated DESC,id LIMIT ? OFFSET ?",
                              (now, now, route, route, status, status, limit, page * limit)).fetchall()
        return {"routes": [{"root": r[0] or "", "name": r[1] or "默认路线", "count": r[2]} for r in routes],
                "counts": {"all": sum(counts.values()), **counts}, "total": total, "page": page,
                "jobs": [json.loads(row[0]) for row in rows]}

    @database_operation
    def source_keys(self):
        with self.connect() as db:
            return {tuple(json.loads(r[0])) for r in db.execute("SELECT source_key FROM batches")}

    @database_operation
    def cleanup_jobs(self):
        with self.connect() as db:
            return [json.loads(r[0]) for r in db.execute(
                "SELECT body FROM batches WHERE ("
                "state='handed_off' "
                "OR (state='cancelled' AND json_extract(body,'$.completion_basis')='superseded_by_library') "
                "OR (state NOT IN ('handed_off','cancelled','deleting') AND EXISTS("
                "SELECT 1 FROM json_each(body,'$.superseded_files') s "
                "WHERE COALESCE(json_extract(s.value,'$.local_removed'),0)=0 "
                "AND COALESCE(json_extract(s.value,'$.quarantine_pending'),0)=0))"
                ") "
                "AND json_extract(body,'$.cleanup_local')=1 "
                "AND COALESCE(json_extract(body,'$.cleanup_done'),0)=0 "
                "AND COALESCE(json_extract(body,'$.cleanup_next'),0)<=? LIMIT 3", (time.time(),))]

    @database_operation
    def recent_handed_off(self, since_ts):
        with self.connect() as db:
            return [json.loads(r[0]) for r in db.execute(
                "SELECT body FROM batches WHERE state='handed_off' "
                "AND COALESCE(json_extract(body,'$.handed_off_at'), updated) >= ? "
                "ORDER BY updated DESC LIMIT 50", (float(since_ts),))]

    @staticmethod
    def _canonical_cloud_path(path: str, cd2_prefix: str = "") -> str:
        """Strip a route's cd2_prefix so /115/transfer/LYZ and /transfer/LYZ compare equal across migrations."""
        norm = str(PurePosixPath(str(path or "").strip() or "/"))
        if not path or not str(path).strip():
            return ""
        pref = str(cd2_prefix or "").strip().rstrip("/")
        if pref and pref != "/":
            pref_norm = str(PurePosixPath(pref))
            if norm == pref_norm:
                return "/"
            if norm.startswith(pref_norm + "/"):
                return norm[len(pref_norm):]
        return norm

    @database_operation
    def find_handed_off_duplicate(
        self,
        job,
        *,
        routing_inbox: str,
        relative: str,
        size: int,
        sha1: str = "",
        work_destination: str = "",
        unit_relative: str = "",
        cd2_prefix: str = "",
        since_ts: float | None = None,
    ):
        """Return the newest handed_off match (by handed_off_at DESC) for the exact Symedia inbox path + byte size."""
        if not size or isinstance(size, bool) or int(size) <= 0:
            return None
        size_int = int(size)
        size_token = str(size_int)
        sha1_norm = str(sha1 or "").strip().casefold()
        job_id = str((job or {}).get("id") or "")
        canon_work_dest = self._canonical_cloud_path(work_destination, cd2_prefix) if work_destination else ""
        canon_inbox = self._canonical_cloud_path(routing_inbox, cd2_prefix) if routing_inbox else ""
        work_name = PurePosixPath(canon_work_dest).name if canon_work_dest else ""
        clauses = []
        params = [job_id, size_token]
        if since_ts is not None:
            since_clause = "AND COALESCE(json_extract(body,'$.handed_off_at'), updated) >= ? "
            params.append(float(since_ts))
        else:
            since_clause = ""
        if canon_work_dest and unit_relative and work_name:
            # Match either exact destination or suffix "/<work_name>" to bridge /115 <-> / cd2_prefix migrations;
            # strict canonical path equality is enforced in Python below.
            clauses.append(
                "(json_type(body,'$.work_handoffs')='array' AND EXISTS ("
                "SELECT 1 FROM json_each(body,'$.work_handoffs') u "
                "WHERE u.type='object' AND json_type(u.value,'$.files')='array' "
                "AND (json_extract(u.value,'$.destination')=? OR json_extract(u.value,'$.destination')=? "
                "     OR json_extract(u.value,'$.destination') LIKE ? ESCAPE '\\') "
                "AND EXISTS (SELECT 1 FROM json_each(u.value,'$.files') uf "
                "  WHERE uf.type='object' AND json_extract(uf.value,'$.relative')=? "
                "  AND CAST(json_extract(uf.value,'$.size') AS INTEGER)=?)))"
            )
            esc_suffix = canon_work_dest.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params.extend([work_destination, canon_work_dest, "%" + esc_suffix, unit_relative, size_int])
        if canon_inbox and relative:
            clauses.append(
                "(json_type(body,'$.files')='array' AND EXISTS ("
                "SELECT 1 FROM json_each(body,'$.files') f "
                "WHERE f.type='object' AND json_extract(f.value,'$.relative')=? "
                "AND CAST(json_extract(f.value,'$.size') AS INTEGER)=?))"
            )
            params.extend([relative, size_int])
        if not clauses:
            return None
        sql = (
            "SELECT body FROM batches WHERE state='handed_off' AND id!=? "
            "AND instr(body, ?) > 0 "
            + since_clause
            + "AND (" + " OR ".join(clauses) + ") "
            "ORDER BY COALESCE(json_extract(body,'$.handed_off_at'), updated) DESC, id DESC LIMIT 10"
        )
        with self.connect() as db:
            rows = db.execute(sql, tuple(params)).fetchall()
        for raw, in rows:
            other = json.loads(raw)
            other_routing = other.get("routing") or {}
            other_prefix = str(other_routing.get("cd2_prefix") or "")
            other_ts = float(other.get("handed_off_at") or other.get("updated") or 0)
            if canon_work_dest and unit_relative:
                for idx, unit in enumerate(other.get("work_handoffs") or ()):
                    if not isinstance(unit, dict):
                        continue
                    if self._canonical_cloud_path(str(unit.get("destination") or ""), other_prefix) != canon_work_dest:
                        continue
                    for ufile in (unit.get("files") or ()):
                        if not isinstance(ufile, dict):
                            continue
                        if ufile.get("relative") != unit_relative or int(ufile.get("size") or 0) != size_int:
                            continue
                        other_sha = str(ufile.get("sha1") or "").strip().casefold()
                        if sha1_norm and other_sha and sha1_norm != other_sha:
                            continue
                        return {
                            "batch": other["id"],
                            "handed_off_at": other_ts,
                            "relative": unit_relative,
                            "destination": canon_work_dest,
                            "sha1": other_sha,
                            "layout": "work",
                            "cleanup_done": bool((unit.get("cleanup") or {}).get("done")),
                            "released": self.work_release_valid(other, unit, idx),
                        }
            if canon_inbox and relative:
                other_inbox = self._canonical_cloud_path(str(other_routing.get("inbox") or ""), other_prefix)
                if other_inbox != canon_inbox:
                    continue
                for entry in (other.get("files") or ()):
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("relative") != relative or int(entry.get("size") or 0) != size_int:
                        continue
                    other_sha = str(entry.get("sha1") or "").strip().casefold()
                    if sha1_norm and other_sha and sha1_norm != other_sha:
                        continue
                    return {
                        "batch": other["id"],
                        "handed_off_at": other_ts,
                        "relative": relative,
                        "destination": self._canonical_cloud_path(str(other.get("destination") or ""), other_prefix),
                        "sha1": other_sha,
                        "layout": "legacy",
                        "cleanup_done": bool((other.get("inbox_cleanup") or {}).get("done")),
                        "released": False,
                    }
        return None

    @database_operation
    def notice_counts(self, batch):
        with self.connect() as db:
            return db.execute("SELECT COUNT(*),COALESCE(SUM(submitted_at>0),0) FROM notices WHERE batch=?", (batch,)).fetchone()

    @database_operation
    def get(self, identifier):
        with self.connect() as db:
            row = db.execute("SELECT body FROM batches WHERE id=?", (identifier,)).fetchone()
            return json.loads(row[0]) if row else None

    @database_operation
    def jobs(self, limit=None):
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT body FROM batches ORDER BY updated DESC, id LIMIT ?", (limit or -1,))]

    def queue_duplicate_reviews(self):
        """One-time upgrade recovery; never reset per-file deadlines or receipts."""
        if self.meta("duplicate_isolation_v1", False):
            return
        for job in self.jobs():
            if (job["state"] != "review" or job.get("move_requested") or
                    job.get("routing", {}).get("storage") != "u115" or
                    not job.get("message", "").startswith(("暂存批次出现清单外文件", "云端清单尚未一致"))):
                continue
            job.update(next_check=0, retry_requested=time.time())
            self.save(job)
            self.record(job, event("duplicate_upgrade", "升级已安排自动核对重复副本；原 HASH、回执和重试期限保留"))
        self.set_meta("duplicate_isolation_v1", True)

    @database_operation
    def due(self, limit=3):
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT body FROM batches WHERE state NOT IN ('handed_off','cancelled') AND next_check <= ? "
                "ORDER BY updated, id LIMIT ?", (time.time(), limit))]

    @database_operation
    def remember_inbox_date(self, path, directory_id):
        directory_id = str(directory_id or '')
        if not re.fullmatch(r'[1-9][0-9]{0,39}', directory_id):
            raise Awaiting('日期目录缺少稳定 ID，稍后重新核对')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT value FROM meta WHERE key='inbox_date_owners'").fetchone()
            owners = json.loads(row[0]) if row else {}
            row = db.execute("SELECT value FROM meta WHERE key='inbox_date_generations'").fetchone()
            generations = json.loads(row[0]) if row else {}
            known = generations.setdefault(path, [])
            # A date path can be recreated after its previous directory disappears.
            # Keep every proven-created identity, including the immutable legacy
            # owner. Registration is not evidence that the old directory was deleted.
            for ident in (owners.get(path), directory_id):
                if ident and ident not in known:
                    known.append(ident)
            owners.setdefault(path, directory_id)
            db.execute("INSERT OR REPLACE INTO meta VALUES ('inbox_date_owners',?)", (json.dumps(owners),))
            db.execute("INSERT OR REPLACE INTO meta VALUES ('inbox_date_generations',?)", (json.dumps(generations),))

    @database_operation
    def owned_inbox_date(self, path, directory_id=None):
        with self.connect() as db:
            rows = dict(db.execute("SELECT key,value FROM meta WHERE key IN ('inbox_date_owners','inbox_date_generations')"))
        owners = json.loads(rows.get('inbox_date_owners', '{}'))
        generations = json.loads(rows.get('inbox_date_generations', '{}'))
        legacy = owners.get(path)
        ident = str(directory_id) if directory_id else legacy
        return ident if ident and (ident == legacy or ident in generations.get(path, [])) else None

    @database_operation
    def pending_destination(self, parent):
        with self.connect() as db:
            return bool(db.execute("SELECT 1 FROM batches WHERE state NOT IN ('handed_off','cancelled') "
                "AND substr(json_extract(body,'$.destination'),1,?)=? LIMIT 1",
                (len(parent) + 1, parent + '/')).fetchone())

    @staticmethod
    def work_holding_path(job, unit, kind):
        """Canonical retired path derived only from the pinned route and unit."""
        routing = job.get('routing') or {}
        prefix = str(routing.get('cd2_prefix') or '').rstrip('/')
        staging = str(routing.get('staging') or '')
        name = PurePosixPath(str(unit.get('destination') or '')).name
        return str(PurePosixPath(prefix + staging) / '_空目录清理' /
                   str(job.get('id') or '') / str(kind) / name)

    @staticmethod
    def work_release_valid(job, unit, index):
        """A unit name is reusable only with a journal-consistent, proven release."""
        cleanup = unit.get('cleanup') or {}
        if cleanup.get('done'):
            return True
        ident = str(unit.get('id') or '')
        if not ident or str(cleanup.get('released_directory_id') or '') != ident:
            return False
        try:
            released_at = float(cleanup.get('inbox_released_at') or 0)
        except (TypeError, ValueError):
            return False
        if (not re.fullmatch(r'[1-9][0-9]{0,39}', ident) or not math.isfinite(released_at)
                or released_at <= 0 or cleanup.get('phase') not in ('holding', 'recycling')):
            return False
        if cleanup.get('source') != unit.get('destination'):
            return False
        if str(cleanup.get('id') or '') != ident:
            return False
        return cleanup.get('holding') == Store.work_holding_path(job, unit, 'work' + str(index))

    @staticmethod
    def _work_block_reason(unit, cleanup_enabled):
        phase = unit.get('phase')
        cleanup = unit.get('cleanup') or {}
        if phase == 'requested':
            return 'requested_move_pending'
        if phase == 'prepared':
            return 'prepared_earlier'
        if phase == 'arrived':
            if cleanup_enabled is False:
                return 'cleanup_disabled'
            if cleanup.get('phase') in ('holding', 'recycling'):
                return 'retired_pending_recycle'
            return 'arrived_cleanup_pending'
        return 'unit_' + str(phase or 'unknown')

    @database_operation
    def work_blocker_details(self, job, destination, cleanup_enabled=None):
        """Explain the first same-destination veto; work_blocker keeps its id API."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT body FROM batches WHERE id!=? AND state!='cancelled' "
                "AND EXISTS (SELECT 1 FROM json_each(body,'$.work_handoffs') u "
                "  WHERE json_extract(u.value,'$.destination')=? "
                "  AND COALESCE(json_extract(u.value,'$.cleanup.done'),0) IN (0,''))",
                (job['id'], destination),
            ).fetchall()
        rank = (job.get('work_plan_at', 0), job['id'])
        for raw, in rows:
            other = json.loads(raw)
            for index, unit in enumerate(other.get('work_handoffs', [])):
                if unit.get('destination') != destination or self.work_release_valid(other, unit, index):
                    continue
                if unit.get('phase') != 'prepared' or (other.get('work_plan_at', 0), other['id']) < rank:
                    return {'batch': other['id'], 'destination': destination,
                            'reason': self._work_block_reason(unit, cleanup_enabled)}
        return None

    def work_blocker(self, job, destination):
        """Compatibility API: batch id, or None. Use work_blocker_details for reason."""
        detail = self.work_blocker_details(job, destination)
        return detail['batch'] if detail else None

    @database_operation
    def work_cleanup_jobs(self):
        """Cleanup follows the arrived unit, not a whole-batch handed_off verdict."""
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT body FROM batches WHERE state NOT IN ('cancelled','deleting') "
                "AND COALESCE(json_array_length(body,'$.work_handoffs'),0)>0 "
                "AND COALESCE(json_extract(body,'$.inbox_cleanup.next_at'),0)<=? "
                "AND (EXISTS (SELECT 1 FROM json_each(body,'$.work_handoffs') u "
                "    WHERE json_extract(u.value,'$.phase')='arrived' "
                "    AND COALESCE(json_extract(u.value,'$.cleanup.done'),0)=0) "
                "  OR (state='handed_off' "
                "    AND COALESCE(json_extract(body,'$.inbox_cleanup.done'),0)=0 "
                "    AND COALESCE(json_extract(body,'$.inbox_cleanup.shells_cleaned'),0)=0 "
                "    AND NOT EXISTS (SELECT 1 FROM json_each(body,'$.work_handoffs') u "
                "      WHERE COALESCE(json_extract(u.value,'$.cleanup.done'),0)=0))) "
                "ORDER BY COALESCE(json_extract(body,'$.inbox_cleanup.next_at'),0),updated,id LIMIT 3",
                (time.time(),))]

    @database_operation
    def maintenance_move_jobs(self, limit=3, exclude=()):
        """Fresh move-only queue: no hashing, collection, upload, or cleanup side effects."""
        excluded = tuple(str(item) for item in exclude)
        query = ("SELECT body FROM batches WHERE state IN ('moving','waiting','retrying','review') "
                 "AND COALESCE(json_extract(body,'$.move_requested'),0)=1 "
                 "AND COALESCE(json_array_length(body,'$.work_handoffs'),0)>0 "
                 "AND next_check<=? "
                 "AND (state!='review' OR next_check<=?) ")
        params = [time.time(), time.time()]
        if excluded:
            query += "AND id NOT IN (%s) " % ','.join('?' for _ in excluded)
            params.extend(excluded)
        query += ("ORDER BY CASE "
                  "WHEN EXISTS (SELECT 1 FROM json_each(body,'$.work_handoffs') u "
                  "  WHERE json_extract(u.value,'$.phase')='requested') THEN 0 "
                  "WHEN EXISTS (SELECT 1 FROM json_each(body,'$.work_handoffs') u "
                  "  WHERE json_extract(u.value,'$.phase')='prepared') THEN 2 ELSE 1 END, "
                  "next_check,updated,id LIMIT ?")
        params.append(max(0, int(limit)))
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute(query, params)]


    @database_operation
    def pending_inbox_path(self, path):
        from .domain import nested
        with self.connect() as db:
            jobs = [json.loads(r[0]) for r in db.execute("SELECT body FROM batches WHERE state NOT IN ('handed_off','cancelled')")]
        return any(nested(path, target) for job in jobs
                   for target in ([job['destination']] if job.get('destination') else [])
                   + [u['destination'] for u in job.get('work_handoffs', [])])

    @database_operation
    def housekeeping_jobs(self, retention):
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT body FROM batches WHERE state='handed_off' "
                "AND json_extract(body,'$.handed_off_at')<=? "
                "AND COALESCE(json_extract(body,'$.inbox_cleanup.done'),0)=0 "
                "AND COALESCE(json_extract(body,'$.inbox_cleanup.next_at'),0)<=? "
                "ORDER BY COALESCE(json_extract(body,'$.inbox_cleanup.next_at'),0),updated LIMIT 3",
                (time.time() - retention * 86400, time.time()))]

    @database_operation
    def pending_routings(self):
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT DISTINCT json_extract(body, '$.routing') FROM batches WHERE state != 'handed_off'")]

    @contextmanager
    def worker_lock(self):
        """No stale lease timeout: a still-running upload must keep its exclusive lock."""
        with self._file_lock(self.lock_path) as acquired:
            yield acquired

    @contextmanager
    def notification_lock(self):
        """Delivery is independent of media work, but exclusive across reloads."""
        with self._file_lock(self.path.parent / "notifications.lock") as acquired:
            yield acquired

    @staticmethod
    @contextmanager
    def _file_lock(path):
        handle = path.open("a+b")
        acquired = False
        try:
            if path.stat().st_size == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except (OSError, BlockingIOError):
                pass
            yield acquired
        finally:
            if acquired:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()

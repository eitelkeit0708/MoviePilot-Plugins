"""Optional cleanup of verified organized copies, independent of seeding lifetime."""
from pathlib import Path
import os
import time

from .activity import event
from .domain import refresh_signature, BridgeError, file_signature
from .localfiles import available, remove_file


def cleanup_failure(store, job, message):
    job.update(cleanup_error=message, cleanup_next=time.time() + 3600)
    store.save(job)
    notice = "" if job.get("state") == "cancelled" else "清理未完成"
    store.record(job, event("cleanup_error", message, level="warning", notice=notice,
                            scope="issue", next_at=job["cleanup_next"]))


def cleanup(store, job, config, stop):
    superseded_batch = (
        job["state"] == "cancelled"
        and job.get("completion_basis") == "superseded_by_library"
    )
    partial_superseded_only = (
        job["state"] not in ("handed_off", "cancelled", "deleting")
        and any(
            not e.get("local_removed") and not e.get("quarantine_pending")
            for e in job.get("superseded_files", [])
        )
    )
    if (
        (job["state"] != "handed_off" and not superseded_batch and not partial_superseded_only)
        or not job.get("cleanup_local")
        or job.get("cleanup_done")
    ):
        return
    parents = set()
    try:
        available(config)
        seen = set()
        entries = []
        raw_entries = (
            [e for e in job.get("superseded_files", []) if not e.get("quarantine_pending")]
            if partial_superseded_only
            else list(job.get("files", [])) + list(job.get("superseded_files", []))
        )
        for entry in raw_entries:
            local = entry.get("local")
            if local and local not in seen:
                seen.add(local)
                entries.append(entry)
        for entry in entries:
            if entry.get("local_removed"):
                continue
            path = Path(entry["local"])
            is_superseded_entry = bool(entry.get("superseded")) or superseded_batch or partial_superseded_only
            if not is_superseded_entry and not entry.get("uploaded"):
                raise BridgeError("缺少文件上传回执，保留本地副本", review=True)
            if not entry.get("cleanup_pending") and path.exists():
                config.relative(str(path))
                current = file_signature(path)
                replaced = current[4] != entry["signature"][4]
                if not replaced and not entry.get("sha1"):
                    replaced = current[0] != entry["signature"][0] or current[1] != entry["signature"][1]
                if replaced:
                    if is_superseded_entry:
                        # A freshly downloaded replacement already overwrote this path; keep the new file.
                        entry["local_removed"] = True
                        store.save(job)
                        store.record(job, event("cleanup_file", "原拦截副本已被新整理文件替换，保留新文件", file=entry["relative"]))
                        continue
                    raise BridgeError("整理副本已被替换，保留本地文件：" + entry["relative"], review=True)
                # A remount can change the device number, and unlinking another
                # hardlink can change ctime. Revalidate content against the saved SHA1.
                if entry.get("sha1"):
                    refresh_signature(entry, stop)
                else:
                    entry["signature"] = current
                store.save(job)
            remove_file(store, job, entry, config, stop)
            parents.add(path.parent)
            store.record(job, event("cleanup_file", "已删除本地整理副本；未操作下载目录", file=entry["relative"]))
        for parent in sorted(parents, key=lambda p: len(p.parts), reverse=True):
            while parent != Path(config.local_root):
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
        if partial_superseded_only:
            job.update(cleanup_error="", cleanup_next=0)
            store.save(job)
            return
        job.update(cleanup_done=True, cleanup_error="", cleanup_next=0)
        store.save(job)
        store.record(job, event("cleanup_done", "本地整理副本清理完成；未操作下载任务"))
    except BridgeError as error:
        cleanup_failure(store, job, str(error))
    except OSError:
        cleanup_failure(store, job, "本地整理副本暂时无法清理，将自动重试")

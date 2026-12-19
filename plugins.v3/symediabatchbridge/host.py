"""MoviePilot V3 adapter. Never patch the host or another plugin."""

from pathlib import Path, PurePosixPath
from copy import copy
from contextlib import contextmanager
from datetime import datetime
from threading import Lock
from zoneinfo import ZoneInfo
import json
import time

from .domain import Awaiting, BridgeError, child_path, file_signature
from .instant import native_provider, try_instant
from .media import history_media
from .cloud_requests import NativeOperations
from .ownership import accept, collect_owned, migrate_sealed, capture, SUBTITLES
from .quality_gate import (
    BLURAY_RE,
    HD_RES_RE,
    KNOWN_SOURCE_RE,
    REMUX_RE,
    WEB_SOURCE_RE,
    normalize_media_stem_for_rules,
)
from . import subtitle_scope


def value(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def source_path(path):
    return str(PurePosixPath(str(path or "").replace("\\", "/")))


def current_attachment(source, selected_sources, media=None, videos=None, *, local=None, download_hash=None):
    """External subtitle attributed to a selected video by the shared matcher.

    The legacy two-argument call still works: it builds video candidates from
    the selected paths and uses conservative filename/parent attribution.
    ``media`` may carry the subtitle's authenticated per-file MP metadata and
    ``videos`` may carry full candidate dicts (local/source/media/history_id).
    A torrent hash or a shared parent directory alone never proves attachment.
    """
    path = PurePosixPath(str(source).replace("\\", "/"))
    if path.suffix.lower() not in SUBTITLES or '..' in path.parts:
        return False
    # Identity refines the CURRENT download scope; it must not make an old
    # same-hash transfer elsewhere become a newly discovered attachment.
    anchors = [item.get('source') or item.get('local') if isinstance(item, dict) else item
               for item in selected_sources]
    if not any(path.is_relative_to(PurePosixPath(str(anchor).replace('\\', '/')).parent)
               for anchor in anchors if anchor and PurePosixPath(str(anchor)).suffix.lower() not in SUBTITLES):
        return False
    if videos is None:
        videos = []
        for item in selected_sources:
            if isinstance(item, dict):
                candidate = item
            else:
                candidate_path = PurePosixPath(str(item).replace("\\", "/"))
                if candidate_path.suffix.lower() in SUBTITLES:
                    continue
                candidate = {"local": str(item), "source": str(item)}
            if candidate.get("local") or candidate.get("source"):
                videos.append(candidate)
    sub_candidate = {"local": str(local or path), "source": str(path), "media": media or {}}
    if download_hash:
        sub_candidate["download_hash"] = download_hash
    return subtitle_scope.matches(sub_candidate, videos)


def supplementary_directory(source, anchors):
    """Explicit extras beneath a verified main file's directory, never name guesses."""
    path = PurePosixPath(source)
    if ('..' in path.parts or not any(part.casefold() in ('featurettes', 'extras')
                                     for part in path.parts[:-1])):
        return None
    for anchor in sorted(anchors, key=lambda p: (len(PurePosixPath(p).parts), p)):
        try:
            relative = path.relative_to(PurePosixPath(anchor).parent)
        except ValueError:
            continue
        for part in relative.parts[:-1]:
            if part.casefold() in ('featurettes', 'extras'):
                return {'basis':'supplementary_directory', 'directory':part, 'anchor_source':anchor}
    return None


def download_root(native_files, files, *, torrents=(), download_hash=""):
    """Resolve the current task root, falling back to exact original MP paths.

    MP records original torrent names when adding a download. The downloader can
    later rename them, including removing invisible formatting characters. Its
    current save_path is already mapped to MP's local paths by the host adapter.
    Never repair names or match basenames: collect still requires each complete
    current source path to have a successful transfer for this same task.
    """
    current = [t for t in torrents if value(t, "save_path")]
    if current:
        if (len(torrents) != 1 or len(current) != 1 or not download_hash
                or str(value(current[0], "hash") or "").lower() != str(download_hash).lower()):
            raise BridgeError("下载器当前任务无法唯一对应本批次", review=True)
        raw = str(value(current[0], "save_path")).replace("\\", "/")
        if (not (PurePosixPath(raw).is_absolute() or Path(raw).is_absolute())
                or "\x00" in raw or any(p in (".", "..") for p in raw.split("/"))):
            raise BridgeError("下载器当前保存路径无效", review=True)
        root = source_path(raw)
        for item in files:
            child_path(root, str(value(item, "name") or ""))
        return root
    # Older host adapters may not expose the current save_path. MP's recorded
    # savepath can already include the torrent's top-level directory.
    paths = {source_path(value(row, "savepath")) for row in native_files if value(row, "savepath")}
    if len(paths) != 1:
        raise BridgeError("下载文件的保存路径无法唯一确定", review=True)
    saved = next(iter(paths))
    names = [str(value(item, "name") or "") for item in files]
    for name in names:
        child_path(saved, name)  # Validate before considering either root.
    recorded = {source_path(value(row, "fullpath")) for row in native_files if value(row, "fullpath")}
    if not recorded:
        return saved
    # Compare complete paths, never basenames or a guessed existing file.
    roots = {saved, str(PurePosixPath(saved).parent)}
    matching = [root for root in roots if recorded <= {child_path(root, name) for name in names}]
    if len(matching) != 1:
        raise BridgeError("下载器文件路径与 MP 下载记录不一致，无法确定源目录", review=True)
    return matching[0]


class MPHost:
    def __init__(self, config, chain=None, storage=None, downloads=None, transfers=None,
                 extensions=None):
        # Imports are delayed so configuration and history still render if an optional
        # provider is missing. Tests inject only the host boundary, not business logic.
        if chain is None:
            from app.chain.download import DownloadChain
            from app.chain.storage import StorageChain
            from app.db.oper.downloadhistory import DownloadHistoryOper
            from app.db.oper.transferhistory import TransferHistoryOper
            from app.sdk.config import settings
            chain, storage = DownloadChain(), StorageChain()
            downloads, transfers = DownloadHistoryOper(), TransferHistoryOper()
            extensions = set(settings.RMT_MEDIAEXT + settings.RMT_SUBEXT + settings.RMT_AUDIOEXT)
            required = ((chain, ("torrent_files", "list_torrents")),
                        (storage, ("get_folder", "upload_file")),
                        (downloads, ("get_files_by_hash",)),
                        (transfers, ("get", "list_by_hash", "list_by_date")))
            if any(not callable(getattr(adapter, name, None)) for adapter, names in required for name in names):
                raise RuntimeError("MoviePilot V3 adapter contract unavailable")
        self.config, self.chain, self.storage = config, chain, storage
        self.downloads, self.transfers = downloads, transfers
        self.extensions = {str(e).lower() for e in extensions}
        # Include paired/external subtitles even if a host extension setting omitted one;
        # a missing native transfer result must hold the batch rather than drop subtitles.
        self.extensions.update({".srt", ".ass", ".ssa", ".sub", ".idx", ".sup", ".vtt"})
        self.cooldown = None
        self.stop = None
        self._instant_checkpoint = None
        self.strm_roots = None
        self._cache_lock = Lock()
        self._rule_cache = {"expires": 0.0, "chain": None, "groups": []}
        self._ref_duration_cache = {}
        self._variety_origin_cache = {}
        self._emby_backoff = {}

    def bind_cooldown(self, cooldown, stop):
        self.cooldown, self.stop = cooldown, stop
        return self

    def gate_cloud(self):
        if self.cooldown:
            self.cooldown.before()
            self.cooldown.before(native_provider())

    def cloud_status(self):
        return self.cooldown.status(native_provider()) if self.cooldown else {}

    def _native_operations(self):
        if self.cooldown:
            self.cooldown.before()
        return NativeOperations(native_provider(), self.cooldown, self.stop) if self.cooldown else None

    def for_config(self, config):
        host = copy(self)
        host.config = config
        return host

    def in_scope(self, history):
        if value(history, "dest_storage", "local") not in (None, "", "local"):
            return False
        try:
            path = Path(str(value(history, "dest") or ""))
            path.relative_to(Path(self.config.local_root))
            return path.suffix.lower() in self.extensions
        except ValueError:
            return False

    def histories_since(self, since):
        rows = self.transfers.list_by_date(since)
        if rows is None:
            raise Awaiting("MP 整理历史暂不可读，稍后重试")
        return rows

    def torrent_evidence(self, job):
        from .contentproof import export_native
        return export_native(job)

    def collect(self, job):
        migrate_sealed(job)
        if job.get('owned_candidates'):
            return collect_owned(job, self.config)
        if job.get("origin") == "inventory":
            return self._collect_inventory(job)
        download_hash, downloader = job["download_hash"], job["downloader"]
        if not download_hash or not downloader:
            raise BridgeError("缺少下载任务标识，无法自动确认附件范围；此任务需人工处理", review=True)
        native_files = [row for row in self.downloads.get_files_by_hash(download_hash, state=1)
                        if value(row, "downloader") == downloader]
        if not native_files:
            raise Awaiting("等待 MP 下载文件清单")
        files = self.chain.torrent_files(tid=download_hash, downloader=downloader)
        if not files:
            raise Awaiting("无法读取下载器文件清单；请保留下载任务并检查下载器连接")
        torrents = self.chain.list_torrents(hashs=download_hash, downloader=downloader) or []
        save_path = download_root(native_files, files, torrents=torrents, download_hash=download_hash)
        all_complete = bool(torrents) and all(float(value(t, "progress", 0) or 0) >= 100 for t in torrents)
        expected, torrent_sources, complete_sources = {}, set(), set()
        for item in files:
            name = str(value(item, "name") or "")
            if PurePosixPath(name).suffix.lower() not in self.extensions:
                continue
            source = child_path(save_path, name)
            if source in torrent_sources:
                raise BridgeError("下载器清单出现重复文件路径", review=True)
            torrent_sources.add(source)
            priority, selected = value(item, "priority"), value(item, "selected")
            if priority is not None:
                selected = int(priority) > 0
            if selected is None:
                raise BridgeError("下载器未返回文件选择状态，无法确定本批范围", review=True)
            if not selected:
                continue
            size = int(value(item, "size", 0) or 0)
            progress, completed = value(item, "progress"), value(item, "completed")
            complete = (float(progress) >= 1 if progress is not None else
                        int(completed) >= size if completed is not None else all_complete)
            if complete:
                complete_sources.add(source)
            expected[source] = size
        if not expected:
            raise BridgeError("本次选择中没有可交付的媒体或字幕文件", review=True)
        previous = job.get("download_manifest")
        if (previous is not None and job.get("files")
                and any(expected.get(path) != size for path, size in previous.items())):
            raise BridgeError("批次封存后下载文件选择发生变化", review=True)
        job["download_manifest"] = expected

        records = self.transfers.list_by_hash(download_hash) or []
        newest = {}
        for row in sorted(records, key=lambda r: int(value(r, "id", 0))):
            if value(row, "downloader") != downloader:
                continue
            if value(row, "src_storage", "local") not in (None, "", "local"):
                continue
            src = source_path(value(row, "src"))
            newest[src] = row
        # Only explicit extras folders beside a selected, successfully organized
        # main file are supplementary. Never drop subtitles or unmatched videos
        # elsewhere, or shrink a file whose identity/HASH was already accepted.
        anchors = [source for source in expected if source in newest
                   and value(newest[source], 'status') and self.in_scope(newest[source])
                   and PurePosixPath(source).suffix.lower() not in SUBTITLES]
        protected = {entry['local'] for entry in job.get('files', [])}
        excluded_downloads = []
        required = {}
        for source, size in expected.items():
            evidence = supplementary_directory(source, anchors)
            if evidence and value(newest.get(source), 'dest') not in protected:
                excluded_downloads.append({'source':source, 'size':size, **evidence})
            else:
                required[source] = size
        # Explicitly selected subtitles pass the same attribution check as
        # discovered externals. A conflicting selection is never delivered or
        # deleted; keep the local file and journal why it was excluded.
        video_candidates = []
        for source in sorted(required):
            if PurePosixPath(source).suffix.lower() in SUBTITLES:
                continue
            row = newest.get(source)
            target = str(value(row, 'dest')) if row and value(row, 'dest') else source
            video_candidates.append({
                'local': target, 'source': source,
                'history_id': int(value(row, 'id')) if row else None,
                'download_hash': download_hash,
                'media': history_media(row) if row else {}})
        excluded_attachments = []
        for source in list(required):
            if PurePosixPath(source).suffix.lower() not in SUBTITLES:
                continue
            row = newest.get(source)
            target = str(value(row, 'dest')) if row and value(row, 'dest') else source
            candidate = {'local': target, 'source': source,
                         'history_id': int(value(row, 'id')) if row else None,
                         'download_hash': download_hash,
                         'media': history_media(row) if row else {}}
            if subtitle_scope.matches(candidate, video_candidates):
                continue
            detail = subtitle_scope.reason(candidate, video_candidates) or 'no_attribution_evidence'
            excluded_attachments.append({
                'local': target,
                'source': source,
                'history_id': int(value(row, 'id')) if row else None,
                'media': candidate['media'],
                'date': str(value(row, 'date') or '') if row else '',
                'reason': detail})
            del required[source]
        job['excluded_attachments'] = excluded_attachments
        if any(source not in complete_sources for source in required):
            raise Awaiting("等待本次选择的视频与字幕下载完成")
        result = []
        historical = []
        first_history_id = min((int(value(row, 'id', 0)) for row in newest.values()), default=0)
        for source in sorted(required):
            row = newest.get(source)
            if row is None and not job.get('files'):
                prior = self._historical_transfer(source, expected[source], job, first_history_id)
                if prior:
                    historical.append(prior)
                    continue
            if row is None or not value(row, "status"):
                raise Awaiting("等待 MP 整理完成：" + PurePosixPath(source).name)
            if not self.in_scope(row):
                raise BridgeError("本批部分文件未整理到配置的本地目录，请核对 MP 整理规则", review=True)
            if not job.get("media"):
                job["media"] = history_media(row)
            target = str(value(row, "dest") or "")
            self.config.relative(target)
            if Path(target).stat().st_size != expected[source]:
                raise BridgeError("整理文件大小与下载清单不同：" + Path(target).name, review=True)
            result.append({"local": target, "source": source, "history_id": int(value(row, "id")),
                           "media": history_media(row)})
        # Native history spans every occurrence of this hash. Only current selected
        # torrent files and their external subtitles may become this batch's scope.
        # Never treat an earlier download's unlisted video/old subtitle path as a
        # newly added attachment, even when its missing output once organized well.
        excluded = []
        attachment_sources = [item['source'] for item in result
                              if PurePosixPath(item['local']).suffix.lower() not in SUBTITLES]
        video_candidates = [{"local": item['local'], "source": item['source'],
                             "history_id": item['history_id'], "download_hash": download_hash,
                             "media": item.get('media', {})}
                            for item in result
                            if PurePosixPath(item['local']).suffix.lower() not in SUBTITLES]
        for source, row in newest.items():
            if source in torrent_sources or not self.in_scope(row):
                continue
            supplementary = supplementary_directory(source, attachment_sources)
            if supplementary:
                excluded.append({'history_id': int(value(row, 'id')), 'source': source,
                                 'local': str(value(row, 'dest')), 'date': str(value(row, 'date') or ''),
                                 'basis': 'supplementary_directory'})
                continue
            media = history_media(row)
            dest_local = str(value(row, 'dest') or source)
            candidate = {'local': dest_local, 'source': source,
                         'history_id': int(value(row, 'id')), 'download_hash': download_hash, 'media': media}
            if not current_attachment(source, attachment_sources, media=media,
                                      videos=video_candidates, local=dest_local,
                                      download_hash=download_hash):
                detail = subtitle_scope.reason(candidate, video_candidates)
                excluded.append({'history_id': int(value(row, 'id')), 'source': source,
                                 'local': str(value(row, 'dest')), 'date': str(value(row, 'date') or ''),
                                 'basis': 'outside_current_download_scope'})
                if PurePosixPath(source).suffix.lower() in SUBTITLES:
                    excluded_attachments.append({
                        'local': str(value(row, 'dest')), 'source': source,
                        'history_id': int(value(row, 'id')), 'media': media,
                        'date': str(value(row, 'date') or ''),
                        'reason': detail or 'no_attribution_evidence'})
                continue
            if not value(row, "status"):
                raise Awaiting("同一任务还有整理失败的文件：" + PurePosixPath(source).name)
            target = str(value(row, "dest"))
            self.config.relative(target)
            result.append({"local": target, "source": source, "history_id": int(value(row, 'id')),
                           "media": history_media(row)})
        if not any(Path(r["local"]).suffix.lower() not in
                   {".srt", ".ass", ".ssa", ".sub", ".idx", ".sup", ".vtt"} for r in result):
            job['orphan_files'] = capture(result)
            raise BridgeError("批次只有字幕，没有对应媒体文件", review=True)
        # These are MP's previous transfers, NOT upload receipts for this batch.
        # Persist the full partition only after all current transfers are verified.
        job['historical_transfers'] = historical
        job['excluded_transfers'] = excluded
        job['excluded_downloads'] = excluded_downloads
        return accept(job, result)

    def _historical_transfer(self, source, size, job, first_history_id):
        """MP deduplicates automatic transfers by exact source, across torrent hashes.

        A season torrent can reuse files previously organized as single episodes.
        Their old transfer belongs to that previous task, even after its local
        output was cleaned up. Never adopt it again or claim it was cloud archived.
        Missing/failed CURRENT records must still hold the batch.
        """
        lookup = getattr(self.transfers, 'get_by_src', None)
        if not callable(lookup) or not first_history_id:
            return None
        row = lookup(src=source, storage='local')
        if (not row or not value(row, 'status')
                or source_path(value(row, 'src')) != source
                or value(row, 'src_storage', 'local') not in (None, '', 'local')
                or value(row, 'downloader') != job['downloader']
                or not value(row, 'download_hash')
                or value(row, 'download_hash') == job['download_hash']
                or not 0 < int(value(row, 'id', 0)) < first_history_id
                or not self.in_scope(row)):
            return None
        item = value(row, 'src_fileitem')
        if isinstance(item, str):
            try:
                item = json.loads(item)
            except (ValueError, TypeError):
                return None
        if (not isinstance(item, dict) or item.get('storage') != 'local'
                or source_path(item.get('path')) != source or item.get('size') != size):
            return None
        return {'source': source, 'size': size, 'history_id': int(value(row, 'id')),
                'download_hash': value(row, 'download_hash'), 'local': str(value(row, 'dest')),
                'date': str(value(row, 'date') or ''), 'basis': 'mp_source_history'}

    def _collect_inventory(self, job):
        # Explicitly adopted existing output is a snapshot, not an unfinished
        # download. Seeding originals and torrent tasks are allowed to expire.
        # New snapshots include media metadata. Older snapshots can enrich their
        # display once, best-effort; missing history never invalidates ownership.
        manifest = job.get("inventory_files")
        if manifest is None:
            latest = {}
            for row in self.histories_since("1970-01-01 00:00:00"):
                if self.in_scope(row):
                    dest = str(value(row, 'dest'))
                    if dest not in latest or int(value(row, 'id')) > int(value(latest[dest], 'id')):
                        latest[dest] = row
            # Upgrade only jobs whose persisted import event proves user adoption.
            manifest = []
            for dest, row in latest.items():
                if (value(row, "downloader") == job["downloader"]
                        and value(row, "download_hash") == job["download_hash"]
                        and value(row, "status") and Path(dest).is_file()):
                    self.config.relative(dest)
                    manifest.append({"local": dest, "history_id": int(value(row, "id")),
                                     "signature": file_signature(Path(dest))})
            job["inventory_files"] = manifest
        if not manifest:
            raise BridgeError("本次接管已没有可核实的整理文件", review=True)
        if any('media' not in member for member in manifest) and not job.get('snapshot_metadata_checked'):
            try:
                metadata = {int(value(row, 'id')): row for row in self.histories_since("1970-01-01 00:00:00")}
            except Exception:
                metadata = {}
            for member in manifest:
                row = metadata.get(member['history_id'])
                if (row and str(value(row, 'dest')) == member['local'] and value(row, 'status')
                        and value(row, 'download_hash') == job['download_hash']):
                    member['media'] = history_media(row)
                    if not job.get('media'):
                        job['media'] = member['media']
            job['snapshot_metadata_checked'] = True
        result = []
        for member in manifest:
            target = member["local"]
            self.config.relative(target)
            # Before the first hash, reject replacements since the scan. Unlinking
            # the original hardlink can change ctime without changing this copy.
            if not any(entry["local"] == target for entry in job.get("files", [])):
                current = file_signature(Path(target))
                if any(current[i] != member["signature"][i] for i in (0, 1, 3, 4)):
                    raise BridgeError("存量文件在接管后发生变化，已暂停处理：" + Path(target).name, review=True)
            candidate = {"local": target, "history_id": member["history_id"],
                         "inventory_signature": member["signature"], "media": member.get('media', job.get('media', {}))}
            result.append(candidate)
        subtitles = {".srt", ".ass", ".ssa", ".sub", ".idx", ".sup", ".vtt"}
        if not any(Path(row["local"]).suffix.lower() not in subtitles for row in result):
            job['orphan_files'] = capture(result)
            raise BridgeError("现存批次只有字幕，没有对应媒体文件", review=True)
        return accept(job, result)

    def _upload_parent(self, remote_file, operations=None):
        parent = (operations.call("get_folder", path=Path(remote_file).parent) if operations else
                  self.storage.get_folder(storage=self.config.storage, path=Path(remote_file).parent))
        if not parent or value(parent, "type") != "dir":
            raise BridgeError("无法建立 115 暂存目录，请检查 MP 内置 115 的登录和连接")
        if source_path(value(parent, "path")) != source_path(str(Path(remote_file).parent)):
            raise BridgeError("115 返回的上传目录与批次路径不一致", review=True)
        return parent

    def try_instant(self, entry, remote_file, stop):
        operations = self._native_operations()
        if operations:
            def audit(item):
                entry.setdefault("instant_protocol", []).append(item)
                entry["instant_protocol"] = entry["instant_protocol"][-48:]
                if self._instant_checkpoint:
                    self._instant_checkpoint()
            operations.audit = audit
        # Directory preparation can fail before upload init. Its request/result
        # must be checkpointed as well, including the exact failing endpoint.
        parent = self._upload_parent(remote_file, operations)
        entry['remote_parent_id'] = str(value(parent, 'fileid') or '')
        return try_instant(operations.provider if operations else native_provider(), value(parent, "fileid"), entry, stop,
                           request=operations.request if operations else None)

    def staged_file_present(self, entry, remote_file):
        """A missing CD2 view cannot invalidate a native 115 receipt by itself."""
        from .duplicates import Isolation, identifier, matches
        operations = self._native_operations()
        if not operations:
            raise Awaiting('等待原生 115 核实上传回执，不凭 CD2 空列表补传')
        parent_id = entry.get('remote_parent_id')
        if not parent_id:
            operations._validate_operation('get_folder')
            parent = operations.native.get_item(Path(remote_file).parent)
            operations.check()
            if (not parent or value(parent, 'type') != 'dir' or
                    source_path(value(parent, 'path')) != source_path(str(Path(remote_file).parent))):
                raise Awaiting('等待原生 115 暂存目录恢复，不撤销已有回执')
            parent_id = identifier(value(parent, 'fileid'))
            entry['remote_parent_id'] = parent_id
        rows = Isolation(operations.request, None, self.config, self.stop).files(parent_id)
        receipt_id = str(entry.get('receipt', {}).get('fileid') or '')
        candidates = [r for r in rows if r['id'] == receipt_id or r['name'] == Path(remote_file).name]
        if candidates and not all(not r['directory'] and matches(r, entry) for r in candidates):
            raise BridgeError('原生 115 回执对应文件内容不一致，已停止补传', review=True)
        return bool(candidates)

    def empty_directory(self, path, directory_id):
        from .duplicates import Isolation, identifier
        from .domain import cloud_path
        if cloud_path(path) != path or not path.startswith(self.config.cd2_prefix.rstrip('/') + '/'):
            raise BridgeError('空目录越出配置的挂载范围', review=True)
        operations = self._native_operations()
        if not operations:
            raise Awaiting('等待原生 115 核对空目录身份')
        native_path = path[len(self.config.cd2_prefix.rstrip('/')):]
        operations._validate_operation('get_folder')
        item = operations.native.get_item(Path(native_path))
        operations.check()
        if not item:
            raise Awaiting('原生 115 目录暂不可见，保留现场等待恢复')
        if (value(item, 'type') != 'dir' or str(value(item, 'fileid')) != identifier(directory_id)
                or source_path(value(item, 'path')) != source_path(native_path)):
            raise BridgeError('空目录身份与移交记录不一致，已停止清理', review=True)
        return not Isolation(operations.request, None, self.config, self.stop).inventory(directory_id)

    def delete_retired_empty(self, path, directory_id, batch_id):
        from .duplicates import identifier
        from .domain import cloud_path
        prefix = child_path(child_path(self.config.cd2_staging, '_空目录清理'), batch_id) + '/'
        if (cloud_path(path) != path or not path.startswith(prefix)
                or len(Path(path).relative_to(prefix).parts) != 2):
            raise BridgeError('仅允许清理本批次已退役的空目录', review=True)
        if not self.empty_directory(path, directory_id):
            raise Awaiting('退役目录出现文件，已停止删除并等待恢复到监控目录')
        result = self._native_operations().request('POST', '/open/ufile/delete',
                                                  data={'file_ids': int(identifier(directory_id))})
        if not result or result.get('state') is not True:
            raise Awaiting('空目录回收结果未确认，稍后按原 ID 核对')

    def delete_empty_batch_shell(self, path, batch_id):
        """Recycle an empty batch staging or retired-holding shell owned exclusively by batch_id.

        Returns True when removed or already absent; False when non-empty (preserved).
        Never touches active inboxes, staging roots, or non-batch paths.
        """
        from .duplicates import Isolation, identifier
        from .domain import cloud_path

        batch_text = str(batch_id or '')
        if not batch_text.startswith('symediabatchbridge-') or '/' in batch_text or '..' in batch_text:
            raise BridgeError('批次标识无效，停止清理空外壳目录', review=True)
        allowed = {
            child_path(self.config.cd2_staging, batch_text),
            child_path(child_path(self.config.cd2_staging, '_空目录清理'), batch_text),
        }
        if cloud_path(path) != path or path not in allowed:
            raise BridgeError('仅允许清理本批次专属空暂存或退役外壳目录', review=True)
        operations = self._native_operations()
        if not operations:
            raise Awaiting('等待原生 115 核对批次空外壳目录')
        native_path = path[len(self.config.cd2_prefix.rstrip('/')):]
        operations._validate_operation('get_folder')
        item = operations.native.get_item(Path(native_path))
        operations.check()
        if not item:
            return True
        if value(item, 'type') != 'dir' or source_path(value(item, 'path')) != source_path(native_path):
            raise BridgeError('批次空外壳目录身份不一致，已停止清理', review=True)
        dir_id = identifier(value(item, 'fileid'))
        if Isolation(operations.request, None, self.config, self.stop).inventory(dir_id):
            return False
        result = operations.request('POST', '/open/ufile/delete', data={'file_ids': int(dir_id)})
        if not result or result.get('state') is not True:
            raise Awaiting('批次空外壳回收结果未确认，稍后重试')
        return True

    @contextmanager
    def trace_instant(self, checkpoint):
        previous, self._instant_checkpoint = self._instant_checkpoint, checkpoint
        try:
            yield
        finally:
            self._instant_checkpoint = previous

    def isolate_duplicates(self, job, root_id, remote, allowed, store):
        from .duplicates import Isolation
        from .cooldown import Cooldown
        operations = NativeOperations(native_provider(), self.cooldown or Cooldown(store), self.stop)
        def folder(path):
            item = operations.call("get_folder", path=Path(path))
            if (not item or value(item, "type") != "dir" or
                    source_path(value(item, "path")) != source_path(path)):
                raise BridgeError("无法核实重复副本的隔离目录，稍后自动重试")
            return value(item, "fileid")
        return Isolation(operations.request, folder, self.config, self.stop).recover(
            job, root_id, remote, allowed, store)

    def upload(self, local: Path, remote_file: str):
        operations = self._native_operations()
        parent = self._upload_parent(remote_file, operations)
        uploaded = (operations.call("upload", target_dir=parent, local_path=local, new_name=local.name) if operations else
                    self.storage.upload_file(fileitem=parent, path=local, new_name=local.name))
        if not uploaded:
            return None
        if source_path(value(uploaded, "path")) != source_path(remote_file):
            raise BridgeError("115 返回的文件路径与批次清单不一致", review=True)
        return {"size": value(uploaded, "size"), "fileid": str(value(uploaded, "fileid") or "")}

    def upload_resumable(self, entry, remote_file, checkpoint):
        from .normal_upload import upload
        operations = self._native_operations()
        if not operations:
            raise BridgeError("普通上传需要 MP 内置 115 的受控请求接口", review=True)
        parent = self._upload_parent(remote_file, operations)
        parent_id = str(value(parent, "fileid") or "")
        entry['remote_parent_id'] = parent_id
        return upload(operations, parent_id, entry, remote_file, checkpoint, self.stop)

    @staticmethod
    def _configured_tzinfo():
        try:
            from app.sdk.config import settings

            tz_name = str(getattr(settings, "TZ", None) or "").strip()
        except Exception:
            tz_name = ""
        if not tz_name:
            return None
        try:
            return ZoneInfo(tz_name)
        except Exception:
            pass
        try:
            import pytz

            return pytz.timezone(tz_name)
        except Exception:
            return None

    @classmethod
    def _parse_mp_datetime(cls, text) -> float | None:
        raw = str(text or "").strip()
        if not raw:
            return None
        dt = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
            try:
                dt = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
        if dt is None:
            iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
            try:
                dt = datetime.fromisoformat(iso)
            except ValueError:
                return None
        if dt.tzinfo is None:
            tz = cls._configured_tzinfo()
            if tz is not None:
                if hasattr(tz, "localize"):
                    dt = tz.localize(dt)
                else:
                    dt = dt.replace(tzinfo=tz)
        return dt.timestamp()

    def download_origin_timestamp(self, job) -> float:
        """Earliest grab/intake timestamp so stale slow-tail duplicates never outrank fresh copies."""
        candidates = []
        created = job.get("created") if isinstance(job, dict) else None
        if isinstance(created, (int, float)) and not isinstance(created, bool) and created > 0:
            candidates.append(float(created))
        download_hash = job.get("download_hash") if isinstance(job, dict) else None
        getter = getattr(self.downloads, "get_by_hash", None)
        if download_hash and callable(getter):
            try:
                row = getter(download_hash)
            except Exception:
                row = None
            if row is not None:
                parsed = self._parse_mp_datetime(value(row, "date"))
                if parsed and parsed > 0:
                    candidates.append(parsed)
        return min(candidates) if candidates else time.time()

    def _scoring_context(self):
        now = time.monotonic()
        with self._cache_lock:
            if self._rule_cache["expires"] > now and self._rule_cache["chain"] is not None:
                return self._rule_cache["chain"], list(self._rule_cache["groups"])
        from app.application.configuration import get_configured_system_config
        from app.chain.subscribe import SubscribeChain
        from app.schemas.types import SystemConfigKey

        subscribe_chain = SubscribeChain()
        cfg = getattr(subscribe_chain, "systemconfig", None) or get_configured_system_config()
        key = getattr(SystemConfigKey, "BestVersionFilterRuleGroups", "BestVersionFilterRuleGroups")
        fallback_key = getattr(SystemConfigKey, "SubscribeFilterRuleGroups", "SubscribeFilterRuleGroups")
        groups = (cfg.get(key) or cfg.get(fallback_key)) if cfg is not None else None
        ranking_groups = [str(g) for g in (groups or ()) if g and "前置" not in str(g)]
        with self._cache_lock:
            self._rule_cache["expires"] = now + 60.0
            self._rule_cache["chain"] = subscribe_chain
            self._rule_cache["groups"] = ranking_groups
        return subscribe_chain, list(ranking_groups)

    @staticmethod
    def _classify_variety_origin(origin_country, original_language) -> str | None:
        countries = []
        if isinstance(origin_country, str):
            countries = [c.strip().upper() for c in origin_country.split(",") if c.strip()]
        elif isinstance(origin_country, (list, tuple, set)):
            countries = [str(c).strip().upper() for c in origin_country if str(c).strip()]
        if countries:
            return "国产综艺" if any(c in ("CN", "HK", "TW") for c in countries) else "外语综艺"
        lang = str(original_language or "").strip().lower()
        if lang:
            return "国产综艺" if lang == "zh" or lang.startswith(("zh-", "zh_")) else "外语综艺"
        return None

    def _resolve_legacy_variety_origin(self, media_context: dict, mtype) -> str | None:
        direct = self._classify_variety_origin(
            media_context.get("origin_country"),
            media_context.get("original_language"),
        )
        if direct is not None:
            return direct
        source = str(media_context.get("media_source") or "").strip().casefold()
        media_id = str(media_context.get("media_id") or media_context.get("tmdbid") or "").strip()
        if source and source not in ("tmdb", "tmdbid", "themoviedb"):
            return None
        if not media_id:
            return None
        try:
            tmdbid = int(media_id)
        except (TypeError, ValueError):
            return None
        if tmdbid <= 0:
            return None
        cache_key = (tmdbid, getattr(mtype, "value", str(mtype)))
        now = time.monotonic()
        with self._cache_lock:
            hit = self._variety_origin_cache.get(cache_key)
            if hit and hit[0] > now:
                return hit[1]
        resolved = None
        try:
            from app.chain.tmdb import TmdbChain

            info = TmdbChain().tmdb_info(tmdbid=tmdbid, mtype=mtype) or {}
            if isinstance(info, dict):
                resolved = self._classify_variety_origin(
                    info.get("origin_country"),
                    info.get("original_language"),
                )
        except Exception:
            resolved = None
        with self._cache_lock:
            if len(self._variety_origin_cache) >= 512 and cache_key not in self._variety_origin_cache:
                oldest = next(iter(self._variety_origin_cache))
                self._variety_origin_cache.pop(oldest, None)
            self._variety_origin_cache[cache_key] = (now + (3600.0 if resolved is not None else 300.0), resolved)
        return resolved

    @staticmethod
    def _build_scoring_media(media_context: dict, mtype, MediaType, *, variety_resolver=None):
        from types import SimpleNamespace

        aliases = {
            "欧美电影": "外语电影",
            "日韩电影": "外语电影",
            "韩剧": "日韩剧",
            "日剧": "日韩剧",
            "日漫": "日番",
        }
        raw_cat = str(media_context.get("category") or "").strip()
        mapped_cat = aliases.get(raw_cat, raw_cat)
        cat_id = str(media_context.get("media_category_id") or "").strip()
        matched = None
        sel = None
        effective_cat = mapped_cat or raw_cat
        classification = None
        try:
            from app.application.classification.reference import classification_category_resolver_snapshot
            from app.schemas.category import ClassificationResult, ClassificationSelection

            resolver = classification_category_resolver_snapshot()
            policy = resolver._active_policy() if hasattr(resolver, "_active_policy") else None
            if policy is not None:
                cats = [c for c in getattr(policy, "categories", ()) if c.media_type == mtype.value]
                has_legacy_variety = any(c.name == "综艺" for c in cats)
                has_split_variety = any(c.name in ("国产综艺", "外语综艺") for c in cats)
                if raw_cat == "综艺" and not has_legacy_variety and has_split_variety:
                    # Legacy "综艺" is ambiguous after split even when carrying a renamed legacy cat_id.
                    resolved_variety = MPHost._classify_variety_origin(
                        media_context.get("origin_country"),
                        media_context.get("original_language"),
                    )
                    if resolved_variety is None and callable(variety_resolver):
                        resolved_variety = variety_resolver(media_context, mtype)
                    if resolved_variety:
                        matched = next(
                            (c for c in cats if c.name == resolved_variety or (tuple(c.path) and c.path[-1] == resolved_variety)),
                            None,
                        )
                else:
                    name_matched = None
                    if mapped_cat or raw_cat:
                        targets = {c for c in (mapped_cat, raw_cat) if c}
                        name_matched = next(
                            (c for c in cats if c.name in targets or (tuple(c.path) and c.path[-1] in targets)),
                            None,
                        )
                    if cat_id:
                        id_matched = next((c for c in cats if c.id == cat_id), None)
                        if id_matched is not None and (name_matched is None or id_matched.id == name_matched.id):
                            matched = id_matched
                    if matched is None:
                        matched = name_matched
            if matched is not None:
                sel = ClassificationSelection(
                    category_id=matched.id,
                    category_path=list(matched.path),
                    source="auto",
                )
                classification = ClassificationResult(effective=sel, recommended=sel, state="complete")
                effective_cat = "/".join(matched.path) or matched.name or effective_cat
        except Exception:
            pass
        cat_tokens = {raw_cat, mapped_cat, effective_cat, getattr(matched, "name", "") or ""}
        cat_tokens.update(getattr(matched, "path", ()) or ())
        is_anime = bool(cat_tokens & {"动画电影", "国漫", "日番", "日漫", "欧美漫"})
        is_chinese = bool(cat_tokens & {"华语电影", "国产剧", "港台剧", "国漫", "国产综艺"})
        info = SimpleNamespace(
            type=mtype,
            category=effective_cat,
            genre_ids=[16] if is_anime else [],
            original_language="zh" if is_chinese else "",
        )
        if classification is not None:
            info.classification = classification
        return info

    def score_media_candidate(self, filename: str, media_context: dict) -> int | None:
        """Score a video/STRM filename using MP V3's native filter rules (fails open)."""
        try:
            from app.application.rules import RuleHelper
            from app.schemas.types import MediaType
            from app.sdk.media import TorrentInfo

            raw_type = str((media_context or {}).get("type") or "").strip().casefold()
            if raw_type in ("电影", "movie"):
                mtype = MediaType.MOVIE
            elif raw_type in ("电视剧", "tv"):
                mtype = MediaType.TV
            else:
                return None
            subscribe_chain, ranking_groups = self._scoring_context()
            if not ranking_groups:
                return None
            mediainfo = self._build_scoring_media(
                media_context or {}, mtype, MediaType, variety_resolver=self._resolve_legacy_variety_origin
            )
            applicable = RuleHelper().get_rule_group_by_media(media=mediainfo, group_names=ranking_groups)
            if isinstance(applicable, list) and not applicable:
                return None
            norm_stem = normalize_media_stem_for_rules(filename)
            candidate = TorrentInfo(title=norm_stem, seeders=100)
            kept = subscribe_chain.filter_torrents(ranking_groups, [candidate], mediainfo=mediainfo)
            if kept:
                prio = getattr(kept[0], "pri_order", None)
                return int(prio) if isinstance(prio, int) and prio > 0 else None

            base_stem = norm_stem.strip()
            if not base_stem:
                return 1
            # Keep the full original stem verbatim and separate synthetic neutral official-group
            # probes with whitespace so MP's GeneralFilter exclusions (blacklisted groups, raw discs/原盘,
            # iPad, MiniBD, AV1, UPSCALE, 720p, etc.) still reject trash sources while clean non-official
            # or group-less files resolve to their exact spec priority without forging VCB tiers.
            if BLURAY_RE.search(norm_stem) or REMUX_RE.search(norm_stem):
                probe_titles = (f"{base_stem} -CHDBits", f"{base_stem} -HHWEB")
            elif WEB_SOURCE_RE.search(norm_stem):
                probe_titles = (f"{base_stem} -ADWeb", f"{base_stem} -HHWEB")
            elif HD_RES_RE.search(norm_stem) and not KNOWN_SOURCE_RE.search(norm_stem):
                probe_titles = (
                    f"{base_stem} -ADWeb",
                    f"{base_stem} -HHWEB",
                    f"{base_stem} -CHDBits",
                    f"{base_stem} WEB-DL -HHWEB",
                )
            else:
                probe_titles = (f"{base_stem} -ADWeb", f"{base_stem} -HHWEB", f"{base_stem} -CHDBits")
            best_probe_prio = 0
            for probe_title in probe_titles:
                probe_candidate = TorrentInfo(title=probe_title, seeders=100)
                kept_probe = subscribe_chain.filter_torrents(ranking_groups, [probe_candidate], mediainfo=mediainfo)
                if kept_probe:
                    prio = getattr(kept_probe[0], "pri_order", None)
                    if isinstance(prio, int) and prio > best_probe_prio:
                        best_probe_prio = prio
            if best_probe_prio > 0:
                return best_probe_prio
            return 1
        except Exception:
            return None

    def _query_emby_reference_duration(self, media_source: str, media_id: str, mtype: str, season: int | None) -> float | None:
        if str(media_source or "").strip().casefold() not in ("tmdb", "tmdbid", "themoviedb"):
            return None
        try:
            from app.sdk.services import MediaServerHelper

            services = MediaServerHelper().get_services(type_filter="emby") or {}
        except Exception:
            return None

        def _get_json(inst, url: str) -> tuple[dict | None, bool]:
            """Return (json_body, transport_ok). Uses short 5s timeout when host/apikey are present."""
            resp = None
            try:
                host_base = getattr(inst, "_host", None)
                api_key = getattr(inst, "_apikey", None)
                if host_base and api_key:
                    from app.sdk.network import RequestUtils

                    resolved = url.replace("[HOST]", str(host_base)).replace("[APIKEY]", str(api_key))
                    resp = RequestUtils(content_type="application/json", timeout=5).get_res(url=resolved)
                else:
                    resp = inst.get_data(url)
                if resp is None:
                    return None, False
                if getattr(resp, "status_code", 0) == 200:
                    return resp.json(), True
                return None, True
            except Exception:
                return None, False
            finally:
                if resp is not None and callable(getattr(resp, "close", None)):
                    try:
                        resp.close()
                    except Exception:
                        pass

        ep_durs: list[float] = []
        series_durs: list[float] = []
        movie_durs: list[float] = []
        item_type = "Movie" if mtype == "电影" else "Series"
        now = time.monotonic()

        for svc_key, svc in services.items():
            inst = getattr(svc, "instance", None)
            if inst is None or not callable(getattr(inst, "get_data", None)):
                continue
            backoff_key = str(svc_key or id(inst))
            with self._cache_lock:
                if self._emby_backoff.get(backoff_key, 0.0) > now:
                    continue
            data, ok = _get_json(
                inst,
                f"[HOST]emby/Items?api_key=[APIKEY]&AnyProviderIdEquals=tmdb.{media_id}"
                f"&Recursive=true&IncludeItemTypes={item_type}&Fields=RunTimeTicks&Limit=5",
            )
            if not ok:
                with self._cache_lock:
                    self._emby_backoff[backoff_key] = now + 300.0
                continue
            items = (data or {}).get("Items") or []
            if not items:
                continue
            if mtype == "电影":
                for it in items:
                    ticks = it.get("RunTimeTicks")
                    if isinstance(ticks, (int, float)) and not isinstance(ticks, bool) and ticks > 30 * 1e7:
                        movie_durs.append(float(ticks) / 1e7)
                if movie_durs:
                    break
                continue
            for it in items:
                ticks = it.get("RunTimeTicks")
                if isinstance(ticks, (int, float)) and not isinstance(ticks, bool) and ticks > 30 * 1e7:
                    series_durs.append(float(ticks) / 1e7)
                sid = it.get("Id")
                if not sid:
                    continue
                item_eps: list[float] = []
                if season is not None:
                    ep_data, ep_ok = _get_json(
                        inst,
                        f"[HOST]emby/Shows/{sid}/Episodes?api_key=[APIKEY]&Season={int(season)}&Fields=RunTimeTicks&Limit=30",
                    )
                    if not ep_ok:
                        with self._cache_lock:
                            self._emby_backoff[backoff_key] = now + 300.0
                        break
                    for ep in (ep_data or {}).get("Items") or []:
                        if ep.get("ParentIndexNumber") == 0:
                            continue
                        et = ep.get("RunTimeTicks")
                        if isinstance(et, (int, float)) and not isinstance(et, bool) and et > 30 * 1e7:
                            item_eps.append(float(et) / 1e7)
                if not item_eps:
                    ep_all, ep_ok = _get_json(
                        inst,
                        f"[HOST]emby/Shows/{sid}/Episodes?api_key=[APIKEY]&Fields=RunTimeTicks&Limit=30",
                    )
                    if not ep_ok:
                        with self._cache_lock:
                            self._emby_backoff[backoff_key] = now + 300.0
                        break
                    for ep in (ep_all or {}).get("Items") or []:
                        # Skip Season 0 / Specials / PVs so short trailers never misclassify a show as short-form.
                        if ep.get("ParentIndexNumber") == 0:
                            continue
                        et = ep.get("RunTimeTicks")
                        if isinstance(et, (int, float)) and not isinstance(et, bool) and et > 30 * 1e7:
                            item_eps.append(float(et) / 1e7)
                ep_durs.extend(item_eps)
                if len(ep_durs) >= 2:
                    break
            if ep_durs or series_durs:
                break

        if mtype == "电影":
            if not movie_durs:
                return None
            movie_durs.sort()
            return movie_durs[len(movie_durs) // 2]
        series_ref = sorted(series_durs)[len(series_durs) // 2] if series_durs else None
        if ep_durs:
            ep_durs.sort()
            med = ep_durs[len(ep_durs) // 2]
            if med >= 720.0 or len(ep_durs) >= 2:
                return med
            if series_ref is not None and series_ref >= 720.0:
                return series_ref
            return None
        return series_ref

    def _query_tmdb_reference_duration(self, media_source: str, media_id: str, mtype: str, season: int | None) -> float | None:
        if str(media_source or "").strip().casefold() not in ("tmdb", "tmdbid", "themoviedb"):
            return None
        try:
            tmdbid = int(str(media_id).strip())
        except (TypeError, ValueError):
            return None
        try:
            from app.chain.tmdb import TmdbChain
            from app.schemas.types import MediaType

            chain = TmdbChain()
            if mtype == "电影":
                info = chain.tmdb_info(tmdbid=tmdbid, mtype=MediaType.MOVIE) or {}
                rt = info.get("runtime")
                if isinstance(rt, (int, float)) and not isinstance(rt, bool) and rt > 0:
                    return float(rt) * 60.0
                return None
            if season is not None:
                eps = chain.tmdb_episodes(tmdbid=tmdbid, season=int(season)) or []
                rts = []
                for ep in eps:
                    raw = ep.get("runtime") if isinstance(ep, dict) else getattr(ep, "runtime", None)
                    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw * 60.0 > 30.0:
                        rts.append(float(raw) * 60.0)
                if rts:
                    rts.sort()
                    return rts[len(rts) // 2]
            info = chain.tmdb_info(tmdbid=tmdbid, mtype=MediaType.TV) or {}
            ert = info.get("episode_run_time") or []
            rts = [float(v) * 60.0 for v in ert if isinstance(v, (int, float)) and not isinstance(v, bool) and v * 60.0 > 30.0]
            if rts:
                rts.sort()
                return rts[len(rts) // 2]
        except Exception:
            return None
        return None

    def lookup_reference_duration(
        self,
        media_source: str,
        media_id: str,
        mtype: str,
        season: int | None = None,
    ) -> float | None:
        """Resolve typical episode/movie duration (seconds) via cached TMDB -> Emby fallback (fail-open)."""
        if not media_source or not media_id:
            return None
        key = (
            str(media_source).strip().casefold(),
            str(media_id).strip(),
            str(mtype),
            int(season) if season is not None else None,
        )
        now = time.monotonic()
        with self._cache_lock:
            hit = self._ref_duration_cache.get(key)
            if hit and hit[0] > now:
                return hit[1]
        ref_s = self._query_tmdb_reference_duration(media_source, media_id, mtype, season)
        if ref_s is None:
            ref_s = self._query_emby_reference_duration(media_source, media_id, mtype, season)
        with self._cache_lock:
            if len(self._ref_duration_cache) >= 512 and key not in self._ref_duration_cache:
                oldest = next(iter(self._ref_duration_cache))
                self._ref_duration_cache.pop(oldest, None)
            self._ref_duration_cache[key] = (now + (900.0 if ref_s is not None else 120.0), ref_s)
        return ref_s

    @staticmethod
    def _clone_subscribe_snapshot(subscribe, **updates):
        from dataclasses import is_dataclass, replace
        from types import SimpleNamespace

        if is_dataclass(subscribe):
            return replace(subscribe, **updates)
        if hasattr(subscribe, "model_copy"):
            return subscribe.model_copy(update=updates)
        base = {
            "id": getattr(subscribe, "id", None),
            "type": getattr(subscribe, "type", "电视剧"),
            "state": getattr(subscribe, "state", "R"),
            "media_source": getattr(subscribe, "media_source", None),
            "media_id": getattr(subscribe, "media_id", None),
            "season": getattr(subscribe, "season", None),
            "episode_group": getattr(subscribe, "episode_group", None),
            "best_version": getattr(subscribe, "best_version", 0),
            "best_version_full": getattr(subscribe, "best_version_full", 0),
            "current_priority": getattr(subscribe, "current_priority", 0),
            "episode_priority": getattr(subscribe, "episode_priority", None),
            "note": getattr(subscribe, "note", None),
            "start_episode": getattr(subscribe, "start_episode", 1),
            "total_episode": getattr(subscribe, "total_episode", None),
            "lack_episode": getattr(subscribe, "lack_episode", None),
        }
        base.update(updates)
        return SimpleNamespace(**base)

    def rollback_subscription_episodes(
        self,
        media_source: str,
        media_id: str,
        mtype: str = "电视剧",
        season: int | None = None,
        episodes: list[int] | tuple[int, ...] = (),
        restore_priorities: dict[int, int] | None = None,
    ) -> bool:
        """Roll back rejected truncated clip progress in active MP V3 subscriptions, preserving healthy library baselines."""
        if not media_source or not media_id:
            return False
        rejected_eps = sorted({int(ep) for ep in (episodes or ()) if isinstance(ep, int) and ep > 0})
        if mtype == "电视剧" and (season is None or not rejected_eps):
            return False
        restore_map = {
            int(k): int(v)
            for k, v in (restore_priorities or {}).items()
            if str(k).isdigit() and isinstance(v, (int, float)) and not isinstance(v, bool) and int(v) > 0
        }
        try:
            import inspect
            from app.application.subscription.mutation import SubscriptionActor
            from app.application.subscription.priority import (
                get_episode_priority,
                prepare_subscribe_progress_fields,
            )
            from app.chain.subscribe import SubscribeChain
            from app.schemas.types import MediaSource, MediaType
            from app.sdk.logging import logger
            from app.sdk.queries import list_subscriptions

            src_norm = str(media_source).strip().casefold()
            src_enum = MediaSource.TMDB if src_norm in ("tmdb", "tmdbid", "themoviedb") else (
                MediaSource.Douban if src_norm in ("douban", "doubanid") else src_norm
            )
            filters = {
                "media_source": src_enum,
                "media_id": str(media_id).strip(),
                "states": ("N", "R", "P"),
            }
            if mtype == "电视剧":
                filters["media_types"] = (MediaType.TV,)
                filters["season"] = int(season)
            else:
                filters["media_types"] = (MediaType.MOVIE,)

            page = list_subscriptions(filters, {"page": 1, "count": 50})
            rows = list(getattr(page, "items", None) or ())
            if not rows:
                return False

            subscribe_chain = SubscribeChain()
            actor = SubscriptionActor("SymediaBatchBridge", True)
            updated_any = False

            def _build_payload(current):
                if getattr(current, "state", "R") not in ("N", "R", "P"):
                    return {}
                if getattr(current, "episode_group", None):
                    return {}
                if mtype == "电影":
                    if not getattr(current, "best_version", False):
                        return {}
                    cur_prio = int(getattr(current, "current_priority", None) or 0)
                    target_prio = int(restore_map.get(0) or 0)
                    if cur_prio > target_prio:
                        return {"current_priority": target_prio}
                    return {}

                total_ep = int(getattr(current, "total_episode", None) or 0)
                start_ep = int(getattr(current, "start_episode", None) or 1)
                if start_ep <= 0:
                    start_ep = 1
                scoped_eps = [
                    ep for ep in rejected_eps
                    if ep >= start_ep and (total_ep <= 0 or ep <= total_ep)
                ]
                if not scoped_eps:
                    return {}
                existing_note = [int(item) for item in (getattr(current, "note", None) or ()) if str(item).isdigit()]
                ep_prio = dict(get_episode_priority(current) or {})
                best_ver = bool(getattr(current, "best_version", False))
                full_wash = bool(getattr(current, "best_version_full", False))

                if best_ver and not full_wash:
                    note_set = set(existing_note)
                    changed = False
                    for ep in scoped_eps:
                        key = str(ep)
                        target_prio = int(restore_map.get(ep) or 0)
                        old_present = key in ep_prio
                        old_val = int(ep_prio.get(key) or 0)
                        if target_prio > 0:
                            # Library already has a healthy episode: restore its priority and keep note intact.
                            if not old_present or old_val > target_prio:
                                ep_prio[key] = target_prio
                                changed = True
                            if ep not in note_set:
                                note_set.add(ep)
                                changed = True
                        else:
                            # Write explicit 0 even when ep_prio was empty so progress cannot inherit stale current_priority.
                            if not old_present or old_val != 0:
                                ep_prio[key] = 0
                                changed = True
                            if ep in note_set:
                                note_set.discard(ep)
                                changed = True
                    new_note = sorted(note_set)
                    if not changed and new_note == sorted(existing_note):
                        return {}
                    cloned = self._clone_subscribe_snapshot(current, note=new_note, episode_priority=ep_prio)
                    progress = prepare_subscribe_progress_fields(cloned)
                    return {"note": new_note, "episode_priority": ep_prio, **progress}

                remove_from_note = {ep for ep in scoped_eps if not restore_map.get(ep)}
                new_note = [ep for ep in existing_note if ep not in remove_from_note]
                changed = new_note != existing_note
                for ep in scoped_eps:
                    key = str(ep)
                    target_prio = int(restore_map.get(ep) or 0)
                    if target_prio > 0:
                        if int(ep_prio.get(key) or 0) > target_prio:
                            ep_prio[key] = target_prio
                            changed = True
                    elif key in ep_prio:
                        ep_prio.pop(key, None)
                        changed = True
                removed_cnt = len(set(existing_note) - set(new_note))
                prev_lack = int(getattr(current, "lack_episode", None) or 0)
                new_lack = prev_lack + removed_cnt
                if total_ep >= start_ep > 0:
                    new_lack = min(total_ep - start_ep + 1, new_lack)
                if best_ver and full_wash:
                    cur_prio = int(getattr(current, "current_priority", None) or 0)
                    target_full_prio = min((restore_map.get(ep, 0) for ep in scoped_eps), default=0)
                    if cur_prio > target_full_prio:
                        changed = True
                    if not changed:
                        return {}
                    return {
                        "note": new_note,
                        "episode_priority": ep_prio,
                        "current_priority": min(cur_prio, target_full_prio),
                        "lack_episode": new_lack,
                    }
                if not changed:
                    return {}
                return {"note": new_note, "episode_priority": ep_prio, "lack_episode": new_lack}

            for row in rows:
                res = None
                with subscribe_chain.sync_subscription_mutation_scope() as command:
                    live_row = None
                    getter = getattr(command, "get_accessible", None)
                    if callable(getter):
                        live_row = getter(row.id, actor)
                    elif hasattr(subscribe_chain, "subscription_repository"):
                        live_row = subscribe_chain.subscription_repository.get(row.id)
                    if live_row is None:
                        continue
                    initial_payload = _build_payload(live_row)
                    if not initial_payload:
                        continue
                    update_kwargs = {"existing": live_row, "scene": "115秒传助手异常短片回退"}
                    try:
                        if "rebase" in inspect.signature(command.update).parameters:
                            update_kwargs["rebase"] = _build_payload
                    except (TypeError, ValueError):
                        pass
                    res = command.update(row.id, initial_payload, actor, **update_kwargs)
                if res:
                    updated_any = True
                    logger.warning(
                        f"115秒传助手：检测到异常短片残片，已自动回退订阅 #{row.id} "
                        f"({media_source}:{media_id}"
                        + (f" S{int(season):02d} E{rejected_eps}" if mtype == "电视剧" else "")
                        + ")"
                    )
            return updated_any
        except Exception as err:
            try:
                from app.sdk.logging import logger

                logger.warning(
                    f"115秒传助手：异常短片回退订阅失败 ({media_source}:{media_id}, {type(err).__name__})"
                )
            except Exception:
                pass
            return False

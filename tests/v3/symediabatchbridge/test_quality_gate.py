"""End-to-end tests for SymediaBatchBridge 2.1.0 monotonic anti-downgrade quality gate."""

import re
from hashlib import sha1
import os
from pathlib import Path, PurePosixPath
from threading import Event
import time


def _write_media(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _write_strm(path: Path, target: str, *, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(target + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _score_by_tags(filename: str, _media_context: dict) -> int:
    # Mirror MPHost's BluRay H.265->x265 and untagged 4K UHD Remux->HDR normalization
    from app.plugins.symediabatchbridge.quality_gate import normalize_media_stem_for_rules

    upper = normalize_media_stem_for_rules(filename).upper()
    has = lambda tok: bool(re.search(rf"(?<![A-Z0-9]){tok}(?![A-Z0-9])", upper))
    if has("REMUX"):
        if has("DOVI") or has("DV") or has("HDR") or has("HDR10"):
            return 96
        return 61
    if has("DV") or has("DOVI"):
        return 94
    if has("HDR10") or has("HDR"):
        return 91
    if has("X265") or has("H\\.265"):
        return 80
    if has("1080P"):
        return 70
    return 50


def _run_until_settled(engine, store, job_id: str, max_ticks: int = 4) -> dict:
    for _ in range(max_ticks):
        job = store.get(job_id)
        if job["state"] in ("handed_off", "cancelled", "review"):
            return job
        engine.process(job)
    return store.get(job_id)


class FakeCloud:
    """In-memory CD2 POSIX hierarchy supporting files, dirs, trees, and moves."""

    def __init__(self, initial_dirs=("/115/Symedia待归档", "/115/MP暂存")):
        self.dirs = {}
        self.files = {}
        self._next_id = 100
        for path in initial_dirs:
            self.ensure_directory(path)

    def _new_id(self) -> str:
        self._next_id += 1
        return str(self._next_id)

    def ensure_directory(self, path: str) -> str:
        parts = PurePosixPath(path).parts
        cur = parts[0]
        for part in parts[1:]:
            cur = str(PurePosixPath(cur) / part)
            if cur not in self.dirs:
                self.dirs[cur] = self._new_id()
        return self.dirs.get(path, self._new_id())

    def require_inbox(self, path: str):
        if path not in self.dirs:
            raise AssertionError(f"Missing inbox: {path}")

    def exists(self, path: str) -> bool:
        return path in self.dirs or path in self.files

    def directory_id(self, path: str) -> str:
        return self.dirs.get(path, "")

    def file_at(self, path: str):
        return self.files.get(path)

    def put_file(self, cloud_path: str, payload: bytes):
        parent = str(PurePosixPath(cloud_path).parent)
        self.ensure_directory(parent)
        digest = sha1(payload).hexdigest()
        fid = self._new_id()
        self.files[cloud_path] = {"size": len(payload), "sha1": digest, "id": fid}
        return {"size": len(payload), "fileid": fid}

    def tree(self, path: str) -> dict:
        prefix = path.rstrip("/") + "/"
        return {
            k[len(prefix):]: v
            for k, v in self.files.items()
            if k.startswith(prefix)
        }

    def move_directory(self, source: str, destination_parent: str) -> bool:
        self.ensure_directory(destination_parent)
        name = PurePosixPath(source).name
        target = str(PurePosixPath(destination_parent) / name)
        if source in self.files:
            self.files[target] = self.files.pop(source)
            return True
        if source not in self.dirs:
            return False
        prefix = source.rstrip("/") + "/"
        for d in sorted(list(self.dirs)):
            if d == source:
                self.dirs[target] = self.dirs.pop(d)
            elif d.startswith(prefix):
                rel = d[len(prefix):]
                self.dirs[str(PurePosixPath(target) / rel)] = self.dirs.pop(d)
        for f in sorted(list(self.files)):
            if f.startswith(prefix):
                rel = f[len(prefix):]
                self.files[str(PurePosixPath(target) / rel)] = self.files.pop(f)
        return True


class FakeHost:
    def __init__(self, strm_roots, candidates_fn, *, origin_ts=None, score_fn=_score_by_tags,
                 cloud: FakeCloud | None = None, instant_hits=True, on_hash_or_upload=None):
        self.strm_roots = strm_roots
        self._candidates_fn = candidates_fn
        self._origin_ts = origin_ts
        self._score_fn = score_fn
        self.cloud = cloud
        self.instant_hits = instant_hits
        self.upload_calls = 0
        self.on_upload = on_hash_or_upload
        self.transfers = None

    def collect(self, job):
        items = self._candidates_fn(job)
        if not job.get("media") and items:
            job["media"] = dict(items[0].get("media") or {})
        job["owned_candidates"] = items
        return items

    def download_origin_timestamp(self, job) -> float:
        return float(self._origin_ts if self._origin_ts is not None else job.get("created") or time.time())

    def score_media_candidate(self, filename: str, media_context: dict) -> int:
        return self._score_fn(filename, media_context)

    def try_instant(self, entry, remote_file, stop):
        self.upload_calls += 1
        if callable(self.on_upload):
            self.on_upload(entry, remote_file)
        if not self.instant_hits:
            return None
        payload = Path(entry["local"]).read_bytes()
        cd2_file = "/115" + remote_file if not remote_file.startswith("/115") else remote_file
        receipt = self.cloud.put_file(cd2_file, payload)
        return {"size": receipt["size"], "fileid": receipt["fileid"], "method": "instant"}


def test_t1_slow_tail_inferior_blocked_pre_upload_and_preserves_seeding_source(modules, config_values, tmp_path):
    config_values["cleanup_local"] = True
    config = modules.domain.Config.parse(config_values)
    store = modules.store.Store(tmp_path / "data")
    strm_root = tmp_path / "strm"
    _write_strm(
        strm_root / "Movies/欧美电影/黑衣人3 (2012) {tmdb-41154}/黑衣人3 (2012) - 2160p.Ultra HD BluRay.Remux.x265-DQWeb.strm",
        "/remote/cloud/115/media/Movies/欧美电影/黑衣人3 (2012) {tmdb-41154}/黑衣人3.mkv",
        mtime=time.time() - 86400,
    )

    seed_src = _write_media(tmp_path / "downloads/MIB3.2160p.x265-PTH.mkv", b"slow-tail-video-bytes")
    organized = Path(config.local_root) / "电影/欧美电影/黑衣人3 (2012) {tmdb-41154}/黑衣人3 (2012) - 2160p.x265-PTH.mkv"
    organized.parent.mkdir(parents=True, exist_ok=True)
    os.link(seed_src, organized)

    cands = [{
        "local": str(organized),
        "source": str(seed_src),
        "history_id": 101,
        "media": {"title": "黑衣人3", "type": "电影", "media_source": "themoviedb", "media_id": "41154"},
    }]
    job = store.observe(
        instance="SymediaBatchBridge", download_hash="a" * 40, downloader="qbit",
        title="黑衣人3", history_id=101, routing=config.routing(), cleanup_local=True,
        media=cands[0]["media"], handoff_layout="work",
    )
    cloud = FakeCloud()
    host = FakeHost([strm_root], lambda _j: cands, cloud=cloud)
    engine = modules.engine.Engine(store, config, host, cloud, Event())
    engine.process(job)

    saved = store.get(job["id"])
    assert saved["state"] == "cancelled"
    assert saved["completion_basis"] == "superseded_by_library"
    assert host.upload_calls == 0
    assert saved["files"][0].get("sha1") is None
    assert "防止降级覆盖" in saved["message"]

    cleanup_jobs = store.cleanup_jobs()
    assert [j["id"] for j in cleanup_jobs] == [job["id"]]
    modules.cleanup.cleanup(store, saved, config, Event())
    assert not organized.exists()
    assert seed_src.exists()
    assert store.get(job["id"])["cleanup_done"] is True


def test_t2_instant_retry_inversion_caught_pre_handoff_and_quarantined(modules, config_values, tmp_path):
    config_values["cleanup_local"] = True
    config = modules.domain.Config.parse(config_values)
    store = modules.store.Store(tmp_path / "data")
    strm_root = tmp_path / "strm"
    (strm_root / "updatingshows/TvShows/国产剧").mkdir(parents=True)

    organized = Path(config.local_root) / "电视剧/国产剧/嫁金钗 (2026) {tmdb-300146}/Season 1/嫁金钗.2026.S01E28.2160p.WEB-DL.HDR.H.265-HHWEB.mkv"
    _write_media(organized, b"hdr-episode-bytes")
    cands = [{
        "local": str(organized),
        "history_id": 201,
        "media": {"title": "嫁金钗", "type": "电视剧", "category": "国产剧",
                  "seasons": "S01", "episodes": "E28", "media_source": "themoviedb", "media_id": "300146"},
    }]
    job = store.observe(
        instance="SymediaBatchBridge", download_hash="b" * 40, downloader="qbit",
        title="嫁金钗", history_id=201, routing=config.routing(), cleanup_local=True,
        media=cands[0]["media"], handoff_layout="work",
    )
    cloud = FakeCloud()
    later_dv = strm_root / "updatingshows/TvShows/国产剧/嫁金钗 (2026) {tmdb-300146}/Season 1/嫁金钗.2026.S01E28.2160p.WEB-DL.DV.H.265-CHDWEB.strm"

    def spawn_dv_after_upload(_entry, _remote):
        _write_strm(later_dv, "/remote/cloud/115/media/updatingshows/TvShows/国产剧/嫁金钗.mkv", mtime=time.time())

    host = FakeHost([strm_root], lambda _j: cands, cloud=cloud, instant_hits=True, on_hash_or_upload=spawn_dv_after_upload)
    engine = modules.engine.Engine(store, config, host, cloud, Event())
    engine.process(job)

    saved = store.get(job["id"])
    assert saved["state"] == "cancelled"
    assert saved["completion_basis"] == "superseded_by_library"
    assert host.upload_calls == 1
    assert not cloud.exists("/115/Symedia待归档/嫁金钗 (2026) {tmdb-300146}")
    assert not cloud.exists(f"/115/MP暂存/{job['id']}")
    assert cloud.exists(f"/115/MP暂存/_防降级已拦截/整批/{job['id']}")

    modules.cleanup.cleanup(store, saved, config, Event())
    assert not organized.exists()
    assert store.get(job["id"])["cleanup_done"] is True


def test_t3_equal_score_monotonic_timestamp_and_t4_upgrade_allowed(modules, config_values, tmp_path):
    config = modules.domain.Config.parse(config_values)
    store = modules.store.Store(tmp_path / "data")
    strm_root = tmp_path / "strm"
    now = time.time()
    _write_strm(
        strm_root / "TvShows/国产剧/Show (2026) {tmdb-501}/Season 1/Show.2026.S01E01.2160p.WEB-DL.DV.H.265-HHWEB.strm",
        "/remote/cloud/115/media/TvShows/国产剧/Show.mkv",
        mtime=now - 100,
    )

    # Same score (DV 94 == DV 94), grabbed earlier (origin = now - 500 < mtime): BLOCKED
    old_org = _write_media(
        Path(config.local_root) / "电视剧/国产剧/Show (2026) {tmdb-501}/Season 1/Show.2026.S01E01.2160p.WEB-DL.DV.H.265-ADWeb.mkv",
        b"older-equal-tier",
    )
    old_cands = [{"local": str(old_org), "history_id": 301,
                  "media": {"title": "Show", "type": "电视剧", "category": "国产剧", "media_source": "themoviedb", "media_id": "501"}}]
    old_job = store.observe(
        instance="SymediaBatchBridge", download_hash="c" * 40, downloader="qbit",
        title="Show", history_id=301, routing=config.routing(), cleanup_local=False,
        media=old_cands[0]["media"], handoff_layout="work",
    )
    cloud = FakeCloud()
    host_old = FakeHost([strm_root], lambda _j: old_cands, origin_ts=now - 500, cloud=cloud)
    modules.engine.Engine(store, config, host_old, cloud, Event()).process(old_job)
    assert store.get(old_job["id"])["state"] == "cancelled"

    # Same score (DV 94 == DV 94), grabbed AFTER current strm (origin = now > mtime): ALLOWED
    new_org = _write_media(
        Path(config.local_root) / "电视剧/国产剧/Show (2026) {tmdb-501}/Season 1/Show.2026.S01E01.2160p.WEB-DL.DV.H.265-HHWEB.mkv",
        b"newer-equal-tier",
    )
    new_cands = [{"local": str(new_org), "history_id": 302,
                  "media": {"title": "Show", "type": "电视剧", "category": "国产剧", "media_source": "themoviedb", "media_id": "501"}}]
    new_job = store.observe(
        instance="SymediaBatchBridge", download_hash="d" * 40, downloader="qbit",
        title="Show", history_id=302, routing=config.routing(), cleanup_local=False,
        media=new_cands[0]["media"], handoff_layout="work",
    )
    host_new = FakeHost([strm_root], lambda _j: new_cands, origin_ts=now, cloud=cloud)
    saved_new = _run_until_settled(modules.engine.Engine(store, config, host_new, cloud, Event()), store, new_job["id"])
    assert saved_new["state"] == "handed_off"
    assert cloud.exists("/115/Symedia待归档/Show (2026) {tmdb-501}/Season 1/Show.2026.S01E01.2160p.WEB-DL.DV.H.265-HHWEB.mkv")

    # T4: Higher score (Remux.DV 96 > DV 94) ALLOWED even with earlier grab timestamp
    up_org = _write_media(
        Path(config.local_root) / "电视剧/国产剧/Show2 (2026) {tmdb-502}/Season 1/Show2.2026.S01E01.2160p.BluRay.Remux.DV-CHDBits.mkv",
        b"upgrade-remux",
    )
    _write_strm(
        strm_root / "TvShows/国产剧/Show2 (2026) {tmdb-502}/Season 1/Show2.2026.S01E01.2160p.WEB-DL.DV-HHWEB.strm",
        "/remote/cloud/115/media/TvShows/国产剧/Show2.mkv",
        mtime=now,
    )
    up_cands = [{"local": str(up_org), "history_id": 303,
                 "media": {"title": "Show2", "type": "电视剧", "category": "国产剧", "media_source": "themoviedb", "media_id": "502"}}]
    up_job = store.observe(
        instance="SymediaBatchBridge", download_hash="e" * 40, downloader="qbit",
        title="Show2", history_id=303, routing=config.routing(), cleanup_local=False,
        media=up_cands[0]["media"], handoff_layout="work",
    )
    host_up = FakeHost([strm_root], lambda _j: up_cands, origin_ts=now - 900, cloud=cloud)
    saved_up = _run_until_settled(modules.engine.Engine(store, config, host_up, cloud, Event()), store, up_job["id"])
    assert saved_up["state"] == "handed_off"


def test_t5_partial_multi_episode_prunes_pre_upload_and_pre_handoff(modules, config_values, tmp_path):
    config_values["cleanup_local"] = True
    config = modules.domain.Config.parse(config_values)
    store = modules.store.Store(tmp_path / "data")
    strm_root = tmp_path / "strm"
    _write_strm(
        strm_root / "TvShows/国产剧/Pack (2026) {tmdb-601}/Season 1/Pack.S01E01.2160p.WEB-DL.DV-HHWEB.strm",
        "/remote/cloud/115/media/TvShows/国产剧/Pack.E01.mkv",
        mtime=time.time() - 50,
    )

    e1 = _write_media(Path(config.local_root) / "电视剧/国产剧/Pack (2026) {tmdb-601}/Season 1/Pack.S01E01.2160p.WEB-DL.HDR-HHWEB.mkv", b"e1-hdr")
    s1 = _write_media(Path(config.local_root) / "电视剧/国产剧/Pack (2026) {tmdb-601}/Season 1/Pack.S01E01.2160p.WEB-DL.HDR-HHWEB.chs.srt", b"s1")
    e2 = _write_media(Path(config.local_root) / "电视剧/国产剧/Pack (2026) {tmdb-601}/Season 1/Pack.S01E02.2160p.WEB-DL.HDR-HHWEB.mkv", b"e2-hdr")
    s2 = _write_media(Path(config.local_root) / "电视剧/国产剧/Pack (2026) {tmdb-601}/Season 1/Pack.S01E02.2160p.WEB-DL.HDR-HHWEB.chs.srt", b"s2")

    m_e1 = {"title": "Pack", "type": "电视剧", "seasons": "1", "episodes": "1", "media_source": "themoviedb", "media_id": "601"}
    m_e2 = {"title": "Pack", "type": "电视剧", "seasons": "1", "episodes": "2", "media_source": "themoviedb", "media_id": "601"}
    cands = [
        {"local": str(e1), "history_id": 401, "media": m_e1},
        {"local": str(s1), "history_id": 401, "media": m_e1},
        {"local": str(e2), "history_id": 402, "media": m_e2},
        {"local": str(s2), "history_id": 402, "media": m_e2},
    ]
    job = store.observe(
        instance="SymediaBatchBridge", download_hash="f" * 40, downloader="qbit",
        title="Pack", history_id=401, routing=config.routing(), cleanup_local=True,
        media=m_e1, handoff_layout="work",
    )
    cloud = FakeCloud()
    host = FakeHost([strm_root], lambda _j: list(_j.get("owned_candidates") or cands), cloud=cloud)
    saved = _run_until_settled(modules.engine.Engine(store, config, host, cloud, Event()), store, job["id"])
    assert saved["state"] == "handed_off"
    assert len(saved["files"]) == 2
    assert {Path(f["local"]).name for f in saved["files"]} == {e2.name, s2.name}
    assert {Path(f["local"]).name for f in saved["superseded_files"]} == {e1.name, s1.name}
    # Replayed late event for pruned E01 must NOT re-append to owned_candidates
    assert modules.ownership.append_transfer(saved, config, {"local": str(e1), "media": m_e1}) is False

    # Cleanup removes BOTH E02 (handed off) and E01+S01 (superseded)
    modules.cleanup.cleanup(store, saved, config, Event())
    assert not any(p.exists() for p in (e1, s1, e2, s2))

    # Partial cloud isolation at Checkpoint 2 when E03 was uploaded before DV arrived during wait
    _write_strm(
        strm_root / "TvShows/国产剧/Pack2 (2026) {tmdb-602}/Season 1/Pack2.S01E03.2160p.WEB-DL.DV-HHWEB.strm",
        "/remote/cloud/115/media/TvShows/国产剧/Pack2.E03.mkv",
        mtime=time.time(),
    )
    # Remove DV initially, put it in only after E03 uploads
    (strm_root / "TvShows/国产剧/Pack2 (2026) {tmdb-602}/Season 1/Pack2.S01E03.2160p.WEB-DL.DV-HHWEB.strm").unlink()
    e3 = _write_media(Path(config.local_root) / "电视剧/国产剧/Pack2 (2026) {tmdb-602}/Season 1/Pack2.S01E03.2160p.WEB-DL.HDR-HHWEB.mkv", b"e3-hdr")
    e4 = _write_media(Path(config.local_root) / "电视剧/国产剧/Pack2 (2026) {tmdb-602}/Season 1/Pack2.S01E04.2160p.WEB-DL.HDR-HHWEB.mkv", b"e4-hdr")
    m_e3 = {"title": "Pack2", "type": "电视剧", "seasons": "1", "episodes": "3", "media_source": "themoviedb", "media_id": "602"}
    m_e4 = {"title": "Pack2", "type": "电视剧", "seasons": "1", "episodes": "4", "media_source": "themoviedb", "media_id": "602"}
    cands2 = [{"local": str(e3), "history_id": 403, "media": m_e3}, {"local": str(e4), "history_id": 404, "media": m_e4}]
    job2 = store.observe(
        instance="SymediaBatchBridge", download_hash="1" * 40, downloader="qbit",
        title="Pack2", history_id=403, routing=config.routing(), cleanup_local=False,
        media=m_e3, handoff_layout="work",
    )

    def spawn_e3_dv(entry, _remote):
        if Path(entry["local"]).name == e3.name:
            _write_strm(
                strm_root / "TvShows/国产剧/Pack2 (2026) {tmdb-602}/Season 1/Pack2.S01E03.2160p.WEB-DL.DV-HHWEB.strm",
                "/remote/cloud/115/media/TvShows/国产剧/Pack2.E03.mkv",
                mtime=time.time(),
            )

    host2 = FakeHost([strm_root], lambda _j: list(_j.get("owned_candidates") or cands2), cloud=cloud, on_hash_or_upload=spawn_e3_dv)
    saved2 = _run_until_settled(modules.engine.Engine(store, config, host2, cloud, Event()), store, job2["id"])
    assert saved2["state"] == "handed_off"
    assert [Path(f["local"]).name for f in saved2["files"]] == [e4.name]
    assert not cloud.exists("/115/Symedia待归档/Pack2 (2026) {tmdb-602}/Season 1/" + e3.name)
    assert cloud.exists("/115/Symedia待归档/Pack2 (2026) {tmdb-602}/Season 1/" + e4.name)
    assert cloud.exists(f"/115/MP暂存/_防降级已拦截/分集/{job2['id']}/电视剧/国产剧/Pack2 (2026) {{tmdb-602}}/Season 1/{e3.name}")


def test_t6_dangling_strm_does_not_block_and_t7_tupei_isolation(modules, config_values, tmp_path):
    strm_root = tmp_path / "strm"
    cloudnas_media = tmp_path / "cloudnas/115/media"
    (cloudnas_media / "Movies/华语电影/Dangling (2025) {tmdb-701}").mkdir(parents=True)
    # Backing .mkv is missing on local CloudNAS mount -> dangling .strm!
    _write_strm(
        strm_root / "Movies/华语电影/Dangling (2025) {tmdb-701}/Dangling.2160p.BluRay.Remux.DV.strm",
        str(cloudnas_media / "Movies/华语电影/Dangling (2025) {tmdb-701}/Dangling.mkv"),
        mtime=time.time(),
    )

    config = modules.domain.Config.parse(config_values)
    store = modules.store.Store(tmp_path / "data")
    org = _write_media(Path(config.local_root) / "电影/华语电影/Dangling (2025) {tmdb-701}/Dangling.1080p.mkv", b"valid-file")
    cands = [{"local": str(org), "history_id": 501,
              "media": {"title": "Dangling", "type": "电影", "media_source": "themoviedb", "media_id": "701"}}]
    job = store.observe(
        instance="SymediaBatchBridge", download_hash="2" * 40, downloader="qbit",
        title="Dangling", history_id=501, routing=config.routing(), cleanup_local=False,
        media=cands[0]["media"], handoff_layout="work",
    )
    cloud = FakeCloud()
    host = FakeHost([strm_root], lambda _j: cands, cloud=cloud)
    saved_dangling = _run_until_settled(modules.engine.Engine(store, config, host, cloud, Event()), store, job["id"])
    assert saved_dangling["state"] == "handed_off"

    # T7a: Tupei route is NOT blocked by main library DV STRM
    _write_strm(
        strm_root / "Movies/华语电影/Work (2026) {tmdb-801}/Work.2160p.WEB-DL.DV-HHWEB.strm",
        "/remote/only/115/media/Movies/Work.mkv",
        mtime=time.time(),
    )
    tupei_root = tmp_path / "tupei_local"
    tupei_cfg = modules.domain.Config.parse({
        **config_values,
        "local_root": str(tupei_root),
        "inbox": "/115/transfer/tupei",
    })
    tupei_file = _write_media(tupei_root / "电影/华语电影/Work (2026) {tmdb-801}/Work.1080p.mkv", b"tupei-copy")
    tupei_cands = [{"local": str(tupei_file), "history_id": 502,
                    "media": {"title": "Work", "type": "电影", "media_source": "themoviedb", "media_id": "801"}}]
    tupei_job = store.observe(
        instance="SymediaBatchBridge", download_hash="3" * 40, downloader="qbit",
        title="Work", history_id=502, routing=tupei_cfg.routing(), route_name="涂佩", cleanup_local=False,
        media=tupei_cands[0]["media"], handoff_layout="work",
    )
    cloud2 = FakeCloud(initial_dirs=("/115/transfer/tupei", "/115/MP暂存"))
    host_tupei = FakeHost([strm_root], lambda _j: tupei_cands, cloud=cloud2)
    saved_tupei = _run_until_settled(modules.engine.Engine(store, tupei_cfg, host_tupei, cloud2, Event()), store, tupei_job["id"])
    assert saved_tupei["state"] == "handed_off"

    # T7b: Tupei IS blocked when strm/tupei itself holds a higher version
    _write_strm(
        strm_root / "tupei/Movies/华语电影/Work (2026) {tmdb-801}/Work.2160p.WEB-DL.DV-HHWEB.strm",
        "/remote/only/115/media/tupei/Work.mkv",
        mtime=time.time(),
    )
    tupei_job2 = store.observe(
        instance="SymediaBatchBridge", download_hash="4" * 40, downloader="qbit",
        title="Work", history_id=503, routing=tupei_cfg.routing(), route_name="涂佩", cleanup_local=False,
        media=tupei_cands[0]["media"], handoff_layout="work",
    )
    modules.engine.Engine(store, tupei_cfg, host_tupei, cloud2, Event()).process(tupei_job2)
    assert store.get(tupei_job2["id"])["state"] == "cancelled"

    # T7c: Filename normalization parity
    norm = modules.quality_gate.normalize_media_stem_for_rules
    assert norm("Reacher.2022.S01E01.2160p.UHD.BluRay.Remux-Framestor.mkv") == "Reacher.2022.S01E01.2160p.UHD.BluRay.Remux.HDR-Framestor"
    assert norm("Movie.2024.2160p.BluRay.H.265.TrueHD-Group.strm") == "Movie.2024.2160p.BluRay.x265.TrueHD-Group"


def test_t8_crash_recovery_partial_then_full_and_deferred_subtitle(modules, config_values, tmp_path):
    config_values["cleanup_local"] = True
    config = modules.domain.Config.parse(config_values)
    store = modules.store.Store(tmp_path / "data")
    strm_root = tmp_path / "strm"
    (strm_root / "TvShows/国产剧").mkdir(parents=True)

    # 8a: Mid-partial-quarantine crash/Awaiting persists narrowed manifest before move
    e1 = _write_media(Path(config.local_root) / "电视剧/国产剧/Crash (2026) {tmdb-901}/Season 1/Crash.S01E01.2160p.WEB-DL.HDR-HHWEB.mkv", b"c1")
    e2 = _write_media(Path(config.local_root) / "电视剧/国产剧/Crash (2026) {tmdb-901}/Season 1/Crash.S01E02.2160p.WEB-DL.HDR-HHWEB.mkv", b"c2")
    e3 = _write_media(Path(config.local_root) / "电视剧/国产剧/Crash (2026) {tmdb-901}/Season 1/Crash.S01E03.2160p.WEB-DL.HDR-HHWEB.mkv", b"c3")
    cands = [
        {"local": str(e) , "history_id": 600 + i,
         "media": {"title": "Crash", "type": "电视剧", "seasons": "1", "episodes": str(i),
                   "media_source": "themoviedb", "media_id": "901"}}
        for i, e in enumerate((e1, e2, e3), 1)
    ]
    job = store.observe(
        instance="SymediaBatchBridge", download_hash="5" * 40, downloader="qbit",
        title="Crash", history_id=601, routing=config.routing(), cleanup_local=False,
        media=cands[0]["media"], handoff_layout="work",
    )

    class FlakyCloud(FakeCloud):
        def __init__(self, fail_substring=""):
            super().__init__()
            self.fail_substring = fail_substring

        def move_directory(self, source: str, destination_parent: str) -> bool:
            if self.fail_substring and self.fail_substring in source:
                return False
            return super().move_directory(source, destination_parent)

    cloud = FlakyCloud(fail_substring=e2.name)

    def spawn_dv_after_c3(entry, _remote):
        if Path(entry["local"]).name == e3.name:
            for ep in ("E01", "E02"):
                _write_strm(
                    strm_root / f"TvShows/国产剧/Crash (2026) {{tmdb-901}}/Season 1/Crash.S01{ep}.2160p.WEB-DL.DV-HHWEB.strm",
                    f"/remote/115/media/Crash.{ep}.mkv",
                    mtime=time.time(),
                )

    host = FakeHost([strm_root], lambda _j: list(_j.get("owned_candidates") or cands),
                    cloud=cloud, on_hash_or_upload=spawn_dv_after_c3)
    engine = modules.engine.Engine(store, config, host, cloud, Event())
    engine.process(job)

    mid = store.get(job["id"])
    # DB already committed narrowed manifest and quarantine_pending on E02 before Awaiting
    assert mid["state"] == "waiting"
    assert [Path(f["local"]).name for f in mid["files"]] == [e3.name]
    pending_names = {Path(s["local"]).name: bool(s.get("quarantine_pending")) for s in mid["superseded_files"]}
    assert pending_names == {e1.name: False, e2.name: True}
    assert host.upload_calls == 3

    # Clear fault -> next ticks must NOT re-upload E01/E02; finishes quarantining E02 and hands off E03
    cloud.fail_substring = ""
    saved = _run_until_settled(engine, store, job["id"])
    assert saved["state"] == "handed_off"
    assert host.upload_calls == 3
    assert cloud.exists(f"/115/MP暂存/_防降级已拦截/分集/{job['id']}/电视剧/国产剧/Crash (2026) {{tmdb-901}}/Season 1/{e2.name}")
    assert cloud.exists(f"/115/Symedia待归档/Crash (2026) {{tmdb-901}}/Season 1/{e3.name}")

    # 8b: Partial quarantine followed by Full quarantine has zero path collision
    b1 = _write_media(Path(config.local_root) / "电视剧/国产剧/Dual (2026) {tmdb-902}/Season 1/Dual.S01E01.2160p.WEB-DL.HDR-HHWEB.mkv", b"d1")
    b2 = _write_media(Path(config.local_root) / "电视剧/国产剧/Dual (2026) {tmdb-902}/Season 1/Dual.S01E02.2160p.WEB-DL.HDR-HHWEB.mkv", b"d2")
    cands_b = [
        {"local": str(b1), "history_id": 611, "media": {"title": "Dual", "type": "电视剧", "seasons": "1", "episodes": "1", "media_source": "themoviedb", "media_id": "902"}},
        {"local": str(b2), "history_id": 612, "media": {"title": "Dual", "type": "电视剧", "seasons": "1", "episodes": "2", "media_source": "themoviedb", "media_id": "902"}},
    ]
    job_b = store.observe(
        instance="SymediaBatchBridge", download_hash="6" * 40, downloader="qbit",
        title="Dual", history_id=611, routing=config.routing(), cleanup_local=False,
        media=cands_b[0]["media"], handoff_layout="work",
    )
    cloud_b = FakeCloud()

    def spawn_e01_then_pause(entry, _remote):
        if Path(entry["local"]).name == b2.name:
            _write_strm(
                strm_root / "TvShows/国产剧/Dual (2026) {tmdb-902}/Season 1/Dual.S01E01.2160p.WEB-DL.DV-HHWEB.strm",
                "/remote/115/media/Dual.E01.mkv",
                mtime=time.time(),
            )

    host_b = FakeHost([strm_root], lambda _j: list(_j.get("owned_candidates") or cands_b),
                      cloud=cloud_b, on_hash_or_upload=spawn_e01_then_pause)
    engine_b = modules.engine.Engine(store, config, host_b, cloud_b, Event())
    engine_b.process(job_b)
    assert store.get(job_b["id"])["state"] == "moving"
    # Before reconcile tick 2 completes, DV also arrives for E02 and forces reset/check or simulates partial->full:
    job_b_live = store.get(job_b["id"])
    job_b_live["move_requested"] = False
    job_b_live.pop("work_handoffs", None)
    store.save(job_b_live)
    _write_strm(
        strm_root / "TvShows/国产剧/Dual (2026) {tmdb-902}/Season 1/Dual.S01E02.2160p.WEB-DL.DV-HHWEB.strm",
        "/remote/115/media/Dual.E02.mkv",
        mtime=time.time(),
    )
    engine_b.process(store.get(job_b["id"]))
    done_b = store.get(job_b["id"])
    assert done_b["state"] == "cancelled"
    assert cloud_b.exists(f"/115/MP暂存/_防降级已拦截/整批/{job_b['id']}")
    assert cloud_b.exists(f"/115/MP暂存/_防降级已拦截/分集/{job_b['id']}/电视剧/国产剧/Dual (2026) {{tmdb-902}}/Season 1/{b1.name}")

    # 8c: Uploaded subtitle paired with un-uploaded superseded video at Checkpoint 1 + pre-deleted empty parent dir in cleanup
    d1 = _write_media(Path(config.local_root) / "电视剧/国产剧/SubDef (2026) {tmdb-903}/Season 1/SubDef.S01E01.2160p.WEB-DL.HDR-HHWEB.mkv", b"sd1")
    ds1 = _write_media(Path(config.local_root) / "电视剧/国产剧/SubDef (2026) {tmdb-903}/Season 1/SubDef.S01E01.2160p.WEB-DL.HDR-HHWEB.chs.srt", b"sub1")
    d2 = _write_media(Path(config.local_root) / "电视剧/国产剧/SubDef (2026) {tmdb-903}/Season 1/SubDef.S01E02.2160p.WEB-DL.HDR-HHWEB.mkv", b"sd2")
    _write_strm(
        strm_root / "TvShows/国产剧/SubDef (2026) {tmdb-903}/Season 1/SubDef.S01E01.2160p.WEB-DL.DV-HHWEB.strm",
        "/remote/115/media/SubDef.E01.mkv",
        mtime=time.time(),
    )
    rel_ds1 = config.relative(str(ds1))
    job_c = store.observe(
        instance="SymediaBatchBridge", download_hash="7" * 40, downloader="qbit",
        title="SubDef", history_id=621, routing=config.routing(), cleanup_local=True,
        media={"title": "SubDef", "type": "电视剧", "seasons": "1", "episodes": "1", "media_source": "themoviedb", "media_id": "903"},
        handoff_layout="work",
    )
    cloud_c = FakeCloud()
    sig_ds1 = modules.domain.file_signature(ds1)
    cloud_c.put_file(f"/115/MP暂存/{job_c['id']}/{rel_ds1}", b"sub1")
    # Simulate ds1 already hashed & uploaded in job_c['files'], while d1 and d2 are not uploaded yet
    job_c["files"] = [{
        "local": str(ds1), "relative": rel_ds1, "size": sig_ds1[0],
        "signature": sig_ds1, "sha1": sha1(b"sub1").hexdigest(),
        "uploaded": True, "receipt": {"size": sig_ds1[0], "fileid": "999", "method": "instant"},
    }]
    store.save(job_c)
    cands_c = [
        {"local": str(d1), "history_id": 621, "media": {"title": "SubDef", "type": "电视剧", "seasons": "1", "episodes": "1", "media_source": "themoviedb", "media_id": "903"}},
        {"local": str(ds1), "history_id": 621, "media": {"title": "SubDef", "type": "电视剧", "seasons": "1", "episodes": "1", "media_source": "themoviedb", "media_id": "903"}},
        {"local": str(d2), "history_id": 622, "media": {"title": "SubDef", "type": "电视剧", "seasons": "1", "episodes": "2", "media_source": "themoviedb", "media_id": "903"}},
    ]
    host_c = FakeHost([strm_root], lambda _j: list(_j.get("owned_candidates") or cands_c), cloud=cloud_c)
    done_c = _run_until_settled(modules.engine.Engine(store, config, host_c, cloud_c, Event()), store, job_c["id"])
    assert done_c["state"] == "handed_off"
    assert [Path(f["local"]).name for f in done_c["files"]] == [d2.name]
    assert host_c.upload_calls == 1  # Only d2 was uploaded; d1 skipped cleanly!
    assert not cloud_c.exists(f"/115/Symedia待归档/SubDef (2026) {{tmdb-903}}/Season 1/{ds1.name}")
    assert cloud_c.exists(f"/115/MP暂存/_防降级已拦截/分集/{job_c['id']}/{rel_ds1}")

    # Pre-delete all files & empty parent dir before cleanup -> must complete cleanly without error
    for p in (d1, ds1, d2):
        p.unlink()
    d2.parent.rmdir()
    modules.cleanup.cleanup(store, done_c, config, Event())
    assert store.get(job_c["id"])["cleanup_done"] is True
    assert store.get(job_c["id"])["cleanup_error"] == ""


def test_t9_v211_namespace_isolation_category_propagation_fuse_resilience_and_multiep(modules, config_values, tmp_path, monkeypatch):
    qg = modules.quality_gate
    config = modules.domain.Config.parse(config_values)
    store = modules.store.Store(tmp_path / "data")
    strm_root = tmp_path / "strm"

    # 9a: WAL mode enabled on V3 Store
    import sqlite3
    with sqlite3.connect(store.path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)

    # 9b: Movie vs TV TMDB ID namespace collision (tmdb-1396: Movie vs TV)
    _write_strm(
        strm_root / "TvShows/欧美剧/绝命毒师 (2008) {tmdb-1396}/Season 1/绝命毒师.2008.S01E01.2160p.WEB-DL.DV-HHWEB.strm",
        "/remote/only/115/media/TvShows/bb.mkv",
        mtime=time.time(),
    )
    movie_org = _write_media(
        Path(config.local_root) / "电影/欧美电影/镜子 (1975) {tmdb-1396}/镜子.1975.1080p.WEB-DL-HHWEB.mkv",
        b"mirror-movie",
    )
    movie_cands = [{
        "local": str(movie_org),
        "history_id": 701,
        "media": {"title": "镜子", "type": "电影", "media_source": "themoviedb", "media_id": "1396"},
    }]
    job_m = store.observe(
        instance="SymediaBatchBridge", download_hash="8" * 40, downloader="qbit",
        title="镜子", history_id=701, routing=config.routing(), cleanup_local=False,
        media=movie_cands[0]["media"], handoff_layout="work",
    )
    cloud_m = FakeCloud()
    host_m = FakeHost([strm_root], lambda _j: movie_cands, cloud=cloud_m)
    done_m = _run_until_settled(modules.engine.Engine(store, config, host_m, cloud_m, Event()), store, job_m["id"])
    assert done_m["state"] == "handed_off"

    # 9c: Category propagation from matched work_dir when candidate/job/relative lack category
    _write_strm(
        strm_root / "TvShows/国产剧/无类剧 (2026) {tmdb-950}/Season 1/无类剧.2026.S01E01.2160p.WEB-DL.DV-HHWEB.strm",
        "/remote/only/115/media/TvShows/nocat.mkv",
        mtime=time.time(),
    )
    flat_org = _write_media(
        Path(config.local_root) / "无类剧 (2026) {tmdb-950}/Season 1/无类剧.2026.S01E01.1080p.WEB-DL-HHWEB.mkv",
        b"lower-ep",
    )
    seen_cats = []

    def category_requiring_scorer(filename: str, ctx: dict):
        seen_cats.append((filename, ctx.get("category")))
        if not ctx.get("category"):
            return None
        return _score_by_tags(filename, ctx)

    nocat_cands = [{
        "local": str(flat_org),
        "history_id": 702,
        "media": {"title": "无类剧", "type": "电视剧", "media_source": "themoviedb", "media_id": "950"},
    }]
    job_nc = store.observe(
        instance="SymediaBatchBridge", download_hash="9" * 40, downloader="qbit",
        title="无类剧", history_id=702, routing=config.routing(), cleanup_local=False,
        media=nocat_cands[0]["media"], handoff_layout="work",
    )
    host_nc = FakeHost([strm_root], lambda _j: nocat_cands, score_fn=category_requiring_scorer, cloud=FakeCloud())
    modules.engine.Engine(store, config, host_nc, host_nc.cloud, Event()).process(job_nc)
    assert store.get(job_nc["id"])["state"] == "cancelled"
    assert any(cat == "国产剧" and fn == flat_org.name for fn, cat in seen_cats)

    # 9d: strm_target_alive conservatively returns True on empty unmounted dir or FUSE OSError
    empty_mount = tmp_path / "empty_cloudnas/115/media"
    empty_mount.mkdir(parents=True)
    strm_empty = _write_strm(
        tmp_path / "s_empty.strm",
        str(empty_mount / "Movies/A/A.mkv"),
    )
    assert qg.strm_target_alive(strm_empty) is True

    populated_mount = tmp_path / "live_cloudnas/115/media"
    (populated_mount / "Movies").mkdir(parents=True)
    strm_oserr = _write_strm(
        tmp_path / "s_oserr.strm",
        str(populated_mount / "Movies/A.mkv"),
    )
    real_is_file = Path.is_file

    def flaky_is_file(self):
        if "live_cloudnas" in str(self):
            raise OSError("Transport endpoint is not connected")
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", flaky_is_file)
    assert qg.strm_target_alive(strm_oserr) is True
    monkeypatch.setattr(Path, "is_file", real_is_file)
    assert qg.strm_target_alive(strm_oserr) is False

    # 9e: Strict tight multi-episode parsing (including audio channels, decimals, chained hyphens, cross-season)
    assert qg._extract_season_episodes("老友记.1994.S10E17-18.1080p.WEB-DL-HHWEB.strm") == ([(10, 17), (10, 18)], False)
    assert qg._extract_season_episodes("Show.S01E12 - 2%.2160p.WEB-DL.strm") == ([(1, 12)], False)
    assert qg._extract_season_episodes("Show.S03E03 - 4-5-1.2160p.WEB-DL.strm") == ([(3, 3)], False)
    assert qg._extract_season_episodes("Show.S03E03-4-5-1.2160p.WEB-DL.strm") == ([(3, 3)], False)
    assert qg._extract_season_episodes("Show.S01E01-5.1.2160p.WEB-DL.strm") == ([(1, 1)], False)
    assert qg._extract_season_episodes("Show.S01E01-7.1.TrueHD.strm") == ([(1, 1)], False)
    assert qg._extract_season_episodes("Show.S01E01-60.fps.2160p.strm") == ([(1, 1)], False)
    assert qg._extract_season_episodes("Show.S01E01-10-bit.2160p.WEB-DL.strm") == ([(1, 1)], False)
    assert qg._extract_season_episodes("Show.S01E01-2026.2160p.WEB-DL.strm") == ([(1, 1)], False)
    assert qg._extract_season_episodes("Show.S01E24-S02E01.2160p.WEB-DL.strm") == ([(1, 24), (2, 1)], False)
    assert qg._extract_season_episodes("Show.S00E01-S01E01.2160p.WEB-DL.strm") == ([(1, 1)], True)

    # 9f: True-spec scoring preserves GeneralFilter rejections while never slamming clean non-official / group-less files
    assert qg.normalize_media_stem_for_rules("Bad.2026.2160p.WEB-DL-GarbageGroup.mkv.strm") == "Bad.2026.2160p.WEB-DL-GarbageGroup"

    # Bounded strm_root classification & URL / rsplit("/media/") strm_target_alive check
    tv_trap = tmp_path / "tv" / "root_strm"
    flat_movie = tv_trap / "纪录片" / "Solo (2025) {tmdb-977}"
    flat_movie.mkdir(parents=True)
    (flat_movie / "Solo.2025.2160p.strm").write_text("/remote/only/a.mkv")
    assert qg._classify_work_dir_media_type(flat_movie, roots=(tv_trap,)) == "电影"
    strm_url = _write_strm(tmp_path / "s_url.strm", "https://example.invalid/media/a.mkv")
    assert qg.strm_target_alive(strm_url) is True

    import sys
    import types
    from enum import Enum

    class FakeMediaType(Enum):
        MOVIE = "电影"
        TV = "电视剧"

    fake_rules_mod = types.ModuleType("app.application.rules")
    fake_rules_mod.RuleHelper = lambda: types.SimpleNamespace(get_rule_group_by_media=lambda media, group_names: list(group_names))
    monkeypatch.setitem(sys.modules, "app.application.rules", fake_rules_mod)
    monkeypatch.setattr(sys.modules["app.schemas.types"], "MediaType", FakeMediaType, raising=False)
    monkeypatch.setattr(sys.modules["app.sdk.media"], "TorrentInfo", lambda **kw: types.SimpleNamespace(pri_order=0, **kw), raising=False)
    mp_host = modules.host.MPHost(config, chain=object(), extensions=(".mkv", ".strm"))

    gf_blacklist = re.compile(
        r"(?:[-@]|\[|【)(?:SubsPlease|VARYG|BHYS|DBD|COLLECTiVE|SRVFI|HDSPad|DepWeb|Up[\s._\-]*to[\s._\-]*21°?C)(?=$|[\s\[\](){}【】@]|\.(?:mkv|mp4|ts)\b)"
        r"|(?<![A-Za-z0-9])(?:iPad|MiniBD|AV1|UPSCALE|720p)(?![A-Za-z0-9])",
        re.IGNORECASE,
    )

    def strict_filter(_groups, torrents, mediainfo=None):
        for t in torrents:
            if gf_blacklist.search(t.title):
                continue
            if "-HHWEB" in t.title or "-ADWeb" in t.title or "-CHDBits" in t.title:
                t.pri_order = 94
                return [t]
        return []

    fake_sc = types.SimpleNamespace(filter_torrents=strict_filter)
    monkeypatch.setattr(mp_host, "_scoring_context", lambda: (fake_sc, ["国产剧"]))
    assert mp_host.score_media_candidate("BadShow.2026.S01E01.2160p.WEB-DL.DV.H.265-HDSPad.mkv", {"type": "电视剧", "category": "国产剧"}) == 1
    assert mp_host.score_media_candidate("GoodShow.2026.S01E01.2160p.WEB-DL.DV.H.265.10-bit.strm", {"type": "电视剧", "category": "国产剧"}) == 94
    assert mp_host.score_media_candidate("GoodShow.2026.S01E01.2160p.WEB-DL.DV.H.265-COKEMV.strm", {"type": "电视剧", "category": "国产剧"}) == 94

    # 9g: Timezone-aware parsing of MP naive datetimes under settings.TZ
    import sys
    from types import SimpleNamespace
    old_tz = getattr(sys.modules["app.sdk.config"].settings, "TZ", None)
    sys.modules["app.sdk.config"].settings.TZ = "Asia/Shanghai"
    try:
        ts_naive = modules.host.MPHost._parse_mp_datetime("2026-12-08 20:00:00")
        ts_aware = modules.host.MPHost._parse_mp_datetime("2026-12-08T12:00:00Z")
        assert abs(ts_naive - ts_aware) < 1e-3
    finally:
        if old_tz is None:
            delattr(sys.modules["app.sdk.config"].settings, "TZ")
        else:
            sys.modules["app.sdk.config"].settings.TZ = old_tz

    # 9h: Engine state-machine fixes (pending_isolation keeps 'isolating'; no phantom cloud_quarantine; _narrow_manifest keeps unhashed media_files)
    e_a = _write_media(Path(config.local_root) / "电视剧/国产剧/Narrow (2026) {tmdb-960}/Season 1/Narrow.S01E01.mkv", b"a")
    e_b = _write_media(Path(config.local_root) / "电视剧/国产剧/Narrow (2026) {tmdb-960}/Season 1/Narrow.S01E02.mkv", b"b")
    e_c = _write_media(Path(config.local_root) / "电视剧/国产剧/Narrow (2026) {tmdb-960}/Season 1/Narrow.S01E03.mkv", b"c")
    rel_a, rel_b, rel_c = config.relative(str(e_a)), config.relative(str(e_b)), config.relative(str(e_c))
    narrow_job = {
        "files": [{"local": str(e_a), "relative": rel_a}, {"local": str(e_b), "relative": rel_b}],
        "owned_candidates": [{"local": str(e_a)}, {"local": str(e_b)}, {"local": str(e_c)}],
        "media_files": [{"file": rel_a, "k": 1}, {"file": rel_b, "k": 2}, {"file": rel_c, "k": 3}],
    }
    modules.engine.Engine._narrow_manifest(narrow_job, {str(e_a)}, config)
    assert [m["file"] for m in narrow_job["media_files"]] == [rel_b, rel_c]

    # Full quarantine without existing cloud source must NOT fabricate cloud_quarantine; Awaiting during move keeps state='isolating'
    class FailMoveCloud(FakeCloud):
        def move_directory(self, source: str, destination_parent: str) -> bool:
            return False

    q_job = store.observe(
        instance="SymediaBatchBridge", download_hash="c" * 40, downloader="qbit",
        title="Iso", history_id=703, routing=config.routing(), cleanup_local=False,
        media={"title": "Iso", "type": "电影", "media_source": "themoviedb", "media_id": "961"},
        handoff_layout="work",
    )
    q_cloud = FailMoveCloud()
    src_batch = f"/115/MP暂存/{q_job['id']}"
    q_cloud.put_file(src_batch + "/x.mkv", b"x")
    q_job["files"] = [{"local": str(e_a), "relative": rel_a, "uploaded": True}]
    q_job["quarantining_batch"] = {"parent": "/115/MP暂存/_防降级已拦截/整批", "target": f"/115/MP暂存/_防降级已拦截/整批/{q_job['id']}", "details": [], "message": "m", "at": time.time()}
    q_job["state"] = "isolating"
    store.save(q_job)
    q_engine = modules.engine.Engine(store, config, FakeHost([strm_root], lambda _j: [], cloud=q_cloud), q_cloud, Event())
    q_engine.process(q_job)
    assert store.get(q_job["id"])["state"] == "isolating"

    # When source never existed on cloud and target doesn't exist, finish cancels without setting phantom cloud_quarantine
    q_job2 = store.observe(
        instance="SymediaBatchBridge", download_hash="d" * 40, downloader="qbit",
        title="Ghost", history_id=704, routing=config.routing(), cleanup_local=False,
        media={"title": "Ghost", "type": "电影", "media_source": "themoviedb", "media_id": "962"},
        handoff_layout="work",
    )
    q_job2["quarantining_batch"] = {"parent": "/115/MP暂存/_防降级已拦截/整批", "target": f"/115/MP暂存/_防降级已拦截/整批/{q_job2['id']}", "details": [], "message": "m", "at": time.time()}
    q_job2["state"] = "isolating"
    store.save(q_job2)
    q_engine2 = modules.engine.Engine(store, config, FakeHost([strm_root], lambda _j: [], cloud=FakeCloud()), FakeCloud(), Event())
    q_engine2.process(q_job2)
    saved_q2 = store.get(q_job2["id"])
    assert saved_q2["state"] == "cancelled"
    assert "cloud_quarantine" not in saved_q2

    # Partial quarantine clears phantom 'quarantine' path when cloud file never existed
    p_job = store.observe(
        instance="SymediaBatchBridge", download_hash="e" * 40, downloader="qbit",
        title="PartGhost", history_id=705, routing=config.routing(), cleanup_local=False,
        media={"title": "PartGhost", "type": "电视剧", "media_source": "themoviedb", "media_id": "963"},
        handoff_layout="work",
    )
    p_job["superseded_files"] = [{
        "local": str(e_a),
        "relative": rel_a,
        "quarantine_pending": True,
        "quarantine": f"/115/MP暂存/_防降级已拦截/分集/{p_job['id']}/{rel_a}",
    }]
    store.save(p_job)
    p_engine = modules.engine.Engine(store, config, FakeHost([strm_root], lambda _j: [], cloud=FakeCloud()), FakeCloud(), Event())
    p_engine._reconcile_partial_quarantine(p_job, f"/115/MP暂存/{p_job['id']}")
    saved_p = store.get(p_job["id"])
    assert "quarantine" not in saved_p["superseded_files"][0]
    assert "quarantine_pending" not in saved_p["superseded_files"][0]


def test_t10_truncated_duration_blocks_trial_rips_notifies_and_rolls_back(modules, config_values, tmp_path):
    config_values["cleanup_local"] = True
    config = modules.domain.Config.parse(config_values)
    store = modules.store.Store(tmp_path / "data")
    strm_root = tmp_path / "strm"
    (strm_root / "updatingshows/Anime/国漫").mkdir(parents=True)

    durations: dict[str, float | None] = {}
    ref_durations: dict[str, float | None] = {
        "229192": 1355.0,  # 沧元图 22.6m
        "300451": 2576.0,  # 疾风劲草 43m
        "777001": 300.0,   # 泡面番 5m
        "888001": 6600.0,  # 大片 110m
        "777003": 240.0,   # 已知微电影 4m
    }
    rollbacks: list[tuple] = []

    class DurationHost(FakeHost):
        def probe_video_duration(self, path: Path) -> float | None:
            return durations.get(str(path))

        def lookup_reference_duration(self, media_source, media_id, mtype, season=None):
            return ref_durations.get(str(media_id))

        def rollback_subscription_episodes(self, media_source, media_id, mtype="电视剧", season=None, episodes=(), restore_priorities=None):
            rollbacks.append((media_source, media_id, mtype, season, list(episodes), dict(restore_priorities or {})))
            return True

    # Case A: 沧元图 S01E107 (193.2s vs 1355s ref, zero local NFO)
    seed_e107 = _write_media(tmp_path / "downloads/cang_e107.mkv", b"3-min-trial-clip")
    org_e107 = Path(config.local_root) / "电视剧/国漫/沧元图 (2023) {tmdb-229192}/Season 1/沧元图.2023.S01E107.2160p.WEB-DL.H.265.HQ.AAC-ADWeb.mkv"
    org_e107.parent.mkdir(parents=True, exist_ok=True)
    os.link(seed_e107, org_e107)
    durations[str(org_e107)] = 193.2
    cands_a = [{
        "local": str(org_e107), "source": str(seed_e107), "history_id": 901,
        "media": {"title": "沧元图", "type": "电视剧", "category": "国漫", "seasons": "S01", "episodes": "E107",
                  "media_source": "themoviedb", "media_id": "229192"},
    }]
    job_a = store.observe(
        instance="SymediaBatchBridge", download_hash="1" * 40, downloader="qbit",
        title="沧元图", history_id=901, routing=config.routing(), cleanup_local=True,
        media=cands_a[0]["media"], handoff_layout="work",
    )
    cloud = FakeCloud()
    host_a = DurationHost([strm_root], lambda _j: cands_a, cloud=cloud)
    modules.engine.Engine(store, config, host_a, cloud, Event()).process(job_a)

    saved_a = store.get(job_a["id"])
    assert saved_a["state"] == "cancelled"
    assert saved_a["completion_basis"] == "superseded_by_library"
    assert host_a.upload_calls == 0
    assert "异常短片残片" in saved_a["message"]
    assert "已自动回退 1 条 MP 订阅" in saved_a["message"]
    assert rollbacks == [("themoviedb", "229192", "电视剧", 1, [107], {})]

    # Cancelled batch MUST still emit its per-file truncated_rejected alert notice without contradictory progress line!
    notices = store.pending_notices()
    assert len(notices) == 1
    assert notices[0]["batch"] == job_a["id"]
    assert notices[0]["scope"].startswith("truncated_rejected:")
    assert "拦截异常短片残片" in notices[0]["title"]
    assert "已自动回退 1 条 MP 订阅" in notices[0]["text"]
    assert "文件：0/" not in notices[0]["text"]
    assert "文件清单尚未核对完成" not in notices[0]["text"]

    # SymediaBatchBridge._flush_notifications delivers truncated_rejected:* on cancelled batch
    delivered = []
    plugin_inst = modules.plugin.SymediaBatchBridge()
    plugin_inst._notify = True
    plugin_inst._runtime = modules.plugin.Runtime(config, host_a, cloud, Event(), store, (config,), True)
    plugin_inst.post_message = lambda **kw: delivered.append(kw)
    plugin_inst._flush_notifications()
    assert len(delivered) == 1
    assert "拦截异常短片残片" in delivered[0]["title"]
    assert store.pending_notices() == []

    modules.cleanup.cleanup(store, saved_a, config, Event())
    assert not org_e107.exists()
    assert seed_e107.exists()

    # Case B+C: Partial batch — 疾风劲草 E09 (364.5s poisoned, library ALREADY has 1080p pri=70) + E10 (2394s healthy)
    rollbacks.clear()
    _write_strm(
        strm_root / "updatingshows/TvShows/国产剧/疾风劲草 (2026) {tmdb-300451}/Season 1/疾风劲草.2026.S01E09.1080p.WEB-DL-ADWeb.strm",
        "/remote/cloud/115/media/updatingshows/TvShows/国产剧/疾风劲草.E09.1080p.mkv",
        mtime=time.time() - 3600,
    )
    jf_e09 = _write_media(Path(config.local_root) / "电视剧/国产剧/疾风劲草 (2026) {tmdb-300451}/Season 1/疾风劲草.2026.S01E09.2160p.WEB-DL.DV.H.265.HQ-ADWeb.mkv", b"e09-trial")
    jf_e09_s = _write_media(Path(config.local_root) / "电视剧/国产剧/疾风劲草 (2026) {tmdb-300451}/Season 1/疾风劲草.2026.S01E09.2160p.WEB-DL.DV.H.265.HQ-ADWeb.chs.srt", b"s09")
    jf_e10 = _write_media(Path(config.local_root) / "电视剧/国产剧/疾风劲草 (2026) {tmdb-300451}/Season 1/疾风劲草.2026.S01E10.2160p.WEB-DL.H.265-UBWEB.mkv", b"e10-full-low-bitrate")
    jf_e10_s = _write_media(Path(config.local_root) / "电视剧/国产剧/疾风劲草 (2026) {tmdb-300451}/Season 1/疾风劲草.2026.S01E10.2160p.WEB-DL.H.265-UBWEB.chs.srt", b"s10")
    durations[str(jf_e09)] = 364.5
    durations[str(jf_e10)] = 2394.0
    m_jf9 = {"title": "疾风劲草", "type": "电视剧", "seasons": "1", "episodes": "9", "media_source": "themoviedb", "media_id": "300451"}
    m_jf10 = {"title": "疾风劲草", "type": "电视剧", "seasons": "1", "episodes": "10", "media_source": "themoviedb", "media_id": "300451"}
    cands_bc = [
        {"local": str(jf_e09), "history_id": 902, "media": m_jf9},
        {"local": str(jf_e09_s), "history_id": 902, "media": m_jf9},
        {"local": str(jf_e10), "history_id": 903, "media": m_jf10},
        {"local": str(jf_e10_s), "history_id": 903, "media": m_jf10},
    ]
    job_bc = store.observe(
        instance="SymediaBatchBridge", download_hash="2" * 40, downloader="qbit",
        title="疾风劲草", history_id=902, routing=config.routing(), cleanup_local=True,
        media=m_jf9, handoff_layout="work",
    )
    host_bc = DurationHost([strm_root], lambda _j: list(_j.get("owned_candidates") or cands_bc), cloud=cloud)
    saved_bc = _run_until_settled(modules.engine.Engine(store, config, host_bc, cloud, Event()), store, job_bc["id"])
    assert saved_bc["state"] == "handed_off"
    # Baseline-preserving rollback passes restore_priorities={9: 70} instead of zeroing out healthy 1080p!
    assert rollbacks == [("themoviedb", "300451", "电视剧", 1, [9], {9: 70})]
    assert not cloud.exists("/115/Symedia待归档/疾风劲草 (2026) {tmdb-300451}/Season 1/疾风劲草.2026.S01E09.2160p.WEB-DL.DV.H.265.HQ-ADWeb.mkv")
    assert cloud.exists("/115/Symedia待归档/疾风劲草 (2026) {tmdb-300451}/Season 1/疾风劲草.2026.S01E10.2160p.WEB-DL.H.265-UBWEB.mkv")

    # Case D: Brand-new Ep1 2160p HQ (< 240s) with NO TMDB/Emby ref -> BLOCKED
    new_hq = _write_media(Path(config.local_root) / "电视剧/国产剧/全新剧 (2026) {tmdb-777099}/Season 1/全新剧.2026.S01E01.2160p.WEB-DL.HQ.H.265-ADWeb.mkv", b"new-trial")
    durations[str(new_hq)] = 180.0
    dec_d = modules.quality_gate.evaluate_candidates(
        {"id": "b-d", "media": {"type": "电视剧", "media_source": "themoviedb", "media_id": "777099"}},
        [{"local": str(new_hq), "media": {"type": "电视剧", "media_source": "themoviedb", "media_id": "777099"}}],
        config, DurationHost([strm_root], lambda _j: []), store,
    )
    assert dec_d["mode"] == "full"
    assert dec_d["details"][0]["reason"] == "truncated_duration"

    # Case E: Legitimate 5-min short anime (ref 300s < 720s) -> ALLOWED (zero false positives)
    short_ep4 = _write_media(Path(config.local_root) / "电视剧/国漫/泡面番 (2026) {tmdb-777001}/Season 1/泡面番.2026.S01E04.2160p.WEB-DL.HQ.H.265-ADWeb.mkv", b"short-ok")
    durations[str(short_ep4)] = 220.0
    dec_e = modules.quality_gate.evaluate_candidates(
        {"id": "b-e", "media": {"type": "电视剧", "media_source": "themoviedb", "media_id": "777001"}},
        [{"local": str(short_ep4), "media": {"type": "电视剧", "media_source": "themoviedb", "media_id": "777001"}}],
        config, DurationHost([strm_root], lambda _j: []), store,
    )
    assert dec_e["mode"] == "allow"

    # Case F: ffprobe unavailable (None) -> fail-open ALLOWED
    unreadable = _write_media(Path(config.local_root) / "电视剧/国漫/沧元图 (2023) {tmdb-229192}/Season 1/沧元图.2023.S01E108.2160p.WEB-DL.HQ-ADWeb.mkv", b"x")
    durations[str(unreadable)] = None
    dec_f = modules.quality_gate.evaluate_candidates(
        {"id": "b-f", "media": {"type": "电视剧", "media_source": "themoviedb", "media_id": "229192"}},
        [{"local": str(unreadable), "media": {"type": "电视剧", "media_source": "themoviedb", "media_id": "229192"}}],
        config, DurationHost([strm_root], lambda _j: []), store,
    )
    assert dec_f["mode"] == "allow"

    # Case G: Movie with confirmed 110m ref -> 180s blocked; known short film (240s ref) -> 230s allowed;
    # unknown movie ref (TMDB down) -> 210s short film fail-open ALLOWED, while 90s trailer (<120s) BLOCKED!
    movie_tr = _write_media(Path(config.local_root) / "电影/华语电影/大片 (2026) {tmdb-888001}/大片.2026.2160p.WEB-DL.HQ-ADWeb.mkv", b"trailer")
    durations[str(movie_tr)] = 180.0
    assert modules.quality_gate.evaluate_candidates(
        {"id": "b-g1", "media": {"type": "电影", "media_source": "themoviedb", "media_id": "888001"}},
        [{"local": str(movie_tr), "media": {"type": "电影", "media_source": "themoviedb", "media_id": "888001"}}],
        config, DurationHost([strm_root], lambda _j: []), store,
    )["mode"] == "full"

    movie_short = _write_media(Path(config.local_root) / "电影/华语电影/微电影 (2026) {tmdb-777003}/微电影.2026.2160p.WEB-DL.mkv", b"shortfilm")
    durations[str(movie_short)] = 230.0
    assert modules.quality_gate.evaluate_candidates(
        {"id": "b-g2", "media": {"type": "电影", "media_source": "themoviedb", "media_id": "777003"}},
        [{"local": str(movie_short), "media": {"type": "电影", "media_source": "themoviedb", "media_id": "777003"}}],
        config, DurationHost([strm_root], lambda _j: []), store,
    )["mode"] == "allow"

    movie_unk_short = _write_media(Path(config.local_root) / "电影/华语电影/未知短片 (2026) {tmdb-999001}/未知短片.2026.2160p.mkv", b"unkshort")
    durations[str(movie_unk_short)] = 210.0
    assert modules.quality_gate.evaluate_candidates(
        {"id": "b-g3", "media": {"type": "电影", "media_source": "themoviedb", "media_id": "999001"}},
        [{"local": str(movie_unk_short), "media": {"type": "电影", "media_source": "themoviedb", "media_id": "999001"}}],
        config, DurationHost([strm_root], lambda _j: []), store,
    )["mode"] == "allow"

    movie_unk_tr = _write_media(Path(config.local_root) / "电影/华语电影/未知预告 (2026) {tmdb-999002}/未知预告.2026.2160p.mkv", b"unktr")
    durations[str(movie_unk_tr)] = 90.0
    assert modules.quality_gate.evaluate_candidates(
        {"id": "b-g4", "media": {"type": "电影", "media_source": "themoviedb", "media_id": "999002"}},
        [{"local": str(movie_unk_tr), "media": {"type": "电影", "media_source": "themoviedb", "media_id": "999002"}}],
        config, DurationHost([strm_root], lambda _j: []), store,
    )["mode"] == "full"


def test_t11_host_subscription_rollback_invariants(modules, config_values, monkeypatch):
    import sys
    import types
    from contextlib import contextmanager
    from dataclasses import dataclass
    from enum import Enum

    config = modules.domain.Config.parse(config_values)

    class FakeMediaType(Enum):
        MOVIE = "电影"
        TV = "电视剧"

    class FakeMediaSource(str, Enum):
        TMDB = "themoviedb"
        Douban = "douban"

    monkeypatch.setattr(sys.modules["app.schemas.types"], "MediaType", FakeMediaType, raising=False)
    monkeypatch.setattr(sys.modules["app.schemas.types"], "MediaSource", FakeMediaSource, raising=False)

    @dataclass
    class FakeQuerySub:
        id: int

    @dataclass
    class FakeContractSub:
        id: int
        type: str
        best_version: int
        best_version_full: int
        current_priority: int
        episode_priority: dict
        note: list
        start_episode: int
        total_episode: int
        lack_episode: int
        state: str = "R"
        episode_group: str | None = None

        def to_dict(self):
            return {
                "id": self.id, "type": self.type, "state": self.state, "episode_group": self.episode_group,
                "best_version": self.best_version, "best_version_full": self.best_version_full,
                "current_priority": self.current_priority, "episode_priority": dict(self.episode_priority or {}),
                "note": list(self.note or []), "start_episode": self.start_episode,
                "total_episode": self.total_episode, "lack_episode": self.lack_episode,
            }

    sub_wash = FakeContractSub(
        id=1044, type="电视剧", best_version=1, best_version_full=0, current_priority=77,
        episode_priority={"8": 97, "9": 97, "10": 77}, note=[8, 9, 10],
        start_episode=8, total_episode=10, lack_episode=0,
    )
    sub_empty_prio = FakeContractSub(
        id=1045, type="电视剧", best_version=1, best_version_full=0, current_priority=97,
        episode_priority={}, note=[9], start_episode=1, total_episode=12, lack_episode=0,
    )
    sub_full_wash = FakeContractSub(
        id=1046, type="电视剧", best_version=1, best_version_full=1, current_priority=97,
        episode_priority={"9": 97}, note=[1, 2], start_episode=1, total_episode=12, lack_episode=10,
    )
    sub_ep_group = FakeContractSub(
        id=1047, type="电视剧", best_version=1, best_version_full=0, current_priority=97,
        episode_priority={"9": 97}, note=[9], start_episode=1, total_episode=12, lack_episode=0,
        episode_group="grp-custom",
    )
    sub_plain = FakeContractSub(
        id=682, type="电视剧", best_version=0, best_version_full=0, current_priority=0,
        episode_priority={"106": 81, "107": 81}, note=[105, 106, 107],
        start_episode=93, total_episode=120, lack_episode=14,
    )
    sub_movie = FakeContractSub(
        id=900, type="电影", best_version=1, best_version_full=0, current_priority=97,
        episode_priority={}, note=[], start_episode=1, total_episode=1, lack_episode=0,
    )

    applied: list[tuple] = []
    subs_by_key = {
        ("300451", 1): [FakeQuerySub(id=1044)],
        ("300452", 1): [FakeQuerySub(id=1045)],
        ("300453", 1): [FakeQuerySub(id=1046)],
        ("300454", 1): [FakeQuerySub(id=1047)],
        ("229192", 1): [FakeQuerySub(id=682)],
        ("888001", None): [FakeQuerySub(id=900)],
    }
    contracts_by_id = {s.id: s for s in (sub_wash, sub_empty_prio, sub_full_wash, sub_ep_group, sub_plain, sub_movie)}

    class FakeCommand:
        def get_accessible(self, sub_id, _actor):
            return contracts_by_id.get(sub_id)

        def update(self, sub_id, payload, actor, existing=None, scene="", rebase=None):
            assert existing is not None and callable(getattr(existing, "to_dict", None))
            _ = existing.to_dict()
            final = rebase(existing) if callable(rebase) else payload
            applied.append((sub_id, final, actor.name, actor.is_superuser, scene))
            return types.SimpleNamespace(snapshot=existing)

    class FakeSubscribeChain:
        @contextmanager
        def sync_subscription_mutation_scope(self):
            yield FakeCommand()

    fake_mut = types.ModuleType("app.application.subscription.mutation")
    fake_mut.SubscriptionActor = lambda name, is_superuser: types.SimpleNamespace(name=name, is_superuser=is_superuser)
    fake_prio = types.ModuleType("app.application.subscription.priority")
    fake_prio.get_episode_priority = lambda row: dict(row.episode_priority or {})
    fake_prio.prepare_subscribe_progress_fields = lambda row: {
        "current_priority": min(row.episode_priority.values()) if row.episode_priority else 0,
        "lack_episode": sum(1 for v in row.episode_priority.values() if not v),
    }
    fake_sc_mod = types.ModuleType("app.chain.subscribe")
    fake_sc_mod.SubscribeChain = FakeSubscribeChain
    fake_q_mod = types.ModuleType("app.sdk.queries")
    fake_q_mod.list_subscriptions = lambda filters, page=None: types.SimpleNamespace(
        items=subs_by_key.get((filters.get("media_id"), filters.get("season")), [])
    )

    monkeypatch.setitem(sys.modules, "app.application.subscription.mutation", fake_mut)
    monkeypatch.setitem(sys.modules, "app.application.subscription.priority", fake_prio)
    monkeypatch.setitem(sys.modules, "app.chain.subscribe", fake_sc_mod)
    monkeypatch.setitem(sys.modules, "app.sdk.queries", fake_q_mod)

    mp_host = modules.host.MPHost(config, chain=object(), extensions=(".mkv", ".strm"))

    # 1. Baseline-preserving rollback: library already has 1080p (pri=70) -> restores ep 9 to 70 & keeps 9 in note!
    assert mp_host.rollback_subscription_episodes("themoviedb", "300451", "电视剧", 1, [9], restore_priorities={9: 70}) is True
    assert applied[-1][1] == {"note": [8, 9, 10], "episode_priority": {"8": 97, "9": 70, "10": 77}, "current_priority": 70, "lack_episode": 0}

    # 2. Empty episode_priority dict explicitly writes "9": 0 so progress cannot inherit stale current_priority!
    assert mp_host.rollback_subscription_episodes("themoviedb", "300452", "电视剧", 1, [9]) is True
    assert applied[-1][1] == {"note": [], "episode_priority": {"9": 0}, "current_priority": 0, "lack_episode": 1}

    # 3. best_version_full=1 pops episode_priority key, includes it in patch, and does NOT inflate lack_episode when ep wasn't in note!
    assert mp_host.rollback_subscription_episodes("themoviedb", "300453", "电视剧", 1, [9]) is True
    assert applied[-1][1] == {"note": [1, 2], "episode_priority": {}, "current_priority": 0, "lack_episode": 10}

    # 4. episode_group subscription is skipped (never mutates mismatched episode numbers)
    assert mp_host.rollback_subscription_episodes("themoviedb", "300454", "电视剧", 1, [9]) is False

    # 5. Out-of-range episode (E99 > total 120? No, E125 > 120) is ignored; E107 on best_version=0 updates note & lack_episode
    assert mp_host.rollback_subscription_episodes("themoviedb", "229192", "电视剧", 1, [125]) is False
    assert mp_host.rollback_subscription_episodes("themoviedb", "229192", "电视剧", 1, [107]) is True
    assert applied[-1][1] == {"note": [105, 106], "episode_priority": {"106": 81}, "lack_episode": 15}

    # 6. Movie best_version=1 with healthy baseline pri=65 restores 65 (not 0)
    assert mp_host.rollback_subscription_episodes("themoviedb", "888001", "电影", None, (), restore_priorities={0: 65}) is True
    assert applied[-1][1] == {"current_priority": 65}
    assert all(row[2] == "SymediaBatchBridge" and row[3] is True for row in applied)


def test_t12_tmdb_first_emby_season0_skip_backoff_and_shared_rule_cache(modules, config_values, tmp_path, monkeypatch):
    import sys
    import types
    from enum import Enum

    config = modules.domain.Config.parse(config_values)
    store = modules.store.Store(tmp_path / "data")
    strm_root = tmp_path / "strm"
    _write_strm(
        strm_root / "updatingshows/TvShows/国产剧/云初令 (2026) {tmdb-310818}/Season 1/云初令.2026.S01E01.2160p-HHWEB.strm",
        "/remote/cloud/115/media/updatingshows/TvShows/国产剧/云初令.E01.mkv",
    )

    lookup_calls = []
    durations = {}

    class FastPathHost(FakeHost):
        def probe_video_duration(self, path: Path) -> float | None:
            return durations.get(str(path))

        def lookup_reference_duration(self, media_source, media_id, mtype, season=None):
            lookup_calls.append((media_source, media_id, mtype, season))
            return {"310818": 2694.0}.get(str(media_id))

    # 1. Normal 45-min episode -> short-circuits with ZERO TMDB/Emby lookups!
    ok_ep = _write_media(Path(config.local_root) / "电视剧/国产剧/云初令 (2026) {tmdb-310818}/Season 1/云初令.2026.S01E08.1080p.WEB-DL-ADWeb.mkv", b"full-45m")
    durations[str(ok_ep)] = 2680.0
    dec_ok = modules.quality_gate.evaluate_candidates(
        {"id": "z1", "media": {"type": "电视剧", "media_source": "themoviedb", "media_id": "310818"}},
        [{"local": str(ok_ep), "media": {"type": "电视剧", "media_source": "themoviedb", "media_id": "310818"}}],
        config, FastPathHost([strm_root], lambda _j: []), store,
    )
    assert dec_ok["mode"] == "allow"
    assert lookup_calls == []

    # 2. Direct test of MPHost.lookup_reference_duration: TMDB-first -> Emby fallback skipping Season 0 PVs -> backoff on error
    class FakeMediaType(Enum):
        MOVIE = "电影"
        TV = "电视剧"

    class FakeResp:
        def __init__(self, payload, status=200):
            self.status_code = status
            self._payload = payload

        def json(self):
            return self._payload

        def close(self):
            pass

    emby_calls = []
    tmdb_calls = []
    emby_down = [False]

    class FakeEmby:
        def get_data(self, url):
            emby_calls.append(url)
            if emby_down[0]:
                return None
            if "tmdb.500001" in url:
                return FakeResp({"Items": [{"Id": "S500001", "RunTimeTicks": None}]})
            if "/Shows/S500001/Episodes" in url:
                if "Season=2" in url:
                    return FakeResp({"Items": []})
                # Fallback all-episodes returns 3x Season 0 (120s PVs!) FIRST + 2x Season 1 (1400s real eps)!
                return FakeResp({"Items": [
                    {"ParentIndexNumber": 0, "RunTimeTicks": int(120 * 1e7)},
                    {"ParentIndexNumber": 0, "RunTimeTicks": int(115 * 1e7)},
                    {"ParentIndexNumber": 0, "RunTimeTicks": int(130 * 1e7)},
                    {"ParentIndexNumber": 1, "RunTimeTicks": int(1380 * 1e7)},
                    {"ParentIndexNumber": 1, "RunTimeTicks": int(1420 * 1e7)},
                ]})
            return FakeResp({"Items": []})

    class FakeTmdbChain:
        def tmdb_episodes(self, tmdbid, season):
            tmdb_calls.append(("ep", tmdbid, season))
            if tmdbid == 400001:
                return [types.SimpleNamespace(runtime=45), types.SimpleNamespace(runtime=44)]
            return []

        def tmdb_info(self, tmdbid, mtype):
            tmdb_calls.append(("info", tmdbid, mtype))
            return {}

    fake_svc_mod = types.ModuleType("app.sdk.services")
    fake_svc_mod.MediaServerHelper = lambda: types.SimpleNamespace(
        get_services=lambda type_filter=None: {"emby": types.SimpleNamespace(instance=FakeEmby())}
    )
    fake_tmdb_mod = types.ModuleType("app.chain.tmdb")
    fake_tmdb_mod.TmdbChain = FakeTmdbChain
    monkeypatch.setitem(sys.modules, "app.sdk.services", fake_svc_mod)
    monkeypatch.setitem(sys.modules, "app.chain.tmdb", fake_tmdb_mod)
    monkeypatch.setattr(sys.modules["app.schemas.types"], "MediaType", FakeMediaType, raising=False)

    mp_host = modules.host.MPHost(config, chain=object(), extensions=(".mkv", ".strm"))
    # TMDB hit -> returns TMDB median (2700s), does NOT call Emby, and caches!
    assert mp_host.lookup_reference_duration("themoviedb", "400001", "电视剧", 1) == 2700.0
    assert emby_calls == []
    tmdb_count_first = len(tmdb_calls)
    assert mp_host.lookup_reference_duration("themoviedb", "400001", "电视剧", 1) == 2700.0
    assert len(tmdb_calls) == tmdb_count_first

    # TMDB empty -> Emby fallback MUST skip ParentIndexNumber=0 PVs and return 1420s (NOT 120s)!
    assert mp_host.lookup_reference_duration("themoviedb", "500001", "电视剧", 2) == 1420.0

    # Emby transport failure triggers 300s backoff so subsequent distinct lookups skip dead Emby immediately
    emby_down[0] = True
    assert mp_host.lookup_reference_duration("themoviedb", "500002", "电视剧", 1) is None
    calls_after_fail = len(emby_calls)
    assert mp_host.lookup_reference_duration("themoviedb", "500003", "电视剧", 1) is None
    assert len(emby_calls) == calls_after_fail

    # 3. MPHost._rule_cache is shared across for_config() shallow copies!
    sc_inits = []

    class CountingSubscribeChain:
        def __init__(self):
            sc_inits.append(1)
            self.systemconfig = types.SimpleNamespace(get=lambda _k: ["国产剧", "前置过滤"])

    fake_sc_mod = types.ModuleType("app.chain.subscribe")
    fake_sc_mod.SubscribeChain = CountingSubscribeChain
    fake_cfg_mod = types.ModuleType("app.application.configuration")
    fake_cfg_mod.get_configured_system_config = lambda: None
    monkeypatch.setitem(sys.modules, "app.chain.subscribe", fake_sc_mod)
    monkeypatch.setitem(sys.modules, "app.application.configuration", fake_cfg_mod)
    monkeypatch.setattr(sys.modules["app.schemas.types"], "SystemConfigKey", types.SimpleNamespace(
        BestVersionFilterRuleGroups="BestVersionFilterRuleGroups",
        SubscribeFilterRuleGroups="SubscribeFilterRuleGroups",
    ), raising=False)

    h1 = mp_host.for_config(config)
    h2 = mp_host.for_config(config)
    _, g1 = h1._scoring_context()
    _, g2 = h2._scoring_context()
    assert g1 == ["国产剧"] and g2 == ["国产剧"]
    assert len(sc_inits) == 1


def test_t13_circuit_breaker_caching_immediate_partial_cleanup_and_defer_override(modules, config_values, tmp_path, monkeypatch):
    config_values["cleanup_local"] = True
    config = modules.domain.Config.parse(config_values)
    store = modules.store.Store(tmp_path / "data")
    strm_root = tmp_path / "strm"
    _write_strm(
        strm_root / "updatingshows/TvShows/国产剧/缓存剧 (2026) {tmdb-660001}/Season 1/缓存剧.2026.S01E01.1080p-ADWeb.strm",
        "/remote/cloud/115/media/updatingshows/TvShows/国产剧/缓存剧.E01.mkv",
    )

    probe_counts: dict[str, int] = {}
    durations: dict[str, float] = {}
    rollbacks: list[tuple] = []

    class InstrumentedHost(FakeHost):
        def probe_video_duration(self, path: Path) -> float | None:
            key = str(path)
            probe_counts[key] = probe_counts.get(key, 0) + 1
            return durations.get(key)

        def lookup_reference_duration(self, media_source, media_id, mtype, season=None):
            return 2500.0

        def rollback_subscription_episodes(self, media_source, media_id, mtype="电视剧", season=None, episodes=(), restore_priorities=None):
            rollbacks.append((media_source, media_id, season, list(episodes)))
            return True

    # 1. Per-file signature ffprobe cache + per-work work_dirs cache across multi-ep ticks!
    locate_calls = []
    orig_locate = modules.quality_gate.locate_scoped_work_dirs

    def counting_locate(*args, **kwargs):
        locate_calls.append(args[1:3])
        return orig_locate(*args, **kwargs)

    monkeypatch.setattr(modules.quality_gate, "locate_scoped_work_dirs", counting_locate)

    eps = []
    cands = []
    for idx in range(2, 6):
        p = _write_media(
            Path(config.local_root) / f"电视剧/国产剧/缓存剧 (2026) {{tmdb-660001}}/Season 1/缓存剧.2026.S01E0{idx}.2160p-ADWeb.mkv",
            f"ep-{idx}".encode(),
        )
        durations[str(p)] = 2500.0
        eps.append(p)
        cands.append({"local": str(p), "history_id": 800 + idx,
                      "media": {"title": "缓存剧", "type": "电视剧", "seasons": "1", "episodes": str(idx),
                                "media_source": "themoviedb", "media_id": "660001"}})

    job_cache = {"id": "cache-job", "media": cands[0]["media"]}
    host_c = InstrumentedHost([strm_root], lambda _j: cands)
    # Run 3 ticks on the same 4-episode batch -> each file probed ONCE total, work_dirs scanned ONCE per tick!
    for _ in range(3):
        dec = modules.quality_gate.evaluate_candidates(job_cache, cands, config, host_c, store)
        assert dec["mode"] == "allow"
    assert all(probe_counts[str(p)] == 1 for p in eps)
    assert len(locate_calls) == 3

    # 2. 24h Rollback Circuit Breaker across 2 distinct mirror batches for the SAME episode!
    cloud = FakeCloud()
    p_m1 = _write_media(Path(config.local_root) / "电视剧/国产剧/毒源剧 (2026) {tmdb-660002}/Season 1/毒源剧.2026.S01E09.2160p.HQ-ADWeb.mkv", b"mirror-1")
    durations[str(p_m1)] = 360.0
    m_m = {"title": "毒源剧", "type": "电视剧", "seasons": "1", "episodes": "9", "media_source": "themoviedb", "media_id": "660002"}
    j1 = store.observe(instance="SymediaBatchBridge", download_hash="a" * 40, downloader="qbit",
                       title="毒源剧", history_id=951, routing=config.routing(), cleanup_local=True, media=m_m, handoff_layout="work")
    h1 = InstrumentedHost([strm_root], lambda _j: [{"local": str(p_m1), "history_id": 951, "media": m_m}], cloud=cloud)
    modules.engine.Engine(store, config, h1, cloud, Event()).process(j1)
    assert len(rollbacks) == 1

    # 2nd batch (different mirror torrent hash) for SAME E09 within 24h -> circuit open, NO 2nd rollback!
    p_m2 = _write_media(Path(config.local_root) / "电视剧/国产剧/毒源剧 (2026) {tmdb-660002}/Season 1/毒源剧.2026.S01E09.2160p.HQ-Mirror.mkv", b"mirror-2")
    durations[str(p_m2)] = 360.0
    j2 = store.observe(instance="SymediaBatchBridge", download_hash="b" * 40, downloader="qbit",
                       title="毒源剧", history_id=952, routing=config.routing(), cleanup_local=True, media=m_m, handoff_layout="work")
    h2 = InstrumentedHost([strm_root], lambda _j: [{"local": str(p_m2), "history_id": 952, "media": m_m}], cloud=cloud)
    modules.engine.Engine(store, config, h2, cloud, Event()).process(j2)
    assert len(rollbacks) == 1
    assert store.get(j2["id"])["state"] == "cancelled"
    assert "已触发熔断停止自动回退" in store.get(j2["id"])["message"]

    # 3. Never defer truncated_duration via defer_locals + per-file notice scope + immediate partial cleanup & inode replacement!
    p_bad1 = _write_media(Path(config.local_root) / "电视剧/国产剧/混包剧 (2026) {tmdb-660003}/Season 1/混包剧.2026.S01E01.2160p-ADWeb.mkv", b"bad1")
    p_bad2 = _write_media(Path(config.local_root) / "电视剧/国产剧/混包剧 (2026) {tmdb-660003}/Season 1/混包剧.2026.S01E02.2160p-ADWeb.mkv", b"bad2")
    p_good = _write_media(Path(config.local_root) / "电视剧/国产剧/混包剧 (2026) {tmdb-660003}/Season 1/混包剧.2026.S01E03.2160p-ADWeb.mkv", b"good")
    durations[str(p_bad1)] = 300.0
    durations[str(p_bad2)] = 300.0
    durations[str(p_good)] = 2500.0
    m3 = {"title": "混包剧", "type": "电视剧", "seasons": "1", "media_source": "themoviedb", "media_id": "660003"}
    c_pack = [
        {"local": str(p_bad1), "history_id": 961, "media": {**m3, "episodes": "1"}},
        {"local": str(p_good), "history_id": 963, "media": {**m3, "episodes": "3"}},
    ]
    # Even when p_bad1 is in defer_locals (already touched cloud), truncated_duration is NOT deferred!
    dec_nod = modules.quality_gate.evaluate_candidates(
        {"id": "nod", "media": m3}, c_pack, config, InstrumentedHost([strm_root], lambda _j: c_pack),
        store, defer_locals={str(p_bad1)},
    )
    assert dec_nod["mode"] == "partial"
    assert str(p_bad1) in dec_nod["excluded_locals"]

    # Immediate partial cleanup while batch is still active (waiting_instant) + inode-replaced tolerance!
    j_part = store.observe(instance="SymediaBatchBridge", download_hash="c" * 40, downloader="qbit",
                           title="混包剧", history_id=961, routing=config.routing(), cleanup_local=True, media=m3, handoff_layout="work")
    h_part = InstrumentedHost([strm_root], lambda _j: list(_j.get("owned_candidates") or c_pack), cloud=cloud, instant_hits=False)
    eng_part = modules.engine.Engine(store, config, h_part, cloud, Event())
    eng_part.process(j_part)
    saved_part = store.get(j_part["id"])
    assert saved_part["state"] not in ("handed_off", "cancelled")
    assert any(j["id"] == j_part["id"] for j in store.cleanup_jobs())

    # Simulate fresh full E01 overwriting p_bad1 (new inode!) BEFORE cleanup runs -> cleanup preserves new file & zero error!
    p_bad1.unlink()
    _write_media(p_bad1, b"brand-new-full-episode-replacement")
    modules.cleanup.cleanup(store, saved_part, config, Event())
    reloaded = store.get(j_part["id"])
    assert p_bad1.read_bytes() == b"brand-new-full-episode-replacement"
    assert reloaded["superseded_files"][0]["local_removed"] is True
    assert not reloaded.get("cleanup_error")
    assert not reloaded.get("cleanup_done")

    # 2nd truncated clip discovered later in the same batch emits a 2nd distinct notice (per-file scope)!
    dec_second = modules.quality_gate.evaluate_candidates(
        reloaded,
        [{"local": str(p_bad2), "history_id": 962, "media": {**m3, "episodes": "2"}},
         {"local": str(p_good), "history_id": 963, "media": {**m3, "episodes": "3"}}],
        config, h_part, store,
    )
    eng_part._commit_partial_superseded(reloaded, dec_second, f"/115/MP暂存/{j_part['id']}", set())
    part_notices = [n for n in store.pending_notices() if n["batch"] == j_part["id"]]
    assert len(part_notices) == 2
    assert part_notices[0]["scope"] != part_notices[1]["scope"]


def test_t14_movie_site_subtitles_and_batch_shell_cleanup(modules, config_values, tmp_path):
    import pytest

    config_values["cleanup_inbox"] = True
    config = modules.domain.Config.parse(config_values)
    store = modules.store.Store(tmp_path / "data")
    scope = modules.subtitle_scope

    # 1. Movie site-downloaded external subtitles (different group stem, same download_hash + same TMDB + same parent)
    dl_hash = "869071d611a1b5d8d2d61ef8c6d061dfc933819c"
    movie_media = {"title": "海啸奇迹", "type": "电影", "year": "2012", "media_source": "themoviedb", "media_id": "80278"}
    video = {
        "local": "/tmp/completetemp/电影/外语电影/海啸奇迹 (2012) {tmdb-80278}/海啸奇迹.2012.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-HDH.mkv",
        "source": "/tmp/complete/电影/外语电影/The.Impossible.2012.REMUX-HDH/The.Impossible.2012.REMUX-HDH.mkv",
        "download_hash": dl_hash,
        "media": movie_media,
    }
    site_sub = {
        "local": "/tmp/completetemp/电影/外语电影/海啸奇迹 (2012) {tmdb-80278}/海啸奇迹.2012.1080p.BluRay.x264-beAst.default.chi.zh-cn.srt",
        "source": "/tmp/complete/电影/外语电影/The.Impossible.2012.REMUX-HDH/[MT]The.Impossible.2012.x264-beAst.chs.srt",
        "download_hash": dl_hash,
        "media": movie_media,
    }
    ev = scope.evidence(site_sub, [video])
    assert ev["matched"] is True and ev["basis"] == "movie_download_companion"
    assert modules.host.current_attachment(
        site_sub["source"], [video["source"]], media=movie_media, videos=[video],
        local=site_sub["local"], download_hash=dl_hash,
    ) is True

    # Safety: same parent & same TMDB WITHOUT matching download_hash still rejected!
    no_hash_other = {**site_sub, "download_hash": ""}
    assert scope.reason(no_hash_other, [video]) == "no_attribution_evidence"

    # Safety: same download_hash but DIFFERENT TMDB id still rejected!
    wrong_tmdb = {**site_sub, "media": {**movie_media, "media_id": "99999"}}
    assert scope.reason(wrong_tmdb, [video]) == "media_identity_conflict"

    # Safety: same download_hash & TMDB but TV episode token in subtitle filename still rejected!
    tv_token_sub = {
        **site_sub,
        "local": "/tmp/completetemp/电影/外语电影/海啸奇迹 (2012) {tmdb-80278}/海啸奇迹.S01E01.srt",
        "source": "/tmp/complete/电影/外语电影/The.Impossible.2012.REMUX-HDH/Show.S01E01.srt",
    }
    assert scope.reason(tv_token_sub, [video]) == "no_attribution_evidence"

    # 2. Batch staging & retired-holding empty shell cleanup + retry + legacy non-reselection
    job = store.observe(
        instance="SymediaBatchBridge", download_hash="d" * 40, downloader="qbit",
        title="壳清理测试", history_id=980, routing=config.routing(), cleanup_local=False,
        media={"title": "壳清理测试", "type": "电影", "media_source": "themoviedb", "media_id": "77701"},
        handoff_layout="work",
    )
    staging_shell = f"{config.cd2_staging}/{job['id']}"
    holding_shell = f"{config.cd2_staging}/_空目录清理/{job['id']}"
    job.update(
        state="handed_off",
        handed_off_at=time.time() - 600,
        work_handoffs=[{
            "source": f"{staging_shell}/电影/华语电影/壳清理测试 (2026) {{tmdb-77701}}",
            "destination": f"{config.inbox}/壳清理测试 (2026) {{tmdb-77701}}",
            "prefix": "电影/华语电影/壳清理测试 (2026) {tmdb-77701}",
            "id": "123456789",
            "tmdbid": "77701",
            "files": [{"relative": "a.mkv", "sha1": "a" * 40, "size": 10, "local": "/tmp/a.mkv"}],
            "phase": "arrived",
            "cleanup": {
                "source": f"{config.inbox}/壳清理测试 (2026) {{tmdb-77701}}",
                "id": "123456789",
                "interval": 300,
                "phase": "recycled",
                "done": True,
            },
        }],
        files=[{"relative": "电影/华语电影/壳清理测试 (2026) {tmdb-77701}/a.mkv", "sha1": "a" * 40, "size": 10, "local": "/tmp/a.mkv"}],
        inbox_cleanup={"done": False, "next_at": 0},
    )
    store.save(job)
    assert [j["id"] for j in store.work_cleanup_jobs()] == [job["id"]]

    # Legacy handed_off batch with inbox_cleanup.done=True is NOT picked up by work_cleanup_jobs
    legacy_job = store.observe(
        instance="SymediaBatchBridge", download_hash="e" * 40, downloader="qbit",
        title="历史批次", history_id=981, routing=config.routing(), cleanup_local=False,
        media={"title": "历史批次", "type": "电影", "media_source": "themoviedb", "media_id": "77702"},
        handoff_layout="work",
    )
    legacy_job.update(
        state="handed_off",
        work_handoffs=[{**job["work_handoffs"][0], "id": "223456789"}],
        inbox_cleanup={"done": True, "next_at": 0},
    )
    store.save(legacy_job)
    assert [j["id"] for j in store.work_cleanup_jobs()] == [job["id"]]

    # Transient Awaiting on 2nd shell (holding_shell) saves 1st shell progress & retries cleanly
    calls = []
    fail_holding_once = {"fail": True}

    class ShellHost:
        def gate_cloud(self):
            pass

        def delete_empty_batch_shell(self, path, batch_id):
            calls.append((path, batch_id))
            if path == holding_shell and fail_holding_once["fail"]:
                fail_holding_once["fail"] = False
                raise modules.domain.Awaiting("115 暂不可用")
            return True

    from app.plugins.symediabatchbridge import housekeeping

    housekeeping.process_work(store.get(job["id"]), config, ShellHost(), FakeCloud(), store, Event())
    mid = store.get(job["id"])
    assert mid["inbox_cleanup"]["staging_shell_done"] is True
    assert not mid["inbox_cleanup"].get("holding_shell_done")
    assert mid["inbox_cleanup"]["done"] is False

    # Advance next_at to due and run second tick -> skips staging_shell, deletes holding_shell, finishes done=True
    mid["inbox_cleanup"]["next_at"] = 0
    store.save(mid)
    assert [j["id"] for j in store.work_cleanup_jobs()] == [job["id"]]
    housekeeping.process_work(store.get(job["id"]), config, ShellHost(), FakeCloud(), store, Event())
    done_job = store.get(job["id"])
    assert done_job["inbox_cleanup"]["holding_shell_done"] is True
    assert done_job["inbox_cleanup"]["shells_cleaned"] is True
    assert done_job["inbox_cleanup"]["done"] is True
    assert calls == [(staging_shell, job["id"]), (holding_shell, job["id"]), (holding_shell, job["id"])]
    assert store.work_cleanup_jobs() == []

    # Non-empty shell returns False -> preserved & marked done without infinite loop
    job_ne = store.observe(
        instance="SymediaBatchBridge", download_hash="f" * 40, downloader="qbit",
        title="非空壳测试", history_id=982, routing=config.routing(), cleanup_local=False,
        media={"title": "非空壳测试", "type": "电影", "media_source": "themoviedb", "media_id": "77703"},
        handoff_layout="work",
    )
    job_ne.update(
        state="handed_off",
        work_handoffs=[{
            **job["work_handoffs"][0],
            "source": f"{config.cd2_staging}/{job_ne['id']}/电影/华语电影/壳清理测试 (2026) {{tmdb-77701}}",
            "id": "323456789",
        }],
        files=job["files"],
        inbox_cleanup={"done": False, "next_at": 0},
    )
    store.save(job_ne)

    class NonEmptyHost:
        def gate_cloud(self):
            pass

        def delete_empty_batch_shell(self, path, _batch_id):
            return False if path.endswith(job_ne["id"]) and "_空目录清理" not in path else True

    housekeeping.process_work(store.get(job_ne["id"]), config, NonEmptyHost(), FakeCloud(), store, Event())
    done_ne = store.get(job_ne["id"])
    assert done_ne["inbox_cleanup"]["staging_shell_done_skipped"] == "non_empty"
    assert done_ne["inbox_cleanup"]["shells_cleaned"] is True
    assert done_ne["inbox_cleanup"]["done"] is True

    # 3. Security boundary on MPHost.delete_empty_batch_shell: refuses inbox / staging root / foreign batch
    mp_host = modules.host.MPHost(config, chain=object(), extensions=(".mkv",))
    for bad_path in (config.inbox, config.cd2_staging, f"{config.cd2_staging}/_空目录清理", f"{config.cd2_staging}/symediabatchbridge-other"):
        with pytest.raises(modules.domain.BridgeError) as ei:
            mp_host.delete_empty_batch_shell(bad_path, job["id"])
        assert ei.value.review is True


def test_split_variety_categories_and_legacy_disambiguation(modules, config_values, tmp_path, monkeypatch):
    """Split 国产综艺/外语综艺 categories classify cleanly and disambiguate legacy 综艺 / reused cat_id."""
    import sys
    import types
    from enum import Enum

    config = modules.domain.Config.parse(config_values)
    qg = modules.quality_gate
    subtitle_scope = modules.subtitle_scope

    # 1. Direct split-variety parent dirs classify as TV even without a TvShows ancestor or SxxExx stem
    strm_root = tmp_path / "split_variety_strm"
    cn_dir = strm_root / "国产综艺" / "哈哈哈哈哈·特别篇 (2026) {tmdb-344809}"
    kr_dir = strm_root / "外语综艺" / "恋爱兄妹 (2024) {tmdb-247085}"
    cn_dir.mkdir(parents=True)
    kr_dir.mkdir(parents=True)
    (cn_dir / "pilot.strm").write_text("/remote/a.mkv", encoding="utf-8")
    (kr_dir / "pilot.strm").write_text("/remote/b.mkv", encoding="utf-8")
    assert qg._classify_work_dir_media_type(cn_dir, roots=(strm_root,)) == "电视剧"
    assert qg._classify_work_dir_media_type(kr_dir, roots=(strm_root,)) == "电视剧"
    assert "国产综艺" in subtitle_scope._TV_TYPES and "外语综艺" in subtitle_scope._TV_TYPES

    # 2. Real MP3 V3.3.3 rev-2 split policy: legacy.tv.d518cdd8faf09ff0 was renamed 综艺 -> 国产综艺,
    #    custom.tv.foreign_variety = 外语综艺, and 综艺 no longer exists in policy.categories.
    class FakeMediaType(Enum):
        MOVIE = "电影"
        TV = "电视剧"

    class FakeCat:
        def __init__(self, cid, name, media_type="电视剧"):
            self.id = cid
            self.name = name
            self.path = (name,)
            self.media_type = media_type

    split_cats = [
        FakeCat("legacy.tv.d518cdd8faf09ff0", "国产综艺"),
        FakeCat("custom.tv.foreign_variety", "外语综艺"),
    ]
    unsplit_cats = [
        FakeCat("legacy.tv.d518cdd8faf09ff0", "综艺"),
    ]
    policy_holder = {"cats": split_cats}

    fake_cat_schema = types.ModuleType("app.schemas.category")
    fake_cat_schema.ClassificationSelection = lambda **kw: types.SimpleNamespace(**kw)
    fake_cat_schema.ClassificationResult = lambda **kw: types.SimpleNamespace(**kw)
    monkeypatch.setitem(sys.modules, "app.schemas.category", fake_cat_schema)

    fake_ref_mod = types.ModuleType("app.application.classification.reference")
    fake_ref_mod.classification_category_resolver_snapshot = lambda: types.SimpleNamespace(
        _active_policy=lambda: types.SimpleNamespace(categories=policy_holder["cats"])
    )
    monkeypatch.setitem(sys.modules, "app.application.classification.reference", fake_ref_mod)

    fake_rules_mod = types.ModuleType("app.application.rules")

    def _groups_for_media(media, group_names):
        cat = getattr(media, "category", "")
        return [g for g in group_names if g == cat]

    fake_rules_mod.RuleHelper = lambda: types.SimpleNamespace(get_rule_group_by_media=_groups_for_media)
    monkeypatch.setitem(sys.modules, "app.application.rules", fake_rules_mod)
    monkeypatch.setattr(sys.modules["app.schemas.types"], "MediaType", FakeMediaType, raising=False)
    monkeypatch.setattr(sys.modules["app.sdk.media"], "TorrentInfo", lambda **kw: types.SimpleNamespace(pri_order=0, **kw), raising=False)

    tmdb_calls = []

    class FakeTmdbChain:
        def tmdb_info(self, tmdbid=None, mtype=None):
            tmdb_calls.append((tmdbid, mtype))
            if tmdbid == 247085:
                return {"origin_country": ["KR"], "original_language": "ko"}
            if tmdbid == 344809:
                return {"origin_country": ["CN"], "original_language": "zh"}
            return {}

    fake_tmdb_mod = types.ModuleType("app.chain.tmdb")
    fake_tmdb_mod.TmdbChain = FakeTmdbChain
    monkeypatch.setitem(sys.modules, "app.chain.tmdb", fake_tmdb_mod)

    mp_host = modules.host.MPHost(config, chain=object(), extensions=(".mkv", ".strm"))
    seen_categories = []

    def _variety_filter(_groups, torrents, mediainfo=None):
        cat = getattr(mediainfo, "category", "")
        seen_categories.append((cat, getattr(mediainfo, "original_language", "")))
        for t in torrents:
            if cat == "国产综艺" and "-HHWEB" in t.title:
                t.pri_order = 100
                return [t]
            if cat == "外语综艺" and ("-MWeb" in t.title or "-UBWEB" in t.title):
                t.pri_order = 95
                return [t]
            if cat == "综艺":
                t.pri_order = 90
                return [t]
        return []

    fake_sc = types.SimpleNamespace(filter_torrents=_variety_filter)
    monkeypatch.setattr(mp_host, "_scoring_context", lambda: (fake_sc, ["国产综艺", "外语综艺"]))

    # A/B: Post-split domestic & foreign variety score directly with zero TMDB lookup
    assert mp_host.score_media_candidate(
        "HaHaHaHaHa.S01E03.2160p.TX.WEB-DL-HHWEB.mkv",
        {"type": "电视剧", "category": "国产综艺", "media_category_id": "legacy.tv.d518cdd8faf09ff0"},
    ) == 100
    assert seen_categories[-1] == ("国产综艺", "zh")

    assert mp_host.score_media_candidate(
        "My.Siblings.Romance.S02E05.1080p.friDay.WEB-DL-MWeb.mkv",
        {"type": "电视剧", "category": "外语综艺", "media_category_id": "custom.tv.foreign_variety"},
    ) == 95
    assert seen_categories[-1] == ("外语综艺", "")
    assert tmdb_calls == []

    # C: Pre-split foreign variety carrying reused legacy.tv.d518cdd8faf09ff0 + category="综艺"
    #    MUST disambiguate to 外语综艺 (NOT 国产综艺!) and cache the TMDB lookup.
    legacy_kr_ctx = {
        "type": "电视剧",
        "category": "综艺",
        "media_category_id": "legacy.tv.d518cdd8faf09ff0",
        "media_source": "themoviedb",
        "media_id": "247085",
    }
    assert mp_host.score_media_candidate("My.Siblings.Romance.S02E05.1080p.WEB-DL-MWeb.strm", legacy_kr_ctx) == 95
    assert mp_host.score_media_candidate("My.Siblings.Romance.S02E04.1080p.WEB-DL-UBWEB.mkv", legacy_kr_ctx) == 95
    assert seen_categories[-1] == ("外语综艺", "")
    assert tmdb_calls == [(247085, FakeMediaType.TV)]

    # D: Legacy /TvShows/综艺/ directory fallback for domestic variety resolves to 国产综艺
    legacy_cn_ctx = {
        "type": "电视剧",
        "category": "综艺",
        "media_source": "themoviedb",
        "media_id": "344809",
    }
    assert mp_host.score_media_candidate("HaHaHaHaHa.S01E03.2160p.WEB-DL-HHWEB.strm", legacy_cn_ctx) == 100
    assert seen_categories[-1] == ("国产综艺", "zh")

    # E: Unresolvable legacy 综艺 (no origin metadata, TMDB miss) fails open (None) instead of mis-scoring as 国产综艺
    assert mp_host.score_media_candidate(
        "Unknown.Variety.S01E01.1080p.WEB-DL-MWeb.mkv",
        {"type": "电视剧", "category": "综艺", "media_category_id": "legacy.tv.d518cdd8faf09ff0", "media_source": "themoviedb", "media_id": "999999"},
    ) is None

    # F: Mismatched pair (fresh category="外语综艺" with stale cat_id="legacy.tv.d518cdd8faf09ff0") obeys 外语综艺
    assert mp_host.score_media_candidate(
        "My.Siblings.Romance.S02E03.1080p.WEB-DL-MWeb.mkv",
        {"type": "电视剧", "category": "外语综艺", "media_category_id": "legacy.tv.d518cdd8faf09ff0"},
    ) == 95
    assert seen_categories[-1] == ("外语综艺", "")

    # G: Backward compatibility when host policy still uses single unsplit "综艺"
    policy_holder["cats"] = unsplit_cats
    monkeypatch.setattr(mp_host, "_scoring_context", lambda: (fake_sc, ["综艺"]))
    before_calls = len(tmdb_calls)
    assert mp_host.score_media_candidate(
        "Any.Variety.S01E01.1080p.WEB-DL-MWeb.mkv",
        {"type": "电视剧", "category": "综艺", "media_category_id": "legacy.tv.d518cdd8faf09ff0"},
    ) == 90
    assert len(tmdb_calls) == before_calls

    # 3. _collect_recent_handoff_baselines must NOT let stale sibling 综艺 / legacy.tv ID overwrite fresh 外语综艺
    class FakeStore:
        def recent_handed_off(self, _since):
            return [{
                "id": "job-old",
                "handed_off_at": 1000.0,
                "routing": {},
                "media": {
                    "title": "恋爱兄妹",
                    "type": "电视剧",
                    "category": "综艺",
                    "media_category_id": "legacy.tv.d518cdd8faf09ff0",
                    "media_source": "themoviedb",
                    "media_id": "247085",
                },
                "media_files": [],
                "files": [{"relative": "电视剧/综艺/恋爱兄妹 (2024) {tmdb-247085}/Season 2/My.Siblings.Romance.S02E05.1080p-MWeb.mkv"}],
            }]

    captured_ctxs = []

    def _record_scorer(_name, ctx):
        captured_ctxs.append(dict(ctx))
        return 95

    qg._collect_recent_handoff_baselines(
        FakeStore(),
        {"id": "job-new"},
        tupei=False,
        mtype="电视剧",
        media_source="themoviedb",
        media_id="247085",
        scorer=_record_scorer,
        default_ctx={"type": "电视剧", "category": "外语综艺", "media_category_id": "custom.tv.foreign_variety"},
    )
    assert len(captured_ctxs) == 1
    assert captured_ctxs[0].get("category") == "外语综艺"
    assert captured_ctxs[0].get("media_category_id") == "custom.tv.foreign_variety"

    # Even when default_ctx has only category="外语综艺" without media_category_id, stale sibling cat_id must NOT bleed through
    captured_ctxs.clear()
    qg._collect_recent_handoff_baselines(
        FakeStore(),
        {"id": "job-new"},
        tupei=False,
        mtype="电视剧",
        media_source="themoviedb",
        media_id="247085",
        scorer=_record_scorer,
        default_ctx={"type": "电视剧", "category": "外语综艺"},
    )
    assert len(captured_ctxs) == 1
    assert captured_ctxs[0].get("category") == "外语综艺"
    assert not captured_ctxs[0].get("media_category_id")


def test_v217_identical_library_duplicate_guard_partial_full_and_safety_boundaries(modules, config_values, tmp_path):
    """v2.1.7: Real-world 此刻的生活 E26 overlapping pack skips exact duplicate while allowing new/upgraded/deleted/FUSE-err cases."""
    config_values["cleanup_local"] = True
    config = modules.domain.Config.parse(config_values)
    store = modules.store.Store(tmp_path / "data")
    strm_root = tmp_path / "strm"
    cloud_media_root = tmp_path / "cloudnas" / "media"
    now = time.time()

    # 1. Partial overlapping HHWEB pack (real specimen: DDP.5.1 vs DDP 5.1 spacing rewrite by Symedia):
    #    E26 is already archived with identical byte size; E25 is ADWeb (different group/size); E27 is brand-new.
    e26_bytes = b"exact-hhweb-e26-payload" * 100
    e25_old_bytes = b"adweb-e25-old" * 90
    e25_new_bytes = b"hhweb-e25-new" * 110
    e27_bytes = b"hhweb-e27-new" * 105

    lib_e26 = _write_media(
        cloud_media_root / "TvShows/国产剧/此刻的生活 (2026) {tmdb-304083}/Season 1/此刻的生活.2026.S01E26.2160p.WEB-DL.DV.H.265.DDP 5.1-HHWEB.mkv",
        e26_bytes,
    )
    lib_e25 = _write_media(
        cloud_media_root / "TvShows/国产剧/此刻的生活 (2026) {tmdb-304083}/Season 1/此刻的生活.2026.S01E25.2160p.WEB-DL.DV.H.265.DDP 5.1-ADWeb.mkv",
        e25_old_bytes,
    )
    _write_strm(
        strm_root / "TvShows/国产剧/此刻的生活 (2026) {tmdb-304083}/Season 1/此刻的生活.2026.S01E26.2160p.WEB-DL.DV.H.265.DDP 5.1-HHWEB.strm",
        str(lib_e26),
        mtime=now - 86400,
    )
    _write_strm(
        strm_root / "TvShows/国产剧/此刻的生活 (2026) {tmdb-304083}/Season 1/此刻的生活.2026.S01E25.2160p.WEB-DL.DV.H.265.DDP 5.1-ADWeb.strm",
        str(lib_e25),
        mtime=now - 86400,
    )

    inc_e25 = _write_media(
        Path(config.local_root) / "电视剧/国产剧/此刻的生活 (2026) {tmdb-304083}/Season 1/此刻的生活.2026.S01E25.2160p.WEB-DL.DV.H.265.DDP.5.1-HHWEB.mkv",
        e25_new_bytes,
    )
    inc_e26 = _write_media(
        Path(config.local_root) / "电视剧/国产剧/此刻的生活 (2026) {tmdb-304083}/Season 1/此刻的生活.2026.S01E26.2160p.WEB-DL.DV.H.265.DDP.5.1-HHWEB.mkv",
        e26_bytes,
    )
    inc_e27 = _write_media(
        Path(config.local_root) / "电视剧/国产剧/此刻的生活 (2026) {tmdb-304083}/Season 1/此刻的生活.2026.S01E27.2160p.WEB-DL.DV.H.265.DDP.5.1-HHWEB.mkv",
        e27_bytes,
    )
    m_base = {"title": "此刻的生活", "type": "电视剧", "category": "国产剧", "media_source": "themoviedb", "media_id": "304083"}
    cands = [
        {"local": str(inc_e25), "history_id": 901, "media": {**m_base, "seasons": "S01", "episodes": "E25"}},
        {"local": str(inc_e26), "history_id": 902, "media": {**m_base, "seasons": "S01", "episodes": "E26"}},
        {"local": str(inc_e27), "history_id": 903, "media": {**m_base, "seasons": "S01", "episodes": "E27"}},
    ]
    job = store.observe(
        instance="SymediaBatchBridge", download_hash="a1" * 20, downloader="qbit",
        title="此刻的生活", history_id=901, routing=config.routing(), cleanup_local=True,
        media=m_base, handoff_layout="work",
    )
    cloud = FakeCloud()
    host = FakeHost([strm_root], lambda _j: list(_j.get("owned_candidates") or cands), origin_ts=now, cloud=cloud)
    saved = _run_until_settled(modules.engine.Engine(store, config, host, cloud, Event()), store, job["id"])

    assert saved["state"] == "handed_off"
    assert {Path(f["local"]).name for f in saved["files"]} == {inc_e25.name, inc_e27.name}
    assert {Path(f["local"]).name for f in saved["superseded_files"]} == {inc_e26.name}
    assert saved["superseded_files"][0]["superseded_detail"]["reason"] == "identical_library_duplicate"
    assert saved["superseded_files"][0]["superseded_detail"]["match_basis"] == "live_strm_stem_and_size"
    assert not cloud.exists("/115/Symedia待归档/此刻的生活 (2026) {tmdb-304083}/Season 1/" + inc_e26.name)
    assert cloud.exists("/115/Symedia待归档/此刻的生活 (2026) {tmdb-304083}/Season 1/" + inc_e25.name)
    assert cloud.exists("/115/Symedia待归档/此刻的生活 (2026) {tmdb-304083}/Season 1/" + inc_e27.name)
    # Cleanup removes local hardlinks for BOTH handed-off files and skipped duplicate E26
    modules.cleanup.cleanup(store, saved, config, Event())
    assert not inc_e26.exists() and not inc_e25.exists() and not inc_e27.exists()

    # 2. Full duplicate batch (1-file re-transfer of already archived E26) -> cancelled pre-upload, 0 upload calls
    inc_e26_again = _write_media(
        Path(config.local_root) / "电视剧/国产剧/此刻的生活 (2026) {tmdb-304083}/Season 1/此刻的生活.2026.S01E26.2160p.WEB-DL.DV.H.265.DDP.5.1-HHWEB.mkv",
        e26_bytes,
    )
    cands_full = [{"local": str(inc_e26_again), "history_id": 904, "media": {**m_base, "seasons": "S01", "episodes": "E26"}}]
    job_full = store.observe(
        instance="SymediaBatchBridge", download_hash="a2" * 20, downloader="qbit",
        title="此刻的生活", history_id=904, routing=config.routing(), cleanup_local=True,
        media=m_base, handoff_layout="work",
    )
    host_full = FakeHost([strm_root], lambda _j: cands_full, origin_ts=now + 60, cloud=cloud)
    modules.engine.Engine(store, config, host_full, cloud, Event()).process(job_full)
    saved_full = store.get(job_full["id"])
    assert saved_full["state"] == "cancelled"
    assert saved_full["completion_basis"] == "superseded_by_library"
    assert host_full.upload_calls == 0
    assert "Symedia 历史去重卡滞" in saved_full["message"]
    modules.cleanup.cleanup(store, saved_full, config, Event())
    assert not inc_e26_again.exists()

    # 3. Proof 2: Aggressive Symedia rename (stem differs) + prior handed_off batch exact work subpath/size + live library target same size -> SKIPPED
    renamed_bytes = b"renamed-ep-payload" * 80
    lib_renamed = _write_media(
        cloud_media_root / "TvShows/国产剧/改名测试 (2026) {tmdb-9001}/Season 1/改名测试 - S01E03 - 终极版.mkv",
        renamed_bytes,
    )
    _write_strm(
        strm_root / "TvShows/国产剧/改名测试 (2026) {tmdb-9001}/Season 1/改名测试 - S01E03 - 终极版.strm",
        str(lib_renamed),
        mtime=now - 7200,
    )
    prior_job = store.observe(
        instance="SymediaBatchBridge", download_hash="a3" * 20, downloader="qbit",
        title="改名测试", history_id=905, routing=config.routing(), cleanup_local=False,
        media={"title": "改名测试", "type": "电视剧", "media_source": "themoviedb", "media_id": "9001"},
        handoff_layout="work",
    )
    prior_job.update(
        state="handed_off",
        handed_off_at=now - 7200,
        files=[{
            "relative": "电视剧/国产剧/改名测试 (2026) {tmdb-9001}/Season 1/改名测试.2026.S01E03.2160p.WEB-DL.DV-HHWEB.mkv",
            "size": len(renamed_bytes),
            "sha1": sha1(renamed_bytes).hexdigest(),
        }],
        work_handoffs=[{
            "source": "/115/MP暂存/" + prior_job["id"] + "/电视剧/国产剧/改名测试 (2026) {tmdb-9001}",
            "destination": "/115/Symedia待归档/改名测试 (2026) {tmdb-9001}",
            "prefix": "电视剧/国产剧/改名测试 (2026) {tmdb-9001}",
            "id": "900101",
            "tmdbid": "9001",
            "phase": "arrived",
            "files": [{
                "relative": "Season 1/改名测试.2026.S01E03.2160p.WEB-DL.DV-HHWEB.mkv",
                "size": len(renamed_bytes),
                "sha1": sha1(renamed_bytes).hexdigest(),
            }],
            "cleanup": {"done": True},
        }],
    )
    store.save(prior_job)
    inc_renamed = _write_media(
        Path(config.local_root) / "电视剧/国产剧/改名测试 (2026) {tmdb-9001}/Season 1/改名测试.2026.S01E03.2160p.WEB-DL.DV-HHWEB.mkv",
        renamed_bytes,
    )
    m_ren = {"title": "改名测试", "type": "电视剧", "category": "国产剧", "media_source": "themoviedb", "media_id": "9001"}
    job_ren = store.observe(
        instance="SymediaBatchBridge", download_hash="a4" * 20, downloader="qbit",
        title="改名测试", history_id=906, routing=config.routing(), cleanup_local=False,
        media=m_ren, handoff_layout="work",
    )
    host_ren = FakeHost(
        [strm_root],
        lambda _j: [{"local": str(inc_renamed), "history_id": 906, "media": m_ren}],
        origin_ts=now,
        cloud=cloud,
    )
    modules.engine.Engine(store, config, host_ren, cloud, Event()).process(job_ren)
    saved_ren = store.get(job_ren["id"])
    assert saved_ren["state"] == "cancelled"
    assert saved_ren["superseded_by"][0]["match_basis"] == "handed_off_path_and_live_size"
    assert saved_ren["superseded_by"][0]["prior_batch"] == prior_job["id"]

    # 4. Safety boundary A: User deleted library target from 115 (and prior handoff > 10m ago & cleaned) -> ALLOWED!
    lib_renamed.unlink()
    job_redl = store.observe(
        instance="SymediaBatchBridge", download_hash="a5" * 20, downloader="qbit",
        title="改名测试", history_id=907, routing=config.routing(), cleanup_local=False,
        media=m_ren, handoff_layout="work",
    )
    cloud_redl = FakeCloud()
    host_redl = FakeHost(
        [strm_root],
        lambda _j: [{"local": str(inc_renamed), "history_id": 907, "media": m_ren}],
        origin_ts=now + 100,
        cloud=cloud_redl,
    )
    saved_redl = _run_until_settled(modules.engine.Engine(store, config, host_redl, cloud_redl, Event()), store, job_redl["id"])
    assert saved_redl["state"] == "handed_off"

    # 5. Safety boundary B: PROPER/REPACK with different byte size (same episode, newer grab) -> ALLOWED!
    # Mark batch #1's work_handoff as consumed/cleaned by Symedia so work_blocker allows next handoff for same work.
    j1 = store.get(job["id"])
    j1["work_handoffs"][0]["cleanup"] = {"done": True}
    store.save(j1)
    repack_bytes = e26_bytes + b"-proper-fix"
    inc_repack = _write_media(
        Path(config.local_root) / "电视剧/国产剧/此刻的生活 (2026) {tmdb-304083}/Season 1/此刻的生活.2026.S01E26.2160p.WEB-DL.DV.H.265.DDP.5.1-HHWEB.mkv",
        repack_bytes,
    )
    job_repack = store.observe(
        instance="SymediaBatchBridge", download_hash="a6" * 20, downloader="qbit",
        title="此刻的生活", history_id=908, routing=config.routing(), cleanup_local=False,
        media=m_base, handoff_layout="work",
    )
    cloud_repack = FakeCloud()
    host_repack = FakeHost(
        [strm_root],
        lambda _j: [{"local": str(inc_repack), "history_id": 908, "media": m_base}],
        origin_ts=now + 200,
        cloud=cloud_repack,
    )
    saved_repack = _run_until_settled(modules.engine.Engine(store, config, host_repack, cloud_repack, Event()), store, job_repack["id"])
    assert saved_repack["state"] == "handed_off"

    # 6. Proof 3: Rapid back-to-back overlapping batch within 10m sync lag (before STRM exists) -> SKIPPED!
    inc_e27_again = _write_media(
        Path(config.local_root) / "电视剧/国产剧/此刻的生活 (2026) {tmdb-304083}/Season 1/此刻的生活.2026.S01E27.2160p.WEB-DL.DV.H.265.DDP.5.1-HHWEB.mkv",
        e27_bytes,
    )
    job_sync_dup = store.observe(
        instance="SymediaBatchBridge", download_hash="a7" * 20, downloader="qbit",
        title="此刻的生活", history_id=909, routing=config.routing(), cleanup_local=False,
        media=m_base, handoff_layout="work",
    )
    host_sync_dup = FakeHost(
        [strm_root],
        lambda _j: [{"local": str(inc_e27_again), "history_id": 909, "media": m_base}],
        origin_ts=now + 300,
        cloud=cloud_repack,
    )
    modules.engine.Engine(store, config, host_sync_dup, cloud_repack, Event()).process(job_sync_dup)
    saved_sync_dup = store.get(job_sync_dup["id"])
    assert saved_sync_dup["state"] == "cancelled"
    assert saved_sync_dup["superseded_by"][0]["match_basis"] == "recent_handed_off_exact_path"

    # 7. Safety boundary C: Genuine upgrade (1080p -> 2160p DV, even with identical byte size) -> ALLOWED!
    same_size_bytes = b"x" * 4096
    lib_1080 = _write_media(
        cloud_media_root / "TvShows/国产剧/升级测试 (2026) {tmdb-9002}/Season 1/升级测试.2026.S01E01.1080p.WEB-DL-HHWEB.mkv",
        same_size_bytes,
    )
    _write_strm(
        strm_root / "TvShows/国产剧/升级测试 (2026) {tmdb-9002}/Season 1/升级测试.2026.S01E01.1080p.WEB-DL-HHWEB.strm",
        str(lib_1080),
        mtime=now - 3600,
    )
    inc_4k_dv = _write_media(
        Path(config.local_root) / "电视剧/国产剧/升级测试 (2026) {tmdb-9002}/Season 1/升级测试.2026.S01E01.2160p.WEB-DL.DV-HHWEB.mkv",
        same_size_bytes,
    )
    m_upg = {"title": "升级测试", "type": "电视剧", "category": "国产剧", "media_source": "themoviedb", "media_id": "9002"}
    job_upg = store.observe(
        instance="SymediaBatchBridge", download_hash="a8" * 20, downloader="qbit",
        title="升级测试", history_id=910, routing=config.routing(), cleanup_local=False,
        media=m_upg, handoff_layout="work",
    )
    cloud_upg = FakeCloud()
    host_upg = FakeHost(
        [strm_root],
        lambda _j: [{"local": str(inc_4k_dv), "history_id": 910, "media": m_upg}],
        origin_ts=now + 400,
        cloud=cloud_upg,
    )
    saved_upg = _run_until_settled(modules.engine.Engine(store, config, host_upg, cloud_upg, Event()), store, job_upg["id"])
    assert saved_upg["state"] == "handed_off"


def test_v217_auditor_edge_cases_cleanup_inbox_fuse_sha1_prefix_tupei_nulls(modules, config_values, tmp_path, monkeypatch):
    """v2.1.7 auditor hardening: Proof 3 cleanup_inbox/released/ordering, FUSE fail-open, Checkpoint 2 SHA1, subtitle, tupei, cd2_prefix, size=0, JSON nulls."""
    now = time.time()

    # A. cleanup_inbox=False + 30-day-old handed_off (cleanup.done=False) + deleted 115 target -> MUST ALLOW re-download!
    cfg_no_clean = {**config_values, "cleanup_inbox": False, "cleanup_local": False}
    config_nc = modules.domain.Config.parse(cfg_no_clean)
    store = modules.store.Store(tmp_path / "data_edge")
    strm_root = tmp_path / "strm_edge"
    cloud_media = tmp_path / "cloud_edge" / "media"
    (cloud_media / "TvShows").mkdir(parents=True)

    payload_a = b"deleted-30d-ago-payload" * 60
    old_job = store.observe(
        instance="SymediaBatchBridge", download_hash="b1" * 20, downloader="qbit",
        title="旧剧重下", history_id=1001, routing=config_nc.routing(), cleanup_local=False,
        media={"title": "旧剧重下", "type": "电视剧", "media_source": "themoviedb", "media_id": "9101"},
        handoff_layout="work",
    )
    old_job.update(
        state="handed_off",
        handed_off_at=now - 30 * 86400,
        files=[{
            "relative": "电视剧/国产剧/旧剧重下 (2026) {tmdb-9101}/Season 1/旧剧重下.2026.S01E01.2160p.WEB-DL.DV-HHWEB.mkv",
            "size": len(payload_a),
            "sha1": sha1(payload_a).hexdigest(),
        }],
        work_handoffs=[{
            "source": "/115/MP暂存/" + old_job["id"] + "/电视剧/国产剧/旧剧重下 (2026) {tmdb-9101}",
            "destination": "/115/Symedia待归档/旧剧重下 (2026) {tmdb-9101}",
            "prefix": "电视剧/国产剧/旧剧重下 (2026) {tmdb-9101}",
            "id": "910101",
            "tmdbid": "9101",
            "phase": "arrived",
            "files": [{
                "relative": "Season 1/旧剧重下.2026.S01E01.2160p.WEB-DL.DV-HHWEB.mkv",
                "size": len(payload_a),
                "sha1": sha1(payload_a).hexdigest(),
            }],
            "cleanup": {"done": False},
        }],
    )
    store.save(old_job)  # Note: store.save refreshes `updated = now` even though handed_off_at = now - 30d!

    inc_a = _write_media(
        Path(config_nc.local_root) / "电视剧/国产剧/旧剧重下 (2026) {tmdb-9101}/Season 1/旧剧重下.2026.S01E01.2160p.WEB-DL.DV-HHWEB.mkv",
        payload_a,
    )
    m_a = {"title": "旧剧重下", "type": "电视剧", "category": "国产剧", "media_source": "themoviedb", "media_id": "9101"}
    redl_job = store.observe(
        instance="SymediaBatchBridge", download_hash="b2" * 20, downloader="qbit",
        title="旧剧重下", history_id=1002, routing=config_nc.routing(), cleanup_local=False,
        media=m_a, handoff_layout="work",
    )
    cloud_a = FakeCloud()
    host_a = FakeHost([strm_root], lambda _j: [{"local": str(inc_a), "history_id": 1002, "media": m_a}], origin_ts=now, cloud=cloud_a)
    # Note: work_blocker blocks only if cleanup_enabled is True/holding, so simulate old_job as released for handoff or verify pre-upload NOT cancelled!
    modules.engine.Engine(store, config_nc, host_a, cloud_a, Event()).process(redl_job)
    assert store.get(redl_job["id"])["state"] != "cancelled", "cleanup_inbox=False 30d-old handoff must NOT falsely cancel deleted re-download"

    # B. cleanup_inbox=True + work_release_valid=True (already moved out of Symedia inbox, 20m old) + deleted target -> MUST ALLOW!
    cfg_clean = {**config_values, "cleanup_inbox": True, "cleanup_local": True}
    config_c = modules.domain.Config.parse(cfg_clean)
    payload_b = b"released-holding-payload" * 55
    rel_job = store.observe(
        instance="SymediaBatchBridge", download_hash="b3" * 20, downloader="qbit",
        title="退役放行", history_id=1003, routing=config_c.routing(), cleanup_local=False,
        media={"title": "退役放行", "type": "电视剧", "media_source": "themoviedb", "media_id": "9102"},
        handoff_layout="work",
    )
    unit_b = {
        "source": "/115/MP暂存/" + rel_job["id"] + "/电视剧/国产剧/退役放行 (2026) {tmdb-9102}",
        "destination": "/115/Symedia待归档/退役放行 (2026) {tmdb-9102}",
        "prefix": "电视剧/国产剧/退役放行 (2026) {tmdb-9102}",
        "id": "910201",
        "tmdbid": "9102",
        "phase": "arrived",
        "files": [{
            "relative": "Season 1/退役放行.2026.S01E01.2160p.WEB-DL.DV-HHWEB.mkv",
            "size": len(payload_b),
            "sha1": sha1(payload_b).hexdigest(),
        }],
    }
    unit_b["cleanup"] = {
        "done": False,
        "phase": "holding",
        "id": "910201",
        "released_directory_id": "910201",
        "inbox_released_at": now - 900,
        "source": unit_b["destination"],
        "holding": store.work_holding_path(rel_job, unit_b, "work0"),
    }
    rel_job.update(state="handed_off", handed_off_at=now - 1200, work_handoffs=[unit_b], files=[{
        "relative": "电视剧/国产剧/退役放行 (2026) {tmdb-9102}/Season 1/退役放行.2026.S01E01.2160p.WEB-DL.DV-HHWEB.mkv",
        "size": len(payload_b),
        "sha1": sha1(payload_b).hexdigest(),
    }])
    store.save(rel_job)
    assert store.work_release_valid(rel_job, unit_b, 0) is True
    inc_b = _write_media(
        Path(config_c.local_root) / "电视剧/国产剧/退役放行 (2026) {tmdb-9102}/Season 1/退役放行.2026.S01E01.2160p.WEB-DL.DV-HHWEB.mkv",
        payload_b,
    )
    m_b = {"title": "退役放行", "type": "电视剧", "category": "国产剧", "media_source": "themoviedb", "media_id": "9102"}
    job_b2 = store.observe(
        instance="SymediaBatchBridge", download_hash="b4" * 20, downloader="qbit",
        title="退役放行", history_id=1004, routing=config_c.routing(), cleanup_local=False,
        media=m_b, handoff_layout="work",
    )
    cloud_b = FakeCloud()
    host_b = FakeHost([strm_root], lambda _j: [{"local": str(inc_b), "history_id": 1004, "media": m_b}], origin_ts=now, cloud=cloud_b)
    saved_b2 = _run_until_settled(modules.engine.Engine(store, config_c, host_b, cloud_b, Event()), store, job_b2["id"])
    assert saved_b2["state"] == "handed_off"

    # C. Explicit JSON null in work_handoffs + old stuck batch updated=now must NOT mask fresh 2-min handoff
    import sqlite3
    null_job = store.observe(
        instance="SymediaBatchBridge", download_hash="b5" * 20, downloader="qbit",
        title="空字段兼容", history_id=1005, routing=config_c.routing(), cleanup_local=False,
        handoff_layout="work",
    )
    with sqlite3.connect(store.path) as db:
        db.execute(
            "UPDATE batches SET state='handed_off', body=? WHERE id=?",
            ('{"id":"' + null_job["id"] + '","state":"handed_off","routing":{"inbox":"/Symedia待归档","cd2_prefix":"/115"},"work_handoffs":null,"files":null}', null_job["id"]),
        )
    # Must not raise TypeError/OperationalError
    assert store.find_handed_off_duplicate(
        {"id": "other"}, routing_inbox="/Symedia待归档", relative="x.mkv", size=1234, cd2_prefix="/115"
    ) is None

    # D. FUSE OSError & empty /media mount -> Proof 1/2 MUST fail-open (ALLOW, never skip!)
    fuse_bytes = b"fuse-flaky-bytes" * 40
    fuse_target = _write_media(
        cloud_media / "TvShows/国产剧/抖动剧 (2026) {tmdb-9103}/Season 1/抖动剧.2026.S01E01.2160p.WEB-DL.DV-HHWEB.mkv",
        fuse_bytes,
    )
    _write_strm(
        strm_root / "TvShows/国产剧/抖动剧 (2026) {tmdb-9103}/Season 1/抖动剧.2026.S01E01.2160p.WEB-DL.DV-HHWEB.strm",
        str(fuse_target),
        mtime=now - 3600,
    )
    inc_fuse = _write_media(
        Path(config_c.local_root) / "电视剧/国产剧/抖动剧 (2026) {tmdb-9103}/Season 1/抖动剧.2026.S01E01.2160p.WEB-DL.DV-HHWEB.mkv",
        fuse_bytes,
    )
    m_fuse = {"title": "抖动剧", "type": "电视剧", "category": "国产剧", "media_source": "themoviedb", "media_id": "9103"}
    real_is_file = Path.is_file

    def flaky_fuse(self):
        if "抖动剧" in str(self) and "cloud_edge" in str(self):
            raise OSError("Transport endpoint is not connected")
        return real_is_file(self)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "is_file", flaky_fuse)
        job_fuse = store.observe(
            instance="SymediaBatchBridge", download_hash="b6" * 20, downloader="qbit",
            title="抖动剧", history_id=1006, routing=config_c.routing(), cleanup_local=False,
            media=m_fuse, handoff_layout="work",
        )
        cloud_f = FakeCloud()
        host_f = FakeHost([strm_root], lambda _j: [{"local": str(inc_fuse), "history_id": 1006, "media": m_fuse}], origin_ts=now, cloud=cloud_f)
        saved_f = _run_until_settled(modules.engine.Engine(store, config_c, host_f, cloud_f, Event()), store, job_fuse["id"])
        assert saved_f["state"] == "handed_off", "FUSE OSError must fail-open for duplicate skip"

    # E. cd2_prefix migration (/115/Symedia待归档 -> /Symedia待归档) still hits Proof 2 when library target alive
    mig_bytes = b"prefix-migrated-bytes" * 45
    lib_mig = _write_media(
        cloud_media / "TvShows/国产剧/前缀迁移 (2026) {tmdb-9104}/Season 1/前缀迁移 - S01E02 - 重命名.mkv",
        mig_bytes,
    )
    _write_strm(
        strm_root / "TvShows/国产剧/前缀迁移 (2026) {tmdb-9104}/Season 1/前缀迁移 - S01E02 - 重命名.strm",
        str(lib_mig),
        mtime=now - 7200,
    )
    old_pref_routing = {**config_c.routing(), "cd2_prefix": "/115", "inbox": "/115/Symedia待归档"}
    prior_mig = store.observe(
        instance="SymediaBatchBridge", download_hash="b7" * 20, downloader="qbit",
        title="前缀迁移", history_id=1007, routing=old_pref_routing, cleanup_local=False,
        handoff_layout="work",
    )
    prior_mig.update(
        state="handed_off",
        handed_off_at=now - 7200,
        work_handoffs=[{
            "source": "/115/MP暂存/" + prior_mig["id"] + "/电视剧/国产剧/前缀迁移 (2026) {tmdb-9104}",
            "destination": "/115/Symedia待归档/前缀迁移 (2026) {tmdb-9104}",
            "prefix": "电视剧/国产剧/前缀迁移 (2026) {tmdb-9104}",
            "id": "910401",
            "tmdbid": "9104",
            "phase": "arrived",
            "files": [{
                "relative": "Season 1/前缀迁移.2026.S01E02.2160p.WEB-DL.DV-HHWEB.mkv",
                "size": len(mig_bytes),
                "sha1": sha1(mig_bytes).hexdigest(),
            }],
            "cleanup": {"done": True},
        }],
        files=[{
            "relative": "电视剧/国产剧/前缀迁移 (2026) {tmdb-9104}/Season 1/前缀迁移.2026.S01E02.2160p.WEB-DL.DV-HHWEB.mkv",
            "size": len(mig_bytes),
            "sha1": sha1(mig_bytes).hexdigest(),
        }],
    )
    store.save(prior_mig)
    new_pref_cfg = modules.domain.Config.parse({**cfg_clean, "cd2_prefix": "/", "inbox": "/Symedia待归档"})
    inc_mig = _write_media(
        Path(new_pref_cfg.local_root) / "电视剧/国产剧/前缀迁移 (2026) {tmdb-9104}/Season 1/前缀迁移.2026.S01E02.2160p.WEB-DL.DV-HHWEB.mkv",
        mig_bytes,
    )
    m_mig = {"title": "前缀迁移", "type": "电视剧", "category": "国产剧", "media_source": "themoviedb", "media_id": "9104"}
    job_mig = store.observe(
        instance="SymediaBatchBridge", download_hash="b8" * 20, downloader="qbit",
        title="前缀迁移", history_id=1008, routing=new_pref_cfg.routing(), cleanup_local=False,
        media=m_mig, handoff_layout="work",
    )
    host_mig = FakeHost([strm_root], lambda _j: [{"local": str(inc_mig), "history_id": 1008, "media": m_mig}], origin_ts=now, cloud=FakeCloud())
    modules.engine.Engine(store, new_pref_cfg, host_mig, host_mig.cloud, Event()).process(job_mig)
    assert store.get(job_mig["id"])["state"] == "cancelled"
    assert store.get(job_mig["id"])["superseded_by"][0]["match_basis"] == "handed_off_path_and_live_size"

    # F. Checkpoint 2 SHA1 mismatch (same byte size, different content!) -> ALLOWED, while SHA1 match -> quarantined & cancelled
    same_len_v1 = b"A" * 2048
    same_len_v2 = b"B" * 2048
    lib_ck2 = _write_media(
        cloud_media / "TvShows/国产剧/校验二 (2026) {tmdb-9105}/Season 1/校验二 - S01E01 - 归档.mkv",
        same_len_v1,
    )
    _write_strm(
        strm_root / "TvShows/国产剧/校验二 (2026) {tmdb-9105}/Season 1/校验二 - S01E01 - 归档.strm",
        str(lib_ck2),
        mtime=now - 7200,
    )
    prior_ck2 = store.observe(
        instance="SymediaBatchBridge", download_hash="b9" * 20, downloader="qbit",
        title="校验二", history_id=1009, routing=config_c.routing(), cleanup_local=False,
        handoff_layout="work",
    )
    prior_ck2.update(
        state="handed_off",
        handed_off_at=now - 7200,
        work_handoffs=[{
            "source": "/115/MP暂存/" + prior_ck2["id"] + "/电视剧/国产剧/校验二 (2026) {tmdb-9105}",
            "destination": "/115/Symedia待归档/校验二 (2026) {tmdb-9105}",
            "prefix": "电视剧/国产剧/校验二 (2026) {tmdb-9105}",
            "id": "910501",
            "tmdbid": "9105",
            "phase": "arrived",
            "files": [{
                "relative": "Season 1/校验二.2026.S01E01.2160p.WEB-DL.DV-HHWEB.mkv",
                "size": len(same_len_v1),
                "sha1": sha1(same_len_v1).hexdigest(),
            }],
            "cleanup": {"done": True},
        }],
        files=[{
            "relative": "电视剧/国产剧/校验二 (2026) {tmdb-9105}/Season 1/校验二.2026.S01E01.2160p.WEB-DL.DV-HHWEB.mkv",
            "size": len(same_len_v1),
            "sha1": sha1(same_len_v1).hexdigest(),
        }],
    )
    store.save(prior_ck2)
    # Direct Checkpoint 2 evaluation with SHA1 mismatch must allow; SHA1 match must block
    inc_ck2_v2 = _write_media(
        Path(config_c.local_root) / "电视剧/国产剧/校验二 (2026) {tmdb-9105}/Season 1/校验二.2026.S01E01.2160p.WEB-DL.DV-HHWEB.mkv",
        same_len_v2,
    )
    m_ck2 = {"title": "校验二", "type": "电视剧", "category": "国产剧", "media_source": "themoviedb", "media_id": "9105"}
    dec_diff_sha = modules.quality_gate.evaluate_candidates(
        {"id": "job-ck2-diff", "routing": config_c.routing(), "media": m_ck2, "created": now},
        [{"local": str(inc_ck2_v2), "media": m_ck2, "size": len(same_len_v2), "sha1": sha1(same_len_v2).hexdigest()}],
        config_c, FakeHost([strm_root], lambda _j: [], origin_ts=now), store,
    )
    assert dec_diff_sha["mode"] == "allow", "Different SHA1 must NOT be skipped even with identical size/path"
    dec_same_sha = modules.quality_gate.evaluate_candidates(
        {"id": "job-ck2-same", "routing": config_c.routing(), "media": m_ck2, "created": now},
        [{"local": str(inc_ck2_v2), "media": m_ck2, "size": len(same_len_v1), "sha1": sha1(same_len_v1).hexdigest()}],
        config_c, FakeHost([strm_root], lambda _j: [], origin_ts=now), store,
    )
    assert dec_same_sha["mode"] == "full"
    assert dec_same_sha["details"][0]["reason"] == "identical_library_duplicate"

    # G. Tupei route isolation & accompanying subtitle pruning & size=0 fail-open
    tupei_cfg = modules.domain.Config.parse({
        **cfg_clean,
        "local_root": str(tmp_path / "tupeitemp"),
        "inbox": "/115/transfer/tupei",
        "staging": "/MP暂存/涂佩",
    })
    inc_tupei = _write_media(
        Path(tupei_cfg.local_root) / "电视剧/国产剧/前缀迁移 (2026) {tmdb-9104}/Season 1/前缀迁移.2026.S01E02.2160p.WEB-DL.DV-HHWEB.mkv",
        mig_bytes,
    )
    dec_tupei = modules.quality_gate.evaluate_candidates(
        {"id": "job-tupei", "routing": tupei_cfg.routing(), "route_name": "涂佩", "media": m_mig, "created": now},
        [{"local": str(inc_tupei), "media": m_mig}],
        tupei_cfg, FakeHost([strm_root], lambda _j: [], origin_ts=now), store,
    )
    assert dec_tupei["mode"] == "allow", "Tupei route must be isolated from main library duplicates"

    # Duplicate episode + scoped subtitle in partial batch -> subtitle pruned alongside duplicate video
    sub_dup_bytes = b"ep-dup-with-sub" * 70
    lib_sub_ep = _write_media(
        cloud_media / "TvShows/国产剧/字幕测试 (2026) {tmdb-9106}/Season 1/字幕测试.2026.S01E01.2160p.WEB-DL.DV-HHWEB.mkv",
        sub_dup_bytes,
    )
    _write_strm(
        strm_root / "TvShows/国产剧/字幕测试 (2026) {tmdb-9106}/Season 1/字幕测试.2026.S01E01.2160p.WEB-DL.DV-HHWEB.strm",
        str(lib_sub_ep),
        mtime=now - 3600,
    )
    inc_s_e1 = _write_media(
        Path(config_c.local_root) / "电视剧/国产剧/字幕测试 (2026) {tmdb-9106}/Season 1/字幕测试.2026.S01E01.2160p.WEB-DL.DV-HHWEB.mkv",
        sub_dup_bytes,
    )
    inc_s_sub1 = _write_media(
        Path(config_c.local_root) / "电视剧/国产剧/字幕测试 (2026) {tmdb-9106}/Season 1/字幕测试.2026.S01E01.2160p.WEB-DL.DV-HHWEB.chs.srt",
        b"1\n00:00:01,000 --> 00:00:02,000\nhi\n",
    )
    inc_s_e2 = _write_media(
        Path(config_c.local_root) / "电视剧/国产剧/字幕测试 (2026) {tmdb-9106}/Season 1/字幕测试.2026.S01E02.2160p.WEB-DL.DV-HHWEB.mkv",
        b"new-ep2-bytes" * 70,
    )
    m_sub = {"title": "字幕测试", "type": "电视剧", "category": "国产剧", "media_source": "themoviedb", "media_id": "9106"}
    dec_sub = modules.quality_gate.evaluate_candidates(
        {"id": "job-sub", "routing": config_c.routing(), "media": m_sub, "created": now},
        [
            {"local": str(inc_s_e1), "history_id": 1010, "media": {**m_sub, "seasons": "S01", "episodes": "E01"}},
            {"local": str(inc_s_sub1), "history_id": 1010, "media": {**m_sub, "seasons": "S01", "episodes": "E01"}},
            {"local": str(inc_s_e2), "history_id": 1011, "media": {**m_sub, "seasons": "S01", "episodes": "E02"}},
        ],
        config_c, FakeHost([strm_root], lambda _j: [], origin_ts=now), store,
    )
    assert dec_sub["mode"] == "partial"
    assert dec_sub["excluded_locals"] == {str(inc_s_e1), str(inc_s_sub1)}

    # size=0 boundary -> fail-open (ALLOWED)
    zero_file = _write_media(
        Path(config_c.local_root) / "电视剧/国产剧/字幕测试 (2026) {tmdb-9106}/Season 1/字幕测试.2026.S01E01.2160p.WEB-DL.DV-HHWEB.zero.mkv",
        b"",
    )
    dec_zero = modules.quality_gate.evaluate_candidates(
        {"id": "job-zero", "routing": config_c.routing(), "media": m_sub, "created": now},
        [{"local": str(zero_file), "media": m_sub}],
        config_c, FakeHost([strm_root], lambda _j: [], origin_ts=now), store,
    )
    assert dec_zero["mode"] == "allow"


def test_t17_v218_true_spec_scoring_blocks_cokemv_downgrade_and_preserves_blacklist(modules, config_values, tmp_path, monkeypatch):
    """Regression for Tulsa King S1/S2/S3 & anime VCB: true-spec scoring blocks 1080p downgrading 4K-COKEMV while keeping GeneralFilter blacklists at 1."""
    import sys
    import types
    from enum import Enum

    class FakeMediaType(Enum):
        MOVIE = "电影"
        TV = "电视剧"

    fake_rules_mod = types.ModuleType("app.application.rules")
    fake_rules_mod.RuleHelper = lambda: types.SimpleNamespace(get_rule_group_by_media=lambda media, group_names: list(group_names))
    monkeypatch.setitem(sys.modules, "app.application.rules", fake_rules_mod)
    monkeypatch.setattr(sys.modules["app.schemas.types"], "MediaType", FakeMediaType, raising=False)
    monkeypatch.setattr(sys.modules["app.sdk.media"], "TorrentInfo", lambda **kw: types.SimpleNamespace(pri_order=0, **kw), raising=False)

    config = modules.domain.Config.parse(config_values)
    mp_host = modules.host.MPHost(config, chain=object(), extensions=(".mkv", ".strm"))

    gf_blacklist = re.compile(
        r"(?:[-@]|\[|【)(?:SubsPlease|VARYG|BHYS|DBD|COLLECTiVE|SRVFI|HDSPad|DepWeb|Up[\s._\-]*to[\s._\-]*21°?C)(?=$|[\s\[\](){}【】@]|\.(?:mkv|mp4|ts)\b)"
        r"|(?<![A-Za-z0-9])(?:iPad|MiniBD|AV1|UPSCALE|720p|BDMV|BDISO|BD25|BD50)(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    raw_disc_re = re.compile(r"原[盘盤]|(?<![A-Za-z0-9])(?:original|full)[\s._\-]+disc(?![A-Za-z0-9])", re.IGNORECASE)
    disc_exempt_re = re.compile(r"(?<![A-Za-z0-9])(?:WEB[\s._/\-]*(?:DL|RIP)|REMUX|BDRIP|BRRIP|x26[45]|ENCODE)(?![A-Za-z0-9])", re.IGNORECASE)
    official_re = re.compile(r"(?i)[-@](?:MWeb|ADWeb|HHWEB|CHDWEB|CHDBits|QHstudIo)(?![A-Za-z0-9])")

    def realistic_filter(_groups, torrents, mediainfo=None):
        for t in torrents:
            title = t.title
            if gf_blacklist.search(title):
                continue
            if raw_disc_re.search(title) and not disc_exempt_re.search(title):
                continue
            if "VCB-Studio" in title:
                t.pri_order = 100
                return [t]
            if not official_re.search(title):
                continue
            if "Remux" in title and "1080p" in title:
                t.pri_order = 47
                return [t]
            if ("2160p" in title or "UHD" in title) and "WEB-DL" in title and ("DV" in title or "DoVi" in title):
                t.pri_order = 81
                return [t]
            if ("2160p" in title or "UHD" in title) and "WEB-DL" in title:
                t.pri_order = 30
                return [t]
            if "1080p" in title and "WEB-DL" in title:
                t.pri_order = 81 if getattr(mediainfo, "category", "") == "日番" else (14 if "DDP" in title else 13)
                return [t]
        return []

    fake_sc = types.SimpleNamespace(filter_torrents=realistic_filter)
    monkeypatch.setattr(mp_host, "_scoring_context", lambda: (fake_sc, ["欧美剧", "日番"]))

    tv_ctx = {"type": "电视剧", "category": "欧美剧"}
    anime_ctx = {"type": "电视剧", "category": "日番"}
    # Tulsa King real files: S3 -COKEMV=30, S2 group-less=30, S1 -Symedia Remux=47, S3 incoming 1080p=14/13
    assert mp_host.score_media_candidate("塔尔萨之王.2022.S03E02.2160p.Amazon Prime.WEB-DL.H.265.DDP 5.1-COKEMV.strm", tv_ctx) == 30
    assert mp_host.score_media_candidate("塔尔萨之王.2022.S02E01.2160p.SDR.H.265.24fps.DDP.5.1.strm", tv_ctx) == 30
    assert mp_host.score_media_candidate("塔尔萨之王.2022.S01E01.1080p.BluRay Remux.H.264.24fps.TrueHD 5.1-Symedia.strm", tv_ctx) == 47
    assert mp_host.score_media_candidate("塔尔萨之王.2022.S03E02.1080p.Amazon Prime.WEB-DL.H.264.DDP 5.1-CHDWEB.mkv", tv_ctx) == 14
    assert mp_host.score_media_candidate("塔尔萨之王.2022.S03E02.1080p.CATCHPLAY+.WEB-DL.H.264.AAC.2.0-MWeb.mkv", tv_ctx) == 13
    # Blacklisted groups & trash tags (including sourceless -HDSPad hitting space-separated WEB-DL probe) MUST stay 1
    assert mp_host.score_media_candidate("Show.2025.S01E01.2160p.H.265-HDSPad.strm", tv_ctx) == 1
    assert mp_host.score_media_candidate("Show.2025.S01E01.2160p.WEB-DL.H.265-DepWeb.strm", tv_ctx) == 1
    assert mp_host.score_media_candidate("Show.2025.S01E01.2160p.WEB-DL.H.265-Up to 21°C.strm", tv_ctx) == 1
    assert mp_host.score_media_candidate("Show.2025.S01E01.1080p.iPad.H.264-COKEMV.strm", tv_ctx) == 1
    assert mp_host.score_media_candidate("Show.2025.S01E01.720p.WEB-DL.H.264-COKEMV.strm", tv_ctx) == 1
    # P1-1: Raw disc / Chinese 原盘 / Full Disc must NEVER be rescued by synthetic WEB-DL probe
    assert mp_host.score_media_candidate("Movie.2024.2160p.蓝光原盘.strm", tv_ctx) == 1
    assert mp_host.score_media_candidate("Movie.2024.2160p.原盘.strm", tv_ctx) == 1
    assert mp_host.score_media_candidate("Movie.2024.2160p.Full.Disc.strm", tv_ctx) == 1
    assert mp_host.score_media_candidate("Movie.2024.2160p.Original.Disc.strm", tv_ctx) == 1
    # P1-2: Titles containing "Web", bare P2P "WEB" with DV/DDP, and UHD without 2160p resolve to true spec
    assert mp_host.score_media_candidate("The.Web.2024.S01E01.2160p.H.265.DDP.5.1.strm", tv_ctx) == 30
    assert mp_host.score_media_candidate("Cobweb.2023.S01E01.2160p.H.265.DDP.5.1.strm", tv_ctx) == 30
    assert mp_host.score_media_candidate("Tulsa.King.2022.S02E01.2160p.AMZN.WEB.DV.H.265.DDP.5.1-NTb.strm", tv_ctx) == 81
    assert mp_host.score_media_candidate("Tulsa.King.2022.S02E01.2160p.AMZN.WEB.DDP.5.1.H.265-FLUX.strm", tv_ctx) == 30
    assert mp_host.score_media_candidate("Movie.2024.UHD.H.265.DDP.5.1.strm", tv_ctx) == 30
    # Anime group-less 1080p must NOT forge VCB-Studio (stays 81 so genuine VCB 100 upgrades it)
    assert mp_host.score_media_candidate("Frieren.2023.S01E01.1080p.WEB-DL.H.265.AAC.strm", anime_ctx) == 81
    assert mp_host.score_media_candidate("Frieren.2023.S01E01.1080p.WEB-DL.H.265.AAC-SubsPlease.strm", anime_ctx) == 1
    assert mp_host.score_media_candidate("Frieren.2023.S01E01.1080p.BluRay.x265.FLAC-VCB-Studio.strm", anime_ctx) == 100

    # End-to-end quality_gate.evaluate_candidates: S3 1080p CHDWEB MUST be blocked against library 4K-COKEMV,
    # while S3 4K DV QHstudIo upgrades it cleanly; and S1 4K SDR HHWEB MUST be blocked against library 1080p Remux-Symedia!
    store = modules.store.Store(tmp_path / "data_t17")
    strm_root = tmp_path / "strm_t17"
    now = time.time()
    _write_strm(
        strm_root / "TvShows/欧美剧/塔尔萨之王 (2022) {tmdb-153312}/Season 3/塔尔萨之王.2022.S03E02.2160p.Amazon Prime.WEB-DL.H.265.DDP 5.1-COKEMV.strm",
        "/remote/only/115/media/TvShows/s3e2.mkv",
        mtime=now - 86400,
    )
    _write_strm(
        strm_root / "TvShows/欧美剧/塔尔萨之王 (2022) {tmdb-153312}/Season 1/塔尔萨之王.2022.S01E01.1080p.BluRay Remux.H.264.24fps.TrueHD 5.1-Symedia.strm",
        "/remote/only/115/media/TvShows/s1e1.mkv",
        mtime=now - 86400,
    )
    inc_s3_1080 = _write_media(
        Path(config.local_root) / "电视剧/欧美剧/塔尔萨之王 (2022) {tmdb-153312}/Season 3/塔尔萨之王.2022.S03E02.1080p.Amazon.WEB-DL.REPACK.H.264.DDP.5.1-CHDWEB.mkv",
        b"s3e2-1080p" * 100,
    )
    inc_s3_dv = _write_media(
        Path(config.local_root) / "电视剧/欧美剧/塔尔萨之王 (2022) {tmdb-153312}/Season 3/塔尔萨之王.2022.S03E02.2160p.Paramount+.WEB-DL.DV.HEVC-QHstudIo.mp4",
        b"s3e2-4k-dv" * 100,
    )
    inc_s1_sdr4k = _write_media(
        Path(config.local_root) / "电视剧/欧美剧/塔尔萨之王 (2022) {tmdb-153312}/Season 1/塔尔萨之王.2022.S01E01.2160p.Amazon.WEB-DL.HEVC.DDP.5.1-HHWEB.mkv",
        b"s1e1-4k-sdr" * 100,
    )
    m_tk = {"title": "塔尔萨之王", "type": "电视剧", "category": "欧美剧", "media_source": "themoviedb", "media_id": "153312"}
    host_eval = FakeHost([strm_root], lambda _j: [], origin_ts=now, score_fn=mp_host.score_media_candidate)

    dec_block_1080 = modules.quality_gate.evaluate_candidates(
        {"id": "job-s3-1080", "routing": config.routing(), "media": m_tk, "created": now},
        [{"local": str(inc_s3_1080), "history_id": 2001, "media": {**m_tk, "seasons": "S03", "episodes": "E02"}}],
        config, host_eval, store,
    )
    assert dec_block_1080["mode"] == "full"
    assert dec_block_1080["details"][0]["reason"] == "lower_priority"
    assert dec_block_1080["details"][0]["library_score"] == 30
    assert dec_block_1080["details"][0]["incoming_score"] == 14

    dec_allow_dv = modules.quality_gate.evaluate_candidates(
        {"id": "job-s3-dv", "routing": config.routing(), "media": m_tk, "created": now},
        [{"local": str(inc_s3_dv), "history_id": 2002, "media": {**m_tk, "seasons": "S03", "episodes": "E02"}}],
        config, host_eval, store,
    )
    assert dec_allow_dv["mode"] == "allow"

    dec_block_s1_sdr = modules.quality_gate.evaluate_candidates(
        {"id": "job-s1-sdr", "routing": config.routing(), "media": m_tk, "created": now},
        [{"local": str(inc_s1_sdr4k), "history_id": 2003, "media": {**m_tk, "seasons": "S01", "episodes": "E01"}}],
        config, host_eval, store,
    )
    assert dec_block_s1_sdr["mode"] == "full"
    assert dec_block_s1_sdr["details"][0]["reason"] == "lower_priority"
    assert dec_block_s1_sdr["details"][0]["library_score"] == 47
    assert dec_block_s1_sdr["details"][0]["incoming_score"] == 30







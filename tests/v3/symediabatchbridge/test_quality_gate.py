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

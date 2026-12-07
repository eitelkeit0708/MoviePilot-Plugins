"""Normal upload recovery through the production engine, ledger and V2 page."""
import json
from unittest.mock import Mock

import pytest

from test_batches import batch
from test_runtime_guardrails import clock, normal_pending, try_normal
from test_plugin_contract import plugin, add_job


@pytest.mark.parametrize('phase', ['prepared', 'uploading', 'complete'])
def test_known_multipart_continues_without_new_file_missing_observations(batch, clock, phase):
    job, entry = normal_pending(batch, clock)
    entry['normal_upload'] = {'phase': phase, 'upload_id': 'persisted-session', 'completed_bytes': 3}
    batch.store.save(job)
    batch.host.staged_file_present = Mock(side_effect=AssertionError('Not a completed-file ambiguity'))
    def resume(file, remote, checkpoint):
        assert file['normal_upload']['upload_id'] == 'persisted-session'
        assert batch.job()['files'][0]['normal_resume_requests'] == 1
        checkpoint()
        return {'size': file['size'], 'fileid': '987'}
    batch.host.upload_resumable = resume
    assert try_normal(batch, job, entry) == (1, False)
    assert entry['uploaded'] and entry['normal_requests'] == 1
    assert entry['instant_misses'] == 24 and not batch.host.uploads


@pytest.mark.parametrize('phase', ['completing', 'unavailable'])
def test_ambiguous_completion_or_expired_session_still_needs_three_native_checks(batch, clock, phase):
    job, entry = normal_pending(batch, clock)
    entry['normal_upload'] = {'phase': phase, 'upload_id': 'persisted-session'}
    batch.host.staged_file_present = Mock(return_value=False)
    def resume(file, remote, checkpoint):
        if phase == 'unavailable':
            assert 'normal_upload' not in file
            assert file['normal_retired_session']['upload_id'] == 'persisted-session'
        else:
            assert file['normal_upload']['upload_id'] == 'persisted-session'
        return {'size': file['size'], 'fileid': '987'}
    batch.host.upload_resumable = Mock(side_effect=resume)
    for _ in range(2):
        assert try_normal(batch, job, entry) == (1, True)
        assert try_normal(batch, job, entry) == (0, True)
        batch.host.upload_resumable.assert_not_called()
        clock.now += 300
    assert try_normal(batch, job, entry) == (1, False)
    assert entry['uploaded'] and batch.host.staged_file_present.call_count == 3


def test_part_network_retry_keeps_session_and_does_not_add_instant_miss(batch, clock, modules):
    from importlib import import_module
    errors = import_module(modules.engine.__package__ + '.cooldown')
    job, entry = normal_pending(batch, clock)
    entry['normal_upload'] = {'phase': 'uploading', 'upload_id': 'same', 'completed_bytes': 3}
    batch.host.upload_resumable = Mock(side_effect=errors.CloudRequestError('普通上传连接超时，保留断点', kind='network'))
    with pytest.raises(errors.CloudRequestError):
        try_normal(batch, job, entry)
    saved = batch.job()['files'][0]
    assert saved['normal_upload']['upload_id'] == 'same'
    assert saved['normal_upload']['completed_bytes'] == 3 and not saved['uploaded']
    assert saved['instant_misses'] == 24 and saved['instant_requests'] == 24
    assert saved['instant_next_at'] == clock.now + 60
    assert not batch.host.uploads


def test_resume_cannot_bypass_content_change_check(batch, clock, modules):
    job, entry = normal_pending(batch, clock)
    entry['normal_upload'] = {'phase': 'uploading', 'upload_id': 'same'}
    def changed(file, remote, checkpoint):
        from pathlib import Path
        Path(file['local']).write_bytes(b'replaced')
        return {'size': file['size'], 'fileid': '987'}
    batch.host.upload_resumable = changed
    with pytest.raises(modules.domain.BridgeError) as failure:
        try_normal(batch, job, entry)
    assert failure.value.review and not entry['uploaded']


def test_normal_progress_visible_in_list_and_detail_without_false_completion(plugin):
    p = plugin.p
    job = add_job(p)
    job.update(state='uploading', message='正在普通上传')
    job['files'] = [{'relative': '视频.mkv', 'size': 8 * 1024**2, 'sha1': 'a' * 40,
                     'instant_misses': 24, 'instant_requests': 24, 'normal_started_at': 1,
                     'normal_upload': {'phase': 'uploading', 'completed_bytes': 4 * 1024**2,
                                       'transferred_bytes': 6 * 1024**2, 'progress_at': 1,
                                       'parts': [{'number': 1, 'size': 4 * 1024**2, 'etag': 'one'}]}}]
    p._store.save(job)
    for detail in (False, True):
        if detail:
            p.view_records(plugin.modules.plugin.ViewRequest(key=job['id']))
        rendered = json.dumps(p.get_page(), ensure_ascii=False)
        assert '75.0%' in rendered and '已确认 4.00 MiB / 8.00 MiB' in rendered
        assert '普通上传中' in rendered and 'VProgressLinear' in rendered
        assert '普通上传完成' not in rendered


def test_resume_does_not_repeat_fallback_notification(batch, clock):
    job, entry = normal_pending(batch, clock)
    entry['normal_upload'] = {'phase': 'uploading', 'upload_id': 'same'}
    batch.store.save(job)
    before = batch.store.notice_counts(batch.id)
    batch.host.upload_resumable = Mock(return_value={'size': entry['size'], 'fileid': '987'})
    try_normal(batch, job, entry)
    assert batch.store.notice_counts(batch.id) == before


def test_lost_completion_rechecks_then_resumes_actual_uploader(batch, clock, modules, monkeypatch):
    import importlib
    import sys
    from test_normal_upload import fake_oss, Ops, RecordingBucket, PartInfo, normal_init, token, resume, RequestError, ReadTimeout
    monkeypatch.setitem(sys.modules, 'oss2', fake_oss())
    normal = importlib.import_module(modules.engine.__package__ + '.normal_upload')
    monkeypatch.setattr(normal, 'PART_SIZE', 4)
    job, entry = normal_pending(batch, clock)
    entry['normal_requests'] = 0
    bucket = RecordingBucket(complete_fail=RequestError(ReadTimeout('not-for-logs')))
    ops = Ops(modules, normal_init(), token(), resume())
    batch.host.upload_resumable = lambda file, remote, checkpoint: normal.upload(
        ops, '123', file, remote, checkpoint, batch.stop, bucket_factory=lambda t, b: bucket)
    batch.host.staged_file_present = Mock(return_value=False)
    with pytest.raises(modules.engine.CloudRequestError):
        try_normal(batch, job, entry)
    assert batch.job()['files'][0]['normal_upload']['phase'] == 'completing'
    assert bucket.init_calls == 1
    bucket.complete_fail = None
    bucket.pages = [{'parts': [PartInfo(n, etag, size) for n, (etag, size) in bucket.parts.items()]}]
    clock.now += 60
    for _ in range(2):
        job = batch.job()
        entry = job['files'][0]
        assert try_normal(batch, job, entry) == (1, True)
        assert bucket.init_calls == 1 and not entry['uploaded']
        clock.now += 300
    job = batch.job()
    entry = job['files'][0]
    assert try_normal(batch, job, entry) == (1, False)
    assert entry['uploaded'] and entry['normal_upload']['phase'] == 'complete'
    assert bucket.init_calls == 1 and bucket.uploaded == [1, 2]
    assert entry['instant_misses'] == 24 and entry['normal_requests'] == 1


def test_fallback_init_instant_hit_does_not_claim_multipart_bytes(plugin):
    p = plugin.p
    job = add_job(p)
    job.update(state='uploading', message='已确认秒传回执')
    job['files'] = [{'relative': '视频.mkv', 'size': 1024, 'sha1': 'a' * 40, 'normal_started_at': 1,
                     'uploaded': True, 'receipt': {'size': 1024, 'method': 'instant'},
                     'normal_upload': {'phase': 'complete', 'completed_bytes': 1024,
                                       'receipt': {'size': 1024, 'method': 'instant'}}}]
    p._store.save(job)
    p.view_records(plugin.modules.plugin.ViewRequest(key=job['id']))
    rendered = json.dumps(p.get_page(), ensure_ascii=False)
    assert '已保存秒传完成回执' in rendered
    assert '分片已确认' not in rendered and 'VProgressLinear' not in rendered

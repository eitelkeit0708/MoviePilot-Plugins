"""Offline behavioural tests for the resumable normal 115 uploader."""

import importlib
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


# ---------------------------------------------------------------------------
# Fake oss2 boundary


class OssError(Exception):
    def __init__(self, status=500, code="InternalError", message="", headers=None):
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers or {}


class NoSuchUpload(OssError):
    pass


class RequestError(OssError):
    def __init__(self, exception):
        super().__init__(status=-1, code="RequestError", message="raw transport failure")
        self.exception = exception


class SizedFileAdapter:
    def __init__(self, fileobj, size):
        self.fileobj, self.size = fileobj, size

    def read(self, amount=-1):
        if self.size <= 0:
            return b""
        if amount is None or amount < 0 or amount > self.size:
            amount = self.size
        data = self.fileobj.read(amount)
        self.size -= len(data)
        return data


class PartInfo:
    def __init__(self, part_number, etag, size=None):
        self.part_number, self.etag, self.size = part_number, etag, size


class StsAuth:
    def __init__(self, access_key_id=None, access_key_secret=None, security_token=None):
        self.access_key_id = access_key_id
        self.access_key_secret = access_key_secret
        self.security_token = security_token


class Bucket:
    def __init__(self, auth, endpoint, name):
        self.auth, self.endpoint, self.name = auth, endpoint, name


def fake_oss():
    return SimpleNamespace(
        StsAuth=StsAuth,
        Bucket=Bucket,
        SizedFileAdapter=SizedFileAdapter,
        models=SimpleNamespace(PartInfo=PartInfo),
        exceptions=SimpleNamespace(
            OssError=OssError, NoSuchUpload=NoSuchUpload, RequestError=RequestError
        ),
    )


def load_normal(modules):
    return importlib.import_module("app.plugins.symediabatchbridge.normal_upload")


# ---------------------------------------------------------------------------
# Fakes


class Ops:
    def __init__(self, modules, init=None, token=None, resume=None, stop=None):
        self.modules = modules
        self.init = list(init) if isinstance(init, list) else [init]
        self.token = list(token) if isinstance(token, list) else [token]
        self.resume = list(resume) if isinstance(resume, list) else [resume]
        self.stop = stop
        self.calls = []
        self.checks = 0
        self.limited_calls = []
        self.cooldown = SimpleNamespace(defer=Mock(return_value={"until": 1234}))

    def request(self, method, endpoint, result_key=None, data=None, **kwargs):
        self.calls.append({"method": method, "endpoint": endpoint, "data": data})
        if endpoint == "/open/upload/init":
            value = self.init.pop(0) if len(self.init) > 1 else self.init[0]
        elif endpoint == "/open/upload/get_token":
            value = self.token.pop(0) if len(self.token) > 1 else self.token[0]
        elif endpoint == "/open/upload/resume":
            value = self.resume.pop(0) if len(self.resume) > 1 else self.resume[0]
        else:
            raise AssertionError("unexpected endpoint " + endpoint)
        if isinstance(value, BaseException):
            raise value
        return value

    def check(self):
        self.checks += 1
        if self.stop is not None and self.stop.is_set():
            raise self.modules.domain.Stopped()

    def _limited(self, response):
        self.limited_calls.append(response)
        raise self.modules.engine.CloudCooldown(4321)


class Batch:
    def __init__(self, entry, path):
        self.entry, self.path = entry, path
        self.saves = 0
        self.snapshots = []

    def checkpoint(self):
        self.saves += 1
        text = json.dumps(self.entry, default=str)
        self.snapshots.append(text)
        self.path.write_text(text, encoding="utf-8")


class RecordingBucket:
    def __init__(self, upload_id="upload-1", pages=None, fail_upload=None,
                 accept_before_fail=False, complete_fail=None,
                 complete_payload=None, after_part=None, init_fail=None):
        self.upload_id = upload_id
        self.pages = pages or []
        self.init_fail = init_fail
        self.fail_upload = fail_upload or {}
        self.accept_before_fail = accept_before_fail
        self.complete_fail = complete_fail
        self.complete_payload = complete_payload or {"state": True, "data": {"file_id": "777"}}
        self.after_part = after_part
        self.init_calls = 0
        self.list_calls = []
        self.uploaded = []
        self.uploaded_bytes = []
        self.parts = {}
        self.complete_calls = []

    def init_multipart_upload(self, object_name, params=None):
        self.init_calls += 1
        if self.init_fail is not None:
            raise self.init_fail
        return SimpleNamespace(upload_id=self.upload_id)

    def list_parts(self, object_name, upload_id, marker="", max_parts=1000, headers=None):
        self.list_calls.append(marker)
        if not self.pages:
            return SimpleNamespace(parts=[], is_truncated=False, next_marker="")
        index = 0 if marker == "" else int(marker)
        page = self.pages[index]
        parts = []
        for item in page["parts"]:
            if isinstance(item, PartInfo):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(PartInfo(item["part_number"], item["etag"]))
            else:
                parts.append(PartInfo(item[0], item[1]))
        for part in parts:
            if part.size is None:
                part.size = min(4, 10 - (part.part_number - 1) * 4)
        return SimpleNamespace(
            parts=parts,
            is_truncated=page.get("is_truncated", False),
            next_marker=page.get("next_marker", ""),
        )

    def upload_part(self, object_name, upload_id, part_number, data, progress_callback=None):
        self.uploaded.append(part_number)
        payload = data.read()
        self.uploaded_bytes.append(payload)
        failure = self.fail_upload.get(part_number)
        if failure is not None and self.accept_before_fail:
            self.parts[part_number] = ("etag-%d" % part_number, len(payload))
        if failure is not None:
            if progress_callback is not None and self.accept_before_fail is False:
                progress_callback(max(1, len(payload) - 1), len(payload))
            raise failure
        etag = "etag-%d" % part_number
        self.parts[part_number] = (etag, len(payload))
        if progress_callback is not None:
            progress_callback(len(payload), len(payload))
        if self.after_part is not None:
            self.after_part(part_number)
        return SimpleNamespace(etag=etag)

    def complete_multipart_upload(self, object_name, upload_id, parts, headers=None):
        self.complete_calls.append({"parts": [(item.part_number, item.etag) for item in parts],
                                    "headers": headers})
        if self.complete_fail is not None:
            raise self.complete_fail
        return SimpleNamespace(status=200, resp=SimpleNamespace(
            response=SimpleNamespace(json=lambda: self.complete_payload)))


# ---------------------------------------------------------------------------
# Helpers


def make_entry(modules, tmp_path, name="video.bin", size=10):
    local = tmp_path / name
    local.write_bytes((b"0123456789abcdefghij" * 4)[:size])
    return {
        "local": str(local),
        "relative": name,
        "size": size,
        "sha1": "a" * 40,
        "preid": "b" * 40,
        "signature": modules.domain.file_signature(local),
        "uploaded": False,
    }


def normal_init():
    return {"state": True, "data": {
        "status": 1, "bucket": "bucket-1", "object": "object-1", "pick_code": "pick-1",
        "callback": {"callback": "callback-payload", "callback_var": "callback-variable"},
    }}


def token(value="STS-TOKEN"):
    return {"endpoint": "https://oss.invalid", "AccessKeyId": "AKID-" + value,
            "AccessKeySecret": "SECRET-" + value, "SecurityToken": value}


def resume(callback="fresh-callback"):
    return {"callback": {"callback": callback, "callback_var": callback + "-var"}}


@pytest.fixture(autouse=True)
def fake_oss_module(monkeypatch):
    # The controller venv intentionally has no production oss2.  The fake only
    # implements the SDK surface used by normal_upload.py.
    monkeypatch.setitem(sys.modules, "oss2", fake_oss())


@pytest.fixture
def normal(modules, monkeypatch):
    module = load_normal(modules)
    monkeypatch.setattr(module, "PART_SIZE", 4)
    return module, modules


def test_ack_lost_is_reconciled_with_paginated_list(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    timeout = RequestError(ReadTimeout("raw timeout detail"))
    first = RecordingBucket(fail_upload={2: timeout}, accept_before_fail=True)
    ops = Ops(modules, normal_init(), token(), resume())
    from threading import Event
    with pytest.raises(modules.engine.CloudRequestError) as caught:
        module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: first)
    assert caught.value.kind == "network"
    assert batch.path.exists()
    saved = json.loads(batch.path.read_text(encoding="utf-8"))
    assert saved["normal_upload"]["upload_id"] == "upload-1"
    assert [part["number"] for part in saved["normal_upload"]["parts"]] == [1]
    # OSS accepted part 2 before its response was lost.
    pages = [
        {"parts": [PartInfo(1, "etag-1")], "is_truncated": True, "next_marker": "1"},
        {"parts": [PartInfo(2, "etag-2")], "is_truncated": False, "next_marker": ""},
    ]
    second = RecordingBucket(pages=pages)
    second_ops = Ops(modules, normal_init(), token("NEW"), resume())
    receipt = module.upload(second_ops, "123", saved, "/stage/video.bin", batch.checkpoint,
                            Event(), bucket_factory=lambda _t, _n: second)
    assert second.init_calls == 0
    assert second.list_calls == ["", "1"]
    assert second.uploaded == [3]  # parts 1 and 2 were not resent
    assert receipt["method"] == "normal" and receipt["size"] == 10
    assert [part["number"] for part in saved["normal_upload"]["parts"]] == [1, 2, 3]


def test_failure_part_two_restart_reuses_upload_id_without_resending_part_one(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    timeout = RequestError(ReadTimeout("raw timeout detail"))
    first = RecordingBucket(fail_upload={2: timeout})
    ops = Ops(modules, normal_init(), token(), resume())
    from threading import Event
    with pytest.raises(modules.engine.CloudRequestError):
        module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: first)
    saved = json.loads(batch.path.read_text(encoding="utf-8"))
    upload_id = saved["normal_upload"]["upload_id"]
    assert [p["number"] for p in saved["normal_upload"]["parts"]] == [1]

    second = RecordingBucket(pages=[
        {"parts": [PartInfo(1, "etag-1")], "is_truncated": False, "next_marker": ""},
    ])
    second_ops = Ops(modules, normal_init(), token("NEW"), resume())
    receipt = module.upload(second_ops, "123", saved, "/stage/video.bin", batch.checkpoint,
                            Event(), bucket_factory=lambda _t, _n: second)
    assert saved["normal_upload"]["upload_id"] == upload_id
    assert second.init_calls == 0
    assert second.uploaded == [2, 3]
    assert receipt == {"size": 10, "method": "normal", "fileid": "777"}


def test_completion_request_loss_preserves_completing_and_never_reinitializes(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    loss = RequestError(ReadTimeout("raw timeout detail"))
    first = RecordingBucket(complete_fail=loss)
    ops = Ops(modules, normal_init(), token(), resume())
    from threading import Event
    with pytest.raises(modules.engine.CloudRequestError):
        module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: first)
    assert entry["normal_upload"]["phase"] == "completing"
    assert entry["normal_error"]["stage"] == "complete"
    saved = json.loads(batch.path.read_text(encoding="utf-8"))
    second = RecordingBucket()
    second_ops = Ops(modules, normal_init(), token(), resume())
    with pytest.raises(modules.domain.Awaiting):
        module.upload(second_ops, "123", saved, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: second)
    assert saved["normal_upload"]["phase"] == "completing"
    assert second.init_calls == 0
    assert second_ops.calls == []


def test_no_such_upload_persists_unavailable(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    first = RecordingBucket(fail_upload={1: NoSuchUpload(404, "NoSuchUpload")})
    ops = Ops(modules, normal_init(), token(), resume())
    from threading import Event
    with pytest.raises(modules.engine.CloudRequestError) as caught:
        module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: first)
    assert caught.value.kind == "unknown"
    assert entry["normal_upload"]["phase"] == "unavailable"
    saved = json.loads(batch.path.read_text(encoding="utf-8"))
    assert saved["normal_upload"]["phase"] == "unavailable"
    assert saved["normal_error"]["reason"] == "nosuchupload"

    second = RecordingBucket()
    second_ops = Ops(modules, normal_init(), token("NEW"), resume())
    with pytest.raises(modules.domain.Awaiting):
        module.upload(second_ops, "123", saved, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: second)
    assert second.init_calls == 0 and second.uploaded == [] and second_ops.calls == []


def test_sts_expiry_keeps_session_and_next_call_uses_new_token(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    expired = OssError(403, "SecurityTokenExpired")
    first = RecordingBucket(fail_upload={2: expired})
    ops = Ops(modules, normal_init(), token("OLD"), resume())
    tokens = []
    from threading import Event
    with pytest.raises(modules.engine.CloudRequestError) as caught:
        module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda token_dict, _n: (tokens.append(token_dict["SecurityToken"]), first)[1])
    assert caught.value.kind == "authentication"
    assert entry["normal_upload"]["phase"] == "uploading"
    assert [p["number"] for p in entry["normal_upload"]["parts"]] == [1]
    saved = json.loads(batch.path.read_text(encoding="utf-8"))
    assert saved["normal_error"]["kind"] == "authentication"
    assert saved["normal_error"]["reason"] == "sts_expired"

    second = RecordingBucket(pages=[
        {"parts": [PartInfo(1, "etag-1")], "is_truncated": False, "next_marker": ""},
    ])
    second_ops = Ops(modules, normal_init(), token("NEW"), resume())
    receipt = module.upload(second_ops, "123", saved, "/stage/video.bin", batch.checkpoint, Event(),
                            bucket_factory=lambda token_dict, _n: (tokens.append(token_dict["SecurityToken"]), second)[1])
    assert tokens == ["OLD", "NEW"]
    assert second.init_calls == 0
    assert second.uploaded == [2, 3]
    assert receipt["method"] == "normal"


def test_changed_binding_is_rejected_before_any_network(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    bucket = RecordingBucket()
    ops = Ops(modules, normal_init(), token(), resume())
    from threading import Event
    module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                  bucket_factory=lambda _t, _n: bucket)
    calls = list(ops.calls)
    ops2 = Ops(modules, normal_init(), token(), resume())
    with pytest.raises(modules.domain.BridgeError) as caught:
        module.upload(ops2, "123", entry, "/stage/other.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: RecordingBucket())
    assert caught.value.review is True
    assert ops2.calls == []


def test_stop_between_parts_does_not_send_next_part(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    from threading import Event
    stop = Event()
    bucket = RecordingBucket(after_part=lambda number: stop.set() if number == 1 else None)
    ops = Ops(modules, normal_init(), token(), resume(), stop=stop)
    with pytest.raises(modules.domain.Stopped):
        module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, stop,
                      bucket_factory=lambda _t, _n: bucket)
    assert bucket.uploaded == [1]
    assert [p["number"] for p in entry["normal_upload"]["parts"]] == [1]
    assert "normal_error" not in entry
    assert entry["normal_upload"]["transferred_bytes"] == 4


def test_cached_sha_is_used_and_challenge_hashes_only_requested_range(normal, tmp_path, monkeypatch):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    challenge = {"state": True, "data": {
        "code": 700, "sign_check": "2-5", "sign_key": "sign-key", "pick_code": "pick-1",
    }}
    ops = Ops(modules, [challenge, normal_init()], token(), resume())
    ranges = []
    monkeypatch.setattr(module, "range_sha1",
                        lambda path, start, end, size, stop: ranges.append((start, end, size)) or "RANGE-SHA")
    from threading import Event
    receipt = module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                            bucket_factory=lambda _t, _n: RecordingBucket())
    assert receipt["method"] == "normal"
    init_calls = [call for call in ops.calls if call["endpoint"] == "/open/upload/init"]
    assert init_calls[0]["data"]["fileid"] == "a" * 40
    assert init_calls[0]["data"]["preid"] == "b" * 40
    assert "sign_val" not in init_calls[0]["data"]
    assert init_calls[1]["data"]["sign_val"] == "RANGE-SHA"
    assert ranges == [(2, 5, 10)]  # no whole-file hash


def test_challenge_can_reuse_upload_fields_from_initial_response(normal, tmp_path):
    """Match MP's native retention of OSS fields across its second init call."""
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / 'batch.json')
    first = normal_init()
    first['data'].update(status=7, code=701, sign_check='1-3', sign_key='challenge-key')
    ops = Ops(modules, [first, {'state': True, 'data': {'status': 1, 'code': 0}}], token(), resume())
    bucket = RecordingBucket()
    from threading import Event
    receipt = module.upload(ops, '123', entry, '/stage/video.bin', batch.checkpoint, Event(),
                            bucket_factory=lambda t, b: bucket)
    assert receipt['method'] == 'normal' and entry['normal_upload']['phase'] == 'complete'
    assert entry['normal_upload']['bucket'] == first['data']['bucket']
    assert entry['normal_upload']['object'] == first['data']['object']


def test_http_429_uses_shared_request_boundary_cooldown(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    limited = OssError(429, "TooManyRequests", headers={"Retry-After": "7"})
    bucket = RecordingBucket(fail_upload={1: limited})
    ops = Ops(modules, normal_init(), token(), resume())
    from threading import Event
    with pytest.raises(modules.engine.CloudCooldown):
        module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: bucket)
    assert len(ops.limited_calls) == 1
    assert ops.limited_calls[0].headers == {"Retry-After": "7"}
    assert entry["normal_error"]["kind"] == "rate_limit"
    assert entry["normal_error"]["reason"] == "rate_limit"
    assert entry["normal_upload"]["completed_bytes"] == 0


@pytest.mark.parametrize("wrapper,reason", [
    (lambda: RequestError(ReadTimeout("raw timeout detail")), "timeout"),
    (lambda: RequestError(NameResolutionError("raw dns detail")), "dns"),
    (lambda: RequestError(SSLError("raw tls detail")), "tls"),
    (lambda: RequestError(ProtocolError("raw connection detail")), "connection"),
])
def test_network_error_subtypes_are_safe_and_redacted(normal, tmp_path, wrapper, reason):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    bucket = RecordingBucket(fail_upload={1: wrapper()})
    ops = Ops(modules, normal_init(), token(), resume())
    from threading import Event
    with pytest.raises(modules.engine.CloudRequestError) as caught:
        module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: bucket)
    assert caught.value.kind == "network"
    assert caught.value.reason == reason
    assert "raw" not in str(caught.value)
    text = batch.path.read_text(encoding="utf-8")
    assert "raw" not in text and reason in text
    saved = json.loads(text)
    assert saved["normal_upload"]["transferred_bytes"] == 0
    assert saved["normal_upload"]["completed_bytes"] == 0


def test_partial_progress_is_not_recorded_as_uploaded(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    bucket = RecordingBucket(fail_upload={1: RequestError(ReadTimeout("raw timeout detail"))})
    ops = Ops(modules, normal_init(), token(), resume())
    from threading import Event
    with pytest.raises(modules.engine.CloudRequestError):
        module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: bucket)
    assert entry["normal_upload"]["parts"] == []
    assert entry["normal_upload"]["completed_bytes"] == 0
    assert entry["normal_upload"]["transferred_bytes"] == 0
    assert entry["normal_error"]["reason"] == "timeout"
    saved = json.loads(batch.path.read_text(encoding="utf-8"))
    assert saved["normal_upload"]["parts"] == []
    assert saved["normal_upload"]["transferred_bytes"] == 0


def test_ephemeral_credentials_callback_and_urls_never_enter_checkpoints(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    bucket = RecordingBucket()
    ops = Ops(modules, normal_init(), token(), resume())
    from threading import Event
    module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                  bucket_factory=lambda _t, _n: bucket)
    all_saved = "\n".join(batch.snapshots)
    for secret in ("AKID", "SECRET", "STS-TOKEN", "callback-payload", "callback-variable",
                   "fresh-callback", "https://oss.invalid", "AccessKeyId"):
        assert secret not in all_saved
    assert entry["normal_upload"]["phase"] == "complete"
    assert entry["normal_upload"]["receipt"] == {"size": 10, "method": "normal", "fileid": "777"}
    assert "normal_error" not in entry


def test_init_status_two_returns_instant_receipt_without_touching_oss(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    init = {"state": True, "data": {"status": 2, "file_id": "999"}}
    ops = Ops(modules, init, token(), resume())
    from threading import Event
    receipt = module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                            bucket_factory=lambda _t, _n: RecordingBucket())
    assert receipt == {"size": 10, "fileid": "999", "method": "instant"}
    assert [call["endpoint"] for call in ops.calls] == ["/open/upload/init"]
    assert entry["normal_upload"]["phase"] == "complete"
    assert entry["normal_upload"]["receipt"] == receipt
    # A replay returns the terminal receipt without a new OpenAPI/Oss call.
    ops2 = Ops(modules, normal_init(), token(), resume())
    assert module.upload(ops2, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                         bucket_factory=lambda _t, _n: RecordingBucket()) == receipt
    assert ops2.calls == []


def test_conflicting_part_ack_blocks_review_without_sending(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    timeout = RequestError(ReadTimeout("raw timeout detail"))
    first = RecordingBucket(fail_upload={2: timeout})
    ops = Ops(modules, normal_init(), token(), resume())
    from threading import Event
    with pytest.raises(modules.engine.CloudRequestError):
        module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: first)
    saved = json.loads(batch.path.read_text(encoding="utf-8"))
    second = RecordingBucket(pages=[
        {"parts": [PartInfo(1, "tampered-etag")], "is_truncated": False, "next_marker": ""},
    ])
    ops2 = Ops(modules, normal_init(), token("NEW"), resume())
    with pytest.raises(modules.domain.BridgeError) as caught:
        module.upload(ops2, "123", saved, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: second)
    assert caught.value.review is True
    assert second.uploaded == [] and second.complete_calls == []
    assert saved["normal_error"]["reason"] == "conflict"
    assert [p["number"] for p in saved["normal_upload"]["parts"]] == [1]


def test_completion_http_200_without_callback_state_is_not_success(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    bucket = RecordingBucket(complete_payload={"state": False})
    ops = Ops(modules, normal_init(), token(), resume())
    from threading import Event
    with pytest.raises(modules.engine.CloudRequestError) as caught:
        module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: bucket)
    assert caught.value.reason == "completion_unconfirmed"
    assert entry["normal_upload"]["phase"] == "completing"
    assert "receipt" not in entry["normal_upload"]


def test_known_completion_receipt_replays_without_network(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    ops = Ops(modules, normal_init(), token(), resume())
    from threading import Event
    first = module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                          bucket_factory=lambda _t, _n: RecordingBucket())
    saved = json.loads(batch.path.read_text(encoding="utf-8"))
    ops2 = Ops(modules, normal_init(), token("NEW"), resume())
    second = module.upload(ops2, "123", saved, "/stage/video.bin", batch.checkpoint, Event(),
                           bucket_factory=lambda _t, _n: RecordingBucket())
    assert second == first == {"size": 10, "fileid": "777", "method": "normal"}
    assert ops2.calls == []


def test_multipart_init_loss_keeps_prepared_without_sending_bytes(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    loss = RequestError(ReadTimeout("raw timeout detail"))
    first = RecordingBucket(init_fail=loss)
    ops = Ops(modules, normal_init(), token(), resume())
    from threading import Event
    with pytest.raises(modules.engine.CloudRequestError):
        module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: first)
    assert entry["normal_upload"]["phase"] == "prepared"
    assert entry["normal_upload"]["upload_id"] is None
    assert entry["normal_upload"]["parts"] == []
    saved = json.loads(batch.path.read_text(encoding="utf-8"))
    second = RecordingBucket()
    ops2 = Ops(modules, normal_init(), token("NEW"), resume())
    module.upload(ops2, "123", saved, "/stage/video.bin", batch.checkpoint, Event(),
                  bucket_factory=lambda _t, _n: second)
    assert second.init_calls == 1
    assert second.uploaded == [1, 2, 3]
    assert saved["normal_upload"]["phase"] == "complete"


def test_local_content_change_before_complete_blocks_completion(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")

    def mutate_after_last_part(number):
        if number == 3:
            __import__("pathlib").Path(entry["local"]).write_bytes(b"changed after transfer")

    bucket = RecordingBucket(after_part=mutate_after_last_part)
    ops = Ops(modules, normal_init(), token(), resume())
    from threading import Event
    with pytest.raises(modules.domain.BridgeError) as caught:
        module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: bucket)
    assert caught.value.review is True
    assert bucket.complete_calls == []
    assert entry["normal_upload"]["phase"] == "uploading"
    assert "receipt" not in entry["normal_upload"]
    assert entry["normal_error"]["kind"] == "review"


def test_init_request_loss_stages_initializing_before_retry(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    loss = modules.engine.CloudRequestError("115 网络连接中断，稍后重试", kind="network")
    ops = Ops(modules, loss, token(), resume())
    called = []
    from threading import Event
    with pytest.raises(modules.engine.CloudRequestError):
        module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: called.append(True))
    assert entry["normal_upload"]["phase"] == "initializing"
    assert entry["normal_upload"]["upload_id"] is None
    assert entry["normal_upload"]["parts"] == []
    assert called == []
    first = json.loads(batch.snapshots[0])
    assert first["normal_upload"]["phase"] == "initializing"


def test_oss_5xx_is_a_safe_service_error(normal, tmp_path):
    module, modules = normal
    entry = make_entry(modules, tmp_path)
    batch = Batch(entry, tmp_path / "batch.json")
    bucket = RecordingBucket(fail_upload={1: OssError(503, "ServiceUnavailable")})
    ops = Ops(modules, normal_init(), token(), resume())
    from threading import Event
    with pytest.raises(modules.engine.CloudRequestError) as caught:
        module.upload(ops, "123", entry, "/stage/video.bin", batch.checkpoint, Event(),
                      bucket_factory=lambda _t, _n: bucket)
    assert caught.value.kind == "service"
    assert caught.value.reason == "status_5xx"
    assert entry["normal_upload"]["phase"] == "uploading"
    assert entry["normal_error"]["kind"] == "service"


# Transport exception classes used only to drive classification.


class ReadTimeout(Exception):
    pass


class NameResolutionError(ConnectionError):
    pass


class SSLError(ConnectionError):
    pass


class ProtocolError(ConnectionError):
    pass

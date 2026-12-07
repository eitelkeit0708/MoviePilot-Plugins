from copy import deepcopy
from hashlib import sha1
from importlib import import_module
from threading import Event
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize("pick_code", [None, "", "  "])
@pytest.mark.parametrize("status", [1, 2])
def test_challenge_without_pick_code_uses_verified_response(modules, tmp_path, pick_code, status):
    normal = import_module("app.plugins.symediabatchbridge.normal_upload")
    source = tmp_path / "episode.mp4"
    source.write_bytes(b"abcdefghij")
    challenge = {"status": 7, "code": 701, "sign_key": "challenge", "sign_check": "2-5"}
    if pick_code is not None:
        challenge["pick_code"] = pick_code
    verified = ({"status": 2, "file_id": "file-1"} if status == 2 else
                {"status": 1, "bucket": "bucket", "object": "object", "pick_code": "verified-code"})
    operations = Mock()
    operations.request.side_effect = [{"state": True, "data": data} for data in (challenge, verified)]
    state = {"phase": "initializing", "pick_code": None, "upload_id": None, "parts": []}
    saved = deepcopy(state)

    result = normal._initialize(operations, {"local": str(source)}, "123", source.name,
                                state, Event(), 10, "a" * 40, "b" * 40)

    assert result == verified
    payload = operations.request.call_args.kwargs["data"]
    assert payload["sign_key"] == "challenge"
    assert payload["sign_val"].lower() == sha1(b"cdef").hexdigest()
    assert "pick_code" not in payload
    assert state == saved
    if status == 1:
        normal._adopt_normal_init(result, state, Mock())
        assert state["phase"] == "prepared" and state["pick_code"] == "verified-code"


@pytest.mark.parametrize("use_saved_code", [False, True])
def test_challenge_keeps_earlier_upload_location_when_final_reply_is_sparse(modules, tmp_path, use_saved_code):
    normal = import_module("app.plugins.symediabatchbridge.normal_upload")
    source = tmp_path / "episode.mp4"
    source.write_bytes(b"abcdefghij")
    challenge = {"status": 7, "code": 701, "sign_key": "challenge", "sign_check": "2-5",
                 "bucket": "bucket", "object": "object", "pick_code": "existing-code"}
    state = {}
    if use_saved_code:
        state["pick_code"] = challenge.pop("pick_code")
    operations = Mock()
    operations.request.side_effect = [{"state": True, "data": data}
                                      for data in (challenge, {"status": 1})]

    result = normal._initialize(operations, {"local": str(source)}, "123", source.name,
                                state, Event(), 10, "a" * 40, "b" * 40)

    assert operations.request.call_args.kwargs["data"]["pick_code"] == "existing-code"
    assert result == {"status": 1, "bucket": "bucket", "object": "object", "pick_code": "existing-code"}

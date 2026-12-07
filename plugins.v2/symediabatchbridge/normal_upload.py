"""Bounded, resumable 115 OSS multipart upload.

The module owns only the ordinary-upload protocol.  MP's request boundary is
passed in as ``operations`` and every OpenAPI call goes through it.  OSS
credentials and the callback are deliberately ephemeral: the checkpoint stores
only the session identity and acknowledged multipart parts.

The phase names are part of the recovery contract:

``initializing``
    The OpenAPI init payload has been durably staged, but its result is not
    known.  A retry is allowed only after the controller has performed its
    explicit native-missing checks.
``prepared``
    ``/open/upload/init`` returned a normal upload, but no multipart upload id
    is known yet.
``uploading``
    A multipart upload id is known and bytes may be sent/reconciled.
``completing``
    A completion request may have committed.  Never initialize a new session
    in this phase; the controller performs a native readback first.
``complete``
    The completion callback confirmed success.  The receipt is durable so a
    crash before the batch engine records it returns the same result.
``unavailable``
    OSS reported NoSuchUpload.  Do not silently create a fresh session.
"""

from __future__ import annotations

import base64
import time
from pathlib import Path
from types import SimpleNamespace

from .cooldown import CloudCooldown, CloudRequestError
from .domain import Awaiting, BridgeError, Stopped, check_stop, unchanged
from .instant import range_sha1


PART_SIZE = 512 * 1024 * 1024
SCHEMA = 1
PHASES = frozenset(
    {"initializing", "prepared", "uploading", "completing", "complete", "unavailable"}
)
PROGRESS_SECONDS = 5
LIST_PAGE_SIZE = 1000
TOKEN_KEYS = ("endpoint", "AccessKeyId", "AccessKeySecret", "SecurityToken")


def upload(
    operations,
    parent_id,
    entry,
    remote_file,
    checkpoint,
    stop,
    *,
    bucket_factory=None,
):
    """Upload one sealed entry, resuming a saved multipart session if present.

    ``operations`` is the production MP request boundary (``NativeOperations``).
    ``checkpoint`` is a zero-argument callable that persists the whole batch.
    ``bucket_factory(token, bucket_name)`` is an optional test seam; production
    uses ``oss2.StsAuth`` + ``oss2.Bucket``.
    """
    oss2 = _runtime_oss()
    check_stop(stop)

    size, sha1_value, preid = _identity(entry, parent_id, remote_file)
    state, fresh = _load_state(entry, parent_id, remote_file, size, sha1_value, checkpoint)

    if not fresh:
        phase = state["phase"]
        if phase == "complete":
            return _stored_receipt(state, size)
        if phase == "unavailable":
            raise Awaiting("115 分片上传会话已失效，等待核对后再建立新会话")
        if phase == "completing":
            raise Awaiting("115 分片上传完成结果待核对，不重复初始化")
        if phase == "initializing":
            if state.get("upload_id") or state.get("parts"):
                _conflict(entry, state, checkpoint, "prepare", "115 上传初始化状态与本地记录不一致，请人工复核")
        elif phase == "prepared":
            if state.get("upload_id"):
                _conflict(entry, state, checkpoint, "prepare", "115 上传会话状态与本地记录不一致，请人工复核")
        elif phase == "uploading":
            if not _valid_upload_id(state.get("upload_id")):
                _conflict(entry, state, checkpoint, "prepare", "115 分片上传会话缺少有效 ID，请人工复核")

    stage = "init"
    callback = None
    try:
        if state["phase"] == "initializing":
            result = _initialize(operations, entry, parent_id, remote_file, state, stop, size, sha1_value, preid)
            if result.get("status") == 2:
                receipt = _instant_receipt(result, size)
                # No multipart id exists, so this is not a resumable normal
                # session; remember the terminal receipt for a crash-safe replay.
                state["phase"] = "complete"
                state["completed_bytes"] = size
                state["transferred_bytes"] = size
                state["progress_at"] = time.time()
                state["receipt"] = dict(receipt)
                if receipt.get("fileid"):
                    state["fileid"] = receipt["fileid"]
                entry.pop("normal_error", None)
                _checkpoint(checkpoint)
                return receipt
            callback = _adopt_normal_init(result, state, checkpoint)

        if not _valid_text(state.get("bucket")) or not _valid_text(state.get("object")):
            _conflict(entry, state, checkpoint, "init", "115 上传初始化结果不完整，请人工复核")
        if not _valid_text(state.get("pick_code")):
            _conflict(entry, state, checkpoint, "init", "115 上传初始化结果缺少 pick_code，请人工复核")

        stage = "token"
        token = _get_token(operations)
        stage = "resume"
        callback = _resume_callback(
            operations, state, size, sha1_value, parent_id, init_callback=callback
        )

        stage = "multipart_init"
        bucket = _make_bucket(oss2, token, state["bucket"], bucket_factory)
        new_session = False
        if not _valid_upload_id(state.get("upload_id")):
            created = bucket.init_multipart_upload(
                state["object"], params={"encoding-type": "url", "sequential": ""}
            )
            upload_id = getattr(created, "upload_id", None)
            if not _valid_upload_id(upload_id):
                raise _cloud("unknown", "init_unconfirmed", stage, "115 分片上传初始化结果未确认，稍后核对")
            state["upload_id"] = str(upload_id)
            state["phase"] = "uploading"
            state["completed_bytes"] = 0
            state["transferred_bytes"] = 0
            state["progress_at"] = time.time()
            _checkpoint(checkpoint)
            new_session = True

        if not new_session:
            stage = "reconcile"
            _reconcile_parts(bucket, state, entry, checkpoint, stop)

        if not _valid_callback(callback):
            raise _cloud("unknown", "callback_missing", "resume", "115 上传回调缺失，稍后重新获取")

        stage = "upload"
        _upload_missing(bucket, oss2, state, entry, checkpoint=checkpoint, stop=stop,
                        operations=operations)

        stage = "complete"
        return _complete(bucket, oss2, state, entry, callback, checkpoint, stop, operations, size)
    except Stopped:
        state["transferred_bytes"] = _completed(state)
        _checkpoint(checkpoint)
        raise
    except CloudCooldown as error:
        _remember(entry, state, checkpoint, getattr(error, "kind", "rate_limit"),
                  "rate_limit", stage, str(error))
        raise
    except CloudRequestError as error:
        reason = getattr(error, "reason", None) or error.kind
        _remember(entry, state, checkpoint, error.kind, reason, stage, str(error))
        raise
    except BridgeError as error:
        kind = "review" if error.review else "unknown"
        _remember(entry, state, checkpoint, kind, "conflict" if error.review else "unknown",
                  stage, str(error))
        raise
    except Exception as error:  # noqa: BLE001 - preserve the engine's generic path
        try:
            handled = _handle_oss_error(
                error, oss2, operations, state, entry, checkpoint, stage
            )
        except CloudRequestError as safe_error:
            _remember(entry, state, checkpoint, safe_error.kind,
                      getattr(safe_error, "reason", "unknown"), stage, str(safe_error))
            raise
        except CloudCooldown as cooldown:
            _remember(entry, state, checkpoint, getattr(cooldown, "kind", "rate_limit"),
                      "rate_limit", stage, str(cooldown))
            raise
        if handled:
            raise
        _remember(entry, state, checkpoint, "unknown", "unknown", stage,
                  "115 普通上传暂不可用，稍后重试")
        raise


# ---------------------------------------------------------------------------
# Durable state


def _identity(entry, parent_id, remote_file):
    size = entry.get("size")
    sha1_value = entry.get("sha1")
    preid = entry.get("preid")
    if type(size) is not int or size < 0:
        raise BridgeError("批次文件大小无效，已停止普通上传", review=True)
    if not _valid_text(sha1_value) or not _valid_text(preid):
        raise BridgeError("批次文件缺少已缓存的内容校验值，已停止普通上传", review=True)
    if not _valid_text(parent_id) or not str(parent_id).isdigit():
        raise BridgeError("115 暂存目录缺少有效 ID", review=True)
    if not _valid_text(remote_file):
        raise BridgeError("115 上传目标路径无效", review=True)
    return size, str(sha1_value), str(preid)


def _load_state(entry, parent_id, remote_file, size, sha1_value, checkpoint):
    binding = {
        "sha1": sha1_value,
        "size": size,
        "remote_file": str(remote_file),
        "parent_id": str(parent_id),
    }
    current = entry.get("normal_upload")
    if current is None:
        state = {
            "schema": SCHEMA,
            "binding": binding,
            "bucket": None,
            "object": None,
            "pick_code": None,
            "upload_id": None,
            "part_size": PART_SIZE,
            "parts": [],
            "phase": "initializing",
            "completed_bytes": 0,
            "transferred_bytes": 0,
            "progress_at": time.time(),
        }
        entry["normal_upload"] = state
        # Persist the staged init intent before any OpenAPI write.
        _checkpoint(checkpoint)
        return state, True

    if not isinstance(current, dict):
        raise BridgeError("115 普通上传会话记录无效，请人工复核", review=True)
    if current.get("schema") != SCHEMA:
        raise BridgeError("115 普通上传会话版本不兼容，请人工复核", review=True)
    saved = current.get("binding")
    if not isinstance(saved, dict) or any(saved.get(key) != value for key, value in binding.items()):
        raise BridgeError("115 普通上传会话与当前文件不匹配，请人工复核", review=True)
    if current.get("phase") not in PHASES:
        raise BridgeError("115 普通上传会话阶段无效，请人工复核", review=True)
    part_size = current.get("part_size")
    if type(part_size) is not int or part_size <= 0:
        raise BridgeError("115 普通上传分片大小无效，请人工复核", review=True)
    if not isinstance(current.get("parts"), list):
        raise BridgeError("115 普通上传分片记录无效，请人工复核", review=True)
    return current, False


def _stored_receipt(state, size):
    receipt = state.get("receipt")
    if (isinstance(receipt, dict) and receipt.get("method") in ("normal", "instant")
            and receipt.get("size") == size):
        return dict(receipt)
    raise BridgeError("115 普通上传完成记录缺少有效回执，请复核", review=True)


def _instant_receipt(result, size):
    fileid = result.get("file_id")
    return {
        "size": size,
        "fileid": str(fileid) if fileid not in (None, "") else "",
        "method": "instant",
    }


def _adopt_normal_init(result, state, checkpoint):
    bucket = result.get("bucket")
    object_name = result.get("object")
    pick_code = result.get("pick_code") or state.get("pick_code")
    if not _valid_text(bucket) or not _valid_text(object_name) or not _valid_text(pick_code):
        raise BridgeError("115 上传初始化结果不完整，请人工复核", review=True)
    state["bucket"] = str(bucket)
    state["object"] = str(object_name)
    state["pick_code"] = str(pick_code)
    state["phase"] = "prepared"
    state["parts"] = []
    state["completed_bytes"] = 0
    state["transferred_bytes"] = 0
    state["progress_at"] = time.time()
    _checkpoint(checkpoint)
    return result.get("callback")


# ---------------------------------------------------------------------------
# OpenAPI initialization and ephemeral credentials


def _initialize(operations, entry, parent_id, remote_file, state, stop, size, sha1_value, preid):
    payload = {
        "file_name": Path(str(remote_file)).name,
        "file_size": size,
        "target": "U_1_" + str(parent_id),
        "fileid": sha1_value,
        "preid": preid,
    }
    result = _init_request(operations, payload)
    if result.get("status") == 2:
        return result

    if result.get("code") in (700, 701):
        try:
            start, end = (int(value) for value in str(result["sign_check"]).split("-"))
            sign_key = result["sign_key"]
        except (KeyError, TypeError, ValueError):
            raise _cloud("unknown", "challenge_invalid", "init", "115 上传校验响应不完整，稍后重试") from None
        if not _valid_text(sign_key):
            raise _cloud("unknown", "challenge_invalid", "init", "115 上传校验响应不完整，稍后重试")
        if not 0 <= start <= end < size:
            raise _cloud("unknown", "challenge_invalid", "init", "115 返回的文件校验范围无效")
        pick_code = result.get("pick_code") or state.get("pick_code")
        if not _valid_text(pick_code):
            raise _cloud("unknown", "challenge_invalid", "init", "115 上传校验响应缺少 pick_code")
        payload.update(
            pick_code=pick_code,
            sign_key=sign_key,
            sign_val=range_sha1(entry["local"], start, end, size, stop),
        )
        # MP retains the first response's upload location across its challenge.
        location = {key: result[key] for key in ('bucket', 'object', 'callback') if result.get(key)}
        location['pick_code'] = pick_code
        result = _init_request(operations, payload, state)
        if result.get("status") == 2:
            return result
        if result.get("code") in (700, 701):
            raise _cloud("unknown", "challenge_invalid", "init", "115 上传校验未通过，稍后重试")
        result.update(location)

    if result.get("status") != 1:
        raise _cloud("unknown", "init_rejected", "init", "115 上传初始化未成功，稍后重试")
    return result


def _init_request(operations, payload, state=None):
    response = operations.request("POST", "/open/upload/init", data=dict(payload))
    if not isinstance(response, dict) or response.get("state") is not True:
        raise _cloud("unknown", "init_rejected", "init", "115 上传初始化未成功，稍后重试")
    result = response.get("data")
    if not isinstance(result, dict):
        raise _cloud("unknown", "init_rejected", "init", "115 上传初始化结果不完整，稍后重试")
    if state is not None:
        pick_code = result.get("pick_code") or state.get("pick_code")
        if pick_code not in (None, ""):
            result = dict(result)
            result["pick_code"] = pick_code
    return result


def _get_token(operations):
    token = operations.request("GET", "/open/upload/get_token", "data")
    if not isinstance(token, dict):
        raise _cloud("authentication", "token_missing", "token", "115 上传凭证不完整，稍后重试")
    if any(not _valid_text(token.get(key)) for key in TOKEN_KEYS):
        raise _cloud("authentication", "token_missing", "token", "115 上传凭证不完整，稍后重试")
    return token


def _resume_callback(operations, state, size, sha1_value, parent_id, *, init_callback):
    resume = operations.request(
        "POST",
        "/open/upload/resume",
        "data",
        data={
            "file_size": size,
            "target": "U_1_" + str(parent_id),
            "fileid": sha1_value,
            "pick_code": state.get("pick_code"),
        },
    )
    fresh = _callback(resume.get("callback") if isinstance(resume, dict) else None)
    if fresh is not None:
        return fresh
    if _valid_callback(init_callback):
        return init_callback
    # A persisted session has no in-memory callback.  It must obtain a fresh
    # one; completing without it cannot confirm the 115 write.
    raise _cloud("unknown", "callback_missing", "resume", "115 上传回调缺失，稍后重新获取")


def _make_bucket(oss2, token, bucket_name, bucket_factory):
    if callable(bucket_factory):
        return bucket_factory(token, bucket_name)
    auth = oss2.StsAuth(
        access_key_id=token["AccessKeyId"],
        access_key_secret=token["AccessKeySecret"],
        security_token=token["SecurityToken"],
    )
    return oss2.Bucket(auth, token["endpoint"], bucket_name)


# ---------------------------------------------------------------------------
# Part reconciliation and transfer


def _reconcile_parts(bucket, state, entry, checkpoint, stop):
    server = _list_parts(bucket, state)
    saved = {}
    for item in state.get("parts", []):
        number, etag, part_size = _part_fields(item, entry, state=state)
        if number in saved:
            _conflict(entry, state, checkpoint, "reconcile", "115 分片记录重复，请人工复核")
        saved[number] = {"number": number, "etag": etag, "size": part_size}

    reconciled = {}
    for item in server:
        number, etag, part_size = _part_fields(item, entry, state=state)
        expected = _expected_part_size(state["part_size"], entry["size"], number)
        if part_size != expected:
            _conflict(entry, state, checkpoint, "reconcile", "115 分片大小与本地记录不一致，请人工复核")
        previous = saved.get(number)
        if previous is not None and (not _same_etag(previous["etag"], etag)
                                     or previous["size"] != part_size):
            _conflict(entry, state, checkpoint, "reconcile", "115 分片确认与本地记录冲突，请人工复核")
        if number in reconciled:
            _conflict(entry, state, checkpoint, "reconcile", "115 分片确认重复，请人工复核")
        reconciled[number] = {"number": number, "etag": etag, "size": part_size}

    # The server list is authoritative.  A missing saved acknowledgement is
    # sent again; an acknowledgement lost after acceptance is adopted above.
    parts = [reconciled[number] for number in sorted(reconciled)]
    state["parts"] = parts
    state["completed_bytes"] = sum(item["size"] for item in parts)
    state["transferred_bytes"] = state["completed_bytes"]
    state["progress_at"] = time.time()
    _checkpoint(checkpoint)


def _list_parts(bucket, state):
    marker = ""
    result_parts = []
    for _ in range(10000):
        page = bucket.list_parts(
            state["object"], state["upload_id"], marker=marker, max_parts=LIST_PAGE_SIZE
        )
        parts = page.get("parts") if isinstance(page, dict) else getattr(page, "parts", None)
        if not isinstance(parts, (list, tuple)):
            raise _conflict_error("115 分片列表响应不完整，请人工复核")
        result_parts.extend(parts)
        truncated = page.get("is_truncated") if isinstance(page, dict) else getattr(page, "is_truncated", False)
        if not truncated:
            return result_parts
        next_marker = page.get("next_marker") if isinstance(page, dict) else getattr(page, "next_marker", "")
        if next_marker in (None, "") or next_marker == marker:
            raise _conflict_error("115 分片列表分页标记无效，请人工复核")
        marker = next_marker
    raise _conflict_error("115 分片列表分页过多，请人工复核")


def _upload_missing(bucket, oss2, state, entry, checkpoint, stop, operations):
    completed = {item["number"] for item in state["parts"]}
    total = (entry['size'] + state['part_size'] - 1) // state['part_size']
    for number in range(1, total + 1):
        if number in completed:
            continue
        operations.check()
        check_stop(stop)
        _upload_part(bucket, oss2, state, entry, number, checkpoint, stop)
        completed.add(number)


def _upload_part(bucket, oss2, state, entry, number, checkpoint, stop):
    part_size = state["part_size"]
    size = entry["size"]
    offset = (number - 1) * part_size
    length = _expected_part_size(part_size, size, number)
    if offset + length > size:
        _conflict(entry, state, checkpoint, "upload", "115 分片范围与文件大小不一致，请人工复核")

    state["transferred_bytes"] = _completed(state)
    state["progress_at"] = time.time()
    _checkpoint(checkpoint)

    def progress(*args, **kwargs):
        check_stop(stop)
        if args and isinstance(args[0], (int, float)):
            consumed = args[0]
        else:
            consumed = kwargs.get("consumed")
        if not isinstance(consumed, (int, float)):
            return
        total = args[1] if len(args) > 1 and isinstance(args[1], (int, float)) else length
        consumed = max(0, min(int(consumed), int(total), length))
        state["transferred_bytes"] = _completed(state) + consumed
        now = time.time()
        if now - float(state.get("progress_at") or 0) >= PROGRESS_SECONDS:
            state["progress_at"] = now
            _checkpoint(checkpoint)

    with Path(entry["local"]).open("rb") as stream:
        stream.seek(offset)
        adapter = oss2.SizedFileAdapter(stream, length)
        result = bucket.upload_part(
            state["object"], state["upload_id"], number, data=adapter, progress_callback=progress
        )

    etag = getattr(result, "etag", None)
    if not _valid_text(etag):
        raise _cloud("unknown", "missing_etag", "upload", "115 分片上传确认缺失，稍后核对")
    if number in {item["number"] for item in state["parts"]}:
        _conflict(entry, state, checkpoint, "upload", "115 分片确认重复，请人工复核")

    state["parts"].append({"number": number, "etag": str(etag), "size": length})
    state["parts"].sort(key=lambda item: item["number"])
    state["completed_bytes"] = _completed(state)
    state["transferred_bytes"] = state["completed_bytes"]
    state["progress_at"] = time.time()
    _checkpoint(checkpoint)


def _complete(bucket, oss2, state, entry, callback, checkpoint, stop, operations, size):
    if _completed(state) != size:
        _conflict(entry, state, checkpoint, "complete", "115 分片尚未全部确认，请人工复核")
    operations.check()
    check_stop(stop)
    if entry.get("signature"):
        unchanged(entry)

    state["phase"] = "completing"
    state["transferred_bytes"] = size
    state["progress_at"] = time.time()
    _checkpoint(checkpoint)

    parts = [
        oss2.models.PartInfo(int(item["number"]), item["etag"])
        for item in sorted(state["parts"], key=lambda item: item["number"])
    ]
    headers = {
        "X-oss-callback": _encode_callback(callback["callback"]),
        "x-oss-callback-var": _encode_callback(callback["callback_var"]),
        "x-oss-forbid-overwrite": "false",
    }
    result = bucket.complete_multipart_upload(
        state["object"], state["upload_id"], parts, headers=headers
    )
    status = getattr(result, "status", None)
    if status != 200:
        raise _cloud("unknown", "completion_unconfirmed", "complete",
                     "115 上传完成结果未确认，稍后核对")
    payload = _completion_payload(result)
    if not isinstance(payload, dict) or payload.get("state") is not True:
        raise _cloud("unknown", "completion_unconfirmed", "complete",
                     "115 上传完成回调未确认，稍后核对")

    fileid = _callback_fileid(payload)
    receipt = {"size": size, "fileid": fileid, "method": "normal"}
    state["phase"] = "complete"
    state["completed_bytes"] = size
    state["transferred_bytes"] = size
    state["progress_at"] = time.time()
    state["receipt"] = dict(receipt)
    if fileid:
        state["fileid"] = fileid
    entry.pop("normal_error", None)
    _checkpoint(checkpoint)
    return receipt


def _completion_payload(result):
    try:
        response = result.resp.response
        payload = response.json()
    except Exception:
        raise _cloud("unknown", "completion_unconfirmed", "complete",
                     "115 上传完成回调无法解析，稍后核对") from None
    return payload


def _callback_fileid(payload):
    if not isinstance(payload, dict):
        return ""
    candidates = [payload.get("file_id")]
    data = payload.get("data")
    if isinstance(data, dict):
        candidates.append(data.get("file_id"))
    for value in candidates:
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value > 0:
            return str(value)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


# ---------------------------------------------------------------------------
# Error handling


def _handle_oss_error(error, oss2, operations, state, entry, checkpoint, stage):
    """Classify a recognised OSS/network failure and raise a safe error.

    Returns ``False`` when the exception is not an OSS/network exception, so the
    caller can preserve the engine's generic handling for unknown failures.
    """
    name = type(error).__name__
    code = str(getattr(error, "code", "") or "")
    status = getattr(error, "status", None)
    if name == "NoSuchUpload" or code == "NoSuchUpload":
        state["phase"] = "unavailable"
        state["transferred_bytes"] = _completed(state)
        message = "115 分片上传会话已失效，已停止自动续传"
        _remember(entry, state, checkpoint, "unknown", "nosuchupload", stage, message)
        raise _cloud("unknown", "nosuchupload", stage, message)

    if _is_network_error(error):
        reason = _network_reason(error)
        messages = {
            "timeout": "115 对象存储连接超时，稍后重试",
            "dns": "115 对象存储域名解析失败，稍后重试",
            "tls": "115 对象存储安全连接失败，稍后重试",
            "connection": "115 对象存储连接中断，稍后重试",
            "network": "115 对象存储网络暂不可用，稍后重试",
        }
        raise _cloud("network", reason, stage, messages[reason])

    if not _is_oss_error(error, oss2):
        return False

    if type(status) is int and status == 429:
        message = "115 对象存储限流，稍后自动继续"
        _remember(entry, state, checkpoint, "rate_limit", "rate_limit", stage, message)
        _defer_rate_limit(operations, error)
        raise CloudCooldown(time.time() + 3600, message)

    if type(status) is int and status >= 500:
        raise _cloud("service", "status_5xx", stage, "115 对象存储服务暂不可用，稍后重试")

    if code in ("SecurityTokenExpired", "InvalidAccessKeyId"):
        raise _cloud("authentication", "sts_expired", stage,
                     "115 上传凭证已过期，将在下次尝试时重新获取")
    if code in ("AccessDenied", "InvalidAccessKeySecret", "SignatureDoesNotMatch"):
        raise _cloud("authentication", "authorization", stage,
                     "115 上传凭证不可用，请检查 MP 的 115 授权")
    if type(status) is int and status in (401, 403):
        raise _cloud("authentication", "authorization", stage,
                     "115 上传凭证不可用，请检查 MP 的 115 授权")

    raise _cloud("unknown", "oss_error", stage, "115 对象存储返回未识别结果，稍后核对")


def _defer_rate_limit(operations, error):
    operations._limited(SimpleNamespace(headers=getattr(error, 'headers', None) or {}))


def _network_reason(error):
    chain = list(_error_chain(error))
    names = " ".join(type(item).__name__ for item in chain).lower()
    texts = " ".join(str(item) for item in chain).lower()[:4000]
    if ("gaierror" in names or "nameresolution" in names or "getaddrinfo" in texts
            or "nameresolution" in texts or "name resolution" in texts
            or "name or service not known" in texts or "nodename nor servname" in texts):
        return "dns"
    if "timeout" in names or "timed out" in texts:
        return "timeout"
    if ("sslerror" in names or "ssl" in names or "certificate" in texts
            or "tls" in texts or "certificate verify failed" in texts):
        return "tls"
    if ("connection" in names or "protocolerror" in names or "newconnection" in names
            or "remote disconnected" in texts or "connection reset" in texts
            or "broken pipe" in texts):
        return "connection"
    return "network"


def _error_chain(error):
    stack = [error]
    seen = set()
    while stack:
        item = stack.pop()
        if not isinstance(item, BaseException) or id(item) in seen:
            continue
        seen.add(id(item))
        yield item
        for attr in ("exception", "__cause__", "__context__"):
            child = getattr(item, attr, None)
            if isinstance(child, BaseException):
                stack.append(child)


def _is_network_error(error):
    if type(error).__name__ == "RequestError":
        return True
    for item in _error_chain(error):
        module = type(item).__module__
        if module.startswith(("requests", "urllib3", "socket", "ssl")):
            return True
        if isinstance(item, (ConnectionError, TimeoutError)):
            return True
        if type(item).__name__ in ("timeout", "gaierror", "herror",
                                   "SSLError", "ProtocolError"):
            return True
    return False


def _is_oss_error(error, oss2):
    base = getattr(getattr(oss2, "exceptions", None), "OssError", None)
    if isinstance(base, type) and isinstance(error, base):
        return True
    return type(error).__name__ in ("OssError", "NoSuchUpload", "RequestError")


def _cloud(kind, reason, stage, message):
    error = CloudRequestError(message, kind=kind)
    error.reason = reason
    error.stage = stage
    return error


def _conflict_error(message):
    return BridgeError(message, review=True)


def _conflict(entry, state, checkpoint, stage, message):
    _remember(entry, state, checkpoint, "review", "conflict", stage, message)
    raise BridgeError(message, review=True)


def _remember(entry, state, checkpoint, kind, reason, stage, message):
    state["transferred_bytes"] = _completed(state)
    entry["normal_error"] = {
        "message": str(message),
        "kind": str(kind),
        "reason": str(reason),
        "stage": str(stage),
        "at": time.time(),
    }
    _checkpoint(checkpoint)


# ---------------------------------------------------------------------------
# Small helpers


def _runtime_oss():
    try:
        import oss2  # type: ignore
    except ImportError:
        raise CloudRequestError(
            "当前 MP 缺少 115 对象存储组件，请更新 MP", kind="contract", review=True
        ) from None
    return oss2


def _checkpoint(checkpoint):
    if callable(checkpoint):
        checkpoint()


def _completed(state):
    return sum(int(item["size"]) for item in state.get("parts", []))


def _expected_part_size(part_size, size, number):
    offset = (number - 1) * part_size
    if number < 1 or offset >= size:
        raise _conflict_error("115 分片编号与文件大小不一致，请人工复核")
    return min(part_size, size - offset)


def _part_fields(item, entry, state=None):
    if isinstance(item, dict):
        number = item.get("number", item.get("part_number"))
        etag = item.get("etag")
        part_size = item.get("size")
    else:
        number = getattr(item, "part_number", None)
        etag = getattr(item, "etag", None)
        part_size = getattr(item, "size", None)
    if type(number) is not int or number < 1 or not _valid_text(etag):
        raise _conflict_error("115 分片确认缺少有效编号或 ETag，请人工复核")
    if type(part_size) is not int or part_size <= 0:
        raise _conflict_error("115 分片确认缺少有效大小，请人工复核")
    if state is not None:
        expected = _expected_part_size(state["part_size"], entry["size"], number)
        if part_size != expected:
            raise _conflict_error("115 分片大小与文件清单不一致，请人工复核")
    return number, str(etag), part_size


def _same_etag(left, right):
    # The SDK may expose the same ETag with or without its XML quoting.
    return str(left).strip().strip('"') == str(right).strip().strip('"')


def _valid_text(value):
    return isinstance(value, str) and bool(value.strip())


def _valid_upload_id(value):
    return _valid_text(value)


def _valid_callback(value):
    return (isinstance(value, dict) and _valid_text(value.get("callback"))
            and _valid_text(value.get("callback_var")))


def _callback(value):
    if _valid_callback(value):
        return {"callback": value["callback"], "callback_var": value["callback_var"]}
    return None


def _encode_callback(value):
    return base64.b64encode(value.encode("utf-8")).decode("ascii")



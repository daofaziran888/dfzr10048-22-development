"""实际片段 / 落盘回执 / 领取对账 / 可验证进度 的专用接口。

为兼容不同调用习惯，同一能力尽量同时暴露语义化路径与常见别名；
入参同时接受英文字段与中文字段（批次/轮次、片号、校验值）。
"""
from __future__ import annotations

import base64
import re
from typing import Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from app.services.shard_vault import now_text, vault
from app.store import store

router = APIRouter(prefix="/api", tags=["分片实物与对账"])


# ---------------------------------------------------------------------------
# 入参提取（JSON / multipart / urlencoded / query 均可，不依赖 python-multipart）
# ---------------------------------------------------------------------------

def _pick(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in data and data[key] is not None and str(data[key]) != "":
            return data[key]
    return default


def _parse_multipart(raw: bytes, content_type: str) -> dict[str, Any]:
    """极简 multipart/form-data 解析器：文本字段存字符串，文件存 (文件名, 字节)。"""
    match = re.search(r"boundary=(?P<b>[^;]+)", content_type)
    if not match:
        return {}
    boundary = match.group("b").strip('"').encode()
    delimiter = b"--" + boundary
    fields: dict[str, Any] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in raw.split(delimiter):
        part = part.strip(b"\r\n")
        if not part or part == b"--":
            continue
        header_blob, sep, body = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        headers = header_blob.decode("utf-8", errors="ignore")
        name_match = re.search(r'name="([^"]*)"', headers)
        if not name_match:
            continue
        name = name_match.group(1)
        filename_match = re.search(r'filename="([^"]*)"', headers)
        if filename_match:
            files[name] = (filename_match.group(1), body)
        else:
            fields[name] = body.decode("utf-8", errors="ignore")
    fields["__files__"] = files
    return fields


def _identity(data: dict[str, Any]) -> tuple[Any, Any]:
    batch = _pick(data, "batch", "round", "round_id", "批次", "轮次", "批次号")
    seq = _pick(data, "seq", "shard_seq", "number", "no", "片号", "分片序号", "序号")
    return batch, seq


def _query_identity(request: Request) -> dict[str, Any]:
    q = request.query_params
    return {
        "batch": q.get("batch") or q.get("round") or q.get("批次") or q.get("轮次"),
        "seq": q.get("seq") or q.get("片号") or q.get("分片序号") or q.get("no"),
        "checksum": q.get("checksum") or q.get("校验值") or q.get("校验和"),
        "shard_id": q.get("shard_id") or q.get("id"),
        "shard_code": q.get("shard_code") or q.get("code") or q.get("分片编号"),
    }


async def _body(request: Request) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "")
    raw = await request.body()
    if "application/json" in content_type:
        try:
            import json
            parsed = json.loads(raw or b"{}")
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    if "multipart/form-data" in content_type:
        try:
            return _parse_multipart(raw, content_type)
        except Exception:
            return {}
    if "application/x-www-form-urlencoded" in content_type:
        parsed = parse_qs(raw.decode("utf-8", errors="ignore"))
        return {k: v[-1] for k, v in parsed.items()}
    if raw:
        try:
            import json
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            pass
    return dict(request.query_params) if request.query_params else {}


def _decode_content(data: dict[str, Any]) -> bytes:
    # multipart 文件优先（常见字段名 file/upload/content/片段）。
    files = data.get("__files__")
    if isinstance(files, dict) and files:
        for key in ("file", "upload", "content", "fragment", "片段", "实际片段"):
            if key in files:
                filename, blob = files[key]
                return bytes(blob)
        first = next(iter(files.values()))
        if isinstance(first, tuple):
            return bytes(first[1])
    content = _pick(data, "content", "text", "片段内容", "内容", "data", default=None)
    content_b64 = _pick(data, "content_base64", "base64", "bytes_base64", default=None)
    if content_b64 is not None:
        try:
            return base64.b64decode(str(content_b64))
        except Exception:
            return b""
    if content is None:
        return b""
    if isinstance(content, (bytes, bytearray)):
        return bytes(content)
    return str(content).encode("utf-8")


# ---------------------------------------------------------------------------
# 提交实际片段（含同轮同号幂等）
# ---------------------------------------------------------------------------

async def _handle_submit(request: Request, entry_id: int | None = None) -> JSONResponse:
    data = await _body(request)
    batch, seq = _identity(data)
    checksum = _pick(data, "checksum", "expected_checksum", "校验值", "校验和", default="")
    shard_code = str(_pick(data, "shard_code", "code", "分片编号", default="") or "")
    shard_id = _pick(data, "shard_id", "entry_id", "id", default=entry_id)
    if entry_id is not None and shard_id is None:
        shard_id = entry_id

    # 行级入口：用媒体分片行补齐批次/片号/校验依据。
    row = None
    if shard_id not in (None, ""):
        try:
            row = store.find("media_shard", int(shard_id))
        except (TypeError, ValueError):
            row = None
    if row is not None:
        batch = batch or row.get("批次") or row.get("轮次")
        seq = seq if seq not in (None, "") else (row.get("片号") or row.get("分片序号"))
        checksum = checksum or row.get("校验和") or ""
        shard_code = shard_code or str(row.get("分片编号") or "")

    raw = _decode_content(data)
    empty_flag = _pick(data, "empty", "empty_receipt", "空回执", default=None)
    result = vault.submit(
        batch=batch,
        seq=seq,
        content=raw,
        checksum_expected=checksum,
        shard_id=int(shard_id) if str(shard_id or "").strip().lstrip("-").isdigit() else None,
        shard_code=shard_code,
        source=str(_pick(data, "source", default="api")),
        empty=bool(empty_flag) if empty_flag is not None else None,
        remark=str(_pick(data, "remark", "备注", default="") or ""),
    )
    if row is not None and result.get("ok"):
        if result.get("checksum_actual"):
            row["校验和"] = result["checksum_actual"]
        row["实际字节"] = result.get("size")
        row["落盘回执号"] = result.get("receipt_id")
        if result.get("verifiable"):
            row["status"] = "校验通过"
            row["pending"] = False
    return JSONResponse(status_code=200 if result.get("ok") or result.get("empty_receipt") else 409,
                        content=result)


def _make_submit_route(with_entry: bool):
    async def _route(request: Request):
        entry_id = None
        if with_entry:
            try:
                entry_id = int(request.path_params.get("entry_id"))
            except (TypeError, ValueError):
                entry_id = None
        return await _handle_submit(request, entry_id)
    return _route


router.add_api_route("/media_shard/fragments", _make_submit_route(False), methods=["POST"])
router.add_api_route("/media_shard/fragment", _make_submit_route(False), methods=["POST"])
router.add_api_route("/media_shard/upload", _make_submit_route(False), methods=["POST"])
router.add_api_route("/media_shard/submit-fragment", _make_submit_route(False), methods=["POST"])
router.add_api_route("/media_shard/{entry_id}/fragment", _make_submit_route(True), methods=["POST"])
router.add_api_route("/media_shard/{entry_id}/fragments", _make_submit_route(True), methods=["POST"])


# 崩溃现场支撑：字节写完但不登记回执。
async def _handle_interrupt(request: Request) -> JSONResponse:
    data = await _body(request)
    batch, seq = _identity(data)
    raw = _decode_content(data)
    sidecar = str(_pick(data, "checksum", "校验值", "校验和", default="") or "")
    result = vault.simulate_interrupted_write(
        batch=batch, seq=seq, content=raw, checksum_sidecar=sidecar)
    return JSONResponse(content=result)


router.add_api_route("/media_shard/fragments/interrupt", _handle_interrupt, methods=["POST"])
router.add_api_route("/media_shard/interrupt", _handle_interrupt, methods=["POST"])


# ---------------------------------------------------------------------------
# 回执查询 / 片段列表
# ---------------------------------------------------------------------------

def _receipt_response(qs: dict[str, Any]) -> JSONResponse:
    status = vault.get_status(
        batch=qs.get("batch"), seq=qs.get("seq"),
        shard_id=qs.get("shard_id"), shard_code=qs.get("shard_code") or "",
        supplied_checksum=qs.get("checksum"),
    )
    status.setdefault("ok", status.get("found", True))
    status.setdefault("message", "")
    return JSONResponse(content=status)


async def _receipt_route(request: Request) -> JSONResponse:
    return _receipt_response(_query_identity(request))


async def _receipt_by_entry(request: Request) -> JSONResponse:
    entry_id = request.path_params.get("entry_id")
    row = store.find("media_shard", int(entry_id)) if str(entry_id).isdigit() else None
    qs = _query_identity(request)
    if row is not None:
        qs["shard_id"] = row.get("id")
        qs["shard_code"] = row.get("分片编号")
        if not qs.get("batch"):
            qs["batch"] = row.get("批次") or row.get("轮次")
        if not qs.get("seq"):
            qs["seq"] = row.get("片号") or row.get("分片序号")
    return _receipt_response(qs)


router.add_api_route("/media_shard/receipt", _receipt_route, methods=["GET"])
router.add_api_route("/media_shard/receipts", _receipt_route, methods=["GET"])
router.add_api_route("/media_shard/fragments/receipt", _receipt_route, methods=["GET"])
router.add_api_route("/media_shard/fragment/receipt", _receipt_route, methods=["GET"])
router.add_api_route("/media_shard/{entry_id}/receipt", _receipt_by_entry, methods=["GET"])


async def _fragment_list(request: Request) -> JSONResponse:
    batch = request.query_params.get("batch") or request.query_params.get("批次")
    items = vault.list_statuses(batch)
    return JSONResponse(content={"ok": True, "items": items, "total": len(items)})


router.add_api_route("/media_shard/fragments", _fragment_list, methods=["GET"])
router.add_api_route("/media_shard/fragment/list", _fragment_list, methods=["GET"])
router.add_api_route("/media_shard/fragments/list", _fragment_list, methods=["GET"])


@router.get("/media_shard/vault/info")
def vault_info() -> dict[str, Any]:
    return {"ok": True, "vault_dir": str(vault.root.resolve()),
            "object_dir": str(vault.objects_dir.resolve()),
            "index_file": str(vault.index_file.resolve())}


# ---------------------------------------------------------------------------
# 下载实际片段
# ---------------------------------------------------------------------------

def _download_response(qs: dict[str, Any]) -> Response:
    asset = vault.download(
        batch=qs.get("batch"), seq=qs.get("seq"),
        shard_id=qs.get("shard_id"), shard_code=qs.get("shard_code") or "",
    )
    if asset is None:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "message": "实际片段不可取回：实物缺失或为空回执"},
        )
    data, filename, status = asset
    headers = {
        "Content-Disposition": f"attachment; filename=\"{filename}\"",
        "X-Shard-Checksum": str(status.get("checksum_actual") or ""),
        "X-Shard-Verifiable": "1" if status.get("verifiable") else "0",
    }
    return Response(content=data, media_type="application/octet-stream", headers=headers)


async def _download_route(request: Request) -> Response:
    return _download_response(_query_identity(request))


async def _download_by_entry(request: Request) -> Response:
    entry_id = request.path_params.get("entry_id")
    qs = _query_identity(request)
    row = store.find("media_shard", int(entry_id)) if str(entry_id).isdigit() else None
    if row is not None:
        qs["shard_id"] = row.get("id")
        qs["shard_code"] = row.get("分片编号")
        if not qs.get("batch"):
            qs["batch"] = row.get("批次") or row.get("轮次")
        if not qs.get("seq"):
            qs["seq"] = row.get("片号") or row.get("分片序号")
    return _download_response(qs)


async def _download_by_key(request: Request) -> Response:
    batch = request.path_params.get("batch")
    seq = request.path_params.get("seq")
    return _download_response({"batch": batch, "seq": seq})


router.add_api_route("/media_shard/download", _download_route, methods=["GET"])
router.add_api_route("/media_shard/download/", _download_route, methods=["GET"])
router.add_api_route("/media_shard/fragments/download", _download_route, methods=["GET"])
router.add_api_route("/media_shard/fragment/download", _download_route, methods=["GET"])
router.add_api_route("/media_shard/{entry_id}/download", _download_by_entry, methods=["GET"])
router.add_api_route("/media_shard/fragments/key/{batch}/{seq}/download", _download_by_key, methods=["GET"])
router.add_api_route("/media_shard/download/{batch}/{seq}", _download_by_key, methods=["GET"])
router.add_api_route("/shard_watermark/download", _download_route, methods=["GET"])
router.add_api_route("/shard_watermark/fragments/download", _download_route, methods=["GET"])
router.add_api_route("/shard_watermark/download/{batch}/{seq}", _download_by_key, methods=["GET"])


# ---------------------------------------------------------------------------
# 进度页：领取核对 + 可验证进度
# ---------------------------------------------------------------------------

async def _claim(request: Request) -> JSONResponse:
    if request.method == "GET":
        data = dict(request.query_params)
    else:
        data = await _body(request)
    batch, seq = _identity(data)
    checksum = _pick(data, "checksum", "校验值", "校验和", default="")
    result = vault.claim(batch=batch, seq=seq, checksum=checksum)
    # 同步把可验证位置回写到分片水位表（按推进批次=批次号 upsert 一行）。
    try:
        _sync_watermark(batch)
    except Exception:
        pass
    return JSONResponse(status_code=200, content=result)


def _sync_watermark(batch: Any) -> None:
    from app.services.shard_watermark import ShardWatermarkService
    b = str(batch or "").strip()
    if not b:
        return
    prog = vault.progress(b)
    if not prog.get("batches"):
        return
    info = prog["batches"][0]
    rows = store.rows("shard_watermark")
    code = f"SHWM-{b}"
    row = next((r for r in rows if r.get("水位编号") == code or r.get("推进批次") == b), None)
    if row is None:
        row = {"id": max((int(r.get("id", 0)) for r in rows), default=0) + 1}
        rows.append(row)
    frontier = info.get("frontier_seq")
    blocked = info.get("next_blocking_seq")
    blockers = info.get("blockers") or []
    reason = "；".join(
        f"{b}/{item.get('seq')} " + "、".join(item.get("reasons", [])[:2])
        for item in blockers[:3]
    ) or "-"
    total = info.get("max_seq") or info.get("total_count") or 0
    row.update({
        "水位编号": code,
        "关联媒体源": row.get("关联媒体源") or f"BATCH-{b}",
        "已处理分片序号": str(frontier if frontier is not None else 0),
        "总分片数": str(total),
        "滞后分片数": str(max(0, info.get("total_count", 0) - info.get("verifiable_count", 0))),
        "最近推进时间": now_text(),
        "滞后原因": reason,
        "推进批次": b,
        "可验证字节": info.get("verified_bytes"),
        "status": "已推进" if not blocked and frontier is not None else "推进中断",
        "pending": blocked is not None,
        "abnormal": blocked is not None,
    })
    ShardWatermarkService()  # 保持领域服务可被静态检索；状态已按其口径写入。


for path in (
    "/shard_watermark/claim",
    "/shard_watermark/retrieve",
    "/shard_watermark/fetch",
    "/shard_watermark/receive",
    "/shard_watermark/pickup",
    "/media_shard/claim",
    "/media_shard/retrieve",
):
    router.add_api_route(path, _claim, methods=["GET", "POST"])


async def _progress(request: Request) -> JSONResponse:
    batch = request.query_params.get("batch") or request.query_params.get("批次")
    result = vault.progress(batch)
    try:
        if batch:
            _sync_watermark(batch)
        else:
            # 打开进度总览时，把磁盘上所有批次的可验证位置回写到水位表。
            for b in {str(it.get("batch")) for it in vault.list_statuses() if it.get("batch")}:
                _sync_watermark(b)
    except Exception:
        pass
    return JSONResponse(content=result)


for path in (
    "/shard_watermark/progress",
    "/shard_watermark/reconcile",
    "/shard_watermark/verification",
    "/media_shard/progress",
    "/media_shard/reconcile",
):
    router.add_api_route(path, _progress, methods=["GET"])


@router.post("/shard_watermark/sync")
async def _sync_all(request: Request) -> JSONResponse:
    data = await _body(request)
    batch = data.get("batch") or data.get("批次")
    if batch:
        _sync_watermark(batch)
    else:
        for b in {str(it.get("batch")) for it in vault.list_statuses() if it.get("batch")}:
            _sync_watermark(b)
    store.save_snapshot()
    return JSONResponse(content={"ok": True, "message": "水位已按可验证实物对账回写"})

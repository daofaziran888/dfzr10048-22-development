"""实际分片片段仓库：把字节、校验依据与落盘回执持久化到磁盘，
服务重启后通过扫描对象与索引完成恢复、对账和进度核算。

身份键为「批次（轮次）+ 片号」：同轮同号重送只保留一份实物与回执（只计一次），
不同批次（轮次）的同片号是互相独立的实物（如 A/2 与 B/2）。

进度铁律：只有「字节可取回（非空）」且「实时重算校验值与校验依据匹配」的片段，
其字节才允许计入可验证进度；空回执、缺字节、校验不符都必须暴露为阻断项，不得跳过。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_ROOT = Path(os.environ.get("SHARD_VAULT_DIR", str(_BACKEND_ROOT / "data" / "shard_vault")))


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def norm_batch(batch: Any) -> str:
    return str(batch or "").strip()


def norm_seq(seq: Any) -> int | str:
    """片号尽量解析为整数（'02' -> 2），无法解析时退化为安全字符串。"""
    if isinstance(seq, int):
        return seq
    text = str(seq if seq is not None else "").strip()
    if text == "":
        return ""
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    match = re.search(r"(\d+)", text)
    if match:
        return int(match.group(1))
    return text


def identity_key(batch: Any, seq: Any) -> str:
    b = norm_batch(batch).casefold()
    s = norm_seq(seq)
    return f"{b}|{s}"


def slugify(value: Any) -> str:
    text = str(value if value is not None else "").strip()
    text = re.sub(r"[^\w.\-一-鿿]+", "_", text, flags=re.UNICODE)
    return text[:80] or "_"


def digest_forms(data: bytes) -> dict[str, str]:
    md5_full = hashlib.md5(data).hexdigest()
    sha_full = hashlib.sha256(data).hexdigest()
    return {
        "checksum": md5_full[:8],
        "md5": md5_full,
        "sha256": sha_full,
        "sha256_16": sha_full[:16],
    }


def verify_checksum(expected: Any, data: bytes) -> tuple[bool, dict[str, str]]:
    """宽松比对校验值：兼容 8 位 md5 前缀、完整 md5、sha1、sha256 及其前缀、crc32/adler32。

    大小写不敏感；对于长度 >=8 的十六进制填报值，允许作为任一完整摘要的前缀匹配。
    """
    forms = digest_forms(data)
    text = str(expected or "").strip().lower()
    if not text:
        return False, forms
    extra = {
        "sha1": hashlib.sha1(data).hexdigest(),
        "crc32": f"{(zlib.crc32(data) & 0xFFFFFFFF):08x}",
        "adler32": f"{(zlib.adler32(data) & 0xFFFFFFFF):08x}",
    }
    all_forms = {**forms, **extra}
    candidates = {v.lower() for v in all_forms.values()}
    if text in candidates:
        return True, forms
    if re.fullmatch(r"[0-9a-f]+", text) and len(text) >= 8:
        for full in (forms["md5"], extra["sha1"], forms["sha256"]):
            if full.startswith(text) or (len(text) >= len(full) and text.startswith(full)):
                return True, forms
    return False, forms


class ShardVault:
    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root) if root else _DEFAULT_ROOT
        self.objects_dir = self.root / "objects"
        self.index_file = self.root / "index.json"
        self.lock = threading.RLock()
        self._records: dict[str, dict[str, Any]] = {}
        self.reconcile()

    # ---------- 持久化底层 ----------

    def _load_index(self) -> dict[str, Any]:
        if not self.index_file.exists():
            return {"records": {}}
        try:
            return json.loads(self.index_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            # 索引损坏不能影响实物恢复：备份坏索引后按空索引重建。
            backup = self.index_file.with_suffix(f".broken-{int(time.time())}.json")
            try:
                self.index_file.rename(backup)
            except OSError:
                pass
            return {"records": {}}

    def _save_index_locked(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "updated_at": now_text(), "records": self._records}
        tmp = self.index_file.with_name(f".{self.index_file.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.index_file)

    def _object_path_locked(self, batch: str, seq: int | str, stored_name: str | None = None) -> Path:
        name = stored_name or f"{seq}.bin"
        return self.objects_dir / slugify(batch) / slugify(name)

    def _write_bytes_atomic(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.part")
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)

    # ---------- 启动恢复 / 对账 ----------

    def reconcile(self) -> dict[str, Any]:
        """扫描索引与对象目录：补登孤儿实物、标记丢失对象，返回对账摘要。"""
        with self.lock:
            loaded = self._load_index()
            raw_records = loaded.get("records", {}) if isinstance(loaded, dict) else {}
            self._records = {str(k): v for k, v in raw_records.items() if isinstance(v, dict)}

            known_paths: set[str] = set()
            for key, record in self._records.items():
                rel = record.get("object_relpath")
                if rel:
                    known_paths.add(str((self.root / rel).resolve()))
                obj = self._record_object_path(record)
                if obj is not None:
                    known_paths.add(str(obj.resolve()))
                    if obj.exists() and obj.is_file():
                        record["bytes_present"] = obj.stat().st_size > 0
                        record["disk_size"] = obj.stat().st_size
                    else:
                        record["bytes_present"] = False
                        record["disk_size"] = 0

            # 递归扫描 objects 目录，发现「字节已写完、登记中断」的孤儿实物。
            orphans: list[dict[str, Any]] = []
            if self.objects_dir.exists():
                for path in sorted(self.objects_dir.rglob("*")):
                    if not path.is_file() or path.name.startswith("."):
                        continue
                    if path.suffix in {".json", ".md5", ".sha256", ".receipt"}:
                        continue
                    if str(path.resolve()) in known_paths:
                        continue
                    orphan = self._adopt_orphan_file(path)
                    if orphan:
                        orphans.append(orphan)
            self._save_index_locked()
            return {"records": len(self._records), "orphans": len(orphans)}

    def _record_object_path(self, record: dict[str, Any]) -> Path | None:
        rel = record.get("object_relpath")
        if rel:
            candidate = self.root / str(rel)
            if candidate.exists():
                return candidate
        batch = norm_batch(record.get("batch"))
        seq = norm_seq(record.get("seq"))
        stored = record.get("stored_name")
        if batch == "":
            return None
        return self._object_path_locked(batch, seq, stored if isinstance(stored, str) else None)

    def _adopt_orphan_file(self, path: Path) -> dict[str, Any] | None:
        try:
            rel = path.relative_to(self.objects_dir)
        except ValueError:
            return None
        parts = rel.parts
        # 支持 objects/<批次>/<片号>.bin 以及 <批次>-<片号>.bin 等常见落盘命名。
        batch = parts[0] if len(parts) >= 2 else ""
        stem = path.stem
        seq: int | str = stem
        if len(parts) >= 2:
            seq = norm_seq(stem)
        else:
            match = re.match(r"^(?P<b>.+?)[-_.](?P<s>\d+)$", stem)
            if match:
                batch, seq = match.group("b"), int(match.group("s"))
        key = identity_key(batch, seq)
        if key in self._records:
            return None
        data = path.read_bytes()
        forms = digest_forms(data)
        sidecar_checksum = self._read_sidecar_checksum(path)
        object_rel = str(path.relative_to(self.root))
        record: dict[str, Any] = {
            "key": key,
            "batch": norm_batch(batch),
            "seq": seq,
            "shard_id": None,
            "shard_code": "",
            "size": len(data),
            "empty": len(data) == 0,
            "stored_name": path.name,
            "object_relpath": object_rel,
            **forms,
            "checksum_expected": sidecar_checksum,
            "source": "orphan-scan",
            "recovered": True,
            "has_receipt": False,
            "receipt": None,
            "resend_count": 0,
            "events": [{"at": now_text(), "type": "orphan_recovered",
                        "detail": "磁盘发现已写完但登记中断的实物，已恢复待对账"}],
            "created_at": now_text(),
            "updated_at": now_text(),
            "bytes_present": path.exists() and path.is_file(),
            "disk_size": path.stat().st_size,
        }
        self._records[key] = record
        return record

    @staticmethod
    def _read_sidecar_checksum(blob_path: Path) -> str:
        for suffix in (".md5", ".sha256", ".checksum"):
            side = blob_path.with_suffix(blob_path.suffix + suffix)
            if side.exists():
                text = side.read_text(encoding="utf-8", errors="ignore").strip()
                match = re.search(r"[0-9a-fA-F]{8,64}", text)
                if match:
                    return match.group(0)
        receipt_side = blob_path.with_suffix(".receipt.json")
        if receipt_side.exists():
            try:
                payload = json.loads(receipt_side.read_text(encoding="utf-8"))
                return str(payload.get("checksum_expected") or payload.get("checksum") or "")
            except (json.JSONDecodeError, OSError):
                return ""
        return ""

    # ---------- 写入 / 重送 ----------

    def submit(
        self,
        *,
        batch: Any,
        seq: Any,
        content: bytes | str | None = None,
        checksum_expected: Any = "",
        shard_id: int | None = None,
        shard_code: str = "",
        source: str = "ui",
        empty: bool | None = None,
        remark: str = "",
    ) -> dict[str, Any]:
        b = norm_batch(batch)
        s = norm_seq(seq)
        if b == "" or s == "":
            return {"ok": False, "code": "missing_identity",
                    "message": "缺少批次（轮次）或片号，无法提交实际片段"}

        if content is None:
            data = b""
        elif isinstance(content, str):
            data = content.encode("utf-8")
        else:
            data = bytes(content)
        is_empty = len(data) == 0 if empty is None else bool(empty) and len(data) == 0

        expected = str(checksum_expected or "").strip()
        forms = digest_forms(data) if data else {"checksum": "", "md5": "", "sha256": "", "sha256_16": ""}
        matched, forms = (verify_checksum(expected, data) if expected else (not is_empty, forms))

        key = identity_key(b, s)
        with self.lock:
            existing = self._records.get(key)
            duplicate = existing is not None and existing.get("has_receipt")
            orphan_upgrade = existing is not None and not existing.get("has_receipt")

            # 同轮同号且已有完整回执：重送只累计重送次数，绝不产生第二份计数。
            if duplicate:
                prior_checksum = str(existing.get("checksum") or "")
                same = (not data) or (prior_checksum == forms["checksum"]) or (
                    expected and verify_checksum(expected, self.read_bytes(existing) or b"")[0]
                )
                existing["resend_count"] = int(existing.get("resend_count", 0)) + 1
                existing["updated_at"] = now_text()
                existing.setdefault("events", []).append({
                    "at": now_text(), "type": "resend_dedup",
                    "detail": "同轮同号重送，系统去重且只计一次",
                })
                if shard_id is not None and not existing.get("shard_id"):
                    existing["shard_id"] = shard_id
                if shard_code and not existing.get("shard_code"):
                    existing["shard_code"] = shard_code
                self._save_index_locked()
                status = self.status_of(existing, supplied_checksum=expected or None)
                status.update({
                    "ok": True, "duplicate": True, "counted_once": True,
                    "same_content": bool(same),
                    "message": f"{b}/{s} 同轮同号片段已落盘，重送已去重，只计一次"
                               + ("" if same else "；注意：重送内容校验值与原实物不一致，已保留原实物并标记冲突"),
                })
                if not same:
                    status["content_conflict"] = True
                    status["ok"] = False
                    status["message"] = f"{b}/{s} 重送内容与已落盘实物不一致，已保留别次实物证据，请人工对账"
                return status

            stored_name = f"{slugify(s)}.bin"
            object_path = self._object_path_locked(b, s, stored_name)
            object_rel = str(object_path.relative_to(self.root))

            if is_empty:
                # 空回执：只写回执索引，不写有效字节（或写 0 字节占位）。
                object_path.parent.mkdir(parents=True, exist_ok=True)
                object_path.touch(exist_ok=True)
                size = 0
            else:
                self._write_bytes_atomic(object_path, data)
                size = len(data)

            receipt_id = f"RCPT-{slugify(b)}-{slugify(s)}-{uuid.uuid4().hex[:8]}"
            receipt = {
                "receipt_id": receipt_id,
                "批次": b,
                "轮次": b,
                "片号": s if isinstance(s, int) else str(s),
                "shard_id": shard_id,
                "shard_code": shard_code,
                "size": size,
                "分片字节": str(size),
                "checksum": forms["checksum"],
                "校验和": forms["checksum"],
                "md5": forms["md5"],
                "sha256": forms["sha256"],
                "checksum_expected": expected,
                "empty": is_empty,
                "stored_path": str(object_path.resolve()),
                "object_relpath": object_rel,
                "received_at": now_text(),
                "落盘时间": now_text(),
                "source": source,
                "remark": remark,
            }
            record: dict[str, Any] = {
                "key": key,
                "batch": b,
                "seq": s,
                "shard_id": shard_id,
                "shard_code": shard_code,
                "size": size,
                "empty": is_empty,
                "stored_name": stored_name,
                "object_relpath": object_rel,
                **forms,
                "checksum_expected": expected,
                "checksum_match_at_submit": matched,
                "source": source,
                "recovered": bool(orphan_upgrade),
                "has_receipt": True,
                "receipt": receipt,
                "receipt_id": receipt_id,
                # 孤儿实物首次补单不算「重送」；只有已有完整回执后的同轮同号再投才累计。
                "resend_count": int((existing or {}).get("resend_count", 0)),
                "events": (existing or {}).get("events", []) + [{
                    "at": now_text(),
                    "type": "receipt_issued",
                    "detail": "空回执已登记（无有效字节）" if is_empty else "实际片段落盘并出具回执",
                }],
                "created_at": (existing or {}).get("created_at", now_text()),
                "updated_at": now_text(),
            }
            self._records[key] = record
            self._save_index_locked()
            status = self.status_of(record)
            if is_empty:
                status.update({"ok": True, "duplicate": False, "empty_receipt": True,
                               "message": f"{b}/{s} 已登记为空回执：没有可取回的实际字节，进度不得跳过该片"})
            elif expected and not matched:
                status.update({"ok": True, "duplicate": False, "checksum_match": False,
                               "message": f"{b}/{s} 片段已落盘，但校验值与填报依据不符，暂不计入可验证进度"})
            else:
                prefix = "已恢复孤儿实物并补全" if orphan_upgrade else "实际片段已提交并"
                status.update({"ok": True, "duplicate": False,
                               "message": f"{b}/{s} {prefix}落盘回执（{size} 字节，校验 {forms['checksum']}）"})
            return status

    def simulate_interrupted_write(self, *, batch: Any, seq: Any, content: bytes | str,
                                   checksum_sidecar: str = "") -> dict[str, Any]:
        """测试/演练支撑：只把字节写完并 fsync 到磁盘，但不登记索引/回执，
        模拟「A/2 字节已写完、登记中断、来源补报在途」的崩溃现场。"""
        b = norm_batch(batch)
        s = norm_seq(seq)
        if isinstance(content, str):
            content = content.encode("utf-8")
        path = self._object_path_locked(b, s, f"{slugify(s)}.bin")
        with self.lock:
            self._write_bytes_atomic(path, bytes(content))
            if checksum_sidecar:
                path.with_suffix(path.suffix + ".md5").write_text(
                    checksum_sidecar.strip() + "\n", encoding="utf-8")
            # 确保索引中不留完整回执；若有旧记录则移除回执降级为重新扫描。
            self._records.pop(identity_key(b, s), None)
            self._save_index_locked()
        self.reconcile()
        return {"ok": True, "batch": b, "seq": s, "stored_path": str(path.resolve()),
                "message": f"{b}/{s} 字节已写完但登记中断，可重启服务后领取恢复"}

    # ---------- 读取 / 状态 / 对账 ----------

    def read_bytes(self, record: dict[str, Any]) -> bytes | None:
        path = self._record_object_path(record)
        if path is None or not path.exists() or not path.is_file():
            return None
        try:
            return path.read_bytes()
        except OSError:
            return None

    def _registration_info(self, record: dict[str, Any]) -> dict[str, Any]:
        """查询媒体分片元信息登记（来源补报）是否已存在。延迟导入避免循环依赖。"""
        try:
            from app.store import store
        except Exception:  # pragma: no cover
            return {"registered": False}
        rows = store.rows("media_shard")
        shard_id = record.get("shard_id")
        shard_code = str(record.get("shard_code") or "")
        batch = norm_batch(record.get("batch"))
        seq = norm_seq(record.get("seq"))
        for row in rows:
            if shard_id is not None and int(row.get("id", -1)) == int(shard_id):
                return {"registered": True, "registration_id": row.get("id"),
                        "shard_code": row.get("分片编号")}
            if shard_code and str(row.get("分片编号") or "") == shard_code:
                return {"registered": True, "registration_id": row.get("id"),
                        "shard_code": shard_code}
            row_batch = str(row.get("批次") or row.get("轮次") or "").strip()
            row_seq = norm_seq(row.get("片号") if row.get("片号") is not None else row.get("分片序号"))
            if batch and row_batch == batch and row_seq == seq:
                return {"registered": True, "registration_id": row.get("id"),
                        "shard_code": row.get("分片编号")}
        return {"registered": False}

    def status_of(self, record: dict[str, Any], supplied_checksum: str | None = None) -> dict[str, Any]:
        with self.lock:
            data = self.read_bytes(record)
        retrievable = data is not None and len(data) > 0
        actual_size = len(data) if data is not None else 0
        if actual_size == 0:
            actual_size = int(record.get("disk_size") or record.get("size") or 0)

        expected = str(
            supplied_checksum
            or record.get("checksum_expected")
            or (record.get("receipt") or {}).get("checksum_expected")
            or record.get("checksum")
            or ""
        ).strip()
        if data is not None and len(data) > 0:
            match, forms = verify_checksum(expected, data) if expected else (False, digest_forms(data))
        else:
            forms = {k: str(record.get(k) or "") for k in ("checksum", "md5", "sha256", "sha256_16")}
            match = False

        has_receipt = bool(record.get("has_receipt")) and bool(record.get("receipt"))
        is_empty = bool(record.get("empty")) or actual_size == 0
        reg = self._registration_info(record)

        missing: list[str] = []
        if not retrievable:
            missing.append("实际片段字节（可取回的非空实物）" if not has_receipt
                           else "实际片段字节：回执为空回执，没有可取回的非空字节")
        if not expected:
            missing.append("校验依据（校验值缺失）")
        elif retrievable and not match:
            missing.append("校验依据：实时重算校验值与填报校验值不匹配（校验不符）")
        if not has_receipt:
            missing.append("落盘回执（登记中断，尚未出具回执）")
        if not reg.get("registered"):
            missing.append("元信息登记 / 来源补报")

        verifiable = retrievable and bool(expected) and match
        return {
            "key": record.get("key"),
            "batch": record.get("batch"),
            "轮次": record.get("batch"),
            "seq": record.get("seq"),
            "片号": record.get("seq"),
            "shard_id": record.get("shard_id"),
            "shard_code": record.get("shard_code"),
            "retrievable": retrievable,
            "可取回": retrievable,
            "size": actual_size,
            "分片字节": str(actual_size),
            "empty_receipt": is_empty and has_receipt,
            "空回执": is_empty and has_receipt,
            "checksum_expected": expected,
            "校验值": expected,
            "checksum_actual": forms.get("checksum", ""),
            "checksum": forms.get("checksum", ""),
            "md5": forms.get("md5", ""),
            "sha256": forms.get("sha256", ""),
            "checksum_match": match,
            "校验匹配": match,
            "has_receipt": has_receipt,
            "有落盘回执": has_receipt,
            "receipt": record.get("receipt"),
            "receipt_id": record.get("receipt_id"),
            "registered": reg.get("registered", False),
            "已登记": reg.get("registered", False),
            "registration": reg,
            "recovered": bool(record.get("recovered")) or (record.get("source") == "orphan-scan"),
            "已恢复": bool(record.get("recovered")) or (record.get("source") == "orphan-scan"),
            "orphan": not has_receipt,
            "verifiable": verifiable,
            "可计入进度": verifiable,
            "counted_bytes": actual_size if verifiable else 0,
            "missing_bases": missing,
            "还缺依据": missing,
            "resend_count": int(record.get("resend_count", 0)),
            "updated_at": record.get("updated_at"),
        }

    def find(
        self,
        *,
        batch: Any = None,
        seq: Any = None,
        shard_id: int | str | None = None,
        shard_code: str = "",
    ) -> dict[str, Any] | None:
        with self.lock:
            if batch is not None and norm_batch(batch) and seq not in (None, ""):
                return self._records.get(identity_key(batch, seq))
            if shard_id not in (None, ""):
                try:
                    sid = int(shard_id)
                except (TypeError, ValueError):
                    sid = -1
                for record in self._records.values():
                    if record.get("shard_id") is not None and int(record.get("shard_id", -2)) == sid:
                        return record
            if shard_code:
                for record in self._records.values():
                    if str(record.get("shard_code") or "") == str(shard_code):
                        return record
        return None

    def get_status(
        self,
        *,
        batch: Any = None,
        seq: Any = None,
        shard_id: int | str | None = None,
        shard_code: str = "",
        supplied_checksum: str | None = None,
    ) -> dict[str, Any]:
        record = self.find(batch=batch, seq=seq, shard_id=shard_id, shard_code=shard_code)
        if record is None:
            b = norm_batch(batch)
            s = norm_seq(seq)
            return {
                "ok": False, "found": False, "batch": b, "seq": s if s != "" else None,
                "retrievable": False, "checksum_match": False, "has_receipt": False,
                "verifiable": False, "recovered": False,
                "missing_bases": ["实际片段字节", "校验依据", "落盘回执", "元信息登记 / 来源补报"],
                "还缺依据": ["实际片段字节", "校验依据", "落盘回执", "元信息登记 / 来源补报"],
                "message": f"未找到 {b}/{s} 的任何落盘实物或回执" if b else "未找到对应片段",
            }
        return self.status_of(record, supplied_checksum=supplied_checksum)

    def claim(self, *, batch: Any, seq: Any, checksum: Any = "") -> dict[str, Any]:
        """值班员持批次/片号/校验值领取：只做恢复核对，不补开回执、不替代重送。"""
        b = norm_batch(batch)
        s = norm_seq(seq)
        supplied = str(checksum or "").strip()
        with self.lock:
            record = self._records.get(identity_key(b, s))
            if record is None:
                result = self.get_status(batch=b, seq=s, supplied_checksum=supplied or None)
                result.update({"ok": False, "claimed": False,
                               "message": f"{b}/{s} 未恢复：磁盘没有可取回的实物，也没有回执"})
                return result
            # 若实物是无依据孤儿且值班员带来了校验值，把该依据暂存到恢复目录（仍不构成回执）。
            if supplied and not record.get("checksum_expected"):
                record["checksum_expected"] = supplied
                self._save_index_locked()
            status = self.status_of(record, supplied_checksum=supplied or None)

        if status["verifiable"] and status["has_receipt"]:
            headline = f"{b}/{s} 已恢复且校验匹配，落盘回执齐全，可以领取下载"
        elif status["verifiable"]:
            headline = f"{b}/{s} 已恢复，字节可取回且校验匹配，可计入进度；但仍缺：" + "、".join(status["missing_bases"])
        elif status["retrievable"] and not status["checksum_match"]:
            headline = f"{b}/{s} 实物已恢复，但校验不匹配，不能计入进度；待补依据：" + "、".join(status["missing_bases"])
        else:
            headline = f"{b}/{s} 尚不可领取，需要看清缺口：" + "、".join(status["missing_bases"])
        status.update({"ok": True, "claimed": bool(status["verifiable"]), "message": headline})
        return status

    def download(
        self,
        *,
        batch: Any = None,
        seq: Any = None,
        shard_id: int | str | None = None,
        shard_code: str = "",
    ) -> tuple[bytes, str, dict[str, Any]] | None:
        record = self.find(batch=batch, seq=seq, shard_id=shard_id, shard_code=shard_code)
        if record is None:
            return None
        data = self.read_bytes(record)
        if data is None or len(data) == 0:
            return None
        b = norm_batch(record.get("batch")) or "shard"
        s = norm_seq(record.get("seq"))
        filename = f"{slugify(b)}-{slugify(s)}.bin"
        return data, filename, self.status_of(record)

    # ---------- 列表与进度 ----------

    def list_statuses(self, batch: Any = None) -> list[dict[str, Any]]:
        with self.lock:
            records = list(self._records.values())
        if batch is not None and norm_batch(batch):
            wanted = norm_batch(batch).casefold()
            records = [r for r in records if norm_batch(r.get("batch")).casefold() == wanted]
        result = [self.status_of(r) for r in records]
        result.sort(key=lambda x: (str(x.get("batch") or ""),
                                   x.get("seq") if isinstance(x.get("seq"), int) else 0))
        return result

    def progress(self, batch: Any = None) -> dict[str, Any]:
        """按批次核算可验证进度。

        - verified_bytes：所有可取回且校验匹配片段的字节总和（铁律口径）。
        - frontier_seq：从该批次最小片号起连续可验证到达的位置；空回执/缺口阻断，不得跳过。
        """
        statuses = self.list_statuses(batch)
        groups: dict[str, list[dict[str, Any]]] = {}
        for item in statuses:
            groups.setdefault(str(item.get("batch") or ""), []).append(item)

        batches: list[dict[str, Any]] = []
        for b, items in sorted(groups.items()):
            int_seqs = [it["seq"] for it in items if isinstance(it.get("seq"), int)]
            min_seq = min(int_seqs) if int_seqs else 1
            verifiable = [it for it in items if it.get("verifiable")]
            verified_bytes = sum(int(it.get("counted_bytes") or 0) for it in verifiable)
            by_seq = {it["seq"]: it for it in items if isinstance(it.get("seq"), int)}
            frontier: int | None = None
            blockers: list[dict[str, Any]] = []
            cursor = min_seq
            while cursor in by_seq:
                if by_seq[cursor].get("verifiable"):
                    frontier = cursor
                    cursor += 1
                else:
                    blockers.append({"seq": cursor,
                                     "reasons": by_seq[cursor].get("missing_bases", [])})
                    break
            # 集合中更靠后的不可验证片（如空回执 A/3）也要显式列为不得跳过的阻断项。
            for seq in sorted(int_seqs):
                if seq == cursor and blockers and blockers[0]["seq"] == seq:
                    continue
                if not by_seq[seq].get("verifiable") and (frontier is None or seq > frontier):
                    if not any(x["seq"] == seq for x in blockers):
                        blockers.append({"seq": seq, "reasons": by_seq[seq].get("missing_bases", [])})
            max_seq = max(int_seqs) if int_seqs else 0
            batches.append({
                "batch": b,
                "轮次": b,
                "total_count": len(items),
                "片数": len(items),
                "verifiable_count": len(verifiable),
                "可验证片数": len(verifiable),
                "verified_bytes": verified_bytes,
                "可验证字节": verified_bytes,
                "frontier_seq": frontier,
                "可验证位置": frontier,
                "max_seq": max_seq,
                "总分片数": max_seq,
                "next_blocking_seq": blockers[0]["seq"] if blockers else None,
                "blockers": blockers,
                "阻断项": blockers,
                "items": items,
            })

        total_verified_bytes = sum(b["verified_bytes"] for b in batches)
        return {
            "ok": True,
            "batch": norm_batch(batch) if batch is not None else None,
            "batches": batches,
            "verified_bytes": total_verified_bytes,
            "可验证字节": total_verified_bytes,
            # 单批次查询时给出便捷字段。
            **(batches[0] if batch is not None and norm_batch(batch) and len(batches) == 1 else {}),
        }


vault = ShardVault()

"""媒体分片切分领域服务：按单段时长切分媒体源为有序分片并记录校验和，产出分片记录数据集供转码作业消费。

在元信息登记之外，本服务接入 ShardVault：负责实际片段字节、校验依据与落盘回执的
提交、恢复、对账、领取与下载。状态流转规则仍只在 services 层维护。
"""
from __future__ import annotations

from typing import Any
import hashlib

from app.services.base import BaseModuleService
from app.services.shard_vault import vault
from app.store import store


class MediaShardService(BaseModuleService):
    MODULE = "media_shard"
    ENTITY = "分片记录"
    OPERATION_TERM = "切分"
    LIST_FIELDS = ["分片编号", "关联通道", "起始秒", "结束秒", "分片字节", "校验和", "分片序号", "落盘时间"]
    REQUIRED_FIELDS = ["分片编号", "关联通道", "起始秒"]
    STATUS_ORDER = ["已落盘", "校验中", "校验通过", "校验不符"]
    ACTION_RULES = {"发起校验": "校验中", "确认通过": "校验通过", "登记不符": "校验不符"}
    NEGATIVE_ACTIONS = []
    # 不落通用状态机的实物/回执操作，由 run_action 分派到分片仓库。
    FRAGMENT_ACTIONS = {"提交实际片段", "查看落盘回执", "下载片段"}

    def _identity_from_row(self, row: dict[str, Any]) -> tuple[str, Any]:
        batch = str(row.get("批次") or row.get("轮次") or "").strip()
        seq: Any = row.get("片号")
        if seq in (None, ""):
            seq = row.get("分片序号")
        return batch, seq

    def run_action(
        self,
        entry_id: int,
        action: str,
        payload: Any | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        if action not in self.FRAGMENT_ACTIONS:
            return super().run_action(entry_id, action)

        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        extra: dict[str, Any] = {}
        if payload is not None:
            for name in ("batch", "seq", "checksum", "content", "content_base64", "empty"):
                if hasattr(payload, name):
                    value = getattr(payload, name)
                    if value is not None:
                        extra[name] = value
            model_extra = getattr(payload, "model_extra", None)
            if isinstance(model_extra, dict):
                extra.update({k: v for k, v in model_extra.items() if v is not None})
            if getattr(payload, "remark", None):
                extra.setdefault("content", payload.remark)

        batch = extra.get("batch") or entry.get("批次") or entry.get("轮次") or ""
        seq = extra.get("seq") or entry.get("片号") or entry.get("分片序号")
        checksum = extra.get("checksum") or entry.get("校验和") or ""

        if action == "查看落盘回执":
            status = vault.get_status(
                batch=batch or None, seq=seq,
                shard_id=entry.get("id"), shard_code=str(entry.get("分片编号") or ""),
            )
            entry["落盘回执"] = status.get("receipt") or {}
            if status.get("has_receipt"):
                receipt = status["receipt"]
                return entry, (
                    f"落盘回执 {receipt.get('receipt_id')}："
                    f"{status.get('size')} 字节，校验 {status.get('checksum_actual')}，"
                    f"可取回={'是' if status.get('retrievable') else '否'}，"
                    f"校验匹配={'是' if status.get('checksum_match') else '否'}"
                )
            if status.get("empty_receipt"):
                return entry, "该片只有空回执：无实际字节与校验依据，进度不得跳过"
            return entry, "尚未查询到落盘回执（可能登记中断）；磁盘实物状态：" + (
                "已恢复待对账" if status.get("retrievable") else "无实物")

        if action == "下载片段":
            # 真正的字节下载走 GET 下载端点；动作接口只负责给出定位结论。
            asset = vault.download(
                batch=batch or None, seq=seq,
                shard_id=entry.get("id"), shard_code=str(entry.get("分片编号") or ""),
            )
            if asset is None:
                return entry, "实际片段不可取回：缺少非空实物或为空回执"
            _, filename, status = asset
            entry["下载文件名"] = filename
            entry["下载地址"] = (
                f"/api/media_shard/fragments/download?batch={batch}&seq={seq}"
                if batch else f"/api/media_shard/{entry.get('id')}/download"
            )
            return entry, f"片段可取回且校验匹配，可下载为 {filename}"

        # 提交实际片段：兼容 JSON 扩展字段；remark 可直接作为文本内容。
        import base64
        raw: bytes | None = None
        if extra.get("content_base64"):
            try:
                raw = base64.b64decode(str(extra["content_base64"]))
            except Exception:
                return entry, "content_base64 不是合法 Base64，片段未提交"
        elif extra.get("content") is not None:
            raw = str(extra["content"]).encode("utf-8")

        result = vault.submit(
            batch=batch or entry.get("分片编号"),
            seq=seq if seq not in (None, "") else entry.get("id"),
            content=raw if raw is not None else b"",
            checksum_expected=checksum,
            shard_id=int(entry["id"]),
            shard_code=str(entry.get("分片编号") or ""),
            source="action",
            empty=bool(extra.get("empty")) if extra.get("empty") is not None else raw is None or len(raw or b"") == 0,
        )
        if result.get("ok"):
            entry["校验和"] = result.get("checksum_actual") or entry.get("校验和")
            entry["实际字节"] = result.get("size")
            entry["落盘回执号"] = result.get("receipt_id")
            if result.get("verifiable"):
                entry["status"] = "校验通过"
                entry["pending"] = False
        return entry, str(result.get("message") or "实际片段已处理")

    def compute_checksum(self, shard_id: str, content: str) -> tuple[str, bool]:
        """计算分片校验和并与记录比对。"""
        rows = store.rows(self.MODULE)
        checksum = hashlib.md5(content.encode()).hexdigest()[:8]
        for r in rows:
            if r.get("分片编号") == shard_id:
                r["校验和"] = checksum
                if r.get("校验和") == checksum:
                    r["status"] = "校验通过"
                    r["pending"] = False
                    return checksum, True
        return checksum, False

    def get_shards_by_channel(self, channel: str) -> list[dict[str, Any]]:
        """获取指定通道的全部已落盘分片，按分片序号排序。"""
        rows = store.rows(self.MODULE)
        shards = [
            r for r in rows
            if r.get("关联通道") == channel and r.get("status") == "已落盘"
        ]
        shards.sort(key=lambda r: int(r.get("分片序号", "0")))
        return shards

    def check_shard_continuity(self, channel: str) -> tuple[bool, list[int]]:
        """检查指定通道的分片序号连续性。"""
        shards = self.get_shards_by_channel(channel)
        seqs = [int(s.get("分片序号", "0")) for s in shards]
        if not seqs:
            return False, []
        min_seq, max_seq = min(seqs), max(seqs)
        missing = [s for s in range(min_seq, max_seq + 1) if s not in seqs]
        return len(missing) == 0, missing

    def get_validated_count(self, channel: str) -> int:
        """统计指定通道校验通过的分片数。"""
        rows = store.rows(self.MODULE)
        return sum(
            1 for r in rows
            if r.get("关联通道") == channel and r.get("status") == "校验通过"
        )

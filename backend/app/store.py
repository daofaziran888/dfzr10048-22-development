"""内存数据仓库：给每个业务模块准备一份可筛选、可流转的示例数据。

真实项目里这里会换成数据库访问层；当前实现只依赖标准库，保证克隆下来就能起。

除内存表外，仓库会把登记/动作产生的表状态原子快照到磁盘
（路径可用 DFZR_STORE_FILE 覆盖，默认 backend/data/runtime/store_snapshot.json），
服务重启时优先读回快照，使元信息登记与实际片段回执一样具备恢复能力。
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from pathlib import Path
from typing import Any

from app.seed import SEED_ROWS

_BACKEND_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_SNAPSHOT = Path(
    os.environ.get("DFZR_STORE_FILE", str(_BACKEND_ROOT / "data" / "runtime" / "store_snapshot.json"))
)


class Store:
    def __init__(self, snapshot_file: Path | str | None = None) -> None:
        self.snapshot_file = Path(snapshot_file) if snapshot_file else _DEFAULT_SNAPSHOT
        self._save_lock = threading.Lock()
        self._tables: dict[str, list[dict[str, Any]]] = {
            name: [dict(row) for row in rows] for name, rows in SEED_ROWS.items()
        }
        self.load_snapshot()

    def module_names(self) -> list[str]:
        return sorted(self._tables)

    def rows(self, module: str) -> list[dict[str, Any]]:
        return self._tables.setdefault(module, [])

    def find(self, module: str, entry_id: int) -> dict[str, Any] | None:
        for row in self.rows(module):
            if int(row.get("id", 0)) == entry_id:
                return row
        return None

    # ---------- 快照持久化 / 恢复 ----------

    def load_snapshot(self) -> bool:
        if not self.snapshot_file.exists():
            return False
        try:
            payload = json.loads(self.snapshot_file.read_text(encoding="utf-8"))
            tables = payload.get("tables", payload) if isinstance(payload, dict) else {}
            if not isinstance(tables, dict):
                return False
            for name, rows in tables.items():
                if isinstance(rows, list) and all(isinstance(r, dict) for r in rows):
                    self._tables[str(name)] = rows
            return True
        except (json.JSONDecodeError, OSError):
            # 快照损坏不阻断启动：保留种子数据，现场可由分片仓库重新对账。
            return False

    def save_snapshot(self) -> bool:
        try:
            with self._save_lock:
                self.snapshot_file.parent.mkdir(parents=True, exist_ok=True)
                payload = {"version": 1, "tables": self._tables}
                tmp = self.snapshot_file.with_name(
                    f".{self.snapshot_file.name}.{uuid.uuid4().hex}.tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, self.snapshot_file)
            return True
        except OSError:
            return False

    def reset_to_seed(self) -> None:
        """测试/运维支撑：清空运行期快照并恢复种子数据。"""
        with self._save_lock:
            self._tables = {name: [dict(row) for row in rows] for name, rows in SEED_ROWS.items()}
            try:
                if self.snapshot_file.exists():
                    self.snapshot_file.unlink()
            except OSError:
                pass

    def overview(self) -> dict[str, object]:
        modules: list[dict[str, object]] = []
        for name in self.module_names():
            rows = self.rows(name)
            modules.append({
                "name": name,
                "created": len(rows),
                "pending": sum(1 for row in rows if row.get("pending")),
                "abnormal": sum(1 for row in rows if row.get("abnormal")),
            })
        cards = [
            {"label": "业务模块", "value": len(modules)},
            {"label": "今日新增", "value": sum(int(item["created"]) for item in modules)},
            {"label": "待处理", "value": sum(int(item["pending"]) for item in modules)},
            {"label": "异常量", "value": sum(int(item["abnormal"]) for item in modules)},
        ]
        return {"cards": cards, "modules": modules}


store = Store()

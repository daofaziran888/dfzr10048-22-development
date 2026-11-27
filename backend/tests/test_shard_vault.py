"""实际片段仓库的持久化、恢复、幂等、隔离与进度对账测试（完全隔离到临时目录）。"""
from __future__ import annotations

import hashlib

from app.services.shard_vault import ShardVault


def md5_8(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()[:8]


def test_submit_persists_and_restores_across_restart(tmp_path):
    root = tmp_path / "vault"
    v1 = ShardVault(root)
    payload = b"A/2 real bytes \x00\x01"
    result = v1.submit(batch="A", seq=2, content=payload, checksum_expected=md5_8(payload))
    assert result["ok"]
    assert result["verifiable"]
    assert result["has_receipt"]

    # 模拟服务重启：新实例从同一磁盘目录恢复。
    v2 = ShardVault(root)
    status = v2.get_status(batch="A", seq=2)
    assert status["retrievable"]
    assert status["checksum_match"]
    assert status["verifiable"]
    data, filename, _ = v2.download(batch="A", seq=2)
    assert data == payload
    assert filename == "A-2.bin"


def test_same_round_same_seq_resend_counts_once(tmp_path):
    vault = ShardVault(tmp_path / "v")
    payload = b"same-bytes"
    first = vault.submit(batch="A", seq=2, content=payload, checksum_expected=md5_8(payload))
    second = vault.submit(batch="A", seq=2, content=payload, checksum_expected=md5_8(payload))
    assert not first.get("duplicate")
    assert second["duplicate"]
    assert second["counted_once"]
    statuses = vault.list_statuses("A")
    assert len([s for s in statuses if s["seq"] == 2]) == 1
    assert statuses[0]["resend_count"] >= 1


def test_different_round_same_seq_isolated(tmp_path):
    vault = ShardVault(tmp_path / "v")
    a = b"AAAA"
    b = b"BBBB-different"
    vault.submit(batch="A", seq=2, content=a, checksum_expected=md5_8(a))
    vault.submit(batch="B", seq=2, content=b, checksum_expected=md5_8(b))
    da, _, _ = vault.download(batch="A", seq=2)
    db, _, _ = vault.download(batch="B", seq=2)
    assert da == a and db == b and da != db
    groups = {g["batch"]: g for g in vault.progress()["batches"]}
    assert set(groups) == {"A", "B"}


def test_empty_receipt_blocks_and_is_not_skipped(tmp_path):
    vault = ShardVault(tmp_path / "v")
    a2 = b"shard2"
    vault.submit(batch="A", seq=2, content=a2, checksum_expected=md5_8(a2))
    vault.submit(batch="A", seq=3, content=b"", empty=True)

    a3 = vault.get_status(batch="A", seq=3)
    assert a3["empty_receipt"]
    assert not a3["verifiable"]

    prog = vault.progress("A")["batches"][0]
    assert prog["frontier_seq"] == 2
    assert prog["next_blocking_seq"] == 3
    assert prog["verified_bytes"] == len(a2)
    assert prog["verifiable_count"] == 1


def test_progress_only_counts_retrievable_and_matching_bytes(tmp_path):
    vault = ShardVault(tmp_path / "v")
    good = b"good"
    bad = b"actual-bytes"
    vault.submit(batch="K", seq=1, content=good, checksum_expected=md5_8(good))
    # 填报错误校验值：实物存在但不匹配，不得计入字节。
    vault.submit(batch="K", seq=2, content=bad, checksum_expected="00000000")
    prog = vault.progress("K")["batches"][0]
    assert prog["verified_bytes"] == len(good)
    assert prog["frontier_seq"] == 1
    assert prog["next_blocking_seq"] == 2


def test_orphan_bytes_recovered_after_index_loss(tmp_path):
    root = tmp_path / "vault"
    v1 = ShardVault(root)
    payload = b"orphan payload"
    v1.simulate_interrupted_write(batch="A", seq=2, content=payload,
                                  checksum_sidecar=md5_8(payload))
    # 删除索引，仅留对象文件，新实例仍能扫描恢复并凭 sidecar 校验。
    (root / "index.json").unlink()
    v2 = ShardVault(root)
    claim = v2.claim(batch="A", seq=2, checksum="")
    assert claim["recovered"] or claim["retrievable"]
    assert claim["checksum_match"]
    assert not claim["has_receipt"]
    assert any("落盘回执" in item for item in claim["missing_bases"])

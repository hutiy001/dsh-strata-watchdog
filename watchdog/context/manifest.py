# -*- coding: utf-8 -*-
"""watchdog.context.manifest — 不可变 Manifest + 原子 current 指针（规范 §10.1/§10.2，ADR-008）。

设计要点（与 ADR-008 一一对应）：

1. **Manifest 不可变**：每次事务写出一个**新对象** `manifests/{session_id}/{revision:06d}-{txid}.json`，
   绝不原地覆盖唯一原件（§10.2 第 2 条）。
2. **原子切换指针**：`manifests/{session_id}/current.json` 是唯一可变的东西，
   用「同目录临时文件 → flush → fsync → os.replace」切换（§10.2 第 3 条）。
   `os.replace` 在 Windows 与 POSIX 上都是同卷原子替换。
3. **revision CAS**：`commit()` 前复核 current 指针对应的 revision 与事务的
   `source_revision` 一致，否则抛 `RevisionConflict`（§10.2 第 7 条）。
4. **摘要与版本以新对象创建**：Manifest 只引用归档对象（archive_ref）与摘要正文，
   不内嵌唯一原件。
5. **指针不可读时不得静默回退到损坏内容**：指针损坏 ⇒ 抛 `ManifestError`，
   由调用方（engine）走 WAL 判定，而不是猜。

目录（§15 目标结构）：
    runtime/context/manifests/{session_id}/{revision}-{txid}.json   不可变 Manifest
    runtime/context/manifests/{session_id}/current.json             当前指针（原子切换）
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from ..infrastructure.persistence import replace_with_retry

SCHEMA_VERSION = 1

CURRENT_NAME = "current.json"

__all__ = [
    "SCHEMA_VERSION",
    "CURRENT_NAME",
    "ManifestError",
    "RevisionConflict",
    "Manifest",
    "ManifestStore",
]


class ManifestError(Exception):
    """Manifest 读取/写入失败（指针损坏、内容不合法等）。"""


class RevisionConflict(ManifestError):
    """revision CAS 失败：并发事务基于同一 source_revision。"""


def _atomic_write_json(path: str, payload: Dict[str, Any], *, fsync: bool = True) -> None:
    """同目录临时文件 → flush → fsync → os.replace（同卷原子替换）。

    原子切换走基础设施层共享原语 `replace_with_retry()`：Windows 上目标文件
    正被另一个 replace 独占时，落败方会拿到 `PermissionError: [WinError 5]`，
    由原语做有限次退避重试（重试耗尽仍原样抛出，不吞错）。
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=1)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        replace_with_retry(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if fsync:
        # 目录项落盘（POSIX 语义；Windows 上 os.replace 已保证原子可见）
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except (OSError, AttributeError):
            pass


@dataclass(frozen=True)
class Manifest:
    """一个会话版本的不可变描述。"""

    session_id: str
    revision: int
    transaction_id: str
    created_at: float
    source_revision: int = 0
    summary: str = ""
    summary_method: str = ""
    archive_refs: List[str] = field(default_factory=list)
    block_count: int = 0
    dropped_messages: int = 0
    tokens_before: int = 0
    tokens_after: int = 0
    parent_manifest: str = ""
    schema_version: int = SCHEMA_VERSION
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "session_id": self.session_id,
            "revision": self.revision,
            "transaction_id": self.transaction_id,
            "created_at": self.created_at,
            "source_revision": self.source_revision,
            "summary": self.summary,
            "summary_method": self.summary_method,
            "archive_refs": list(self.archive_refs),
            "block_count": self.block_count,
            "dropped_messages": self.dropped_messages,
            "tokens_before": self.tokens_before,
            "tokens_after": self.tokens_after,
            "parent_manifest": self.parent_manifest,
            "extra": dict(self.extra),
        }

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Manifest":
        if not isinstance(raw, dict):
            raise ManifestError("Manifest 不是对象")
        try:
            return cls(
                session_id=str(raw["session_id"]),
                revision=int(raw["revision"]),
                transaction_id=str(raw.get("transaction_id") or ""),
                created_at=float(raw.get("created_at") or 0.0),
                source_revision=int(raw.get("source_revision") or 0),
                summary=str(raw.get("summary") or ""),
                summary_method=str(raw.get("summary_method") or ""),
                archive_refs=[str(x) for x in (raw.get("archive_refs") or [])],
                block_count=int(raw.get("block_count") or 0),
                dropped_messages=int(raw.get("dropped_messages") or 0),
                tokens_before=int(raw.get("tokens_before") or 0),
                tokens_after=int(raw.get("tokens_after") or 0),
                parent_manifest=str(raw.get("parent_manifest") or ""),
                schema_version=int(raw.get("schema_version") or SCHEMA_VERSION),
                extra=raw.get("extra") if isinstance(raw.get("extra"), dict) else {},
            )
        except KeyError as exc:
            raise ManifestError("Manifest 缺字段：%s" % exc) from exc


class ManifestStore:
    """Manifest 存储 + 原子指针切换 + revision CAS。线程安全（进程内）。"""

    def __init__(self, root: str,
                 *,
                 fsync: bool = True,
                 clock: Callable[[], float] = time.time,
                 instance_id: str = ""):
        self.root = root
        self.fsync = fsync
        self._clock = clock
        self.instance_id = instance_id or f"ctx-{uuid.uuid4().hex[:8]}"
        self._lock = threading.RLock()
        os.makedirs(self.root, exist_ok=True)

    # ------------------------------------------------------------ 路径

    def session_dir(self, session_id: str) -> str:
        safe = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(session_id or "default"))
        return os.path.join(self.root, safe or "default")

    def manifest_path(self, session_id: str, revision: int, transaction_id: str) -> str:
        return os.path.join(self.session_dir(session_id), "%06d-%s.json" % (int(revision), transaction_id))

    def current_path(self, session_id: str) -> str:
        return os.path.join(self.session_dir(session_id), CURRENT_NAME)

    # ------------------------------------------------------------ 读

    def read_manifest(self, path: str) -> Manifest:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except FileNotFoundError as exc:
            raise ManifestError("Manifest 不存在：%s" % path) from exc
        except (OSError, ValueError) as exc:
            raise ManifestError("Manifest 读取失败：%s" % path) from exc
        return Manifest.from_dict(raw)

    def current(self, session_id: str) -> Optional[Manifest]:
        """读当前指针指向的 Manifest。无指针返回 None；指针损坏抛 ManifestError。"""
        path = self.current_path(session_id)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                pointer = json.load(handle)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise ManifestError("current 指针损坏：%s" % path) from exc
        if not isinstance(pointer, dict):
            raise ManifestError("current 指针不是对象：%s" % path)
        rel = str(pointer.get("manifest") or "")
        if not rel:
            raise ManifestError("current 指针缺 manifest 字段：%s" % path)
        manifest_path = rel if os.path.isabs(rel) else os.path.join(self.session_dir(session_id), rel)
        return self.read_manifest(manifest_path)

    def current_revision(self, session_id: str) -> int:
        """当前 revision；无指针视为 0。指针损坏抛错（不猜）。"""
        manifest = self.current(session_id)
        return manifest.revision if manifest else 0

    def list_manifests(self, session_id: str) -> List[str]:
        """会话下全部不可变 Manifest 文件路径（按 revision 排序）。"""
        directory = self.session_dir(session_id)
        out: List[str] = []
        try:
            names = os.listdir(directory)
        except OSError:
            return out
        for name in names:
            if not name.endswith(".json") or name == CURRENT_NAME or name.startswith(".tmp-"):
                continue
            out.append(os.path.join(directory, name))
        out.sort()
        return out

    # ------------------------------------------------------------ 写

    def write_manifest(self, manifest: Manifest) -> str:
        """写出一个**新**不可变 Manifest 对象，返回其路径。已存在同名 ⇒ 报错（不可覆盖）。"""
        path = self.manifest_path(manifest.session_id, manifest.revision, manifest.transaction_id)
        if os.path.exists(path):
            raise ManifestError("Manifest 已存在，拒绝覆盖：%s" % path)
        _atomic_write_json(path, manifest.to_dict(), fsync=self.fsync)
        return path

    def commit(self, manifest: Manifest, *, expected_source_revision: Optional[int] = None) -> str:
        """原子切换 current 指针到新 Manifest（写 Manifest → 换指针 → fsync）。

        `expected_source_revision` 为事务的 source_revision；与当前指针 revision 不一致时
        抛 `RevisionConflict`（两个并发事务基于同一 source_revision 时后者失败）。
        """
        with self._lock:
            current = self.current(manifest.session_id)
            current_revision = current.revision if current else 0
            if expected_source_revision is not None:
                if current_revision != int(expected_source_revision):
                    raise RevisionConflict(
                        "revision CAS 失败：当前 %d != 事务 source %d"
                        % (current_revision, int(expected_source_revision)))
            if manifest.revision <= current_revision:
                raise RevisionConflict(
                    "新 revision %d 必须大于当前 %d" % (manifest.revision, current_revision))
            path = self.write_manifest(manifest)
            pointer = {
                "schema_version": SCHEMA_VERSION,
                "session_id": manifest.session_id,
                "revision": manifest.revision,
                "transaction_id": manifest.transaction_id,
                "manifest": os.path.basename(path),
                "updated_at": self._clock(),
                "writer_instance_id": self.instance_id,
            }
            _atomic_write_json(self.current_path(manifest.session_id), pointer, fsync=self.fsync)
            return path

    def rollback_to(self, session_id: str, revision: int) -> Optional[str]:
        """回滚 current 指针到指定 revision（启动恢复用）。找不到对应 Manifest 返回 None。"""
        with self._lock:
            target: Optional[Manifest] = None
            for path in self.list_manifests(session_id):
                try:
                    manifest = self.read_manifest(path)
                except ManifestError:
                    continue
                if manifest.revision == int(revision):
                    target = manifest
                    break
            if target is None:
                return None
            pointer = {
                "schema_version": SCHEMA_VERSION,
                "session_id": session_id,
                "revision": target.revision,
                "transaction_id": target.transaction_id,
                "manifest": os.path.basename(self.manifest_path(
                    target.session_id, target.revision, target.transaction_id)),
                "updated_at": self._clock(),
                "writer_instance_id": self.instance_id,
                "rolled_back": True,
            }
            _atomic_write_json(self.current_path(session_id), pointer, fsync=self.fsync)
            return target.transaction_id

    def referenced_archive_refs(self, session_id: str) -> List[str]:
        """当前 + 历史 Manifest 引用的归档对象（清理器据此判断能否回收）。"""
        refs: List[str] = []
        for path in self.list_manifests(session_id):
            try:
                manifest = self.read_manifest(path)
            except ManifestError:
                continue
            for ref in manifest.archive_refs:
                if ref not in refs:
                    refs.append(ref)
        try:
            current = self.current(session_id)
        except ManifestError:
            current = None
        if current is not None:
            for ref in current.archive_refs:
                if ref not in refs:
                    refs.append(ref)
        return refs

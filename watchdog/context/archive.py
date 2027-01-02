# -*- coding: utf-8 -*-
"""watchdog.context.archive — 不可变归档对象 + SHA256 校验（规范 §10.1，ADR-008）。

与 V1 `compact_archive.jsonl` 的关系（ADR-008 第 8 条）：V1 是 **append-only JSONL 账本**，
V2 把「一次折叠段的原文」写成一个**不可变对象**（单个文件 + `.sha256` 校验文件），
内容不可变、可单独校验、可被 Manifest 引用。V1 JSONL 由阶段 F 迁移脚本**只读导入**
成 V2 对象，不原地改造。

对象布局：
    runtime/context/archive/{session_id}/{archive_id}.json      归档对象（不可变）
    runtime/context/archive/{session_id}/{archive_id}.json.sha256  校验文件
    runtime/context/archive/{session_id}/images/…               图片落盘（data URI → 文件）

写入流程（§10.1 第 3/4 步）：
    1. 序列化 → 计算 SHA256 → 写临时文件 → fsync → os.replace（对象不可变）
    2. 写 `.sha256` 校验文件（边车口径：`<sha256>  <archive_id>.json <byte_size>`）
    3. `verify()` 复读对象并重算 SHA256 → 返回校验结果
    4. durability 复核：文件存在 + 大小一致 + checksum 一致 才算 ARCHIVED

**校验口径（重要）**：对象文件里**不存** `checksum`/`byte_size` —— 把文件自身的哈希写回
文件里是循环定义（改一个字节哈希就变）。因此校验以 **`.sha256` 边车**为准：
边车登记的 SHA256 必须等于对象文件的字节 SHA256。`verify()` 在边车缺失时回退到
对象内嵌字段（兼容外部工具写入的对象），但**内嵌字段不是本实现的写出口径**。
（早期实现把 `verify()` 挂在对象内嵌字段上，导致 `verify()` 对任何对象恒返回
`checksum_mismatch`，进而让 §10.1 的压缩事务永远 ABORTED —— 已在阶段 F 修正。）

图片处理沿用 V1 语义：data URI 落盘成 `images/<sha12>.<ext>`，正文换成占位引用
（base64 绝不入 JSON，否则归档对象会被撑爆）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..infrastructure.persistence import replace_with_retry

SCHEMA_VERSION = 1

IMG_EXT = {"png": "png", "jpeg": "jpg", "jpg": "jpg", "gif": "gif",
           "webp": "webp", "bmp": "bmp"}

__all__ = [
    "SCHEMA_VERSION",
    "ArchiveObject",
    "ArchiveStore",
    "ArchiveError",
]


class ArchiveError(Exception):
    """归档写入/校验失败。"""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(path: str, data: bytes, *, fsync: bool = True) -> None:
    """临时文件 → fsync → 原子替换。

    原子切换走基础设施层共享原语 `replace_with_retry()`：Windows 上目标文件
    正被另一个 replace 独占时，落败方会拿到 `PermissionError: [WinError 5]`，
    由原语做有限次退避重试（重试耗尽仍原样抛出，不吞错）。
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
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


def _atomic_write_text(path: str, text: str, *, fsync: bool = True) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"), fsync=fsync)


def _uri_meta(url: str) -> Tuple[str, int, Optional[str]]:
    """(sha12, 字节数, mime 子类型)。非 data URI 也给稳定 sha12。"""
    if not isinstance(url, str):
        url = str(url or "")
    if url.lower().startswith("data:") and "," in url:
        head, payload = url[5:].split(",", 1)
        mime = head.split(";", 1)[0].lower()
        sub = mime.split("/", 1)[-1] if "/" in mime else "png"
        try:
            raw = base64.b64decode(payload, validate=False)
        except Exception:  # noqa: BLE001
            raw = payload.encode("utf-8", "replace")
        return hashlib.sha1(raw).hexdigest()[:12], len(raw), sub
    raw = url.encode("utf-8", "replace")
    return hashlib.sha1(raw).hexdigest()[:12], len(raw), None


def image_placeholder(part: Any) -> str:
    """图片 part 的统一占位文本（与 V1 `compact_archive.image_placeholder` 同形）。"""
    iu = part.get("image_url") if isinstance(part, dict) else None
    url = iu.get("url") if isinstance(iu, dict) else (iu if isinstance(iu, str) else part)
    sha, size, _sub = _uri_meta(url)
    return "[图片已归档 img=%s bytes=%d，可用 recall 找回]" % (sha, size)


def is_image_part(part: Any) -> bool:
    return isinstance(part, dict) and (part.get("type") == "image_url" or "image_url" in part)


@dataclass
class ArchiveObject:
    """一次折叠段的原文归档对象（不可变）。"""

    archive_id: str
    session_id: str
    transaction_id: str
    created_at: float
    model: str = ""
    block: str = ""
    chain_key: str = ""
    messages: List[Dict[str, Any]] = field(default_factory=list)
    images: List[str] = field(default_factory=list)
    checksum: str = ""
    byte_size: int = 0
    schema_version: int = SCHEMA_VERSION
    meta: Dict[str, Any] = field(default_factory=dict)

    def payload(self) -> Dict[str, Any]:
        """对象内容（不含 checksum/byte_size —— 那两个是校验产物）。"""
        return {
            "schema_version": self.schema_version,
            "archive_id": self.archive_id,
            "session_id": self.session_id,
            "transaction_id": self.transaction_id,
            "created_at": self.created_at,
            "model": self.model,
            "block": self.block,
            "chain_key": self.chain_key,
            "images": list(self.images),
            "meta": dict(self.meta),
            "messages": list(self.messages),
        }

    def to_dict(self) -> Dict[str, Any]:
        data = self.payload()
        data["checksum"] = self.checksum
        data["byte_size"] = self.byte_size
        return data

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "ArchiveObject":
        if not isinstance(raw, dict):
            raise ArchiveError("归档对象不是 JSON 对象")
        try:
            return cls(
                archive_id=str(raw["archive_id"]),
                session_id=str(raw.get("session_id") or ""),
                transaction_id=str(raw.get("transaction_id") or ""),
                created_at=float(raw.get("created_at") or 0.0),
                model=str(raw.get("model") or ""),
                block=str(raw.get("block") or ""),
                chain_key=str(raw.get("chain_key") or ""),
                messages=list(raw.get("messages") or []),
                images=[str(x) for x in (raw.get("images") or [])],
                checksum=str(raw.get("checksum") or ""),
                byte_size=int(raw.get("byte_size") or 0),
                schema_version=int(raw.get("schema_version") or SCHEMA_VERSION),
                meta=raw.get("meta") if isinstance(raw.get("meta"), dict) else {},
            )
        except KeyError as exc:
            raise ArchiveError("归档对象缺字段：%s" % exc) from exc


class ArchiveStore:
    """不可变归档对象存储（文件态）。"""

    def __init__(self, root: str,
                 *,
                 fsync: bool = True,
                 clock: Callable[[], float] = time.time,
                 instance_id: str = ""):
        self.root = root
        self.fsync = fsync
        self._clock = clock
        self.instance_id = instance_id
        self._lock = threading.Lock()
        os.makedirs(self.root, exist_ok=True)

    # ------------------------------------------------------------ 路径

    def session_dir(self, session_id: str) -> str:
        safe = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(session_id or "default"))
        return os.path.join(self.root, safe or "default")

    def object_path(self, session_id: str, archive_id: str) -> str:
        return os.path.join(self.session_dir(session_id), "%s.json" % archive_id)

    def checksum_path(self, session_id: str, archive_id: str) -> str:
        return self.object_path(session_id, archive_id) + ".sha256"

    def images_dir(self, session_id: str) -> str:
        return os.path.join(self.session_dir(session_id), "images")

    # ------------------------------------------------------------ 图片

    def _write_image(self, part: Any, images_dir: str) -> str:
        iu = part.get("image_url") if isinstance(part, dict) else None
        url = iu.get("url") if isinstance(iu, dict) else (iu if isinstance(iu, str) else part)
        if not isinstance(url, str) or not url.lower().startswith("data:"):
            return ""                       # http(s) 外链：保留引用，不下载
        sha, _size, sub = _uri_meta(url)
        ext = IMG_EXT.get(sub or "png", "png")
        try:
            payload = url.split(",", 1)[1]
            raw = base64.b64decode(payload, validate=False)
        except Exception:  # noqa: BLE001
            return ""
        try:
            os.makedirs(images_dir, exist_ok=True)
            rel = "%s.%s" % (sha, ext)
            path = os.path.join(images_dir, rel)
            if not os.path.exists(path):      # sha 命名天然幂等
                _atomic_write_bytes(path, raw, fsync=self.fsync)
            return "images/%s" % rel
        except OSError:
            return ""

    def scrub_message(self, message: Dict[str, Any], images_dir: str) -> Tuple[Dict[str, Any], List[str]]:
        """归档用副本：data URI 落盘并换成占位引用。返回 (副本, 图片相对路径)。"""
        out = dict(message)
        content = message.get("content")
        if isinstance(content, list):
            parts: List[Any] = []
            paths: List[str] = []
            for part in content:
                if is_image_part(part):
                    rel = self._write_image(part, images_dir)
                    if rel:
                        paths.append(rel)
                    parts.append({"type": "text",
                                  "text": image_placeholder(part) + ((" (file=%s)" % rel) if rel else "")})
                else:
                    parts.append(part)
            out["content"] = parts
            return out, paths
        return out, []

    # ------------------------------------------------------------ 写

    def write(self, archive: ArchiveObject, *, overwrite: bool = False) -> ArchiveObject:
        """写归档对象（不可变）。返回带 checksum/byte_size 的对象。

        已有同名对象且内容不同 ⇒ 抛 ArchiveError（不覆盖唯一原件）。
        """
        session_dir = self.session_dir(archive.session_id)
        os.makedirs(session_dir, exist_ok=True)
        images_dir = self.images_dir(archive.session_id)

        with self._lock:
            messages: List[Dict[str, Any]] = []
            images: List[str] = []
            for message in archive.messages or []:
                view, paths = self.scrub_message(message, images_dir)
                messages.append(view)
                for rel in paths:
                    if rel not in images:
                        images.append(rel)

            candidate = ArchiveObject(
                archive_id=archive.archive_id,
                session_id=archive.session_id,
                transaction_id=archive.transaction_id,
                created_at=archive.created_at or self._clock(),
                model=archive.model,
                block=archive.block,
                chain_key=archive.chain_key,
                messages=messages,
                images=images,
                schema_version=archive.schema_version,
                meta=archive.meta,
            )
            body = json.dumps(candidate.payload(), ensure_ascii=False, sort_keys=True).encode("utf-8")
            checksum = _sha256_bytes(body)
            candidate.checksum = checksum
            candidate.byte_size = len(body)

            path = self.object_path(archive.session_id, archive.archive_id)
            if os.path.exists(path):
                if not overwrite:
                    try:
                        with open(path, "rb") as handle:
                            existing = handle.read()
                    except OSError as exc:
                        raise ArchiveError("归档对象读取失败：%s" % path) from exc
                    if existing != body:
                        raise ArchiveError("归档对象已存在且内容不同，拒绝覆盖：%s" % path)
                    # 幂等：同内容重放。补写缺失的边车（上次崩溃可能落在对象写完、
                    # 边车未写之间），否则 verify() 会因缺边车而失败。
                    sidecar = self.checksum_path(archive.session_id, archive.archive_id)
                    if not os.path.exists(sidecar):
                        _atomic_write_text(sidecar,
                                           "%s  %s.json %d\n" % (checksum, archive.archive_id,
                                                                  len(body)),
                                           fsync=self.fsync)
                    return candidate
            _atomic_write_bytes(path, body, fsync=self.fsync)
            _atomic_write_text(self.checksum_path(archive.session_id, archive.archive_id),
                               "%s  %s.json %d\n" % (checksum, archive.archive_id, len(body)),
                               fsync=self.fsync)
            return candidate

    # ------------------------------------------------------------ 读 / 校验

    def read(self, session_id: str, archive_id: str) -> ArchiveObject:
        path = self.object_path(session_id, archive_id)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except FileNotFoundError as exc:
            raise ArchiveError("归档对象不存在：%s" % path) from exc
        except (OSError, ValueError) as exc:
            raise ArchiveError("归档对象损坏：%s" % path) from exc
        return ArchiveObject.from_dict(raw)

    def verify(self, session_id: str, archive_id: str) -> Dict[str, Any]:
        """复核归档 durability + checksum（§10.1 第 4 步）。

        口径：**`.sha256` 边车为准**（对象文件只存内容，不自含校验字段）。边车缺失时
        回退到对象内嵌 `checksum`/`byte_size` 字段（外部工具写入的对象）。

        返回 {"ok": bool, "checksum_ok": bool, "size_ok": bool, "checksum": str, "reason": str}
        """
        path = self.object_path(session_id, archive_id)
        try:
            with open(path, "rb") as handle:
                body = handle.read()
        except OSError as exc:
            return {"ok": False, "checksum_ok": False, "size_ok": False,
                    "checksum": "", "reason": "read_failed: %s" % exc}
        computed = _sha256_bytes(body)
        recorded = ""
        recorded_size = 0
        try:
            with open(self.checksum_path(session_id, archive_id), "r", encoding="utf-8") as handle:
                fields = handle.read().split()
            if fields:
                recorded = fields[0]
            if len(fields) >= 3:
                try:
                    recorded_size = int(fields[2])
                except ValueError:
                    recorded_size = 0
        except OSError:
            recorded = ""                     # 边车缺失 → 走内嵌回退
        if not recorded:
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    raw = json.load(handle)
                recorded = str(raw.get("checksum") or "")
                if not recorded_size:
                    recorded_size = int(raw.get("byte_size") or 0)
            except (OSError, ValueError, AttributeError):
                return {"ok": False, "checksum_ok": False, "size_ok": False,
                        "checksum": computed, "reason": "object_unreadable"}
        checksum_ok = bool(recorded) and computed == recorded
        # 边车未登记大小时以 checksum 为准（SHA256 已覆盖长度）；登记了就必须一致。
        size_ok = (recorded_size == len(body)) if recorded_size > 0 else checksum_ok
        ok = checksum_ok and size_ok
        return {
            "ok": ok,
            "checksum_ok": checksum_ok,
            "size_ok": size_ok,
            "checksum": computed,
            "reason": "ok" if ok else ("checksum_mismatch" if not checksum_ok else "size_mismatch"),
        }

    def list_objects(self, session_id: str) -> List[str]:
        directory = self.session_dir(session_id)
        out: List[str] = []
        try:
            names = os.listdir(directory)
        except OSError:
            return out
        for name in names:
            if not name.endswith(".json") or name.startswith(".tmp-"):
                continue
            out.append(name[:-len(".json")])
        out.sort()
        return out

    def total_bytes(self, session_id: str) -> int:
        total = 0
        for archive_id in self.list_objects(session_id):
            try:
                total += os.path.getsize(self.object_path(session_id, archive_id))
            except OSError:
                continue
        return total

    # ------------------------------------------------------------ 清理

    def collect_garbage(self, session_id: str, referenced: Sequence[str]) -> List[str]:
        """回收**不被任何 Manifest 引用**的归档对象（§10.2 清理要求）。

        调用方必须已确认备份校验通过 —— 本函数只负责「不被引用」这一条。
        返回被回收的 archive_id 列表。
        """
        keep = set(referenced or [])
        removed: List[str] = []
        for archive_id in self.list_objects(session_id):
            if archive_id in keep:
                continue
            path = self.object_path(session_id, archive_id)
            try:
                os.remove(path)
            except OSError:
                continue
            try:
                os.remove(self.checksum_path(session_id, archive_id))
            except OSError:
                pass
            removed.append(archive_id)
        return removed

"""
NFSv3 READDIRPLUS 本地演练核心引擎（仅使用 Python 标准库）。

本模块不是真正的 NFS 线协议服务（不监听 2049 端口、不实现 RPC/XDR），
而是把 RFC 1813 中 READDIRPLUS / LOOKUP / READ / READLINK / SYMLINK 的关键
语义做成可通过 Flask HTTP API 驱动的本地演练模型，便于备份程序分批扫描
共享目录的场景复现。

语义映射
--------
1. 导出目录 export_dir 是磁盘上的真实目录；a/b/c/d 是其中的真实文件，
   符号链接也是磁盘上的真实相对符号链接（os.symlink，目标仅允许同目录
   单段文件名）。
   - NFS fileid  -> os.lstat().st_ino（inode 号；对符号链接取“链接自己”的
     inode，不跟随目标，断链也能取到）
   - NFS file handle nfs_fh3 -> 不透明字节串 ``NFS3SIM1`` + dev(8B) + ino(8B)，
     以十六进制经 JSON 传输；句柄解析时按 (st_dev, st_ino) 用 lstat 在目录中
     找回当前路径，因此 rename 不改 inode、旧句柄始终读到原文件；名字被新
     文件复用则指向新 inode；符号链接句柄解析到链接自身。
2. READDIRPLUS 的 cookie 按“文件名字典序的 1-based 位置”分配：
   排序后第 i 个条目（i 从 0 起）的 cookie = i + 1；首页请求 cookie=0，
   每页 P 条；上一页返回的 next_cookie 即最后一条条目的 cookie（等于已消费条数），
   下一页用 ``entries[cookie:]`` 续读。v2 起目录项一律用 lstat 枚举，
   **断开的符号链接也占一个位置、照常列出**，类型为 NF3LNK。
3. cookieverf 是 8 字节不透明校验值（十六进制 16 字符），用最高 2 位打标签：
   - tag=00：严格代际令牌，载荷是目录代际号 dir_version。目录项发生
     rename/create/symlink/delete/reset 时代际号 +1；续读时与当前代际不符即返回
     NFS3ERR_BAD_COOKIE(10003)，客户端必须 cookie=0 重扫。
     升级旧卷时，旧代际号可能命中“遗留代际表”，此时按配置二选一：
     用升级前冻结的 v1 目录项表示续完，或直接 BAD_COOKIE（见第 5 节）。
   - tag=10：快照令牌，载荷是快照序号。首次 cookie=0 且 policy=snapshot 时
     把整版排序目录（名字/cookie/句柄/属性）冻结进快照；同一扫描的所有分页
     都取自这一版目录，目录后续变化不影响旧游标，保证“一次成功的扫描只取自
     同一版目录”。快照仅保存在进程内存（单 worker 部署），重启即失效 -> BAD_COOKIE。
4. 符号链接（NF3LNK）专项语义：
   - LOOKUP / READDIRPLUS 对符号链接返回链接自己的句柄与 NF3LNK 属性（lstat，
     不跟随）；断链同样可被 LOOKUP 找到。
   - READLINK 凭链接句柄（或名字）返回创建时写入的原目标名字符串；目标改名
     导致断链后，READLINK 仍逐字返回原目标名（os.readlink 不依赖目标存在）。
   - 普通 READ 作用于 NF3LNK 句柄一律拒绝（NFS3ERR_INVAL=22），不做跟随读取。
5. 旧卷升级（meta schema v1 -> v2）：
   - v1 meta.json 只有 {"dir_version": N}，v1 的目录枚举用 os.stat（跟随链接），
     断链条目会被跳过；v2 meta 带 "schema": 2，枚举改用 lstat。
   - 启动时（或 /api/admin/simulate-legacy-volume 演练接口）发现 v1 meta，
     先按 v1 算法冻结一份“升级前目录项表示”记入 legacy_generations.json，
     再把代际 +1 并写入 schema=2。
   - 旧 strict verifier（载荷=升级前代际）续读时：legacy 模式（默认）从冻结的
     v1 表示分页，整次扫描所有页 representation 恒为 "v1-stat-follow"；
     bad_cookie 模式直接返回 NFS3ERR_BAD_COOKIE。普通文件旧句柄的 dev/ino
     编码未变，升级后仍可 READ。
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import struct
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# NFSv3 状态码（RFC 1813 / RFC 3010）
# ---------------------------------------------------------------------------
NFS3_OK = 0
NFS3ERR_PERM = 1
NFS3ERR_NOENT = 2
NFS3ERR_IO = 5
NFS3ERR_ACCES = 13
NFS3ERR_EXIST = 17
NFS3ERR_NOTDIR = 20
NFS3ERR_ISDIR = 21
NFS3ERR_INVAL = 22
NFS3ERR_NAMETOOLONG = 63
NFS3ERR_NOTEMPTY = 66
NFS3ERR_STALE = 70
NFS3ERR_BADHANDLE = 10001
NFS3ERR_BAD_COOKIE = 10003
NFS3ERR_NOTSUPP = 10008

NFS_STATUS_NAME: dict[int, str] = {
    NFS3_OK: "NFS3_OK",
    NFS3ERR_PERM: "NFS3ERR_PERM",
    NFS3ERR_NOENT: "NFS3ERR_NOENT",
    NFS3ERR_IO: "NFS3ERR_IO",
    NFS3ERR_ACCES: "NFS3ERR_ACCES",
    NFS3ERR_EXIST: "NFS3ERR_EXIST",
    NFS3ERR_NOTDIR: "NFS3ERR_NOTDIR",
    NFS3ERR_ISDIR: "NFS3ERR_ISDIR",
    NFS3ERR_INVAL: "NFS3ERR_INVAL",
    NFS3ERR_NAMETOOLONG: "NFS3ERR_NAMETOOLONG",
    NFS3ERR_NOTEMPTY: "NFS3ERR_NOTEMPTY",
    NFS3ERR_STALE: "NFS3ERR_STALE",
    NFS3ERR_BADHANDLE: "NFS3ERR_BADHANDLE",
    NFS3ERR_BAD_COOKIE: "NFS3ERR_BAD_COOKIE",
    NFS3ERR_NOTSUPP: "NFS3ERR_NOTSUPP",
}

# ---------------------------------------------------------------------------
# 演练场景的标准参数（网页预填与 scripts/run_scenario.py 共用同一事实来源）
# ---------------------------------------------------------------------------
SCENARIO: dict[str, Any] = {
    "files": ["a", "b", "c", "d"],
    "page_size": 2,
    "rename_src": "b",
    "rename_dst": "0-b",
    "recreate_name": "b",
    # --- 符号链接断链演练参数 ---
    # 在导出目录创建相对符号链接 l -> c（目标仅同目录单段文件名），
    # 再把目标 c 改名为 c-gone，l 即成为“断链”，但链接本身与原目标名保留。
    "link_name": "l",
    "link_target": "c",
    "link_target_renamed": "c-gone",
    "new_b_content": (
        "B-NEW-MARKER-新名复用-2c8e1d\n"
        "这是 b 被改名为 0-b 之后，在旧名字 b 上“新建”的文件正文。\n"
        "它是全新 inode、全新句柄，与首页捕获的 b 旧句柄没有关系；\n"
        "旧句柄 READ 到的仍是改名前的 B-ORIGINAL-MARKER 正文。\n"
    ),
    "old_b_marker": "B-ORIGINAL-MARKER-旧句柄-7f3a9c",
    "new_b_marker": "B-NEW-MARKER-新名复用-2c8e1d",
}

FH_MAGIC = b"NFS3SIM1"  # 8 bytes
FH_STRUCT = struct.Struct(">8sQQ")  # magic + dev + ino = 24 bytes
UINT64_MASK = (1 << 64) - 1
VERIFIER_BITS = 62
VERIFIER_PAYLOAD_MASK = (1 << VERIFIER_BITS) - 1
TAG_GENERATION = 0b00 << VERIFIER_BITS
TAG_SNAPSHOT = 0b10 << VERIFIER_BITS

POLICY_STRICT = "strict"
POLICY_SNAPSHOT = "snapshot"
VALID_POLICIES = (POLICY_STRICT, POLICY_SNAPSHOT)

# 旧卷升级后，持有升级前 strict verifier 的客户端如何被处理
LEGACY_CURSOR_LEGACY = "legacy"       # 按升级前冻结的 v1 目录项表示续完
LEGACY_CURSOR_BAD_COOKIE = "bad_cookie"  # 直接 NFS3ERR_BAD_COOKIE
VALID_LEGACY_MODES = (LEGACY_CURSOR_LEGACY, LEGACY_CURSOR_BAD_COOKIE)

# meta.json schema：v1 只有 dir_version（旧卷）；v2 增加 schema 字段并启用 lstat 枚举
META_SCHEMA_V1 = 1
META_SCHEMA = 2

# 目录项表示标识：同一成功扫描的所有页必须取同一种表示
REPR_V2_LSTAT = "v2-lstat"            # 当前算法：lstat，断链也列出，链接为 NF3LNK
REPR_V1_STAT_FOLLOW = "v1-stat-follow"  # 旧卷算法：stat 跟随，断链条目跳过
REPR_LABELS = {
    REPR_V2_LSTAT: "当前表示：lstat 不跟随，符号链接（含断链）列为 NF3LNK",
    REPR_V1_STAT_FOLLOW: "升级前表示：stat 跟随链接，断链条目跳过（v1 旧卷行为）",
}

DEFAULT_PAGE_SIZE = 2
MAX_PAGE_SIZE = 8
MAX_READ_BYTES = 4 * 1024 * 1024
MAX_NAME_BYTES = 255


class NfsError(Exception):
    """NFS 过程级错误：RPC 本身成功，NFS 回复携带非 0 status（如 BAD_COOKIE）。"""

    def __init__(self, nfs_status: int, message: str):
        super().__init__(message)
        self.nfs_status = nfs_status
        self.status_name = NFS_STATUS_NAME.get(nfs_status, f"NFS3ERR_{nfs_status}")


class SimHttpError(Exception):
    """Web/操作级错误：映射为合适的 HTTP 状态码，同时携带 NFS 状态码。"""

    def __init__(self, http_status: int, message: str, nfs_status: int = NFS3ERR_INVAL):
        super().__init__(message)
        self.http_status = http_status
        self.nfs_status = nfs_status


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def encode_fh(dev: int, ino: int) -> str:
    """把 (dev, ino) 编码为不透明 NFS 句柄的十六进制表示。"""
    return FH_STRUCT.pack(FH_MAGIC, dev & UINT64_MASK, ino & UINT64_MASK).hex()


def decode_fh(fh_hex: str) -> tuple[int, int]:
    """解码句柄；非法时抛 NFS3ERR_BADHANDLE。"""
    if not isinstance(fh_hex, str) or not fh_hex:
        raise NfsError(NFS3ERR_BADHANDLE, "缺少文件句柄 fh")
    try:
        raw = bytes.fromhex(fh_hex.strip())
    except ValueError as exc:
        raise NfsError(NFS3ERR_BADHANDLE, f"句柄不是合法十六进制: {exc}") from exc
    if len(raw) != FH_STRUCT.size:
        raise NfsError(NFS3ERR_BADHANDLE, f"句柄长度应为 {FH_STRUCT.size} 字节，实际 {len(raw)}")
    magic, dev, ino = FH_STRUCT.unpack(raw)
    if magic != FH_MAGIC:
        raise NfsError(NFS3ERR_BADHANDLE, "句柄魔数不匹配，不是本演练导出的句柄")
    return dev, ino


def generation_verifier(version: int) -> str:
    return f"{TAG_GENERATION | (version & VERIFIER_PAYLOAD_MASK):016x}"


def snapshot_verifier(seq: int) -> str:
    return f"{TAG_SNAPSHOT | (seq & VERIFIER_PAYLOAD_MASK):016x}"


def parse_verifier(cookieverf: str | None) -> tuple[str, int]:
    """返回 ('zero', 0) / ('gen', version) / ('snap', seq)。"""
    if cookieverf is None:
        return "zero", 0
    s = str(cookieverf).strip().lower()
    if s in ("", "0", "0x0", "0000000000000000"):
        return "zero", 0
    if s.startswith("0x"):
        s = s[2:]
    if len(s) != 16:
        raise NfsError(NFS3ERR_BAD_COOKIE, "cookieverf 必须是 8 字节（16 位十六进制）")
    try:
        value = int(s, 16)
    except ValueError as exc:
        raise NfsError(NFS3ERR_BAD_COOKIE, "cookieverf 不是合法十六进制") from exc
    tag = value >> VERIFIER_BITS
    payload = value & VERIFIER_PAYLOAD_MASK
    if tag == 0b00:
        return "gen", payload
    if tag == 0b10:
        return "snap", payload
    raise NfsError(NFS3ERR_BAD_COOKIE, f"无法识别的 cookieverf 标签 tag={tag:02b}")


def _nfs_time(st: os.stat_result) -> dict[str, int]:
    return {
        "seconds": int(st.st_mtime),
        "nanoseconds": st.st_mtime_ns % 1_000_000_000,
    }


def _attr_dict(st: os.stat_result) -> dict[str, Any]:
    import stat as stat_mod

    if stat_mod.S_ISDIR(st.st_mode):
        ftype = "NF3DIR"
        type_code = 2
    elif stat_mod.S_ISLNK(st.st_mode):
        ftype = "NF3LNK"
        type_code = 5
    else:
        ftype = "NF3REG"
        type_code = 1
    return {
        "type": ftype,
        "type_code": type_code,
        "mode": st.st_mode & 0o7777,
        "mode_octal": f"{st.st_mode & 0o7777:04o}",
        "nlink": st.st_nlink,
        "uid": st.st_uid,
        "gid": st.st_gid,
        "size": st.st_size,
        "fileid": st.st_ino,
        "atime": _nfs_time(st),
        "mtime": _nfs_time(st),
        "ctime": {
            "seconds": int(st.st_ctime),
            "nanoseconds": st.st_ctime_ns % 1_000_000_000,
        },
    }


@dataclass
class Snapshot:
    seq: int
    verifier: str
    created_at: str
    dir_version_at_create: int
    entries: list[dict[str, Any]] = field(default_factory=list)
    scan_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    representation: str = REPR_V2_LSTAT


@dataclass
class LegacyGeneration:
    """升级前（schema v1）目录项表示的冻结副本，供旧 strict 游标续读。"""

    gen: int
    verifier: str
    created_at: str
    entries: list[dict[str, Any]]
    omitted: list[str] = field(default_factory=list)
    representation: str = REPR_V1_STAT_FOLLOW
    note: str = ""


class NfsSim:
    """演练引擎：持有真实导出目录、目录代际、游标快照与事件日志。"""

    def __init__(
        self,
        export_dir: str | Path,
        state_dir: str | Path,
        seed_dir: str | Path,
        default_policy: str = POLICY_STRICT,
        page_size: int = DEFAULT_PAGE_SIZE,
        legacy_cursor_mode: str = LEGACY_CURSOR_LEGACY,
    ) -> None:
        self.export_dir = Path(export_dir)
        self.state_dir = Path(state_dir)
        self.seed_dir = Path(seed_dir)
        self.default_policy = default_policy if default_policy in VALID_POLICIES else POLICY_STRICT
        self.page_size = int(page_size)
        self.legacy_cursor_mode = (
            legacy_cursor_mode if legacy_cursor_mode in VALID_LEGACY_MODES else LEGACY_CURSOR_LEGACY
        )
        self.lock = threading.RLock()

        self.meta_path = self.state_dir / "meta.json"
        self.events_path = self.state_dir / "events.jsonl"
        self.legacy_path = self.state_dir / "legacy_generations.json"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.export_dir.mkdir(parents=True, exist_ok=True)

        self.meta_schema = META_SCHEMA
        self.dir_version = 0
        self._load_meta()

        self.snapshots: dict[int, Snapshot] = {}
        self.snap_seq = 0
        self.legacy_generations: dict[int, LegacyGeneration] = {}
        self.events: deque[dict[str, Any]] = deque(maxlen=120)

        # 首次启动：导出目录为空则播种 a/b/c/d；并让代际号离开 0。
        if not any(self.export_dir.iterdir()):
            self._seed_from_disk()
            self._bump_version(reason="seed-initial")
        elif self.dir_version == 0:
            # 非空目录但没有 meta（全新 v2 卷）：初始化代际并落 schema=2，
            # 避免代际 0 的 verifier 与“首页零 verifier”约定冲突。
            self._bump_version(reason="state-init")

        # 旧卷（v1 meta）升级：冻结升级前目录项表示，代际 +1，写 schema=2。
        self._apply_startup_upgrade()

        self._append_event("system", "引擎初始化", {
            "export_dir": str(self.export_dir),
            "state_dir": str(self.state_dir),
            "seed_dir": str(self.seed_dir),
            "dir_version": self.dir_version,
            "meta_schema": self.meta_schema,
            "legacy_cursor_mode": self.legacy_cursor_mode,
        })

    # ------------------------------------------------------------------ state
    def _load_meta(self) -> None:
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
            # 没有 meta 文件视为全新 v2 卷；存在但缺 schema 字段才是旧 v1 卷。
            self.meta_schema = int(data.get("schema", META_SCHEMA_V1))
            self.dir_version = int(data.get("dir_version", 0))
        except FileNotFoundError:
            self.meta_schema = META_SCHEMA
            self.dir_version = 0
        except (json.JSONDecodeError, ValueError):
            self.meta_schema = META_SCHEMA_V1
            self.dir_version = 0

    def _persist_meta(self) -> None:
        tmp = self.meta_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(
                {
                    "schema": META_SCHEMA,
                    "dir_version": self.dir_version,
                    "legacy_cursor_mode": self.legacy_cursor_mode,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        os.replace(tmp, self.meta_path)

    def _bump_version(self, reason: str, extra: dict[str, Any] | None = None) -> int:
        self.dir_version += 1
        self._persist_meta()
        detail = {"reason": reason, "dir_version": self.dir_version}
        if extra:
            detail.update(extra)
        self._append_event("version", f"目录代际 +1 -> {self.dir_version}（{reason}）", detail)
        return self.dir_version

    def _append_event(self, kind: str, message: str, detail: dict[str, Any] | None = None) -> None:
        evt = {"ts": now_iso(), "kind": kind, "message": message, "detail": detail or {}}
        self.events.append(evt)
        try:
            with self.events_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(evt, ensure_ascii=False) + "\n")
        except OSError:
            pass

    # ------------------------------------------------- legacy volume upgrade
    def _load_legacy_generations(self) -> None:
        self.legacy_generations = {}
        try:
            data = json.loads(self.legacy_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (json.JSONDecodeError, OSError):
            return
        for rec in data.get("generations", []):
            try:
                lg = LegacyGeneration(
                    gen=int(rec["gen"]),
                    verifier=rec["verifier"],
                    created_at=rec.get("created_at", ""),
                    entries=rec.get("entries", []),
                    omitted=rec.get("omitted", []),
                    representation=rec.get("representation", REPR_V1_STAT_FOLLOW),
                    note=rec.get("note", ""),
                )
            except (KeyError, TypeError, ValueError):
                continue
            self.legacy_generations[lg.gen] = lg

    def _persist_legacy_generations(self) -> None:
        payload = {
            "schema": META_SCHEMA,
            "generated_at": now_iso(),
            "generations": [
                {
                    "gen": lg.gen,
                    "verifier": lg.verifier,
                    "created_at": lg.created_at,
                    "entries": lg.entries,
                    "omitted": lg.omitted,
                    "representation": lg.representation,
                    "note": lg.note,
                }
                for lg in sorted(self.legacy_generations.values(), key=lambda x: x.gen)
            ],
        }
        tmp = self.legacy_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.legacy_path)

    def _apply_startup_upgrade(self) -> dict[str, Any] | None:
        """若 meta 是旧 v1 卷，冻结 v1 目录项表示并升级到 schema v2。"""
        if self.meta_schema >= META_SCHEMA:
            self._load_legacy_generations()
            return None
        return self._upgrade_v1_to_v2(reason="startup-detected-v1-meta")

    def _upgrade_v1_to_v2(self, reason: str) -> dict[str, Any]:
        legacy_entries, omitted = self._legacy_entries_v1()
        legacy_gen = self.dir_version
        old_verifier = generation_verifier(legacy_gen)
        record = LegacyGeneration(
            gen=legacy_gen,
            verifier=old_verifier,
            created_at=now_iso(),
            entries=legacy_entries,
            omitted=omitted,
            note=(
                "旧卷升级：按 v1 算法（stat 跟随、断链跳过）冻结的升级前目录项表示；"
                "旧 strict verifier 可据此续完，或按配置返回 BAD_COOKIE"
            ),
        )
        self.legacy_generations[legacy_gen] = record
        self._persist_legacy_generations()
        self.meta_schema = META_SCHEMA
        new_gen = self._bump_version(
            "schema-v1-to-v2-upgrade",
            {
                "reason": reason,
                "legacy_gen": legacy_gen,
                "legacy_verifier": old_verifier,
                "legacy_names": [e["name"] for e in legacy_entries],
                "legacy_omitted": omitted,
                "legacy_cursor_mode": self.legacy_cursor_mode,
            },
        )
        self._append_event(
            "upgrade",
            f"旧卷 meta schema v1 -> v2：冻结代际 {legacy_gen} 的升级前表示"
            f"（{len(legacy_entries)} 条，跳过断链 {len(omitted)} 条），代际 -> {new_gen}",
            {
                "legacy_gen": legacy_gen,
                "new_gen": new_gen,
                "omitted": omitted,
                "legacy_cursor_mode": self.legacy_cursor_mode,
            },
        )
        return {
            "upgraded": True,
            "reason": reason,
            "legacy_gen": legacy_gen,
            "legacy_verifier": old_verifier,
            "new_gen": new_gen,
            "new_verifier": generation_verifier(new_gen),
            "legacy_entries": legacy_entries,
            "legacy_omitted": omitted,
            "legacy_cursor_mode": self.legacy_cursor_mode,
        }

    def simulate_legacy_volume_upgrade(self) -> dict[str, Any]:
        """演练辅助：把当前卷伪装成 v1 旧卷并就地执行同一套升级流程。

        与真实重启升级走完全相同的 _upgrade_v1_to_v2 代码路径，区别仅在
        meta.json 被本进程先重写为 v1 形状（{"dir_version": N}），无需重启进程，
        便于网页/无头脚本复现“沿用旧卷升级”场景。
        """
        with self.lock:
            frozen_gen = self.dir_version
            self.meta_path.write_text(
                json.dumps({"dir_version": frozen_gen}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            self._load_meta()  # 现在读到 schema=1
            self.legacy_generations = {}
            result = self._upgrade_v1_to_v2(reason="simulate-legacy-volume-api")
            result["simulated"] = True
            return result

    def public_config(self) -> dict[str, Any]:
        return {
            "service": "nfs-readdirplus-drill",
            "nfs_protocol": "NFSv3 (RFC 1813) READDIRPLUS/LOOKUP/READ/READLINK 语义演练",
            "export_dir": str(self.export_dir),
            "state_dir": str(self.state_dir),
            "seed_dir": str(self.seed_dir),
            "default_policy": self.default_policy,
            "page_size_default": self.page_size,
            "page_size_max": MAX_PAGE_SIZE,
            "legacy_cursor_mode": self.legacy_cursor_mode,
            "meta_schema": self.meta_schema,
            "scenario": SCENARIO,
            "nfs_status": {str(k): v for k, v in NFS_STATUS_NAME.items()},
            "verifier_format": "8 字节 opaque，hex 传输；tag=00 代际令牌，tag=10 快照令牌",
            "representations": REPR_LABELS,
        }

    def state_snapshot(self) -> dict[str, Any]:
        with self.lock:
            root_st = self._root_stat()
            return {
                "ok": True,
                "export_dir": str(self.export_dir),
                "meta_schema": self.meta_schema,
                "legacy_cursor_mode": self.legacy_cursor_mode,
                "dir_version": self.dir_version,
                "current_cookieverf": generation_verifier(self.dir_version),
                "root_fh": encode_fh(root_st.st_dev, root_st.st_ino),
                "root_fileid": root_st.st_ino,
                "entries": self._live_entries(with_link_info=True),
                "legacy_generations": [
                    {
                        "gen": lg.gen,
                        "verifier": lg.verifier,
                        "created_at": lg.created_at,
                        "representation": lg.representation,
                        "names": [e["name"] for e in lg.entries],
                        "omitted": lg.omitted,
                        "count": len(lg.entries),
                        "note": lg.note,
                    }
                    for lg in sorted(self.legacy_generations.values(), key=lambda x: x.gen, reverse=True)
                ],
                "snapshots": [
                    {
                        "seq": s.seq,
                        "verifier": s.verifier,
                        "scan_id": s.scan_id,
                        "created_at": s.created_at,
                        "dir_version_at_create": s.dir_version_at_create,
                        "representation": s.representation,
                        "names": [e["name"] for e in s.entries],
                        "count": len(s.entries),
                    }
                    for s in sorted(self.snapshots.values(), key=lambda x: x.seq, reverse=True)
                ],
                "events": list(self.events)[-40:],
            }

    # ------------------------------------------------------------- filesystem
    def _root_stat(self) -> os.stat_result:
        return os.stat(self.export_dir)

    def _root_fh(self) -> str:
        st = self._root_stat()
        return encode_fh(st.st_dev, st.st_ino)

    @staticmethod
    def _validate_name(name: Any) -> str:
        if not isinstance(name, str):
            raise SimHttpError(400, "文件名必须是字符串", NFS3ERR_INVAL)
        name = name.strip()
        if not name:
            raise SimHttpError(400, "文件名不能为空", NFS3ERR_INVAL)
        if name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
            raise SimHttpError(400, f"非法文件名: {name!r}（不允许路径分隔符或 . / ..）", NFS3ERR_INVAL)
        if len(name.encode("utf-8")) > MAX_NAME_BYTES:
            raise SimHttpError(400, f"文件名过长: {name!r}", NFS3ERR_NAMETOOLONG)
        return name

    @staticmethod
    def _validate_link_target(target: Any) -> str:
        """演练约束：符号链接目标必须是同目录单段相对文件名。"""
        if not isinstance(target, str):
            raise SimHttpError(400, "符号链接目标必须是字符串", NFS3ERR_INVAL)
        target = target.strip()
        if not target:
            raise SimHttpError(400, "符号链接目标不能为空", NFS3ERR_INVAL)
        if "\x00" in target or "/" in target or "\\" in target or target in (".", ".."):
            raise SimHttpError(
                400,
                f"本演练只创建指向同目录文件名的相对符号链接，非法目标: {target!r}",
                NFS3ERR_INVAL,
            )
        if len(target.encode("utf-8")) > MAX_NAME_BYTES:
            raise SimHttpError(400, f"符号链接目标过长: {target!r}", NFS3ERR_NAMETOOLONG)
        return target

    def _path_for(self, name: str) -> Path:
        return self.export_dir / name

    def _entry_dict(self, name: str, cookie: int | None, st: os.stat_result) -> dict[str, Any]:
        return {
            "name": name,
            "fileid": st.st_ino,
            "cookie": cookie,
            "fh": encode_fh(st.st_dev, st.st_ino),
            "fh_bytes": FH_STRUCT.pack(FH_MAGIC, st.st_dev & UINT64_MASK, st.st_ino & UINT64_MASK).hex(),
            "attributes": _attr_dict(st),
        }

    @staticmethod
    def _is_link(path: Path) -> bool:
        """path.is_symlink() 基于 lstat，断链也返回 True。"""
        return path.is_symlink()

    def _with_link_info(self, entry: dict[str, Any]) -> dict[str, Any]:
        """演练级补充字段（不属于 NFS entryplus3 标准属性）：链接目标与断链标记。"""
        path = self._path_for(entry["name"])
        if self._is_link(path):
            try:
                target = os.readlink(path)
            except OSError:
                target = None
            entry = dict(entry)
            entry["link_target"] = target
            entry["dangling"] = not os.path.exists(path)  # 跟随判定目标是否存在
        return entry

    def _live_entries(self, with_link_info: bool = False) -> list[dict[str, Any]]:
        """v2 枚举：按文件名字典序，lstat 不跟随；断链符号链接也列出，cookie 连续。"""
        names = sorted(os.listdir(self.export_dir))
        entries: list[dict[str, Any]] = []
        for i, name in enumerate(names):
            path = self._path_for(name)
            try:
                st = os.lstat(path)  # 关键：不跟随，符号链接（含断链）取链接自身属性
            except FileNotFoundError:
                continue
            entry = self._entry_dict(name, i + 1, st)
            if with_link_info:
                entry = self._with_link_info(entry)
            entries.append(entry)
        return entries

    def _legacy_entries_v1(self) -> tuple[list[dict[str, Any]], list[str]]:
        """完全复刻旧卷 v1 枚举：os.stat 跟随链接，失败条目跳过，cookie 用枚举位序。"""
        names = sorted(os.listdir(self.export_dir))
        entries: list[dict[str, Any]] = []
        omitted: list[str] = []
        for i, name in enumerate(names):
            path = self._path_for(name)
            try:
                st = os.stat(path)  # v1 行为：跟随；断链抛 FileNotFoundError
            except (FileNotFoundError, OSError):
                omitted.append(name)
                continue
            entries.append(self._entry_dict(name, i + 1, st))
        return entries, omitted

    def _find_name_by_inode(self, dev: int, ino: int) -> str | None:
        """按 (dev, ino) 用 lstat 找回当前名字；符号链接匹配链接自身 inode。"""
        for name in sorted(os.listdir(self.export_dir)):
            path = self._path_for(name)
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            if st.st_dev == dev and st.st_ino == ino:
                return name
        return None

    def _seed_from_disk(self) -> list[str]:
        """把 seed_dir 下的普通文件复制进导出目录（仅在目录为空时调用）。"""
        seeded: list[str] = []
        if not self.seed_dir.is_dir():
            self._append_event("seed", f"种子目录不存在，跳过播种: {self.seed_dir}")
            return seeded
        for src in sorted(self.seed_dir.iterdir()):
            if src.is_file() and not src.name.startswith("."):
                dst = self.export_dir / src.name
                shutil.copyfile(src, dst)
                seeded.append(src.name)
        self._append_event("seed", f"已播种样例文件: {', '.join(seeded) or '(空)'}", {"files": seeded})
        return seeded

    # ------------------------------------------------------------- NFS procs
    def readdirplus(
        self,
        cookie: int = 0,
        cookieverf: str | None = None,
        page_size: int | None = None,
        policy: str | None = None,
        dir_fh: str | None = None,
        dircount: int | None = None,
        maxcount: int | None = None,
        legacy_mode: str | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            # --- 目录句柄校验（本演练只导出根目录） ---
            root_st = self._root_stat()
            root_dev_ino = (root_st.st_dev, root_st.st_ino)
            if dir_fh:
                dev, ino = decode_fh(dir_fh)
                if (dev, ino) != root_dev_ino:
                    raise NfsError(NFS3ERR_BADHANDLE, "dir 句柄不是本导出的根目录句柄")
            root_fh = encode_fh(*root_dev_ino)

            try:
                cookie_int = int(cookie)
            except (TypeError, ValueError) as exc:
                raise NfsError(NFS3ERR_INVAL, f"cookie 必须是整数: {cookie!r}") from exc
            if cookie_int < 0:
                raise NfsError(NFS3ERR_INVAL, "cookie 不能为负数")

            ps = int(page_size or self.page_size)
            if ps < 1:
                ps = 1
            if ps > MAX_PAGE_SIZE:
                ps = MAX_PAGE_SIZE

            req_legacy_mode = self.legacy_cursor_mode
            if legacy_mode is not None:
                lm = str(legacy_mode).strip().lower()
                if lm not in VALID_LEGACY_MODES:
                    raise NfsError(NFS3ERR_INVAL, f"未知 legacy_mode={legacy_mode!r}，可选 {VALID_LEGACY_MODES}")
                req_legacy_mode = lm

            kind, token_value = parse_verifier(cookieverf)

            # 首次扫描：cookie=0 且无 verifier
            if cookie_int == 0 and kind == "zero":
                pol = (policy or self.default_policy or POLICY_STRICT).strip().lower()
                if pol not in VALID_POLICIES:
                    raise NfsError(NFS3ERR_INVAL, f"未知 policy={policy!r}，可选 {VALID_POLICIES}")
                if pol == POLICY_SNAPSHOT:
                    return self._start_snapshot_scan(root_fh, ps, dircount, maxcount)
                return self._start_generation_scan(root_fh, ps, dircount, maxcount)

            # 续读：verifier 自带模式标签
            if kind == "zero":
                # cookie 非 0 却没有 verifier —— 成对游标缺失
                raise NfsError(NFS3ERR_BAD_COOKIE, "续读必须同时携带上一页返回的 cookieverf")

            if kind == "snap":
                snap = self.snapshots.get(token_value)
                if snap is None:
                    raise NfsError(
                        NFS3ERR_BAD_COOKIE,
                        f"快照 verifier seq={token_value} 不存在（进程重启或快照已回收），请从 cookie=0 重扫",
                    )
                return self._page_from_frozen(snap, cookie_int, ps, root_fh, dircount, maxcount)

            # kind == 'gen'：严格代际令牌
            if token_value == self.dir_version:
                entries = self._live_entries(with_link_info=True)
                return self._build_page(
                    entries=entries,
                    cookie=cookie_int,
                    page_size=ps,
                    verifier=generation_verifier(self.dir_version),
                    verifier_mode="generation",
                    root_fh=root_fh,
                    scan_id=f"gen-{self.dir_version}",
                    dir_version=self.dir_version,
                    representation=REPR_V2_LSTAT,
                    dircount=dircount,
                    maxcount=maxcount,
                    note="严格代际模式：verifier 绑定当前目录版本，变更即 BAD_COOKIE",
                )

            # 代际不匹配：可能是旧卷升级前的 strict verifier
            legacy = self.legacy_generations.get(token_value)
            if legacy is not None:
                if req_legacy_mode == LEGACY_CURSOR_BAD_COOKIE:
                    raise NfsError(
                        NFS3ERR_BAD_COOKIE,
                        f"cookieverf 代际={token_value} 是旧卷升级前的代际（当前={self.dir_version}）；"
                        "legacy_mode=bad_cookie：旧游标按配置被拒绝，客户端应从 cookie=0 重扫",
                    )
                result = self._build_page(
                    entries=legacy.entries,
                    cookie=cookie_int,
                    page_size=ps,
                    verifier=legacy.verifier,
                    verifier_mode="generation-legacy",
                    root_fh=root_fh,
                    scan_id=f"legacy-gen-{legacy.gen}",
                    dir_version=legacy.gen,
                    representation=REPR_V1_STAT_FOLLOW,
                    dircount=dircount,
                    maxcount=maxcount,
                    note=(
                        f"旧卷升级：verifier 代际={legacy.gen} 命中冻结的升级前目录项表示；"
                        f"同次扫描所有页均为 {REPR_V1_STAT_FOLLOW}（断链 {legacy.omitted} 已按 v1 跳过）"
                    ),
                )
                result["legacy_upgrade"] = {
                    "legacy_gen": legacy.gen,
                    "current_gen": self.dir_version,
                    "omitted_at_upgrade": legacy.omitted,
                    "legacy_cursor_mode": req_legacy_mode,
                }
                self._append_event(
                    "scan",
                    f"旧卷遗留游标续读：legacy gen={legacy.gen} cookie={cookie_int} "
                    f"representation={REPR_V1_STAT_FOLLOW}",
                    {"legacy_gen": legacy.gen, "cookie": cookie_int, "omitted": legacy.omitted},
                )
                return result

            raise NfsError(
                NFS3ERR_BAD_COOKIE,
                f"cookieverf 代际={token_value} 与当前目录代际={self.dir_version} 不一致："
                "目录在分页之间发生了变更（或卷已升级且该代际无冻结表示），"
                "旧游标失效，客户端应从 cookie=0 重新扫描",
            )

    def _start_generation_scan(self, root_fh: str, ps: int, dircount, maxcount) -> dict[str, Any]:
        entries = self._live_entries(with_link_info=True)
        result = self._build_page(
            entries=entries,
            cookie=0,
            page_size=ps,
            verifier=generation_verifier(self.dir_version),
            verifier_mode="generation",
            root_fh=root_fh,
            scan_id=f"gen-{self.dir_version}-{uuid.uuid4().hex[:6]}",
            dir_version=self.dir_version,
            representation=REPR_V2_LSTAT,
            dircount=dircount,
            maxcount=maxcount,
            note="严格代际模式首页：cookieverf=当前目录代际；目录一旦变更，续读返回 NFS3ERR_BAD_COOKIE",
        )
        self._append_event(
            "scan",
            f"开始严格代际扫描 gen={self.dir_version} page_size={ps}，首页 {len(result['entries'])} 条",
            {"policy": "strict", "dir_version": self.dir_version, "page": result},
        )
        return result

    def _start_snapshot_scan(self, root_fh: str, ps: int, dircount, maxcount) -> dict[str, Any]:
        entries = self._live_entries(with_link_info=True)
        self.snap_seq += 1
        seq = self.snap_seq
        snap = Snapshot(
            seq=seq,
            verifier=snapshot_verifier(seq),
            created_at=now_iso(),
            dir_version_at_create=self.dir_version,
            entries=entries,
            representation=REPR_V2_LSTAT,
        )
        self.snapshots[seq] = snap
        # 简单回收：最多保留 32 个快照
        if len(self.snapshots) > 32:
            oldest = min(self.snapshots.values(), key=lambda s: s.seq)
            self.snapshots.pop(oldest.seq, None)
        result = self._build_page(
            entries=snap.entries,
            cookie=0,
            page_size=ps,
            verifier=snap.verifier,
            verifier_mode="snapshot",
            root_fh=root_fh,
            scan_id=snap.scan_id,
            dir_version=self.dir_version,
            snapshot_seq=seq,
            representation=snap.representation,
            dircount=dircount,
            maxcount=maxcount,
            note="快照一致模式首页：整版目录已冻结；后续分页始终取自同一版目录，目录变更不影响旧游标",
        )
        self._append_event(
            "scan",
            f"开始快照扫描 snap#{seq}（冻结 {len(entries)} 条，gen={self.dir_version}）page_size={ps}",
            {"policy": "snapshot", "snapshot_seq": seq, "names": [e["name"] for e in entries]},
        )
        return result

    def _page_from_frozen(
        self, snap: Snapshot, cookie: int, ps: int, root_fh: str, dircount, maxcount
    ) -> dict[str, Any]:
        return self._build_page(
            entries=snap.entries,
            cookie=cookie,
            page_size=ps,
            verifier=snap.verifier,
            verifier_mode="snapshot",
            root_fh=root_fh,
            scan_id=snap.scan_id,
            dir_version=snap.dir_version_at_create,
            snapshot_seq=snap.seq,
            representation=snap.representation,
            dircount=dircount,
            maxcount=maxcount,
            note=f"快照 #{snap.seq} 续读：列表取自冻结的同一版目录（创建时 gen={snap.dir_version_at_create}）",
        )

    def _build_page(
        self,
        entries: list[dict[str, Any]],
        cookie: int,
        page_size: int,
        verifier: str,
        verifier_mode: str,
        root_fh: str,
        scan_id: str,
        dir_version: int,
        representation: str = REPR_V2_LSTAT,
        dircount: int | None = None,
        maxcount: int | None = None,
        snapshot_seq: int | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        total = len(entries)
        if cookie > total:
            raise NfsError(
                NFS3ERR_BAD_COOKIE,
                f"cookie={cookie} 超出该版本目录末尾（共 {total} 条，合法边界 0..{total}）",
            )
        page = entries[cookie : cookie + page_size]
        consumed = cookie + len(page)
        eof = consumed >= total
        next_cookie = None if eof else consumed
        return {
            "status": NFS3_OK,
            "status_name": NFS_STATUS_NAME[NFS3_OK],
            "procedure": "READDIRPLUS",
            "rpc": {
                "program": "NFS_PROGRAM",
                "version": 3,
                "procedure_number": 18,  # NFSPROC3_READDIRPLUS
                "procedure": "READDIRPLUS",
            },
            "dir_fh": root_fh,
            "cookie": cookie,
            "cookieverf": verifier,
            "cookieverf_uint": int(verifier, 16),
            "verifier_mode": verifier_mode,
            "representation": representation,
            "representation_label": REPR_LABELS.get(representation, representation),
            "snapshot_seq": snapshot_seq,
            "scan_id": scan_id,
            "page_size": page_size,
            "dircount_hint": dircount,
            "maxcount_hint": maxcount,
            "entries": page,
            "returned": len(page),
            "total_in_version": total,
            "consumed": consumed,
            "eof": eof,
            "next_cookie": next_cookie,
            "dir_version": dir_version,
            "note": note,
            "nfs_error_help": {
                str(NFS3ERR_BAD_COOKIE): "cookie 与 cookieverf 不配对或目录版本已变；客户端应 cookie=0 重新 READDIRPLUS",
            },
        }

    def lookup(self, name: str) -> dict[str, Any]:
        with self.lock:
            name = self._validate_name(name)
            path = self._path_for(name)
            # lexists 语义：断链符号链接也是“存在的目录项”，LOOKUP 必须能找到。
            if not os.path.lexists(path):
                raise NfsError(NFS3ERR_NOENT, f"LOOKUP: 目录中不存在名字 {name!r}")
            st = os.lstat(path)  # 不跟随：符号链接返回链接自身的句柄与 NF3LNK 属性
            entry = self._entry_dict(name, None, st)
            entry = self._with_link_info(entry)
            return {
                "status": NFS3_OK,
                "status_name": NFS_STATUS_NAME[NFS3_OK],
                "procedure": "LOOKUP",
                "dir_fh": self._root_fh(),
                "name": name,
                "entry": entry,
            }

    def readlink(self, fh_hex: str | None = None, name: str | None = None) -> dict[str, Any]:
        """READLINK(5)：凭链接句柄（或名字）返回原目标名字符串。"""
        with self.lock:
            if name is not None and str(name).strip():
                name = self._validate_name(name)
                path = self._path_for(name)
                if not os.path.lexists(path):
                    raise NfsError(NFS3ERR_NOENT, f"READLINK: 目录中不存在名字 {name!r}")
                lst = os.lstat(path)
                fh_hex = encode_fh(lst.st_dev, lst.st_ino)
            else:
                if not fh_hex:
                    raise NfsError(NFS3ERR_BADHANDLE, "READLINK 需要文件句柄 fh（或名字 name）")
                dev, ino = decode_fh(fh_hex)
                current_name = self._find_name_by_inode(dev, ino)
                if current_name is None:
                    raise NfsError(
                        NFS3ERR_STALE,
                        f"句柄 (dev={dev}, ino={ino}) 对应的 inode 已不在导出目录中 -> NFS3ERR_STALE",
                    )
                name = current_name
                path = self._path_for(name)
                lst = os.lstat(path)

            if not self._is_link(path):
                raise NfsError(
                    NFS3ERR_INVAL,
                    f"READLINK 只适用于 NF3LNK 符号链接；{name!r} 的类型是 {_attr_dict(lst)['type']}",
                )

            target = os.readlink(path)  # 不依赖目标存在：断链后仍返回创建时的原目标名
            # 演练约束下目标是同目录单段名；仅对安全单段名报告存在性。
            target_exists: bool | None = None
            if "/" not in target and "\\" not in target and target not in (".", "..") and "\x00" not in target:
                target_exists = os.path.lexists(self.export_dir / target)

            entry = self._entry_dict(name, None, lst)
            return {
                "status": NFS3_OK,
                "status_name": NFS_STATUS_NAME[NFS3_OK],
                "procedure": "READLINK",
                "rpc": {
                    "program": "NFS_PROGRAM",
                    "version": 3,
                    "procedure_number": 5,  # NFSPROC3_READLINK
                    "procedure": "READLINK",
                },
                "fh": fh_hex,
                "name": name,
                "link_target": target,
                "target_exists": target_exists,
                "dangling": target_exists is False,
                "entry": entry,
                "note": (
                    "READLINK 返回符号链接自己保存的原目标名字符串；"
                    "目标改名/删除导致断链不影响该返回值"
                ),
            }

    def read_by_fh(
        self, fh_hex: str, offset: int = 0, count: int | None = None
    ) -> dict[str, Any]:
        with self.lock:
            dev, ino = decode_fh(fh_hex)
            current_name = self._find_name_by_inode(dev, ino)
            if current_name is None:
                raise NfsError(
                    NFS3ERR_STALE,
                    f"句柄 (dev={dev}, ino={ino}) 对应的 inode 已不在导出目录中（可能已被删除）-> NFS3ERR_STALE",
                )
            path = self._path_for(current_name)
            # 普通 READ 拒绝读取符号链接：NF3LNK 只能 READLINK，不做隐式跟随。
            if self._is_link(path):
                target = None
                try:
                    target = os.readlink(path)
                except OSError:
                    pass
                raise NfsError(
                    NFS3ERR_INVAL,
                    f"普通 READ 不能作用于 NF3LNK 符号链接 {current_name!r}"
                    f"（链接自身句柄 ino={ino}，保存的目标名={target!r}）；"
                    "请改用 READLINK 取原目标名，或对目标文件自己的句柄发起 READ",
                )
            st = os.stat(path)
            if count is None:
                count = MAX_READ_BYTES
            count = max(0, min(int(count), MAX_READ_BYTES))
            offset = max(0, int(offset))
            with open(path, "rb") as fh:
                fh.seek(offset)
                data = fh.read(count)
            full_size = st.st_size
            eof = offset + len(data) >= full_size
            try:
                text = data.decode("utf-8")
                text_utf8 = text
            except UnicodeDecodeError:
                text_utf8 = None
            return {
                "status": NFS3_OK,
                "status_name": NFS_STATUS_NAME[NFS3_OK],
                "procedure": "READ",
                "fh": fh_hex,
                "resolved_name": current_name,
                "handle_preserved": True,
                "fileid": st.st_ino,
                "offset": offset,
                "bytes_read": len(data),
                "count_requested": count,
                "size": full_size,
                "eof": eof,
                "data_b64": base64.b64encode(data).decode("ascii"),
                "text_utf8": text_utf8,
                "attributes": _attr_dict(st),
                "note": (
                    f"句柄解析到当前目录名 {current_name!r}（inode {st.st_ino} 未变）；"
                    "rename 只改目录项，故旧句柄读到的是原 inode 正文"
                ),
            }

    # ------------------------------------------------------------- mutations
    def symlink(self, name: str, target: str) -> dict[str, Any]:
        """SYMLINK(9)：在导出目录创建指向同目录文件名的相对符号链接。"""
        with self.lock:
            name = self._validate_name(name)
            target = self._validate_link_target(target)
            path = self._path_for(name)
            if os.path.lexists(path):
                raise SimHttpError(
                    409, f"名字 {name!r} 已存在（NFS3ERR_EXIST）；符号链接不能覆盖现有目录项",
                    NFS3ERR_EXIST,
                )
            os.symlink(target, path)  # 相对链接：目录项里只存目标文件名字符串
            st = os.lstat(path)
            fh = encode_fh(st.st_dev, st.st_ino)
            self._bump_version(
                "symlink",
                {"name": name, "target": target, "fh": fh, "fileid": st.st_ino},
            )
            entry = self._entry_dict(name, None, st)
            entry["link_target"] = target
            entry["dangling"] = not os.path.exists(path)
            return {
                "ok": True,
                "op": "SYMLINK",
                "name": name,
                "link_target": target,
                "entry": entry,
                "dir_version": self.dir_version,
                "message": (
                    f"已创建相对符号链接 {name} -> {target}（NF3LNK，链接自身 inode {st.st_ino}）；"
                    f"目录代际 -> {self.dir_version}"
                ),
            }

    def rename(self, src: str, dst: str, overwrite: bool = False) -> dict[str, Any]:
        with self.lock:
            src = self._validate_name(src)
            dst = self._validate_name(dst)
            src_path = self._path_for(src)
            dst_path = self._path_for(dst)
            if not os.path.lexists(src_path):
                raise SimHttpError(404, f"改名源 {src!r} 不存在", NFS3ERR_NOENT)
            if os.path.lexists(dst_path):
                if not overwrite:
                    raise SimHttpError(
                        409, f"目标名 {dst!r} 已存在（NFS3ERR_EXIST）；如需覆盖请显式 overwrite=true",
                        NFS3ERR_EXIST,
                    )
            # lstat：对符号链接取链接自身 inode（含断链）；os.rename 改名的也是链接本身。
            src_st = os.lstat(src_path)
            src_fh = encode_fh(src_st.st_dev, src_st.st_ino)
            os.rename(src_path, dst_path)
            self._bump_version("rename", {"src": src, "dst": dst, "fh": src_fh, "fileid": src_st.st_ino})
            dst_st = os.lstat(dst_path)
            dst_entry = self._entry_dict(dst, None, dst_st)
            dst_entry = self._with_link_info(dst_entry)
            return {
                "ok": True,
                "op": "RENAME",
                "src": src,
                "dst": dst,
                "old_handle": src_fh,
                "handle_after_rename": encode_fh(dst_st.st_dev, dst_st.st_ino),
                "handle_unchanged": encode_fh(dst_st.st_dev, dst_st.st_ino) == src_fh,
                "dst_entry": dst_entry,
                "dir_version": self.dir_version,
                "message": f"已改名 {src} -> {dst}；inode/句柄不变，目录代际 -> {self.dir_version}",
            }

    def create_file(self, name: str, content: str, encoding: str = "utf-8") -> dict[str, Any]:
        with self.lock:
            name = self._validate_name(name)
            path = self._path_for(name)
            if os.path.lexists(path):
                raise SimHttpError(
                    409, f"名字 {name!r} 已存在；新建要求 O_EXCL 语义（请改用写入接口覆盖，或先改名）",
                    NFS3ERR_EXIST,
                )
            if isinstance(content, str):
                data = content.encode(encoding or "utf-8")
            else:
                data = bytes(content)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
            except Exception:
                try:
                    path.unlink()
                except OSError:
                    pass
                raise
            st = os.stat(path)
            self._bump_version("create", {"name": name, "size": st.st_size, "fh": encode_fh(st.st_dev, st.st_ino)})
            return {
                "ok": True,
                "op": "CREATE",
                "name": name,
                "entry": self._entry_dict(name, None, st),
                "dir_version": self.dir_version,
                "message": f"已新建 {name}（{st.st_size} 字节，新 inode {st.st_ino}）；目录代际 -> {self.dir_version}",
            }

    def write_file(self, name: str, content: str) -> dict[str, Any]:
        with self.lock:
            name = self._validate_name(name)
            path = self._path_for(name)
            if self._is_link(path):
                raise SimHttpError(
                    400, f"WRITE 不直接作用于符号链接 {name!r}；请对目标文件自己的名字/句柄操作",
                    NFS3ERR_INVAL,
                )
            if not path.exists():
                raise SimHttpError(404, f"写入目标 {name!r} 不存在（新建请用 create）", NFS3ERR_NOENT)
            data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            with open(path, "wb") as fh:
                fh.write(data)
            st = os.stat(path)
            self._append_event("write", f"覆盖写入 {name}（{st.st_size} 字节，inode {st.st_ino} 不变）",
                               {"name": name, "size": st.st_size, "fileid": st.st_ino})
            return {
                "ok": True,
                "op": "WRITE",
                "name": name,
                "entry": self._entry_dict(name, None, st),
                "dir_version": self.dir_version,
                "message": f"已覆盖写入 {name}（{st.st_size} 字节）；文件内容变、目录项不变，目录代际不变",
            }

    def reset(self) -> dict[str, Any]:
        with self.lock:
            removed: list[str] = []
            for child in list(self.export_dir.iterdir()):
                # unlink 对符号链接只删链接本身、不跟随目标；rmtree 仅用于真实子目录。
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
                removed.append(child.name)
            seeded = self._seed_from_disk()
            self.snapshots.clear()
            self.snap_seq = 0
            # reset 是演练级重置：连带清空遗留代际冻结表，避免旧令牌跨场景复活。
            self.legacy_generations.clear()
            try:
                self.legacy_path.unlink()
            except FileNotFoundError:
                pass
            # 代际号单调递增，绝不回退：防止重置后旧 verifier 令牌意外“重新匹配”。
            self._bump_version("reset", {"removed": removed, "seeded": seeded})
            entries = self._live_entries()
            self._append_event("reset", f"样例目录已重置为 {seeded}，游标快照/遗留代际已清空", {"files": seeded})
            return {
                "ok": True,
                "reset": True,
                "removed": removed,
                "seeded": seeded,
                "dir_version": self.dir_version,
                "entries": entries,
                "message": f"已重置样例目录：{', '.join(seeded)}；快照/遗留代际已清空，目录代际 -> {self.dir_version}",
            }

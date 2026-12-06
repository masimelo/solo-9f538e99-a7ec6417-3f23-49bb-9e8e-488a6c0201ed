#!/usr/bin/env python3
"""
NFSv3 符号链接 / 旧卷升级 · 无头端到端实测脚本（仅依赖 Python 标准库）。

在 run_scenario.py（改名/复用 + 双游标策略）之外，本脚本覆盖两类新语义：

  专项 A · 符号链接断链读回
    1. 在导出目录创建指向同目录文件名的相对符号链接 l -> c（真实 os.symlink）；
    2. READDIRPLUS / LOOKUP 把它列为 NF3LNK，返回“链接自己”的句柄；
    3. 凭该句柄 READLINK 得到原目标名 c；普通 READ 被拒绝（NFS3ERR_INVAL=22）；
    4. 把目标 c 改名为 c-gone（链接成为断链）：
       - 目录列表与 LOOKUP 仍能找到这个断链链接（lstat，不跟随）；
       - READLINK 仍逐字返回原目标名 c；普通 READ 仍被拒绝；
       - 目标文件自身的旧句柄仍可 READ（解析到 c-gone）。

  专项 B · 沿用旧卷升级 + 升级前游标续读
    1. 重置后读 strict 首页，保存旧 cookieverf（升级前代际）与普通文件 a 的旧句柄；
    2. 调 /api/admin/simulate-legacy-volume 走与真实重启完全相同的 v1->v2 升级：
       冻结升级前（stat 跟随、断链跳过）的目录项表示，代际 +1，meta 写 schema=2；
    3. 普通文件 a 的旧句柄升级后仍可 READ，正文逐字不变；
    4. 旧 strict 游标两种处理都核对：
       - legacy（默认）：按升级前冻结表示续完，同一次成功扫描所有页
         representation 恒为 "v1-stat-follow"（满足“同一次成功扫描须使用同一种表示”）；
       - bad_cookie：同一旧游标返回 NFS3ERR_BAD_COOKIE(10003)；
    5. 升级后 cookie=0 全新扫描使用 v2-lstat 表示；
    6. 额外构造“含断链的旧卷”升级，证明 v1 冻结表示会跳过断链、v2 新列表包含断链。

退出码：全部断言通过为 0，否则为 1。
用法：python3 scripts/run_symlink_scenario.py [--base-url http://127.0.0.1:8000]
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

NFS3ERR_INVAL = 22
NFS3ERR_NOENT = 2
NFS3ERR_STALE = 70
NFS3ERR_BADHANDLE = 10001
NFS3ERR_BAD_COOKIE = 10003


class Client:
    def __init__(self, base_url: str, timeout: int = 20):
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    def call(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"ok": False, "raw": raw}
        except urllib.error.URLError as exc:
            raise SystemExit(f"无法连接 {self.base}：{exc.reason}") from exc


class Checks:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.passed = 0

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        mark = "✅" if ok else "❌"
        print(f"  {mark} {name}" + (f" — {detail}" if detail else ""))
        if ok:
            self.passed += 1
        else:
            self.failures.append(name)
        return bool(ok)

    def section(self, title: str) -> None:
        print(f"\n=== {title} ===")


def full_scan(cli: Client, policy: str = "strict", page_size: int = 2,
              legacy_mode: str | None = None) -> list[dict[str, Any]]:
    """从 cookie=0 读完整个目录，返回所有页响应。"""
    pages: list[dict[str, Any]] = []
    cookie, verf = 0, ""
    for i in range(32):
        req: dict[str, Any] = {"cookie": cookie, "cookieverf": verf, "page_size": page_size}
        if i == 0:
            req["policy"] = policy
        if legacy_mode is not None:
            req["legacy_mode"] = legacy_mode
        _, res = cli.call("POST", "/api/nfs/readdirplus", req)
        pages.append(res)
        if not res.get("ok") or res.get("status") != 0:
            break
        if res.get("eof"):
            break
        cookie, verf = res["next_cookie"], res["cookieverf"]
    return pages


def names_of(pages: list[dict[str, Any]]) -> list[str]:
    return [e["name"] for p in pages if p.get("ok") for e in p.get("entries", [])]


# --------------------------------------------------------------------- A 断链
def run_symlink_drill(cli: Client, cfg: dict, ck: Checks) -> None:
    sc = cfg["scenario"]
    link, target, renamed = sc["link_name"], sc["link_target"], sc["link_target_renamed"]
    ck.section(f"专项 A · 符号链接断链读回（{link} -> {target}，目标改名 {renamed}）")

    cli.call("POST", "/api/reset", {})

    # 1) 建相对符号链接
    _, sl = cli.call("POST", "/api/ops/symlink", {"name": link, "target": target})
    ck.check("SYMLINK 创建成功且类型为 NF3LNK",
             sl.get("ok") and sl["entry"]["attributes"]["type"] == "NF3LNK",
             f"fileid={sl.get('entry', {}).get('fileid')} target={sl.get('link_target')}")
    link_fh = sl["entry"]["fh"]

    # 2) READDIRPLUS 全列表
    pages = full_scan(cli)
    entries = [e for p in pages if p.get("ok") for e in p["entries"]]
    listed = next((e for e in entries if e["name"] == link), None)
    ck.check("READDIRPLUS 列出链接且类型 NF3LNK、句柄为链接自身",
             listed is not None and listed["attributes"]["type"] == "NF3LNK"
             and listed["fh"] == link_fh and listed.get("dangling") is False,
             f"cookie={listed and listed['cookie']} target={listed and listed.get('link_target')}")

    # 3) LOOKUP
    _, lk = cli.call("POST", "/api/nfs/lookup", {"name": link})
    ck.check("LOOKUP 返回 NF3LNK 与链接自身句柄（不跟随目标）",
             lk.get("ok") and lk["entry"]["attributes"]["type"] == "NF3LNK"
             and lk["entry"]["fh"] == link_fh,
             f"type={lk.get('entry', {}).get('attributes', {}).get('type')}")

    # 4) READLINK 原目标名
    _, rl = cli.call("POST", "/api/nfs/readlink", {"fh": link_fh})
    ck.check(f"READLINK 凭链接句柄返回原目标名 {target!r}",
             rl.get("ok") and rl.get("link_target") == target
             and rl.get("target_exists") is True and rl.get("dangling") is False,
             f"link_target={rl.get('link_target')}")

    # READLINK by name 也应一致
    _, rl_n = cli.call("POST", "/api/nfs/readlink", {"name": link})
    ck.check("READLINK 按名字查询返回相同目标名与句柄",
             rl_n.get("ok") and rl_n.get("link_target") == target and rl_n.get("fh") == link_fh)

    # 5) 普通 READ 拒绝
    _, rd = cli.call("POST", "/api/nfs/read", {"fh": link_fh})
    ck.check("普通 READ 作用于 NF3LNK 被拒绝 NFS3ERR_INVAL(22)",
             rd.get("ok") is False and rd.get("status") == NFS3ERR_INVAL,
             rd.get("status_name", ""))

    # 6) 目标改名 -> 断链
    _, rn = cli.call("POST", "/api/ops/rename", {"src": target, "dst": renamed})
    ck.check(f"目标改名 {target} -> {renamed} 成功（链接目录项不动）",
             rn.get("ok") and rn.get("handle_unchanged") is True)

    # 7) 断链后列表仍含链接
    pages2 = full_scan(cli)
    entries2 = [e for p in pages2 if p.get("ok") for e in p["entries"]]
    listed2 = next((e for e in entries2 if e["name"] == link), None)
    ck.check("断链后 READDIRPLUS 仍列出该链接（NF3LNK + dangling）",
             listed2 is not None and listed2["attributes"]["type"] == "NF3LNK"
             and listed2.get("dangling") is True and listed2.get("link_target") == target,
             f"列表={[e['name'] for e in entries2]}")

    # 8) 断链后 LOOKUP 仍找到，句柄不变
    _, lk2 = cli.call("POST", "/api/nfs/lookup", {"name": link})
    ck.check("断链后 LOOKUP 仍找到链接且句柄不变",
             lk2.get("ok") and lk2["entry"]["fh"] == link_fh
             and lk2["entry"]["attributes"]["type"] == "NF3LNK"
             and lk2["entry"].get("dangling") is True)

    # 9) 断链后 READLINK 仍返回原目标名
    _, rl2 = cli.call("POST", "/api/nfs/readlink", {"fh": link_fh})
    ck.check(f"断链后 READLINK 仍逐字返回原目标名 {target!r}",
             rl2.get("ok") and rl2.get("link_target") == target
             and rl2.get("dangling") is True and rl2.get("target_exists") is False,
             f"link_target={rl2.get('link_target')} target_exists={rl2.get('target_exists')}")

    # 10) 断链后普通 READ 仍拒绝
    _, rd2 = cli.call("POST", "/api/nfs/read", {"fh": link_fh})
    ck.check("断链后普通 READ 仍被拒绝 NFS3ERR_INVAL(22)",
             rd2.get("ok") is False and rd2.get("status") == NFS3ERR_INVAL)

    # 11) 目标文件自己的旧句柄仍可 READ
    c_fh = next(e["fh"] for e in entries if e["name"] == target)
    _, rdc = cli.call("POST", "/api/nfs/read", {"fh": c_fh})
    ck.check(f"目标文件改名后凭自身旧句柄仍 READ，解析到 {renamed}",
             rdc.get("ok") and rdc.get("resolved_name") == renamed and rdc.get("text_utf8") is not None,
             f"resolved={rdc.get('resolved_name')} bytes={rdc.get('bytes_read')}")

    # 12) 错误分支：对普通文件句柄发 READLINK 应 INVAL
    a_fh = next(e["fh"] for e in entries2 if e["name"] == "a")
    _, rl_bad = cli.call("POST", "/api/nfs/readlink", {"fh": a_fh})
    ck.check("对 NF3REG 句柄发 READLINK 返回 NFS3ERR_INVAL(22)",
             rl_bad.get("ok") is False and rl_bad.get("status") == NFS3ERR_INVAL)

    # 13) 重建同名目标后链接恢复（dangling 翻转，READLINK 目标名始终不变）
    _, cre = cli.call("POST", "/api/ops/create", {"name": target, "content": "recreated target\n"})
    _, rl3 = cli.call("POST", "/api/nfs/readlink", {"fh": link_fh})
    ck.check("目标名重新有文件后链接不再断链，READLINK 目标名仍是原字符串",
             cre.get("ok") and rl3.get("target_exists") is True and rl3.get("dangling") is False
             and rl3.get("link_target") == target)


# --------------------------------------------------------------------- B 升级
def run_upgrade_drill(cli: Client, cfg: dict, ck: Checks) -> None:
    sc = cfg["scenario"]
    ps = int(sc["page_size"])
    ck.section("专项 B · 旧卷升级（meta v1 -> v2）与升级前游标续读")

    cli.call("POST", "/api/reset", {})

    # 1) 升级前 strict 首页
    p1_req = {"cookie": 0, "cookieverf": "", "page_size": ps, "policy": "strict"}
    _, p1 = cli.call("POST", "/api/nfs/readdirplus", p1_req)
    old_verf, old_gen = p1["cookieverf"], p1["dir_version"]
    a_fh = next(e["fh"] for e in p1["entries"] if e["name"] == "a")
    _, a_before = cli.call("POST", "/api/nfs/read", {"fh": a_fh})
    ck.check("升级前首页为 [a, b] 且拿到旧 strict verifier",
             [e["name"] for e in p1["entries"]] == ["a", "b"] and p1.get("representation") == "v2-lstat",
             f"verifier={old_verf} gen={old_gen} next_cookie={p1['next_cookie']}")

    # 2) 模拟旧卷升级（与真实重启同一代码路径）
    _, up = cli.call("POST", "/api/admin/simulate-legacy-volume", {})
    ck.check("升级：冻结升级前代际的 v1 表示，代际 +1，meta schema=2",
             up.get("upgraded") and up.get("legacy_gen") == old_gen
             and up.get("new_gen") == old_gen + 1
             and [e["name"] for e in up.get("legacy_entries", [])] == ["a", "b", "c", "d"],
             f"legacy_gen={up.get('legacy_gen')} new_gen={up.get('new_gen')} "
             f"omitted={up.get('legacy_omitted')} mode={up.get('legacy_cursor_mode')}")
    _, state = cli.call("GET", "/api/state")
    ck.check("meta_schema 已为 2，state 暴露遗留代际冻结表",
             state.get("meta_schema") == 2
             and any(g["gen"] == old_gen for g in state.get("legacy_generations", [])))

    # 3) 普通文件旧句柄仍可 READ
    _, a_after = cli.call("POST", "/api/nfs/read", {"fh": a_fh})
    ck.check("升级后普通文件 a 的旧句柄仍可 READ，正文逐字不变",
             a_after.get("ok") and a_after.get("resolved_name") == "a"
             and a_after.get("text_utf8") == a_before.get("text_utf8"),
             f"resolved={a_after.get('resolved_name')}")

    # 4a) legacy 模式：旧游标续完，所有页同一表示
    legacy_pages: list[dict[str, Any]] = []
    cookie, verf = p1["next_cookie"], old_verf
    for _ in range(16):
        _, r = cli.call("POST", "/api/nfs/readdirplus",
                        {"cookie": cookie, "cookieverf": verf, "page_size": ps,
                         "legacy_mode": "legacy"})
        legacy_pages.append(r)
        if not r.get("ok") or r.get("eof"):
            break
        cookie, verf = r["next_cookie"], r["cookieverf"]
    reps = {r.get("representation") for r in legacy_pages if r.get("ok")}
    legacy_names = names_of(legacy_pages)
    ck.check("legacy 续读成功且同一次扫描 representation 恒为 v1-stat-follow",
             all(r.get("ok") for r in legacy_pages) and reps == {"v1-stat-follow"},
             f"representations={reps} verifier_mode={legacy_pages[0].get('verifier_mode')}")
    ck.check("legacy 续读返回升级前第二页 [c, d] 且 eof=true",
             legacy_names == ["c", "d"] and legacy_pages[-1].get("eof") is True,
             f"实际={legacy_names}")

    # 从 cookie=0 带旧 verifier 也应取同一种冻结表示（完整旧列表）
    # full_scan 首页 cookie=0 不带 verifier 会开新扫描，因此这里手工带旧 verifier
    _, z0 = cli.call("POST", "/api/nfs/readdirplus",
                     {"cookie": 0, "cookieverf": old_verf, "page_size": ps, "legacy_mode": "legacy"})
    z_names = [e["name"] for e in z0.get("entries", [])]
    ck.check("持旧 verifier 从 cookie=0 也走冻结 v1 表示（首页 [a, b]）",
             z0.get("ok") and z0.get("representation") == "v1-stat-follow" and z_names == ["a", "b"])

    # 4b) bad_cookie 模式：同一旧游标被拒
    _, bc = cli.call("POST", "/api/nfs/readdirplus",
                     {"cookie": p1["next_cookie"], "cookieverf": old_verf,
                      "page_size": ps, "legacy_mode": "bad_cookie"})
    ck.check("bad_cookie 模式：同一旧游标返回 NFS3ERR_BAD_COOKIE(10003)",
             bc.get("ok") is False and bc.get("status") == NFS3ERR_BAD_COOKIE,
             bc.get("status_name", ""))

    # 5) 升级后全新扫描 v2-lstat + 新 verifier
    fresh_pages = full_scan(cli)
    ck.check("升级后全新扫描 representation=v2-lstat、verifier 为新代际令牌",
             all(p.get("representation") == "v2-lstat" for p in fresh_pages)
             and fresh_pages[0]["cookieverf"] == up["new_verifier"]
             and names_of(fresh_pages) == ["a", "b", "c", "d"],
             f"verifier={fresh_pages[0]['cookieverf']}")

    # 6) 含断链的旧卷升级：v1 冻结跳过断链，v2 新列表保留断链
    cli.call("POST", "/api/reset", {})
    cli.call("POST", "/api/ops/symlink", {"name": sc["link_name"], "target": sc["link_target"]})
    cli.call("POST", "/api/ops/rename", {"src": sc["link_target"], "dst": sc["link_target_renamed"]})
    # 升级前最后一次 strict 扫描（紧邻升级，verifier 代际 == 升级前代际）
    _, pre = cli.call("POST", "/api/nfs/readdirplus",
                      {"cookie": 0, "cookieverf": "", "page_size": ps, "policy": "strict"})
    pre_verf, pre_gen = pre["cookieverf"], pre["dir_version"]
    _, up2 = cli.call("POST", "/api/admin/simulate-legacy-volume", {})
    ck.check("含断链旧卷：v1 冻结表示跳过断链链接",
             up2.get("upgraded") and up2.get("legacy_omitted") == [sc["link_name"]]
             and [e["name"] for e in up2["legacy_entries"]] == ["a", "b", sc["link_target_renamed"], "d"],
             f"omitted={up2.get('legacy_omitted')} frozen={[e['name'] for e in up2.get('legacy_entries', [])]}")
    # 旧游标（升级前代际）legacy 续读：整次扫描都是 v1 表示、不含断链
    _, lg0 = cli.call("POST", "/api/nfs/readdirplus",
                      {"cookie": 0, "cookieverf": pre_verf, "page_size": ps, "legacy_mode": "legacy"})
    legacy_pages = [lg0]
    if lg0.get("ok") and not lg0.get("eof"):
        _, lg1 = cli.call("POST", "/api/nfs/readdirplus",
                          {"cookie": lg0["next_cookie"], "cookieverf": pre_verf,
                           "page_size": ps, "legacy_mode": "legacy"})
        legacy_pages.append(lg1)
    legacy_walk = [e["name"] for p in legacy_pages if p.get("ok") for e in p["entries"]]
    ck.check("断链旧卷的遗留扫描所有页同为 v1-stat-follow 且不含断链",
             all(p.get("representation") == "v1-stat-follow" for p in legacy_pages)
             and sc["link_name"] not in legacy_walk
             and legacy_pages[-1].get("eof") is True,
             f"walk={legacy_walk} reps={[p.get('representation') for p in legacy_pages]}")
    # 新扫描 v2 包含断链
    fresh2 = full_scan(cli)
    fresh2_names = names_of(fresh2)
    fresh2_link = next(e for p in fresh2 for e in p["entries"] if e["name"] == sc["link_name"])
    ck.check("升级后 v2 新扫描保留断链链接（NF3LNK, dangling=true）",
             sc["link_name"] in fresh2_names and fresh2_link["attributes"]["type"] == "NF3LNK"
             and fresh2_link.get("dangling") is True,
             f"v2 列表={fresh2_names}")
    # 同一旧游标 bad_cookie 模式仍可拒绝
    _, bc2 = cli.call("POST", "/api/nfs/readdirplus",
                      {"cookie": pre["next_cookie"], "cookieverf": pre_verf,
                       "page_size": ps, "legacy_mode": "bad_cookie"})
    ck.check("断链旧卷：bad_cookie 模式同样返回 10003",
             bc2.get("ok") is False and bc2.get("status") == NFS3ERR_BAD_COOKIE)


def main() -> int:
    ap = argparse.ArgumentParser(description="符号链接 / 旧卷升级专项实测")
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--out", default="", help="可选：把实测流水另存为 Markdown（docs/符号链接与旧卷升级实测.md）")
    ap.add_argument("--env-note", default="")
    args = ap.parse_args()

    cli = Client(args.base_url)
    st, health = cli.call("GET", "/api/health")
    if st != 200:
        raise SystemExit(f"健康检查失败 HTTP {st}: {health}")
    _, cfg = cli.call("GET", "/api/config")

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        print(f"# 符号链接断链读回 / 旧卷升级游标续读 · 实测记录\n")
        print(f"- 运行时间：{datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S %z')}")
        print(f"- 服务地址：`{args.base_url}`（dir_version={health.get('dir_version')}，"
              f"meta_schema={cfg.get('meta_schema')}，legacy_cursor_mode={cfg.get('legacy_cursor_mode')}）")
        if args.env_note:
            print(f"- 环境说明：{args.env_note}")
        print(f"- Python：{sys.version.split()[0]}\n")
        ck = Checks()
        run_symlink_drill(cli, cfg, ck)
        run_upgrade_drill(cli, cfg, ck)
        print("\n" + "=" * 68)
        if ck.failures:
            print(f"FAILED {len(ck.failures)} 项：{ck.failures}")
        else:
            print(f"ALL CHECKS PASSED（{ck.passed} 项断言全部通过，退出码 0）")
    text = buf.getvalue()
    print(text)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        md = "# NFSv3 符号链接 / 旧卷升级专项实测\n\n```text\n" + text.rstrip() + "\n```\n"
        out.write_text(md, encoding="utf-8")
        print(f"报告已写入: {out}")
    if ck.failures:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

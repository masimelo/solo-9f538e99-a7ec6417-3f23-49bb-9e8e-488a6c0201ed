# NFSv3 READDIRPLUS 分批扫描 · Flask 本地演练

备份程序分批扫描共享目录时，目录可能在两页之间被改名、旧名被新文件占用。
本项目用一个 Flask 网页 + JSON API，把 NFSv3 `READDIRPLUS` / `LOOKUP` / `READ`
的关键语义做成可复现的本地演练：

- 样例目录固定为 **`a`、`b`、`c`、`d`** 四个文件，网页按**文件名字典序**、
  **每页 2 条**列出文件名与不透明句柄（fileid = inode，fh 编码 dev+ino）；
- 分页严格使用**成对的 `cookie` 与 `cookieverf`** 续读（首页 cookie=0 + 零 verifier）；
- 网页可执行 `b → 0-b` 改名、在旧名 `b` 上新建不同正文的文件；
- 随后用旧游标续读，可观察到两种 NFS 语义分支：
  - **strict（严格代际，默认）**：cookieverf 绑定目录代际，目录一变，旧成对游标
    返回 **`NFS3ERR_BAD_COOKIE`（10003）**，客户端必须从 cookie=0 重扫，
    新顺序为 `[0-b, a, b, c, d]`（3 页）；
  - **snapshot（快照一致）**：首次扫描冻结整版目录，旧 cookie+verifier 继续取
    同一版原列表，第二页返回 `[c, d]` 并 EOF，完整扫描仍是 `[a, b, c, d]`；
- 无论哪种策略，凭首页捕获的 **b 旧句柄 READ** 都解析到改名后的 `0-b`，
  读到改名前的原始正文；新建的 `b` 是全新 inode / 全新句柄 / 新正文。

## 符号链接（NF3LNK）与旧卷升级语义

在上述场景之外，本演练还实现了备份程序复制共享目录时必须处理的两类语义：

- **相对符号链接（真实 `os.symlink`，目标只允许同目录单段文件名）**：
  - 在原演练页用「建相对符号链接 SYMLINK」创建（如 `l -> c`），磁盘上就是真实相对软链；
  - `READDIRPLUS` 与 `LOOKUP` 一律用 **`lstat` 不跟随**枚举，把链接列为 **`NF3LNK`（type_code=5）**，
    返回**链接自己的**句柄（链接自身 inode，与目标 inode 不同）；
  - 凭该句柄调 **`READLINK`** 取回链接保存的**原目标名字符串**（如 `c`）；
    对链接句柄发普通 **`READ` 一律拒绝**，返回 `NFS3ERR_INVAL(22)`，不做隐式跟随；
  - 目标改名（`c -> c-gone`）使链接成为**断链**后：目录列表与 `LOOKUP` **仍能找到**这个断链
    （带 `dangling=true` 标记），`READLINK` **仍逐字返回原目标名 `c`**（`os.readlink` 不依赖目标存在），
    普通 `READ` 仍被拒绝；目标文件自身的旧句柄仍可 `READ`（解析到新名 `c-gone`）。
- **沿用含相对链接的旧卷升级（meta schema v1 → v2）**：
  - v1 旧卷 `meta.json` 只有 `{"dir_version": N}`，枚举用 `stat` **跟随**链接（断链条目被跳过）；
    v2 带 `"schema": 2`，枚举改用 `lstat`（断链也列出）。启动自动检测 v1 并升级，或用
    `POST /api/admin/simulate-legacy-volume` 在不重启的情况下走**同一套升级代码路径**；
  - 升级时先按 v1 算法把“升级前目录项表示”冻结到 `state/legacy_generations.json`，再把代际 +1；
  - **普通文件的旧句柄编码（dev+ino）未变，升级后仍可 `READ`**；
  - 持有升级前 strict `cookieverf` 的续读二选一（环境变量 `NFS_LEGACY_CURSOR_MODE`，
    也可在请求里用 `legacy_mode` 逐次覆盖）：
    - `legacy`（默认）：按冻结的升级前表示把该次扫描续完，**同一次成功扫描所有页的
      `representation` 恒为 `v1-stat-follow`**（满足“同一次成功扫描须使用同一种表示”）；
    - `bad_cookie`：直接返回 `NFS3ERR_BAD_COOKIE(10003)`，要求客户端重扫；
  - 升级后 `cookie=0` 全新扫描使用 `v2-lstat` 表示，断链链接重新出现在列表中。

> 这是**语义演练台**，不是真正的 NFS 服务器（不监听 2049、无 RPC/XDR）。
> 实现细节与边界见 [`docs/实现说明.md`](docs/实现说明.md)；
> 双策略端到端实测记录（含完整报文、列表、正文与断言）见
> [`docs/实测记录.md`](docs/实测记录.md)。

## 快速开始（Docker Compose，推荐交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 样例目录与游标状态保存在命名卷 `nfs-readdirplus-drill-data`（容器内 `/data`），
  首次启动由 `docker/entrypoint.sh` 把镜像内 `seed/` 的 a/b/c/d 播种到 `/data/export`；
- 网页默认策略为 `strict`（可在页面顶部切换为 `snapshot`）；
- 页面右侧「🎬 规定场景一键演练」提供 **按当前策略执行** 与 **双策略对照** 两个按钮，
  自动跑完题目规定的全部步骤并输出核对时间线；
- 停止：`docker compose down`（加 `-v` 可同时清除数据卷、恢复全新样例）。

容器内跑无头实测脚本（仅标准库）：

```bash
docker compose exec web python scripts/run_scenario.py \
  --base-url http://127.0.0.1:8000 \
  --out /data/实测记录-in-container.md
```

宿主机跑（需要先 `docker compose up`，宿主机有 Python 3 即可，脚本零第三方依赖）：

```bash
python3 scripts/run_scenario.py
# 默认连接 http://127.0.0.1:8000，报告写到 docs/实测记录.md
```

脚本退出码 0 表示两轮全部断言通过；它会重置样例并依次执行：
首页 → 读 b 旧句柄/原文 → 改名 → 新建 b → 句柄对照 → 旧游标续读
（BAD_COOKIE+重扫 / 快照续完）→ 逐句柄读取最终全部正文。

符号链接断链与旧卷升级的专项实测（27 项断言）：

```bash
python3 scripts/run_symlink_scenario.py            # 直连本地服务
# 容器内：
docker compose exec web python scripts/run_symlink_scenario.py \
  --base-url http://127.0.0.1:8000 --out /data/符号链接与旧卷升级实测.md
```

## 不用 Docker，本地直接运行

```bash
pip install -r requirements.txt          # 或 pip install flask gunicorn
python wsgi.py                            # 默认 127.0.0.1:8000
# 然后另开终端：
python3 scripts/run_scenario.py
```

可用环境变量覆盖路径与端口：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `NFS_EXPORT_DIR` | `<repo>/.runtime/export` | 演练用真实导出目录（a/b/c/d 与符号链接所在） |
| `NFS_STATE_DIR` | `<repo>/.runtime/state` | `meta.json`（schema+目录代际）、`legacy_generations.json` 与 `events.jsonl` |
| `NFS_SEED_DIR` | `<repo>/seed` | 重置/首启播种来源 |
| `NFS_SCAN_POLICY` | `strict` | 网页首次扫描默认策略 |
| `NFS_PAGE_SIZE` | `2` | 默认每页条数 |
| `NFS_LEGACY_CURSOR_MODE` | `legacy` | 旧卷升级后旧 strict verifier 的处理：`legacy`（按升级前冻结表示续完）或 `bad_cookie`（直接 10003） |
| `NFS_HOST` / `NFS_PORT` | `127.0.0.1` / `8000` | 监听地址（容器内由 compose 设为 `0.0.0.0:8000`） |

## 网页使用指引

1. 顶部选择游标策略（严格代际 / 快照一致），每页条数保持 **2**；
2. 点 **「▶ 开始 / 回到首页」**：表格出现 `a、b`，游标栏显示本次 `cookie=0`
   与返回的 16 位十六进制 `cookieverf`，下方可查看完整 RPC 请求/响应 JSON；
3. 点 **「下一页 →」**：用 `next_cookie=2` + 同一 verifier 续出 `c、d`，显示 EOF；
   「← 上一页」会用原成对游标重放该页；
4. 右侧表单执行 **b → 0-b** 改名、**新建 b**（正文已预填新内容）；
5. 回到扫描区点「开始」重扫，或直接点「下一页」用**旧游标**续读，观察
   BAD_COOKIE 红行 / 快照第二页；
6. 表格每行「读正文」或在③区粘贴句柄点 READ，验证旧句柄解析到 `0-b` 且为原文；
7. 右侧「建相对符号链接」可创建 `l -> c` 这类同目录相对软链；表格中链接显示
   `NF3LNK` 徽章并提供 **READLINK** 按钮（普通 READ 对链接返回 NFS3ERR_INVAL）；
8. 「🔗 符号链接 / 旧卷升级专项」提供两个一键按钮：
   **断链读回演练**（建链→READLINK→目标改名→断链后列表/LOOKUP/READLINK 复核）与
   **旧卷升级 · 游标续读**（模拟 v1→v2 升级，核对旧句柄 READ、legacy 续完与 BAD_COOKIE 两种分支）；
9. ④区实时显示当前目录项（含类型、链接目标与断链标记）、冻结快照、旧卷遗留代际表与事件流。

## 主要 HTTP API

| 方法/路径 | 对应 NFS 过程 | 说明 |
| --- | --- | --- |
| `POST /api/nfs/readdirplus` | READDIRPLUS(18) | 入参 `{cookie, cookieverf, page_size, policy, dir_fh, legacy_mode?}`；返回 `status/status_name/cookieverf/entries/eof/next_cookie/representation`；NFS 级错误（如 10003）HTTP 仍为 200，体现在 `status` |
| `POST /api/nfs/lookup` | LOOKUP(3) | `{name}` → 当前名字的 `{fileid, fh, attributes}`；符号链接返回 NF3LNK 与链接自身句柄，断链也能找到 |
| `POST /api/nfs/read` | READ(6) | `{fh, offset?, count?}` → `resolved_name/text_utf8/data_b64/size/eof`；对 NF3LNK 句柄返回 `NFS3ERR_INVAL(22)` |
| `POST /api/nfs/readlink` | READLINK(5) | `{fh}` 或 `{name}` → `link_target/target_exists/dangling`；断链后仍返回创建时的原目标名 |
| `POST /api/ops/symlink` | SYMLINK(9) | `{name, target}` 创建指向同目录文件名的相对符号链接；重名 409 / NFS3ERR_EXIST，非法目标 400 |
| `POST /api/ops/rename` | RENAME | `{src,dst,overwrite?}`，返回 `handle_unchanged`；对符号链接改名的是链接本身（含断链） |
| `POST /api/ops/create` | CREATE（O_EXCL） | `{name,content}`，重名返回 409 / NFS3ERR_EXIST |
| `POST /api/ops/write` | WRITE | 覆盖已存在普通文件（同 inode，不动目录代际）；拒绝直接写符号链接 |
| `POST /api/admin/simulate-legacy-volume` | —（演练辅助） | 把当前卷伪装为 v1 旧卷并就地执行 v1→v2 升级（与真实重启同一代码路径，无需重启进程） |
| `POST /api/reset` | — | 清空导出目录并重新播种 a/b/c/d，清空快照与遗留代际，代际单调递增 |
| `GET /api/state` | — | 当前目录项（含链接目标/断链标记）、代际、verifier、快照、遗留代际表、事件流 |
| `GET /api/config` / `/api/health` | — | 场景常量、配置（含 `meta_schema/legacy_cursor_mode`）与健康检查 |

## 仓库结构

```
.
├── app/
│   ├── __init__.py        # Flask 工厂 + 环境变量配置
│   ├── nfs_sim.py         # 核心引擎：cookie/verifier/代际/快照/句柄/inode/符号链接/旧卷升级
│   ├── server.py          # HTTP 路由（NFS 过程 JSON 信封 + 变更操作 + 升级演练）
│   ├── templates/index.html
│   └── static/app.js, style.css
├── seed/                  # a b c d 四个样例文件（重置/容器首启播种源）
├── scripts/run_scenario.py# 零依赖无头双策略实测 + 生成 docs/实测记录.md
├── scripts/run_symlink_scenario.py # 符号链接断链 + 旧卷升级游标续读专项实测（27 项断言）
├── docker/entrypoint.sh   # 容器播种 + 启动 gunicorn
├── Dockerfile             # python:3.12-slim + gunicorn 单 worker/gthread
├── docker-compose.yml     # 端口 8000 + 命名卷 /data + 健康检查
├── requirements.txt
├── docs/实现说明.md        # 实现、语义映射、核对结果、待补项
├── docs/实测记录.md        # 由 scripts/run_scenario.py 生成的实测记录
└── docs/符号链接与旧卷升级实测.md  # 由 scripts/run_symlink_scenario.py 生成
```

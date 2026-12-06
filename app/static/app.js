/* NFSv3 READDIRPLUS 演练台前端（零依赖原生 JS） */
"use strict";

const CFG = JSON.parse(document.getElementById("boot-config").textContent);
const SC = CFG.scenario;

const $ = (id) => document.getElementById(id);

const scan = { history: [], viewIndex: -1 };
let pollTimer = null;

/* ------------------------------------------------------------- utilities */
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

let toastTimer = null;
function toast(msg, kind = "") {
  const t = document.createElement("div");
  t.className = `toast ${kind}`;
  t.textContent = msg;
  document.body.appendChild(t);
  requestAnimationFrame(() => t.classList.add("show"));
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.classList.remove("show"); setTimeout(() => t.remove(), 300); }, 3200);
}

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  let data = null;
  try { data = await resp.json(); } catch (_) { /* non-json */ }
  if (!resp.ok) {
    throw new Error(data?.error || `HTTP ${resp.status} ${resp.statusText}`);
  }
  return data;
}

async function rpcReadDirPlus(payload) {
  return api("/api/nfs/readdirplus", { method: "POST", body: payload });
}
async function rpcRead(fh) {
  return api("/api/nfs/read", { method: "POST", body: { fh } });
}
async function rpcReadlink(fh, name) {
  return api("/api/nfs/readlink", { method: "POST", body: { fh, name } });
}
async function rpcLookup(name) {
  return api("/api/nfs/lookup", { method: "POST", body: { name } });
}
function isLnkEntry(e) {
  return e?.attributes?.type === "NF3LNK" || e?.attributes?.type_code === 5;
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("句柄 hex 已复制", "ok");
  } catch (_) {
    const ta = document.createElement("textarea");
    ta.value = text; document.body.appendChild(ta); ta.select();
    document.execCommand("copy"); ta.remove();
    toast("句柄 hex 已复制（降级方式）", "ok");
  }
}

function currentPolicy() {
  return document.querySelector('input[name="policy"]:checked')?.value || CFG.default_policy;
}
function currentPageSize() { return parseInt($("page-size").value, 10) || 2; }

/* ------------------------------------------------------------- scan panel */
function renderRaw(req, res) {
  $("raw-request").textContent = JSON.stringify(req, null, 2);
  $("raw-response").textContent = JSON.stringify(res, null, 2);
}

function renderCursor(req, res) {
  $("cur-cookie").textContent = String(req.cookie ?? 0);
  $("cur-verf").textContent = res?.cookieverf || "（零 verifier，首页）";
  $("cur-mode").textContent = res?.verifier_mode
    ? `${res.verifier_mode}${res.verifier_mode === "snapshot" ? ` #${res.snapshot_seq}` : ""}`
    : (res?.status_name || "—");
  $("cur-version").textContent = res?.dir_version != null ? `gen=${res.dir_version}` : "—";
}

function renderEntriesTable(res) {
  const tbody = $("entries-body");
  tbody.innerHTML = "";
  if (!res || res.ok === false) {
    const tr = document.createElement("tr");
    tr.className = "row-bad-cookie";
    tr.innerHTML = `<td colspan="7">
      <strong style="color:var(--bad)">${esc(res?.status_name || "NFS 错误")}（status=${esc(res?.status)}）</strong><br>
      ${esc(res?.error || "请求失败")}<br>
      <span class="hint">${esc(res?.next_action || "请从 cookie=0 重新扫描")}</span>
    </td>`;
    tbody.appendChild(tr);
    return;
  }
  if (!res.entries || res.entries.length === 0) {
    tbody.innerHTML = `<tr class="placeholder"><td colspan="7">本页没有条目（eof=${res.eof}）。</td></tr>`;
    return;
  }
  for (const e of res.entries) {
    const tr = document.createElement("tr");
    const shortFh = e.fh.length > 20 ? `${e.fh.slice(0, 12)}…${e.fh.slice(-8)}` : e.fh;
    const lnk = isLnkEntry(e);
    const dangling = lnk && e.dangling === true;
    const typeBadge = lnk
      ? `<span class="type-badge lnk ${dangling ? "dangling" : ""}">NF3LNK${dangling ? "<br>断链" : ""}</span>`
      : `<span class="type-badge reg">${esc(e.attributes.type)}</span>`;
    const opBtn = lnk
      ? `<button class="btn small warn readlink-fh" data-fh="${esc(e.fh)}" data-name="${esc(e.name)}">READLINK</button>`
      : `<button class="btn small primary read-fh" data-fh="${esc(e.fh)}" data-name="${esc(e.name)}">读正文</button>`;
    const sizeCell = lnk
      ? `→ ${esc(e.link_target ?? "?")}${dangling ? ` <span class="dangling-tag">目标不存在</span>` : ""}`
      : `${esc(e.attributes.size)} B`;
    tr.innerHTML = `
      <td><span class="cookie-badge">${esc(e.cookie)}</span></td>
      <td class="name-cell ${dangling ? "name-dangling" : ""}">${esc(e.name)}</td>
      <td>${typeBadge}</td>
      <td>${esc(e.fileid)}</td>
      <td><span class="fh-cell" title="${esc(e.fh)}">${esc(shortFh)}</span>
          <button class="btn ghost small copy-fh" data-fh="${esc(e.fh)}">复制</button></td>
      <td class="link-size-cell">${sizeCell}</td>
      <td>${opBtn}</td>`;
    tbody.appendChild(tr);
  }
  tbody.querySelectorAll(".read-fh").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("read-fh").value = btn.dataset.fh;
      readHandle(btn.dataset.fh);
    });
  });
  tbody.querySelectorAll(".readlink-fh").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("read-fh").value = btn.dataset.fh;
      readlinkHandle(btn.dataset.fh, btn.dataset.name);
    });
  });
  tbody.querySelectorAll(".copy-fh").forEach((btn) => {
    btn.addEventListener("click", () => copyText(btn.dataset.fh));
  });
}

function renderScanView() {
  const item = scan.history[scan.viewIndex];
  if (!item) {
    $("page-indicator").textContent = "尚未扫描";
    $("btn-prev").disabled = true;
    $("btn-next").disabled = true;
    return;
  }
  const { req, res } = item;
  renderCursor(req, res);
  renderEntriesTable(res);
  renderRaw(req, res);
  const totalPagesHint = res.ok && res.total_in_version != null
    ? `版本内共 ${res.total_in_version} 条` : "";
  if (res.ok === false) {
    $("page-indicator").textContent = `第 ${scan.viewIndex + 1} 次请求 · ${res.status_name} —— 需重扫`;
  } else {
    const pageNo = scan.viewIndex + 1;
    const tail = res.eof
      ? "EOF（列表结束）"
      : `下一页 cookie=${res.next_cookie}`;
    $("page-indicator").textContent = `第 ${pageNo} 页 · 本页 ${res.returned} 条 · ${totalPagesHint} · ${tail}`;
  }
  $("btn-prev").disabled = scan.viewIndex <= 0;
  $("btn-next").disabled = !(res.ok && !res.eof);
}

async function startScan() {
  const req = { cookie: 0, cookieverf: "", page_size: currentPageSize(), policy: currentPolicy() };
  const res = await rpcReadDirPlus(req);
  scan.history = [{ req, res }];
  scan.viewIndex = 0;
  renderScanView();
  return res;
}

async function nextPage() {
  const cur = scan.history[scan.viewIndex];
  if (!cur || cur.res.ok === false || cur.res.eof) return;
  const req = {
    cookie: cur.res.next_cookie,
    cookieverf: cur.res.cookieverf,
    page_size: currentPageSize(),
  };
  const res = await rpcReadDirPlus(req);
  scan.history.push({ req, res });
  scan.viewIndex = scan.history.length - 1;
  renderScanView();
  if (res.ok === false && res.status === 10003) {
    toast("旧游标被拒：NFS3ERR_BAD_COOKIE，请点「开始 / 回到首页」重扫", "err");
  }
}

async function prevPage() {
  if (scan.viewIndex <= 0) return;
  scan.viewIndex -= 1;
  const item = scan.history[scan.viewIndex];
  // 用原成对游标重新发一次请求（幂等），刷新原始报文
  try {
    const res = await rpcReadDirPlus(item.req);
    scan.history[scan.viewIndex] = { req: item.req, res };
  } catch (e) { /* 保留缓存渲染 */ }
  renderScanView();
}

/* ------------------------------------------------------------- reader */
async function readHandle(fh) {
  const box = $("reader-result");
  box.innerHTML = `<p class="hint">正在 READ ${esc(fh.slice(0, 24))}…</p>`;
  try {
    const res = await rpcRead(fh);
    if (res.ok === false) {
      box.innerHTML = `<div class="error-box">${esc(res.status_name)}（${esc(res.status)}）<br>${esc(res.error)}</div>`;
      return;
    }
    const content = res.text_utf8 != null ? res.text_utf8 : `（非 UTF-8 数据，${res.bytes_read} 字节，base64 已在 API 响应中）`;
    box.innerHTML = `
      <div class="reader-meta">
        <span class="chip">解析到当前名: ${esc(res.resolved_name)}</span>
        <span class="chip">fileid/inode: ${esc(res.fileid)}</span>
        <span class="chip">size: ${esc(res.size)} B</span>
        <span class="chip">eof: ${esc(res.eof)}</span>
        <button class="btn ghost small" id="reader-copy-fh">复制句柄</button>
      </div>
      <pre class="content">${esc(content)}</pre>`;
    $("reader-copy-fh").addEventListener("click", () => copyText(fh));
  } catch (e) {
    box.innerHTML = `<div class="error-box">READ 失败：${esc(e.message)}</div>`;
  }
}

async function readlinkHandle(fh, name) {
  const box = $("reader-result");
  box.innerHTML = `<p class="hint">正在 READLINK ${esc((fh || "").slice(0, 24))}…</p>`;
  try {
    const res = await rpcReadlink(fh || undefined, name || undefined);
    if (res.ok === false) {
      box.innerHTML = `<div class="error-box">${esc(res.status_name)}（${esc(res.status)}）<br>${esc(res.error)}</div>`;
      return;
    }
    box.innerHTML = `
      <div class="reader-meta">
        <span class="chip">READLINK 名字: ${esc(res.name)}</span>
        <span class="chip">fileid/inode: ${esc(res.entry.fileid)}</span>
        <span class="chip ${res.dangling ? "chip-danger" : ""}">${res.dangling ? "断链（目标不存在）" : "目标存在"}</span>
        <button class="btn ghost small" id="reader-copy-fh">复制句柄</button>
      </div>
      <pre class="content link-content">链接保存的原目标名：${esc(res.link_target)}</pre>
      <p class="hint">${esc(res.note)}</p>`;
    $("reader-copy-fh").addEventListener("click", () => copyText(fh));
  } catch (e) {
    box.innerHTML = `<div class="error-box">READLINK 失败：${esc(e.message)}</div>`;
  }
}

/* ------------------------------------------------------------- state panel */
async function refreshState() {
  try {
    const s = await api("/api/state");
    const badge = $("health-badge");
    badge.className = "health ok";
    $("health-text").textContent = `服务正常 · 目录代际 ${s.dir_version} · ${s.entries.length} 个目录项`;

    const live = $("live-body");
    live.innerHTML = "";
    for (const e of s.entries) {
      const tr = document.createElement("tr");
      const lnk = isLnkEntry(e);
      const dangling = lnk && e.dangling === true;
      const typeCell = lnk
        ? `<span class="type-badge lnk ${dangling ? "dangling" : ""}">NF3LNK${dangling ? "<br>断链" : ""}</span>`
        : `<span class="type-badge reg">${esc(e.attributes.type)}</span>`;
      const targetCell = lnk
        ? `→ ${esc(e.link_target ?? "?")}${dangling ? ` <span class="dangling-tag">缺失</span>` : ""}`
        : `${esc(e.attributes.size)} B`;
      tr.innerHTML = `<td class="${dangling ? "name-dangling" : ""}">${esc(e.name)}</td><td>${typeCell}</td>
        <td>${esc(e.fileid)}</td>
        <td><span class="cookie-badge">${esc(e.cookie ?? "—")}</span></td><td>${targetCell}</td>`;
      live.appendChild(tr);
    }

    const snap = $("snap-list");
    const snapItems = s.snapshots || [];
    const legacyItems = s.legacy_generations || [];
    if (!snapItems.length && !legacyItems.length) {
      snap.innerHTML = `<p class="hint">暂无快照（选择「快照一致扫描」并开始后出现；旧卷升级后这里会出现遗留代际冻结表）。</p>`;
    } else {
      snap.innerHTML = "";
      for (const lg of legacyItems.slice(0, 8)) {
        const div = document.createElement("div");
        div.className = "snap-item legacy";
        div.innerHTML = `<strong>旧卷遗留代际 gen=${esc(lg.gen)}</strong> <span class="tl-tag">${esc(lg.verifier)}</span>
          <div class="hint">${esc(lg.created_at)} · 表示 <code>${esc(lg.representation)}</code> · 冻结 ${lg.count} 条：${esc(lg.names.join(", "))}${
            lg.omitted && lg.omitted.length ? `；v1 跳过断链：${esc(lg.omitted.join(", "))}` : ""}</div>`;
        snap.appendChild(div);
      }
      for (const sn of snapItems.slice(0, 8)) {
        const div = document.createElement("div");
        div.className = "snap-item";
        div.innerHTML = `<strong>快照 #${sn.seq}</strong> <span class="tl-tag">${esc(sn.verifier)}</span>
          <div class="hint">${esc(sn.created_at)} · 创建于 gen=${sn.dir_version_at_create} · 表示 ${esc(sn.representation || "v2-lstat")} · 冻结 ${sn.count} 条：${esc(sn.names.join(", "))}</div>`;
        snap.appendChild(div);
      }
    }

    const ev = $("event-list");
    ev.innerHTML = "";
    for (const e of [...s.events].reverse().slice(0, 40)) {
      const li = document.createElement("li");
      li.className = `kind-${esc(e.kind)}`;
      li.innerHTML = `<span class="ev-ts">${esc(e.ts.slice(11, 19))}</span>${esc(e.message)}`;
      ev.appendChild(li);
    }
  } catch (e) {
    $("health-badge").className = "health bad";
    $("health-text").textContent = `连接失败：${e.message}`;
  }
}

/* ------------------------------------------------------------- timeline */
function addTlStep(tl, title, kind = "info", body = "", payload = null) {
  const div = document.createElement("div");
  div.className = `tl-step ${kind}`;
  const titleEl = document.createElement("div");
  titleEl.className = "tl-title";
  titleEl.textContent = title;
  div.appendChild(titleEl);
  if (body) {
    const b = document.createElement("div");
    b.className = "tl-body";
    b.textContent = body;
    div.appendChild(b);
  }
  if (payload != null) {
    const pre = document.createElement("pre");
    pre.textContent = typeof payload === "string" ? payload : JSON.stringify(payload, null, 2);
    div.appendChild(pre);
  }
  tl.appendChild(div);
  tl.scrollTop = tl.scrollHeight;
  return div;
}

function addConclusion(tl, pass, text) {
  const div = document.createElement("div");
  div.className = `tl-conclusion ${pass ? "pass" : "fail"}`;
  div.textContent = `${pass ? "✅ 核对通过" : "❌ 核对失败"}：${text}`;
  tl.appendChild(div);
  tl.scrollTop = tl.scrollHeight;
}

function setScenarioButtonsBusy(busy) {
  $("btn-run-selected").disabled = busy;
  $("btn-run-dual").disabled = busy;
  $("btn-run-selected").textContent = busy ? "执行中…" : "按当前策略执行";
}

async function freshFullScan(policy) {
  const pages = [];
  const reqs = [];
  let cookie = 0;
  let verf = "";
  for (let i = 0; i < 20; i++) {
    const req = { cookie, cookieverf: verf, page_size: 2, policy: i === 0 ? policy : undefined };
    const res = await rpcReadDirPlus(req);
    reqs.push(req);
    if (res.ok === false) { pages.push(res); break; }
    pages.push(res);
    if (res.eof) break;
    cookie = res.next_cookie;
    verf = res.cookieverf;
  }
  return { pages, reqs, names: pages.filter((p) => p.ok).flatMap((p) => p.entries.map((e) => e.name)) };
}

async function runOneRound(policy, tl) {
  const checks = [];
  const check = (name, ok, detail) => { checks.push({ name, ok, detail }); };

  addTlStep(tl, `■ 第一轮 / 策略=${policy}：重置并准备 a/b/c/d`, "info", `标准场景：${SC.files.join(", ")}，每页 ${SC.page_size} 条`);
  const resetRes = await api("/api/reset", { method: "POST", body: {} });
  addTlStep(tl, "步骤 0 · POST /api/reset", "ok",
    `已播种 ${resetRes.seeded.join(", ")}；dir_version=${resetRes.dir_version}；旧快照已清空`);
  await sleep(80);

  // 1) 首页
  const p1Req = { cookie: 0, cookieverf: "", page_size: SC.page_size, policy };
  const p1 = await rpcReadDirPlus(p1Req);
  scan.history = [{ req: p1Req, res: p1 }]; scan.viewIndex = 0; renderScanView();
  const page1Names = (p1.entries || []).map((e) => e.name);
  check("首页返回 [a, b]", p1.ok && page1Names.join(",") === "a,b", `实际：[${page1Names.join(", ")}]，verf=${p1.cookieverf}`);
  addTlStep(tl, "步骤 1 · 读首页 READDIRPLUS(cookie=0)", p1.ok ? "ok" : "bad",
    `条目 [${page1Names.join(", ")}]；next_cookie=${p1.next_cookie}；cookieverf=${p1.cookieverf}（${p1.verifier_mode}）；eof=${p1.eof}`,
    p1);
  const bOld = p1.entries.find((e) => e.name === SC.rename_src);
  const fhOld = bOld.fh;
  const oldRead = await rpcRead(fhOld);
  const oldText = oldRead.text_utf8 || "";
  check("旧 b 句柄可 READ 且含原始标记", oldRead.ok && oldText.includes(SC.old_b_marker),
    `fh=${fhOld.slice(0, 20)}… resolved=${oldRead.resolved_name}，含标记=${oldText.includes(SC.old_b_marker)}`);
  addTlStep(tl, "步骤 2 · 凭 b 旧句柄 READ（变异前）", "ok",
    `fileid=${oldRead.fileid}，${oldRead.size} 字节；正文首行：${oldText.split("\n")[0]}`);

  // 2) 改名
  const ren = await api("/api/ops/rename", { method: "POST", body: { src: SC.rename_src, dst: SC.rename_dst } });
  check("rename 后句柄不变", ren.ok && ren.handle_unchanged === true,
    `${SC.rename_src} -> ${SC.rename_dst}；handle_unchanged=${ren.handle_unchanged}；dir_version=${ren.dir_version}`);
  addTlStep(tl, `步骤 3 · RENAME ${SC.rename_src} -> ${SC.rename_dst}`, "warn",
    `inode/fileid=${ren.dst_entry.fileid} 不变，句柄 ${ren.handle_after_rename.slice(0, 20)}… 与旧句柄相同；目录代际 -> ${ren.dir_version}`);

  // 3) 新建 b
  const cre = await api("/api/ops/create", { method: "POST", body: { name: SC.recreate_name, content: SC.new_b_content } });
  check("新建 b 成功（O_EXCL）", cre.ok && cre.entry.name === "b",
    `新 b fileid=${cre.entry.fileid}，fh=${cre.entry.fh.slice(0, 20)}…，${cre.entry.attributes.size} 字节`);
  addTlStep(tl, `步骤 4 · CREATE 新 ${SC.recreate_name}（不同正文）`, "warn",
    `新 inode=${cre.entry.fileid}；内容标记 ${SC.new_b_marker}`);

  // 4) 句柄对照
  const readOldAfter = await rpcRead(fhOld);
  const lookup0b = await rpcLookup(SC.rename_dst);
  const lookupB = await rpcLookup(SC.recreate_name);
  const readNewB = await rpcRead(lookupB.entry.fh);
  const oldKept = readOldAfter.ok && readOldAfter.resolved_name === SC.rename_dst && readOldAfter.text_utf8 === oldText;
  check("旧句柄读到原文件（现名 0-b，正文逐字不变）", oldKept,
    `resolved=${readOldAfter.resolved_name}；正文与变异前完全一致=${readOldAfter.text_utf8 === oldText}`);
  check("0-b 的句柄 == b 旧句柄", lookup0b.ok && lookup0b.entry.fh === fhOld,
    `lookup(${SC.rename_dst}).fh == 首页 b.fh`);
  check("新 b 的句柄 != 旧 b 句柄", lookupB.ok && lookupB.entry.fh !== fhOld,
    `新 b fh=${lookupB.entry.fh.slice(0, 20)}… vs 旧 fh=${fhOld.slice(0, 20)}…`);
  check("新 b 正文是新内容标记", readNewB.ok && (readNewB.text_utf8 || "").includes(SC.new_b_marker),
    `新 b 正文首行：${(readNewB.text_utf8 || "").split("\n")[0]}`);
  addTlStep(tl, "步骤 5 · 打开 b 的旧句柄 + 对照新 b / 0-b", oldKept ? "ok" : "bad",
    `旧句柄 READ -> 当前名「${readOldAfter.resolved_name}」，正文仍是 ${SC.old_b_marker}\n` +
    `lookup(0-b) 句柄 == 旧句柄；lookup(b) 是新 inode ${lookupB.entry.fileid}，正文含 ${SC.new_b_marker}`,
    { old_handle_read: readOldAfter, lookup_0b: lookup0b, lookup_new_b: lookupB, read_new_b: readNewB });

  // 5) 旧游标续读（关键分叉）
  const contReq = { cookie: p1.next_cookie, cookieverf: p1.cookieverf, page_size: SC.page_size };
  const cont = await rpcReadDirPlus(contReq);
  let rescanHappened = false;
  let cursorPathNames = null; // 走旧游标路径得到的完整列表
  let rescanNames = null;

  if (policy === "strict") {
    const bad = cont.ok === false && cont.status === 10003;
    check("旧 cookie+verf 续读返回 NFS3ERR_BAD_COOKIE(10003)", bad,
      cont.ok ? `意外成功：[${(cont.entries||[]).map(e=>e.name).join(",")}]` : `${cont.status_name}：${cont.error}`);
    addTlStep(tl, "步骤 6 · 用旧成对游标续读（cookie=2 + 旧 verifier）", bad ? "bad" : "warn",
      bad ? `收到 ${cont.status_name}（${cont.status}）：${cont.error}` : "未返回 BAD_COOKIE",
      cont);
    if (bad) {
      rescanHappened = true;
      const fresh = await freshFullScan("strict");
      rescanNames = fresh.names;
      cursorPathNames = null; // 旧游标被拒，原列表未能续完
      scan.history = fresh.reqs.map((req, i) => ({ req, res: fresh.pages[i] }));
      scan.viewIndex = 0; renderScanView();
      const expected = ["0-b", "a", "b", "c", "d"];
      check("重扫完整列表 == [0-b, a, b, c, d]（字典序，0-b 排最前）",
        JSON.stringify(rescanNames) === JSON.stringify(expected),
        `实际重扫列表：[${rescanNames.join(", ")}]`);
      addTlStep(tl, "步骤 7 · 客户端从 cookie=0 重扫并逐页读完", "info",
        `重扫共 ${fresh.pages.filter(p=>p.ok).length} 页，完整列表：[${rescanNames.join(", ")}]\n` +
        `首页即 [0-b, a]（改名后的 0-b 因 '0' < 'a' 排在最前），新 b 与 c、d 在后。`,
        fresh.pages);
    }
  } else {
    const okCont = cont.ok === true && cont.status === 0;
    const contNames = (cont.entries || []).map((e) => e.name);
    check("快照旧游标续读成功，返回原版第二页 [c, d] 且 eof=true",
      okCont && contNames.join(",") === "c,d" && cont.eof === true,
      `实际：[${contNames.join(", ")}] eof=${cont.eof} mode=${cont.verifier_mode}`);
    addTlStep(tl, "步骤 6 · 用旧成对游标续读快照（cookie=2 + 快照 verifier）", okCont ? "ok" : "bad",
      okCont ? `返回 [${contNames.join(", ")}]，eof=true；${cont.note}` : JSON.stringify(cont), cont);
    if (okCont) {
      scan.history.push({ req: contReq, res: cont });
      scan.viewIndex = scan.history.length - 1; renderScanView();
      cursorPathNames = [...page1Names, ...contNames];
      check("一次扫描完整取自同一版目录 == [a, b, c, d]",
        cursorPathNames.join(",") === "a,b,c,d", `旧游标拼出的完整列表：[${cursorPathNames.join(", ")}]`);
      const fresh = await freshFullScan("snapshot");
      rescanNames = fresh.names;
      check("变更后全新扫描反映新目录 == [0-b, a, b, c, d]",
        JSON.stringify(rescanNames) === JSON.stringify(["0-b", "a", "b", "c", "d"]),
        `新扫描列表：[${rescanNames.join(", ")}]`);
      addTlStep(tl, "步骤 7 · 另起全新快照扫描对照当前目录", "info",
        `新列表：[${rescanNames.join(", ")}]；旧快照 #${cont.snapshot_seq} 仍冻结 [a,b,c,d]。`,
        fresh.pages);
    }
  }

  const pass = checks.every((c) => c.ok);
  const summary = { policy, checks, pass, rescanHappened, cursorPathNames, rescanNames,
    oldText, newText: readNewB.text_utf8 || "", fhOld, fhNew: lookupB.entry?.fh };
  addConclusion(tl, pass,
    `策略 ${policy}：${rescanHappened ? "旧游标被拒 → 已重扫" : "旧游标继续原列表，未重扫"}；` +
    `关键核对 ${checks.filter((c) => c.ok).length}/${checks.length} 通过。`);
  return summary;
}

function renderDualConclusion(tl, r1, r2) {
  const allPass = r1.pass && r2.pass;
  const div = document.createElement("div");
  div.className = `tl-conclusion ${allPass ? "pass" : "fail"}`;
  div.innerHTML = "";
  div.textContent =
    `双策略对照完成：严格模式 ${r1.pass ? "✓" : "✗"}（${r1.rescanHappened ? "发生重扫，新列表 [" + r1.rescanNames.join(", ") + "]" : "未重扫"}）；` +
    `快照模式 ${r2.pass ? "✓" : "✗"}（旧游标续完原列表 [${(r2.cursorPathNames || []).join(", ")}]，未重扫；新扫描 [${r2.rescanNames.join(", ")}]）。` +
    `两种模式下旧 b 句柄都读到原始正文，新 b 都是新 inode。`;
  tl.appendChild(div);
}

/* --------------------------------------------- 专项 1：符号链接断链读回 */
async function runSymlinkScenario(tl) {
  const checks = [];
  const check = (name, ok, detail) => { checks.push({ name, ok, detail }); };
  const linkName = SC.link_name;       // l
  const target = SC.link_target;       // c
  const renamed = SC.link_target_renamed; // c-gone

  addTlStep(tl, "■ 符号链接断链读回演练：重置并准备 a/b/c/d", "info",
    `建相对链接 ${linkName} → ${target}，再把目标改名 ${renamed}，验证 NF3LNK / READLINK / 拒绝 READ`);
  const resetRes = await api("/api/reset", { method: "POST", body: {} });
  addTlStep(tl, "步骤 0 · 重置样例目录", "ok", `dir_version=${resetRes.dir_version}，播种 ${resetRes.seeded.join(", ")}`);

  // 1) 建链接
  const sl = await api("/api/ops/symlink", { method: "POST", body: { name: linkName, target } });
  check("SYMLINK 建相对链接成功，类型 NF3LNK",
    sl.ok && sl.entry.attributes.type === "NF3LNK",
    `name=${sl.name} target=${sl.link_target} fileid=${sl.entry?.fileid}`);
  addTlStep(tl, `步骤 1 · SYMLINK ${linkName} → ${target}`, "warn",
    `链接自身 inode=${sl.entry?.fileid}，fh=${(sl.entry?.fh || "").slice(0, 20)}…；${sl.message}`, sl);
  const linkFh = sl.entry.fh;

  // 2) READDIRPLUS：链接列为 NF3LNK，返回链接自己的句柄
  const ps2 = 2;
  const all = [];
  {
    let cookie = 0, verf = "";
    for (let i = 0; i < 20; i++) {
      const r = await rpcReadDirPlus({ cookie, cookieverf: verf, page_size: ps2, ...(i === 0 ? { policy: "strict" } : {}) });
      if (!r.ok) break;
      all.push(...r.entries);
      if (r.eof) break;
      cookie = r.next_cookie; verf = r.cookieverf;
    }
  }
  const listed = all.find((e) => e.name === linkName);
  check("READDIRPLUS 把链接列为 NF3LNK 且返回链接自己的句柄",
    !!listed && listed.attributes.type === "NF3LNK" && listed.fh === linkFh,
    listed ? `type=${listed.attributes.type} fh 一致=${listed.fh === linkFh}` : "目录列表未找到链接");

  // 3) LOOKUP：NF3LNK + 链接自身句柄
  const lk = await rpcLookup(linkName);
  check("LOOKUP 找到链接并返回 NF3LNK 与链接自身句柄",
    lk.ok && lk.entry.attributes.type === "NF3LNK" && lk.entry.fh === linkFh,
    `type=${lk.entry?.attributes?.type}`);
  addTlStep(tl, "步骤 2 · READDIRPLUS/LOOKUP 中的符号链接", lk.ok ? "ok" : "bad",
    `READDIRPLUS 与 LOOKUP 均报告 NF3LNK，句柄指向链接自身 inode（不跟随到 ${target}）`,
    { readdirplus_entry: listed, lookup_entry: lk.entry });

  // 4) READLINK：原目标名
  const rl1 = await rpcReadlink(linkFh);
  check("READLINK 凭链接句柄返回原目标名 " + target,
    rl1.ok && rl1.link_target === target && rl1.target_exists === true,
    `link_target=${rl1.link_target} target_exists=${rl1.target_exists}`);

  // 5) 普通 READ 拒绝
  const rd = await rpcRead(linkFh);
  check("普通 READ 作用于 NF3LNK 被拒绝（NFS3ERR_INVAL=22）",
    rd.ok === false && rd.status === 22,
    `status=${rd.status} ${rd.status_name}`);
  addTlStep(tl, "步骤 3 · READLINK 取目标名 + 普通 READ 被拒", "ok",
    `READLINK 返回「${rl1.link_target}」；READ 返回 ${rd.status_name}（${rd.status}）`,
    { readlink: rl1, read_rejected: rd });

  // 6) 目标改名 -> 断链
  const rn = await api("/api/ops/rename", { method: "POST", body: { src: target, dst: renamed } });
  check("目标改名成功（链接不动）", rn.ok && rn.handle_unchanged === true, `${target} -> ${renamed}`);

  // 7) 断链后：目录列表仍含链接
  const all2 = [];
  {
    let cookie = 0, verf = "";
    for (let i = 0; i < 20; i++) {
      const r = await rpcReadDirPlus({ cookie, cookieverf: verf, page_size: ps2, ...(i === 0 ? { policy: "strict" } : {}) });
      if (!r.ok) break;
      all2.push(...r.entries);
      if (r.eof) break;
      cookie = r.next_cookie; verf = r.cookieverf;
    }
  }
  const listed2 = all2.find((e) => e.name === linkName);
  check("断链后 READDIRPLUS 仍列出该链接（NF3LNK、断链标记）",
    !!listed2 && listed2.attributes.type === "NF3LNK" && listed2.dangling === true,
    listed2 ? `dangling=${listed2.dangling} target=${listed2.link_target}` : "未找到");

  // 8) 断链后 LOOKUP 仍能找到
  const lk2 = await rpcLookup(linkName);
  check("断链后 LOOKUP 仍找到链接且句柄不变",
    lk2.ok && lk2.entry.fh === linkFh && lk2.entry.attributes.type === "NF3LNK",
    `fh 一致=${lk2.entry?.fh === linkFh}`);

  // 9) 断链后 READLINK 仍返回原目标名
  const rl2 = await rpcReadlink(linkFh);
  check("断链后 READLINK 仍逐字返回原目标名 " + target,
    rl2.ok && rl2.link_target === target && rl2.dangling === true && rl2.target_exists === false,
    `link_target=${rl2.link_target} dangling=${rl2.dangling}`);

  // 10) 断链后普通 READ 仍拒绝
  const rd2 = await rpcRead(linkFh);
  check("断链后普通 READ 仍被拒绝（NFS3ERR_INVAL=22）",
    rd2.ok === false && rd2.status === 22, `status=${rd2.status}`);
  addTlStep(tl, `步骤 4 · 目标改名 ${target} → ${renamed} 后的断链行为`, "warn",
    `目录列表/LOOKUP 仍找到断链链接；READLINK 仍返回原目标名「${rl2.link_target}」；READ 仍被拒`,
    { after_rename: { entry: listed2, lookup: lk2.entry, readlink: rl2, read_rejected: rd2 } });

  // 11) 目标文件（现名 c-gone）自己的旧句柄仍可 READ（句柄语义正交）
  const cEntry = all.find((e) => e.name === target);
  const rdC = await rpcRead(cEntry.fh);
  check("目标文件改名后凭其自身旧句柄仍可 READ",
    rdC.ok && rdC.resolved_name === renamed && rdC.text_utf8 != null,
    `resolved=${rdC.resolved_name} bytes=${rdC.bytes_read}`);

  const pass = checks.every((c) => c.ok);
  addConclusion(tl, pass, `符号链接断链读回：${checks.filter((c) => c.ok).length}/${checks.length} 项核对通过。`);
  for (const c of checks) addTlStep(tl, `${c.ok ? "✓" : "✗"} ${c.name}`, c.ok ? "ok" : "bad", c.detail || "");
  return { pass, checks };
}

/* --------------------------------------------- 专项 2：旧卷升级 + 游标续读 */
async function runUpgradeScenario(tl) {
  const checks = [];
  const check = (name, ok, detail) => { checks.push({ name, ok, detail }); };
  const ps = SC.page_size;

  addTlStep(tl, "■ 旧卷升级 · 升级前游标续读演练", "info",
    "先在‘旧卷’上读首页拿到 strict 游标与普通文件句柄，再模拟 v1→v2 升级，验证旧句柄 READ 与旧游标两种续读语义");
  const resetRes = await api("/api/reset", { method: "POST", body: {} });
  addTlStep(tl, "步骤 0 · 重置样例目录", "ok", `dir_version=${resetRes.dir_version}`);

  // 1) 升级前首页（strict）
  const p1 = await rpcReadDirPlus({ cookie: 0, cookieverf: "", page_size: ps, policy: "strict" });
  check("升级前首页返回 [a, b]", (p1.entries || []).map((e) => e.name).join(",") === "a,b",
    `verifier=${p1.cookieverf} gen=${p1.dir_version}`);
  const oldVerf = p1.cookieverf;
  const oldGen = p1.dir_version;
  const aFh = p1.entries.find((e) => e.name === "a").fh;
  const aReadBefore = await rpcRead(aFh);
  addTlStep(tl, "步骤 1 · 升级前 strict 首页（拿到旧游标与 a 句柄）", "ok",
    `next_cookie=${p1.next_cookie}，cookieverf=${oldVerf}（gen=${oldGen}），a 句柄已记录`, p1);

  // 2) 模拟旧卷升级（同一套 v1→v2 代码路径，无需重启）
  const up = await api("/api/admin/simulate-legacy-volume", { method: "POST", body: {} });
  check("模拟旧卷升级：冻结 v1 表示并 bump 代际",
    up.ok && up.upgraded && up.legacy_gen === oldGen && up.new_gen === oldGen + 1,
    `legacy_gen=${up.legacy_gen} -> new_gen=${up.new_gen}，冻结 ${up.legacy_entries.length} 条`);
  addTlStep(tl, "步骤 2 · 模拟旧卷 meta v1 → v2 升级", "warn",
    `冻结升级前代际 ${up.legacy_gen} 的 v1 目录项表示（${up.legacy_entries.map((e) => e.name).join(", ")}），代际 -> ${up.new_gen}`, up);

  // 3) 普通文件旧句柄仍可 READ
  const aReadAfter = await rpcRead(aFh);
  check("升级后普通文件旧句柄仍可 READ 且正文不变",
    aReadAfter.ok && aReadAfter.resolved_name === "a" &&
    aReadAfter.text_utf8 === aReadBefore.text_utf8,
    `resolved=${aReadAfter.resolved_name}，正文一致=${aReadAfter.text_utf8 === aReadBefore.text_utf8}`);

  // 4) 旧游标 legacy 模式续完，且所有页同一表示
  const legacyPages = [];
  {
    let cookie = p1.next_cookie, verf = oldVerf;
    for (let i = 0; i < 20; i++) {
      const r = await rpcReadDirPlus({ cookie, cookieverf: verf, page_size: ps, legacy_mode: "legacy" });
      legacyPages.push(r);
      if (!r.ok || r.eof) break;
      cookie = r.next_cookie; verf = r.cookieverf;
    }
  }
  const reps = new Set(legacyPages.filter((r) => r.ok).map((r) => r.representation));
  const legacyNames = legacyPages.filter((r) => r.ok).flatMap((r) => r.entries.map((e) => e.name));
  check("legacy 模式：旧游标续完且同次扫描表示恒为 v1-stat-follow",
    legacyPages.every((r) => r.ok) && reps.size === 1 && reps.has("v1-stat-follow"),
    `续页=[${legacyNames.join(", ")}]，representations=[${[...reps].join(", ")}]`);
  check("legacy 模式续读返回升级前第二页 [c, d] 且 eof",
    legacyNames.join(",") === "c,d" && legacyPages[legacyPages.length - 1].eof === true,
    `实际 [${legacyNames.join(", ")}]`);
  addTlStep(tl, "步骤 3 · 旧 strict 游标 legacy 模式续读（按升级前表示续完）", "ok",
    `续页 [${legacyNames.join(", ")}]，verifier_mode=${legacyPages[0]?.verifier_mode}，所有页 representation=v1-stat-follow`, legacyPages);

  // 5) bad_cookie 模式：同一旧游标被拒绝
  const bc = await rpcReadDirPlus({
    cookie: p1.next_cookie, cookieverf: oldVerf, page_size: ps, legacy_mode: "bad_cookie",
  });
  check("bad_cookie 模式：同一旧游标返回 NFS3ERR_BAD_COOKIE(10003)",
    bc.ok === false && bc.status === 10003, `status=${bc.status} ${bc.status_name}`);
  addTlStep(tl, "步骤 4 · 同一旧游标 bad_cookie 模式续读", "bad",
    `${bc.status_name}（${bc.status}）：${bc.error}`, bc);

  // 6) 新 cookie=0 扫描使用 v2-lstat 表示
  const fresh = await rpcReadDirPlus({ cookie: 0, cookieverf: "", page_size: ps, policy: "strict" });
  check("升级后全新扫描使用 v2-lstat 表示且代际为新代际",
    fresh.ok && fresh.representation === "v2-lstat" && fresh.cookieverf === up.new_verifier,
    `representation=${fresh.representation} verifier=${fresh.cookieverf}`);

  const pass = checks.every((c) => c.ok);
  addConclusion(tl, pass, `旧卷升级游标续读：${checks.filter((c) => c.ok).length}/${checks.length} 项核对通过。`);
  for (const c of checks) addTlStep(tl, `${c.ok ? "✓" : "✗"} ${c.name}`, c.ok ? "ok" : "bad", c.detail || "");
  return { pass, checks };
}

/* ------------------------------------------------------------- wiring */
function init() {
  $("create-content").value = SC.new_b_content;
  $("write-content").value = "这是通过 WRITE 接口覆盖 a 的演示正文（inode 不变，目录代际不变）。\n";

  $("btn-start").addEventListener("click", async () => {
    try { await startScan(); toast("首页已加载：a、b（每页 2 条）", "ok"); }
    catch (e) { toast(e.message, "err"); }
  });
  $("btn-next").addEventListener("click", () => nextPage().catch((e) => toast(e.message, "err")));
  $("btn-prev").addEventListener("click", () => prevPage().catch((e) => toast(e.message, "err")));
  $("btn-reset-scan").addEventListener("click", () => {
    scan.history = []; scan.viewIndex = -1;
    $("entries-body").innerHTML = `<tr class="placeholder"><td colspan="7">游标显示已清空。点击「开始 / 回到首页」重新扫描。</td></tr>`;
    $("raw-request").textContent = "// 尚无请求";
    $("raw-response").textContent = "// 尚无响应";
    $("cur-cookie").textContent = "—"; $("cur-verf").textContent = "—";
    $("cur-mode").textContent = "—"; $("cur-version").textContent = "—";
    $("page-indicator").textContent = "尚未扫描";
    $("btn-prev").disabled = true; $("btn-next").disabled = true;
  });

  $("btn-read-fh").addEventListener("click", () => {
    const fh = $("read-fh").value.trim();
    if (!fh) return toast("请先填写或选择一个句柄", "err");
    readHandle(fh);
  });
  $("read-fh").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); $("btn-read-fh").click(); } });

  $("form-rename").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const r = await api("/api/ops/rename", { method: "POST", body: { src: $("rename-src").value, dst: $("rename-dst").value } });
      toast(r.message, "ok"); refreshState();
    } catch (err) { toast(err.message, "err"); }
  });
  $("form-create").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const r = await api("/api/ops/create", { method: "POST", body: { name: $("create-name").value, content: $("create-content").value } });
      toast(r.message, "ok"); refreshState();
    } catch (err) { toast(err.message, "err"); }
  });
  $("form-write").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const r = await api("/api/ops/write", { method: "POST", body: { name: $("write-name").value, content: $("write-content").value } });
      toast(r.message, "ok"); refreshState();
    } catch (err) { toast(err.message, "err"); }
  });
  $("form-symlink").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const r = await api("/api/ops/symlink", {
        method: "POST",
        body: { name: $("symlink-name").value, target: $("symlink-target").value },
      });
      toast(r.message, "ok"); refreshState();
    } catch (err) { toast(err.message, "err"); }
  });
  $("btn-readlink-fh").addEventListener("click", () => {
    const fh = $("read-fh").value.trim();
    if (!fh) return toast("请先填写或选择一个链接句柄", "err");
    readlinkHandle(fh);
  });
  $("btn-run-symlink").addEventListener("click", async () => {
    const tl = $("timeline");
    try {
      $("btn-run-symlink").disabled = true;
      await runSymlinkScenario(tl);
    } catch (e) { addTlStep(tl, "符号链接场景执行异常", "bad", e.stack || String(e)); }
    finally { $("btn-run-symlink").disabled = false; refreshState(); }
  });
  $("btn-run-upgrade").addEventListener("click", async () => {
    const tl = $("timeline");
    try {
      $("btn-run-upgrade").disabled = true;
      await runUpgradeScenario(tl);
    } catch (e) { addTlStep(tl, "旧卷升级场景执行异常", "bad", e.stack || String(e)); }
    finally { $("btn-run-upgrade").disabled = false; refreshState(); }
  });
  $("btn-reset").addEventListener("click", async () => {
    try {
      const r = await api("/api/reset", { method: "POST", body: {} });
      toast(r.message, "ok");
      scan.history = []; scan.viewIndex = -1; renderScanView();
      refreshState();
    } catch (err) { toast(err.message, "err"); }
  });
  $("btn-refresh-state").addEventListener("click", refreshState);

  $("btn-run-selected").addEventListener("click", async () => {
    const tl = $("timeline");
    try { setScenarioButtonsBusy(true); await runOneRound(currentPolicy(), tl); }
    catch (e) { addTlStep(tl, "场景执行异常", "bad", e.stack || String(e)); }
    finally { setScenarioButtonsBusy(false); refreshState(); }
  });
  $("btn-run-dual").addEventListener("click", async () => {
    const tl = $("timeline");
    tl.innerHTML = "";
    try {
      setScenarioButtonsBusy(true);
      const r1 = await runOneRound("strict", tl);
      await sleep(200);
      const r2 = await runOneRound("snapshot", tl);
      renderDualConclusion(tl, r1, r2);
    } catch (e) { addTlStep(tl, "双策略执行异常", "bad", e.stack || String(e)); }
    finally { setScenarioButtonsBusy(false); refreshState(); }
  });

  refreshState();
  pollTimer = setInterval(refreshState, 3000);
}

document.addEventListener("DOMContentLoaded", init);

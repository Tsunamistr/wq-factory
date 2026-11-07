/* WQ::FACTORY monitor — vanilla JS, no build step. */
(() => {
  "use strict";

  const bootNode = document.getElementById("boot");
  const boot = bootNode ? JSON.parse(bootNode.textContent) : {};
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  const state = {
    summary: boot.summary || null,
    timeseries: boot.timeseries || null,
    research: boot.research || null,
    superalpha: boot.superalpha || null,
    submission: boot.submission || null,
    health: boot.health || null,
    logs: boot.logs || null,
    logFilter: "all",
    logAuto: true,
    logsInitialized: false,
    zoom: 1.2,
    nextRefresh: Date.now() + 10000,
    hadError: false,
  };

  const STATUS_TONE = {
    SUCCEEDED: "good",
    ACTIVE: "good",
    READY: "good",
    PASS: "good",
    SUBMITTED: "good",
    SUBMITTING: "cyan",
    NEW: "cyan",
    QUEUED: "cyan",
    RUNNING: "cyan",
    WAITING_PLATFORM: "cyan",
    RETRY: "warn",
    CHECK: "warn",
    SIMULATED: "warn",
    DRY_RUN: "dim",
    UNSUBMITTED: "dim",
    PENDING: "dim",
    REJECTED: "bad",
    FAILED: "bad",
    DEAD_LETTER: "bad",
    CANCELLED: "bad",
    CHECK_FAILED: "bad",
    CRITICAL: "bad",
  };

  // ------------------------------------------------------------------ utils

  function esc(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function num(value, fallback = 0) {
    const n = Number(value);
    return Number.isFinite(n) ? n : fallback;
  }

  function fmt(value) {
    return num(value).toLocaleString("en-US");
  }

  function fmtFloat(value, digits = 2) {
    const n = Number(value);
    return Number.isFinite(n) ? n.toFixed(digits) : "--";
  }

  function pct(value) {
    const n = Number(value);
    return Number.isFinite(n) ? `${n.toFixed(1)}%` : "--";
  }

  function bytes(value) {
    const n = num(value);
    if (!n) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    const i = Math.min(units.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
    return `${(n / 1024 ** i).toFixed(i > 1 ? 1 : 0)} ${units[i]}`;
  }

  function duration(seconds) {
    if (seconds === null || seconds === undefined || Number.isNaN(Number(seconds))) return "--";
    const s = Math.max(0, Math.round(Number(seconds)));
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}m`;
    return `${Math.floor(s / 86400)}d ${String(Math.floor((s % 86400) / 3600)).padStart(2, "0")}h`;
  }

  function hhmmss(seconds) {
    const s = Math.max(0, Math.round(Number(seconds || 0)));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const sec = s % 60;
    return h > 0
      ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}`
      : `${m}:${String(sec).padStart(2, "0")}`;
  }

  function toneFor(status) {
    return STATUS_TONE[String(status || "").toUpperCase()] || "dim";
  }

  function badge(text, tone = toneFor(text)) {
    return `<span class="badge ${tone}">${esc(text || "?")}</span>`;
  }

  function bar(percent, tone = "") {
    const value = Math.max(0, Math.min(100, num(percent)));
    return `<span class="bar"><span class="bar-track"><span class="bar-fill ${tone}" style="width:${value}%"></span></span></span>`;
  }

  function setHTML(selector, html) {
    const node = $(selector);
    if (node) node.innerHTML = html;
  }

  // ----------------------------------------------------------------- header

  function renderHeader(summary) {
    if (!summary) return;
    const h = summary.header || {};
    const q = h.quota || {};
    const subs = h.submissions || {};
    const healthStatus = String(h.health_status || "unknown").toUpperCase();
    const healthTone = healthStatus === "HEALTHY" ? "ok" : healthStatus === "DEGRADED" ? "warn" : healthStatus === "CRITICAL" ? "bad" : "dim";
    const historicalOnly = healthStatus === "DEGRADED" && num(h.current_issue_count) === 0 && num(h.historical_issue_count) > 0;
    const healthLabel = historicalOnly ? "DEGRADED·HIST" : healthStatus;
    const tick = h.tick_age_seconds;
    const tickTone = tick === null || tick === undefined ? "dim" : Number(tick) > 900 ? "bad" : Number(tick) > 180 ? "warn" : "good";
    const quotaLimit = num(q.limit_value);
    const quotaRemaining = num(q.remaining);
    const quotaPct = quotaLimit ? (quotaRemaining / quotaLimit) * 100 : 0;
    const quotaTone = quotaRemaining < 100 ? "bad" : quotaRemaining < 500 ? "warn" : "";
    const subTotal = num(subs.total);
    const subTone = subTotal >= num(subs.daily_max, 3) ? "warn" : "good";

    const svc = h.service_active
      ? `<span class="led ok"></span><span class="k">wq-factory</span><span class="v good">ACTIVE</span>`
      : `<span class="led bad"></span><span class="k">wq-factory</span><span class="v bad">DOWN</span>`;

    const items = [
      svc,
      `<span class="led ${healthTone}"></span><span class="k">health</span><span class="v ${healthTone === "warn" ? "warn" : healthTone === "bad" ? "bad" : "good"}" title="${esc(healthStatus)} · ${num(h.current_issue_count)} current / ${num(h.historical_issue_count)} historical">${esc(healthLabel)}</span>`,
      `<span class="led ${tickTone === "good" ? "ok" : tickTone === "warn" ? "warn" : tickTone === "bad" ? "bad" : "dim"}"></span><span class="k">tick</span><span class="v ${tickTone === "warn" ? "warn" : tickTone === "bad" ? "bad" : ""}">${esc(duration(tick))}</span>`,
      `<span class="k">paused</span><span class="v ${h.paused ? "warn" : "dim"}">${h.paused ? "YES" : "NO"}</span>`,
      `<span class="k">quota</span><span class="v">${quotaLimit ? fmt(quotaRemaining) : "--"}<span class="v dim">/${quotaLimit ? fmt(quotaLimit) : "--"}</span></span>${bar(quotaPct, quotaTone)}`,
      `<span class="k">reset</span><span class="v">${esc(q.reset_at_cst || "--")}</span>`,
      `<span class="k">subs</span><span class="v ${subTone}">${fmt(subTotal)}<span class="v dim">/${fmt(subs.daily_max ?? 3)}</span></span>`,
    ];

    setHTML("#statusline", items.map((item) => `<span class="stat">${item}</span>`).join(""));

    const meta = $("#pipeline-meta");
    if (meta) {
      const dist = `CANDIDATES ${fmt(summary.pipeline?.candidates?.NEW || 0)} NEW · SIM ${fmt(summary.pipeline?.sim_active || 0)} ACTIVE`;
      meta.textContent = summary.last_sim?.age_seconds != null
        ? `${dist} · LAST SIM ${duration(summary.last_sim.age_seconds)} AGO`
        : dist;
    }
  }

  // --------------------------------------------------------------- pipeline

  function miniBars(values) {
    const list = values.map((v) => num(v));
    const max = Math.max(1, ...list);
    const n = Math.max(1, list.length);
    const points = list
      .map((value, index) => {
        const x = n > 1 ? (index / (n - 1)) * 100 : 0;
        const y = 13 - (value / max) * 11;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(" ");
    const area = `0,14 ${points} 100,14`;
    return `<svg class="mini-spark" viewBox="0 0 100 14" preserveAspectRatio="none" aria-hidden="true" title="24h trend">
      <polygon points="${area}" fill="rgba(89,224,143,0.08)"></polygon>
      <polyline points="${points}" fill="none" stroke="#59e08f" stroke-width="1.2" vector-effect="non-scaling-stroke"></polyline>
    </svg>`;
  }

  function pipeCell(label, value, foot, tone = "", spark = "", help = "") {
    return `<div class="pipe-cell" data-tone="${tone}"${help ? ` title="${esc(help)}"` : ""}>
      <span class="pipe-label">${esc(label)}</span>
      <span class="pipe-value">${esc(fmt(value))}</span>
      <span class="pipe-foot">${foot || ""}</span>
      ${spark}
    </div>`;
  }

  function renderPipeline(summary, ts) {
    if (!summary) return;
    const p = summary.pipeline || {};
    const c = p.candidates || {};
    const a = p.alphas || {};
    const t = p.tiers || {};
    const candTotal = Object.values(c).reduce((total, value) => total + num(value), 0);
    const alphaTotal = Object.values(a).reduce((total, value) => total + num(value), 0);
    const hours = ts?.hours || [];
    const spark = (key) => (hours.length ? miniBars(hours.map((h) => num(h[key]))) : "");

    const activeCandidates = num(c.NEW) + num(c.QUEUED);
    const cells = [
      pipeCell("CAND / NEW", c.NEW, `ACTIVE ${fmt(activeCandidates)} · ALL ${fmt(candTotal)}`, "cyan", spark("candidates"),
        "NEW = 尚未被回测任务领取的新候选。ACTIVE = NEW + QUEUED 当前活跃缓冲；ALL = 全部历史候选（含已拒绝/DEAD）。"),
      pipeCell("CAND / QUEUED", c.QUEUED, `${fmt(p.sim_active)} SIM ACTIVE`, "cyan", "",
        "QUEUED = 已被任务领取、等待或正在回测的候选。下方是当前运行中的模拟任务数。"),
      pipeCell("CAND / SIMULATED", c.SIMULATED, `${fmt(p.simulated_without_eval)} UNCHECKED`, "good", spark("sim_ok"),
        "SIMULATED = 已完成模拟的候选；对应 Alpha 已进入评估或已被淘汰。UNCHECKED = 已模拟但尚无评估记录。"),
      pipeCell("ALPHA / EVALUATED", a.EVALUATED, `${fmt(a.CHECK_FAILED)} CHECK FAIL`, "good", spark("evaluations"),
        "Alpha 状态 EVALUATED = 已完成模拟和评估、可进入提交候选池。CHECK FAIL = 平台检查失败的 Alpha 累计。"),
      pipeCell("ALPHA / REJECTED", a.REJECTED, `TOTAL ${fmt(alphaTotal)}`, "bad", spark("alphas_rejected"),
        "Alpha 状态 REJECTED = 被研究或评估淘汰。下方 TOTAL = 所有 Alpha 总数。"),
      pipeCell("TIER / A", t.A, `${fmt(t.PENDING)} PENDING`, "good", spark("tier_a"),
        "最新一次评估为 Tier A 的 Alpha 数（优先提交）。PENDING = 最新评估仍在等待结果。"),
      pipeCell("TIER / B", t.B, `${fmt(p.check_queue)} CHECK QUEUE`, "warn", spark("tier_b"),
        "最新一次评估为 Tier B 的 Alpha 数（备选提交）。CHECK QUEUE = 当前排队中的 CHECK 任务数。"),
      pipeCell("TIER / C", t.C, `${fmt(p.dead_letter_24h)} DEAD 24H`, "", spark("tier_c"),
        "最新一次评估为 Tier C 的 Alpha 数（不达标）。DEAD 24H = 最近 24 小时进入 DEAD_LETTER 的任务数。"),
    ];
    setHTML("#pipeline", cells.join(""));
  }

  // ------------------------------------------------------------- throughput

  function renderThroughput(ts, summary) {
    if (!ts) return;
    const totals = ts.totals || {};
    const pipeline = summary?.pipeline || {};
    const metrics = [
      { label: "SIM OK / 24H", value: fmt(totals.sim_ok), sub: `${fmt(ts.peak)} PEAK / HR`, tone: "good" },
      { label: "SIM FAIL / 24H", value: fmt(totals.sim_fail), sub: `${fmt(totals.batch_samples)} BATCHES SAMPLED`, tone: num(totals.sim_fail) ? "bad" : "dim" },
      { label: "BATCHES / 24H", value: fmt(totals.batches), sub: `AVG ${fmtFloat(ts.avg_batch_size, 1)} ITEMS`, tone: "" },
      { label: "CHECK ACTIVE", value: fmt(pipeline.check_active || 0), sub: `${fmt(pipeline.check_queue || 0)} QUEUED · ${fmt(totals.check_fail)} FAIL`, tone: num(pipeline.check_active) ? "warn" : "dim" },
    ];
    setHTML(
      "#throughput-metrics",
      metrics
        .map(
          (m) => `<div class="metric">
            <span>${esc(m.label)}</span>
            <strong class="${m.tone}">${m.value}</strong>
            <small>${esc(m.sub)}</small>
          </div>`
        )
        .join("")
    );

    const hours = ts.hours || [];
    const W = 960;
    const H = 150;
    const top = 10;
    const base = 128;
    const plot = base - top;
    const slot = W / Math.max(1, hours.length);
    const maxSim = Math.max(1, ...hours.map((h) => num(h.sim_ok) + num(h.sim_fail)));
    const maxCheck = Math.max(1, ...hours.map((h) => num(h.checks)));

    const grid = [0.25, 0.4, 0.55, 0.7].map((ratio) => {
      const y = (top + plot * ratio).toFixed(1);
      return `<line x1="0" x2="${W}" y1="${y}" y2="${y}" stroke="#1a2b20" stroke-width="1" stroke-dasharray="2 6"/>`;
    }).join("");

    const bars = hours.map((h, index) => {
      const simOk = num(h.sim_ok);
      const simFail = num(h.sim_fail);
      const checks = num(h.checks);
      const x = index * slot + slot * 0.24;
      const barW = Math.max(3, slot * 0.42);
      const okH = (simOk / maxSim) * plot;
      const failH = (simFail / maxSim) * plot;
      const okY = base - okH;
      const failY = okY - failH;
      const checkH = checks ? Math.max(2, (checks / maxCheck) * plot * 0.55) : 0;
      const checkX = x + barW + 3;
      const title = `${h.label} · sim ok ${simOk} · fail ${simFail} · check ${checks}`;
      return `<g>
        <title>${esc(title)}</title>
        ${okH > 0 ? `<rect x="${x.toFixed(1)}" y="${okY.toFixed(1)}" width="${barW.toFixed(1)}" height="${okH.toFixed(1)}" fill="#2f9c5e"/>` : ""}
        ${failH > 0 ? `<rect x="${x.toFixed(1)}" y="${failY.toFixed(1)}" width="${barW.toFixed(1)}" height="${failH.toFixed(1)}" fill="#ff7272" opacity="0.78"/>` : ""}
        ${checkH > 0 ? `<rect x="${checkX.toFixed(1)}" y="${(base - checkH).toFixed(1)}" width="${Math.max(1.6, slot * 0.09).toFixed(1)}" height="${checkH.toFixed(1)}" fill="#e7b95c" opacity="0.5"/>` : ""}
      </g>`;
    }).join("");

    setHTML(
      "#throughput-chart",
      `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="24 hour simulation throughput">
        ${grid}
        <line x1="0" x2="${W}" y1="${base}" y2="${base}" stroke="#27452f" stroke-width="1"/>
        ${bars}
      </svg>
      <div class="xlabels">${hours
        .map((h, index) => `<span>${index % 3 === 0 ? esc(h.label) : ""}</span>`)
        .join("")}</div>`
    );

    setHTML(
      "#throughput-legend",
      `<span><i class="g"></i>SIM OK</span>
       <span><i class="r"></i>SIM FAIL</span>
       <span><i class="a"></i>CHECKS</span>
       <span><i class="d"></i>TOTAL ${fmt(totals.checks)} CHECKS / 24H</span>
       <span>SUPER ${fmt(totals.super_ok)} OK / ${fmt(totals.super_fail)} FAIL</span>`
    );
  }

  // --------------------------------------------------------------- research

  function renderResearch(r) {
    if (!r) return;
    const d = r.direction;
    const direction = d
      ? `<div class="direction">
          <div class="direction-top">
            <div class="direction-id"><b>${esc(d.id)}</b></div>
            <div class="direction-meta">${esc(d.region)} · D${esc(d.delay)} · ${esc(d.universe)}</div>
          </div>
          <div class="direction-thesis">${esc(d.thesis || "no thesis recorded")}</div>
          <div class="direction-stats">
            <span>DAYS <b>${fmt(d.days_active)}</b></span>
            <span>SUBMITTABLE <b>${fmt(d.submittable_count)}</b></span>
            <span>SIM <b>${fmt(d.sim_count)}</b></span>
            <span>SUBMITTED <b>${fmt(d.submitted_count)}</b></span>
            <span>FAMILY <b>${esc(d.dataset_family || "--")}</b></span>
            <span>UPDATED <b>${esc(d.updated_at_cst || "--")}</b></span>
          </div>
        </div>`
      : `<div class="empty">no ACTIVE direction</div>`;

    const sources = (r.sources || [])
      .map((source) => {
        const statuses = source.statuses || {};
        const total = Math.max(1, num(source.total));
        const segments = ["NEW", "QUEUED", "SIMULATED", "REJECTED", "DEAD"]
          .map((key) => {
            const value = num(statuses[key]);
            if (!value) return "";
            const cls = key === "NEW" ? "new" : key === "QUEUED" ? "queued" : key === "REJECTED" || key === "DEAD" ? "rejected" : "";
            return `<i class="${cls}" style="width:${(value / total) * 100}%" title="${key} ${value}"></i>`;
          })
          .join("");
        return `<div class="source-row">
          <span class="source-name">${esc(source.source)}</span>
          <span class="source-track">${segments}</span>
          <span class="source-total">${fmt(source.total)}</span>
        </div>`;
      })
      .join("");

    const candidates = (r.candidates || [])
      .slice(0, 8)
      .map((c) => {
        const dataset = c.dataset_id || "--";
        return `<tr>
          <td class="muted" style="white-space:nowrap">${esc(c.created_at_cst || "--")}</td>
          <td>${esc(c.source_group || c.source || "--")}</td>
          <td class="dim"><span class="ellipsis" style="max-width:110px" title="${esc(dataset)}">${esc(dataset)}</span></td>
          <td class="muted">${esc(c.region || "--")}</td>
          <td>${badge(c.status, toneFor(c.status))}</td>
          <td class="dim"><span class="ellipsis" style="max-width:280px" title="${esc(c.expression)}">${esc(c.expression || "--")}</span></td>
        </tr>`;
      })
      .join("");

    const notes = (r.notes || [])
      .slice(0, 3)
      .map(
        (n) => `<div class="ready-item">
          <div class="ready-top">
            <span><b class="cyan">${esc(n.dataset_id)}</b> <span class="muted">${esc(n.region)} · D${esc(n.delay)} · ${esc(n.universe)}</span></span>
            <span class="ready-score">S ${fmtFloat(n.best_sharpe, 2)} / F ${fmtFloat(n.best_fitness, 2)}</span>
          </div>
          <div class="ready-sel wrap2">${esc(n.summary || "--")}</div>
          <div class="ready-meta">cycle ${fmt(n.cycle_count)} · ${esc(n.worker || "?")} · open questions ${fmt(n.open_questions_count)} · ${esc(n.updated_at_cst || "")}</div>
        </div>`
      )
      .join("");

    setHTML(
      "#research-body",
      `<div class="subhead">DIRECTION</div>
       ${direction}
       <div class="subhead">CANDIDATE BUFFER / SOURCE</div>
       ${sources || `<div class="empty">no candidates</div>`}
       <div class="subhead">RECENT CANDIDATES</div>
       <div class="table-wrap"><table class="term-table">
         <thead><tr><th>TIME</th><th>SRC</th><th>DATASET</th><th>REG</th><th>STATUS</th><th>EXPRESSION</th></tr></thead>
         <tbody>${candidates || `<tr><td colspan="6" class="empty">no candidates</td></tr>`}</tbody>
       </table></div>
       <div class="subhead">RESEARCH NOTES</div>
       ${notes || `<div class="empty">no research notes</div>`}`
    );

    const meta = $("#research-meta");
    if (meta) {
      const candidateTotal = Object.values(r.candidate_status || {}).reduce((total, value) => total + num(value), 0);
      meta.textContent = `${fmt(candidateTotal)} BUFFERED · LAST CANDIDATE ${r.activity?.last_candidate_at || "--"}`;
    }
  }

  // -------------------------------------------------------------- superalpha

  function renderSuperalpha(s) {
    if (!s) return;
    const counts = s.variant_counts || {};
    const order = ["QUEUED", "RUNNING", "CHECK", "READY", "REJECTED", "SUBMITTED"];
    const badges = order
      .map((key) => `<span class="stat" style="border-left:0;padding:0 9px 0 0"><span class="k">${key}</span>${badge(fmt(counts[key] || 0), toneFor(key))}</span>`)
      .join("");

    const ready = (s.ready || [])
      .slice(0, 5)
      .map(
        (v) => `<div class="ready-item">
          <div class="ready-top">
            <span><b class="cyan">${esc(v.alpha_id || v.id)}</b> <span class="muted">${esc(v.region || "?")} · ${esc(v.universe || "?")}</span></span>
            <span class="ready-score">SCORE ${fmtFloat(v.score, 3)}</span>
          </div>
          <div class="ready-sel wrap2">${esc(v.selection || "--")} <span class="muted">// ${esc(v.combo || "--")}</span></div>
          <div class="ready-meta">${esc(v.reason || "")} · ${esc(v.updated_at_cst || "")}</div>
        </div>`
      )
      .join("");

    const active = (s.active || [])
      .map(
        (a) => `<tr>
          <td><b>${esc(a.platform_alpha_id || a.id)}</b></td>
          <td class="num good">${fmtFloat(a.sharpe)}</td>
          <td class="num">${fmtFloat(a.fitness)}</td>
          <td class="num muted">${fmtFloat(a.turnover, 3)}</td>
          <td class="num muted">${fmtFloat(a.returns, 3)}</td>
        </tr>`
      )
      .join("");

    const recent = (s.recent_variants || [])
      .slice(0, 6)
      .map(
        (v) => `<tr>
          <td class="muted" style="white-space:nowrap">${esc(v.updated_at_cst || "--")}</td>
          <td><b>${esc(v.alpha_id || v.id)}</b></td>
          <td>${badge(v.status, toneFor(v.status))}</td>
          <td class="dim"><span class="ellipsis" style="max-width:230px" title="${esc(v.reason || "")}">${esc(v.reason || "--")}</span></td>
        </tr>`
      )
      .join("");

    const submits = (s.submit_attempts || [])
      .slice(0, 5)
      .map(
        (a) => `<div class="ready-item">
          <div class="ready-top">
            <span class="muted">${esc(a.created_at_cst || "--")}</span>
            ${badge(a.result_status || a.status, toneFor(a.result_status || a.status))}
          </div>
          <div class="ready-sel">${esc(a.reason || "--")}</div>
        </div>`
      )
      .join("");

    setHTML(
      "#superalpha-body",
      `<div class="badge-row">${badges}</div>
       <div class="ready-meta" style="margin-top:6px">TODAY SIM ${fmt(s.today?.succeeded)} OK · ${fmt(s.today?.failed)} FAIL · ${fmt(s.today?.running)} RUN · ${fmt(s.today?.queued)} QUEUE · ACTIVE ${fmt(s.active_count)}</div>
       <div class="subhead">READY / TOP SCORE</div>
       ${ready || `<div class="empty">no READY variants</div>`}
       <div class="subhead">ACTIVE</div>
       ${
         active
           ? `<div class="table-wrap"><table class="term-table">
               <thead><tr><th>ALPHA</th><th class="num">SHARPE</th><th class="num">FITNESS</th><th class="num">TURN</th><th class="num">RET</th></tr></thead>
               <tbody>${active}</tbody></table></div>`
           : `<div class="empty">no ACTIVE superalpha</div>`
       }
       <div class="subhead">RECENT VARIANTS</div>
       <div class="table-wrap"><table class="term-table"><tbody>${recent || `<tr><td class="empty">no variants</td></tr>`}</tbody></table></div>
       <div class="subhead">SUBMIT ATTEMPTS</div>
       ${submits || `<div class="empty">no submit attempts</div>`}`
    );

    const meta = $("#superalpha-meta");
    if (meta) {
      const readyCount = num(counts.READY);
      meta.textContent = `${fmt(readyCount)} READY · ${fmt(s.active_count)} ACTIVE · ${fmt((s.submit_attempts || []).length)} RECENT ATTEMPTS`;
    }
  }

  // --------------------------------------------------------------- submission

  function renderSubmission(s) {
    if (!s) return;
    const counts = s.counts || {};
    const total = num(counts.total);
    const dailyMax = num(s.daily_max, 3);
    const percent = dailyMax ? (total / dailyMax) * 100 : 0;
    const tone = total >= dailyMax ? "warn" : "good";
    const candidates = (s.candidates || [])
      .slice(0, 5)
      .map(
        (c) => `<tr>
          <td>${badge(c.tier, c.tier === "A" ? "good" : "warn")}</td>
          <td class="dim"><span class="ellipsis" style="max-width:96px" title="${esc(c.dataset_id || "")}">${esc(c.dataset_id || "--")}</span></td>
          <td class="num good">${fmtFloat(c.sharpe)}</td>
          <td class="num">${fmtFloat(c.fitness)}</td>
          <td class="num muted">${fmtFloat(c.quality_score, 3)}</td>
        </tr>`
      )
      .join("");
    const recent = (s.recent || [])
      .slice(0, 6)
      .map(
        (x) => `<tr>
          <td class="muted" style="white-space:nowrap">${esc(x.submitted_at_cst || x.created_at_cst || "--")}</td>
          <td>${badge(x.tier || "?", x.tier === "A" ? "good" : "warn")}</td>
          <td>${badge(x.status, toneFor(x.status))}</td>
          <td class="dim"><span class="ellipsis" style="max-width:240px" title="${esc(x.reject_reason || "")}">${esc(x.reject_reason || "--")}</span></td>
        </tr>`
      )
      .join("");

    const cutoff = s.cutoff_reached === null || s.cutoff_reached === undefined
      ? "UNKNOWN"
      : s.cutoff_reached
        ? "REACHED"
        : "OPEN";

    setHTML(
      "#submission-body",
      `<div class="big-stat">
         <strong class="${tone}">${fmt(total)}</strong>
         <span>/ ${fmt(dailyMax)} TODAY</span>
         <span class="limit">MIN ${fmt(s.daily_min)} · A ${fmt(counts.A)} · B ${fmt(counts.B)}</span>
       </div>
       ${bar(percent, total >= dailyMax ? "warn" : "")}
       <div class="kv"><span class="k">CUTOFF</span><span class="v">${esc(s.cutoff_at_cst || "--")} · ${esc(cutoff)}</span></div>
       <div class="kv"><span class="k">CYCLE RESET</span><span class="v">${esc(s.cycle_end_cst || "--")} · ${esc(duration(s.seconds_to_reset))}</span></div>
       <div class="kv"><span class="k">AUTO SUBMIT</span><span class="v">${s.auto_submit ? "ON" : "OFF"}</span></div>
       <div class="subhead">CANDIDATES</div>
       ${
         candidates
           ? `<div class="table-wrap"><table class="term-table">
               <thead><tr><th>TIER</th><th>DATASET</th><th class="num">S</th><th class="num">F</th><th class="num">Q</th></tr></thead>
               <tbody>${candidates}</tbody></table></div>`
           : `<div class="empty">no tier A/B candidate right now</div>`
       }
       <div class="subhead">RECENT SUBMISSIONS</div>
       <div class="table-wrap"><table class="term-table"><tbody>${recent || `<tr><td class="empty">no submission records</td></tr>`}</tbody></table></div>`
    );

    const meta = $("#submission-meta");
    if (meta) meta.textContent = `TODAY ${fmt(total)}/${fmt(dailyMax)} · CUTOFF ${s.cutoff_at_cst || "--"}`;
  }

  // ----------------------------------------------------------------- health

  function renderHealth(h) {
    if (!h) return;
    const status = String(h.status || "unknown").toUpperCase();
    const tone = status === "HEALTHY" ? "good" : status === "DEGRADED" ? "warn" : status === "CRITICAL" ? "bad" : "dim";
    const issues = h.issues || [];
    const historical = issues.filter((i) => i.historical);
    const current = issues.filter((i) => !i.historical);
    const storage = h.storage || {};
    const disk = storage.disk || {};
    const facts = h.facts || {};
    const agents = h.agents || [];
    const deadLetters = h.dead_letters || [];

    const issueHTML = issues.length
      ? issues
          .map((issue) => {
            const sev = String(issue.severity || "info");
            const code = issue.historical ? "HISTORY" : sev.toUpperCase();
            return `<div class="issue ${sev}">
              <span class="sev">${esc(code)}</span>
              <span class="msg">${esc(issue.message || issue.code || "")} <span class="code">${esc(issue.code || "")}</span></span>
            </div>`;
          })
          .join("")
      : `<div class="empty">no issues reported</div>`;

    const agentHTML = agents.length
      ? agents
          .map(
            (a) => `<div class="kv">
              <span class="k">${esc(a.agent || "agent")} · pid ${esc(a.pid)}</span>
              <span class="v">${badge(a.status, toneFor(String(a.status || "").toUpperCase()))} ${esc(a.last_tool || "")} ${duration(a.idle_seconds)}</span>
            </div>`
          )
          .join("")
      : `<div class="empty">no agent heartbeat</div>`;

    setHTML(
      "#health-body",
      `<div class="health-summary">
         <span class="label">STATUS</span>
         <span class="state ${tone}">${esc(status)}${current.length === 0 && historical.length ? `<span class="badge warn" style="margin-left:8px">HISTORICAL ONLY</span>` : ""}</span>
         <span class="muted">${fmt(current.length)} CURRENT / ${fmt(historical.length)} HISTORICAL</span>
       </div>
       <div class="subhead">ISSUES</div>
       ${issueHTML}
       ${historical.length ? `<div class="historical-note">check_failures 是历史累计计数，不代表当前故障。其他 warning 按实时状态展示。</div>` : ""}
       <div class="subhead">STORAGE</div>
       <div class="kv"><span class="k">DISK USED</span><span class="v">${pct(disk.percent)} · ${bytes(disk.free)} FREE</span></div>
       <div class="kv"><span class="k">DB SIZE</span><span class="v">${bytes(storage.db_size)}</span></div>
       <div class="kv"><span class="k">CACHE</span><span class="v">${bytes(storage.cache_size)}</span></div>
       <div class="kv"><span class="k">SIM / CHECK</span><span class="v">${fmt(facts.sim_active)} / ${fmt(facts.check_active)}</span></div>
       <div class="subhead">DEAD LETTER / RECENT</div>
       ${
         deadLetters.length
           ? deadLetters
               .slice(0, 2)
               .map(
                 (d) => `<div class="kv">
                   <span class="k">${esc(d.created_at_cst || "--")} ${esc(d.job_type || "")}</span>
                   <span class="v dim" title="${esc(d.error_message || "")}"><span class="ellipsis" style="max-width:160px;display:inline-block;text-align:right">${esc(d.error_message || "no error message")}</span></span>
                 </div>`
               )
               .join("")
           : `<div class="empty">no dead letters</div>`
       }
       <div class="subhead">AGENTS</div>
       ${agentHTML}`
    );

    const meta = $("#health-meta");
    if (meta) meta.textContent = `${esc(status)} · ${fmt(current.length)} CUR / ${fmt(historical.length)} HIST · ${queriesTime(h.time)}`;
  }

  function queriesTime(value) {
    if (!value) return "--";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).format(date);
  }

  // ------------------------------------------------------------------- logs

  function classifyLog(line) {
    const lower = line.toLowerCase();
    if (/(error|traceback|exception|critical|dead_letter)/.test(lower)) return "error";
    if (/(429|rate limit|ratelimit)/.test(lower)) return "warn";
    if (/(superalpha|super_|super )/.test(lower)) return "super";
    if (/(research|brief|repair|explorer|candidate)/.test(lower)) return "research";
    return "";
  }

  function renderLogs() {
    const all = (state.logs?.lines || []).slice();
    if (!all.length) {
      setHTML("#log-body", `<span class="empty">no journal lines${state.logs?.error ? ` · ${esc(state.logs.error)}` : ""}</span>`);
      return;
    }
    const body = $("#log-body");
    const stick = !state.logsInitialized || (body && body.scrollTop + body.clientHeight >= body.scrollHeight - 24);
    const html = all
      .slice(-160)
      .map((line) => {
        const cls = classifyLog(line);
        const match = String(line).match(/^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?)(.*)$/);
        const content = match
          ? `<span class="ts">${esc(match[1])}</span>${esc(match[2])}`
          : esc(line);
        return `<span class="log-line ${cls}">${content || "&nbsp;"}</span>`;
      })
      .join("");
    if (body) body.innerHTML = html;
    if (body && stick) body.scrollTop = body.scrollHeight;
    state.logsInitialized = true;
  }

  // ------------------------------------------------------------------ clock

  function renderClock() {
    const now = new Date();
    const fmtTime = new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Shanghai",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).format(now);
    const fmtDate = new Intl.DateTimeFormat("en-CA", {
      timeZone: "Asia/Shanghai",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      weekday: "short",
    }).format(now);
    const clock = $("#clock");
    const date = $("#clock-date");
    if (clock) clock.textContent = fmtTime;
    if (date) date.textContent = `${fmtDate} · CST`;
  }

  // ------------------------------------------------------------- data fetches

  async function getJSON(path) {
    const response = await fetch(path, { cache: "no-store" });
    if (!response.ok) throw new Error(`${response.status} ${path}`);
    return response.json();
  }

  function markUpdate(ok = true) {
    const node = $("#last-update");
    if (!node) return;
    if (!ok) {
      node.textContent = "last update FAILED";
      node.classList.add("bad");
      return;
    }
    node.classList.remove("bad");
    const now = new Date();
    node.textContent = `last update ${new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Shanghai",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).format(now)}`;
  }

  async function refreshSummary() {
    try {
      state.summary = await getJSON("/api/summary");
      renderHeader(state.summary);
      renderPipeline(state.summary, state.timeseries);
      renderThroughput(state.timeseries, state.summary);
      state.nextRefresh = Date.now() + 10000;
      markUpdate(true);
    } catch (error) {
      console.error(error);
      markUpdate(false);
    }
  }

  async function refreshTimeseries() {
    try {
      state.timeseries = await getJSON("/api/timeseries");
      renderThroughput(state.timeseries, state.summary);
      renderPipeline(state.summary, state.timeseries);
    } catch (error) {
      console.error(error);
    }
  }

  async function refreshResearch() {
    try {
      state.research = await getJSON("/api/research");
      renderResearch(state.research);
    } catch (error) {
      console.error(error);
    }
  }

  async function refreshSuperalpha() {
    try {
      state.superalpha = await getJSON("/api/superalpha");
      renderSuperalpha(state.superalpha);
    } catch (error) {
      console.error(error);
    }
  }

  async function refreshSubmission() {
    try {
      state.submission = await getJSON("/api/submission");
      renderSubmission(state.submission);
    } catch (error) {
      console.error(error);
    }
  }

  async function refreshHealth() {
    try {
      state.health = await getJSON("/api/health");
      renderHealth(state.health);
    } catch (error) {
      console.error(error);
    }
  }

  async function refreshLogs(force = false) {
    if (!state.logAuto && !force) return;
    try {
      state.logs = await getJSON(`/api/logs?lines=200&filter=${encodeURIComponent(state.logFilter)}`);
      renderLogs();
    } catch (error) {
      console.error(error);
    }
  }

  function updateCountdown() {
    const node = $("#countdown");
    if (!node) return;
    const remaining = Math.max(0, Math.ceil((state.nextRefresh - Date.now()) / 1000));
    node.textContent = String(remaining);
  }

  // ------------------------------------------------------------------ wiring

  const ZOOM_MIN = 1.0;
  const ZOOM_MAX = 1.4;
  const ZOOM_STEP = 0.05;
  const ZOOM_DEFAULT = 1.2;

  function applyZoom(value) {
    const rounded = Math.round(Number(value) * 100) / 100;
    state.zoom = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, rounded));
    const app = $(".app");
    if (app) app.style.zoom = String(state.zoom);
    const level = $("#text-level");
    if (level) level.textContent = `${Math.round(state.zoom * 100)}%`;
    try {
      window.localStorage.setItem("wq-dashboard-zoom", String(state.zoom));
    } catch (error) {
      /* localStorage may be unavailable; zoom still works for this session */
    }
  }

  function bindTextSize() {
    try {
      const saved = window.localStorage.getItem("wq-dashboard-zoom");
      if (saved) state.zoom = Number(saved) || ZOOM_DEFAULT;
    } catch (error) {
      state.zoom = ZOOM_DEFAULT;
    }
    applyZoom(state.zoom);
    const down = $("#text-down");
    const up = $("#text-up");
    const level = $("#text-level");
    if (down) down.addEventListener("click", () => applyZoom(state.zoom - ZOOM_STEP));
    if (up) up.addEventListener("click", () => applyZoom(state.zoom + ZOOM_STEP));
    if (level) level.addEventListener("click", () => applyZoom(ZOOM_DEFAULT));
  }

  function bindLogFilters() {
    $$("[data-log-filter]").forEach((button) => {
      button.addEventListener("click", () => {
        $$("[data-log-filter]").forEach((item) => item.classList.remove("active"));
        button.classList.add("active");
        state.logFilter = button.dataset.logFilter || "all";
        state.logsInitialized = false;
        refreshLogs(true);
      });
    });
    const pause = $("#log-pause");
    if (pause) {
      pause.addEventListener("click", () => {
        state.logAuto = !state.logAuto;
        pause.textContent = state.logAuto ? "AUTO: ON" : "AUTO: OFF";
        pause.classList.toggle("active", state.logAuto);
      });
    }
  }

  function startPolling() {
    window.setInterval(renderClock, 1000);
    window.setInterval(updateCountdown, 1000);
    window.setInterval(() => {
      if (document.hidden) return;
      refreshSummary();
    }, 10000);
    window.setInterval(() => {
      if (document.hidden) return;
      refreshTimeseries();
    }, 60000);
    window.setInterval(() => {
      if (document.hidden) return;
      refreshResearch();
    }, 30000);
    window.setInterval(() => {
      if (document.hidden) return;
      refreshSuperalpha();
    }, 30000);
    window.setInterval(() => {
      if (document.hidden) return;
      refreshSubmission();
    }, 60000);
    window.setInterval(() => {
      if (document.hidden) return;
      refreshHealth();
    }, 30000);
    window.setInterval(() => {
      if (document.hidden) return;
      refreshLogs();
    }, 30000);
  }

  function renderAll() {
    renderHeader(state.summary);
    renderPipeline(state.summary, state.timeseries);
    renderThroughput(state.timeseries, state.summary);
    renderResearch(state.research);
    renderSuperalpha(state.superalpha);
    renderSubmission(state.submission);
    renderHealth(state.health);
    renderLogs();
  }

  renderClock();
  bindTextSize();
  renderAll();
  bindLogFilters();
  startPolling();
  markUpdate(true);
})();

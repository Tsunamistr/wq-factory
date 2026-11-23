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
    alpha: boot.alpha || null,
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
    const subTone = subTotal >= num(subs.daily_max, 5) ? "warn" : "good";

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
    const s = p.submittable || {};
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
      pipeCell("TIER / A", s.A, `${fmt(t.A)} EVAL A`, "good", spark("tier_a"),
        "可提交 Tier A = 最新评估为 A + hard gate PASS + Alpha 状态 EVALUATED + 平台 Alpha 存在 + 未提交。副标题是历史最新评估为 A 的总数（含已拒绝/检查失败）。"),
      pipeCell("TIER / B", s.B, `${fmt(t.B)} EVAL B · ${fmt(p.check_queue)} CHECK Q`, "warn", spark("tier_b"),
        "可提交 Tier B = 最新评估为 B 且满足同样的可提交条件；副标题是历史最新评估为 B 的总数，以及当前排队中的 CHECK 任务数。"),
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
       <span>SUPER ${fmt(totals.super_ok)} OK / ${fmt(totals.super_fail)} FAIL</span>
       <span>PLATFORM 429 · ${fmt(ts.platform_429_1h)} / 1H</span>`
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
          <div class="direction-thesis wrap2">${esc(d.thesis || "no thesis recorded")}</div>
          <div class="direction-stats">
            <span>DAYS <b>${fmt(d.days_active)}</b></span>
            <span>SUBMITTABLE <b>${fmt(d.submittable_count)}</b></span>
            <span>SIM <b>${fmt(d.sim_count)}</b></span>
          </div>
        </div>`
      : `<div class="empty-state"><div class="glyph">[ ]</div><div class="title">NO ACTIVE DIRECTION</div></div>`;

    const st = r.candidate_status || {};
    const total = Math.max(1, Object.values(st).reduce((sum, value) => sum + num(value), 0));
    const segments = [
      ["NEW", "b-new", st.NEW],
      ["QUEUED", "b-queued", st.QUEUED],
      ["SIM", "b-sim", st.SIMULATED],
      ["REJ", "b-rej", num(st.REJECTED) + num(st.DEAD)],
    ];
    const buffer = `<div class="buffer-line">
        <div class="buffer-track">${segments
          .map(([label, cls, value]) => `<i class="${cls}" style="width:${(num(value) / total) * 100}%" title="${label} ${fmt(value)}"></i>`)
          .join("")}</div>
      </div>
      <div class="buffer-legend">${segments
        .map(([label, , value]) => `<span>${label} <b>${fmt(value)}</b></span>`)
        .join("")}</div>`;

    const candidates = (r.candidates || [])
      .slice(0, 6)
      .map((c) => {
        const dataset = c.dataset_id || "--";
        const tone = toneFor(c.status) === "bad" ? "bad" : toneFor(c.status) === "good" ? "good" : "cyan";
        return `<div class="feed-row">
          <span class="feed-time">${esc((c.created_at_cst || "--").slice(-5))}</span>
          <span class="feed-dot ${tone}"></span>
          <span class="feed-main">
            <span class="feed-title">${esc(dataset)} <span class="muted">· ${esc(c.source_group || c.source || "?")}</span></span>
            <span class="feed-sub" title="${esc(c.expression || "")}">${esc(c.expression || "--")}</span>
          </span>
          <span class="feed-status">${esc(c.status || "?")}</span>
        </div>`;
      })
      .join("");

    setHTML(
      "#research-body",
      `${direction}
       <div class="subhead">CANDIDATE BUFFER</div>
       ${buffer}
       <div class="subhead">LATEST CANDIDATES</div>
       <div class="feed">${candidates || `<div class="empty">no candidates</div>`}</div>`
    );

    const meta = $("#research-meta");
    if (meta) {
      const candidateTotal = Object.values(r.candidate_status || {}).reduce((sum, value) => sum + num(value), 0);
      meta.textContent = `${fmt(candidateTotal)} BUFFERED · LAST ${r.activity?.last_candidate_at || "--"}`;
    }
  }

  // ------------------------------------------------------------- normal alpha

  function alphaCard(a, kind = "check") {
    const alphaStatus = String(a.alpha_status || "").toUpperCase();
    const tier = String(a.tier || "").toUpperCase();
    const isPending = tier === "PENDING" || (!tier && alphaStatus === "SIMULATED");
    const label = isPending
      ? (alphaStatus === "SIMULATED" ? "SIMULATED" : "PENDING")
      : (tier || alphaStatus || "CHECK");
    const tone = isPending ? "warn" : toneFor(label);
    const hasMetrics = a.sharpe !== null && a.sharpe !== undefined;
    const score = hasMetrics
      ? `S ${fmtFloat(a.sharpe)} / F ${fmtFloat(a.fitness)}`
      : `<span class="muted">WAITING CHECK</span>`;
    return `<div class="alpha-card ${kind === "ready" ? "ready" : "check"}">
      <div class="alpha-card-top">
        <span class="alpha-card-id"><b>${esc(a.platform_alpha_id || a.id)}</b>
          <span class="alpha-card-meta">${esc(a.region || "--")} · ${esc(a.universe || "--")} · ${esc(a.dataset_id || "--")}</span>
        </span>
        <span class="alpha-card-score">${score}</span>
      </div>
      <div class="alpha-card-expr">${esc(a.expression || "--")}</div>
      <div class="alpha-card-foot">
        ${badge(label, tone)}
        ${hasMetrics ? `<span>T ${fmtFloat(a.turnover, 3)}</span><span>Q ${fmtFloat(a.quality_score, 3)}</span>` : ""}
      </div>
    </div>`;
  }

  const ALPHA_LIST_LIMIT = 5;

  function renderAlpha(a) {
    if (!a) return;
    const counts = a.counts || {};
    const eligible = a.eligible_list && a.eligible_list.length
      ? a.eligible_list
      : (a.compliant || []).filter((item) => item.eligible);
    const eligibleTotal = num(counts.eligible) || eligible.length;
    // Keep the card list a short digest; the full set stays in the API.
    const eligibleShown = eligible.slice(0, ALPHA_LIST_LIMIT);
    const pool = (a.check_pool || []).slice(0, ALPHA_LIST_LIMIT);
    const poolTotal = num(counts.check_pool) || (a.check_pool || []).length;

    const blocks = [];
    if (eligibleShown.length) {
      blocks.push(`<div class="subhead">SUBMITTABLE</div>
        <div class="alpha-list">${eligibleShown.map((item) => alphaCard(item, "ready")).join("")}</div>
        ${eligibleTotal > eligibleShown.length ? `<div class="panel-note">展示前 ${eligibleShown.length} 条,共 ${fmt(eligibleTotal)} 条可提交</div>` : ""}`);
    }
    if (pool.length) {
      blocks.push(`<div class="subhead">WAITING CHECK / NO HARD FAIL</div>
        <div class="alpha-list">${pool.map((item) => alphaCard(item, "check")).join("")}</div>
        ${poolTotal > pool.length ? `<div class="panel-note">展示前 ${pool.length} 条，共 ${fmt(poolTotal)} 条待检查</div>` : ""}`);
    }

    setHTML(
      "#alpha-body",
      `<div class="stat-rail two">
         <div class="stat-cell"><b class="good">${fmt(eligibleTotal)}</b><span>SUBMITTABLE</span></div>
         <div class="stat-cell"><b class="cyan">${fmt(poolTotal)}</b><span>CHECK POOL</span></div>
       </div>
       ${blocks.length ? blocks.join("") : `<div class="empty-state">
           <div class="glyph">[ ]</div>
           <div class="title">NO ALPHA IN CHECK POOL</div>
           <div class="sub">当前没有可提交或待检查的普通 Alpha</div>
         </div>`}`
    );

    const meta = $("#alpha-meta");
    if (meta) meta.textContent = `${fmt(eligibleTotal)} SUBMITTABLE · ${fmt(poolTotal)} CHECK`;
  }

  // -------------------------------------------------------------- superalpha

  function renderSuperalpha(s) {
    if (!s) return;
    const counts = s.variant_counts || {};
    const ready = (s.ready || [])
      .slice(0, 3)
      .map(
        (v) => `<div class="ready-item">
          <div class="ready-top">
            <span><b class="cyan">${esc(v.alpha_id || v.id)}</b> <span class="muted">${esc(v.region || "?")} · ${esc(v.universe || "?")}</span></span>
            <span class="ready-score">${fmtFloat(v.score, 3)}</span>
          </div>
          <div class="ready-sel wrap2">${esc(v.selection || "--")} <span class="muted">// ${esc(v.combo || "--")}</span></div>
        </div>`
      )
      .join("");

    const active = (s.active || [])
      .slice(0, 3)
      .map(
        (item) => `<div class="alpha-card ready">
          <div class="alpha-card-top">
            <span class="alpha-card-id"><b>${esc(item.platform_alpha_id || item.id)}</b>
              <span class="alpha-card-meta">${esc(item.combo || "--")}</span>
            </span>
            <span class="alpha-card-score">S ${fmtFloat(item.sharpe)} / F ${fmtFloat(item.fitness)}</span>
          </div>
          <div class="alpha-card-foot">
            <span>T ${fmtFloat(item.turnover, 3)}</span>
            <span>RET ${fmtFloat(item.returns, 3)}</span>
            ${badge("ACTIVE", "good")}
          </div>
        </div>`
      )
      .join("");

    const last = (s.submit_attempts || [])[0];
    const lastTone = toneFor(last?.result_status || last?.status);
    const lastText = last?.reason || (lastTone === "good" ? "submitted to platform" : "no reason recorded");
    const lastSubmit = last
      ? `<div class="feed-row">
          <span class="feed-time">${esc((last.created_at_cst || "--").slice(-5))}</span>
          <span class="feed-dot ${lastTone === "good" ? "good" : "bad"}"></span>
          <span class="feed-main"><span class="feed-title" title="${esc(lastText)}">${esc(lastText)}</span></span>
          ${badge(last.result_status || last.status, lastTone)}
        </div>`
      : `<div class="empty">no submit attempts</div>`;

    setHTML(
      "#superalpha-body",
      `<div class="stat-rail">
         <div class="stat-cell"><b class="good">${fmt(counts.READY)}</b><span>READY</span></div>
         <div class="stat-cell"><b class="good">${fmt(s.active_count)}</b><span>ACTIVE</span></div>
         <div class="stat-cell"><b class="${num(s.today?.failed) ? "warn" : "good"}">${fmt(s.today?.succeeded)}</b><span>OK / ${fmt(s.today?.failed)} FAIL</span></div>
       </div>
       <div class="subhead">READY / TOP 3</div>
       ${ready || `<div class="empty">no READY variants</div>`}
       <div class="subhead">ACTIVE</div>
       ${active ? `<div class="alpha-list">${active}</div>` : `<div class="empty">no ACTIVE superalpha</div>`}
       <div class="subhead">LAST SUBMIT</div>
       <div class="feed">${lastSubmit}</div>`
    );

    const meta = $("#superalpha-meta");
    if (meta) meta.textContent = `${fmt(counts.READY)} READY · ${fmt(s.active_count)} ACTIVE · QUEUE ${fmt(counts.QUEUED)}`;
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
      .slice(0, 3)
      .map(
        (c) => `<div class="feed-row">
          <span class="feed-time">${badge(c.tier, c.tier === "A" ? "good" : "warn")}</span>
          <span class="feed-dot cyan"></span>
          <span class="feed-main">
            <span class="feed-title">${esc(c.dataset_id || "--")}</span>
            <span class="feed-sub">S ${fmtFloat(c.sharpe)} · F ${fmtFloat(c.fitness)} · Q ${fmtFloat(c.quality_score, 3)}</span>
          </span>
          <span class="feed-status">${esc(c.pool || "")}</span>
        </div>`
      )
      .join("");

    // Show the date whenever a record is not from today, otherwise a 22:15
    // entry from yesterday looks like it happened today.
    const todayCst = new Date().toLocaleDateString("en-CA", { timeZone: "Asia/Shanghai" }).slice(5);
    const stamp = (raw) => {
      const value = String(raw || "--");
      return value.slice(0, 5) === todayCst ? value.slice(-5) : value;
    };

    const recent = (s.recent || [])
      .slice(0, 3)
      .map((x) => {
        const tone = toneFor(x.status);
        const dot = tone === "good" ? "good" : tone === "warn" ? "warn" : tone === "bad" ? "bad" : "";
        return `<div class="feed-row">
          <span class="feed-time">${esc(stamp(x.submitted_at_cst || x.created_at_cst))}</span>
          <span class="feed-dot ${dot}"></span>
          <span class="feed-main">
            <span class="feed-title">${esc(x.tier || "?")} · ${esc(x.status || "?")}</span>
            <span class="feed-sub" title="${esc(x.reject_reason || "")}">${esc(x.reject_reason || "no rejection reason")}</span>
          </span>
        </div>`;
      })
      .join("");

    const cutoff = s.cutoff_reached === null || s.cutoff_reached === undefined
      ? "UNKNOWN"
      : s.cutoff_reached
        ? "REACHED"
        : "OPEN";

    const sa = s.superalpha || {};
    const saTotal = num(sa.total);
    const saMax = num(sa.daily_max, 1);
    const saPercent = saMax ? (saTotal / saMax) * 100 : 0;
    const saTone = saTotal >= saMax ? "warn" : "good";
    const superCandidates = (sa.ready || [])
      .slice(0, 3)
      .map(
        (v) => `<div class="feed-row">
          <span class="feed-time">${badge("SA", "good")}</span>
          <span class="feed-dot cyan"></span>
          <span class="feed-main">
            <span class="feed-title">${esc(v.region || "--")} · ${esc(v.alpha_id || "--")}</span>
            <span class="feed-sub" title="${esc(v.selection || v.combo || "")}">SCOPE ${fmtFloat(v.score, 3)} · ${esc(v.combo || "--")}</span>
          </span>
        </div>`
      )
      .join("");
    const superRecent = (sa.recent || [])
      .slice(0, 3)
      .map((x) => {
        const tone = toneFor(x.result_status || x.status);
        const dot = tone === "good" ? "good" : tone === "warn" ? "warn" : tone === "bad" ? "bad" : "";
        return `<div class="feed-row">
          <span class="feed-time">${esc(stamp(x.created_at_cst))}</span>
          <span class="feed-dot ${dot}"></span>
          <span class="feed-main">
            <span class="feed-title">${esc(x.result_status || x.status || "?")}</span>
            <span class="feed-sub" title="${esc(x.reason || "")}">${esc(x.reason || "no reason recorded")}</span>
          </span>
        </div>`;
      })
      .join("");

    setHTML(
      "#submission-body",
      `<div class="kv"><span class="k">CUTOFF</span><span class="v">${esc(s.cutoff_at_cst || "--")} · ${esc(cutoff)}</span></div>
       <div class="kv"><span class="k">RESET</span><span class="v">${esc(s.cycle_end_cst || "--")} · ${esc(duration(s.seconds_to_reset))}</span></div>
       <div class="submission-grid">
         <div class="submission-col">
           <div class="big-stat">
             <strong class="${tone}">${fmt(total)}</strong>
             <span>/ ${fmt(dailyMax)} ALPHA TODAY</span>
           </div>
           ${bar(percent, total >= dailyMax ? "warn" : "")}
           <div class="subhead">CANDIDATES</div>
           <div class="feed">${candidates || `<div class="empty">no tier A/B candidate right now</div>`}</div>
           <div class="subhead">RECENT</div>
           <div class="feed">${recent || `<div class="empty">no submission records</div>`}</div>
         </div>
         <div class="submission-col">
           <div class="big-stat">
             <strong class="${saTone}">${fmt(saTotal)}</strong>
             <span>/ ${fmt(saMax)} SUPERALPHA · ${esc((sa.platform_day || "").slice(5) || "--")} ET</span>
           </div>
           ${bar(saPercent, saTone)}
           <div class="subhead">CANDIDATES</div>
           <div class="feed">${superCandidates || `<div class="empty">no READY superalpha</div>`}</div>
           <div class="subhead">RECENT</div>
           <div class="feed">${superRecent || `<div class="empty">no superalpha submissions</div>`}</div>
         </div>
       </div>`
    );

    const meta = $("#submission-meta");
    if (meta) meta.textContent = `ALPHA ${fmt(total)}/${fmt(dailyMax)} · SUPER ${fmt(saTotal)}/${fmt(saMax)} · ${cutoff}`;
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

  async function refreshAlpha() {
    try {
      state.alpha = await getJSON("/api/alpha");
      renderAlpha(state.alpha);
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
      refreshAlpha();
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
    renderAlpha(state.alpha);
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

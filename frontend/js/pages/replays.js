/* 预写重放台 · 崩溃重放（开跑灯 / 封印闸） */
(function () {
  const api = "/api/replays";
  const title = "崩溃重放";
  const $ = (id) => document.getElementById(id);
  let lastView = null;

  async function refresh() {
    const rows = await WR.get(api);
    WR.renderTable(document.getElementById("data-table"), rows.items || [], ['id', 'status', 'replay_no', 'brief']);
    const sum = await WR.get(api + "/summary");
    document.getElementById("summary-box").textContent = JSON.stringify(sum, null, 2);
  }

  // ------------------------------------------------------------------
  // 崩溃重放详情：开跑灯 / 齐套 / 封印徽（三页同读 seal_svc 事实源）
  // ------------------------------------------------------------------
  function renderDetail(d) {
    lastView = d;
    const lamp = $("run-lamp");
    const on = !!(d && d.lamp_on === true);
    if (lamp) {
      lamp.className = "lamp " + (on ? "on" : "off");
      lamp.dataset.lamp = on ? "on" : "off";
    }
    const lampText = $("run-lamp-text");
    if (lampText) lampText.textContent = "开跑灯：" + (d && d.lamp ? d.lamp : (on ? "亮" : "灭"));

    $("replay-seal-badge").innerHTML = d ? WR.badgeHtml(d.badges) : "";

    const ready = $("replay-ready");
    if (ready) {
      if (!d || d.found === false) {
        ready.textContent = "找不到重放单";
        ready.className = "chip warn";
      } else if (d.runnable) {
        ready.textContent = "齐套可开跑";
        ready.className = "chip ok";
      } else if (d.code === "SEAL_ROLLBACK_DENIED" || d.code === "REPLAY_START_DENIED") {
        ready.textContent = "封印拒回退 · 不开跑";
        ready.className = "chip warn";
      } else {
        ready.textContent = "齐套不齐 · 不开跑";
        ready.className = "chip warn";
      }
    }
    const countLine = $("run-count-line");
    if (countLine) countLine.textContent = "开跑计数 " + ((d && d.run_count) || 0);
    $("replay-kit").innerHTML = d ? WR.kitChecksHtml(d.kit_checks) : "";
    WR.renderReason($("replay-reason"), d ? d.reason : "", d && d.runnable ? "ok" : "deny");
    const out = $("replay-detail-out");
    if (out && d) { out.classList.remove("hidden"); out.textContent = JSON.stringify(d, null, 2); }
  }

  async function loadDetail() {
    const replayNo = $("detail-replay-no").value.trim() || "RPL-01";
    const lsnRaw = $("detail-redo-lsn").value.trim();
    const q = new URLSearchParams({ replay_no: replayNo });
    if (lsnRaw !== "") q.set("redo_lsn", lsnRaw);
    const d = await WR.get("/api/seal/replay-detail?" + q.toString());
    renderDetail(d);
    return d;
  }

  function renderReplayBoard(board) {
    const box = $("replay-board");
    if (!box) return;
    const rows = board.replays || [];
    if (!rows.length) { box.innerHTML = '<p class="muted">暂无重放边</p>'; return; }
    box.innerHTML = '<table class="seal-table"><thead><tr>'
      + "<th>重放单</th><th>检查点</th><th>状态</th><th>详情起点</th><th>开跑灯</th><th>封印</th><th>计数</th><th>判定</th>"
      + "</tr></thead><tbody>" + rows.map((r) => {
        const lamp = '<span class="lamp ' + (r.lamp_on ? "on" : "off") + '" style="padding:2px 10px;font-size:.78rem">'
          + '<span class="lamp-dot" style="width:10px;height:10px"></span>' + WR.esc(r.lamp || (r.lamp_on ? "亮" : "灭")) + "</span>";
        return '<tr class="' + (r.sealed ? "seal-row-active" : "seal-row-lifted") + '">'
          + "<td><b>" + WR.esc(r.replay_no) + "</b></td>"
          + "<td>" + WR.esc(r.ckpt_no || "—") + "</td>"
          + "<td>" + WR.chipForStatus(r.status) + "</td>"
          + "<td>" + WR.fmtLsn(r.start_redo_lsn) + (r.baseline_redo_lsn != null ? ' <span class="muted">/基线 ' + WR.fmtLsn(r.baseline_redo_lsn) + "</span>" : "") + "</td>"
          + "<td>" + lamp + "</td>"
          + "<td>" + WR.badgeHtml(r.badges) + "</td>"
          + "<td>" + (r.run_count || 0) + "</td>"
          + '<td class="reason-cell' + (r.runnable ? " ok-cell" : "") + '">' + WR.esc(r.reason || "") + "</td>"
          + "</tr>";
      }).join("") + "</tbody></table>";
  }

  async function loadBoard() {
    const board = await WR.get("/api/seal/board");
    renderReplayBoard(board);
    return board;
  }

  function bindSealCard() {
    const detailBtn = $("btn-replay-detail");
    if (detailBtn) detailBtn.onclick = () => loadDetail().catch((e) => WR.flash(e, true));
    const runBtn = $("btn-run-replay");
    if (runBtn) runBtn.onclick = async () => {
      const replayNo = $("detail-replay-no").value.trim() || "RPL-01";
      const lsnRaw = $("detail-redo-lsn").value.trim();
      const body = { replay_no: replayNo };
      if (lsnRaw !== "") body.redo_lsn = Number(lsnRaw);
      runBtn.disabled = true;
      try {
        const res = await WR.post("/api/replays/run", body);
        if (res && res.detail) renderDetail(res.detail);
        else await loadDetail();
        WR.flash("重放 " + replayNo + " 已开跑（计数 " + (res.run_count || 0) + "），开跑灯点亮", false);
        await Promise.all([loadBoard().catch(() => {}), refresh().catch(() => {})]);
      } catch (ex) {
        const data = ex.data || {};
        if (data.detail) renderDetail(data.detail);
        else renderDetail(lastView);
        // 失败测乙的页面落点：灯保持灭、拒因可见、计数不涨。
        WR.flash(ex.message || "开跑被封印闸/齐套闸拒绝", true);
        await loadBoard().catch(() => {});
      } finally {
        runBtn.disabled = false;
      }
    };
  }

  function bind() {
    WR.wireChrome();
    document.getElementById("btn-refresh").onclick = () => refresh().catch((e) => WR.flash(e, true));
    document.getElementById("action-form").onsubmit = async (e) => {
      e.preventDefault();
      try {
        const fd = new FormData(e.target);
        const body = {};
        fd.forEach((v, k) => { body[k] = v; });
        await WR.post(api, body);
        WR.flash(title + "已写入", false);
        e.target.reset();
        await refresh();
        await loadBoard().catch(() => {});
      } catch (ex) { WR.flash(ex, true); }
    };
    document.getElementById("btn-cross").onclick = async () => {
      try {
        const ref = document.getElementById("cross-ref").value.trim();
        const out = await WR.get("/api/gate/snapshot?ref=" + encodeURIComponent(ref));
        document.getElementById("cross-out").textContent = JSON.stringify(out, null, 2);
        WR.renderReadiness(document.getElementById("readiness-box"), out.readiness);
      } catch (ex) { WR.flash(ex, true); }
    };

    const bp = document.getElementById("btn-probe");
    if (bp) bp.onclick = async () => {
      try {
        const body = { hex: document.getElementById("probe-hex").value.trim() };

        const out = await WR.post("/api/wal/replay", body);
        document.getElementById("probe-out").textContent = JSON.stringify(out, null, 2);
      } catch (ex) { WR.flash(ex, true); }
    };

    bindSealCard();
    // 开场即读 RPL-01 现行起点：种子局面封印在押、LSN=101 齐套，灯应亮、封印徽唯一。
    loadDetail().catch((e) => WR.flash(e, true));
    loadBoard().catch((e) => WR.flash(e, true));
  }
  function start() {
    bind();
    setTimeout(async () => {
      try { await WR.boot(title); await refresh(); }
      catch (e) { WR.flash(e, true); }
    }, 50);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();

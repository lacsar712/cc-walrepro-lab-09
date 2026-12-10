/* 预写重放台 · 检查点钉（含升正封印回退闸） */
(function () {
  const api = "/api/checkpoints";
  const title = "检查点钉";
  const $ = (id) => document.getElementById(id);
  let boardCache = null;

  async function refresh() {
    const rows = await WR.get(api);
    WR.renderTable(document.getElementById("data-table"), rows.items || [], ['id', 'status', 'ckpt_no', 'brief']);
    const sum = await WR.get(api + "/summary");
    document.getElementById("summary-box").textContent = JSON.stringify(sum, null, 2);
  }

  // ------------------------------------------------------------------
  // 升正封印 · 检查点边
  // ------------------------------------------------------------------
  function edgeFor(ckptNo) {
    if (!boardCache) return null;
    return (boardCache.checkpoints || []).find((c) => c.ckpt_no === ckptNo) || null;
  }

  function renderSealStrip(board) {
    const box = $("seal-strip");
    if (!box) return;
    const rows = board.checkpoints || [];
    const sum = board.summary || {};
    const summary = $("pin-board-summary");
    if (summary) {
      summary.innerHTML = "在押封印 <b>" + (sum.seal_active || 0) + "</b> · 解除 <b>" + (sum.seal_lifted || 0)
        + "</b> · 回退拦截 <b>" + (sum.denied_attempts || 0) + "</b> · 重放运行 <b>" + (sum.replay_runs || 0) + "</b>";
    }
    if (!rows.length) { box.innerHTML = '<p class="muted">暂无检查点边</p>'; return; }
    box.innerHTML = '<table class="seal-table"><thead><tr>'
      + "<th>检查点</th><th>库</th><th>现行起点</th><th>封印状态</th><th>封印基线</th><th>最近回退影子</th><th>封印拒因 / 判定</th>"
      + "</tr></thead><tbody>" + rows.map((c) => {
        const active = !!c.sealed;
        const reason = c.gate_reason || (c.seal && c.seal.reject_reason) || "";
        const shadow = c.shadow_redo_lsn != null
          ? '<span class="shadow-tag">LSN ' + WR.fmtLsn(c.shadow_redo_lsn) + "（未当现行）</span>"
          : '<span class="muted">—</span>';
        return '<tr class="' + (active ? "seal-row-active" : "seal-row-lifted") + '">'
          + "<td><b>" + WR.esc(c.ckpt_no) + "</b><br><span class=\"muted\">" + WR.esc(c.seg_no || "") + " · " + WR.esc(c.status || "") + "</span></td>"
          + "<td>" + WR.esc(c.inst_code || "—") + "</td>"
          + "<td><b>" + WR.fmtLsn(c.redo_lsn) + "</b></td>"
          + "<td>" + WR.badgeHtml(c.badges) + "</td>"
          + "<td>" + (c.seal && c.seal.baseline_redo_lsn != null ? WR.fmtLsn(c.seal.baseline_redo_lsn) : "—") + "</td>"
          + "<td>" + shadow + "</td>"
          + '<td class="reason-cell' + (active ? "" : " ok-cell") + '">' + WR.esc(reason || "封印已解除，可重钉起点") + "</td>"
          + "</tr>";
      }).join("") + "</tbody></table>";
  }

  function fillPinSelect(board, prefer) {
    const sel = $("pin-ckpt-no");
    if (!sel) return;
    const wanted = prefer || sel.value || "CKPT-01";
    sel.innerHTML = (board.checkpoints || []).map((c) =>
      '<option value="' + WR.esc(c.ckpt_no) + '">' + WR.esc(c.ckpt_no)
      + "（" + WR.esc(c.inst_code || "—") + " · 现行 LSN " + WR.fmtLsn(c.redo_lsn) + "）</option>"
    ).join("");
    if ([...sel.options].some((o) => o.value === wanted)) sel.value = wanted;
    syncPinContext();
  }

  function syncPinContext() {
    const sel = $("pin-ckpt-no");
    if (!sel) return;
    const edge = edgeFor(sel.value);
    $("pin-current-lsn").value = edge ? WR.fmtLsn(edge.redo_lsn) : "—";
    $("pin-seal-badge").innerHTML = edge ? WR.badgeHtml(edge.badges) : "";
    const meta = $("pin-seal-meta");
    if (edge && edge.seal) {
      const s = edge.seal;
      meta.innerHTML = "封印号 <b>" + WR.esc(s.seal_no || "—") + "</b> · 升正主行 <b>" + WR.esc(s.promo_no || "—")
        + "</b> · 状态 <b>" + WR.esc(s.state || "") + "</b> · 基线来源 <b>" + WR.esc(s.baseline_source || "—")
        + "</b> · 基线 LSN <b>" + WR.fmtLsn(s.baseline_redo_lsn) + "</b>";
      WR.renderReason($("pin-reason"), s.reject_reason || "升正封印在押，重做起点不准回退", "");
    } else if (edge) {
      meta.textContent = "当前没有在押升正封印：封印徽与可回退徽互斥，此刻只显示“可回退”。";
      WR.renderReason($("pin-reason"), "封印已解除，热修窗口内允许把重做起点重钉到更小值。", "ok");
    } else {
      meta.textContent = "";
      WR.renderReason($("pin-reason"), "", "");
    }
  }

  async function loadSealBoard(prefer) {
    const board = await WR.get("/api/seal/board");
    boardCache = board;
    renderSealStrip(board);
    fillPinSelect(board, prefer);
    return board;
  }

  function showPinResult(res, denied) {
    const out = $("pin-out");
    if (out) {
      out.classList.remove("hidden");
      out.textContent = JSON.stringify(res, null, 2);
    }
    if (res && res.badges) $("pin-seal-badge").innerHTML = WR.badgeHtml(res.badges);
    if (denied || (res && res.ok === false)) {
      WR.renderReason($("pin-reason"), (res && res.reason) || "重钉被升正封印闸拒绝", "deny");
    } else if (res && res.seal) {
      WR.renderReason($("pin-reason"), res.reason || (res.seal.reject_reason || ""), "ok");
    }
  }

  function bindSealCard() {
    const sel = $("pin-ckpt-no");
    if (sel) sel.addEventListener("change", () => { $("pin-out").classList.add("hidden"); syncPinContext(); });
    const refreshBtn = $("btn-seal-board-refresh");
    if (refreshBtn) refreshBtn.onclick = () => loadSealBoard($("pin-ckpt-no").value)
      .then(() => WR.flash("封印联板已刷新", false))
      .catch((e) => WR.flash(e, true));
    const pinBtn = $("btn-pin-start");
    if (pinBtn) pinBtn.onclick = async () => {
      const ckptNo = sel.value;
      const raw = $("pin-redo-lsn").value.trim();
      const payload = { ckpt_no: ckptNo, redo_lsn: raw === "" ? null : Number(raw) };
      pinBtn.disabled = true;
      try {
        const res = await WR.post("/api/seal/pin", payload);
        showPinResult(res, false);
        WR.flash("检查点 " + ckptNo + " 起点已钉到 LSN " + WR.fmtLsn(res.current_redo_lsn), false);
        $("pin-redo-lsn").value = "";
        await Promise.all([loadSealBoard(ckptNo), refresh().catch(() => {})]);
      } catch (ex) {
        const data = ex.data || {};
        showPinResult(data, true);
        // 失败测甲的页面落点：拒因必须在卡片里读得到，而不只是顶部 flash。
        WR.flash(ex.message || "重钉起点被封印闸拒绝", true);
        try { await loadSealBoard(ckptNo); } catch (e2) { /* 板刷新失败不覆盖拒因 */ }
      } finally {
        pinBtn.disabled = false;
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
        await loadSealBoard($("pin-ckpt-no") ? $("pin-ckpt-no").value : "CKPT-01").catch(() => {});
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

        const out = await WR.post("/api/wal/checkpoint", body);
        document.getElementById("probe-out").textContent = JSON.stringify(out, null, 2);
      } catch (ex) { WR.flash(ex, true); }
    };

    bindSealCard();
    loadSealBoard("CKPT-01").catch((e) => WR.flash(e, true));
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

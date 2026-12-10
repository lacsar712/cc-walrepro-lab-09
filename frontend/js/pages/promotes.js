/* 预写重放台 · 升正放行（升正封印账册） */
(function () {
  const api = "/api/promotes";
  const title = "升正放行";
  const $ = (id) => document.getElementById(id);

  async function refresh() {
    const rows = await WR.get(api);
    WR.renderTable(document.getElementById("data-table"), rows.items || [], ['id', 'status', 'promo_no', 'brief']);
    const sum = await WR.get(api + "/summary");
    document.getElementById("summary-box").textContent = JSON.stringify(sum, null, 2);
  }

  // ------------------------------------------------------------------
  // 升正封印账册：主行 / 封印边 / 一致性
  // ------------------------------------------------------------------
  function ledgerBadge(entry) {
    // 账册表里：在押 -> 唯一封印徽；已解除/历史 -> 中性状态 chip（不与封印徽并写）。
    if (entry.sealed || entry.state === "封印中") {
      return WR.badgeHtml({ seal: entry.seal_mark || "升正封印", rollback: null });
    }
    return '<span class="chip" data-badge="lifted">' + WR.esc(entry.state || "已解除") + "</span>";
  }

  function renderLedger(board) {
    const box = $("seal-ledger");
    if (!box) return;
    const entries = board.seals || [];
    const sum = board.summary || {};
    const summary = $("seal-ledger-summary");
    if (summary) {
      summary.innerHTML = "封印在押 <b>" + (sum.seal_active || 0) + "</b> · 已解除 <b>" + (sum.seal_lifted || 0)
        + "</b> · 回退拦截 <b>" + (sum.denied_attempts || 0) + "</b>";
    }
    if (!entries.length) { box.innerHTML = '<p class="muted">账册里还没有封印行，点“盖印落封”落下升正封印。</p>'; return; }
    box.innerHTML = '<table class="seal-table"><thead><tr>'
      + "<th>封印号</th><th>升正主行</th><th>检查点</th><th>库</th><th>基线 LSN</th><th>印记/状态</th><th>账实</th>"
      + "</tr></thead><tbody>" + entries.map((e) => {
        const active = !!(e.sealed || e.state === "封印中");
        const consistent = e.consistent !== false;
        return '<tr class="' + (active ? "seal-row-active" : "seal-row-lifted") + '">'
          + "<td>" + WR.esc(e.seal_no || "—") + "</td>"
          + "<td><b>" + WR.esc(e.promo_no || "—") + "</b><br><span class=\"muted\">" + WR.esc(e.verify_no || "") + "</span></td>"
          + "<td>" + WR.esc(e.ckpt_no || "—") + "</td>"
          + "<td>" + WR.esc(e.inst_code || "—") + "</td>"
          + "<td>" + WR.fmtLsn(e.baseline_redo_lsn) + "</td>"
          + "<td>" + ledgerBadge(e) + '<div class="muted" style="margin-top:4px">' + WR.esc(e.seal_mark || "") + "</div></td>"
          + '<td>' + (consistent
              ? '<span class="chip ok">账实一致</span>'
              : '<span class="chip warn">账实不符：回退影子不得当现行</span>') + "</td>"
          + "</tr>";
      }).join("") + "</tbody></table>";
  }

  async function loadLedger() {
    const board = await WR.get("/api/seal/board");
    renderLedger(board);
    return board;
  }

  async function refreshPromoBadge() {
    const promoNo = $("seal-promo-no").value.trim() || "PRM-01";
    try {
      const st = await WR.get("/api/seal/status?ref=" + encodeURIComponent(promoNo));
      const slot = $("seal-promo-badge");
      if (slot) slot.innerHTML = WR.badgeHtml(st.badges);
      return st;
    } catch (e) { /* 未登录等场景由 boot 跳登录 */ return null; }
  }

  function showOut(res) {
    const out = $("seal-ledger-out");
    if (!out) return;
    out.classList.remove("hidden");
    out.textContent = JSON.stringify(res, null, 2);
  }

  function bindSealLedger() {
    const applyBtn = $("btn-apply-seal");
    if (applyBtn) applyBtn.onclick = async () => {
      const promoNo = $("seal-promo-no").value.trim();
      const mark = $("seal-mark-text").value.trim() || "升正封印";
      applyBtn.disabled = true;
      try {
        const res = await WR.post("/api/seal/apply", { promo_no: promoNo, seal_mark: mark });
        showOut(res);
        if (res && res.seal && res.seal.badges) $("seal-promo-badge").innerHTML = WR.badgeHtml(res.seal.badges);
        WR.flash("升正 " + promoNo + " 已盖印落封，三页封印同显", false);
        await Promise.all([loadLedger().catch(() => {}), refresh().catch(() => {})]);
      } catch (ex) {
        showOut(ex.data || { error: ex.message });
        WR.flash(ex.message || "盖印失败", true);
      } finally {
        applyBtn.disabled = false;
      }
    };
    const liftBtn = $("btn-lift-seal");
    if (liftBtn) liftBtn.onclick = async () => {
      const promoNo = $("seal-promo-no").value.trim();
      liftBtn.disabled = true;
      try {
        const res = await WR.post("/api/seal/lift", { promo_no: promoNo });
        showOut(res);
        if (res && res.seal && res.seal.badges) $("seal-promo-badge").innerHTML = WR.badgeHtml(res.seal.badges);
        WR.flash(res.code === "NO_ACTIVE_SEAL" ? "当前没有在押封印" : "封印已解除，检查点钉与重放详情两侧才允许重钉起点", false);
        await Promise.all([loadLedger().catch(() => {}), refresh().catch(() => {})]);
      } catch (ex) {
        showOut(ex.data || { error: ex.message });
        WR.flash(ex.message || "解除封印失败", true);
      } finally {
        liftBtn.disabled = false;
      }
    };
    const refreshBtn = $("btn-seal-ledger-refresh");
    if (refreshBtn) refreshBtn.onclick = () => Promise.all([loadLedger(), refreshPromoBadge()])
      .then(() => WR.flash("封印账册已刷新", false)).catch((e) => WR.flash(e, true));
    const promoInput = $("seal-promo-no");
    if (promoInput) promoInput.addEventListener("change", refreshPromoBadge);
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
        await loadLedger().catch(() => {});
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

    const bp = document.getElementById("btn-promote");
    if (bp) bp.onclick = async () => {
      try {
        const out = await WR.post("/api/gate/promote-check", { verify_no: document.getElementById("verify-no").value.trim() });
        document.getElementById("probe-out").textContent = JSON.stringify(out, null, 2);
      } catch (ex) { WR.flash(ex, true); }
    };

    bindSealLedger();
    loadLedger().catch((e) => WR.flash(e, true));
    refreshPromoBadge().catch(() => {});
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

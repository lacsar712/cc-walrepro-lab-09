window.WR = {
  tokenKey: "walrepro_token",
  getToken() { try { return sessionStorage.getItem(this.tokenKey) || ""; } catch (err) { return ""; } },
  setToken(token) {
    try {
      if (token) sessionStorage.setItem(this.tokenKey, token);
      else sessionStorage.removeItem(this.tokenKey);
    } catch (err) { /* 会话存储不可用时仍依赖登录接口返回 */ }
  },
  headers(extra) {
    const h = Object.assign({}, extra || {});
    const token = this.getToken();
    if (token) h["X-Walrepro-Token"] = token;
    return h;
  },
  wireChrome() {
    const btn = document.getElementById("btn-logout");
    if (btn && !btn.dataset.bound) {
      btn.dataset.bound = "1";
      btn.onclick = async () => {
        try { await this.post("/api/logout", {}); } catch (err) { /* 退出失败也回登录页 */ }
        this.setToken("");
        location.href = "/login";
      };
    }
    document.querySelectorAll("aside.wr-drawer a").forEach((a) => {
      const href = a.getAttribute("href") || "";
      if (href && location.pathname.endsWith(href)) a.classList.add("active");
    });
  },
  chipForStatus(st) {
    const s = String(st || "");
    const bad = ["撕裂", "截断", "校验坏", "缺口", "未过", "阻塞", "失败"];
    const good = ["通过", "已升正", "完好", "已重放", "已钉", "已装载", "在册"];
    if (bad.some((x) => s.indexOf(x) >= 0)) return '<span class="chip warn">' + s + "</span>";
    if (good.some((x) => s.indexOf(x) >= 0)) return '<span class="chip ok">' + s + "</span>";
    return '<span class="chip">' + s + "</span>";
  },
  async boot(title) {
    this.wireChrome();
    let me = null;
    try { me = await this.get("/api/me"); } catch (err) { me = null; }
    if (!me || !me.user) { location.href = "/login"; return; }
    const banner = document.getElementById("session-banner");
    if (banner) banner.textContent = me.user.username + " · " + me.user.role + (title ? " · " + title : "");
    if (me.user.role !== "dispatcher") {
      document.querySelectorAll("[data-write-only]").forEach((el) => {
        el.style.opacity = 0.55;
        el.querySelectorAll("input,button,select,textarea").forEach((node) => { node.disabled = true; });
      });
    }
    this.renderChainHint();
  },
  renderChainHint() {
    const box = document.getElementById("triage-hint");
    if (!box) return;
    this.get("/api/gate/triage").then((data) => {
      if (!data.items || !data.items.length) {
        box.innerHTML = '<span class="chip ok">当前没有阻断提示</span>';
        return;
      }
      box.innerHTML = "<p class=\"muted\">共 " + data.count + " 条</p><ul>" +
        data.items.slice(0, 12).map((item) => "<li>" + this.chipForStatus(item.kind) + " " + this.esc(item.ref) + " · " + this.esc(item.text) + "</li>").join("") +
        "</ul>";
    }).catch((err) => { box.textContent = err.message || String(err); });
  },
  renderReadiness(el, readiness) {
    if (!el || !readiness) return;
    el.innerHTML = "<p>" + (readiness.summary_zh || "") + "</p>" + (readiness.checks || []).map((c) =>
      '<div class="chip ' + (c.ok ? "ok" : "warn") + '">' + this.esc(c.title) + "：" + (c.ok ? "可继续" : "阻断") + '</div> <span class="muted">' + this.esc(c.detail) + "</span><br/>"
    ).join("");
  },
  async get(url) {
    const r = await fetch(url, { credentials: "same-origin", headers: this.headers() });
    if (r.status === 401) { this.setToken(""); location.href = "/login"; throw new Error("未登录"); }
    return r.json();
  },
  async post(url, body) {
    const r = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: this.headers({ "Content-Type": "application/json" }),
      body: JSON.stringify(body || {})
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
      // 把结构化拒因挂在 error.data 上，页面可直接渲染封印拒绝载荷。
      const err = new Error(data.error || data.reason || ("HTTP " + r.status));
      err.status = r.status;
      err.data = data;
      throw err;
    }
    return data;
  },
  async api(method, url, body) {
    if (method === "GET") return this.get(url);
    const data = await this.post(url, body);
    if (data.token) this.setToken(data.token);
    return data;
  },
  renderTable(el, rows, prefer) {
    if (!el) return;
    if (!rows || !rows.length) { el.innerHTML = "<p class=\"muted\">暂无数据</p>"; return; }
    const keys = prefer && prefer.length ? [...new Set(prefer.concat(Object.keys(rows[0])))] : Object.keys(rows[0]);
    el.innerHTML = "<table><thead><tr>" + keys.map((k) => "<th>" + this.esc(k) + "</th>").join("") + "</tr></thead><tbody>" +
      rows.map((row) => "<tr>" + keys.map((k) => {
        if (k === "status") return "<td>" + WR.chipForStatus(row[k]) + "</td>";
        const val = row[k];
        return "<td>" + (val === undefined || val === null ? "" : this.esc(val)) + "</td>";
      }).join("") + "</tr>").join("") + "</tbody></table>";
  },
  flash(msg, err) {
    const bar = document.getElementById("flash-bar");
    const text = String(msg && msg.message ? msg.message : msg);
    if (!bar) { alert(text); return; }
    bar.classList.remove("hidden");
    bar.classList.toggle("err", !!err);
    bar.textContent = text;
  },
  // ------------------------------------------------------------------
  // 升正封印三页共用的展示原语：转义 / LSN 格式化 / 互斥徽章 / 开跑灯
  // ------------------------------------------------------------------
  esc(value) {
    if (value === null || value === undefined) return "";
    return String(value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  },
  fmtLsn(value) {
    if (value === null || value === undefined || value === "") return "—";
    const n = Number(value);
    if (!Number.isFinite(n)) return this.esc(value);
    if (Math.abs(n - Math.round(n)) < 1e-9) return String(Math.round(n));
    return String(Math.round(n * 1000) / 1000);
  },
  /**
   * 封印徽 / 可回退徽互斥渲染：
   * 只要封印在押（seal 文案非空），就只输出“升正封印”徽，绝不并写“可回退”。
   * 入参可以是后端 badges 对象，也可以是 replay_detail 视图。
   */
  badgeHtml(badges) {
    if (!badges) return "";
    let sealText = badges.seal != null ? badges.seal : badges.seal_badge_text;
    let rollText = badges.rollback != null ? badges.rollback : badges.rollback_badge_text;
    if (badges.sealed && !sealText) sealText = "升正封印";
    if (sealText) {
      return '<span class="badge seal-badge" data-badge="seal" title="升正封印在押：重做起点不准回退">'
        + this.esc(sealText) + "</span>";
    }
    if (rollText) {
      return '<span class="badge rollback-badge" data-badge="rollback" title="封印已解除：允许重钉起点">'
        + this.esc(rollText) + "</span>";
    }
    return "";
  },
  /** 开跑灯片段；视图字段 lamp_on / lamp_class / lamp / runnable。 */
  lampHtml(view) {
    const on = !!(view && (view.lamp_on === true || view.lamp_class === "on" || view.runnable === true));
    const text = view && view.lamp ? view.lamp : (on ? "亮" : "灭");
    return '<span class="lamp ' + (on ? "on" : "off") + '" data-lamp="' + (on ? "on" : "off") + '">'
      + '<span class="lamp-dot"></span><span class="lamp-text">开跑灯：' + this.esc(text) + "</span></span>";
  },
  /** 齐套检查清单。 */
  kitChecksHtml(checks) {
    if (!checks || !checks.length) return "";
    return '<div class="kit-list">' + checks.map((c) =>
      '<span class="kit-item ' + (c.ok ? "ok" : "bad") + '" title="' + this.esc(c.detail || "") + '">'
      + (c.ok ? "✓ " : "✕ ") + this.esc(c.name) + "</span>"
    ).join("") + "</div>";
  },
  /** 把结构化封印判定渲染进一个 reason 盒（成功/拒绝两种色调）。 */
  renderReason(box, text, kind) {
    if (!box) return;
    if (!text) { box.classList.add("hidden"); box.textContent = ""; box.className = "seal-reason hidden"; return; }
    box.classList.remove("hidden");
    box.className = "seal-reason " + (kind === "ok" ? "ok" : (kind === "deny" ? "deny" : ""));
    box.textContent = text;
  }
};
WR.wireChrome();

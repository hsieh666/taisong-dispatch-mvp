/* 桃園台崧物流內網派車看板前端（零外部依賴・安全跳脫・支援樂觀鎖與兩階段換車） */
(() => {
  const state = {
    orders: [],
    currentOrder: null,
    pendingConflict: null,
    draftItems: [],
  };

  const $ = (id) => document.getElementById(id);
  const esc = (v) =>
    String(v ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");

  const actor = () => ($("actorInput")?.value || "內勤調度員").trim();

  function toast(msg, isError = false) {
    const el = $("toast");
    el.textContent = msg;
    el.style.background = isError ? "#b91c1c" : "#0f172a";
    el.classList.remove("hidden");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.add("hidden"), 3600);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(data.detail || `HTTP ${res.status}`);
      err.status = res.status;
      err.code = data.code;
      err.latest = data.latest;
      throw err;
    }
    return data;
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      toast("已複製標準 LINE 派單文字，可直接貼回群組！");
    } catch {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      toast("已複製標準 LINE 派單文字！");
    }
  }

  // ---------------------------------------------------------------- Refresh Board
  async function loadBoard() {
    const params = new URLSearchParams();
    const q = $("searchInput").value.trim();
    const fleet = $("fleetFilter").value;
    if (q) params.set("q", q);
    if (fleet && fleet !== "全部") params.set("fleet_type", fleet);
    if ($("filterPost1630").checked) params.set("post_1630", "true");
    if ($("filterReturn").checked) params.set("has_return", "true");

    const [health, listRes] = await Promise.all([
      api("/api/health"),
      api(`/api/orders?${params.toString()}`),
    ]);

    renderHealth(health);
    state.orders = listRes.orders || [];
    renderBoard(state.orders);
  }

  function renderHealth(h) {
    const s = h.stats || {};
    $("kpiTotal").textContent = s.total_active ?? 0;
    $("kpiRed").textContent = s.red_alert_orders ?? 0;
    $("kpiUnacked").textContent = s.dispatched_unacked ?? 0;
    $("kpiPost1630").textContent = s.post_1630_count ?? 0;
    $("kpiHandoff").textContent = s.pending_handoff_count ?? 0;

    const pill = $("aiStatusPill");
    if (h.bonsai?.online) {
      pill.className = "pill pill-online";
      pill.textContent = "🟢 Bonsai 27B 本機在線";
      pill.title = h.bonsai.detail;
    } else {
      pill.className = "pill pill-muted";
      pill.textContent = "⚪ 本機 AI 離線（手動＋規則正常）";
      pill.title = h.bonsai?.detail || "離線自動降級";
    }
  }

  function renderBoard(orders) {
    const cols = {
      pending_verify: [],
      ready_dispatch: [],
      dispatched_unacked: [],
      changed_notify: [],
    };
    const secondary = [];

    for (const o of orders) {
      if (cols[o.status]) cols[o.status].push(o);
      else secondary.push(o);
    }

    for (const [key, list] of Object.entries(cols)) {
      $(`count-${key}`).textContent = list.length;
      const box = $(`col-${key}`);
      if (!list.length) {
        box.innerHTML = `<div class="empty-col">目前沒有派單</div>`;
      } else {
        box.innerHTML = list.map(renderCard).join("");
      }
    }

    $("secondarySummary").textContent = `共 ${secondary.length} 單`;
    const secGrid = $("secondaryGrid");
    secGrid.innerHTML = secondary.length
      ? secondary.map(renderCard).join("")
      : `<div class="empty-col">目前沒有出車中或已完成派單</div>`;
  }

  function renderCard(o) {
    const redAlerts = (o.guardrails || []).filter((g) => g.level === "red" && !g.resolved);
    const weightText = o.computed_weight
      ? `明細 ${o.computed_weight.toLocaleString()} kg`
      : o.stated_weight
      ? `${o.stated_weight.toLocaleString()} kg`
      : "未填重";

    const badges = [
      `<span class="badge badge-blue">v${esc(o.version)}</span>`,
      o.fleet_type && o.fleet_type !== "未指定"
        ? `<span class="badge">${esc(o.fleet_type)}</span>`
        : "",
      o.post_1630 ? `<span class="badge badge-purple">16:30後</span>` : "",
      o.has_return ? `<span class="badge badge-green">含回程</span>` : "",
      redAlerts.length ? `<span class="badge badge-red">紅燈 ${redAlerts.length}</span>` : "",
      o.has_pending_handoff ? `<span class="badge badge-orange">換車鎖定</span>` : "",
    ]
      .filter(Boolean)
      .join("");

    const tripHtml = (o.trips || [])
      .map((t) => {
        const leg = t.leg_type === "return" ? "回程" : "去程";
        const drv = t.driver || "待指派";
        const tag =
          t.handoff_status === "handoff_pending_cancel_ack"
            ? `🔒待${esc(t.driver)}取消`
            : esc(t.status);
        return `<div class="trip-mini"><span>${leg}・${esc(t.truck_type)}</span><span>${esc(drv)} (${tag})</span></div>`;
      })
      .join("");

    return `
      <article class="order-card ${redAlerts.length ? "has-red" : ""} ${
      o.has_pending_handoff ? "has-handoff" : ""
    }" data-order-id="${o.id}">
        <div class="card-top">
          <span class="card-no">${esc(o.order_no)}</span>
          <div class="card-badges">${badges}</div>
        </div>
        <div class="card-customer">${esc(o.customer || "（未填客戶）")}</div>
        <div class="card-route">${esc(o.origin || "？")} → ${esc(o.destination || "？")}</div>
        <div class="card-meta">
          <span>📅 ${esc(o.ship_date || "未定")}</span>
          <span>📦 ${esc(o.pallet_text || (o.stated_pieces ? o.stated_pieces + "件" : "未填"))}</span>
          <span>⚖️ ${esc(weightText)}</span>
        </div>
        ${
          redAlerts.length
            ? `<div class="card-alert">⛔ ${esc(redAlerts[0].title)}：${esc(redAlerts[0].message)}</div>`
            : ""
        }
        ${
          o.has_pending_handoff
            ? `<div class="card-handoff">🔒 兩階段換車進行中：原司機尚未確認取消，新司機待命鎖定</div>`
            : ""
        }
        ${tripHtml ? `<div class="card-trips">${tripHtml}</div>` : ""}
      </article>
    `;
  }

  // ---------------------------------------------------------------- Order Detail Drawer
  async function openOrder(orderId) {
    const order = await api(`/api/orders/${orderId}`);
    state.currentOrder = order;
    renderDrawer(order);
    $("detailDrawer").classList.remove("hidden");
  }

  function renderDrawer(o) {
    $("dOrderNo").textContent = o.order_no;
    $("dVersion").textContent = `v${o.version}`;
    $("dStatus").textContent = o.status_label;
    $("dStatus").className =
      "badge " +
      (o.unresolved_red_count
        ? "badge-red"
        : o.status === "changed_notify"
        ? "badge-purple"
        : o.status === "completed"
        ? "badge-green"
        : "badge-blue");
    $("dPost1630").classList.toggle("hidden", !o.post_1630);
    $("dSubtitle").textContent = `${o.customer}｜${o.origin} → ${o.destination}｜來源：${o.source}`;

    const grHtml = (o.guardrails || []).length
      ? o.guardrails
          .map((g) => {
            const cls = g.resolved
              ? "gr-resolved"
              : g.level === "red"
              ? "gr-red"
              : "gr-yellow";
            const icon = g.resolved ? "✅ 已覆核" : g.level === "red" ? "⛔ 紅燈阻擋" : "⚠️ 黃燈提醒";
            return `<div class="gr-item ${cls}">
              <div>
                <strong>${icon}｜${esc(g.title)}</strong>
                <div>${esc(g.message)}</div>
                ${g.resolution_note ? `<div><small>覆核備註：${esc(g.resolution_note)}</small></div>` : ""}
              </div>
            </div>`;
          })
          .join("")
      : `<div class="gr-item gr-resolved">✅ 全部決定性護欄檢查通過（無重量／日期／數量矛盾）</div>`;

    const verifySection =
      o.status === "pending_verify" || o.unresolved_red_count > 0
        ? `<div class="section-card">
            <h4>人工核對放行（確認無誤後才進入待派車）</h4>
            <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:8px;">
              <input id="verifyNoteInput" class="input" style="flex:1;min-width:200px;" placeholder="若有紅燈，請填寫確認說明（例：已電聯客戶以 4,029 kg 為準）" />
              <button class="btn btn-success" id="btnVerifyOrder">確認核對無誤 ➔ 待派車</button>
            </div>
          </div>`
        : "";

    const tripsHtml = (o.trips || []).length
      ? o.trips
          .map((t) => {
            const locked = t.handoff_status === "handoff_pending_cancel_ack";
            return `<div class="trip-card ${locked ? "handoff-locked" : ""}">
              <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;">
                <strong>車次 #${t.seq}［${t.leg_type === "return" ? "跨日回程" : "去程"}］${esc(t.truck_type)}（${esc(t.fleet_type)}）</strong>
                <span class="badge ${t.status === "completed" ? "badge-green" : "badge-blue"}">${esc(t.status)}</span>
              </div>
              <div class="muted" style="margin-top:4px;">
                日期：${esc(t.trip_date || "-")}｜${esc(t.origin)} → ${esc(t.destination)}｜${esc(t.load_note || "一般載運")}
              </div>
              <div style="margin-top:6px;font-size:13px;">
                目前司機：<strong>${esc(t.driver || "尚未指派")}</strong>
                ${t.previous_driver ? `<span class="muted">（前司機：${esc(t.previous_driver)} 已取消）</span>` : ""}
              </div>
              ${
                locked
                  ? `<div class="card-handoff" style="margin-top:8px;">
                      🔒 兩階段換車鎖定中：等待原司機「${esc(t.driver)}」確認取消，新司機「${esc(t.standby_driver)}」保持待命禁止放行！<br/>
                      <small>理由：${esc(t.handoff_reason)}</small>
                      <div class="trip-actions">
                        <button class="btn btn-sm btn-danger" data-action="test-release" data-trip-id="${t.id}">測試直接放行新司機（預期擋下 HTTP 409）</button>
                        <button class="btn btn-sm btn-success" data-action="confirm-cancel-ack" data-trip-id="${t.id}">登錄原司機已確認取消 ➔ 放行 ${esc(t.standby_driver)}</button>
                      </div>
                    </div>`
                  : `<div class="trip-actions">
                      ${
                        !t.driver
                          ? `<input class="input" style="width:130px;" placeholder="輸入司機姓名" id="drvInput-${t.id}" />
                             <button class="btn btn-sm btn-primary" data-action="assign-driver" data-trip-id="${t.id}">派給司機</button>`
                          : ""
                      }
                      ${
                        t.status === "dispatched"
                          ? `<button class="btn btn-sm btn-success" data-action="trip-status" data-status="acked" data-trip-id="${t.id}">司機已回覆收到</button>`
                          : ""
                      }
                      ${
                        t.status === "acked" || t.status === "dispatched"
                          ? `<button class="btn btn-sm btn-secondary" data-action="trip-status" data-status="in_transit" data-trip-id="${t.id}">標記出車中</button>`
                          : ""
                      }
                      ${
                        t.status !== "completed" && t.driver
                          ? `<button class="btn btn-sm btn-success" data-action="trip-status" data-status="completed" data-trip-id="${t.id}">標記此趟完成</button>
                             <button class="btn btn-sm btn-amber" data-action="start-handoff" data-trip-id="${t.id}">發起兩階段換車</button>`
                          : ""
                      }
                    </div>`
              }
            </div>`;
          })
          .join("")
      : `<p class="muted">尚未安排車次，可在下方新增拆分車次或跨日回程。</p>`;

    const itemsSummary = (o.items || []).length
      ? `<table style="width:100%;font-size:12px;border-collapse:collapse;margin-top:6px;">
          <thead><tr style="border-bottom:1px solid #cbd5e1;text-align:left;">
            <th>品名</th><th>數量</th><th>板/箱</th><th>重量(kg)</th><th>備註</th>
          </tr></thead>
          <tbody>
            ${o.items
              .map(
                (i) => `<tr style="border-bottom:1px solid #e2e8f0;">
                  <td>${esc(i.name)}</td>
                  <td>${esc(i.quantity ?? "")}${esc(i.unit || "")}</td>
                  <td>${esc(i.pallet_text)}</td>
                  <td>${esc(i.weight_kg ?? "-")}</td>
                  <td>${esc(i.note)}</td>
                </tr>`
              )
              .join("")}
          </tbody>
        </table>`
      : `<p class="muted">無逐筆明細列</p>`;

    const auditsHtml = (o.audit_logs || [])
      .map(
        (a) =>
          `<div class="audit-item"><strong>${esc(a.actor)}</strong>｜${esc(a.detail)}<br/><span class="muted">${esc(a.created_at)} (${esc(a.action)})</span></div>`
      )
      .join("");

    $("drawerContent").innerHTML = `
      <div class="section-card">
        <h4>
          <span>一鍵複製標準化 LINE 訊息（先取號再貼群組）</span>
          <div style="display:flex;gap:6px;">
            <button class="btn btn-sm btn-primary" id="btnDrawerCopyLine">複製 LINE 文字</button>
            <button class="btn btn-sm btn-secondary" id="btnDrawerPushRemind">單向推播預覽</button>
            ${
              o.status === "changed_notify" && !o.has_pending_handoff
                ? `<button class="btn btn-sm btn-success" id="btnMarkNotified">標記已通知最新版</button>`
                : ""
            }
          </div>
        </h4>
        <pre class="line-preview">${esc(o.line_text)}</pre>
      </div>

      <div class="section-card">
        <h4>決定性 Python 檢核護欄結果</h4>
        <div class="guardrail-list">${grHtml}</div>
      </div>

      ${verifySection}

      <div class="section-card">
        <h4>
          <span>多車拆分 ／ 跨日回程 ／ 兩階段換車交接</span>
          ${
            o.status !== "completed"
              ? `<button class="btn btn-sm btn-success" id="btnCompleteOrder">母單結案（須全數車次完成）</button>`
              : `<span class="badge badge-green">已結案</span>`
          }
        </h4>
        ${tripsHtml}
        <form id="addTripForm" class="form-grid" style="margin-top:10px;padding-top:10px;border-top:1px dashed #cbd5e1;">
          <div class="field">
            <label>去程／回程</label>
            <select id="tLegType" class="input">
              <option value="outbound">去程拆分車次</option>
              <option value="return">跨日回程車次</option>
            </select>
          </div>
          <div class="field">
            <label>車型</label>
            <input id="tTruckType" class="input" value="17T 中車" />
          </div>
          <div class="field">
            <label>車隊別</label>
            <select id="tFleetType" class="input">
              <option value="大車">大車</option>
              <option value="小車">小車</option>
              <option value="跨隊支援">跨隊支援</option>
            </select>
          </div>
          <div class="field">
            <label>車次日期</label>
            <input type="date" id="tTripDate" class="input" value="${esc(o.ship_date || "")}" />
          </div>
          <div class="field">
            <label>司機（可先留空待派）</label>
            <input id="tDriver" class="input" placeholder="例如：劉建宏" />
          </div>
          <div class="field">
            <label>載運說明</label>
            <input id="tLoadNote" class="input" placeholder="例如：第二批 8板 / 空板返倉" />
          </div>
          <div class="field-full" style="text-align:right;">
            <button type="submit" class="btn btn-sm btn-primary">＋ 新增車次</button>
          </div>
        </form>
      </div>

      <div class="section-card">
        <h4>貨物明細（表頭總重：${esc(o.stated_weight ?? "-")} kg｜明細加總：${esc(o.computed_weight ?? "-")} kg）</h4>
        ${itemsSummary}
      </div>

      <div class="section-card">
        <h4>
          <span>編輯訂單（內建樂觀鎖 v${o.version} 防覆蓋）</span>
          <button class="btn btn-sm btn-outline" id="btnSimulateConflict" type="button">測試多人同時改單衝突 (409)</button>
        </h4>
        <form id="editOrderForm" class="form-grid">
          <div class="field"><label>客戶</label><input id="eCustomer" class="input" value="${esc(o.customer)}" /></div>
          <div class="field"><label>板數／箱數</label><input id="ePalletText" class="input" value="${esc(o.pallet_text)}" /></div>
          <div class="field"><label>起點</label><input id="eOrigin" class="input" value="${esc(o.origin)}" /></div>
          <div class="field"><label>迄點</label><input id="eDestination" class="input" value="${esc(o.destination)}" /></div>
          <div class="field"><label>出車日</label><input type="date" id="eShipDate" class="input" value="${esc(o.ship_date || "")}" /></div>
          <div class="field"><label>原文日期</label><input id="eDateText" class="input" value="${esc(o.date_text)}" /></div>
          <div class="field"><label>表頭總重 (kg)</label><input type="number" step="0.1" id="eStatedWeight" class="input" value="${esc(o.stated_weight ?? "")}" /></div>
          <div class="field"><label>回程日</label><input type="date" id="eReturnDate" class="input" value="${esc(o.return_date || "")}" /></div>
          <div class="field field-full"><label>備註</label><input id="eNote" class="input" value="${esc(o.note)}" /></div>
          <div class="field-full" style="text-align:right;">
            <button type="submit" class="btn btn-primary">儲存修改（帶入版本 v${o.version}）</button>
          </div>
        </form>
      </div>

      <div class="section-card">
        <h4>完整稽核操作紀錄</h4>
        <div class="audit-list">${auditsHtml || '<span class="muted">尚無紀錄</span>'}</div>
      </div>
    `;

    bindDrawerEvents(o);
  }

  function bindDrawerEvents(o) {
    $("btnDrawerCopyLine")?.addEventListener("click", () => copyText(o.line_text));

    $("btnDrawerPushRemind")?.addEventListener("click", async () => {
      try {
        const log = await api("/api/push/remind", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ order_id: o.id, dry_run: true, actor: actor() }),
        });
        toast(`已產生單向 LINE 推播預覽（${log.status}）並留存紀錄！`);
        await openOrder(o.id);
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("btnMarkNotified")?.addEventListener("click", async () => {
      try {
        await api(`/api/orders/${o.id}/notified`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ actor: actor() }),
        });
        toast("已標記通知最新版！");
        await Promise.all([loadBoard(), openOrder(o.id)]);
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("btnVerifyOrder")?.addEventListener("click", async () => {
      try {
        const note = $("verifyNoteInput")?.value || "";
        await api(`/api/orders/${o.id}/verify`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ version: o.version, resolution_note: note, actor: actor() }),
        });
        toast("已完成人工核對，訂單進入「待派車」！");
        await Promise.all([loadBoard(), openOrder(o.id)]);
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("btnCompleteOrder")?.addEventListener("click", async () => {
      try {
        await api(`/api/orders/${o.id}/complete`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ version: o.version, actor: actor() }),
        });
        toast("全數車次完成，母單已正式結案！");
        await Promise.all([loadBoard(), openOrder(o.id)]);
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("addTripForm")?.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      try {
        await api(`/api/orders/${o.id}/trips`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            leg_type: $("tLegType").value,
            truck_type: $("tTruckType").value,
            fleet_type: $("tFleetType").value,
            trip_date: $("tTripDate").value || null,
            driver: $("tDriver").value,
            load_note: $("tLoadNote").value,
            actor: actor(),
          }),
        });
        toast("已新增車次！");
        await Promise.all([loadBoard(), openOrder(o.id)]);
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("editOrderForm")?.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      await submitOrderEdit(o.id, o.version);
    });

    $("btnSimulateConflict")?.addEventListener("click", async () => {
      await submitOrderEdit(o.id, Math.max(0, o.version - 1));
    });

    $("drawerContent").querySelectorAll("[data-action]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const act = btn.dataset.action;
        const tripId = Number(btn.dataset.tripId);
        try {
          if (act === "assign-driver") {
            const drv = $(`drvInput-${tripId}`)?.value.trim();
            if (!drv) return toast("請先輸入司機姓名", true);
            await api(`/api/trips/${tripId}`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ driver: drv, actor: actor() }),
            });
            toast(`已指派司機「${drv}」！`);
          } else if (act === "trip-status") {
            await api(`/api/trips/${tripId}`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ status: btn.dataset.status, actor: actor() }),
            });
            toast("已更新車次狀態！");
          } else if (act === "start-handoff") {
            const standby = window.prompt("請輸入接手待命的新司機姓名（原司機未確認取消前將鎖定禁止出車）：", "劉建宏");
            if (!standby) return;
            await api(`/api/trips/${tripId}/handoff/initiate`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ standby_driver: standby, reason: "現場臨時換車調度", actor: actor() }),
            });
            toast(`已進入兩階段換車鎖定：待原司機確認取消後才放行 ${standby}`);
          } else if (act === "test-release") {
            await api(`/api/trips/${tripId}/handoff/release`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ actor: actor() }),
            });
          } else if (act === "confirm-cancel-ack") {
            await api(`/api/trips/${tripId}/handoff/confirm-cancel-ack`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ note: "原司機已電話／LINE 回覆取消確認", actor: actor() }),
            });
            toast("已登錄原司機取消確認 ➔ 正式解鎖放行新司機！");
          }
          await Promise.all([loadBoard(), openOrder(o.id)]);
        } catch (e) {
          toast(e.message, true);
          await openOrder(o.id);
        }
      });
    });
  }

  async function submitOrderEdit(orderId, sendVersion) {
    const draft = {
      version: sendVersion,
      customer: $("eCustomer").value,
      origin: $("eOrigin").value,
      destination: $("eDestination").value,
      ship_date: $("eShipDate").value || null,
      return_date: $("eReturnDate").value || null,
      date_text: $("eDateText").value,
      stated_weight: $("eStatedWeight").value ? Number($("eStatedWeight").value) : null,
      pallet_text: $("ePalletText").value,
      note: $("eNote").value,
      actor: actor(),
    };
    try {
      await api(`/api/orders/${orderId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(draft),
      });
      toast("訂單已更新並升級版本！");
      await Promise.all([loadBoard(), openOrder(orderId)]);
    } catch (e) {
      if (e.status === 409 && e.code === "VERSION_CONFLICT" && e.latest) {
        state.pendingConflict = { orderId, draft, latest: e.latest };
        $("conflictMessage").textContent = e.message;
        $("conflictDraftPre").textContent = JSON.stringify(
          {
            客戶: draft.customer,
            路線: `${draft.origin} → ${draft.destination}`,
            出車日: draft.ship_date,
            表頭總重: draft.stated_weight,
            板箱: draft.pallet_text,
            備註: draft.note,
          },
          null,
          2
        );
        $("conflictLatestPre").textContent = JSON.stringify(
          {
            版本: `v${e.latest.version}`,
            客戶: e.latest.customer,
            路線: `${e.latest.origin} → ${e.latest.destination}`,
            出車日: e.latest.ship_date,
            表頭總重: e.latest.stated_weight,
            板箱: e.latest.pallet_text,
            備註: e.latest.note,
          },
          null,
          2
        );
        $("conflictModal").classList.remove("hidden");
      } else {
        toast(e.message, true);
      }
    }
  }

  // ---------------------------------------------------------------- Intake Modal
  function renderDraftItems() {
    const box = $("draftItemsContainer");
    if (!state.draftItems.length) {
      box.innerHTML = `<div class="muted">（選填）若新增明細列，系統將自動加總重量比對客戶表頭總重。</div>`;
      return;
    }
    box.innerHTML = state.draftItems
      .map(
        (it, idx) => `<div class="item-row">
          <input class="input" data-idx="${idx}" data-field="name" placeholder="品名" value="${esc(it.name || "")}" />
          <input class="input" type="number" step="0.1" data-idx="${idx}" data-field="quantity" placeholder="數量" value="${esc(it.quantity ?? "")}" />
          <input class="input" data-idx="${idx}" data-field="unit" placeholder="單位" value="${esc(it.unit || "")}" />
          <input class="input" type="number" step="0.1" data-idx="${idx}" data-field="weight_kg" placeholder="重量kg" value="${esc(it.weight_kg ?? "")}" />
          <input class="input" data-idx="${idx}" data-field="pallet_text" placeholder="板/箱" value="${esc(it.pallet_text || "")}" />
          <button type="button" class="btn btn-sm btn-ghost" data-del-item="${idx}">✕</button>
        </div>`
      )
      .join("");

    box.querySelectorAll("input[data-idx]").forEach((inp) => {
      inp.addEventListener("input", () => {
        const i = Number(inp.dataset.idx);
        const f = inp.dataset.field;
        state.draftItems[i][f] = inp.type === "number" ? (inp.value === "" ? null : Number(inp.value)) : inp.value;
      });
    });
    box.querySelectorAll("[data-del-item]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.draftItems.splice(Number(btn.dataset.delItem), 1);
        renderDraftItems();
      });
    });
  }

  function applyParsedDraft(res) {
    const d = res.draft || {};
    $("fCustomer").value = d.customer || "";
    $("fOrigin").value = d.origin || "";
    $("fDestination").value = d.destination || "";
    $("fShipDate").value = d.ship_date || "";
    $("fReturnDate").value = d.return_date || "";
    $("fDateText").value = d.date_text || "";
    $("fFleetType").value = ["大車", "小車", "跨隊支援"].includes(d.fleet_type) ? d.fleet_type : "未指定";
    $("fStatedWeight").value = d.stated_weight ?? "";
    $("fStatedPieces").value = d.stated_pieces ?? "";
    $("fPalletText").value = d.pallet_text || "";
    $("fNote").value = d.note || "";
    $("fSource").value = d.source || "manual";
    $("fAttachmentId").value = d.attachment_id ?? "";
    state.draftItems = (d.items || []).map((x) => ({ ...x }));
    renderDraftItems();

    const banner = $("parseBanner");
    banner.textContent = res.ai_note || "解析完成，請核對下方欄位。";
    banner.classList.remove("hidden");

    const preview = $("intakeGuardrailsPreview");
    const grs = d.guardrails || [];
    if (grs.length) {
      preview.innerHTML = grs
        .map(
          (g) =>
            `<div class="gr-item ${g.level === "red" ? "gr-red" : "gr-yellow"}"><strong>${
              g.level === "red" ? "⛔ 預警紅燈" : "⚠️ 預警黃燈"
            }｜${esc(g.title)}：</strong><span>${esc(g.message)}</span></div>`
        )
        .join("");
      preview.classList.remove("hidden");
    } else {
      preview.classList.add("hidden");
    }
  }

  // ---------------------------------------------------------------- Snapshots & Push Modals
  async function openSnapshotsModal() {
    const res = await api("/api/snapshots");
    const snaps = res.snapshots || [];
    const body = $("snapshotModalBody");
    if (!snaps.length) {
      body.innerHTML = `<p class="muted">尚未拍攝任何 16:30 收單快照。</p>`;
    } else {
      body.innerHTML = snaps
        .map((s) => {
          const added = s.diff?.added_after_1630 || [];
          const mod = s.diff?.modified_after_1630 || [];
          return `<div class="section-card" style="margin-bottom:10px;">
            <h4>
              <span>📸 ${esc(s.business_date)} 第 ${s.seq} 次快照（${esc(s.captured_at)}｜${esc(s.captured_by)}）</span>
              <span class="badge badge-purple">事後異動 ${s.diff?.total_post_1630_changes ?? 0} 單</span>
            </h4>
            <p class="muted">快照當時：${s.order_count} 單 / ${s.trip_count} 車次</p>
            ${
              added.length
                ? `<div style="margin-top:6px;"><strong>16:30 後新增：</strong>${added
                    .map((a) => `${esc(a.order_no)} ${esc(a.customer)}`)
                    .join("、")}</div>`
                : ""
            }
            ${
              mod.length
                ? `<div style="margin-top:6px;"><strong>16:30 後改單：</strong>${mod
                    .map(
                      (m) =>
                        `${esc(m.order_no)} ${esc(m.customer)}（v${m.snapshot_version} ➔ v${m.current_version}）`
                    )
                    .join("、")}</div>`
                : ""
            }
          </div>`;
        })
        .join("");
    }
    $("snapshotModal").classList.remove("hidden");
  }

  async function openPushLogsModal() {
    const res = await api("/api/push/logs");
    const logs = res.logs || [];
    $("pushModalBody").innerHTML = logs.length
      ? logs
          .map(
            (l) => `<div class="section-card" style="margin-bottom:10px;">
              <h4><span>${esc(l.order_no)} v${l.version}｜${esc(l.created_at)}</span><span class="badge badge-blue">${esc(l.status)}</span></h4>
              <p class="muted">${esc(l.detail)}</p>
              <pre class="line-preview">${esc(l.message)}</pre>
            </div>`
          )
          .join("")
      : `<p class="muted">尚無推播紀錄。可點開任一張訂單按下「單向推播預覽」測試。</p>`;
    $("pushModal").classList.remove("hidden");
  }

  // ---------------------------------------------------------------- Event Wiring
  document.addEventListener("DOMContentLoaded", () => {
    $("boardGrid").addEventListener("click", (e) => {
      const card = e.target.closest("[data-order-id]");
      if (card) openOrder(Number(card.dataset.orderId));
    });
    $("secondaryGrid").addEventListener("click", (e) => {
      const card = e.target.closest("[data-order-id]");
      if (card) openOrder(Number(card.dataset.orderId));
    });

    document.querySelectorAll("[data-close]").forEach((btn) => {
      btn.addEventListener("click", () => $(btn.dataset.close).classList.add("hidden"));
    });
    $("btnCloseDrawer").addEventListener("click", () => $("detailDrawer").classList.add("hidden"));

    ["searchInput", "fleetFilter", "filterPost1630", "filterReturn"].forEach((id) => {
      $(id).addEventListener("input", loadBoard);
      $(id).addEventListener("change", loadBoard);
    });

    $("btnNewOrder").addEventListener("click", () => {
      $("createOrderForm").reset();
      $("fShipDate").value = new Date().toISOString().slice(0, 10);
      $("fSource").value = "manual";
      $("fAttachmentId").value = "";
      $("parseBanner").classList.add("hidden");
      $("intakeGuardrailsPreview").classList.add("hidden");
      state.draftItems = [];
      renderDraftItems();
      $("intakeModal").classList.remove("hidden");
    });

    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
        document.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
        btn.classList.add("active");
        $(btn.dataset.tab).classList.remove("hidden");
      });
    });

    $("btnFillSampleText").addEventListener("click", () => {
      $("intakeRawText").value =
        "客戶：南桃園精密科技 F\n" +
        "中壢工業區 F 倉 → 新竹科學園區\n" +
        "出車日：12/04 (週三) 26T大車\n" +
        "1. 機台框架 6板 1,500kg\n" +
        "2. 控制箱 4板 1,200kg\n" +
        "總重：2,100kg\n" +
        "備註：請注意 12/04 星期與總重加總是否正確";
    });

    $("btnParseText").addEventListener("click", async () => {
      const text = $("intakeRawText").value.trim();
      if (!text) return toast("請先貼上文字", true);
      try {
        const res = await api("/api/intake/parse-text", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text, use_ai: $("intakeUseAi").checked }),
        });
        applyParsedDraft(res);
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("btnParseExcel").addEventListener("click", async () => {
      const f = $("intakeExcelFile").files[0];
      if (!f) return toast("請先選擇 .xlsx 檔案", true);
      const fd = new FormData();
      fd.append("file", f);
      try {
        const res = await api("/api/intake/parse-excel", { method: "POST", body: fd });
        applyParsedDraft(res);
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("btnParseImage").addEventListener("click", async () => {
      const f = $("intakeImageFile").files[0];
      if (!f) return toast("請先選擇圖片檔案", true);
      const fd = new FormData();
      fd.append("file", f);
      fd.append("use_ai", "true");
      try {
        const res = await api("/api/intake/parse-image", { method: "POST", body: fd });
        applyParsedDraft(res);
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("btnAddDraftItem").addEventListener("click", () => {
      state.draftItems.push({ name: "", quantity: null, unit: "板", weight_kg: null, pallet_text: "", note: "" });
      renderDraftItems();
    });

    $("createOrderForm").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      try {
        const payload = {
          customer: $("fCustomer").value,
          origin: $("fOrigin").value,
          destination: $("fDestination").value,
          ship_date: $("fShipDate").value || null,
          return_date: $("fReturnDate").value || null,
          date_text: $("fDateText").value,
          fleet_type: $("fFleetType").value,
          stated_weight: $("fStatedWeight").value ? Number($("fStatedWeight").value) : null,
          stated_pieces: $("fStatedPieces").value ? Number($("fStatedPieces").value) : null,
          pallet_text: $("fPalletText").value,
          note: $("fNote").value,
          source: $("fSource").value || "manual",
          source_text: $("intakeRawText").value || "",
          attachment_id: $("fAttachmentId").value ? Number($("fAttachmentId").value) : null,
          items: state.draftItems.filter((x) => x.name || x.weight_kg !== null || x.quantity !== null),
          actor: actor(),
        };
        const created = await api("/api/orders", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        $("intakeModal").classList.add("hidden");
        $("copyLineTitle").textContent = `已取號 ${created.order_no} v${created.version}（請複製貼回 LINE）`;
        $("copyLinePre").textContent = created.line_text;
        $("copyLineModal").classList.remove("hidden");
        await loadBoard();
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("btnCopyLineNow").addEventListener("click", () => copyText($("copyLinePre").textContent));

    $("btnCapture1630").addEventListener("click", async () => {
      try {
        await api("/api/snapshots/1630", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ actor: actor() }),
        });
        toast("已拍下 16:30 收單快照！之後新增或修改的訂單都會自動標記「16:30 後異動」。");
        await loadBoard();
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("btnOpenSnapshots").addEventListener("click", openSnapshotsModal);
    $("btnOpenPushLogs").addEventListener("click", openPushLogsModal);

    $("btnResetDemo").addEventListener("click", async () => {
      if (!window.confirm("確定要重設為 5 筆虛構示範情境嗎？（會先自動備份目前 SQLite 資料庫）")) return;
      await api("/api/demo/reset", { method: "POST" });
      $("detailDrawer").classList.add("hidden");
      toast("已還原 5 筆虛構示範情境！");
      await loadBoard();
    });

    $("btnReloadLatest").addEventListener("click", async () => {
      $("conflictModal").classList.add("hidden");
      if (state.pendingConflict) await openOrder(state.pendingConflict.orderId);
    });

    $("btnRetryWithLatest").addEventListener("click", async () => {
      if (!state.pendingConflict) return;
      const { orderId, draft, latest } = state.pendingConflict;
      $("conflictModal").classList.add("hidden");
      await api(`/api/orders/${orderId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...draft, version: latest.version }),
      });
      toast(`已以最新版 v${latest.version} 為基準合併存檔！`);
      await Promise.all([loadBoard(), openOrder(orderId)]);
    });

    loadBoard().catch((e) => toast(`載入失敗：${e.message}`, true));
  });
})();

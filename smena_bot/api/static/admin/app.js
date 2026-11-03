/* Центр контроля НаСмену. Без сторонних библиотек; данные выводятся только через textContent. */
"use strict";
(function () {
  const API = "/api/v1";
  const SEV = { critical: "Критично", warning: "Внимание", info: "Инфо" };
  const PAGE = 50;
  const LIMITS = {
    pair_month_hours: "Часов у одного заказчика в месяц — критично", pair_month_hours_warn: "…— предупреждение",
    pair_streak_warn: "Месяцев подряд у одного заказчика — предупреждение", pair_streak_critical: "…— критично",
    dependence_share: "Доля дохода от одного заказчика за 90 дней", dependence_min_shifts: "…если смен не меньше",
    regular_pair_shifts: "Смен пары за 30 дней (похоже на штат)", tax_stale_days: "Статус НПД не проверяли, дней",
    act_unsigned_days: "Акт не подписан, дней", leak_min_shifts: "Пара «сработалась», смен",
    leak_silence_days: "Пара пропала, дней", leak_lookback_days: "Окно анализа пар, дней",
    drop_prev_min: "Смен у компании в прошлые 30 дней (для падения)", drop_ratio: "Падение: сейчас не больше доли от прошлого",
    short_shift_ratio: "Отработано меньше доли смены", payout_stuck_hours: "Выплата зависла, часов",
    payout_stuck_critical_days: "…критично, дней", payout_missing_hours: "Нет начисления после смены, часов",
    deposit_unsettled_days: "Депозит не закрыт, дней", dispute_open_hours: "Спор без решения, часов",
    dispute_critical_days: "…критично, дней", topup_waiting_days: "Пополнение ждёт зачисления, дней",
    employer_pending_hours: "Компания ждёт проверки, часов", support_unanswered_hours: "Обращение без ответа, часов",
    unfilled_soon_hours: "Смена не укомплектована за, часов", unreliable_failures: "Невыходов и поздних отмен за 30 дней",
    low_rating: "Низкий рейтинг, ниже", low_rating_min_count: "…при числе оценок от",
  };
  const state = { tab: "findings", offset: 0, categories: {}, polling: null };
  const $ = (id) => document.getElementById(id);

  // --- DOM ---------------------------------------------------------------------------------------
  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : String(v));
    }
    for (const c of children.flat()) {
      if (c === null || c === undefined || c === false) continue;
      node.append(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return node;
  }
  const clear = (node) => { while (node.firstChild) node.removeChild(node.firstChild); return node; };
  const money = (n) => (n === null || n === undefined) ? "—" : Number(n).toLocaleString("ru-RU") + " ₽";
  const dt = (s) => {
    if (!s) return "—";
    const d = new Date(s);
    return isNaN(d) ? s : d.toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
  };
  let toastTimer = null;
  function toast(text) {
    const t = $("toast");
    t.textContent = text; t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, 4000);
  }
  const empty = (text) => el("div", { class: "empty", text });

  // --- сессия ------------------------------------------------------------------------------------
  const store = window.sessionStorage;
  const tokens = () => ({ access: store.getItem("ctl_access"), refresh: store.getItem("ctl_refresh") });
  function saveTokens(d) { store.setItem("ctl_access", d.access_token); store.setItem("ctl_refresh", d.refresh_token); }
  function dropTokens() { store.removeItem("ctl_access"); store.removeItem("ctl_refresh"); }

  class ApiError extends Error {
    constructor(status, code, message) { super(message); this.status = status; this.code = code; }
  }

  async function raw(method, path, body, token) {
    const headers = { "Accept": "application/json" };
    if (token) headers["Authorization"] = "Bearer " + token;
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const resp = await fetch(API + path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body),
                                           credentials: "omit", cache: "no-store" });
    let data = null;
    if (resp.status !== 204) { try { data = await resp.json(); } catch (_) { data = null; } }
    if (!resp.ok) {
      const err = (data && data.error) || {};
      throw new ApiError(resp.status, err.code || "error", err.message || ("Ошибка " + resp.status));
    }
    return { status: resp.status, body: data };
  }

  async function refresh() {
    const r = tokens().refresh;
    if (!r) return false;
    try { saveTokens((await raw("POST", "/auth/refresh", { refresh_token: r })).body.data); return true; }
    catch (_) { dropTokens(); return false; }
  }

  async function api(method, path, body) {
    try { return (await raw(method, path, body, tokens().access)).body; }
    catch (e) {
      if (e.status === 401 && await refresh()) return (await raw(method, path, body, tokens().access)).body;
      if (e.status === 401) { showLogin(); }
      throw e;
    }
  }

  // --- вход через Telegram -----------------------------------------------------------------------
  function showLogin(message) {
    $("app").hidden = true; $("top-actions").hidden = true; $("login").hidden = false;
    $("login-wait").hidden = true; $("login-btn").hidden = false;
    $("login-error").hidden = !message; $("login-error").textContent = message || "";
  }

  async function startLogin() {
    $("login-error").hidden = true;
    let login;
    try { login = (await raw("POST", "/auth/logins")).body.data; }
    catch (e) { showLogin(e.message); return; }
    $("login-btn").hidden = true; $("login-wait").hidden = false;
    $("login-link").href = login.deep_link;
    $("login-status").textContent = "Ждём подтверждения в Telegram…";
    clearInterval(state.polling);
    const until = Date.now() + 10 * 60 * 1000;
    state.polling = setInterval(async () => {
      if (Date.now() > until) { clearInterval(state.polling); showLogin("Время входа истекло. Попробуйте ещё раз."); return; }
      try {
        const r = await raw("POST", "/auth/logins/" + encodeURIComponent(login.id) + "/session", { secret: login.secret });
        if (r.status === 202) return;
        clearInterval(state.polling);
        saveTokens(r.body.data);
        await boot();
      } catch (e) {
        clearInterval(state.polling);
        showLogin(e.status === 410 ? "Время входа истекло. Попробуйте ещё раз." :
                  e.status === 403 ? "Вход отклонён." : e.message);
      }
    }, 2000);
  }

  async function logout() {
    try { await api("DELETE", "/auth/session"); } catch (_) { /* всё равно выходим */ }
    dropTokens(); showLogin();
  }

  // --- обзор -------------------------------------------------------------------------------------
  function kpiValue(k) {
    if (k.value === null || k.value === undefined) return "—";
    if (k.unit === "₽") return money(k.value);
    return Number(k.value).toLocaleString("ru-RU") + (k.unit ? " " + k.unit : "");
  }

  function renderOverview(d) {
    const kpis = clear($("kpis"));
    for (const k of d.kpi) {
      const target = k.target === null || k.target === undefined ? "" :
        "цель " + (k.good === "high" ? "≥ " : "≤ ") + k.target + (k.unit && k.unit !== "₽" ? " " + k.unit : "");
      kpis.append(el("div", { class: "kpi " + (k.ok === true ? "good" : k.ok === false ? "bad" : ""), title: k.hint || "" },
        el("div", { class: "t", text: k.title }), el("div", { class: "v", text: kpiValue(k) }),
        target ? el("div", { class: "t", text: target }) : null));
    }
    const s = d.summary;
    const counters = clear($("counters"));
    const counter = (label, n, sev) => el("div", { class: "counter", onclick: () => {
      $("f-status").value = "open"; $("f-severity").value = sev || ""; $("f-category").value = "";
      selectTab("findings"); loadFindings(true);
    } }, el("b", { text: String(n) }), label);
    counters.append(counter("открыто", s.open, ""), counter("🔴 критично", s.by_severity.critical, "critical"),
                    counter("🟠 внимание", s.by_severity.warning, "warning"), counter("🔵 инфо", s.by_severity.info, "info"));
    if (s.ignored) counters.append(el("div", { class: "counter", onclick: () => {
      $("f-status").value = "ignored"; $("f-severity").value = ""; selectTab("findings"); loadFindings(true);
    } }, el("b", { text: String(s.ignored) }), "скрыто"));
    const lr = d.last_run;
    $("last-run").textContent = lr ? "Проверка: " + dt(lr.finished_at) + (lr.failed.length ? " · сбой: " + lr.failed.join(", ") : "") :
      "Проверок ещё не было";

    const sel = $("f-category");
    if (sel.options.length === 1) {
      for (const [code, title] of Object.entries(d.categories)) sel.append(el("option", { value: code, text: title }));
    }
    state.categories = d.categories;
    const rules = clear($("rules"));
    for (const cat of Object.keys(d.categories)) {
      const group = d.rules.filter((r) => r.category === cat);
      if (!group.length) continue;
      rules.append(el("h2", { text: d.categories[cat] }));
      for (const r of group) {
        rules.append(el("div", { class: "item " + r.severity },
          el("h3", {}, r.title, " ", el("span", { class: "badge " + r.severity, text: SEV[r.severity] }),
             " ", el("span", { class: "badge", text: r.code })),
          el("div", { class: "why", text: r.why })));
      }
    }
    const limits = clear($("limits"));
    for (const [k, v] of Object.entries(d.limits)) limits.append(el("tr", {}, el("td", { text: LIMITS[k] || k, title: k }), el("td", { text: String(v) })));
  }

  async function loadOverview() { renderOverview((await api("GET", "/admin/control")).data); }

  // --- проблемы ----------------------------------------------------------------------------------
  function userChip(u) {
    const name = u.name || ("ID " + u.id);
    const parts = [el("span", { class: "badge", text: name + (u.phone ? " · " + u.phone : "") + (u.blocked ? " · заблокирован" : "") })];
    if (!u.blocked && !u.deleted && u.name) {
      parts.push(el("button", { type: "button", class: "danger", text: "Заблокировать", onclick: async (ev) => {
        if (!window.confirm("Заблокировать " + name + "?")) return;
        ev.target.disabled = true;
        try { await api("POST", "/admin/users/" + u.id + "/block"); toast("Заблокирован: " + name); await refreshAll(); }
        catch (e) { toast(e.message); ev.target.disabled = false; }
      } }));
    }
    return parts;
  }

  function findingCard(f) {
    const act = async (action, ask) => {
      let note = "";
      if (ask) { note = window.prompt(ask, ""); if (note === null) return; }
      try { await api("POST", "/admin/control/findings/" + f.id + "/" + action, { note }); toast("Готово"); await refreshAll(); }
      catch (e) { toast(e.message); }
    };
    const buttons = f.status === "open"
      ? [el("button", { type: "button", class: "primary", text: "Решено", onclick: () => act("resolve", "Что сделано? (необязательно)") }),
         el("button", { type: "button", text: "Скрыть", title: "Не показывать, пока не станет хуже",
                        onclick: () => act("ignore", "Почему это не проблема?") })]
      : [el("button", { type: "button", text: "Открыть снова", onclick: () => act("reopen") })];
    return el("div", { class: "item " + f.severity },
      el("h3", { text: f.title }),
      el("div", { class: "row" }, el("span", { class: "badge " + f.severity, text: SEV[f.severity] || f.severity }),
         el("span", { class: "badge", text: f.category_title }), el("span", { class: "badge", text: f.code }),
         el("span", { class: "muted", text: "впервые " + dt(f.first_seen_at) + " · последний раз " + dt(f.last_seen_at) })),
      el("div", { text: f.detail }),
      el("div", { class: "action", text: "→ " + f.action }),
      f.why ? el("div", { class: "why", text: f.why }) : null,
      f.users.length ? el("div", { class: "row" }, f.users.flatMap(userChip)) : null,
      f.note ? el("div", { class: "why", text: "Заметка: " + f.note }) : null,
      el("div", { class: "row" }, buttons));
  }

  async function loadFindings(reset) {
    if (reset) { state.offset = 0; clear($("findings")); }
    const q = new URLSearchParams({ status: $("f-status").value, limit: String(PAGE), offset: String(state.offset) });
    if ($("f-severity").value) q.set("severity", $("f-severity").value);
    if ($("f-category").value) q.set("category", $("f-category").value);
    const r = await api("GET", "/admin/control/findings?" + q.toString());
    const list = $("findings");
    for (const f of r.data) list.append(findingCard(f));
    state.offset += r.data.length;
    if (!list.firstChild) list.append(empty($("f-status").value === "open" ? "Проблем не найдено 🎉" : "Пусто"));
    $("f-total").textContent = "Найдено: " + r.meta.total;
    $("more-btn").hidden = state.offset >= r.meta.total;
  }

  // --- компании, выплаты, споры, пополнения ------------------------------------------------------
  async function post(path, body, okText) {
    try { await api("POST", path, body); toast(okText); await refreshAll(); }
    catch (e) { toast(e.message); }
  }

  async function loadEmployers() {
    const list = clear($("employers"));
    const r = await api("GET", "/admin/employers");
    if (!r.data.length) { list.append(empty("Заявок на проверку нет")); return; }
    for (const u of r.data) {
      const c = u.company;
      list.append(el("div", { class: "item warning" },
        el("h3", { text: u.company_name || u.full_name || ("ID " + u.id) }),
        el("div", { text: "ИНН " + (u.inn || "—") + " · " + (u.full_name || "") + ", " + (u.phone || "") + " · " + (u.city || "") }),
        c ? el("div", { class: "why", text: c.full_name + " · ОГРН " + (c.ogrn || "—") + " · " +
                        (c.source === "registry" ? "сверено с ЕГРЮЛ/ЕГРИП" : "введено вручную — сверьте") })
          : el("div", { class: "why", text: "Реквизиты не заполнены — подтвердить пока нельзя." }),
        el("div", { class: "row" },
          el("button", { type: "button", class: "primary", text: "Подтвердить", disabled: !c,
                         onclick: () => post("/admin/employers/" + u.id + "/verify", undefined, "Компания подтверждена") }),
          el("button", { type: "button", class: "danger", text: "Отклонить", onclick: () => {
            if (window.confirm("Отклонить и заблокировать компанию?")) post("/admin/employers/" + u.id + "/reject", undefined, "Отклонена");
          } }))));
    }
  }

  async function loadPayouts() {
    const list = clear($("payouts"));
    const r = await api("GET", "/admin/payouts");
    $("payouts-meta").textContent = "К выплате: " + r.meta.count + " на " + money(r.meta.total);
    if (!r.data.length) { list.append(empty("Начислений к выплате нет")); return; }
    for (const p of r.data) {
      const w = p.worker || {};
      list.append(el("div", { class: "item " + (p.error ? "critical" : "info") },
        el("h3", { text: money(p.amount) + " — " + (w.name || "") }),
        el("div", { text: (p.shift ? p.shift.title + ", " + dt(p.shift.starts_at) : "") + " · начислено " + dt(p.created_at) }),
        el("div", { class: "why", text: "Тел. " + (w.phone || "—") + " · банк " + (w.bank || "—") + " · ИНН " + (w.inn || "—") }),
        p.error ? el("div", { class: "error", text: "Ошибка выплаты: " + p.error }) : null,
        el("div", { class: "row" }, el("button", { type: "button", class: "primary", text: "Выплачено вручную", onclick: () => {
          if (window.confirm("Отметить " + money(p.amount) + " как выплаченные?")) post("/admin/payouts/" + p.id + "/mark-paid", undefined, "Отмечено");
        } }))));
    }
  }

  async function loadDisputes() {
    const list = clear($("disputes"));
    const r = await api("GET", "/admin/disputes?status=open");
    if (!r.data.length) { list.append(empty("Открытых споров нет")); return; }
    for (const d of r.data) {
      const s = d.shift || {};
      list.append(el("div", { class: "item warning" },
        el("h3", { text: d.reason_title + " — " + (s.title || "") }),
        el("div", { text: dt(s.starts_at) + " · оплата " + money(s.pay) + " · открыл: " + (d.opened_by === "worker" ? "исполнитель" : "заказчик") }),
        d.comment ? el("div", { class: "action", text: d.comment }) : null,
        el("div", { class: "why", text: "Исполнитель: " + ((d.worker && d.worker.name) || "—") + " · заказчик: " + ((d.employer && d.employer.name) || "—") +
                    " · отметки " + dt(d.booking && d.booking.checkin_at) + " – " + dt(d.booking && d.booking.checkout_at) }),
        el("div", { class: "row" }, el("button", { type: "button", class: "primary", text: "Решить спор", onclick: () => {
          const amount = window.prompt("Сколько получает исполнитель, ₽ (0…" + s.pay + ")", String(s.pay));
          if (amount === null) return;
          const n = Number(amount);
          if (!Number.isInteger(n) || n < 0 || n > s.pay) { toast("Сумма — целое число от 0 до " + s.pay); return; }
          const comment = window.prompt("Комментарий для сторон", "");
          if (!comment) { toast("Нужен комментарий"); return; }
          post("/admin/disputes/" + d.id + "/resolve", { worker_amount: n, comment }, "Спор решён");
        } }))));
    }
  }

  async function loadTopups() {
    const list = clear($("topups"));
    const r = await api("GET", "/admin/topups?status=awaiting");
    if (!r.data.length) { list.append(empty("Ожидающих пополнений нет")); return; }
    for (const t of r.data) {
      const payer = (t.invoice && t.invoice.payer) || {};
      list.append(el("div", { class: "item info" },
        el("h3", { text: "Счёт № " + t.number + " — " + money(t.amount) }),
        el("div", { text: (payer.name || "—") + " · ИНН " + (payer.inn || "—") + " · выставлен " + dt(t.created_at) }),
        el("div", { class: "row" }, el("button", { type: "button", class: "primary", text: "Деньги пришли", onclick: () => {
          const ref = window.prompt("Номер платёжного поручения из выписки (необязательно)", "");
          if (ref === null) return;
          post("/admin/topups/" + t.id + "/confirm", { bank_ref: ref }, "Пополнение зачислено");
        } }))));
    }
  }

  // --- вкладки и запуск --------------------------------------------------------------------------
  const loaders = { findings: () => loadFindings(true), employers: loadEmployers, payouts: loadPayouts,
                    disputes: loadDisputes, topups: loadTopups, rules: async () => {} };

  function selectTab(name) {
    state.tab = name;
    for (const b of $("tabs").querySelectorAll("button")) b.classList.toggle("active", b.dataset.tab === name);
    for (const s of document.querySelectorAll(".tab")) s.hidden = s.id !== "tab-" + name;
  }

  async function refreshAll() {
    try { await Promise.all([loadOverview(), loaders[state.tab]()]); }
    catch (e) { if (e.status !== 401) toast(e.message); }
  }

  async function boot() {
    if (!tokens().access) { showLogin(); return; }
    let me;
    try { me = (await api("GET", "/me")).data; } catch (e) { if (e.status !== 401) showLogin(e.message); return; }
    if (!me.is_admin) { dropTokens(); showLogin("У этого аккаунта нет прав администратора."); return; }
    $("login").hidden = true; $("app").hidden = false; $("top-actions").hidden = false;
    await refreshAll();
  }

  document.addEventListener("DOMContentLoaded", () => {
    $("login-btn").addEventListener("click", startLogin);
    $("logout-btn").addEventListener("click", logout);
    $("run-btn").addEventListener("click", async (ev) => {
      ev.target.disabled = true;
      try {
        const r = (await api("POST", "/admin/control/run")).data.report;
        toast("Проверено: новых " + r.new + ", решилось " + r.resolved + (r.failed.length ? ", сбой: " + r.failed.join(", ") : ""));
        await refreshAll();
      } catch (e) { toast(e.message); }
      ev.target.disabled = false;
    });
    for (const b of $("tabs").querySelectorAll("button")) {
      b.addEventListener("click", () => { selectTab(b.dataset.tab); loaders[b.dataset.tab]().catch((e) => toast(e.message)); });
    }
    for (const id of ["f-status", "f-severity", "f-category"]) {
      $(id).addEventListener("change", () => loadFindings(true).catch((e) => toast(e.message)));
    }
    $("more-btn").addEventListener("click", () => loadFindings(false).catch((e) => toast(e.message)));
    setInterval(() => { if (!$("app").hidden && !document.hidden) loadOverview().catch(() => {}); }, 60000);
    boot();
  });
})();

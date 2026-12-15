"use strict";

// --- helpers ---

const $ = (selector) => document.querySelector(selector);

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "style") node.style.cssText = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child.nodeType ? child : document.createTextNode(String(child)));
  }
  return node;
}

async function api(path, options = {}) {
  const init = { method: options.method || "GET", headers: { "X-Timeto-Web": "1" }, credentials: "same-origin" };
  if (options.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  let response;
  try {
    response = await fetch(path, init);
  } catch (e) {
    throw new Error("Нет связи с сервером");
  }
  if (response.status === 401) {
    location.reload();
    throw new Error("Откройте личную ссылку");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Ошибка ${response.status}`);
  return data;
}

let toastTimer = null;
function toast(message) {
  const node = $("#toast");
  node.textContent = message;
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (node.hidden = true), 4000);
}

const pad = (n) => String(n).padStart(2, "0");

function fmtTimer(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  return `${Math.floor(s / 3600)}:${pad(Math.floor((s % 3600) / 60))}:${pad(s % 60)}`;
}

function fmtDur(seconds) {
  const minutes = Math.round(seconds / 60);
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  if (h && m) return `${h} ч ${m} мин`;
  if (h) return `${h} ч`;
  return `${m} мин`;
}

function fmtAgo(ts, now) {
  if (!ts) return "никогда";
  const s = Math.max(0, now - ts);
  if (s < 90) return "только что";
  if (s < 3600) return `${Math.round(s / 60)} мин назад`;
  if (s < 86400) return `${Math.round(s / 3600)} ч назад`;
  return `${Math.round(s / 86400)} дн назад`;
}

function fmtBytes(n) {
  if (n < 1024) return `${n} Б`;
  if (n < 1048576) return `${(n / 1024).toFixed(0)} КБ`;
  return `${(n / 1048576).toFixed(1)} МБ`;
}

// ISO strings from the server are already in the owner's time zone: "2026-12-10T09:00:00+01:00".
const isoDate = (iso) => iso.slice(0, 10);
const isoTime = (iso) => iso.slice(11, 16);
const isoOffset = (iso) => iso.slice(19);
const toUnix = (date, time, offset) => Math.floor(Date.parse(`${date}T${time}:00${offset}`) / 1000);

function fmtStamp(ts, tz) {
  return new Intl.DateTimeFormat("ru-RU", {
    timeZone: tz, day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
  }).format(new Date(ts * 1000));
}

// Unix seconds -> { date: "2026-12-14", time: "22:11" } in the owner's time zone.
function tsParts(ts, tz) {
  const text = new Intl.DateTimeFormat("sv-SE", {
    timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).format(new Date(ts * 1000));
  return { date: text.slice(0, 10), time: text.slice(11, 16) };
}

function fmtDay(date) {
  return new Intl.DateTimeFormat("ru-RU", { timeZone: "UTC", weekday: "short", day: "numeric", month: "long" })
    .format(new Date(`${date}T00:00:00Z`));
}

function shiftDate(date, days) {
  const d = new Date(`${date}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

function weekOf(date) {
  const d = new Date(`${date}T00:00:00Z`);
  const monday = shiftDate(date, -((d.getUTCDay() + 6) % 7));
  return [monday, shiftDate(monday, 6)];
}

const dot = (color) => el("span", { class: "dot", style: color ? `background:${color}` : null });

// --- state ---

const state = {
  tab: "now",
  activities: [],
  today: null,       // timeline of the current day
  server: null,
  agent: null,       // proposals waiting for an answer, the switch
  clockSkew: 0,      // server seconds minus browser seconds
  report: { mode: "day", date: null },
  busy: false,
};

const serverNow = () => Date.now() / 1000 + state.clockSkew;
const activityById = (id) => state.activities.find((a) => a.id === id);
const liveActivities = () =>
  state.activities.filter((a) => !a.is_deleted).sort((a, b) => a.path.join(" / ").localeCompare(b.path.join(" / "), "ru"));

async function guarded(action) {
  if (state.busy) return;
  state.busy = true;
  try {
    await action();
  } catch (e) {
    toast(e.message);
  } finally {
    state.busy = false;
  }
}

// --- tab: now ---

async function loadNow() {
  const [timeline, activities, server, agent] = await Promise.all([
    api("/api/timeline?live=1"),
    api("/api/activities"),
    api("/api/web/server"),
    api("/api/web/agent"),
  ]);
  state.today = timeline;
  state.activities = activities.activities;
  state.server = server;
  state.agent = agent;
  state.clockSkew = server.now - Date.now() / 1000;
  if (!state.report.date) state.report.date = timeline.from;
  renderNow();
}

function renderNow() {
  const root = $("#tab-now");
  const { today, server } = state;
  root.replaceChildren();

  if (!server.data_as_of) {
    root.append(
      el("h2", {}, "Данных пока нет"),
      el("div", { class: "card" },
        "Телефон ещё ничего не прислал. Адрес сервера и токен для приложения — на вкладке «Сервер»."),
    );
    return;
  }

  const failed = server.commands.filter((c) => c.status === "failed");
  for (const cmd of failed) {
    root.append(
      el("div", { class: "banner" },
        `Телефон не применил изменение от ${fmtStamp(cmd.created_at, server.tz)}: ${cmd.error || "причина неизвестна"}`,
        el("button", { class: "link", onclick: () => guarded(async () => {
          await api(`/api/web/commands/${cmd.id}`, { method: "DELETE" });
          await loadNow();
        }) }, "Скрыть")),
    );
  }

  for (const proposal of state.agent.proposals) root.append(proposalCard(proposal));

  const current = today.intervals.find((i) => i.is_running);
  const timer = el("div", { class: "now-timer", id: "now-timer" }, "");
  root.append(
    el("h2", {}, "Сейчас"),
    el("div", { class: "card" },
      current
        ? [
            el("div", { class: "row" },
              dot((activityById(current.activity_id) || {}).color),
              el("div", { class: "now-name grow" }, current.activity || "Без активности"),
              current.is_pending && el("span", { class: "badge" }, "ждёт телефон")),
            timer,
            current.note && el("div", {}, current.note),
            el("div", { class: "muted small" }, `с ${isoTime(current.interval_start)}` +
              (isoDate(current.interval_start) !== today.from ? `, ${fmtDay(isoDate(current.interval_start))}` : "")),
            current.auto && el("div", { class: "auto-line" },
              el("span", { class: "chip" }, "авто"),
              el("span", { class: "grow small" }, current.auto.reason || "Записано агентом"),
              el("button", { class: "btn", onclick: () => cancelAuto(current.auto.entry_id) }, "Отменить")),
          ]
        : el("div", { class: "muted" }, "Ничего не идёт"),
      el("div", { class: "muted small", style: "margin-top:8px" },
        `Телефон на связи: ${fmtAgo(server.last_received_at, server.now)}`),
    ),
  );
  if (current) {
    const tick = () => (timer.textContent = fmtTimer(serverNow() - current.interval_start_ts));
    tick();
    clearInterval(renderNow.ticker);
    renderNow.ticker = setInterval(tick, 1000);
  }

  const note = el("input", { type: "text", id: "start-note", placeholder: "Заметка (необязательно)", maxlength: "500", "aria-label": "Заметка" });
  root.append(
    el("h2", {}, "Начать"),
    note,
    el("div", { class: "acts" }, liveActivities().map((a) =>
      el("button", {
        class: "act",
        "aria-current": current && current.activity_id === a.id ? "true" : null,
        onclick: () => guarded(async () => {
          await api("/api/web/intervals", { method: "POST", body: { activity_id: a.id, note: note.value.trim() || null } });
          await loadNow();
          toast(`Начато: ${a.name}`);
        }),
      },
        dot(a.color),
        el("span", { class: "grow" },
          a.path.length > 1 && el("span", { class: "parent" }, a.path.slice(0, -1).join(" / ")),
          a.name)))),
  );

  const rows = [...today.intervals].reverse();
  root.append(
    el("div", { class: "row", style: "margin-top:28px" },
      el("h2", { class: "grow", style: "margin:0" }, `Сегодня, ${fmtDay(today.from)}`),
      el("button", { class: "link", onclick: () => openIntervalDialog(null) }, "Добавить запись")),
    el("div", { class: "list", style: "margin-top:8px" },
      rows.length
        ? rows.map((i) => intervalRow(i))
        : el("div", { class: "empty" }, "За сегодня записей нет")),
  );
}

function intervalRow(interval) {
  return el("button", { class: "item", onclick: () => openIntervalDialog(interval) },
    el("span", { class: "time" }, isoTime(interval.start)),
    dot((activityById(interval.activity_id) || {}).color),
    el("span", { class: "grow" },
      el("div", { class: "row", style: "gap:8px" },
        el("span", { class: "ellipsis" }, interval.activity || "Без активности"),
        interval.auto && el("span", { class: "chip" }, "авто")),
      interval.note && el("div", { class: "muted small ellipsis" }, interval.note),
      interval.is_pending && el("div", { class: "pending small" }, "ждёт телефон")),
    el("span", { class: "dur" }, interval.is_running ? `идёт ${fmtDur(interval.seconds)}` : fmtDur(interval.seconds)));
}

function cancelAuto(entryId) {
  return guarded(async () => {
    await api(`/api/web/agent/entries/${entryId}/cancel`, { method: "POST" });
    if ($("#dialog").open) $("#dialog").close();
    await refresh();
    toast("Авто-запись отменена");
  });
}

function proposalText(proposal) {
  const tz = state.server.tz;
  const activity = activityById(proposal.activity_id);
  const start = tsParts(proposal.start, tz);
  const day = start.date !== state.today.from ? `, ${fmtDay(start.date)}` : "";
  const until = proposal.end ? ` до ${tsParts(proposal.end, tz).time}` : "";
  return `${activity ? activity.path.join(" / ") : "Активность"} с ${start.time}${until}${day}`;
}

// "Switch to X since 14:05?": yes, yes with changes, no.
function proposalCard(proposal) {
  const answer = (path, body) => guarded(async () => {
    await api(`/api/web/proposals/${proposal.id}/${path}`, { method: "POST", body: body || {} });
    await refresh();
  });
  return el("div", { class: "card proposal" },
    el("div", { class: "muted small" }, "Предложение"),
    el("div", { class: "proposal-title" }, proposalText(proposal)),
    proposal.reason && el("div", { class: "muted small" }, proposal.reason),
    el("div", { class: "actions" },
      el("button", { class: "btn primary", onclick: () => answer("accept") }, "Да"),
      el("button", { class: "btn", onclick: () => openProposalDialog(proposal) }, "Изменить"),
      el("button", { class: "btn", onclick: () => answer("reject") }, "Нет")));
}

function openProposalDialog(proposal) {
  const dialog = $("#dialog");
  const tz = state.server.tz;
  const offset = isoOffset(state.today.now);
  const start = tsParts(proposal.start, tz);
  const select = el("select", { id: "dlg-activity" }, liveActivities().map((a) =>
    el("option", { value: a.id, selected: proposal.activity_id === a.id }, a.path.join(" / "))));
  const date = el("input", { type: "date", id: "dlg-date", value: start.date, max: isoDate(state.today.now) });
  const time = el("input", { type: "time", id: "dlg-time", value: start.time });
  const close = () => dialog.close();
  const save = () => guarded(async () => {
    const body = {};
    if (Number(select.value) !== proposal.activity_id) body.activity_id = Number(select.value);
    if (date.value !== start.date || time.value !== start.time) {
      const ts = toUnix(date.value, time.value, offset);
      if (Number.isNaN(ts)) throw new Error("Укажите дату и время");
      body.start = ts;
    }
    await api(`/api/web/proposals/${proposal.id}/accept`, { method: "POST", body });
    close();
    await refresh();
  });
  dialog.replaceChildren(
    el("h3", {}, "Да, но иначе"),
    proposal.reason && el("div", { class: "muted small" }, proposal.reason),
    el("label", { for: "dlg-activity" }, "Активность"), select,
    el("div", { class: "two" },
      el("div", {}, el("label", { for: "dlg-date" }, "Дата начала"), date),
      el("div", {}, el("label", { for: "dlg-time" }, "Время начала"), time)),
    el("div", { class: "actions" },
      el("button", { class: "btn primary", onclick: save }, "Записать"),
      el("button", { class: "btn", onclick: close }, "Отмена")));
  dialog.showModal();
}

// Add a past interval (interval === null) or edit an existing one.
function openIntervalDialog(interval) {
  const dialog = $("#dialog");
  const nowIso = state.today.now;
  const startIso = interval ? interval.interval_start : nowIso;
  const select = el("select", { id: "dlg-activity" }, liveActivities().map((a) =>
    el("option", { value: a.id, selected: interval && interval.activity_id === a.id }, a.path.join(" / "))));
  const date = el("input", { type: "date", id: "dlg-date", value: isoDate(startIso), max: isoDate(nowIso) });
  const time = el("input", { type: "time", id: "dlg-time", value: isoTime(startIso) });
  const note = el("input", { type: "text", id: "dlg-note", value: (interval && interval.note) || "", maxlength: "500" });
  const close = () => dialog.close();

  const save = () => guarded(async () => {
    const chosen = Number(select.value);
    const ts = toUnix(date.value, time.value, isoOffset(startIso));
    if (!date.value || !time.value || Number.isNaN(ts)) throw new Error("Укажите дату и время");
    if (!interval) {
      await api("/api/web/intervals", { method: "POST", body: { activity_id: chosen, note: note.value.trim() || null, time: ts } });
    } else {
      const body = {};
      if (chosen !== interval.activity_id) body.activity_id = chosen;
      if (note.value.trim() !== (interval.note || "")) body.note = note.value.trim() || null;
      if (date.value !== isoDate(startIso) || time.value !== isoTime(startIso)) body.time = ts;
      if (Object.keys(body).length) await api(`/api/web/intervals/${interval.interval_id}`, { method: "PATCH", body });
    }
    close();
    await refresh();
  });

  const remove = () => guarded(async () => {
    await api(`/api/web/intervals/${interval.interval_id}`, { method: "DELETE" });
    close();
    await refresh();
  });

  dialog.replaceChildren(
    el("h3", {}, interval ? "Запись" : "Добавить запись"),
    interval && interval.auto
      ? el("div", { class: "auto-box" },
          el("div", { class: "row", style: "gap:8px" },
            el("span", { class: "chip" }, "авто"),
            el("span", { class: "small" }, interval.auto.origin === "proposal" ? "Вы приняли предложение агента" : "Записано агентом")),
          interval.auto.reason && el("div", { class: "small", style: "margin-top:6px" }, interval.auto.reason),
          el("div", { class: "actions", style: "margin-top:10px" },
            el("button", { class: "btn danger", onclick: () => cancelAuto(interval.auto.entry_id) }, "Отменить авто-запись")))
      : el("div", { class: "muted small" }, "Запись длится до начала следующей."),
    el("label", { for: "dlg-activity" }, "Активность"), select,
    el("div", { class: "two" },
      el("div", {}, el("label", { for: "dlg-date" }, "Дата начала"), date),
      el("div", {}, el("label", { for: "dlg-time" }, "Время начала"), time)),
    el("label", { for: "dlg-note" }, "Заметка"), note,
    el("div", { class: "actions" },
      el("button", { class: "btn primary", onclick: save }, "Сохранить"),
      el("button", { class: "btn", onclick: close }, "Отмена"),
      el("span", { class: "spacer" }),
      interval && el("button", { class: "btn danger", onclick: remove }, "Удалить")),
  );
  dialog.showModal();
}

// --- tab: report ---

async function loadReport() {
  const { mode, date } = state.report;
  const [from, to] = mode === "week" ? weekOf(date) : [date, date];
  const [summary, timeline] = await Promise.all([
    api(`/api/summary?from=${from}&to=${to}&live=1`),
    mode === "day" ? api(`/api/timeline?from=${from}&live=1`) : null,
  ]);
  renderReport(summary, timeline);
}

function renderReport(summary, timeline) {
  const root = $("#tab-report");
  const { mode, date } = state.report;
  const step = mode === "week" ? 7 : 1;
  const go = (newDate, newMode) => {
    state.report.date = newDate;
    if (newMode) state.report.mode = newMode;
    guarded(loadReport);
  };
  const modeButton = (value, label) =>
    el("button", { "aria-pressed": mode === value ? "true" : "false", onclick: () => go(date, value) }, label);
  const label = mode === "week" ? `${fmtDay(summary.from)} – ${fmtDay(summary.to)}` : fmtDay(summary.from);
  const today = state.today ? state.today.from : date;

  root.replaceChildren(
    el("div", { class: "seg", style: "margin-top:16px" }, modeButton("day", "День"), modeButton("week", "Неделя")),
    el("div", { class: "range" },
      el("button", { class: "btn", "aria-label": "Раньше", onclick: () => go(shiftDate(date, -step)) }, "←"),
      el("div", { class: "label" }, label),
      el("button", { class: "btn", "aria-label": "Позже", disabled: summary.to >= today, onclick: () => go(shiftDate(date, step)) }, "→")),
    el("h2", {}, "Записано"),
    el("div", { class: "card" },
      el("div", { class: "total" }, fmtDur(summary.total_seconds)),
      el("div", { class: "muted small" }, `Данные телефона на ${summary.data_as_of ? isoTime(summary.data_as_of) + ", " + fmtDay(isoDate(summary.data_as_of)) : "—"}`)),
    el("h2", {}, "По активностям"),
    el("div", { class: "list" },
      summary.activities.length
        ? summary.activities.map((a) =>
            el("div", { class: "item" },
              dot((activityById(a.activity_id) || {}).color),
              el("div", { class: "grow" },
                el("div", { class: "row" },
                  el("span", { class: "grow ellipsis" }, a.activity_path.join(" / ") || "Без активности"),
                  el("span", { class: "muted small num" }, `${Math.round(a.share * 100)}%`),
                  el("span", { class: "dur" }, fmtDur(a.seconds))),
                el("div", { class: "bar" }, el("i", { style: `width:${(a.share * 100).toFixed(1)}%` })))))
        : el("div", { class: "empty" }, "Записей нет")),
  );

  if (mode === "week") {
    root.append(
      el("h2", {}, "По дням"),
      el("div", { class: "list" }, summary.days.map((d) =>
        el("button", { class: "item", onclick: () => go(d.date, "day") },
          el("span", { class: "grow" }, fmtDay(d.date)),
          el("span", { class: "muted small ellipsis" }, d.activities.slice(0, 2).map((a) => a.activity).join(", ")),
          el("span", { class: "dur" }, fmtDur(d.total_seconds))))),
    );
  } else if (timeline) {
    root.append(
      el("h2", {}, "Записи"),
      el("div", { class: "list" },
        timeline.intervals.length
          ? timeline.intervals.map((i) => intervalRow(i))
          : el("div", { class: "empty" }, "Записей нет")),
    );
  }
}

// --- tab: server ---

async function loadServer() {
  [state.server, state.agent] = await Promise.all([api("/api/web/server"), api("/api/web/agent")]);
  renderServer();
}

const COMMAND_OPS = { create: "Новая запись", update: "Правка записи", delete: "Удаление записи" };
const COMMAND_STATUS = { pending: "ждёт телефон", applied: "применено", failed: "не применено" };
const ENTRY_STATUS = {
  pending: "ждёт телефон", applied: "записано", failed: "телефон не принял",
  changed_by_user: "вы изменили", cancelled_by_user: "вы отменили", withdrawn: "агент отозвал",
};
const PROPOSAL_STATUS = {
  pending: "ждёт ответа", accepted: "принято", rejected: "отклонено",
  expired: "истекло", superseded: "заменено новым", withdrawn: "агент отозвал",
};

function renderServer() {
  const root = $("#tab-server");
  const s = state.server;
  const system = s.system ? JSON.parse(s.system) : null;
  const stamp = (ts) => (ts ? `${fmtStamp(ts, s.tz)} (${fmtAgo(ts, s.now)})` : "никогда");
  const tokensBox = el("div", {});
  const tokensButton = el("div", { class: "actions" });

  const showTokens = () => guarded(async () => {
    const t = await api("/api/web/tokens");
    tokensButton.hidden = true;
    tokensBox.replaceChildren(
      el("label", {}, "Токен для приложения на телефоне"),
      el("code", { class: "secret" }, t.sync_token),
      el("label", {}, "Токен только для чтения (агентам)"),
      t.read_token ? el("code", { class: "secret" }, t.read_token) : el("div", { class: "muted small" }, "Не задан на сервере"),
      el("label", {}, "Токен агента (чтение, свои записи и предложения)"),
      t.agent_token ? el("code", { class: "secret" }, t.agent_token) : el("div", { class: "muted small" }, "Не задан на сервере"),
    );
  });

  tokensButton.append(el("button", { class: "btn", onclick: showTokens }, "Показать токены"));

  root.replaceChildren(
    el("h2", {}, "Телефон"),
    el("div", { class: "card" }, el("dl", { class: "kv" },
      el("dt", {}, "Последняя связь"), el("dd", {}, stamp(s.last_received_at)),
      el("dt", {}, "Данные на момент"), el("dd", {}, stamp(s.data_as_of)),
      el("dt", {}, "Полная выгрузка"), el("dd", {}, stamp(s.last_full_at)),
      el("dt", {}, "Устройство"), el("dd", {}, system ? `${system.device}, ${system.os}` : "—"),
      el("dt", {}, "Приложение"), el("dd", {}, system ? `${system.version} (${system.build})` : "—"),
      el("dt", {}, "Часовой пояс"), el("dd", {}, s.tz))),

    el("h2", {}, "Подключение"),
    el("div", { class: "card" },
      el("label", { style: "margin-top:0" }, "Адрес сервера для приложения"),
      el("code", { class: "secret" }, location.origin),
      tokensBox,
      tokensButton),

    el("h2", {}, "Агент"),
    agentCard(),

    el("h2", {}, "Изменения с веба и от агента"),
    el("div", { class: "list" },
      s.commands.length
        ? s.commands.map((c) =>
            el("div", { class: "item" },
              el("span", { class: "grow" },
                el("div", {}, COMMAND_OPS[c.op] || c.op,
                  c.activity_id !== null && activityById(c.activity_id) ? `: ${activityById(c.activity_id).name}` : "",
                  c.source === "agent" && el("span", { class: "chip", style: "margin-left:8px" }, "авто")),
                el("div", { class: c.status === "applied" ? "muted small" : "pending small" },
                  `${fmtStamp(c.created_at, s.tz)} · ${COMMAND_STATUS[c.status] || c.status}`),
                c.error && el("div", { class: "muted small" }, c.error)),
              (c.status === "failed" || (c.status === "pending" && !c.sent_at)) &&
                el("button", { class: "link", onclick: () => guarded(async () => {
                  await api(`/api/web/commands/${c.id}`, { method: "DELETE" });
                  await loadServer();
                }) }, c.status === "failed" ? "Скрыть" : "Отменить")))
        : el("div", { class: "empty" }, "Изменений с веба не было")),

    el("h2", {}, "Данные"),
    el("div", { class: "list scroll" },
      el("table", {},
        el("thead", {}, el("tr", {}, el("th", {}, "Коллекция"), el("th", { class: "n" }, "Записей"), el("th", { class: "n" }, "Удалено"))),
        el("tbody", {}, s.counts.map((c) =>
          el("tr", {}, el("td", {}, c.entity_type), el("td", { class: "n" }, c.live), el("td", { class: "n" }, c.deleted))),
          el("tr", {}, el("td", {}, "Размер базы"), el("td", { class: "n", colspan: "2" }, fmtBytes(s.db_bytes)))))),

    el("h2", {}, "Резервные копии"),
    el("div", { class: "list" },
      s.backups.length
        ? s.backups.map((b) =>
            el("div", { class: "item" },
              el("span", { class: "grow" }, fmtStamp(b.backup_time, s.tz)),
              el("span", { class: "muted small num" }, fmtBytes(b.gzip_bytes)),
              el("a", { href: `/api/web/backups/${b.id}`, download: true }, "Скачать")))
        : el("div", { class: "empty" }, "Копий пока нет")),
    el("div", { class: "muted small", style: "margin-top:8px" },
      "Одна копия в день. Файл восстанавливается в приложении: Settings → Restore."),

    el("h2", {}, "История выгрузок с изменениями"),
    el("div", { class: "list" },
      s.syncs.length
        ? s.syncs.map((r) =>
            el("div", { class: "item" },
              el("span", { class: "grow" },
                el("div", {}, fmtStamp(r.received_at, s.tz)),
                el("div", { class: "muted small" }, r.is_partial ? "последние записи" : "полная выгрузка")),
              el("span", { class: "muted small num right" },
                `новых ${r.created} · изменено ${r.updated} · удалено ${r.deleted}`)))
        : el("div", { class: "empty" }, "Выгрузок не было")),
  );
}

function agentCard() {
  const a = state.agent;
  const tz = state.server.tz;
  const toggle = el("input", { type: "checkbox", id: "agent-enabled", checked: a.enabled });
  toggle.addEventListener("change", () => guarded(async () => {
    await api("/api/web/agent", { method: "PUT", body: { enabled: toggle.checked } });
    await loadServer();
    toast(toggle.checked ? "Агенту разрешено писать" : "Агент только читает");
  }));
  const span = (item) => {
    const start = tsParts(item.start, tz);
    return `${start.time}${item.end ? "–" + tsParts(item.end, tz).time : ""}, ${fmtDay(start.date)}`;
  };
  const rows = [
    ...a.recent_proposals.map((p) => ({ at: p.created_at, kind: "Предложение", item: p, status: PROPOSAL_STATUS[p.status] || p.status, open: p.status === "pending" })),
    ...a.recent_entries.filter((e) => e.origin === "agent").map((e) => ({ at: e.created_at, kind: "Запись", item: e, status: ENTRY_STATUS[e.status] || e.status, open: e.status === "pending" })),
  ].sort((x, y) => y.at - x.at).slice(0, 15);
  return el("div", {},
    el("div", { class: "card" },
      el("label", { class: "switch", for: "agent-enabled" }, toggle,
        el("span", {}, "Разрешить агенту записи и предложения")),
      el("div", { class: "muted small", style: "margin-top:8px" },
        a.enabled ? "Агент пишет записи сам и присылает предложения." : "Выключено: агент только читает.",
        a.has_token ? "" : " Токен агента на сервере не задан, так что писать пока некому.")),
    rows.length
      ? el("div", { class: "list", style: "margin-top:8px" }, rows.map((r) =>
          el("div", { class: "item" },
            el("span", { class: "grow" },
              el("div", {}, `${r.kind}: ${(activityById(r.item.activity_id) || { name: "?" }).name}, ${span(r.item)}`),
              r.item.reason && el("div", { class: "muted small" }, r.item.reason),
              el("div", { class: r.open ? "pending small" : "muted small" }, r.status)))))
      : null);
}

// --- shell ---

const LOADERS = { now: loadNow, report: loadReport, server: loadServer };

async function refresh() {
  if (state.tab !== "now") await loadNow();
  await LOADERS[state.tab]();
}

function selectTab(tab) {
  state.tab = tab;
  for (const button of document.querySelectorAll(".tabs button")) {
    button.setAttribute("aria-selected", button.dataset.tab === tab ? "true" : "false");
  }
  for (const name of Object.keys(LOADERS)) $(`#tab-${name}`).hidden = name !== tab;
  history.replaceState(null, "", tab === "now" ? location.pathname : `#${tab}`);
  guarded(LOADERS[tab]);
}

for (const button of document.querySelectorAll(".tabs button")) {
  button.addEventListener("click", () => selectTab(button.dataset.tab));
}
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && !$("#dialog").open) guarded(LOADERS[state.tab]);
});
setInterval(() => {
  if (!document.hidden && !$("#dialog").open && state.tab === "now" && document.activeElement.id !== "start-note") guarded(loadNow);
}, 10000);

// A tab can be bookmarked: /#report, /#server.
const initialTab = location.hash.slice(1);
if (initialTab === "report" || initialTab === "server") {
  guarded(loadNow).then(() => selectTab(initialTab));
} else {
  guarded(loadNow);
}

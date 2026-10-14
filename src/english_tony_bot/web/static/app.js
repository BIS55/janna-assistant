"use strict";
(() => {
  const tg = window.Telegram?.WebApp;
  const initData = tg?.initData || ""; // Raw signed payload; identity is verified only on the server.
  const byId = (id) => document.getElementById(id);
  const list = byId("tasks"), notice = byId("notice"), detail = byId("detail");
  const statusNames = {new: "🆕 Новая", in_progress: "▶ В работе", waiting: "⏳ Ожидает", done: "✅ Выполнена", cancelled: "🚫 Отменена"};
  const priorityNames = {low: "Низкий", normal: "🟡 Обычный", high: "🔴 Высокий"};
  const actions = {in_progress: "▶ В работу", waiting: "⏳ Ожидает", done: "✅ Выполнить", cancelled: "🚫 Отменить", new: "↩ В новые"};
  let filter = "all", busy = false, detailId = null;
  function node(tag, className, text) {
    const result = document.createElement(tag);
    if (className) result.className = className;
    if (text !== undefined) result.textContent = text;
    return result;
  }
  function controls(disabled) {
    document.querySelectorAll("button:not(#close-detail)").forEach((button) => { button.disabled = disabled; });
  }
  function authFailure() {
    list.replaceChildren();
    notice.textContent = "Откройте панель из Janna Assistant в Telegram.";
    notice.hidden = false;
    byId("retry").hidden = true;
    controls(true);
  }
  async function api(path, options = {}) {
    const result = await fetch(path, {...options, cache: "no-store", credentials: "omit", headers: {
      "Authorization": `tma ${initData}`, ...(options.body ? {"Content-Type": "application/json"} : {})
    }});
    if (!result.ok) { const error = new Error("API unavailable"); error.status = result.status; throw error; }
    return result.json();
  }
  function deadline(task) {
    if (!task.due_date) return task.due_text || "Без срока";
    const [year, month, day] = task.due_date.split("-");
    return `${day}.${month}.${year}`;
  }
  function addActions(container, task, full, errorNode) {
    if (["done", "cancelled"].includes(task.status)) return;
    const available = full ? Object.keys(actions) : [task.status === "in_progress" ? "waiting" : "in_progress", "done"];
    available.filter((status) => status !== task.status).forEach((status) => {
      const button = node("button", "", actions[status]);
      button.dataset.status = status;
      button.addEventListener("click", () => change(task.id, status, errorNode));
      container.append(button);
    });
  }
  function renderCard(task) {
    const card = node("article", "task-card");
    const title = node("button", "task-title", task.title);
    title.addEventListener("click", () => openTask(task.id));
    const meta = node("div", "task-meta");
    [priorityNames[task.priority], deadline(task), statusNames[task.status]].forEach((value) => meta.append(node("span", "", value)));
    const buttons = node("div", "actions"), error = node("p", "card-error");
    addActions(buttons, task, false, error);
    card.append(title, meta, buttons, error);
    return card;
  }
  function renderDetail(task) {
    detailId = task.id;
    byId("detail-title").textContent = task.title;
    byId("detail-meta").textContent = `${statusNames[task.status]} · ${priorityNames[task.priority]} · ${deadline(task)}`;
    byId("detail-description").textContent = task.description || "Нет дополнительных деталей.";
    byId("detail-source").textContent = `${task.source_subject || "Без темы"}\n${task.source_sender || "Источник не указан"}`;
    byId("detail-error").textContent = "";
    byId("detail-actions").replaceChildren();
    addActions(byId("detail-actions"), task, true, byId("detail-error"));
  }
  async function openTask(id) {
    if (busy) return;
    busy = true; controls(true);
    let denied = false;
    try { renderDetail(await api(`/api/tasks/${id}`)); detail.showModal(); }
    catch (error) {
      denied = [401, 403].includes(error.status);
      if (denied) authFailure(); else { notice.textContent = "Не удалось загрузить задачу."; notice.hidden = false; }
    } finally { busy = false; controls(denied); }
  }
  async function load() {
    if (busy) return;
    busy = true; controls(true); byId("retry").hidden = true;
    notice.textContent = "Загружаем задачи…"; notice.hidden = false;
    let denied = false;
    try {
      const [counts, result] = await Promise.all([api("/api/dashboard"), api(`/api/tasks?filter=${filter}&limit=100`)]);
      ["overdue", "today", "in_progress", "waiting"].forEach((key) => { byId(`count-${key}`).textContent = counts[key]; });
      byId("total").textContent = `Активных: ${counts.active}`;
      list.replaceChildren(...result.tasks.map(renderCard));
      notice.textContent = result.tasks.length ? "" : "🎉 Здесь пока нет задач.";
      notice.hidden = result.tasks.length > 0;
      byId("list-note").textContent = result.total > result.tasks.length ? `Показано ${result.tasks.length} из ${result.total}. Уточните фильтр.` : "";
    } catch (error) {
      list.replaceChildren();
      denied = [401, 403].includes(error.status);
      if (denied) authFailure(); else { notice.textContent = "Не удалось загрузить задачи."; byId("retry").hidden = false; }
    } finally { busy = false; controls(denied); }
  }
  async function change(id, status, errorNode) {
    if (busy) return;
    busy = true; controls(true); errorNode.textContent = "";
    let changed = false, denied = false;
    try {
      const task = await api(`/api/tasks/${id}/status`, {method: "PATCH", body: JSON.stringify({status})});
      if (detail.open && detailId === id) renderDetail(task);
      changed = true;
    } catch (error) {
      denied = [401, 403].includes(error.status);
      if (denied) { detail.close(); authFailure(); }
      else errorNode.textContent = "Не удалось изменить задачу. Попробуйте ещё раз.";
    } finally { busy = false; controls(denied); }
    if (changed) await load(); // API refresh only; never reload the Mini App.
  }
  document.querySelectorAll("[data-filter]").forEach((button) => button.addEventListener("click", () => {
    if (busy || !initData) return;
    filter = button.dataset.filter;
    document.querySelectorAll("#filters button").forEach((chip) => chip.setAttribute("aria-pressed", String(chip.dataset.filter === filter)));
    load();
  }));
  byId("refresh").addEventListener("click", load);
  byId("retry").addEventListener("click", load);
  byId("close-detail").addEventListener("click", () => detail.close());
  if (!initData) { authFailure(); return; }
  tg.ready(); tg.expand();
  load();
})();

"use strict";

async function subscriptionCall(path, method = "GET", body) {
  const response = await fetch(`/api/v1${path}`, {
    method, cache: "no-store",
    headers: method === "GET" ? {} : { "Content-Type": "application/json", "X-SportsPulse-CSRF": "1" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    const messages = {
      401: "Войдите в аккаунт, чтобы управлять подписками.",
      403: "Запрос отклонён. Обновите страницу и войдите снова.",
      404: "Объект больше недоступен. Обновите каталог.",
      409: "Подписка на этот объект пока недоступна.",
      422: "Не удалось выбрать объект подписки. Обновите каталог.",
    };
    const error = new Error(messages[response.status] ?? "Не удалось обновить подписки. Повторите попытку.");
    error.status = response.status;
    throw error;
  }
  return response.status === 204 ? null : response.json();
}

async function subscriptionPages(path) {
  const result = [];
  for (let offset = 0; ; offset += 100) {
    const separator = path.includes("?") ? "&" : "?";
    const page = await subscriptionCall(`${path}${separator}limit=100&offset=${offset}`);
    result.push(...page.items);
    if (page.items.length < 100) return result;
  }
}

window.SportsPulseSubscriptions = (() => {
  let active = new Map();
  let loaded = false;
  let authenticated = null;
  let epoch = 0;
  let revision = 0;
  let pending = null;
  let scheduled = false;
  const busy = new Set();
  const controls = new Set();
  const keyOf = (kind, id) => `${kind}:${id}`;
  function paint(record) {
    const on = active.has(record.key);
    record.button.textContent = on ? "Отписаться" : "Подписаться";
    record.button.disabled = busy.has(record.key) || Boolean(pending) || (authenticated === true && !record.id);
    record.button.setAttribute("aria-pressed", String(on));
    record.button.setAttribute("aria-label", `${on ? "Отписаться от" : "Подписаться на"} ${record.name}`);
    record.button.setAttribute("aria-busy", String(busy.has(record.key)));
    record.button.classList.toggle("is-subscribed", on);
  }
  function repaint() {
    for (const record of controls) {
      if (!record.button.isConnected) controls.delete(record);
      else paint(record);
    }
  }
  function schedulePaint() {
    if (scheduled) return;
    scheduled = true;
    queueMicrotask(() => { scheduled = false; repaint(); });
  }
  async function load(force = false) {
    if (pending) return pending.promise;
    if (loaded && !force) return authenticated;
    const request = { epoch, revision };
    pending = request;
    schedulePaint();
    request.promise = (async () => {
      try {
        const items = await subscriptionPages("/me/subscriptions");
        if (epoch !== request.epoch) return false;
        if (revision === request.revision) active = new Map(items.map(item => [keyOf(item.kind, item.target_id), item]));
        loaded = true; authenticated = true;
        return true;
      } catch (error) {
        if (epoch !== request.epoch) return false;
        if (error.status === 401) {
          active.clear(); loaded = true; authenticated = false;
          return false;
        }
        throw error;
      } finally {
        if (pending === request) pending = null;
        schedulePaint();
      }
    })();
    return request.promise;
  }
  function button(kind, id, name, status) {
    const control = el("button", "Подписаться", "subscription-toggle");
    control.type = "button";
    const record = { button: control, kind, id: Number.isSafeInteger(id) && id > 0 ? id : null, name, key: keyOf(kind, id) };
    controls.add(record);
    paint(record);
    load().catch(error => { if (control.isConnected && status) status.textContent = error.message; });
    schedulePaint();
    control.addEventListener("click", async () => {
      if (busy.has(record.key)) return;
      const ownEpoch = epoch;
      try {
        const ready = await load();
        if (epoch !== ownEpoch) return;
        if (busy.has(record.key)) return;
        if (!ready) { document.querySelector("#open-account").click(); return; }
        if (!record.id) return;
        busy.add(record.key); revision += 1; repaint();
        const existing = active.get(record.key);
        let saved;
        if (existing) await subscriptionCall(`/me/subscriptions/${existing.id}`, "DELETE");
        else saved = await subscriptionCall("/me/subscriptions", "POST", { [`${kind}_id`]: id });
        if (epoch !== ownEpoch) return;
        if (existing) active.delete(record.key);
        else active.set(record.key, saved);
        revision += 1;
        if (status?.isConnected) status.textContent = existing ? `Подписка отменена: ${name}.` : `Подписка добавлена: ${name}.`;
        window.dispatchEvent(new CustomEvent("sportspulse:subscriptions-changed"));
      } catch (error) {
        if (epoch !== ownEpoch) return;
        if (status?.isConnected) status.textContent = error.message;
        if (error.status === 401) {
          active.clear(); loaded = true; authenticated = false;
          document.querySelector("#open-account").click();
        }
      } finally {
        if (epoch === ownEpoch) busy.delete(record.key);
        repaint();
      }
    });
    return control;
  }
  window.addEventListener("sportspulse:account-changed", () => {
    epoch += 1; revision += 1; active.clear(); busy.clear(); pending = null;
    loaded = false; authenticated = null; repaint();
  });
  return { load, button, items: () => [...active.values()] };
})();

async function renderSubscriptions() {
  const container = el("section", undefined, "panel subscription-panel");
  const status = el("p", "", "subscription-status");
  status.setAttribute("role", "status"); status.setAttribute("aria-live", "polite");
  const content = el("div");
  const toolbar = el("div", undefined, "subscription-toolbar");
  const catalog = link("Выбрать команды и игроков в каталоге", "#catalog");
  const retry = el("button", "Обновить", "news-more"); retry.type = "button";
  toolbar.append(catalog, retry);
  container.append(toolbar, status, content);
  main.replaceChildren(heading("Мои подписки", "Команды, игроки и лиги, за которыми вы следите"), container);
  let version = 0;
  const labels = { league: "Лиги", team: "Команды", person: "Игроки и сотрудники" };
  async function load() {
    const request = ++version;
    retry.disabled = true;
    status.textContent = "Загружаю подписки…";
    try {
      const authenticated = await window.SportsPulseSubscriptions.load(true);
      if (!container.isConnected || request !== version) return;
      content.replaceChildren();
      if (!authenticated) {
        status.textContent = "Войдите в аккаунт, чтобы управлять подписками.";
        const login = el("button", "Войти", "news-more"); login.type = "button";
        login.addEventListener("click", () => document.querySelector("#open-account").click());
        content.append(login); return;
      }
      const items = window.SportsPulseSubscriptions.items();
      status.textContent = items.length ? "" : "Подписок пока нет. Добавьте команды и игроков в каталоге.";
      for (const kind of ["team", "person", "league"]) {
        const group = items.filter(item => item.kind === kind).sort((a,b) => a.name.localeCompare(b.name,"ru"));
        if (!group.length) continue;
        const section = el("section", undefined, "subscription-group");
        section.append(el("h2", labels[kind]));
        const list = el("ul", undefined, "subscription-list");
        for (const item of group) {
          const row = el("li");
          row.append(el("span", item.name), window.SportsPulseSubscriptions.button(item.kind, item.target_id, item.name, status));
          list.append(row);
        }
        section.append(list); content.append(section);
      }
    } catch (error) { if (container.isConnected && request === version) status.textContent = error.message; }
    finally { if (container.isConnected && request === version) retry.disabled = false; }
  }
  retry.addEventListener("click", load);
  await load();
}

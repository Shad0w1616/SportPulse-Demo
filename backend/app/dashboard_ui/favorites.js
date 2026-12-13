"use strict";

const favoritesURL = "/api/v1/me/news/favorites";
const pendingFavoriteControls = [];
const busyFavorites = new Set();
const changedFavorites = new Map();
let favoriteAccountVersion = 0;

window.addEventListener("sportspulse:account-changed", () => {
  favoriteAccountVersion += 1;
  busyFavorites.clear();
  changedFavorites.clear();
});

function paintFavorite(button, saved) {
  button.setAttribute("aria-pressed", String(saved));
  button.textContent = saved ? "Убрать из избранного" : "В избранное";
  button.disabled = false;
}

async function loadFavoriteControls() {
  const version = favoriteAccountVersion;
  const queued = pendingFavoriteControls.splice(0).filter(button => button.isConnected);
  for (let start = 0; start < queued.length; start += 100) {
    const buttons = queued.slice(start, start + 100);
    const query = new URLSearchParams();
    const previousChanges = new Map();
    for (const id of new Set(buttons.map(button => button.dataset.favoriteId))) {
      query.append("publication_id", id);
      previousChanges.set(id, changedFavorites.get(id));
    }
    try {
      const response = await fetch(`${favoritesURL}/status?${query}`, { cache: "no-store" });
      const guest = response.status === 401;
      if (!response.ok && !guest) throw new Error();
      const ids = new Set(guest ? [] : (await response.json()).ids.map(String));
      if (version !== favoriteAccountVersion) return;
      for (const button of buttons) {
        const id = button.dataset.favoriteId;
        const change = changedFavorites.get(id);
        button.dataset.favoriteGuest = String(guest);
        paintFavorite(button, change !== previousChanges.get(id) ? change.saved : ids.has(id));
      }
    } catch {
      if (version !== favoriteAccountVersion) return;
      for (const button of buttons) {
        button.textContent = "Проверить избранное";
        button.disabled = false;
      }
    }
  }
}

function queueFavoriteControl(button) {
  button.disabled = true;
  if (!pendingFavoriteControls.length) queueMicrotask(loadFavoriteControls);
  pendingFavoriteControls.push(button);
}

function favoriteControl(publicationId, { saved = false, onRemoved } = {}) {
  const wrap = el("div", undefined, "favorite-action");
  const button = el("button", "В избранное", "news-more");
  const status = el("span", "", "meta");
  status.setAttribute("role", "status");
  button.type = "button";
  button.dataset.favoriteId = String(publicationId);
  if (saved) paintFavorite(button, true);
  else queueFavoriteControl(button);
  button.addEventListener("click", async () => {
    if (button.dataset.favoriteGuest === "true") {
      document.querySelector("#open-account").click();
      return;
    }
    if (!button.hasAttribute("aria-pressed")) {
      queueFavoriteControl(button);
      return;
    }
    if (busyFavorites.has(publicationId)) return;
    const version = favoriteAccountVersion;
    const wasSaved = button.getAttribute("aria-pressed") === "true";
    busyFavorites.add(publicationId);
    button.disabled = true;
    status.textContent = "";
    try {
      const response = await fetch(`${favoritesURL}/${publicationId}`, {
        method: wasSaved ? "DELETE" : "PUT",
        headers: { "X-SportsPulse-CSRF": "1" },
      });
      if (version !== favoriteAccountVersion) return;
      if (response.status === 401) {
        document.querySelector("#open-account").click();
        return;
      }
      if (!response.ok) throw new Error();
      changedFavorites.set(String(publicationId), { saved: !wasSaved });
      for (const candidate of document.querySelectorAll(`button[data-favorite-id="${publicationId}"]`)) {
        paintFavorite(candidate, !wasSaved);
      }
      if (wasSaved) onRemoved?.();
    } catch {
      status.textContent = "Не удалось обновить избранное. Повторите попытку.";
    } finally {
      if (version === favoriteAccountVersion) busyFavorites.delete(publicationId);
      button.disabled = false;
    }
  });
  wrap.append(button, status);
  return wrap;
}

async function renderFavorites() {
  const page = el("section", undefined, "news-page");
  const status = el("p", "", "meta");
  status.setAttribute("role", "status");
  const feed = el("div", undefined, "event-list news-feed");
  const more = el("button", "Показать ещё", "news-more");
  more.type = "button";
  more.hidden = true;
  page.append(status, feed, more);
  main.replaceChildren(heading("Избранное", "Сохранённые публикации"), page);
  let before = null;
  const showEmpty = () => {
    if (!feed.childElementCount && before === null) status.textContent = "Сохранённых публикаций пока нет.";
  };
  const load = async () => {
    more.disabled = true;
    status.textContent = "Загружаю избранное…";
    try {
      const query = before ? `?before=${encodeURIComponent(before)}` : "";
      const response = await fetch(favoritesURL + query, { cache: "no-store" });
      if (!page.isConnected) return;
      if (response.status === 401) {
        status.textContent = "Войдите, чтобы открыть избранное.";
        const login = el("button", "Войти", "news-more");
        login.type = "button";
        login.addEventListener("click", () => document.querySelector("#open-account").click());
        feed.replaceChildren(login);
        more.hidden = true;
        return;
      }
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (!page.isConnected) return;
      for (const item of data.items) {
        const card = telegramCard(item, {
          saved: true,
          onRemoved: () => { card.remove(); showEmpty(); },
        });
        feed.append(card);
      }
      before = data.next_before;
      status.textContent = "";
      showEmpty();
      more.hidden = before === null;
    } catch {
      status.textContent = "Не удалось загрузить избранное.";
      more.textContent = "Повторить";
      more.hidden = false;
    } finally {
      more.disabled = false;
    }
  };
  more.addEventListener("click", () => {
    more.textContent = "Показать ещё";
    load();
  });
  await load();
}

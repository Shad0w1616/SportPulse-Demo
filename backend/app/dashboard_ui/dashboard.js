"use strict";

const main = document.querySelector("#main");
const nav = document.querySelector("#navigation");
let dashboardRequest;
let showDashboard;
const positionLabels = { goaltender: "Вратарь", defender: "Защитник", forward: "Нападающий" };
const roleLabels = {
  player: "Игрок", assistant_coach: "Ассистент тренера", head_coach: "Главный тренер",
  listed_coach: "Тренер в справочнике", analyst: "Аналитик", club_manager: "Менеджер клуба"
};

function el(tag, content, className) {
  const element = document.createElement(tag);
  if (content !== undefined) element.textContent = content;
  if (className) element.className = className;
  return element;
}

function link(label, address) {
  if (typeof address !== "string" || (!/^(https?:\/\/|\/dashboard\/docs\/)/.test(address) &&
    !/^#(?:catalog|news|my-news|favorites|subscriptions|preferences|(?:team|league|source)\/[a-z0-9][a-z0-9-]{0,99}|person\/[1-9][0-9]{0,9})$/.test(address))) {
    return el("span", label, "meta");
  }
  const element = el("a", label);
  element.href = address;
  return element;
}

function displayDate(value) {
  const day = String(value ?? "").slice(0, 10);
  return /^\d{4}-\d{2}-\d{2}$/.test(day) ? day.split("-").reverse().join(".") : "—";
}

function heading(title, subtitle) {
  const block = el("div", undefined, "page-heading");
  const text = el("div");
  text.append(el("h1", title), el("p", subtitle, "subtitle"));
  const rink = el("div", undefined, "rink");
  rink.setAttribute("aria-hidden", "true");
  block.append(text, rink);
  return block;
}

function section(title, className = "detail-group") {
  const block = el("section", undefined, className);
  block.append(el("h3", title));
  return block;
}

function empty(text) {
  return el("p", text, "empty");
}

function metric(value, label) {
  const card = el("div", undefined, "kpi");
  card.append(el("strong", value), el("span", label));
  return card;
}

function newsFooter(entities, sources) {
  const footer = el("footer", undefined, "news-footer");
  const route = {
    league: entity => `#league/${entity.slug}`,
    team: entity => `#team/${entity.slug}`,
    person: entity => `#person/${entity.id}`,
  };
  const row = (caption, items, address, style) => {
    const unique = new Map(items.map(item => [`${item.kind ?? "source"}/${item.slug ?? item.id}`, item]));
    if (!unique.size) return;
    const line = el("div", undefined, "news-footer-row");
    const links = el("div", undefined, "news-footer-links");
    for (const item of unique.values()) {
      const anchor = link(item.name, address(item));
      if (style) anchor.classList.add(style);
      links.append(anchor);
    }
    line.append(el("span", caption, "meta"), links);
    footer.append(line);
  };
  const order = { league: 0, team: 1, person: 2 };
  const tags = entities.filter(entity => Object.hasOwn(route, entity.kind));
  tags.sort((a, b) => order[a.kind] - order[b.kind] || a.name.localeCompare(b.name, "ru"));
  row("Теги", tags, entity => route[entity.kind](entity), "tag");
  row("Источники", sources, source => `#source/${source.slug}`);
  return footer;
}

function newsCard(lead, time, badge, options) {
  const card = el("article", undefined, "event news-card");
  const meta = el("div", undefined, "news-meta");
  meta.append(time);
  if (badge) meta.append(badge);
  const top = el("div", undefined, "news-byline");
  top.append(meta, favoriteControl(lead.id, options));
  card.append(top, el("h2", lead.headline), window.SportsPulseNewsContent(lead));
  return card;
}

function appendNewsSources(card, lead, entities, sources) {
  if (sources.length < 2) {
    const original = el("div", undefined, "inline-links");
    original.append(link("Открыть оригинал ↗", lead.url));
    card.append(original);
  }
  card.append(newsFooter(entities, sources));
}

function telegramCard(item, options = {}) {
  const [lead] = item.posts;
  const stamp = new Intl.DateTimeFormat("ru-RU", {
    dateStyle: "medium", timeStyle: "short", timeZone: "Europe/Moscow",
  }).format(new Date(lead.published_at));
  const time = el("time", stamp);
  time.dateTime = lead.published_at;
  const badge = lead.status === "REVIEW_REQUIRED" ? el("span", "На проверке", "tag muted") : null;
  const card = newsCard(lead, time, badge, options);
  appendNewsSources(card, lead, item.entities ?? [], item.sources ?? []);
  return card;
}

function clubChanges(club, member) {
  const block = section("Пришли / Ушли");
  if (club.kind === "national") {
    block.append(empty("Для сборной здесь будут доступны изменения вызовов после загрузки составов."));
    return block;
  }
  const status = el("p", member ? "Загружаю изменения состава…" : "Войдите, чтобы посмотреть изменения состава.", "detail-note");
  block.append(status);
  if (!member) return block;
  fetch(`/dashboard/teams/${club.slug}/changes`, { cache: "no-store" })
    .then(response => {
      if (!response.ok) throw new Error();
      return response.json();
    })
    .then(data => {
      if (!block.isConnected) return;
      status.textContent = `Подтверждённые переходы с ${displayDate(data.since)}.`;
      if (data.official) {
        const reference = el("p", undefined, "detail-note");
        reference.append(link("Таблица переходов межсезонья КХЛ ↗", data.official));
        block.append(reference);
      }
      const grid = el("div", undefined, "transfer-grid");
      for (const [direction, title] of [["in", "Пришли"], ["out", "Ушли"]]) {
        const column = el("div");
        column.append(el("h4", title));
        const entries = data.items.filter(item => item.direction === direction);
        if (!entries.length) column.append(el("p", "В реестре пока нет подтверждённых переходов.", "detail-note"));
        const list = el("ul");
        for (const item of entries) {
          const record = el("li");
          record.append(link(item.name, `#person/${item.person_id}`));
          record.append(el("span", displayDate(item.day), "meta"));
          record.append(link("Подтверждение КХЛ ↗", item.source_url));
          list.append(record);
        }
        column.append(list);
        grid.append(column);
      }
      block.append(grid);
    })
    .catch(() => { status.textContent = "Не удалось загрузить изменения состава."; });
  return block;
}

function playerTable(players, subscriptionStatus) {
  const wrap = el("div", undefined, "table-wrap");
  const table = el("table", undefined, "roster-table");
  const numbers = players.some(player => player.jersey_number !== undefined && player.jersey_number !== null);
  const positions = players.some(player => positionLabels[player.position]);
  const head = table.createTHead().insertRow();
  for (const value of [...(numbers ? ["Номер"] : []), "Игрок", ...(positions ? ["Амплуа"] : []), "Подписка"]) {
    const cell = el("th", value);
    cell.scope = "col";
    head.append(cell);
  }
  const body = table.createTBody();
  for (const player of players) {
    const row = body.insertRow();
    if (numbers) row.append(el("td", player.jersey_number ?? "—"));
    const name = el("td");
    name.append(link(player.name, `#person/${player.person_id}`));
    row.append(name);
    if (positions) row.append(el("td", positionLabels[player.position] ?? "—"));
    const actions = el("td");
    actions.append(window.SportsPulseSubscriptions.button("person", player.person_id, player.name, subscriptionStatus));
    row.append(actions);
  }
  wrap.append(table);
  return wrap;
}

function renderClub(detail, club, observations, view, subscriptionStatus) {
  const roster = observations?.roster_observation;
  const players = Array.isArray(roster?.players) ? roster.players : [];
  const coaches = Array.isArray(observations?.coach_observations) ? observations.coach_observations : [];
  const header = el("div", undefined, "section-head");
  const name = el("div");
  const title = el("div", undefined, "club-title");
  title.append(el("h2", club.name), window.SportsPulseSubscriptions.button("team", view.subscription_targets?.teams?.[club.slug], club.name, subscriptionStatus));
  name.append(title, el("p", view.catalog.countries[club.country] ?? club.country, "meta"));
  header.append(name, el("span", club.kind === "national" ? "Сборная" : "КХЛ", "club-pill"));
  const links = el("div", undefined, "inline-links");
  if (observations?.source_url) links.append(link("Карточка клуба ↗", observations.source_url));
  if (roster?.source_url) links.append(link("Страница состава ↗", roster.source_url));
  const transferSources = new Set((roster?.transfer_evidence ?? []).map(item => item.source_url));
  for (const address of transferSources) links.append(link("Подтверждённые переходы КХЛ ↗", address));
  if (club.kind === "national") links.append(link("Матч-центр ФХР ↗", view.catalog.evidence?.national_team));

  const playersBlock = section(players.length ? `Игроки · ${players.length}` : "Игроки");
  if (players.length) {
    playersBlock.append(
      el("p", `Состав загружен ${displayDate(roster.observed_on)}${transferSources.size ? "; учтены подтверждённые переходы КХЛ" : ""}.`, "detail-note"),
      playerTable(players, subscriptionStatus)
    );
  } else {
    playersBlock.append(empty(club.kind === "national"
      ? "Датированные вызовы пока не загружены."
      : !view.subscription_targets ? "Войдите в аккаунт, чтобы просмотреть доступные составы." : "Состав этого клуба пока не загружен."));
  }

  const coachBlock = section(coaches.length ? `Тренеры · ${coaches.length}` : "Штаб");
  if (coaches.length) {
    coachBlock.append(el("p", "Карточки из справочника КХЛ. Даты назначения и полный состав штаба не подтверждены.", "detail-note"));
    const list = el("ul", undefined, "coach-list");
    for (const coach of coaches) {
      const item = el("li");
      const label = el("div");
      label.append(el("strong", coach.full_name ?? coach.name));
      const extra = coach.additional_evidence;
      const role = extra?.role
        ? `${roleLabels[extra.role]} · ${displayDate(extra.evidence_on)}`
        : roleLabels[coach.role] ?? "Тренер";
      label.append(el("p", role, "meta"));
      item.append(label);
      const source = coach.profile_url ?? extra?.url ?? coach.evidence_urls?.[0];
      if (source) item.append(link("Источник ↗", source));
      list.append(item);
    }
    coachBlock.append(list);
  } else {
    coachBlock.append(empty("Подтверждённые назначения пока не загружены."));
  }
  detail.replaceChildren(header, links, clubChanges(club, view.subscription_targets), playersBlock, coachBlock);
  if (club.aliases?.length) {
    const aliases = section("Варианты названия");
    aliases.append(el("p", club.aliases.join(" · "), "detail-note"));
    detail.append(aliases);
  }
}

function renderCatalog(view, selectedSlug) {
  const { catalog } = view;
  const subscriptionStatus = el("p", "", "subscription-status");
  subscriptionStatus.setAttribute("role", "status");
  subscriptionStatus.setAttribute("aria-live", "polite");
  const clubs = catalog.clubs;
  const entries = clubs;
  const observations = new Map((view.observations?.clubs ?? []).map(row => [row.slug, row]));
  const count = slug => observations.get(slug)?.roster_observation?.players?.length ?? 0;
  const coaches = [...observations.values()].reduce((sum, row) => sum + (row.coach_observations?.length ?? 0), 0);
  const metrics = el("div", undefined, "kpis");
  metrics.append(metric(clubs.length, "Клубов в сезоне"));
  if (view.subscription_targets) {
    metrics.append(metric(`${clubs.filter(c => count(c.slug)).length}/${clubs.length}`, "Составы клубов"), metric(coaches, "Карточек тренеров"));
  } else {
    metrics.append(metric(new Set(clubs.map(club => club.country)).size, "Страны клубов"));
  }

  const catalogPanel = el("section", undefined, "panel");
  const label = el("label", "Найти клуб", "field-label");
  label.htmlFor = "club-search";
  const search = el("input");
  search.id = "club-search";
  search.type = "search";
  search.placeholder = "Название клуба";
  const filterLabel = el("label", undefined, "check");
  const filter = el("input");
  filter.type = "checkbox";
  filterLabel.append(filter, "Только с загруженным составом");
  const results = el("div", undefined, "club-list");
  catalogPanel.append(label, search, filterLabel, results);
  const detail = el("section", undefined, "panel");
  detail.setAttribute("aria-label", "Сведения о команде");
  const grid = el("div", undefined, "workspace");
  grid.append(catalogPanel, detail);
  let selected = clubs.find(c => c.slug === selectedSlug) ?? clubs.find(c => c.slug === "spartak-moscow") ?? clubs[0];

  function select(club, scroll) {
    selected = club;
    for (const button of results.querySelectorAll(".club-button")) {
      button.setAttribute("aria-pressed", String(button.dataset.club === club.slug));
    }
    renderClub(detail, club, observations.get(club.slug), view, subscriptionStatus);
    if (scroll && matchMedia("(max-width: 800px)").matches) detail.scrollIntoView({ block: "start" });
  }

  function renderList() {
    const query = search.value.trim().toLocaleLowerCase("ru");
    const matches = entries.filter(club => (!filter.checked || count(club.slug)) &&
      [club.name, ...(club.aliases ?? [])].some(name => name.toLocaleLowerCase("ru").includes(query)));
    results.replaceChildren();
    if (!matches.length) {
      results.append(empty("Команды не найдены."));
      detail.replaceChildren(empty("Измените поиск или снимите фильтр."));
      return;
    }
    for (const club of matches) {
      const button = el("button", undefined, "club-button");
      button.type = "button";
      button.dataset.club = club.slug;
      button.append(el("span", club.name), el("span", count(club.slug)
        ? `${club.country} · ${count(club.slug)}`
        : club.kind === "national" ? "Сборная" : club.country));
      button.addEventListener("click", () => select(club, true));
      const row = el("div", undefined, "club-row");
      row.append(button, window.SportsPulseSubscriptions.button("team", view.subscription_targets?.teams?.[club.slug], club.name, subscriptionStatus));
      results.append(row);
    }
    select(matches.includes(selected) ? selected : matches[0], false);
  }
  search.addEventListener("input", renderList);
  filter.addEventListener("change", renderList);
  renderList();
  const note = view.observations?.observed_on
    ? `Сезон ${catalog.season.slug} · составы от ${displayDate(view.observations.observed_on)}`
    : `Сезон ${catalog.season.slug}${!view.subscription_targets ? " · для просмотра составов войдите в аккаунт" : " · составы пока не загружены"}`;
  const league = el("div", undefined, "catalog-subscriptions");
  league.append(el("span", "Лига КХЛ"), window.SportsPulseSubscriptions.button("league", view.subscription_targets?.leagues?.khl, "КХЛ", subscriptionStatus));
  const overview = el("div", undefined, "catalog-overview");
  overview.append(metrics, league);
  main.replaceChildren(heading("Хоккейный каталог", note), overview, subscriptionStatus, grid);
}

function arrangeFeed(section, filters, feed, controls, directory, context) {
  section.classList.add("feed-layout");
  const sidebar = el("details", undefined, "feed-sidebar");
  sidebar.open = matchMedia("(min-width: 801px)").matches;
  sidebar.append(el("summary", "Фильтры"), filters);
  if (directory) sidebar.append(directory);
  const column = el("div", undefined, "feed-column");
  if (context) column.append(context);
  const actions = el("div", undefined, "feed-actions");
  actions.append(...controls);
  column.append(feed, actions);
  section.append(sidebar, column);
}

async function renderNews(view, personal = false) {
  if (personal) return renderPersonalFeed();
  const labels = { league: "Официальный канал лиги", club: "Клубы", news: "Новости", insider: "Инсайды" };
  const section = el("section", undefined, "news-page");
  const filters = el("div", undefined, "news-filters");
  const select = (label, options) => {
    const wrapper = el("div", undefined, "news-filter");
    const caption = el("label", label);
    const input = el("select");
    input.id = `news-${personal ? "personal" : "general"}-${filters.childElementCount}`;
    caption.htmlFor = input.id;
    for (const [value, caption] of options) {
      const option = el("option", caption);
      option.value = value;
      input.append(option);
    }
    wrapper.append(caption, input);
    filters.append(wrapper);
    return input;
  };
  const team = select("Подборка", [["", personal ? "Все мои подписки" : "Новости лиги (КХЛ)"], ...view.catalog.clubs.map(x => [x.slug, x.name])]);
  const kind = select("Тип канала", [["", "Все типы"], ...Object.entries(labels)]);
  const source = select("Канал", [["", "Все каналы"]]);
  const pool = el("details", undefined, "news-pool");
  const poolSummary = el("summary", "Каналы Telegram");
  pool.append(poolSummary);
  const channelList = el("ul");
  pool.append(channelList);
  const feed = el("div", undefined, "event-list news-feed");
  feed.setAttribute("aria-live", "polite");
  const more = el("button", "Показать ещё", "news-more");
  more.type = "button";
  more.hidden = true;
  arrangeFeed(section, filters, feed, [more], pool);
  main.replaceChildren(heading(personal ? "Мои новости" : "Новости лиги", personal ? "Подборка по вашим подпискам" : "Общие источники лиги и отдельные подборки команд"), section);
  let next = null;
  let lastRequest;
  const channelMap = new Map();

  const loadNews = async (offset = 0) => {
    lastRequest?.abort();
    const request = new AbortController();
    lastRequest = request;
    if (offset === 0) feed.replaceChildren(empty("Загружаю новости…"));
    more.hidden = true;
    const query = new URLSearchParams({ offset });
    for (const [key, filter] of [["team", team], ["kind", kind], ["source", source]]) {
      if (filter.value) query.set(key, filter.value);
    }
    try {
      const response = await fetch(`${personal ? "/api/v1/me/news" : "/dashboard/news"}?${query}`, { signal: request.signal, cache: "no-store" });
      if (response.status === 401) {
        channelMap.clear();
        channelList.replaceChildren();
        feed.replaceChildren(empty("Войдите в аккаунт, чтобы читать свои новости."));
        const login = el("button", "Войти", "news-more");
        login.type = "button";
        login.addEventListener("click", () => document.querySelector("#open-account").click());
        feed.append(login);
        return;
      }
      if (!response.ok) throw new Error("News temporarily unavailable");
      const data = await response.json();
      if (request.signal.aborted || !section.isConnected) return;
      {
        const chosenSource = source.value;
        channelMap.clear();
        source.replaceChildren(el("option", "Все каналы"));
        source.options[0].value = "";
        channelList.replaceChildren();
        poolSummary.textContent = `Каналы Telegram · ${data.channels.length}`;
        for (const channel of data.channels) {
          channelMap.set(channel.slug, channel);
          const option = el("option", channel.name);
          option.value = channel.slug;
          source.append(option);
          const item = el("li");
          item.append(link(channel.name, `#source/${channel.slug}`), el("span", labels[channel.kind], "meta"));
          channelList.append(item);
        }
        if (channelMap.has(chosenSource)) source.value = chosenSource;
        if (!data.channels.length) channelList.append(el("li", "Для этой подборки пока нет каналов с доступными публикациями."));
      }
      if (offset === 0) feed.replaceChildren();
      for (const item of data.items) feed.append(telegramCard(item));
      if (offset === 0 && !data.items.length) feed.append(empty(view.public && !personal ? "Публичных публикаций по этим фильтрам пока нет. Войдите в аккаунт для доступа к своей подборке." : "Публикаций по выбранным фильтрам пока нет."));
      next = data.next_offset;
      more.hidden = next === null;
    } catch (error) {
      if (error.name !== "AbortError" && section.isConnected) {
        feed.replaceChildren(empty("Не удалось загрузить новости. Попробуйте обновить страницу."));
      }
    }
  };
  for (const filter of [team, kind]) filter.addEventListener("change", () => { source.value = ""; loadNews(); });
  source.addEventListener("change", () => loadNews());
  more.addEventListener("click", () => { if (next !== null) loadNews(next); });
  await loadNews();
}

async function renderPersonalFeed() {
  const section = el("section", undefined, "news-page");
  const filters = el("form", undefined, "news-filters");
  const control = (title, type, choices) => {
    const wrap = el("div", undefined, "news-filter");
    const caption = el("label", title);
    const input = el(type === "select" ? "select" : "input");
    input.id = `personal-filter-${filters.childElementCount}`;
    caption.htmlFor = input.id;
    if (type !== "select") input.type = type;
    for (const [value, caption] of choices ?? []) {
      const option = el("option", caption); option.value = value; input.append(option);
    }
    wrap.append(caption, input); filters.append(wrap); return input;
  };
  const target = control("Объект подписки", "select", [["", "Все мои подписки"]]);
  const category = control("Категория", "select", [["", "Все категории"], ["transfer_contract", "Контракты и переходы"], ["injury", "Травмы"], ["roster_update", "Состав"], ["interview", "Интервью"], ["team_update", "Новости команды"], ["other", "Другое"]]);
  const source = control("Источник", "select", [["", "Все источники"]]);
  const apply = el("button", "Применить", "news-more"); apply.type = "submit"; filters.append(apply);
  const feed = el("div", undefined, "event-list news-feed"); feed.setAttribute("aria-live", "polite");
  const more = el("button", "Показать ещё", "news-more"); more.type = "button"; more.hidden = true;
  const reload = el("button", "Обновить новости", "news-more"); reload.type = "button";
  const digest = el("div", undefined, "digest-context");
  const digestParams = new URLSearchParams(location.search);
  if (digestParams.has("since") || digestParams.has("until")) {
    const clear = el("button", "Показать все новости", "news-more"); clear.type = "button";
    digest.append(el("span", "Открыты новости из ежедневной сводки."), clear);
    clear.addEventListener("click", () => {
      const query = new URLSearchParams(location.search);
      query.delete("since"); query.delete("until");
      history.replaceState(null, "", location.pathname + (query.size ? `?${query}` : "") + location.hash);
      digest.remove(); load();
    });
  }
  arrangeFeed(section, filters, feed, [more, reload], null, digest);
  main.replaceChildren(heading("Мои новости", "По вашим подпискам · сначала новые"), section);
  let next = null; let pending; let targets = [];
  const showCard = item => {
    const lead = item.publications[0];
    const stamp = el("time", new Intl.DateTimeFormat("ru-RU", { dateStyle: "medium", timeStyle: "short" }).format(new Date(item.published_at)));
    stamp.dateTime = item.published_at;
    const categoryName = Array.from(category.options).find(x => x.value === item.category)?.textContent;
    const card = newsCard(lead, stamp, categoryName ? el("span", categoryName, "tag") : null);
    appendNewsSources(card, lead, item.entities, item.sources ?? item.publications.map(post => post.source));
    return card;
  };
  const load = async (cursor = null) => {
    pending?.abort(); const request = new AbortController(); pending = request;
    more.hidden = true;
    if (!cursor) feed.replaceChildren(empty("Загружаю новости…"));
    const query = new URLSearchParams({ order: "desc" });
    const digestWindow = new URLSearchParams(location.search);
    for (const key of ["since", "until"]) {
      const value = digestWindow.get(key);
      if (value && value.length <= 64 && /^\d{4}-\d{2}-\d{2}T.*(?:Z|[+-]\d{2}:\d{2})$/.test(value) && !Number.isNaN(new Date(value).getTime())) query.set(key, value);
    }
    if (cursor) query.set("cursor", cursor);
    if (category.value) query.set("category", category.value);
    if (source.value) query.set("source_id", source.value);
    const chosen = targets.find(x => `${x.kind}:${x.target_id}` === target.value);
    if (chosen) query.set(`${chosen.kind}_id`, chosen.target_id);
    try {
      const response = await fetch(`/api/v1/me/news/stories?${query}`, { signal: request.signal, cache: "no-store" });
      if (response.status === 401 && section.isConnected) {
        feed.replaceChildren(empty("Войдите в аккаунт, чтобы читать свои новости."));
        const login = el("button", "Войти", "news-more"); login.type = "button";
        login.addEventListener("click", () => document.querySelector("#open-account").click());
        feed.append(login); return;
      }
      if (!response.ok) {
        const messages = { 401: "Войдите в аккаунт, чтобы читать свои новости.", 409: "Сюжеты изменились. Нажмите «Обновить новости».", 422: "Проверьте фильтры: начало периода должно предшествовать окончанию." };
        throw new Error(messages[response.status] ?? "Не удалось загрузить новости. Нажмите «Обновить новости».");
      }
      const data = await response.json();
      if (request.signal.aborted || !section.isConnected) return;
      const chosenSource = source.value;
      if (!cursor && !chosenSource) {
        source.replaceChildren(el("option", "Все источники")); source.options[0].value = "";
        for (const item of data.sources) { const option = el("option", item.name); option.value = item.id; source.append(option); }
      }
      if (!cursor) feed.replaceChildren();
      for (const item of data.items) feed.append(showCard(item));
      if (!cursor && !data.items.length) feed.append(empty("Публикаций по выбранным фильтрам пока нет."));
      next = data.next_cursor; more.hidden = next === null;
    } catch (error) { if (error.name !== "AbortError" && section.isConnected) feed.replaceChildren(empty(error.message)); }
  };
  filters.addEventListener("submit", event => { event.preventDefault(); load(); });
  for (const input of [target, category]) input.addEventListener("change", () => { source.value = ""; load(); });
  source.addEventListener("change", () => load());
  more.addEventListener("click", () => { if (next) load(next); });
  reload.addEventListener("click", () => load());
  try {
    // The subscription API remains offset-based; retrieve every option, not only the first 100.
    for (let offset = 0; ; offset += 100) {
      const response = await fetch(`/api/v1/me/subscriptions?limit=100&offset=${offset}`, { cache: "no-store" });
      if (!response.ok) break;
      const data = await response.json(); targets.push(...data.items);
      if (data.items.length < 100 || !section.isConnected) break;
    }
    if (!section.isConnected) return;
    for (const item of targets) { const option = el("option", item.name); option.value = `${item.kind}:${item.target_id}`; target.append(option); }
  } catch { /* The feed itself still reports authentication or service errors. */ }
  await load();
}

async function start() {
  dashboardRequest?.abort();
  const request = new AbortController();
  dashboardRequest = request;
  try {
    const response = await fetch("/dashboard/data", { cache: "no-store", signal: request.signal });
    if (!response.ok) throw new Error("Dashboard data unavailable");
    const view = await response.json();
    if (request.signal.aborted) return;
    const show = () => {
      const hash = location.hash.slice(1);
      const route = /^(team|league|source|person)\/([a-z0-9][a-z0-9-]{0,99})$/.exec(hash);
      const pages = ["news", "my-news", "favorites", "subscriptions", "preferences"];
      const page = pages.includes(hash) ? hash : route?.[1] === "league" ? "news" : "catalog";
      for (const item of nav.querySelectorAll("a")) {
        if (item.hash === `#${page}`) item.setAttribute("aria-current", "page");
        else item.removeAttribute("aria-current");
      }
      if (route?.[1] === "person" || route?.[1] === "source") renderProfile(route[1], route[2]);
      else if (page === "news") renderNews(view);
      else if (page === "my-news") renderNews(view, true);
      else if (page === "favorites") renderFavorites();
      else if (page === "subscriptions") renderSubscriptions();
      else if (page === "preferences") renderPreferences();
      else renderCatalog(view, route?.[1] === "team" ? route[2] : undefined);
    };
    show();
    showDashboard = show;
  } catch (error) {
    if (error.name === "AbortError") return;
    main.replaceChildren(heading("SportsPulse", "Хоккейный каталог"), empty("Не удалось загрузить каталог. Обновите страницу или попробуйте позже."));
  }
}

async function renderProfile(kind, key) {
  const isPerson = kind === "person";
  const page = el("section", undefined, "news-page");
  const status = el("p", "Загружаю профиль…", "meta");
  status.setAttribute("role", "status");
  const header = el("div", undefined, "panel profile-header");
  const feed = el("div", undefined, "event-list news-feed");
  const more = el("button", "Показать ещё", "news-more");
  more.type = "button";
  more.hidden = true;
  page.append(header, status, feed, more);
  main.replaceChildren(page);
  let next = 0;
  const load = async () => {
    const offset = next;
    more.disabled = true;
    try {
      const response = await fetch(`/dashboard/profiles/${kind}/${key}?offset=${offset}`, { cache: "no-store" });
      if (!response.ok) {
        if (response.status === 404 && isPerson) throw new Error("Профиль недоступен. Войдите, чтобы открыть игрока из каталога составов.");
        throw new Error("Не удалось открыть профиль.");
      }
      const data = await response.json();
      if (!page.isConnected) return;
      if (offset === 0) {
        const { profile } = data;
        const avatar = el("div", profile.name.trim().slice(0, 2).toLocaleUpperCase("ru"), "profile-avatar");
        avatar.setAttribute("aria-hidden", "true");
        if (profile.avatar) {
          const image = el("img");
          image.alt = "";
          image.referrerPolicy = "no-referrer";
          image.addEventListener("error", () => image.remove());
          image.src = profile.avatar;
          avatar.append(image);
        }
        const details = el("div");
        details.append(el("h1", profile.name));
        if (profile.handle) details.append(el("p", `@${profile.handle}`, "meta"));
        if (profile.description) details.append(el("p", profile.description, "profile-description"));
        const links = el("div", undefined, "inline-links");
        if (profile.team) links.append(link(profile.team.name, `#team/${profile.team.slug}`));
        if (profile.url) links.append(link(isPerson ? "Профиль на КХЛ ↗" : "Канал в Telegram ↗", profile.url));
        details.append(links);
        if (profile.observed_on) details.append(el("p", `Состав от ${displayDate(profile.observed_on)}`, "meta"));
        if (isPerson) details.append(window.SportsPulseSubscriptions.button("person", profile.id, profile.name, status));
        header.append(avatar, details);
        if (data.items.length) feed.before(el("h2", "Новости", "profile-news-title"));
      }
      for (const item of data.items) {
        feed.append(telegramCard(item));
      }
      status.textContent = offset === 0 && !data.items.length ? "Публикаций пока нет." : "";
      next = data.next_offset;
      more.hidden = next === null;
    } catch (error) {
      status.textContent = error.message;
      more.hidden = false;
      more.textContent = "Повторить";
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

start();
window.addEventListener("hashchange", () => showDashboard?.());
window.addEventListener("sportspulse:account-changed", () => {
  if (document.body.dataset.publicSite === "true") {
    showDashboard = null;
    main.replaceChildren(empty("Обновляю данные…"));
    start();
  }
});

"use strict";

async function renderPreferences() {
  const endpoint = "/api/v1/me/notification-preferences";
  const section = el("section", undefined, "subscription-panel");
  const status = el("p", "Загружаю настройки…"); status.setAttribute("role", "status");
  const loadError = el("div");
  const login = el("button", "Войти", "news-more"); login.type = "button"; login.hidden = true;
  login.addEventListener("click", () => document.querySelector("#open-account").click());
  const form = el("form", undefined, "subscription-form preference-form"); form.hidden = true;
  const field = (id, label, type) => {
    const wrap = el("div", undefined, "subscription-field");
    const caption = el("label", label); caption.htmlFor = id;
    const input = el(type === "select" ? "select" : "input"); input.id = id;
    if (type !== "select") input.type = type;
    wrap.append(caption, input); form.append(wrap); return input;
  };
  const email = field("pref-email", "Email-сводка", "checkbox");
  const telegram = field("pref-telegram", "Telegram-сводка", "checkbox"); telegram.disabled = true;
  const localTime = field("pref-time", "Местное время ежедневной сводки", "time"); localTime.required = true; localTime.step = 60;
  const timezone = field("pref-timezone", "Часовой пояс IANA", "text"); timezone.required = true; timezone.maxLength = 100; timezone.placeholder = "Europe/Moscow";
  const period = field("pref-period", "Период новостей (часы, 1–168)", "number"); period.required = true; period.min = 1; period.max = 168; period.step = 1;
  const deliveryNote = el("p", "Сводка планируется ежедневно. Период определяет глубину подборки новостей. Автоматическая отправка пока недоступна.", "meta"); form.append(deliveryNote);
  const mode = field("pref-preview-mode", "Режим предпросмотра", "select");
  const save = el("button", "Сохранить настройки", "news-more preference-save"); save.type = "submit";
  const preview = el("button", "Предпросмотр", "news-more"); preview.type = "button";
  const actions = el("div", undefined, "subscription-actions"); actions.append(save, preview); form.append(actions);
  const result = el("div", undefined, "event-list"); result.setAttribute("aria-live", "polite");
  section.append(status, login, loadError, form, result);
  const botPanel = el("section", undefined, "telegram-panel"); botPanel.hidden = true;
  const botStatus = el("p", ""); botStatus.setAttribute("role", "status");
  const botLink = el("button", "Привязать Telegram", "news-more"); botLink.type = "button";
  const botRefresh = el("button", "Проверить привязку", "news-more"); botRefresh.type = "button";
  const botConfirm = el("button", "Подтвердить чат", "news-more"); botConfirm.type = "button"; botConfirm.hidden = true;
  const botUnlink = el("button", "Отвязать Telegram", "news-more"); botUnlink.type = "button";
  const botStart = el("div");
  botPanel.append(el("h2", "Telegram"), botStatus, botStart, botLink, botRefresh, botConfirm, botUnlink);
  section.append(botPanel);
  let botBusy = false; let botState = { available: false };
  botLink.disabled = true;
  const loadBot = async () => {
    const response = await fetch("/api/v1/me/telegram", { cache: "no-store" });
    if (!response.ok) throw new Error("Не удалось проверить Telegram. Повторите запрос.");
    const data = await response.json(); if (!section.isConnected) return;
    botState = data;
    if (!data.pending) botStart.replaceChildren();
    botPanel.hidden = false; botLink.disabled = !data.available;
    botUnlink.disabled = !data.linked && !data.pending && !data.blocked;
    botConfirm.hidden = !data.candidate_hint;
    telegram.disabled = !data.linked;
    if (!data.linked) telegram.checked = false;
    botStatus.textContent = !data.available ? "Бот пока не настроен." : data.candidate_hint ? `Получен запрос от чата ${data.candidate_hint}. Подтвердите его в этой сессии.` : data.blocked ? "Бот заблокирован. Разблокируйте его в Telegram и выполните привязку заново." : data.linked ? `Привязан чат ${data.chat_hint}. Включите Telegram-сводку и сохраните настройки.` : data.pending ? "Откройте ссылку в боте, нажмите Start и проверьте привязку здесь. Ссылка действует 10 минут." : "Telegram пока не привязан.";
  };
  const botAction = async action => {
    if (botBusy) return;
    botBusy = true; botLink.disabled = botRefresh.disabled = botConfirm.disabled = botUnlink.disabled = true;
    try {
      if (action !== "refresh") {
        const response = await fetch("/api/v1/me/telegram" + (action === "unlink" ? "" : "/"+action), {
          method: action === "unlink" ? "DELETE" : "POST", cache: "no-store",
          headers: { "Content-Type": "application/json", "X-SportsPulse-CSRF": "1" }, ...(action === "unlink" ? {} : { body: "{}" })
        });
        if (!response.ok) throw new Error(response.status === 429 ? "Слишком много запросов. Повторите позже." : "Привязка недоступна или истекла. Создайте новую ссылку.");
        if (!section.isConnected) return;
        if (action === "link") {
          const data = await response.json();
          botStart.replaceChildren(link("Открыть бота в Telegram ↗", data.start_url));
        } else {
          botStart.replaceChildren(); telegram.checked = false;
        }
      }
      await loadBot();
    } catch (error) { if (section.isConnected) botStatus.textContent = error.message; }
    finally { botBusy = false; if (section.isConnected) { botRefresh.disabled = false; botConfirm.disabled = false; botLink.disabled = !botState.available; botUnlink.disabled = !botState.linked && !botState.pending && !botState.blocked; } }
  };
  botLink.addEventListener("click", () => botAction("link"));
  botRefresh.addEventListener("click", () => botAction("refresh"));
  botConfirm.addEventListener("click", () => botAction("confirm"));
  botUnlink.addEventListener("click", () => botAction("unlink"));
  const journal = el("section", undefined, "delivery-journal"); journal.hidden = true;
  const journalStatus = el("p", ""); journalStatus.setAttribute("role", "status");
  const journalRefresh = el("button", "Обновить журнал", "news-more"); journalRefresh.type = "button";
  const journalRows = el("div", undefined, "event-list");
  journal.append(el("h2", "Журнал доставки"), el("p", "Последние 20 запусков", "meta"), journalRefresh, journalStatus, journalRows); section.append(journal);
  const states = { pending: "Ожидает", leased: "Обрабатывается", retry: "Ожидает повтора", sent: "Отправлено", empty: "Нет подходящих новостей", cancelled: "Отменено", expired: "Срок истёк", review: "Требует разбора", failed: "Ошибка", prepared: "Подготовлено", sending: "Отправляется", unknown: "Результат неизвестен" };
  const reasons = { lease_expired: "Истёк срок обработки", temporary_failure: "Временный отказ", attempt_limit: "Лимит повторов", permanent_failure: "Отправка отклонена", unknown_outcome: "Нет подтверждения результата", content_withdrawn: "Новости или подписки недоступны", channel_unavailable: "Канал отключён или не подтверждён", preferences_changed: "Настройки изменены", expired: "Срок отправки истёк" };
  const journalDate = (value, zone) => {
    try { return new Intl.DateTimeFormat("ru-RU", { dateStyle: "medium", timeStyle: "short", timeZone: zone }).format(new Date(value)); }
    catch { return new Date(value).toISOString() + " UTC"; }
  };
  let journalVersion = 0;
  const loadJournal = async () => {
    const current = ++journalVersion; journalRefresh.disabled = true; journalRows.replaceChildren(); journalStatus.textContent = "Загружаю журнал…";
    try {
      const response = await fetch("/api/v1/me/digest-runs?limit=20", { cache: "no-store" });
      if (!response.ok) throw new Error();
      const data = await response.json(); if (!section.isConnected || current !== journalVersion) return;
      journalStatus.textContent = data.items.length ? "" : "Запусков доставки пока нет.";
      for (const run of data.items) {
        const card = el("article", undefined, "event");
        card.append(el("h3", `${run.channel === "email" ? "Email" : "Telegram"} · ${run.local_date}`), el("p", states[run.status] ?? run.status), el("p", `Попыток: ${run.attempt_count}`, "meta"));
        if (run.format === "link") card.append(el("p", "Ссылка на закрытую подборку", "meta"));
        card.append(el("p", `Время: ${journalDate(run.scheduled_at, run.timezone)} (${run.timezone})`, "meta"), el("p", `Окно новостей: ${journalDate(run.window_start, run.timezone)} — ${journalDate(run.window_end, run.timezone)}`, "meta"));
        const details = el("button", "Попытки", "news-more"); details.type = "button";
        const attempts = el("div"); attempts.setAttribute("aria-live", "polite");
        details.addEventListener("click", async () => {
          details.disabled = true;
          try {
            const response = await fetch(`/api/v1/me/digest-runs/${run.id}`, { cache: "no-store" });
            if (!response.ok) throw new Error();
            const data = await response.json(); if (!card.isConnected) return;
            attempts.replaceChildren();
            if (!data.attempts.length) attempts.append(el("p", "Попыток отправки не было."));
            for (const attempt of data.attempts) attempts.append(el("p", `${attempt.number}: ${states[attempt.status] ?? attempt.status}${attempt.error_code ? " · " + (reasons[attempt.error_code] ?? "Ошибка обработки") : ""}`));
          } catch { if (card.isConnected) attempts.textContent = "Не удалось загрузить попытки. Повторите запрос."; }
          finally { details.disabled = false; }
        });
        card.append(details, attempts); journalRows.append(card);
      }
    } catch { if (section.isConnected && current === journalVersion) journalStatus.textContent = "Не удалось загрузить журнал. Повторите запрос."; }
    finally { if (section.isConnected && current === journalVersion) journalRefresh.disabled = false; }
  };
  journalRefresh.addEventListener("click", loadJournal);
  main.replaceChildren(heading("Уведомления", "Настройки ежедневной сводки и пробный просмотр по подпискам"), section);
  let busy = false; let version = 0; let deliveryAvailable = false;
  let savedValues = null;
  const connected = () => section.isConnected;
  const values = () => ({ email_enabled: email.checked, telegram_enabled: telegram.checked, local_time: localTime.value, timezone: timezone.value, period_hours: Number(period.value) });
  const dirty = () => savedValues !== JSON.stringify(values());
  const syncSave = () => { save.disabled = busy || !dirty(); };
  for (const input of [email, telegram, localTime, timezone, period]) input.addEventListener("input", () => {
    syncSave();
    status.textContent = dirty() ? "Есть несохранённые изменения. Нажмите «Сохранить настройки»." : "Изменений нет.";
  });
  const message = code => code === 401 ? "Войдите в аккаунт, чтобы настроить уведомления." : code === 409 ? "Канал не подтверждён. Проверьте подключение." : code === 422 ? "Проверьте время, часовой пояс IANA и период от 1 до 168 часов." : "Сервис настроек временно недоступен. Повторите попытку.";
  const load = async () => {
    const current = ++version;
    loadError.replaceChildren(); form.hidden = true; login.hidden = true; journal.hidden = true; botPanel.hidden = true; botStart.replaceChildren(); result.replaceChildren();
    status.textContent = "Загружаю настройки…";
    try {
      const response = await fetch(endpoint, { cache: "no-store" });
      if (!connected() || current !== version) return;
      if (!response.ok) { login.hidden = response.status !== 401; const error = new Error(message(response.status)); error.status = response.status; throw error; }
      const data = await response.json();
      if (!connected() || current !== version) return;
      email.checked = data.email_enabled; email.disabled = !data.email_confirmed;
      deliveryAvailable = data.delivery_available;
      deliveryNote.textContent = "Сводка планируется ежедневно. Период определяет глубину подборки новостей. " + (deliveryAvailable ? "Отправка Telegram разрешена настройками сервиса. Email-отправка пока недоступна." : "Автоматическая отправка пока недоступна.");
      if (deliveryAvailable && data.telegram_delivery_mode === "link") deliveryNote.textContent = "Ежедневно в указанное время бот пришлёт ссылку на «Мои новости» за выбранный период. Подборка открывается после входа на сайт; тексты новостей в Telegram не пересылаются. Подборка может оказаться пустой. Email-отправка пока недоступна.";
      telegram.checked = data.telegram_enabled;
      telegram.disabled = !data.telegram_confirmed;
      localTime.value = data.local_time; timezone.value = data.timezone; period.value = data.period_hours;
      savedValues = data.configured ? JSON.stringify(values()) : null;
      syncSave();
      mode.replaceChildren();
      for (const value of data.preview_modes) {
        const option = el("option", value === "member" ? "Просмотр подборки" : "Проверка допуска к доставке"); option.value = value; mode.append(option);
      }
      status.textContent = data.configured ? "Сохранённые настройки загружены." : "Настройки ещё не сохранены. Выберите параметры сводки.";
      form.hidden = false;
      journal.hidden = false; loadJournal();
      loadBot().catch(error => { if (connected()) { botPanel.hidden = false; botStatus.textContent = error.message; } });
    } catch (error) {
      if (connected() && current === version) {
        status.textContent = error.message;
        if (error.status !== 401) {
          const again = el("button", "Повторить загрузку", "news-more"); again.type = "button";
          again.addEventListener("click", load); loadError.append(again);
        }
      }
    }
  };
  const submit = async isPreview => {
    if (busy || !form.reportValidity()) return;
    const submitted = JSON.stringify(values());
    busy = true; save.disabled = true; preview.disabled = true;
    if (!isPreview) save.textContent = "Сохраняю…";
    result.replaceChildren(); status.textContent = isPreview ? "Формирую предпросмотр…" : "Сохраняю…";
    try {
      const response = await fetch(endpoint + (isPreview ? "/preview" : ""), {
        method: isPreview ? "POST" : "PUT", cache: "no-store",
        headers: { "Content-Type": "application/json", "X-SportsPulse-CSRF": "1" },
        body: JSON.stringify({ ...JSON.parse(submitted), ...(isPreview ? { mode: mode.value } : {}) })
      });
      if (!connected()) return;
      if (!response.ok) {
        if (response.status === 401) { form.hidden = true; login.hidden = false; }
        throw new Error(message(response.status));
      }
      const data = await response.json(); if (!connected()) return;
      if (!isPreview) {
        savedValues = submitted;
        status.textContent = dirty() ? "Настройки сохранены. Есть новые несохранённые изменения." : "✓ Настройки сохранены.";
        loadJournal(); return;
      }
      status.textContent = "Предпросмотр готов. Сообщения не отправлялись, настройки не изменены.";
      const format = value => new Intl.DateTimeFormat("ru-RU", { dateStyle: "medium", timeStyle: "short", timeZone: data.schedule.timezone }).format(new Date(value));
      result.append(el("p", `${format(data.window.since)} — ${format(data.window.until)} (${data.schedule.timezone})`, "meta"));
      if (!data.items.length) result.append(empty("За выбранный период доступных новостей по подпискам нет."));
      for (const item of data.items) {
        const card = el("article", undefined, "event news-card"); card.append(el("h2", item.publications[0].headline), el("time", format(item.published_at)));
        const links = el("div", undefined, "inline-links");
        for (const post of item.publications) links.append(link(post.source.name + " ↗", post.url));
        card.append(links); result.append(card);
      }
      if (data.has_more) result.append(el("p", "Показаны первые 20 сюжетов. Остальные доступны в разделе «Мои новости».", "meta"));
    } catch (error) { if (connected()) status.textContent = error.message; }
    finally { busy = false; if (connected()) { save.textContent = "Сохранить настройки"; syncSave(); preview.disabled = false; } }
  };
  form.addEventListener("submit", event => { event.preventDefault(); submit(false); });
  preview.addEventListener("click", () => submit(true));
  await load();
}

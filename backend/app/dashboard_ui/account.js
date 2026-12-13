(() => {
  const api = "/api/v1";
  const dialog = document.querySelector("#account-dialog");
  const open = document.querySelector("#open-account");
  const status = document.querySelector("#account-status");
  const mode = document.querySelector("#account-mode");
  const form = document.querySelector("#credentials-form");
  const removeForm = document.querySelector("#delete-account");
  const profile = document.querySelector("#account-profile");

  const actions = {
    login: { email: true, password: true, success: "Вы вошли в аккаунт." },
    register: { email: true,
      success: "Если адрес можно зарегистрировать, на него придёт письмо со ссылкой подтверждения. Проверьте папку «Спам». Если письма нет, повторите запрос через несколько минут." },
    "verify-email": { token: true, password: true, next: "login",
      success: "Email подтверждён. Теперь можно войти." },
    "request-password-reset": { email: true,
      success: "Если для адреса доступен сброс, на него придёт письмо со ссылкой. Проверьте папку «Спам»." },
    "reset-password": { token: true, password: true, next: "login",
      success: "Пароль обновлён. Войдите с новым паролем." },
  };

  function showMode() {
    const action = actions[mode.value];
    for (const field of ["email", "token", "password"]) {
      form.elements[field].disabled = !action[field];
      document.querySelector(`#account-${field}-label`).hidden = !action[field] || field === "token";
    }
    form.elements.password.minLength = action.token ? 15 : 1;
    form.elements.password.autocomplete = action.token ? "new-password" : "current-password";
    document.querySelector("#account-submit").textContent = mode.selectedOptions[0].textContent;
  }

  function showUser(user) {
    open.textContent = user ? "Аккаунт" : "Войти";
    profile.hidden = !user;
    form.hidden = Boolean(user);
    document.querySelector("#account-mode-label").hidden = Boolean(user);
    document.querySelector("#account-email").textContent = user?.email ?? "";
    window.dispatchEvent(new CustomEvent("sportspulse:account-changed"));
  }

  async function call(path, method = "GET", body) {
    const response = await fetch(api + path, {
      method,
      headers: method === "GET" ? {} : {
        "Content-Type": "application/json",
        "X-SportsPulse-CSRF": "1",
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store",
    });
    if (!response.ok) {
      const messages = {
        400: "Код недействителен или устарел.",
        401: "Проверьте email, подтверждение адреса и пароль. Если сессия истекла, войдите снова.",
        403: "Запрос отклонён. Перезагрузите страницу.",
        422: "Проверьте поля. Новый пароль должен содержать не менее 15 символов.",
        429: "Слишком много попыток. Повторите позже.",
        503: "Отправка писем временно недоступна. Повторите позже.",
      };
      const error = new Error(messages[response.status] ?? "Сервис аккаунтов временно недоступен.");
      error.status = response.status;
      throw error;
    }
    return response.status === 200 ? response.json() : null;
  }

  async function loadProfile() {
    try {
      showUser(await call("/me"));
    } catch (error) {
      if (error.status === 401) showUser(null);
      else status.textContent = "Не удалось проверить сессию.";
    }
  }

  async function submit(button, operation) {
    button.disabled = true;
    status.textContent = "";
    try {
      await operation();
    } catch (error) {
      status.textContent = error.status ? error.message : "Проверьте подключение и повторите запрос.";
    } finally {
      button.disabled = false;
    }
  }

  open.addEventListener("click", () => {
    status.textContent = "";
    dialog.showModal();
    if (!profile.hidden) loadProfile();
  });
  document.querySelector("#close-account").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    form.reset();
    removeForm.reset();
    mode.value = "login";
    showMode();
  });
  mode.addEventListener("change", () => {
    form.elements.password.value = "";
    form.elements.token.value = "";
    status.textContent = "";
    showMode();
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const actionName = mode.value;
    const action = actions[actionName];
    const payload = Object.fromEntries(new FormData(form));
    form.elements.password.value = "";
    submit(event.submitter, async () => {
      const user = await call(`/auth/${actionName}`, "POST", payload);
      form.elements.token.value = "";
      if (user) showUser(user);
      if (action.next) {
        mode.value = action.next;
        showMode();
      }
      status.textContent = action.success;
    });
  });
  for (const button of profile.querySelectorAll("[data-session-action]")) {
    button.addEventListener("click", () => submit(button, async () => {
      try {
        await call(`/auth/${button.dataset.sessionAction}`, "POST");
      } catch (error) {
        if (error.status !== 401) throw error;
      }
      showUser(null);
      status.textContent = "Вы вышли из аккаунта.";
    }));
  }
  removeForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const payload = Object.fromEntries(new FormData(removeForm));
    removeForm.reset();
    submit(event.submitter, async () => {
      await call("/me", "DELETE", payload);
      showUser(null);
      status.textContent = "Аккаунт удалён.";
    });
  });

  // A fragment never reaches the HTTP request or access logs. Remove it before
  // any account request, and require an explicit password submission to consume it.
  const confirmation = location.hash.match(/^#(verify-email|reset-password)=([A-Za-z0-9_-]{43})$/);
  if (confirmation) {
    history.replaceState(null, "", location.pathname + location.search + "#catalog");
    showUser(null);
    mode.value = confirmation[1];
    showMode();
    form.elements.token.value = confirmation[2];
    status.textContent = confirmation[1] === "verify-email"
      ? "Задайте пароль, чтобы подтвердить почту и завершить регистрацию."
      : "Задайте новый пароль для аккаунта.";
    dialog.showModal();
  } else {
    loadProfile();
  }
})();

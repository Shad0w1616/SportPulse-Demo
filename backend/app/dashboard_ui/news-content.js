"use strict";

// Photos are served by the authenticated API; third-party embeds are not used.
(() => {
  let sequence = 0;
  window.SportsPulseNewsContent = post => {
    const section = document.createElement("div");
    section.className = "news-content";
    const content = post.content;
    if (!content?.available || typeof content.preview !== "string") return section;
    const displayText = value => {
      const lines = value.split("\n");
      return lines[0]?.trim() === post.headline?.trim() ? lines.slice(1).join("\n").trimStart() : value;
    };
    const photos = (content.attachments ?? []).filter(item => item.kind === "photo" && /^\/api\/v1\/me\/news\/publications\/[1-9][0-9]*\/photos\/[0-9]{1,2}$/.test(item.url));
    if (photos.length) {
      const gallery = document.createElement("div");
      gallery.className = "news-photos";
      const slide = document.createElement("div");
      gallery.append(slide);
      let index = 0;
      const showPhoto = () => {
        const photo = photos[index];
        const figure = document.createElement("figure");
        const link = document.createElement("a");
        link.href = photo.url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        const image = document.createElement("img");
        image.alt = `Фото ${index + 1} к новости: ${post.headline ?? "публикация"}`;
        image.loading = "lazy";
        image.decoding = "async";
        image.referrerPolicy = "no-referrer";
        const message = document.createElement("span");
        message.className = "meta";
        message.setAttribute("role", "status");
        const retry = document.createElement("button");
        retry.type = "button";
        retry.className = "news-more";
        retry.textContent = "Повторить загрузку фото";
        retry.hidden = true;
        image.addEventListener("error", () => {
          image.hidden = true;
          message.textContent = "Фото временно недоступно. Его можно посмотреть в источнике.";
          retry.hidden = false;
        });
        image.addEventListener("load", () => {
          image.hidden = false;
          message.textContent = "";
          retry.hidden = true;
        });
        retry.addEventListener("click", () => {
          retry.hidden = true;
          message.textContent = "Загружаю фото…";
          image.hidden = false;
          image.removeAttribute("src");
          image.src = photo.url;
        });
        image.src = photo.url;
        link.append(image);
        figure.append(link, message, retry);
        slide.replaceChildren(figure);
      };
      showPhoto();
      if (photos.length > 1) {
        gallery.setAttribute("role", "group");
        gallery.setAttribute("aria-label", "Фото к новости");
        const navigation = document.createElement("div");
        navigation.className = "news-photo-navigation";
        const position = document.createElement("span");
        position.setAttribute("role", "status");
        const updatePosition = () => {
          position.textContent = `${index + 1} из ${photos.length}`;
        };
        const arrow = (symbol, label, step) => {
          const button = document.createElement("button");
          button.type = "button";
          button.className = "news-more";
          button.textContent = symbol;
          button.setAttribute("aria-label", label);
          button.addEventListener("click", () => {
            index = (index + step + photos.length) % photos.length;
            showPhoto();
            updatePosition();
          });
          return button;
        };
        updatePosition();
        navigation.append(
          arrow("←", "Предыдущее фото", -1),
          position,
          arrow("→", "Следующее фото", 1),
        );
        gallery.append(navigation);
      }
      section.append(gallery);
    }
    const text = document.createElement("div");
    text.className = "news-text";
    text.id = `news-text-${++sequence}`;
    text.textContent = displayText(content.preview);
    section.append(text);
    if (!content.has_more) return section;

    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "news-more news-expand";
    toggle.textContent = "Ещё";
    toggle.setAttribute("aria-expanded", "false");
    toggle.setAttribute("aria-controls", text.id);
    const status = document.createElement("span");
    status.className = "meta news-content-status";
    status.setAttribute("role", "status");
    let fullText;
    let expanded = false;
    toggle.addEventListener("click", async () => {
      if (toggle.disabled) return;
      toggle.disabled = true;
      status.textContent = "";
      try {
        if (!expanded && fullText === undefined) {
          status.textContent = "Загружаю…";
          const response = await fetch(`/api/v1/me/news/publications/${post.id}/content`, { cache: "no-store" });
          if (!response.ok) throw new Error();
          const body = await response.json();
          if (body.format !== "plain" || typeof body.text !== "string") throw new Error();
          fullText = body.text;
        }
        expanded = !expanded;
        text.textContent = displayText(expanded ? fullText : content.preview);
        toggle.textContent = expanded ? "Свернуть" : "Ещё";
        toggle.setAttribute("aria-expanded", String(expanded));
        status.textContent = "";
      } catch {
        status.textContent = "Не удалось загрузить текст. Повторите попытку или откройте источник.";
      } finally {
        toggle.disabled = false;
      }
    });
    section.append(toggle, status);
    return section;
  };
})();

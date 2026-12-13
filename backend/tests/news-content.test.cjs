const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

function setup(fetch) {
  const document = { createElement(tag) {
    return { tag, children: [], attributes: {}, textContent: "",
      append(...nodes) { this.children.push(...nodes); },
      replaceChildren(...nodes) { this.children = nodes; },
      setAttribute(key, value) { this.attributes[key] = value; },
      removeAttribute(key) { delete this.attributes[key]; },
      addEventListener(name, callback) { this[name] = callback; }
    };
  } };
  const window = {};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../app/dashboard_ui/news-content.js"), "utf8"), { document, window, fetch });
  return window.SportsPulseNewsContent;
}

test("long text loads once, expands and collapses as plain text", async () => {
  let requests = 0;
  const render = setup(async (url, options) => {
    requests++;
    assert.equal(url, "/api/v1/me/news/publications/42/content");
    assert.equal(options.cache, "no-store");
    return { ok: true, json: async () => ({ text: "<script>example</script>\nFull story", format: "plain" }) };
  });
  const section = render({ id: 42, content: { available: true, preview: "Preview", has_more: true } });
  const [text, button, status] = section.children;
  assert.equal(text.textContent, "Preview");
  assert.equal(button.attributes["aria-controls"], text.id);
  await button.click();
  assert.equal(text.textContent, "<script>example</script>\nFull story");
  assert.equal(text.children.length, 0);
  assert.equal(button.attributes["aria-expanded"], "true");
  await button.click();
  assert.equal(text.textContent, "Preview");
  assert.equal(button.attributes["aria-expanded"], "false");
  await button.click();
  assert.equal(requests, 1);
  assert.equal(status.textContent, "");
});

test("failed request retains preview and permits retry", async () => {
  let requests = 0;
  const render = setup(async () => ({ ok: ++requests > 1, json: async () => ({ text: "Full", format: "plain" }) }));
  const [text, button, status] = render({ id: 1, content: { available: true, preview: "Preview", has_more: true } }).children;
  await button.click();
  assert.equal(text.textContent, "Preview");
  assert.match(status.textContent, /Повторите/);
  assert.equal(button.disabled, false);
  await button.click();
  assert.equal(text.textContent, "Full");
});

test("short and unavailable texts do not fetch", () => {
  const render = setup(() => assert.fail("Unexpected fetch"));
  assert.equal(render({}).children.length, 0);
  const [text, button] = render({ content: { available: true, preview: "Full short news", has_more: false } }).children;
  assert.equal(text.textContent, "Full short news");
  assert.equal(button, undefined);
});

test("caption does not repeat the card heading", () => {
  const render=setup(() => assert.fail("Unexpected fetch"));
  const [text]=render({headline:"Заголовок",content:{available:true,preview:"Заголовок\n\nТекст поста",has_more:false}}).children;
  assert.equal(text.textContent,"Текст поста");
});

test("photos load lazily from the authenticated API and can retry", () => {
  const render = setup(() => assert.fail("Unexpected text fetch"));
  const url="/api/v1/me/news/publications/42/photos/0";
  const section=render({ headline:"Example", content:{available:true, preview:"Caption", has_more:false, attachments:[{kind:"photo",url},{kind:"video",url:"https://video.invalid/"},{kind:"photo",url:"https://cdn4.telesco.pe/x"}]}});
  const gallery=section.children[0];
  assert.equal(gallery.children.length,1);
  const [link,message,retry]=gallery.children[0].children[0].children;
  const image=link.children[0];
  assert.equal(image.src,url);
  assert.equal(image.loading,"lazy");
  assert.equal(link.rel,"noopener noreferrer");
  image.error();
  assert.equal(image.hidden,true);
  assert.equal(retry.hidden,false);
  retry.click();
  assert.equal(image.hidden,false);
  image.load();
  assert.equal(image.hidden,false);
  assert.equal(retry.hidden,true);
  assert.equal(message.textContent,"");
});

test("an album displays and loads one photo at a time", () => {
  const render = setup(() => assert.fail("Unexpected text fetch"));
  const urls = [0, 1, 2].map(index => `/api/v1/me/news/publications/42/photos/${index}`);
  const [gallery] = render({
    content: {
      available: true,
      preview: "Альбом",
      attachments: urls.map(url => ({ kind: "photo", url })),
    },
  }).children;
  const [slide, navigation] = gallery.children;
  const [previous, position, next] = navigation.children;
  const currentLink = () => {
    assert.equal(slide.children.length, 1);
    return slide.children[0].children[0];
  };
  assert.equal(currentLink().children[0].src, urls[0]);
  assert.equal(position.textContent, "1 из 3");
  next.click();
  assert.equal(currentLink().href, urls[1]);
  currentLink().children[0].error();
  next.click();
  assert.equal(currentLink().children[0].src, urls[2]);
  assert.equal(slide.children[0].children[2].hidden, true);
  next.click();
  assert.equal(currentLink().href, urls[0]);
  previous.click();
  assert.equal(currentLink().href, urls[2]);
  assert.equal(position.textContent, "3 из 3");
});

const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const token = "f".repeat(43);
const tick = () => new Promise(setImmediate);

function setup(hash, responses = []) {
  const nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {
      value: "", hidden: false, disabled: false, textContent: "", handlers: {},
      addEventListener(event, callback) { this.handlers[event] = callback; },
      querySelectorAll() { return []; },
      showModal() { this.open = true; },
      reset() { for (const field of Object.values(this.elements ?? {})) field.value = ""; },
      selectedOptions: [{ textContent: "Действие" }]
    });
    return nodes.get(id);
  };
  const form = node("#credentials-form");
  form.elements = Object.fromEntries(["email", "token", "password"].map(key => [key, node(key)]));
  node("#account-mode").value = "login";
  const requests = [];
  const history = { urls: [], replaceState(state, title, url) { this.urls.push(url); } };
  const window = { dispatchEvent() {} };
  const document = { querySelector: node, body: { dataset: { publicSite: "true" } } };
  const location = { hash, pathname: "/", search: "" };
  class FormData {
    constructor(form) { return new Map(Object.entries(form.elements).filter(([, field]) => !field.disabled).map(([key, field]) => [key, field.value])); }
  }
  const fetch = async (url, options) => {
    requests.push({ url, options });
    const status = responses.shift() ?? 401;
    return { ok: status < 400, status, json: async () => ({}) };
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../app/dashboard_ui/account.js"), "utf8"), {
    document, window, location, history, fetch, FormData, CustomEvent: class {}
  });
  return { node, form, requests, history };
}

for (const action of ["verify-email", "reset-password"]) {
  test(`${action}: link opens password form without consuming token`, () => {
    const state = setup(`#${action}=${token}`);
    assert.equal(state.node("#account-dialog").open, true);
    assert.equal(state.node("#account-mode").value, action);
    assert.equal(state.form.elements.token.value, token);
    assert.equal(state.node("#account-token-label").hidden, true);
    assert.equal(state.form.elements.password.minLength, 15);
    assert.equal(state.requests.length, 0);
    assert.deepEqual(state.history.urls, ["/#catalog"]);
  });
}

test("failed confirmation preserves token for retry; success clears it", async () => {
  const state = setup(`#verify-email=${token}`, [503, 204]);
  const send = () => state.form.handlers.submit({ preventDefault() {}, submitter: state.node("#account-submit") });
  state.form.elements.password.value = "A fictional long passphrase";
  send(); await tick();
  assert.equal(state.form.elements.token.value, token);
  assert.equal(state.node("#account-submit").disabled, false);
  state.form.elements.password.value = "A fictional long passphrase";
  send(); await tick();
  assert.equal(state.form.elements.token.value, "");
  assert.equal(state.node("#account-mode").value, "login");
  assert.equal(state.requests.length, 2);
  assert.equal(state.requests[0].url, "/api/v1/auth/verify-email");
  assert.equal(JSON.parse(state.requests[0].options.body).token, token);
});

test("closing confirmation clears the code and restores login", () => {
  const state = setup(`#verify-email=${token}`);
  state.node("#account-dialog").handlers.close();
  assert.equal(state.form.elements.token.value, "");
  assert.equal(state.node("#account-mode").value, "login");
});

test("malformed fragment does not open or submit confirmation", async () => {
  const state = setup("#verify-email=<script>bad</script>");
  await tick();
  assert.equal(state.node("#account-dialog").open, undefined);
  assert.equal(state.requests.length, 1);
  assert.equal(state.requests[0].url, "/api/v1/me");
  assert.equal(state.requests[0].options.method, "GET");
});

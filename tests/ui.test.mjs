// The conversation menu module against a small fake DOM: run with `node --test`.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

import ui from "../deerflow_extension_vicevox/ui.mjs";

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parent = null;
    this.listeners = {};
    this.attributes = {};
    this.textContent = "";
    this.className = "";
    this.value = "";
    this.disabled = false;
    this.open = false;
  }
  append(...nodes) {
    for (const node of nodes) {
      node.parent = this;
      this.children.push(node);
    }
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }
  addEventListener(type, listener) {
    (this.listeners[type] ||= []).push(listener);
  }
  dispatch(type) {
    return Promise.all((this.listeners[type] || []).map((listener) => listener({ type, target: this })));
  }
  attachShadow() {
    this.shadowRoot = new Element("#shadow-root");
    return this.shadowRoot;
  }
  remove() {
    if (!this.parent) return;
    this.parent.children = this.parent.children.filter((child) => child !== this);
    this.parent = null;
  }
  showModal() {
    this.open = true;
  }
  close() {
    if (!this.open) return;
    this.open = false;
    this.dispatch("close");
  }
  *walk() {
    yield this;
    if (this.shadowRoot) yield* this.shadowRoot.walk();
    for (const child of this.children) yield* child.walk();
  }
  find(test) {
    for (const element of this.walk()) if (test(element)) return element;
    return null;
  }
  get text() {
    return [...this.walk()].map((element) => (element.tagName === "STYLE" ? "" : element.textContent)).join("\n");
  }
}

function proposal(id, title, overrides = {}) {
  return {
    id,
    title,
    timezone: "UTC",
    scheduled_at: null,
    schedule_allowed: true,
    files: [],
    variants: [{ account_id: `acct-${id}`, platform: "x", handle: "brand", body: `Body of ${title}`, first_comment: null }],
    ...overrides,
  };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((ok, fail) => {
    resolve = ok;
    reject = fail;
  });
  return { promise, resolve, reject };
}

const ENTRY = ui.conversationActions(null, "en").actions[0];

let calls;
let messages;
let sendResult;

function services(proposals) {
  return {
    showMessage: (message) => messages.push(message),
    callBackend: (name, payload) => {
      calls.push([name, payload]);
      if (name === "proposals") return proposals instanceof Error ? Promise.reject(proposals) : Promise.resolve({ proposals });
      return sendResult();
    },
  };
}

async function open(proposals) {
  await ENTRY.execute({ thread: { thread_id: "thread-1" } }, services(proposals));
  const dialog = document.body.find((element) => element.tagName === "DIALOG");
  return {
    dialog,
    picker: dialog && dialog.find((element) => element.tagName === "SELECT"),
    sendButton: dialog && dialog.find((element) => element.tagName === "BUTTON" && element.className === "primary"),
    closeButton: dialog && dialog.find((element) => element.tagName === "BUTTON" && element.className !== "primary"),
    status: dialog && dialog.find((element) => element.attributes.role === "status"),
    error: dialog && dialog.find((element) => element.attributes.role === "alert"),
  };
}

beforeEach(() => {
  globalThis.document = { body: new Element("body"), createElement: (tag) => new Element(tag) };
  calls = [];
  messages = [];
  sendResult = () => Promise.resolve({ content_id: "c1", status: "draft", message: "Sent to ViceVox: a draft in the ViceVox calendar, for 1 account." });
});

test("the entry follows the plugin setting and the locale", () => {
  assert.equal(ENTRY.label, "Review ViceVox posts");
  assert.equal(ENTRY.available({ enabled: true }), true);
  assert.equal(ENTRY.available({ enabled: false }), false);
  assert.equal(ui.conversationActions(null, "zh-CN").actions[0].label, "查看 ViceVox 帖子");
});

test("no thread, no proposals or a failed read show a message and no dialog", async () => {
  await ENTRY.execute({ thread: null }, services([]));
  await ENTRY.execute({ thread: { thread_id: "thread-1" } }, services([]));
  await ENTRY.execute({ thread: { thread_id: "thread-1" } }, services(new Error("502")));
  assert.deepEqual(messages, ["No ViceVox post proposal in this conversation.", "No ViceVox post proposal in this conversation.", "Could not complete the action. Please retry."]);
  assert.equal(document.body.children.length, 0);
});

test("one proposal has no picker", async () => {
  const { dialog, picker } = await open([proposal("p1", "Only")]);
  assert.equal(dialog.open, true);
  assert.equal(picker, null);
  assert.match(dialog.text, /Body of Only/);
});

test("the picked option sends that proposal", async () => {
  const { dialog, picker, sendButton } = await open([proposal("p3", "Newest"), proposal("p2", "Middle"), proposal("p1", "Oldest")]);
  assert.deepEqual(
    picker.children.map((option) => [option.value, option.textContent]),
    [
      ["0", "Proposal 3: Newest"],
      ["1", "Proposal 2: Middle"],
      ["2", "Proposal 1: Oldest"],
    ],
  );
  assert.match(dialog.text, /Body of Newest/);
  picker.value = "2";
  await picker.dispatch("change");
  assert.match(dialog.text, /Body of Oldest/);
  assert.doesNotMatch(dialog.text, /Body of Newest/);
  await sendButton.dispatch("click");
  assert.deepEqual(calls.at(-1), ["send", { thread_id: "thread-1", proposal_id: "p1" }]);
});

test("the send button is off while sending and stays off after a draft is made", async () => {
  const pending = deferred();
  sendResult = () => pending.promise;
  const { picker, sendButton, status, error } = await open([proposal("p2", "Two"), proposal("p1", "One")]);
  assert.equal(sendButton.textContent, "Create draft");
  assert.equal(sendButton.disabled, false);
  const click = sendButton.dispatch("click");
  assert.equal(sendButton.disabled, true);
  assert.equal(picker.disabled, true);
  assert.equal(status.textContent, "Sending…");
  pending.resolve({ content_id: "c1", status: "draft", message: "Sent to ViceVox: a draft in the ViceVox calendar, for 1 account." });
  await click;
  assert.equal(status.textContent, "Sent to ViceVox: a draft in the ViceVox calendar, for 1 account.");
  assert.equal(error.textContent, "");
  assert.equal(sendButton.disabled, true);
  assert.equal(picker.disabled, false);
});

test("an error answer or a failed call turns the send button on again", async () => {
  const { sendButton, status, error } = await open([proposal("p1", "One")]);
  sendResult = () => Promise.resolve({ error: "ViceVox error: HTTP 402 (check the ViceVox plan of this workspace)" });
  await sendButton.dispatch("click");
  assert.equal(error.textContent, "ViceVox error: HTTP 402 (check the ViceVox plan of this workspace)");
  assert.equal(status.textContent, "");
  assert.equal(sendButton.disabled, false);
  sendResult = () => Promise.reject(new Error("502"));
  await sendButton.dispatch("click");
  assert.equal(error.textContent, "Could not complete the action. Please retry.");
  assert.equal(sendButton.disabled, false);
});

test("a schedule the deployment does not allow cannot be sent", async () => {
  const { dialog, sendButton } = await open([proposal("p1", "Later", { scheduled_at: "2099-01-05T09:00:00Z", schedule_allowed: false })]);
  assert.equal(sendButton.textContent, "Schedule");
  assert.equal(sendButton.disabled, true);
  assert.match(dialog.text, /Scheduled for 2099-01-05T09:00:00Z \(UTC\)/);
  assert.match(dialog.text, /This deployment does not allow scheduling/);
});

test("closing the dialog removes it from the page", async () => {
  const { dialog, closeButton } = await open([proposal("p1", "One")]);
  assert.equal(document.body.children.length, 1);
  await closeButton.dispatch("click");
  assert.equal(dialog.open, false);
  assert.equal(document.body.children.length, 0);
});

test("model text is set as text, never as markup", async () => {
  const { dialog } = await open([proposal("p1", "<img src=x onerror=alert(1)>")]);
  assert.match(dialog.text, /Body of <img src=x onerror=alert\(1\)>/);
  assert.equal(dialog.find((element) => element.tagName === "IMG"), null);
});

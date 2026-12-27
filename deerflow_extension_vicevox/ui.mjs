// Copyright (c) 2026 zhom
// SPDX-License-Identifier: MIT
//
// Conversation menu entry: review the ViceVox post proposals of this
// conversation and send one. Self-contained, no host imports. Model and user
// text is rendered with textContent only.

const WORDS = {
  en: {
    action: "Review ViceVox posts",
    none: "No ViceVox post proposal in this conversation.",
    failed: "Could not complete the action. Please retry.",
    heading: "Send to ViceVox",
    intro: "Nothing is posted yet. Sending creates a draft in your ViceVox calendar, where you can edit or schedule it.",
    scheduled: "Scheduled for",
    noSchedule: "This deployment does not allow scheduling. Ask the agent for a draft.",
    files: "Files",
    comment: "First comment",
    send: "Create draft",
    sendScheduled: "Schedule",
    sending: "Sending…",
    close: "Close",
    older: "Proposal",
  },
  zh: {
    action: "查看 ViceVox 帖子",
    none: "此会话中没有 ViceVox 帖子提案。",
    failed: "操作未完成，请重试。",
    heading: "发送到 ViceVox",
    intro: "尚未发布任何内容。发送后会在 ViceVox 日历中创建草稿，你可以在那里编辑或排期。",
    scheduled: "定时于",
    noSchedule: "此部署不允许定时发布。请让智能体改为草稿。",
    files: "文件",
    comment: "首条评论",
    send: "创建草稿",
    sendScheduled: "定时发布",
    sending: "发送中…",
    close: "关闭",
    older: "提案",
  },
};

const STYLE = `
dialog { max-width: min(640px, 92vw); width: 100%; border: 1px solid #8884; border-radius: 12px; padding: 20px; font: 14px/1.5 system-ui, sans-serif; color: CanvasText; background: Canvas; }
dialog::backdrop { background: #0006; }
h2 { margin: 0 0 4px; font-size: 18px; }
p { margin: 0 0 12px; }
select { margin-bottom: 12px; font: inherit; }
.variant { padding: 10px 0; border-top: 1px solid #8883; }
.account { font-weight: 600; margin-bottom: 4px; }
.body { white-space: pre-wrap; overflow-wrap: anywhere; }
.muted { opacity: 0.7; }
.row { display: flex; gap: 8px; justify-content: flex-end; margin-top: 16px; }
button { font: inherit; padding: 6px 14px; border-radius: 8px; border: 1px solid #8886; background: transparent; color: inherit; cursor: pointer; }
button.primary { background: CanvasText; color: Canvas; }
button:disabled { opacity: 0.5; cursor: default; }
[role="alert"] { color: #c0392b; }
`;

function make(tag, text, className) {
  const element = document.createElement(tag);
  if (text) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function review(words, proposals, send) {
  const host = document.createElement("div");
  const root = host.attachShadow({ mode: "open" });
  const dialog = make("dialog");
  root.append(make("style", STYLE), dialog);
  document.body.append(host);

  const picker = make("select");
  proposals.forEach((proposal, index) => {
    const option = make("option", `${words.older} ${proposals.length - index}: ${proposal.title}`);
    option.value = String(index);
    picker.append(option);
  });
  const details = make("div");
  const status = make("p", "", "");
  status.setAttribute("role", "status");
  const error = make("p");
  error.setAttribute("role", "alert");
  const sendButton = make("button", "", "primary");
  const closeButton = make("button", words.close);
  const row = make("div", "", "row");
  row.append(closeButton, sendButton);
  dialog.append(make("h2", words.heading), make("p", words.intro, "muted"));
  if (proposals.length > 1) dialog.append(picker);
  dialog.append(details, status, error, row);

  const selected = () => proposals[Number(picker.value) || 0];
  function render() {
    const proposal = selected();
    details.replaceChildren();
    error.textContent = "";
    status.textContent = "";
    if (proposal.scheduled_at) details.append(make("p", `${words.scheduled} ${proposal.scheduled_at} (${proposal.timezone})`));
    if (!proposal.schedule_allowed) details.append(make("p", words.noSchedule, "muted"));
    for (const variant of proposal.variants) {
      const block = make("div", "", "variant");
      block.append(make("div", [variant.platform, variant.handle && `@${variant.handle}`].filter(Boolean).join(" ") || variant.account_id, "account"));
      block.append(make("div", variant.body, "body"));
      if (variant.first_comment) block.append(make("div", `${words.comment}: ${variant.first_comment}`, "body muted"));
      details.append(block);
    }
    if (proposal.files.length) details.append(make("p", `${words.files}: ${proposal.files.map((path) => path.split("/").pop()).join(", ")}`, "muted"));
    sendButton.textContent = proposal.scheduled_at ? words.sendScheduled : words.send;
    sendButton.disabled = !proposal.schedule_allowed;
  }

  picker.addEventListener("change", render);
  closeButton.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => host.remove());
  sendButton.addEventListener("click", async () => {
    sendButton.disabled = true;
    picker.disabled = true;
    error.textContent = "";
    status.textContent = words.sending;
    try {
      const result = await send(selected());
      status.textContent = "";
      if (result && typeof result.error === "string") error.textContent = result.error;
      else status.textContent = (result && result.message) || "";
      if (!result || typeof result.error === "string") sendButton.disabled = false;
    } catch {
      status.textContent = "";
      error.textContent = words.failed;
      sendButton.disabled = false;
    } finally {
      picker.disabled = false;
    }
  });
  render();
  dialog.showModal();
}

export default {
  apiVersion: 1,
  module: "vicevox.v1",
  icon: "file-text",
  conversationActions(_t, locale = "en") {
    const words = locale.startsWith("zh") ? WORDS.zh : WORDS.en;
    return {
      label: "ViceVox",
      icon: "file-text",
      actions: [
        {
          id: "review-posts",
          label: words.action,
          icon: "file-text",
          available: (settings) => settings.enabled === true,
          async execute(context, services) {
            const threadId = context.thread && context.thread.thread_id;
            if (!threadId) {
              services.showMessage(words.none);
              return;
            }
            let result;
            try {
              result = await services.callBackend("proposals", { thread_id: threadId });
            } catch {
              services.showMessage(words.failed);
              return;
            }
            const proposals = result && Array.isArray(result.proposals) ? result.proposals : [];
            if (!proposals.length) {
              services.showMessage(words.none);
              return;
            }
            review(words, proposals, (proposal) => services.callBackend("send", { thread_id: threadId, proposal_id: proposal.id }));
          },
        },
      ],
    };
  },
};

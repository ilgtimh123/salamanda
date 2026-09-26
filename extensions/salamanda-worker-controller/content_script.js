const COMPOSER_SELECTORS = [
  "#prompt-textarea",
  "textarea[data-testid='prompt-textarea']",
  "div[contenteditable='true'][data-testid*='prompt']",
  "textarea[placeholder]",
  "div[contenteditable='true']"
];

const SEND_SELECTORS = [
  "button[data-testid='send-button']",
  "button[aria-label='Send prompt']",
  "button[aria-label^='Send']",
  "button[aria-label*='Gửi']"
];

const STOP_SELECTORS = [
  "button[data-testid*='stop']",
  "button[aria-label*='Stop']",
  "button[aria-label*='Dừng']"
];

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function firstVisible(selectors) {
  for (const selector of selectors) {
    const nodes = [...document.querySelectorAll(selector)];
    const node = nodes.find((candidate) => {
      const style = getComputedStyle(candidate);
      const rect = candidate.getBoundingClientRect();
      return style.visibility !== "hidden" && style.display !== "none" && rect.width > 0 && rect.height > 0;
    });
    if (node) return node;
  }
  return null;
}

function findComposer() {
  return firstVisible(COMPOSER_SELECTORS);
}

function findSendButton() {
  return firstVisible(SEND_SELECTORS);
}

function isGenerating() {
  return Boolean(firstVisible(STOP_SELECTORS));
}

function recentUserMessageText() {
  const selectors = [
    "[data-message-author-role='user']",
    "article",
    "main [data-testid*='conversation-turn']"
  ];
  const seen = new Set();
  const texts = [];
  for (const selector of selectors) {
    for (const node of document.querySelectorAll(selector)) {
      if (seen.has(node)) continue;
      seen.add(node);
      const text = node.textContent?.trim();
      if (text) texts.push(text);
    }
  }
  return texts.slice(-12).join("\n");
}

function nonceSeen(nonce) {
  if (!nonce) return false;
  return recentUserMessageText().includes(nonce);
}

function clearComposer(composer) {
  composer.focus();
  if (composer instanceof HTMLTextAreaElement || composer instanceof HTMLInputElement) {
    composer.value = "";
    composer.dispatchEvent(new Event("input", { bubbles: true }));
    return;
  }
  const selection = window.getSelection();
  const range = document.createRange();
  range.selectNodeContents(composer);
  selection.removeAllRanges();
  selection.addRange(range);
  document.execCommand("delete", false);
  composer.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "deleteContentBackward" }));
}

function insertPrompt(composer, text) {
  composer.focus();
  if (composer instanceof HTMLTextAreaElement || composer instanceof HTMLInputElement) {
    const proto = composer instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const descriptor = Object.getOwnPropertyDescriptor(proto, "value");
    if (descriptor?.set) descriptor.set.call(composer, text);
    else composer.value = text;
    composer.dispatchEvent(new Event("input", { bubbles: true }));
    composer.dispatchEvent(new Event("change", { bubbles: true }));
    return;
  }

  clearComposer(composer);
  let inserted = false;
  try {
    inserted = document.execCommand("insertText", false, text);
  } catch {
    inserted = false;
  }
  if (!inserted) {
    composer.textContent = text;
  }
  composer.dispatchEvent(
    new InputEvent("input", {
      bubbles: true,
      inputType: "insertText",
      data: text
    })
  );
  composer.dispatchEvent(new Event("change", { bubbles: true }));
}

async function confirmSubmitted(nonce, composer) {
  for (let i = 0; i < 12; i += 1) {
    if (nonceSeen(nonce)) return true;
    const current = composer instanceof HTMLTextAreaElement || composer instanceof HTMLInputElement
      ? composer.value
      : composer.textContent;
    if (!current?.trim() && (isGenerating() || i >= 2)) return true;
    await sleep(250);
  }
  return nonceSeen(nonce);
}

async function submitPrompt(prompt, nonce) {
  if (nonceSeen(nonce)) {
    return {
      ok: true,
      submitted: true,
      reason: "already_submitted",
      generating: isGenerating(),
      conversationUrl: location.href
    };
  }

  if (isGenerating()) {
    return { ok: false, reason: "busy", generating: true, conversationUrl: location.href };
  }

  const composer = findComposer();
  if (!composer) {
    return { ok: false, reason: "composer_missing", conversationUrl: location.href };
  }

  insertPrompt(composer, prompt);
  await sleep(350);

  let submitted = false;
  const send = findSendButton();
  if (send && !send.disabled && send.getAttribute("aria-disabled") !== "true") {
    send.click();
    submitted = await confirmSubmitted(nonce, composer);
  }

  if (!submitted) {
    const form = composer.closest("form");
    if (form && typeof form.requestSubmit === "function") {
      form.requestSubmit();
      submitted = await confirmSubmitted(nonce, composer);
    }
  }

  if (!submitted) {
    composer.dispatchEvent(
      new KeyboardEvent("keydown", {
        key: "Enter",
        code: "Enter",
        keyCode: 13,
        which: 13,
        bubbles: true,
        cancelable: true
      })
    );
    composer.dispatchEvent(
      new KeyboardEvent("keyup", {
        key: "Enter",
        code: "Enter",
        keyCode: 13,
        which: 13,
        bubbles: true,
        cancelable: true
      })
    );
    submitted = await confirmSubmitted(nonce, composer);
  }

  if (!submitted) {
    return { ok: false, reason: "send_not_confirmed", conversationUrl: location.href };
  }

  return {
    ok: true,
    submitted: true,
    generating: isGenerating(),
    conversationUrl: location.href
  };
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  void (async () => {
    if (message?.type === "SALAMANDA_DISPATCH_PROMPT") {
      try {
        sendResponse(await submitPrompt(message.prompt, message.nonce));
      } catch (error) {
        sendResponse({ ok: false, reason: "content_script_error", detail: String(error), conversationUrl: location.href });
      }
      return;
    }

    if (message?.type === "SALAMANDA_GET_STATUS") {
      sendResponse({
        ok: true,
        generating: isGenerating(),
        composerPresent: Boolean(findComposer()),
        nonceSeen: nonceSeen(message.nonce),
        conversationUrl: location.href,
        title: document.title
      });
      return;
    }

    sendResponse({ ok: false, reason: "unknown_message" });
  })();
  return true;
});

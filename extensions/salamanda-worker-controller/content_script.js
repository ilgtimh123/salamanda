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

const CHALLENGE_SELECTORS = [
  "iframe[src*='captcha']",
  "iframe[src*='challenge']",
  "[data-testid*='captcha']",
  "[id*='captcha']",
  "[class*='captcha']"
];

const CONVERSATION_LIMIT_PATTERNS = [
  "maximum length for this conversation",
  "conversation has reached its maximum length",
  "this conversation is too long",
  "start a new chat to continue",
  "cuộc trò chuyện này đã đạt độ dài tối đa",
  "cuộc trò chuyện đã quá dài",
  "bắt đầu cuộc trò chuyện mới"
];

const HUMAN_CHALLENGE_PATTERNS = [
  "verify you are human",
  "verify that you are human",
  "checking your browser",
  "xác minh bạn là con người",
  "xác minh rằng bạn là con người"
];

const CONVERSATION_TURN_SELECTORS = [
  "[data-testid^='conversation-turn-']",
  "[data-testid*='conversation-turn']",
  "main article"
];

const ASSISTANT_CONTENT_SELECTORS = [
  "[data-message-author-role='assistant']",
  "[data-testid*='assistant']",
  ".markdown",
  "[class*='markdown']"
];

const ASSISTANT_ACTION_SELECTORS = [
  "button[data-testid*='copy-turn']",
  "button[data-testid*='thumbs-up']",
  "button[data-testid*='thumbs-down']",
  "button[aria-label*='Good response']",
  "button[aria-label*='Bad response']",
  "button[aria-label*='Read aloud']",
  "button[aria-label*='Đọc']"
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

function visiblePageText() {
  return (document.body?.innerText || document.body?.textContent || "").slice(0, 80_000).toLowerCase();
}

function fullPageText() {
  return document.body?.innerText || document.body?.textContent || "";
}

function isAuthGate() {
  const url = location.href.toLowerCase();
  if (/\/(auth|login|signup)(?:[/?#]|$)/.test(url)) return true;
  const candidates = [...document.querySelectorAll("a, button")].slice(0, 200);
  return candidates.some((node) => {
    const text = (node.textContent || "").trim().toLowerCase();
    return ["log in", "login", "sign in", "đăng nhập"].includes(text);
  });
}

function isHumanChallenge() {
  if (document.querySelector(CHALLENGE_SELECTORS.join(","))) return true;
  const text = visiblePageText();
  return HUMAN_CHALLENGE_PATTERNS.some((pattern) => text.includes(pattern));
}

function isConversationLimit() {
  const text = visiblePageText();
  return CONVERSATION_LIMIT_PATTERNS.some((pattern) => text.includes(pattern));
}

function pageGateReason() {
  if (isHumanChallenge()) return "captcha_required";
  if (isAuthGate()) return "auth_required";
  if (isConversationLimit()) return "conversation_limit";
  return null;
}

function composerText(composer) {
  if (!composer) return "";
  if (composer instanceof HTMLTextAreaElement || composer instanceof HTMLInputElement) {
    return composer.value || "";
  }
  return composer.innerText || composer.textContent || "";
}

function authoredTurns() {
  return [...document.querySelectorAll("[data-message-author-role]")].map((node) => ({
    role: node.getAttribute("data-message-author-role") || "",
    text: node.textContent?.trim() || ""
  }));
}

function conversationTurnNodes() {
  for (const selector of CONVERSATION_TURN_SELECTORS) {
    const nodes = [...document.querySelectorAll(selector)].filter((node) => (node.textContent || "").trim());
    if (nodes.length) return nodes;
  }
  return [];
}

function turnRole(node) {
  const direct = node.getAttribute?.("data-message-author-role") || "";
  if (direct) return direct;
  return node.querySelector?.("[data-message-author-role]")?.getAttribute("data-message-author-role") || "";
}

function turnLooksAssistant(node) {
  const role = turnRole(node);
  if (role) return role === "assistant";
  return ASSISTANT_CONTENT_SELECTORS.some((selector) => Boolean(node.querySelector?.(selector)));
}

function exactNonceElement(nonce) {
  if (!nonce || !document.body) return null;
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let fallback = null;
  while (walker.nextNode()) {
    const textNode = walker.currentNode;
    if (!(textNode.nodeValue || "").includes(nonce)) continue;
    const parent = textNode.parentElement;
    if (!parent) continue;
    fallback = parent;
    const style = getComputedStyle(parent);
    const rect = parent.getBoundingClientRect();
    if (style.visibility !== "hidden" && style.display !== "none" && rect.width > 0 && rect.height > 0) {
      return parent;
    }
  }
  return fallback;
}

function nodeFollows(origin, candidate) {
  if (!origin || !candidate || origin === candidate) return false;
  if (candidate.contains?.(origin) || origin.contains?.(candidate)) return false;
  return Boolean(origin.compareDocumentPosition(candidate) & Node.DOCUMENT_POSITION_FOLLOWING);
}

function assistantEvidenceAfterNonce(nonce) {
  const origin = exactNonceElement(nonce);
  if (!origin) return false;

  const selector = [...ASSISTANT_CONTENT_SELECTORS, ...ASSISTANT_ACTION_SELECTORS].join(",");
  const candidates = [...document.querySelectorAll(selector)];
  return candidates.some((candidate) => {
    if (!nodeFollows(origin, candidate)) return false;
    if (candidate.closest?.("form") || candidate.closest?.("[contenteditable='true']")) return false;
    const role = candidate.getAttribute?.("data-message-author-role") ||
      candidate.querySelector?.("[data-message-author-role]")?.getAttribute("data-message-author-role") || "";
    if (role && role !== "assistant") return false;
    if (ASSISTANT_ACTION_SELECTORS.some((actionSelector) => candidate.matches?.(actionSelector))) return true;
    return (candidate.textContent || "").trim().length > 0;
  });
}

function nonceSeen(nonce) {
  if (!nonce) return false;
  const turns = authoredTurns();
  if (turns.some((turn) => turn.role === "user" && turn.text.includes(nonce))) return true;
  if (conversationTurnNodes().some((node) => (node.textContent || "").includes(nonce))) return true;

  // The nonce is a unique UUID-bearing dispatch identity. For long ChatGPT
  // conversations it may be outside any bounded text prefix, so exact full-DOM
  // presence is safe evidence that the submitted user turn is visible.
  return fullPageText().includes(nonce);
}

function responseAfterNonce(nonce) {
  if (!nonce) return false;
  const turns = authoredTurns();
  let nonceIndex = -1;
  for (let index = 0; index < turns.length; index += 1) {
    if (turns[index].role === "user" && turns[index].text.includes(nonce)) nonceIndex = index;
  }
  if (nonceIndex >= 0) {
    const explicitResponse = turns
      .slice(nonceIndex + 1)
      .some((turn) => turn.role === "assistant" && turn.text.length > 0);
    if (explicitResponse) return true;
  }

  const nodes = conversationTurnNodes();
  let nonceNodeIndex = -1;
  for (let index = 0; index < nodes.length; index += 1) {
    if ((nodes[index].textContent || "").includes(nonce)) nonceNodeIndex = index;
  }
  if (nonceNodeIndex >= 0) {
    const turnResponse = nodes.slice(nonceNodeIndex + 1).some((node) => {
      const text = (node.textContent || "").trim();
      return text.length > 0 && turnLooksAssistant(node);
    });
    if (turnResponse) return true;
  }

  // Last-resort DOM-order proof for current ChatGPT layouts that omit both
  // message-role and conversation-turn attributes. Page text alone is never
  // enough for completion; require assistant-specific markup/actions after the
  // exact nonce element in document order.
  return assistantEvidenceAfterNonce(nonce);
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
  if (!inserted) composer.textContent = text;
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
    const current = composerText(composer);
    if (!current.trim() && (isGenerating() || i >= 2)) return true;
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
    return {
      ok: false,
      reason: pageGateReason() || "composer_missing",
      conversationUrl: location.href,
      title: document.title
    };
  }

  if (composerText(composer).trim()) {
    return {
      ok: false,
      reason: "composer_not_empty",
      detail: "A user draft is present; automation will not overwrite it.",
      conversationUrl: location.href
    };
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
        pageGateReason: pageGateReason(),
        nonceSeen: nonceSeen(message.nonce),
        responseAfterNonce: responseAfterNonce(message.nonce),
        conversationUrl: location.href,
        title: document.title
      });
      return;
    }

    sendResponse({ ok: false, reason: "unknown_message" });
  })();
  return true;
});

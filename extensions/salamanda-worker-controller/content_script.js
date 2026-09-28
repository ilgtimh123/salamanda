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

// These selectors are grounded in the page source captured from the current
// ChatGPT UI. Keep older fallbacks because ChatGPT deploys multiple variants.
const TURN_ROOT_SELECTORS = [
  "[data-turn-key]",
  "[data-content-search-turn-key]",
  "[data-testid^='conversation-turn-']",
  "main article"
];

const USER_MESSAGE_SELECTORS = [
  "[data-user-message-bubble='true']",
  "[data-content-search-unit-key$=':user']",
  "[data-chatgpt-search-unit-key$=':user']",
  "[data-message-author-role='user']"
];

const ASSISTANT_UNIT_SELECTORS = [
  "[data-content-search-unit-key$=':assistant']",
  "[data-chatgpt-search-unit-key$=':assistant']",
  "[data-message-author-role='assistant']"
];

const ASSISTANT_CONTENT_SELECTORS = [
  "[data-markdown-text-style='assistant-message']",
  "[data-message-author-role='assistant']",
  "[data-testid*='assistant']",
  ".markdown",
  "[class*='markdown']"
];

// In the captured completed response the assistant unit exposes stable action
// controls such as Copy / Rate response / Read aloud / Regenerate response.
// These controls are stronger completion evidence than arbitrary page text.
const ASSISTANT_COMPLETE_ACTION_SELECTORS = [
  "button[aria-label='Copy']",
  "button[aria-label='Rate response']",
  "button[aria-label='Read aloud']",
  "button[aria-label='Regenerate response']"
];

const DETECTOR_VERSION = "observed-turn-dom-v2";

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

function findNonceTextNode(nonce) {
  if (!nonce || !document.body) return null;
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node = walker.nextNode();
  while (node) {
    if ((node.nodeValue || "").includes(nonce)) return node;
    node = walker.nextNode();
  }
  return null;
}

function userMessageForNonce(nonce) {
  if (!nonce) return null;
  for (const selector of USER_MESSAGE_SELECTORS) {
    const match = [...document.querySelectorAll(selector)].find((node) =>
      (node.textContent || "").includes(nonce)
    );
    if (match) return match;
  }
  return null;
}

function closestTurnRoot(node) {
  if (!node) return null;
  const element = node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
  if (!element) return null;
  for (const selector of TURN_ROOT_SELECTORS) {
    const root = element.closest(selector);
    if (root) return root;
  }
  return null;
}

function promptTurnForNonce(nonce) {
  const user = userMessageForNonce(nonce);
  if (user) {
    const root = closestTurnRoot(user);
    if (root) return root;
  }
  return closestTurnRoot(findNonceTextNode(nonce));
}

function firstDescendantMatching(root, selectors) {
  if (!root) return null;
  for (const selector of selectors) {
    const node = root.querySelector(selector);
    if (node) return node;
  }
  return null;
}

function assistantUnitInTurn(turnRoot) {
  return firstDescendantMatching(turnRoot, ASSISTANT_UNIT_SELECTORS);
}

function assistantContentIn(root) {
  if (!root) return null;
  for (const selector of ASSISTANT_CONTENT_SELECTORS) {
    const matches = [...root.querySelectorAll(selector)];
    const content = matches.find((node) => (node.textContent || "").trim().length > 0);
    if (content) return content;
  }
  return null;
}

function turnHasAssistantContent(turnRoot) {
  return Boolean(assistantContentIn(turnRoot));
}

function assistantUnitHasCompletionAction(unit) {
  return Boolean(firstDescendantMatching(unit, ASSISTANT_COMPLETE_ACTION_SELECTORS));
}

function turnHasCompletedAssistantResponse(turnRoot) {
  if (!turnRoot) return false;
  const unit = assistantUnitInTurn(turnRoot);
  if (!unit) return false;
  return Boolean(assistantContentIn(unit) && assistantUnitHasCompletionAction(unit));
}

function comesAfter(referenceNode, candidateNode) {
  if (!referenceNode || !candidateNode || referenceNode === candidateNode) return false;
  return Boolean(referenceNode.compareDocumentPosition(candidateNode) & Node.DOCUMENT_POSITION_FOLLOWING);
}

function assistantEvidenceAfterNonce(nonce) {
  // Current ChatGPT DOM: the nonce-bearing user message and its assistant
  // response share one data-turn-key root. Require completed-response controls
  // when that structure is available so arbitrary text cannot close a dispatch.
  const turnRoot = promptTurnForNonce(nonce);
  if (turnRoot && turnHasCompletedAssistantResponse(turnRoot)) return true;

  // Compatibility path: some variants expose assistant content in the same
  // turn but do not expose the current assistant-unit action controls.
  if (turnRoot && turnHasAssistantContent(turnRoot) && !isGenerating()) return true;

  // Older DOM variants render user/assistant as separate sibling containers.
  const nonceNode = findNonceTextNode(nonce);
  if (!nonceNode) return false;
  for (const selector of ASSISTANT_CONTENT_SELECTORS) {
    for (const candidate of document.querySelectorAll(selector)) {
      const text = (candidate.textContent || "").trim();
      if (text && comesAfter(nonceNode, candidate) && !isGenerating()) return true;
    }
  }
  return false;
}

function nonceSeen(nonce) {
  if (!nonce) return false;
  const turns = authoredTurns();
  if (turns.some((turn) => turn.role === "user" && turn.text.includes(nonce))) return true;
  if (userMessageForNonce(nonce)) return true;
  return Boolean(findNonceTextNode(nonce));
}

function responseAfterNonce(nonce) {
  if (!nonce) return false;

  // Preserve the explicit role path when that older markup exists.
  const turns = authoredTurns();
  let nonceIndex = -1;
  for (let index = 0; index < turns.length; index += 1) {
    if (turns[index].role === "user" && turns[index].text.includes(nonce)) nonceIndex = index;
  }
  if (nonceIndex >= 0) {
    const explicitResponse = turns
      .slice(nonceIndex + 1)
      .some((turn) => turn.role === "assistant" && turn.text.length > 0);
    if (explicitResponse && !isGenerating()) return true;
  }

  return assistantEvidenceAfterNonce(nonce);
}

function detectorEvidence(nonce) {
  const user = userMessageForNonce(nonce);
  const turnRoot = promptTurnForNonce(nonce);
  const assistantUnit = assistantUnitInTurn(turnRoot);
  return {
    detectorVersion: DETECTOR_VERSION,
    userMessageMatched: Boolean(user),
    turnRootMatched: Boolean(turnRoot),
    assistantUnitMatched: Boolean(assistantUnit),
    assistantContentMatched: Boolean(assistantContentIn(assistantUnit || turnRoot)),
    assistantCompletionActionMatched: Boolean(assistantUnit && assistantUnitHasCompletionAction(assistantUnit))
  };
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
        evidence: detectorEvidence(message.nonce),
        conversationUrl: location.href,
        title: document.title
      });
      return;
    }

    sendResponse({ ok: false, reason: "unknown_message" });
  })();
  return true;
});

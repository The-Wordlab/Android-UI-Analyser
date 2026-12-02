const HOST_NAME = "com.aua.chrome_bridge";
const PROTOCOL = 1;

let attachedTabId = null;
let nativePort = null;
let nativeReady = null;
let resolveNativeReady = null;
let rejectNativeReady = null;
const pendingRequests = new Map();
const IDLE_ICON = {16: "icons/idle-16.png", 32: "icons/idle-32.png"};
const ATTACHED_ICON = {16: "icons/attached-16.png", 32: "icons/attached-32.png"};

function setAttachedTab(tabId) {
  attachedTabId = tabId;
  const attached = tabId !== null;
  chrome.action.setIcon({path: attached ? ATTACHED_ICON : IDLE_ICON}).catch(() => {});
  chrome.action.setTitle({title: attached ? "AUA tab access: a tab is attached" : "AUA tab access"}).catch(() => {});
}

function debuggee() {
  if (attachedTabId === null) throw new Error("No tab is attached");
  return {tabId: attachedTabId};
}

async function cdp(method, params = {}) {
  return await chrome.debugger.sendCommand(debuggee(), method, params);
}

async function pageState() {
  const tab = await chrome.tabs.get(attachedTabId);
  const viewport = await evaluate(
    "({width: window.innerWidth, height: window.innerHeight, title: document.title, url: location.href})"
  );
  return {
    page_id: `tab-${attachedTabId}`,
    tab_id: attachedTabId,
    url: viewport.url || tab.url || "",
    title: viewport.title || tab.title || "",
    viewport: {width: viewport.width, height: viewport.height}
  };
}

async function evaluate(expression, awaitPromise = false) {
  const response = await cdp("Runtime.evaluate", {
    expression,
    awaitPromise,
    returnByValue: true,
    userGesture: true
  });
  if (response.exceptionDetails) {
    const detail = response.exceptionDetails.exception?.description ||
      response.exceptionDetails.text || "JavaScript evaluation failed";
    throw new Error(detail);
  }
  return response.result?.value;
}

async function clickElement(expression) {
  // Pin the approved tab, its document and the DOM element for the entire dispatch.
  const target = debuggee();
  const send = (method, params) => chrome.debugger.sendCommand(target, method, params);
  const object = await send("Runtime.evaluate", {expression, userGesture: true});
  if (object.exceptionDetails) throw new Error("Could not inspect the requested tap target");
  const objectId = object.result?.objectId;
  if (!objectId) return false;
  const call = (functionDeclaration, awaitPromise = false) => send("Runtime.callFunctionOn", {
    objectId, functionDeclaration, awaitPromise, returnByValue: true
  });
  try {
    const ready = await call("function () { return this.point; }");
    if (ready.exceptionDetails || !Array.isArray(ready.result?.value)) return false;
    const [x, y] = ready.result.value;
    // CDP registers this listener before the press. Even a normal navigating link can
    // confirm delivery in the old document before the new execution context takes over.
    const verdict = call("function () { return this.verdict; }", true)
      .then(reply => reply.result?.value ?? null, () => null);
    const mouse = {x, y, button: "left", clickCount: 1};
    try {
      await send("Input.dispatchMouseEvent", {...mouse, type: "mousePressed"});
      await send("Input.dispatchMouseEvent", {...mouse, type: "mouseReleased"});
    } finally {
      // No matching event in a live document (e.g. a new iframe overlay) finishes
      // as unconfirmed immediately. A navigation already released its guard.
      await call("function () { this.clean(); }").catch(() => {});
    }
    const accepted = await verdict;
    return accepted === true ? [x, y] : accepted;
  } finally {
    // A navigation may already have released the object.
    await send("Runtime.releaseObject", {objectId}).catch(() => {});
  }
}

function sendToAua(message) {
  if (nativePort) nativePort.postMessage(message);
}

function sendHello() {
  if (attachedTabId === null) return;
  sendToAua({
    type: "hello",
    protocol: PROTOCOL,
    attached: true,
    tab_id: attachedTabId
  });
}

async function detachCurrent() {
  const tabId = attachedTabId;
  setAttachedTab(null);
  pendingRequests.clear();
  if (tabId !== null) {
    try {
      await chrome.debugger.detach({tabId});
    } catch (_error) {
      // The tab may already be gone.  The invariant we need is simply no attachment.
    }
  }
  reloadIfUpdated();
}

// An unpacked extension keeps running its old code after AUA writes a newer copy to disk.
// Reload into it, but never while a tab is attached.
async function reloadIfUpdated() {
  if (attachedTabId !== null) return false;
  try {
    const response = await fetch(chrome.runtime.getURL("manifest.json"), {cache: "no-store"});
    if ((await response.json()).version === chrome.runtime.getManifest().version) return false;
  } catch (_error) {
    return false;
  }
  chrome.runtime.reload();
  return true;
}

function waitForLoad(tabId, {navigating = false} = {}) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      stop();
      reject(new Error("the page did not finish loading"));
    }, 30000);
    function stop() {
      clearTimeout(timer);
      chrome.tabs.onUpdated.removeListener(listener);
    }
    function listener(updatedTabId, change) {
      if (updatedTabId !== tabId || change.status !== "complete") return;
      stop();
      resolve();
    }
    chrome.tabs.onUpdated.addListener(listener);
    // A tab sent to a new URL still reports its old page as complete; wait for the new one.
    if (navigating) return;
    chrome.tabs.get(tabId).then(tab => {
      if (tab.status !== "complete") return;
      stop();
      resolve();
    }, () => {});
  });
}

// The tab AUA opened last, if it still shows the same site: the next session reuses it, so
// sessions do not pile up tabs. A tab now on another site is left to the user. Without the
// `tabs` permission Chrome hides tab URLs; the debugger's target list still has them.
async function previousTabId(url) {
  const {lastTabId} = await chrome.storage.session.get("lastTabId");
  if (lastTabId === undefined) return null;
  const targets = await chrome.debugger.getTargets();
  const target = targets.find(candidate => candidate.tabId === lastTabId);
  if (!target?.url || !/^https?:\/\//i.test(target.url)) return null;
  return new URL(target.url).origin === new URL(url).origin ? lastTabId : null;
}

// AUA opens open.html#<url> in Chrome. The extension opens the URL in a tab beside it and
// attaches that tab, so AUA only ever drives a tab it opened itself.
async function openAndAttach(windowId, url) {
  if (!/^https?:\/\//i.test(url)) throw new Error("AUA can open only an http(s) page");
  const previousId = await previousTabId(url);
  let tab;
  if (previousId !== null) {
    const loaded = waitForLoad(previousId, {navigating: true});
    tab = await chrome.tabs.update(previousId, {url, active: true});
    await loaded;
  } else {
    tab = await chrome.tabs.create({windowId, url, active: true});
    await waitForLoad(tab.id);
  }
  await chrome.storage.session.set({lastTabId: tab.id});
  return attachTab(tab.id);
}

function connectNative() {
  if (nativePort && nativeReady) return nativeReady;
  nativeReady = new Promise((resolve, reject) => {
    resolveNativeReady = resolve;
    rejectNativeReady = reject;
  });
  nativePort = chrome.runtime.connectNative(HOST_NAME);
  nativePort.onMessage.addListener(message => {
    if (message?.type === "host_ready" && message.protocol === PROTOCOL) {
      resolveNativeReady?.();
      resolveNativeReady = null;
      rejectNativeReady = null;
      return;
    }
    handleAuaMessage(message).catch(error => {
      if (message && message.id !== undefined) {
        sendToAua({
          reply_to: String(message.id),
          ok: false,
          error: {code: "chrome_extension_operation_failed", message: String(error.message || error)}
        });
      }
    });
  });
  nativePort.onDisconnect.addListener(() => {
    // Reading lastError suppresses Chrome's unchecked-runtime-error warning.
    const detail = chrome.runtime.lastError?.message || "native host disconnected";
    rejectNativeReady?.(new Error(`AUA native host unavailable: ${detail}`));
    resolveNativeReady = null;
    rejectNativeReady = null;
    nativeReady = null;
    nativePort = null;
    detachCurrent();
  });
  return nativeReady;
}

async function attachTab(tabId) {
  const tab = await chrome.tabs.get(tabId);
  if (tab.url && !/^https?:\/\//i.test(tab.url)) {
    throw new Error("AUA can attach only to an http(s) page");
  }
  if (attachedTabId !== null && attachedTabId !== tabId) await detachCurrent();
  await connectNative();
  if (attachedTabId === null) {
    await chrome.debugger.attach({tabId}, "1.3");
    setAttachedTab(tabId);
    try {
      await cdp("Page.enable");
      await cdp("Runtime.enable");
      await cdp("Network.enable");
      const protocol = await evaluate("location.protocol");
      if (protocol !== "http:" && protocol !== "https:") {
        throw new Error("AUA can attach only to an http(s) page");
      }
    } catch (error) {
      await detachCurrent();
      throw error;
    }
  }
  sendHello();
  return await pageState();
}

function keyDescription(key) {
  const table = {
    Enter: {key: "Enter", code: "Enter", windowsVirtualKeyCode: 13},
    Tab: {key: "Tab", code: "Tab", windowsVirtualKeyCode: 9},
    Escape: {key: "Escape", code: "Escape", windowsVirtualKeyCode: 27},
    Backspace: {key: "Backspace", code: "Backspace", windowsVirtualKeyCode: 8},
    Space: {key: " ", code: "Space", text: " ", windowsVirtualKeyCode: 32},
    ArrowLeft: {key: "ArrowLeft", code: "ArrowLeft", windowsVirtualKeyCode: 37},
    ArrowUp: {key: "ArrowUp", code: "ArrowUp", windowsVirtualKeyCode: 38},
    ArrowRight: {key: "ArrowRight", code: "ArrowRight", windowsVirtualKeyCode: 39},
    ArrowDown: {key: "ArrowDown", code: "ArrowDown", windowsVirtualKeyCode: 40},
    PageUp: {key: "PageUp", code: "PageUp", windowsVirtualKeyCode: 33},
    PageDown: {key: "PageDown", code: "PageDown", windowsVirtualKeyCode: 34},
    End: {key: "End", code: "End", windowsVirtualKeyCode: 35}
  };
  return table[key] || {key, code: key};
}

async function pressKey(key) {
  const detail = keyDescription(key);
  await cdp("Input.dispatchKeyEvent", {type: "keyDown", ...detail});
  await cdp("Input.dispatchKeyEvent", {type: "keyUp", ...detail, text: undefined});
}

async function handleAuaMessage(message) {
  if (!message || message.id === undefined || typeof message.method !== "string") return;
  const id = String(message.id);
  const params = message.params || {};
  let result;
  switch (message.method) {
    case "page_state":
      result = await pageState();
      break;
    case "evaluate":
      result = await evaluate(String(params.expression || ""), Boolean(params.await_promise));
      break;
    case "capture_screenshot":
      result = await cdp("Page.captureScreenshot", {format: "png", fromSurface: true});
      result.viewport = await evaluate("({width: window.innerWidth, height: window.innerHeight})");
      break;
    case "click_element":
      result = await clickElement(String(params.expression || ""));
      break;
    case "click":
      await cdp("Input.dispatchMouseEvent", {type: "mousePressed", x: params.x, y: params.y, button: "left", clickCount: 1});
      await cdp("Input.dispatchMouseEvent", {type: "mouseReleased", x: params.x, y: params.y, button: "left", clickCount: 1});
      result = {};
      break;
    case "long_click":
      await cdp("Input.dispatchMouseEvent", {type: "mousePressed", x: params.x, y: params.y, button: "left", clickCount: 1});
      await new Promise(resolve => setTimeout(resolve, Math.max(1, Number(params.duration_ms) || 600)));
      await cdp("Input.dispatchMouseEvent", {type: "mouseReleased", x: params.x, y: params.y, button: "left", clickCount: 1});
      result = {};
      break;
    case "drag": {
      const sleep = ms => new Promise(resolve => setTimeout(resolve, Math.max(0, Number(ms) || 0)));
      const points = Array.isArray(params.points) ? params.points : [];
      const [endX, endY] = points.at(-1) || [params.x, params.y];
      await cdp("Input.dispatchMouseEvent", {type: "mouseMoved", x: params.x, y: params.y});
      await cdp("Input.dispatchMouseEvent", {type: "mousePressed", x: params.x, y: params.y, button: "left", buttons: 1, clickCount: 1});
      try {
        await sleep(params.hold_ms);
        for (const [x, y] of points) {
          await cdp("Input.dispatchMouseEvent", {type: "mouseMoved", x, y, button: "left", buttons: 1});
          await sleep(params.pause_ms);
        }
      } finally {
        await cdp("Input.dispatchMouseEvent", {type: "mouseReleased", x: endX, y: endY, button: "left", buttons: 0, clickCount: 1});
      }
      result = {};
      break;
    }
    case "type_text":
      await cdp("Input.insertText", {text: String(params.text || "")});
      result = {};
      break;
    case "clear_text":
      result = await evaluate(`(() => {
        const element = document.activeElement;
        if (!element || !("value" in element)) return false;
        const prototype = element instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(prototype, "value")?.set;
        if (setter) setter.call(element, ""); else element.value = "";
        element.dispatchEvent(new InputEvent("input", {bubbles: true, inputType: "deleteContentBackward"}));
        element.dispatchEvent(new Event("change", {bubbles: true}));
        return true;
      })()`);
      break;
    case "press":
      await pressKey(String(params.key || ""));
      result = {};
      break;
    case "go_back": {
      const history = await cdp("Page.getNavigationHistory");
      const entry = history.entries?.[history.currentIndex - 1];
      if (entry) await cdp("Page.navigateToHistoryEntry", {entryId: entry.id});
      result = {};
      break;
    }
    case "reload":
      await cdp("Page.reload", {ignoreCache: false});
      result = {};
      break;
    case "scroll":
      await cdp("Input.dispatchMouseEvent", {type: "mouseMoved", x: params.x, y: params.y});
      await cdp("Input.dispatchMouseEvent", {
        type: "mouseWheel", x: params.x, y: params.y,
        deltaX: params.delta_x, deltaY: params.delta_y
      });
      result = {};
      break;
    case "goto":
      result = await cdp("Page.navigate", {url: String(params.url || "")});
      break;
    case "wait_idle": {
      const deadline = Date.now() + Math.max(1, Number(params.timeout_ms) || 5000);
      while (Date.now() < deadline) {
        const state = await evaluate("document.readyState");
        if (state === "interactive" || state === "complete") break;
        await new Promise(resolve => setTimeout(resolve, 50));
      }
      result = {};
      break;
    }
    case "focus":
      await chrome.tabs.update(attachedTabId, {active: true});
      result = {};
      break;
    case "detach":
      await detachCurrent();
      result = {detached: true};
      break;
    default:
      throw new Error(`Unsupported AUA extension method: ${message.method}`);
  }
  sendToAua({reply_to: id, ok: true, result});
}

function diagnosticUrl(value) {
  if (!value) return "";
  try {
    const url = new URL(String(value));
    // Opaque URLs can contain a whole document rather than a network address.
    if (!["http:", "https:", "ws:", "wss:", "file:"].includes(url.protocol)) return url.protocol;
    url.username = "";
    url.password = "";
    url.search = "";
    url.hash = "";
    return url.href;
  } catch (_error) {
    return "";
  }
}

function diagnosticEvent(kind, level, message, url = "", fields = {}) {
  sendToAua({
    type: "event",
    event: {
      kind, level, message: String(message || "").slice(0, 2000),
      url: diagnosticUrl(url), timestamp_ms: Date.now(), ...fields
    }
  });
}

chrome.debugger.onEvent.addListener((source, method, params) => {
  if (attachedTabId === null || source.tabId !== attachedTabId) return;
  if (method === "Runtime.consoleAPICalled") {
    const message = (params.args || []).map(arg => arg.value ?? arg.description ?? arg.type).join(" ");
    diagnosticEvent("console", params.type === "error" ? "error" : params.type, message);
  } else if (method === "Runtime.exceptionThrown") {
    diagnosticEvent("page_error", "error", params.exceptionDetails?.exception?.description || params.exceptionDetails?.text);
  } else if (method === "Network.loadingFailed") {
    const request = pendingRequests.get(params.requestId) || {};
    diagnosticEvent("request_failed", "error", params.errorText || "request failed", request.url, {
      method: request.method,
      resource_type: String(params.type || request.resource_type || "").toLowerCase()
    });
    pendingRequests.delete(params.requestId);
  } else if (method === "Network.loadingFinished") {
    pendingRequests.delete(params.requestId);
  } else if (method === "Network.requestWillBeSent") {
    const request = {
      url: diagnosticUrl(params.request?.url),
      method: String(params.request?.method || "GET"),
      resource_type: String(params.type || "").toLowerCase()
    };
    // Correlation must remain bounded even for requests that never finish.
    pendingRequests.delete(params.requestId);
    pendingRequests.set(params.requestId, request);
    if (pendingRequests.size > 2000) pendingRequests.delete(pendingRequests.keys().next().value);
    diagnosticEvent("request", "debug", `${request.method} ${request.url}`, request.url, {
      method: request.method, resource_type: request.resource_type
    });
  } else if (method === "Network.responseReceived") {
    const request = pendingRequests.get(params.requestId) || {};
    const url = diagnosticUrl(params.response?.url || request.url);
    const status = Number(params.response?.status);
    diagnosticEvent("response", status >= 500 ? "error" : status >= 400 ? "warning" : "debug", `${status} ${url}`, url, {
      status, method: request.method,
      resource_type: String(params.type || request.resource_type || "").toLowerCase()
    });
  } else if (method === "Network.webSocketCreated") {
    diagnosticEvent("websocket", "info", "websocket opened", params.url);
  }
});

chrome.debugger.onDetach.addListener(source => {
  if (source.tabId === attachedTabId) {
    setAttachedTab(null);
    pendingRequests.clear();
  }
});

chrome.tabs.onRemoved.addListener(tabId => {
  if (tabId === attachedTabId) {
    setAttachedTab(null);
    pendingRequests.clear();
  }
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  (async () => {
    if (message?.action === "status") {
      return {attached: attachedTabId !== null, state: attachedTabId === null ? null : await pageState()};
    }
    if (message?.action === "open") {
      const fromOpenPage = sender.id === chrome.runtime.id && sender.tab &&
        String(sender.url || "").startsWith(chrome.runtime.getURL("open.html"));
      if (!fromOpenPage) throw new Error("AUA opens tabs only from its own page");
      const state = await openAndAttach(sender.tab.windowId, String(message.url || ""));
      chrome.tabs.remove(sender.tab.id).catch(() => {});
      return {attached: true, state};
    }
    if (message?.action === "detach") {
      await detachCurrent();
      if (nativePort) nativePort.disconnect();
      nativePort = null;
      return {attached: false};
    }
    throw new Error("Unknown popup action");
  })().then(sendResponse).catch(error => sendResponse({error: String(error.message || error)}));
  return true;
});

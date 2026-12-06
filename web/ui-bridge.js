(() => {
  "use strict";

  const root = document.documentElement;
  const themeTokens = [
    "--theme-accent", "--color-bg-app", "--color-bg-panel", "--color-bg-input",
    "--color-border", "--color-border-hover", "--color-text-primary", "--color-text-muted",
    "--color-accent-primary", "--color-accent-bg", "--color-accent-bg-hover",
    "--color-accent-bg-intense", "--color-accent-border", "--color-accent-border-strong",
    "--color-surface", "--color-surface-raised", "--color-surface-hover", "--color-surface-muted",
    "--color-btn-surface", "--color-btn-surface-hover", "--color-danger", "--color-danger-bg",
    "--color-danger-bg-hover", "--color-danger-border", "--color-warning", "--color-success",
  ];

  try {
    if (window.parent !== window) {
      const hostRoot = window.parent.document.documentElement;
      const sync = () => {
        const hostStyle = window.parent.getComputedStyle(hostRoot);
        root.dataset.colorScheme = (hostRoot.dataset.colorScheme || hostStyle.colorScheme) === "dark" ? "dark" : "light";
        for (const name of themeTokens) {
          const value = hostStyle.getPropertyValue(name).trim();
          if (value) root.style.setProperty(name, value);
          else root.style.removeProperty(name);
        }
      };
      sync();
      new MutationObserver(sync).observe(hostRoot, {
        attributes: true, attributeFilter: ["data-color-scheme", "style", "class"],
      });
    }
  } catch {
    // The local theme applies when the parent belongs to another origin.
  }

  const el = (id) => document.getElementById(id);
  const pluginUi = "/api/plugins/community.nanami.persona/ui";
  const bridgeQueryParams = new URLSearchParams(window.location.search);
  const inMemoryBridgeToken = (
    bridgeQueryParams.get("shinsekai_bridge_token")
    || bridgeQueryParams.get("token")
    || ""
  ).trim();

  function authHeaders(extra = {}) {
    return inMemoryBridgeToken
      ? Object.assign({ "X-Shinsekai-Bridge-Token": inMemoryBridgeToken }, extra)
      : Object.assign({}, extra);
  }

  function paintRange(range) {
    if (!range) return;
    const min = Number(range.min || 0);
    const max = Number(range.max || 1);
    const val = Number(range.value || 0);
    const pct = max > min ? Math.max(0, Math.min(100, ((val - min) / (max - min)) * 100)) : 0;
    range.style.setProperty("--pct", pct.toFixed(2) + "%");
  }

  function createBridge(pageId) {
    const pageUrl = pluginUi + "/" + encodeURIComponent(pageId);
    async function post(path, values) {
      const response = await fetch(pageUrl + path, {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ values }),
      });
      const data = await response.json().catch(() => null);
      if (!response.ok) throw new Error(data?.message || data?.error || "HTTP " + response.status);
      return data || {};
    }
    return {
      async apiGet() {
        const response = await fetch(pluginUi + "?_=" + Date.now(), {
          credentials: "same-origin",
          cache: "no-store",
          headers: authHeaders(),
        });
        if (!response.ok) throw new Error("HTTP " + response.status);
        return response.json();
      },
      apiSave: (values) => post("/config", values),
      apiAction: (id, values = {}) => post("/actions/" + encodeURIComponent(id), values),
    };
  }

  function setLamp(kind, message) {
    el("lamp").className = "dot" + (kind ? " " + kind : "");
    el("state-text").textContent = message;
  }

  let toastTimer;
  function toast(message, kind) {
    const box = el("toast");
    box.textContent = message;
    box.className = "show" + (kind ? " " + kind : "");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { box.className = ""; }, 4200);
  }

  function loadError(host, error) {
    const message = document.createElement("p");
    message.className = "loading error-text";
    message.textContent = "加载失败：" + (error.message || error);
    host.replaceChildren(message);
    setLamp("", "加载失败");
  }

  function updateSync(busy, dirty) {
    setLamp(busy || dirty ? "warn" : "on", busy || (dirty ? "未保存修改" : "已同步"));
  }

  function roleName(option) {
    const label = String(option?.label || option?.value || "");
    const suffix = "（" + option?.value;
    const at = label.lastIndexOf(suffix);
    return at >= 0 && label.endsWith("）") ? label.slice(0, at) : label;
  }

  function fillOptions(select, options, selected, labelOf = (option) => option.label) {
    select.replaceChildren(...options.map((option) => new Option(labelOf(option), option.value)));
    if (selected !== undefined) select.value = selected;
  }

  function renderRoleSelect(schema, activeId) {
    const field = schema.find((group) => group.id === "target_pointer")?.fields?.[0];
    const options = field?.options || [];
    el("pointer-wrap").hidden = !options.length;
    fillOptions(el("pointer-select"), options, activeId || field?.defaultValue, roleName);
  }

  function showDialog({ title, content, confirmLabel = "确定", danger = false, readValue = () => true }) {
    const previous = document.activeElement;
    const dialog = document.createElement("dialog");
    dialog.className = "ui-dialog";
    const heading = document.createElement("h2");
    heading.id = "ui-dialog-heading";
    heading.textContent = title;
    dialog.setAttribute("aria-labelledby", heading.id);
    const body = document.createElement("div");
    body.className = "dialog-body";
    const foot = document.createElement("div");
    foot.className = "modal-foot";
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.className = "button";
    cancel.textContent = "取消";
    const confirm = document.createElement("button");
    confirm.type = "button";
    confirm.dataset.dialogConfirm = "";
    confirm.className = "button " + (danger ? "button--danger" : "button--primary");
    confirm.textContent = confirmLabel;
    foot.append(cancel, confirm);
    body.append(content, foot);
    dialog.append(heading, body);
    document.body.append(dialog);

    return new Promise((resolve) => {
      const finish = (value = null) => {
        dialog.close();
        dialog.remove();
        if (previous?.isConnected) previous.focus({ preventScroll: true });
        resolve(value);
      };
      cancel.addEventListener("click", () => finish());
      dialog.addEventListener("cancel", (event) => {
        event.preventDefault();
        finish();
      });
      dialog.addEventListener("click", (event) => {
        if (event.target !== dialog) return;
        const bounds = dialog.getBoundingClientRect();
        if (event.clientX < bounds.left || event.clientX > bounds.right ||
            event.clientY < bounds.top || event.clientY > bounds.bottom) finish();
      });
      // The host iframe allows scripts, but blocks form submission.
      confirm.addEventListener("click", () => finish(readValue()));
      dialog.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && !event.isComposing && event.target.matches('input[type="text"]')) {
          event.preventDefault();
          confirm.click();
        }
      });
      dialog.showModal();
      (content.querySelector("[autofocus]") || cancel).focus();
    });
  }

  async function askConfirm(message, options = {}) {
    const content = document.createElement("p");
    content.className = "confirm-message";
    content.textContent = message;
    return Boolean(await showDialog({ title: "确认操作", content, ...options }));
  }

  async function allowDiscard(dirty, message = "切换角色会丢弃未保存修改。确定切换吗？") {
    return !dirty || await askConfirm(message);
  }

  window.NanamiUI = {
    el, createBridge, setLamp, toast, loadError, updateSync, roleName, fillOptions,
    renderRoleSelect, showDialog, askConfirm, allowDiscard, paintRange,
  };
})();

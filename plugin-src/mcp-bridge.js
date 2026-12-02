import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

const app = new App({ name: "Colab Monitor", version: "1.0.0" }, {});

let initialState = null;
let statePushCb = null;
let hostThemeCb = null;
let initialHostThemeApplied = false;
let readyResolve;
const readyPromise = new Promise((resolve) => {
  readyResolve = resolve;
});

function handleHostContext(ctx) {
  if (!ctx) return;
  if (ctx.styles && ctx.styles.variables) {
    applyHostStyleVariables(ctx.styles.variables);
  }
  if (ctx.theme) {
    if (!initialHostThemeApplied && !hostThemeCb) {
      applyDocumentTheme(ctx.theme);
      initialHostThemeApplied = true;
    }
    if (hostThemeCb) {
      hostThemeCb(ctx.theme);
    }
  }
}

app.ontoolinput = () => {};

app.ontoolresult = (result) => {
  const sc = result && result.structuredContent;
  if (!sc) return;
  initialState = sc;
  if (statePushCb) {
    statePushCb(sc);
  }
};

app.onhostcontextchanged = (ctx) => {
  handleHostContext(ctx);
};

async function init() {
  try {
    await app.connect();
    handleHostContext(app.getHostContext());
  } catch (err) {
    console.error("[colab-monitor] MCP App connect failed:", err);
  } finally {
    readyResolve();
  }
}

init();

async function call(name, args) {
  await readyPromise;
  const res = await app.callServerTool({ name, arguments: args || {} });
  if (res && res.isError) {
    const msg =
      (res.content || [])
        .map((c) => (c && c.text) || "")
        .filter(Boolean)
        .join("\n") || "MCP tool error";
    throw new Error(msg);
  }
  return (res && res.structuredContent) || {};
}

window.__COLAB_BRIDGE__ = {
  whenReady() {
    return readyPromise;
  },
  getInitialState() {
    return initialState;
  },
  onStatePush(cb) {
    statePushCb = cb;
  },
  onHostTheme(cb) {
    hostThemeCb = cb;
    const ctx = app.getHostContext && app.getHostContext();
    if (ctx && ctx.theme) cb(ctx.theme);
  },
  call,
  async openExternal(url) {
    await readyPromise;
    const caps = app.getHostCapabilities ? app.getHostCapabilities() : {};
    if (caps && caps.openLinks) {
      const res = await app.openLink({ url });
      if (!res || !res.isError) return;
    }
    window.open(url, "_blank", "noopener,noreferrer");
  },
  async downloadFile(endpoint, path) {
    const data = await call("app_download_file", { endpoint, path });
    const bin = atob(data.content_b64 || "");
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) {
      bytes[i] = bin.charCodeAt(i);
    }
    const blob = new Blob([bytes], { type: data.mime || "application/octet-stream" });
    const url = URL.createObjectURL(blob);
    try {
      const a = document.createElement("a");
      a.href = url;
      a.download = data.name || "download.bin";
      document.body.appendChild(a);
      a.click();
      a.remove();
    } finally {
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
  },
};

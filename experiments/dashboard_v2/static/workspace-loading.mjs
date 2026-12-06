// This independent script also works when a dependency of the main module fails to load.
(() => {
  const panel = document.querySelector("[data-workspace-loading]");
  const revision = document.querySelector('meta[name="alpha-dashboard-ui-revision"]')?.content ?? "local";
  const key = "alpha.workspace.load-retry." + revision + location.pathname;

  function clearRetry() {
    try { sessionStorage.removeItem(key); } catch { /* Storage may be unavailable. */ }
  }
  if (!panel) {
    clearRetry();
    return;
  }
  const main = panel.parentElement;
  const retry = panel.querySelector("[data-retry-workspace-load]");
  let handled = false;

  function recover() {
    if (handled || !panel.isConnected) return;
    handled = true;
    let automatic = false;
    try {
      if (!sessionStorage.getItem(key)) {
        sessionStorage.setItem(key, "1");
        automatic = true;
      }
    } catch { /* Leave the owner a working retry button. */ }
    if (automatic) {
      location.reload();
      return;
    }
    main.setAttribute("aria-busy", "false");
    panel.querySelector("h1").textContent = "工作台暂时无法打开";
    panel.querySelector("p").textContent = "部分界面文件未能载入，请重新打开当前页面。";
    retry.hidden = false;
  }

  function entryError(event) {
    if (event.target?.matches?.("script[data-workspace-entry]")) recover();
  }
  window.addEventListener("error", entryError, true);
  const timeout = setTimeout(recover, 4500);
  const loaded = new MutationObserver(() => {
    if (panel.isConnected) return;
    clearTimeout(timeout);
    clearRetry();
    window.removeEventListener("error", entryError, true);
    loaded.disconnect();
  });
  loaded.observe(main, {childList:true});
  retry.addEventListener("click", () => {
    clearRetry();
    location.reload();
  });
})();

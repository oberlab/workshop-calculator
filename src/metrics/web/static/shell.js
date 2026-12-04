// App shell: htmx settings, the menu on phones, toasts and side panels. Loaded with defer on every
// page, right after htmx, so the settings apply before htmx starts.

// Under the strict CSP: no eval (hx-on, js: values) and no injected <style> (style.css has the
// indicator rules); script tags in swapped content would be blocked anyway.
if (window.htmx) {
  htmx.config.allowEval = false;
  htmx.config.allowScriptTags = false;
  htmx.config.includeIndicatorStyles = false;
}

// Menu on phones: the button shows and hides the sidebar; Escape closes it again.
const menuButton = document.querySelector("[data-menu-toggle]");
const sidebar = document.getElementById(menuButton?.getAttribute("aria-controls") || "");

function setMenu(open) {
  menuButton.setAttribute("aria-expanded", String(open));
  sidebar.classList.toggle("is-open", open);
}

if (menuButton && sidebar) {
  menuButton.addEventListener("click", () => setMenu(menuButton.getAttribute("aria-expanded") !== "true"));
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !sidebar.classList.contains("is-open")) return;
    const inside = sidebar.contains(document.activeElement);
    setMenu(false);
    if (inside) menuButton.focus();
  });
}

// Toasts: closed with their button; htmx responses add one with HX-Trigger: {"toast": "…"}.
const toasts = document.querySelector("[data-toasts]");

function showToast(message) {
  const toast = document.createElement("div");
  toast.className = "toast";
  toast.setAttribute("role", "status");
  const text = document.createElement("p");
  text.textContent = message;
  const close = document.createElement("button");
  close.type = "button";
  close.className = "toast-close";
  close.dataset.closeToast = "";
  close.setAttribute("aria-label", "Meldung schließen");
  close.textContent = "×";
  toast.append(text, close);
  toasts.append(toast);
}

document.addEventListener("click", (event) => {
  const close = event.target.closest("[data-close-toast]");
  if (close) close.closest(".toast").remove();
});
document.body.addEventListener("toast", (event) => {
  const message = event.detail?.value ?? event.detail;
  if (typeof message === "string" && toasts) showToast(message);
});

// Side panels (<dialog class="side-panel">): opened by [data-side-panel="<id>"], closed by
// [data-close-dialog], Escape or a click on the backdrop. The browser keeps focus inside.
document.addEventListener("click", (event) => {
  const opener = event.target.closest("[data-side-panel]");
  if (opener) {
    document.getElementById(opener.dataset.sidePanel)?.showModal();
    return;
  }
  if (event.target.closest("[data-close-dialog]")) {
    event.target.closest("dialog")?.close();
    return;
  }
  if (event.target.matches("dialog.side-panel")) event.target.close();
});

// Forms are sent once (WM-186): once a POST form is sent, its submit buttons are disabled and the
// clicked one says it is working until the next page arrives (a series with its calendar entries
// takes a while). Disabled a moment later, so the clicked button's name and value still go with the
// form, and only if no other handler stopped the sending (the unsaved-changes question). htmx
// requests from a button (hx-post) are treated the same until their answer or error arrives. The
// server refuses a second sending of the same form anyway (`web/once.py`).
const BUSY_TEXT = "Wird gespeichert …";

function setBusy(button) {
  button.dataset.idle = button.tagName === "INPUT" ? button.value : button.innerHTML;
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
}

function showBusyText(button) {
  if (button.tagName === "INPUT") button.value = BUSY_TEXT;
  else button.textContent = BUSY_TEXT;
}

function setIdle(button) {
  button.disabled = false;
  button.removeAttribute("aria-busy");
  if (button.dataset.idle === undefined) return;
  if (button.tagName === "INPUT") button.value = button.dataset.idle;
  else button.innerHTML = button.dataset.idle;
  delete button.dataset.idle;
}

document.addEventListener("submit", (event) => {
  const form = event.target;
  if (event.defaultPrevented || (form.getAttribute("method") || "").toLowerCase() !== "post" || form.target) return;
  // Marked at once: a second click before the buttons are disabled sends nothing.
  if (form.hasAttribute("data-sending")) {
    event.preventDefault();
    return;
  }
  form.setAttribute("data-sending", "");
  const submitter = event.submitter;
  setTimeout(() => {
    const buttons = [...form.elements].filter((el) => el.type === "submit" && !el.disabled);
    for (const button of buttons) setBusy(button);
    if (submitter && buttons.includes(submitter)) showBusyText(submitter);
  }, 0);
});

// Back from the back/forward cache: the page is usable again.
window.addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  for (const form of document.querySelectorAll("form[data-sending]")) form.removeAttribute("data-sending");
  for (const button of document.querySelectorAll("[aria-busy=true]")) setIdle(button);
});

document.body.addEventListener("htmx:beforeRequest", (event) => {
  const elt = event.detail.elt;
  if (event.detail.requestConfig?.verb !== "post" || !elt.matches("button, input[type=submit]")) return;
  setBusy(elt);
  showBusyText(elt);
});
// After the answer, an error or a broken connection; a button swapped out with its panel is gone.
document.body.addEventListener("htmx:afterRequest", (event) => {
  if (event.detail.elt.getAttribute("aria-busy") === "true") setIdle(event.detail.elt);
});

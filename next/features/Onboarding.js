/* Calm, once-per-browser first-visit introduction in hosted web mode when public hubs are live. */
import { h, storage } from "../lib/dom.js";
import { isPrivateHubId } from "../lib/api.js";
import { icon } from "../ui/controls.js";

export const ONBOARD_KEY = "viz.onboarded";

const BLOCKED_KEYS = new Set(["ArrowLeft", "ArrowRight", "/", "b", "B", "t", "T", "g", "G", "?"]);

/**
 * Pure check so unit tests and boot share one rule: only show on a fresh web-mode visit
 * with no query parameters or hash deep-link, once per browser.
 * @param {object | null | undefined} manifest
 * @param {{ seen?: boolean, search?: string, hash?: string }} [opts]
 * @returns {boolean}
 */
export function shouldShowOnboarding(manifest, { seen = false, search = "", hash = "" } = {}) {
  if (!manifest || manifest.mode !== "web" || manifest.empty || seen) return false;
  if (String(search || "").replace(/^\?/, "").trim()) return false;
  if (String(hash || "").replace(/^#/, "").trim()) return false;
  return true;
}

/**
 * Open the dismissible first-visit dialog over the live workbench.
 * @param {{ manifest?: object, catalog?: object }} ctx
 * @returns {{ close(persist?: boolean): void }}
 */
export function openOnboarding(ctx = {}) {
  const pubHubs = (ctx.catalog?.hubs || ctx.manifest?.workspace_hubs || [])
    .filter((x) => !isPrivateHubId(x?.id));
  const nPub = pubHubs.length;

  let gone = false;
  const close = (persist = true) => {
    if (gone) return;
    gone = true;
    if (persist) storage.set(ONBOARD_KEY, 1);
    document.removeEventListener("keydown", onKey, true);
    backdrop.remove();
  };

  const onKey = (e) => {
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      close(true);
      return;
    }
    if (!e.metaKey && !e.ctrlKey && !e.altKey && BLOCKED_KEYS.has(e.key)) {
      e.stopPropagation();
    }
  };
  document.addEventListener("keydown", onKey, true);

  const items = [
    [
      "Public hubs, live",
      nPub > 1
        ? `${nPub} public hubs stay synced automatically. Switch places and targets from the top bar or the Globe.`
        : "Public hubs stay synced automatically. Switch places and targets from the top bar or the Globe.",
    ],
    [
      "Interactive chart & scores",
      "Step rounds with ← →, drag to scrub time, and scroll below for Scores, Heatmap, Map, and Peaks.",
    ],
    [
      "Your own forecasts",
      "Upload a single model or a local Hubverse folder in ⋯ → Data sources to compare against live hubs.",
    ],
  ];

  const primaryBtn = h("button", {
    type: "button",
    class: "ob-primary",
    onclick: () => close(true),
  }, "Start exploring");

  const backdrop = h("div", {
    class: "ob-backdrop",
    role: "dialog",
    "aria-modal": "true",
    "aria-labelledby": "ob-title",
    onclick: (e) => { if (e.target === backdrop) close(true); },
  },
  h("div", { class: "ob-card" },
    h("div", { class: "ob-head" },
      h("h2", { id: "ob-title", class: "ob-title" }, "Welcome to viz"),
      h("button", {
        type: "button",
        class: "ob-close",
        "aria-label": "Close",
        html: icon.close,
        onclick: () => close(true),
      })),
    h("p", { class: "ob-sub" }, "Browse public Hubverse infectious-disease forecasts and evaluations, or load a local hub folder privately in your browser."),
    h("ul", { class: "ob-list" }, ...items.map(([title, desc]) =>
      h("li", { class: "ob-item" },
        h("div", { class: "ob-item-title" }, title),
        h("div", { class: "ob-item-desc" }, desc)))),
    h("div", { class: "ob-actions" },
      primaryBtn,
      h("button", {
        type: "button",
        class: "c-link ob-link",
        onclick: () => {
          close(true);
          import("./Hubs.js").then((m) => m.openHubs(document.querySelector(".app-more") || document.body, { ...ctx, initialUploadTab: "hub" })).catch(() => {});
        },
      }, "Open local folder…"),
      h("button", {
        type: "button",
        class: "c-link ob-link",
        onclick: () => {
          close(true);
          import("./Guide.js").then((m) => m.openGuide("start")).catch(() => {});
        },
      }, "Guide"))));

  document.body.append(backdrop);
  requestAnimationFrame(() => { if (!gone) primaryBtn.focus({ preventScroll: true }); });
  return { close };
}

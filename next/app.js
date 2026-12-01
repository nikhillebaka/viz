/* Boot: the manifest → the starting state (defaults ← storage ← URL; the URL wins) → the store → the page.
 * Then the URL and browser storage follow the store. `window.__viz` is the one global, for the e2e checks. */
import {
  loadManifest,
  loadCatalog,
  invalidateCatalog,
  clearAllCaches,
  getActiveHub,
  setActiveHub,
  isPrivateHubId,
  onHubGone,
  HUB_GONE_MESSAGE,
} from "./lib/api.js";
import { createStore } from "./lib/store.js";
import { h, onThemeChange, storage } from "./lib/dom.js";
import { feedbackFooter } from "./lib/about.js";
import { DAY, parseIso } from "./lib/scale.js";
import { activeLayer } from "./ui/floating.js";
import { setHubsContext } from "./features/Hubs.js";
import { fromLists, chartedBySlot, setShowAll, setBaseline, isCharted, chart } from "./features/selection.js";
import { KEYS, defaults, defaultDate, defaultDims, targetDimSpecs, parseUrl, expandSearch, syncUrl, parseLevels, isValidScoreCol, sanitizeScoresForTarget } from "./features/url.js";
import { mountShell, storedTheme } from "./features/Shell.js";
import { mapPlaceLocation } from "./features/TargetMenu.js";
import { parseLayers } from "./features/chart/layers.js";
import { classifyHubGeo } from "./geo/picker_geo.js";

const root = document.getElementById("app");
const syncThemeColor = (t) => document.querySelector('meta[name="theme-color"]')?.setAttribute("content", t === "light" ? "#fafafb" : "#0b0b0b");
syncThemeColor(document.documentElement.dataset.theme);
onThemeChange(syncThemeColor);
const hubKey = (id, name) => (id ? `viz.h.${id}.${name}` : `viz.${name}`);
const geoKey = (manifest) => `viz.geo.${classifyHubGeo(manifest).kind}.location`;

let liveCtx = null; // the mounted hub's context (null on the welcome screen)

/* Where to go when an uploaded hub is gone: the Data sources panel (it has the uploader), else the
 * welcome screen's uploader, else a fresh start. */
function openUploadUi() {
  if (liveCtx) {
    import("./features/Hubs.js").then((m) => m.openHubs(document.querySelector(".app-more") || document.body, liveCtx));
    return;
  }
  const zone = document.querySelector(".app-welcome .mo-upload-zone");
  if (zone) {
    zone.scrollIntoView({ block: "center", behavior: "smooth" });
    zone.querySelector("button")?.focus();
    return;
  }
  setActiveHub(null);
  location.assign("/next/");
}

/* One message per uploaded hub that expired or was lost (api.js reports each hub once, however many
 * sections were loading from it). */
let goneToast = null;
onHubGone(() => {
  goneToast?.dismiss();
  import("./ui/controls.js").then(({ toast }) => {
    goneToast = toast(HUB_GONE_MESSAGE, {
      tone: "error",
      duration: 15000,
      action: { label: "Upload again", onClick: openUploadUi },
    });
  });
});

/* What this browser remembers, validated against the manifest (anything unknown is ignored). */
function fromStorage(manifest) {
  const out = {};
  const hid = manifest.hub_id;
  const loc = storage.get(hubKey(hid, "location")) ?? storage.get("viz.location");
  if (typeof loc === "string" && manifest.locationById.has(loc)) out.location = loc;
  const s = storage.get(hubKey(hid, "selection")) ?? storage.get("viz.selection");
  if (s && Array.isArray(s.selected)) {
    const ok = (id) => typeof id === "string" && id !== manifest.baseline && manifest.modelById.has(id);
    out.sel = fromLists({
      selected: s.selected.filter(ok),
      charted: Array.isArray(s.charted) ? s.charted.map((id) => (ok(id) ? id : null)) : [],
      showAll: !!s.showAll, baseline: !!s.baseline,
    });
  }
  const levels = storage.get("viz.levels");
  if (Array.isArray(levels)) out.levels = parseLevels(levels);
  else { // an older browser's single level, once (0: none)
    const level = storage.get("viz.level");
    if (typeof level === "number") storage.set("viz.levels", (out.levels = parseLevels([level])));
  }
  const rulers = storage.get("viz.rulers");
  if (typeof rulers === "boolean") out.rulers = rulers;
  const layers = storage.get("viz.layers");
  if (Array.isArray(layers)) out.layers = parseLayers(layers);
  const scoreCols = storage.get("viz.scores.cols");
  if (Array.isArray(scoreCols)) {
    const cols = [...new Set(scoreCols.filter((c) => typeof c === "string" && isValidScoreCol(c)))];
    if (cols.length) out.scores = { sort: "rel", rev: false, cols, open: [] };
  }
  return out;
}

/* Remember what should survive a reload in this browser (ARCHITECTURE.md, "Browser storage"). */
function persist(store, manifest) {
  const hubId = manifest.hub_id;
  return store.on((s, prev, changed) => {
    if (changed.has("location") && s.location) {
      storage.set(hubKey(hubId, "location"), s.location);
      storage.set(geoKey(manifest), s.location);
      // recent places, however the place changed (picker, map, a row's link): it first, then the one
      // left, then the rest; distinct; four (the same rule as LocationPicker's nextRecent)
      const pKey = hubKey(hubId, "places");
      const places = storage.get(pKey) ?? (hubId ? [] : storage.get("viz.places", []));
      storage.set(pKey, [...new Set([s.location, prev.location, ...(Array.isArray(places) ? places : [])].filter((x) => typeof x === "string" && x))].slice(0, 4));
    }
    if (changed.has("sel")) storage.set(hubKey(hubId, "selection"), { selected: s.sel.selected, charted: chartedBySlot(s.sel), showAll: s.sel.showAll, baseline: s.sel.baseline });
    if (changed.has("levels")) storage.set("viz.levels", s.levels);
    if (changed.has("rulers")) storage.set("viz.rulers", s.rulers);
    if (changed.has("layers")) storage.set("viz.layers", s.layers);
    if (changed.has("theme")) storage.set("viz.theme", s.theme);
    if (changed.has("scores")) storage.set("viz.scores.cols", Array.isArray(s.scores?.cols) ? s.scores.cols : []);
  });
}

/* The manifest couldn't be loaded: one quiet line, and a way to try again. */
function unreachable() {
  document.querySelector(".app-progress")?.classList.add("is-done");
  const line = h("div", { class: "app-error", role: "alert" },
    h("span", null, "Can't reach viz · "),
    h("button", { type: "button", class: "c-link", onclick: () => { line.remove(); document.querySelector(".app-progress")?.classList.remove("is-done"); boot(); } }, "Retry"));
  root.append(line);
}

/* No local hub connected yet, or connected hub has no forecast rounds yet. */
async function renderWelcome(manifest) {
  const hubless = Boolean(manifest.empty);
  const localMode = (manifest.mode || "local") === "local";
  document.documentElement.dataset.theme = storedTheme();
  document.querySelector(".app-progress")?.classList.add("is-done");
  root.className = "app is-ready";

  const [{ glass }, { pill, icon }, { mountMore }, { openHubs, mountPublicHubs }, { createWebUploadCallbacks, loadWebStatus }, { renderWebUploadSection, isUploaderActive }] = await Promise.all([
    import("./ui/glass.js"),
    import("./ui/controls.js"),
    import("./features/More.js"),
    import("./features/Hubs.js"),
    import("./lib/webApi.js"),
    import("./features/WebUpload.js"),
  ]);

  const tr = h("div", { class: "c-zone", "data-zone": "tr" });
  const fixed = h("div", { class: "c-chrome app-fixed" }, h("div", { class: "c-zone", "data-zone": "tl" }), tr);
  const themeBtn = pill({ icon: icon.theme, ariaLabel: "Light or dark", className: "app-theme" });
  themeBtn.addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    document.documentElement.dataset.theme = next;
    storage.set("viz.theme", next);
  });
  tr.append(themeBtn);
  glass(themeBtn);
  const moreCtx = { manifest, hubless };
  mountMore(tr, moreCtx);

  const actionBtn = localMode
    ? h("button", {
      type: "button", class: "c-link mo-web-act",
      onclick: () => openHubs(actionBtn, { ...moreCtx, openBrowse: true }),
    }, hubless ? "Add local hub" : "Data sources")
    : null;

  const welcomeBits = [
    h("h1", { class: "app-welcome-title" }, hubless ? (localMode ? "Connect a hub" : "Welcome to viz") : (manifest.hub || "Connected hub")),
    h("p", { class: "app-welcome-sub" }, hubless
      ? (localMode
        ? "Open a local Hubverse folder or sync a public hub."
        : "Public hubs sync automatically in the background, or you can open a local Hubverse folder right here.")
      : "No forecast rounds found in this hub yet."),
  ];
  if (actionBtn) {
    welcomeBits.push(h("div", { class: "app-welcome-section" },
      hubless ? h("span", { class: "app-welcome-label" }, "Local hub") : null,
      h("div", { class: "app-welcome-actions" }, actionBtn),
      hubless ? h("code", { class: "app-welcome-cmd" }, "./run.sh --hub /path/to/hub") : null));
  }
  let onMounted = null;
  if (localMode) {
    const listHost = h("div", { class: "app-welcome-hubs" });
    welcomeBits.push(h("div", { class: "app-welcome-section" }, h("span", { class: "app-welcome-label" }, "Public hubs"), listHost));
    mountPublicHubs(listHost);
  } else {
    const uploadHost = h("div", { class: "app-welcome-section" });
    const pubHost = h("div", { class: "app-welcome-section" });
    welcomeBits.push(uploadHost, pubHost);

    let pollTimer = 0;
    let pollGen = 0; // the newest drawWebWelcome call; older ones stop after their await (one polling chain)
    let lastUploadSig = "";
    const statusSig = (ws) => JSON.stringify({
      auth: ws?.auth || null,
      limits: ws?.limits || null,
      owned: (ws?.workspaces?.all || []).map((w) => [w.id, w.state, w.bytes, w.tier]),
      models: (ws?.uploaded_models || []).map((m) => [m.hub_id, m.model_id, m.has_metadata]),
      pubSynced: (ws?.scheduler?.hubs || []).filter((x) => x.synced).map((x) => x.id),
      used: ws?.workspaces?.user_used_bytes || 0,
    });

    const mountUpload = (ws) => {
      const hubOptions = (ws?.scheduler?.hubs || [])
        .filter((x) => x.synced)
        .map((x) => ({ id: `remote_${x.id}`, label: x.label || x.id }));
      uploadHost.replaceChildren(
        h("span", { class: "app-welcome-label" }, "Your models & hubs"),
        renderWebUploadSection({
          webStatus: ws,
          currentHubId: manifest.hub_id || null,
          compact: true,
          hubOptions,
          ...createWebUploadCallbacks({
            currentHubId: manifest.hub_id || null,
            isWelcome: true,
            onStatusUpdated: async () => { lastUploadSig = ""; await drawWebWelcome(); },
            onRefresh: () => { lastUploadSig = ""; return drawWebWelcome(); },
          }),
        }),
      );
    };

    const drawWebWelcome = async () => {
      if (pollTimer) { clearTimeout(pollTimer); pollTimer = 0; }
      const gen = ++pollGen;
      if (!document.body.contains(uploadHost)) return;
      const ws = await loadWebStatus().catch(() => null);
      if (gen !== pollGen || !document.body.contains(uploadHost)) return;
      const sig = statusSig(ws);
      if (!uploadHost.children.length || (sig !== lastUploadSig && !isUploaderActive())) {
        lastUploadSig = sig;
        mountUpload(ws);
      }
      const autoSync = ws?.scheduler?.auto_sync !== false;
      const pubHubs = ws?.scheduler?.hubs || [];
      if (pubHubs.length) {
        pubHost.replaceChildren(
          h("span", { class: "app-welcome-label" }, "Public hubs"),
          h("div", { class: "app-welcome-hubs" }, ...pubHubs.map((x) => {
            const metaText = x.synced
              ? `${(x.models || 0).toLocaleString()} models ready`
              : x.syncing
                ? "Syncing public data…"
                : x.error
                  ? x.error
                  : autoSync ? "Queued for auto-sync" : "Not synced · auto-sync off";
            return h("div", { class: "app-welcome-hub", "data-hub": x.id },
              h("div", { class: "app-welcome-hub-text" },
                h("span", { class: "app-welcome-hub-name" }, x.label),
                h("span", { class: ["app-welcome-hub-meta", x.error && !x.synced && "is-error"] }, metaText)),
              x.synced
                ? h("button", { type: "button", class: "c-link mo-web-act", onclick: () => location.assign(`/next/?hub=${encodeURIComponent(`remote_${x.id}`)}`) }, "Open")
                : null);
          })),
        );
      }
      if ((ws?.scheduler?.running || (autoSync && pubHubs.some((x) => !x.synced && !x.error))) && document.body.contains(uploadHost)) {
        clearTimeout(pollTimer);
        pollTimer = setTimeout(drawWebWelcome, 3500);
      }
    };
    onMounted = drawWebWelcome;
  }
  const welcome = h("main", { class: "app-welcome" },
    h("div", { class: "app-welcome-card" }, ...welcomeBits),
    feedbackFooter("app-welcome-foot"));

  root.replaceChildren(welcome, fixed);
  onMounted?.();
}

function nearestWithin(iso, rounds, maxDays = 21) {
  const t = parseIso(iso);
  if (!Number.isFinite(t) || !rounds?.length) return null;
  let best = null, bd = Infinity;
  for (const r of rounds) {
    const d = Math.abs(r.t - t);
    if (d < bd) { bd = d; best = r.iso; }
  }
  return bd <= maxDays * DAY ? best : null;
}

function applySingleModelFocus(manifest, { model, target, date, sel, explicitDate = false }) {
  if (!model || !manifest.modelById.has(model)) return { sel, date };
  const mInfo = manifest.modelById.get(model);
  let nextDate = date;
  if (!explicitDate && mInfo?.last && (!nextDate || (mInfo.first && nextDate < mInfo.first) || nextDate > mInfo.last)) {
    nextDate = nearestWithin(mInfo.last, manifest.allRounds, 21) || nextDate;
  }
  const effBase = manifest.baselineFor?.(target, nextDate) ?? manifest.baseline;
  const nextSel = model === effBase ? setBaseline(sel, true) : chart(sel, model);
  return { sel: nextSel, date: nextDate };
}

function resolveMappedLocation(nextMan, catalog, prevHubId, prevLocId, explicitLoc, targetId = null, nextStored = null, prevCanonicalId = null) {
  return mapPlaceLocation(nextMan, catalog, prevHubId, prevLocId, {
    explicitLoc,
    targetId,
    nextStoredLocation: nextStored?.location ?? null,
    geoLoc: storage.get(geoKey(nextMan)),
    defaultLocation: defaults(nextMan).location,
    prevCanonicalId,
  });
}

function stripAppQueryParams(oldMan) {
  const dimKeys = new Set();
  for (const t of oldMan?.targets || []) for (const s of targetDimSpecs(t)) dimKeys.add(`dim_${s.name}`);
  const cur = new URLSearchParams(location.search);
  const keep = new URLSearchParams();
  for (const [k, v] of cur) if (!KEYS.includes(k) && k !== "model" && !dimKeys.has(k)) keep.append(k, v);
  const qs = keep.toString();
  history.replaceState(history.state, "", `${location.pathname}${qs ? `?${qs}` : ""}${location.hash}`);
}

let activeUnmount = null;
let switchSeq = 0;

function mountContext(manifest, { catalog = null, stateOverride = null, initialUrl = null } = {}) {
  const fromUrl = initialUrl ? initialUrl : {};
  const { selFlags, ...url } = fromUrl;
  const stored = fromStorage(manifest);
  const def = defaults(manifest);
  const resolvedTarget = stateOverride?.target ?? url.target ?? def.target;
  const initDims = defaultDims(manifest, resolvedTarget);
  const mergedScores = (stored.scores || url.scores || stateOverride?.scores)
    ? { sort: "rel", rev: false, cols: [], open: [], ...(stored.scores || {}), ...(url.scores || {}), ...(stateOverride?.scores || {}) }
    : undefined;
  const state = {
    ...(manifest.hub_id ? { hub: manifest.hub_id } : {}),
    ...def,
    outcome: true,
    trajectories: false,
    theme: storedTheme(),
    ...stored,
    ...url,
    ...(stateOverride || {}),
    ...(mergedScores ? { scores: mergedScores } : {}),
    dims: { ...initDims, ...(url.dims || {}), ...(stateOverride?.dims || {}) },
  };
  if (selFlags && !stateOverride?.sel) {
    if (selFlags.showAll !== undefined) state.sel = setShowAll(state.sel, selFlags.showAll);
    if (selFlags.baseline !== undefined) state.sel = setBaseline(state.sel, selFlags.baseline);
  }
  if (!url.date && !stateOverride?.date) state.date = defaultDate(manifest, state.sel);
  const initBase = manifest.baselineFor?.(state.target, state.date) ?? manifest.baseline;
  if (state.focus && !isCharted(state.sel, state.focus) && !(state.focus === initBase && state.sel.baseline)) state.focus = null;
  if (state.scores) state.scores = sanitizeScoresForTarget(state.scores, manifest, state.target);

  const store = createStore(state);
  const ctx = {
    manifest,
    store,
    chart: null,
    catalog,
    async reloadCatalog() {
      invalidateCatalog();
      const nextCat = await loadCatalog(true).catch(() => null);
      if (nextCat) ctx.catalog = nextCat;
      return nextCat;
    },
    async switchContext({ hub = null, target = null, location: nextLoc = null, date = null, model = null, dims = null, keepGlobe = false, forceReload = false } = {}) {
      const targetHub = hub || manifest.hub_id;
      if (!forceReload && targetHub === manifest.hub_id) {
        const cur = store.get();
        const patch = {};
        const nextT = (target && manifest.targetById.has(target) && target !== cur.target) ? target : null;
        if (nextT) {
          patch.target = nextT;
          patch.dims = { ...defaultDims(manifest, nextT), ...(dims || {}) };
          if (cur.scores) patch.scores = sanitizeScoresForTarget(cur.scores, manifest, nextT);
          const nextTMeta = manifest.targetById.get(nextT);
          const checkLoc = (nextLoc && manifest.locationById.has(nextLoc)) ? nextLoc : cur.location;
          if (Array.isArray(nextTMeta?.locations) && nextTMeta.locations.length && !nextTMeta.locations.includes(checkLoc)) {
            const mapped = resolveMappedLocation(manifest, ctx.catalog, manifest.hub_id, checkLoc, null, nextT, stored);
            if (mapped && mapped !== cur.location) patch.location = mapped;
          }
          if (cur.scope?.baseline) {
            const bModel = manifest.modelById.get(cur.scope.baseline);
            if (!bModel || (bModel.targets?.length && !bModel.targets.includes(nextT))) {
              patch.scope = { ...(cur.scope || {}), baseline: manifest.baselineFor?.(nextT, cur.date) ?? manifest.baseline ?? null };
            }
          }
        } else if (dims) {
          patch.dims = { ...(cur.dims || {}), ...dims };
        }
        if (nextLoc && manifest.locationById.has(nextLoc) && nextLoc !== cur.location && !patch.location) {
          const effT = nextT || cur.target;
          const effTMeta = manifest.targetById.get(effT);
          if (!effTMeta?.locations?.length || effTMeta.locations.includes(nextLoc)) {
            patch.location = nextLoc;
          } else {
            const mapped = resolveMappedLocation(manifest, ctx.catalog, manifest.hub_id, nextLoc, null, effT, stored);
            if (mapped && mapped !== cur.location) patch.location = mapped;
          }
        }
        if (date) {
          const snapped = nearestWithin(date, manifest.allRounds, 21);
          if (snapped) patch.date = snapped;
        }
        if (model && manifest.modelById.has(model)) {
          const effT = nextT || cur.target;
          const focused = applySingleModelFocus(manifest, {
            model,
            target: effT,
            date: patch.date || cur.date,
            sel: cur.sel,
            explicitDate: Boolean(date),
          });
          if (focused.date && focused.date !== (patch.date || cur.date)) patch.date = focused.date;
          if (focused.sel !== cur.sel) patch.sel = focused.sel;
        }
        if (Object.keys(patch).length) store.set(patch);
        return;
      }

      const seq = ++switchSeq;
      activeLayer()?.close(false);
      const prev = store.get();
      if (forceReload) clearAllCaches();

      const prog = document.querySelector(".app-progress") || document.body.appendChild(h("div", { class: "app-progress", role: "progressbar", "aria-label": "Loading" }));
      prog.classList.remove("is-done");
      let nextMan, nextCat;
      try {
        [nextMan, nextCat] = await Promise.all([
          loadManifest(targetHub),
          forceReload ? loadCatalog(true).catch(() => ctx.catalog) : Promise.resolve(ctx.catalog),
        ]);
      } catch (err) {
        prog.classList.add("is-done");
        throw err;
      }
      if (seq !== switchSeq) return;
      activeLayer()?.close(false);
      setActiveHub(targetHub);

      const nextDef = defaults(nextMan);
      let resolvedT = (target && nextMan.targetById.has(target)) ? target : null;
      if (!resolvedT) {
        const catTargets = (nextCat || ctx.catalog)?.targets || [];
        const curConcept = catTargets.find((t) => (t.hub_id === manifest.hub_id || !manifest.hub_id) && t.target_id === prev.target)?.concept_id;
        if (curConcept) {
          const match = catTargets.find((t) => (t.hub_id === targetHub || t.hub_id === nextMan.hub_id) && t.concept_id === curConcept && nextMan.targetById.has(t.target_id));
          if (match) resolvedT = match.target_id;
        }
      }
      if (!resolvedT) resolvedT = nextDef.target;
      if (prev.location && manifest.locationById.has(prev.location)) storage.set(geoKey(manifest), prev.location);
      const nextStored = fromStorage(nextMan);
      const prevCanonicalId = prev.location ? (manifest.locationById.get(prev.location)?.canonical_id || null) : null;
      const resolvedLoc = resolveMappedLocation(nextMan, nextCat, manifest.hub_id, prev.location, nextLoc, resolvedT, nextStored, prevCanonicalId);
      let nextSel = nextStored.sel || nextDef.sel;
      let resolvedDate = (date && nearestWithin(date, nextMan.allRounds, 21))
        || nearestWithin(prev.date, nextMan.allRounds, 21)
        || defaultDate(nextMan, nextSel);
      if (model && nextMan.modelById.has(model)) {
        const focused = applySingleModelFocus(nextMan, {
          model,
          target: resolvedT,
          date: resolvedDate,
          sel: nextSel,
          explicitDate: Boolean(date),
        });
        resolvedDate = focused.date;
        nextSel = focused.sel;
      }

      if (keepGlobe && window.location.hash !== "#globe") {
        history.replaceState(history.state, "", `${window.location.pathname}${window.location.search}#globe`);
      } else if (!keepGlobe && window.location.hash === "#globe") {
        history.replaceState(history.state, "", `${window.location.pathname}${window.location.search}`);
      }
      activeUnmount?.({ flush: false });
      stripAppQueryParams(manifest);

      mountContext(nextMan, {
        catalog: nextCat,
        stateOverride: {
          hub: nextMan.hub_id || targetHub,
          target: resolvedT,
          location: resolvedLoc,
          date: resolvedDate,
          sel: nextSel,
          dims: { ...defaultDims(nextMan, resolvedT), ...(dims || {}) },
          levels: prev.levels,
          rulers: prev.rulers,
          layers: prev.layers,
          scores: sanitizeScoresForTarget(prev.scores, nextMan, resolvedT),
          theme: prev.theme,
          outcome: prev.outcome,
        },
      });
    },
  };

  const landingSearch = location.search;
  const landingHash = location.hash;
  setHubsContext(ctx);
  liveCtx = ctx;
  const shell = mountShell(root, ctx, { pickLocation: state.location == null });
  const stopUrl = syncUrl(store, manifest);
  const stopPersist = persist(store, manifest);
  let onboard = null;
  if (!stateOverride && manifest.mode === "web" && !storage.get("viz.onboarded") && !landingSearch && !landingHash) {
    import("./features/Onboarding.js")
      .then((m) => {
        if (liveCtx === ctx && m.shouldShowOnboarding(manifest, { seen: !!storage.get(m.ONBOARD_KEY), search: landingSearch, hash: landingHash })) {
          onboard = m.openOnboarding(ctx);
        }
      })
      .catch(() => {});
  }
  activeUnmount = ({ flush = true } = {}) => {
    onboard?.close?.(false);
    onboard = null;
    stopUrl({ flush });
    stopPersist();
    shell.destroy();
    activeUnmount = null;
    if (liveCtx === ctx) liveCtx = null;
  };
  window.__viz = { store, manifest, chart: ctx.chart, get nav() { return ctx.chart.nav; }, idle: () => ctx.chart.idle() };
}

async function boot() {
  const catalogP = loadCatalog().catch(() => null);
  let manifest;
  let deadHub = null; // a ?hub= that couldn't be opened, so another hub (or the welcome screen) is shown
  try {
    manifest = await loadManifest();
  } catch (err) {
    if ((err?.status === 404 || err?.status === 403) && getActiveHub()) {
      deadHub = getActiveHub();
      setActiveHub(null);
      const q = new URLSearchParams(location.search);
      q.delete("hub");
      const next = q.toString();
      history.replaceState(history.state, "", `${location.pathname}${next ? `?${next}` : ""}${location.hash}`);
      try {
        manifest = await loadManifest();
      } catch {
        unreachable();
        return;
      }
    } else {
      unreachable();
      return;
    }
  }

  const catalog = await catalogP;
  if (manifest.empty && !getActiveHub() && catalog?.hubs?.length) {
    setActiveHub(catalog.hubs[0].id);
    try {
      manifest = await loadManifest(catalog.hubs[0].id);
    } catch { /* fallback to welcome below */ }
  }

  // a private hub's expiry has its own message (onHubGone above); any other dead link says where it landed
  if (deadHub && !isPrivateHubId(deadHub)) {
    const where = manifest.empty || !manifest.allRounds.length ? "the start page" : (manifest.hub || "another hub");
    import("./ui/controls.js").then(({ toast }) => toast(`Hub “${deadHub}” isn’t available here · showing ${where}`, { tone: "info", duration: 8000 }));
  }

  if (manifest.empty || !manifest.allRounds.length) {
    await renderWelcome(manifest);
    return;
  }

  const initialSearch = await expandSearch(location.search);
  const initialUrl = parseUrl(initialSearch, manifest);
  const qParams = new URLSearchParams(initialSearch);
  const urlModelsRaw = qParams.get("models");
  const urlModelsList = (urlModelsRaw || "").split(",").map((x) => x.trim()).filter(Boolean);
  const missingSynth = urlModelsList.filter((id) => id.startsWith("synth_") && !manifest.modelById.has(id));
  if (missingSynth.length && urlModelsRaw?.trim() !== "none" && initialUrl.sel?.selected?.length === 0) {
    delete initialUrl.sel;
  }
  const urlSingleModel = qParams.get("model");
  if (urlSingleModel && manifest.modelById.has(urlSingleModel) && !initialUrl.sel) {
    const storedSel = fromStorage(manifest).sel || defaults(manifest).sel;
    const d0 = initialUrl.date || defaultDate(manifest, storedSel);
    const focused = applySingleModelFocus(manifest, {
      model: urlSingleModel,
      target: initialUrl.target || defaults(manifest).target,
      date: d0,
      sel: storedSel,
      explicitDate: Boolean(initialUrl.date),
    });
    initialUrl.sel = focused.sel;
    if (!initialUrl.date && focused.date && focused.date !== d0) initialUrl.date = focused.date;
  }
  mountContext(manifest, { catalog, initialUrl });

  if (missingSynth.length) {
    import("./ui/controls.js").then(({ toast }) => toast("This link included a temporary ensemble that isn't in your session", { tone: "info", duration: 10000 }));
  }

  // a link that names models from a live hub that isn't synced here: say so, with a way to sync it
  {
    const named = urlModelsList;
    const missing = named.filter((id) => /^[a-z][a-z0-9_]*:/.test(id) && !id.startsWith("local:") && !manifest.modelById.has(id));
    if (missing.length && manifest.mode !== "web") {
      const hubId = missing[0].split(":")[0], hub = (manifest.hubs || []).find((x) => x.id === hubId);
      const label = hub?.label || hubId, n = missing.length;
      import("./ui/controls.js").then(({ toast }) => toast(`This link includes ${n} ${label} model${n === 1 ? "" : "s"} not synced here`, {
        tone: "info", duration: 12000,
        action: hub ? { label: "Sync…", onClick: () => import("./features/Hubs.js").then((m) => m.openHubs(document.querySelector(".app-more") || document.body, { manifest })) } : null,
      }));
    }
  }
  // after Refresh data found new files and reloaded: say so once, on the fresh page
  try {
    const n = sessionStorage.getItem("viz.refreshed");
    if (n !== null) {
      sessionStorage.removeItem("viz.refreshed");
      import("./ui/controls.js").then(({ toast }) => toast(n ? `Data refreshed · ${n} models` : "Data refreshed"));
    }
  } catch {}
}

boot();

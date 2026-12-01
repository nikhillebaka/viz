/* Hosted web-mode uploader UI section and re-exports of pure/transport upload helpers. */
import { h, safeHref } from "../lib/dom.js";
import {
  DEFAULT_LIMITS,
  MAX_METADATA_FILE_BYTES,
  MODEL_ID_RE,
  VZB1_MAGIC,
  buildVzb1Bytes,
  classifyDroppedSelection,
  extOf,
  fmtBytesShort,
  inferModelName,
  isAllowedHubversePath,
  isAllowedModelForecastFile,
  isAllowedModelMetadataFile,
  isAllowedModelUploadFile,
  normalizeModelSelection,
  normalizeSelectedFiles,
  packSummaryForUpload,
  validateFolderSelection,
  validateModelSelection,
  vzb1FramingBytes,
} from "./upload/bundle.js";
import { uploadHubBundle, uploadSingleModel } from "./upload/transport.js";
import { collectDroppedFiles } from "./upload/drop.js";

export {
  VZB1_MAGIC,
  MAX_METADATA_FILE_BYTES,
  MODEL_ID_RE,
  isAllowedHubversePath,
  normalizeSelectedFiles,
  isAllowedModelForecastFile,
  isAllowedModelMetadataFile,
  isAllowedModelUploadFile,
  classifyDroppedSelection,
  inferModelName,
  normalizeModelSelection,
  validateModelSelection,
  vzb1FramingBytes,
  validateFolderSelection,
  buildVzb1Bytes,
  packSummaryForUpload,
  uploadHubBundle,
  uploadSingleModel,
};

const fmtTtl = (sec) => {
  if (!Number.isFinite(sec)) return "";
  if (sec <= 60) return "< 1 min left";
  const m = Math.ceil(sec / 60);
  if (m < 60) return `${m} min left`;
  const h = Math.round(m / 60);
  return `${h} h left`;
};

const fmtIdleDuration = (sec, unit) => {
  if (unit === "min") {
    const m = Math.max(1, Math.round((sec || 1800) / 60));
    return `${m} minute${m === 1 ? "" : "s"}`;
  }
  const h = Math.max(1, Math.round((sec || 86400) / 3600));
  return `${h} h`;
};

/* ---------- On-theme UI Section ---------- */

const upload = {
  phase: "",
  pct: 0,
  ctrl: null,
  sent: false,
  scanning: false,
  note: "",
  noteIsError: false,
  suggestedHub: null,
  tab: "",
  tier: "",
};
const modelDraft = {
  selection: null,
  modelName: "",
  hubId: "",
};
const views = new Set();
let pickerOpen = false;
let pickerTimer = 0;

/** @returns {boolean} an upload is being scanned, packed or sent */
export const isUploadBusy = () => Boolean(upload.phase || upload.scanning);

/** @returns {boolean} an upload is busy, a single model is staged, or a native picker dialog is open */
export const isUploaderActive = () => Boolean(upload.phase || upload.scanning || modelDraft.selection || pickerOpen);

function liveViews() {
  const all = [...views], newest = all.at(-1);
  for (const v of all) if (v !== newest && !v.root.isConnected) views.delete(v);
  return [...views];
}

function setNote(text, isError = false, suggestedHub = null) {
  upload.note = text;
  upload.noteIsError = isError;
  upload.suggestedHub = suggestedHub;
}

function redrawAll() {
  for (const v of liveViews()) v.draw();
}

function showProgress() {
  for (const v of liveViews()) {
    const textEl = v.root.querySelector(".mo-progress-text");
    const barEl = v.root.querySelector(".mo-bar > i");
    if (!textEl || !barEl) { v.draw(); continue; }
    textEl.textContent = upload.phase;
    barEl.style.width = `${Math.round(Math.min(100, Math.max(0, upload.pct * 100)))}%`;
  }
}

function outcomeView(starter) {
  const live = liveViews().filter((v) => v.root.isConnected);
  return live.at(-1) || starter;
}

function resetUpload() {
  upload.phase = "";
  upload.pct = 0;
  upload.ctrl = null;
  upload.sent = false;
}

/**
 * Render the web-mode SSO account bar (when enabled), private uploaded hubs & single models,
 * and unified uploader (Single model | Whole hub).
 */
export function renderWebUploadSection(ctx) {
  const {
    webStatus,
    currentHubId = null,
    compact = false,
    initialTab = null,
    hubOptions = [],
    existingModelsByHub = {},
    onOpenHub,
    onDeleteHub,
    onDeleteModel,
    onOpenModel,
  } = ctx;

  const auth = webStatus?.auth || {};
  const limits = { user_cold_after_seconds: 86400, ...DEFAULT_LIMITS, ...(webStatus?.limits || {}) };
  const workspaces = webStatus?.workspaces || { all: [], user_used_bytes: 0, user_quota_bytes: 0 };
  const owned = workspaces.all || [];
  const uploadedModels = webStatus?.uploaded_models || [];
  const ephemMin = Math.max(1, Math.round((limits.ephem_ttl_seconds || 1800) / 60));
  const coldHours = Math.max(1, Math.round((limits.user_cold_after_seconds || 86400) / 3600));
  const maxCompText = fmtBytesShort(limits.max_compressed_bytes);

  const allHubChoices = [];
  const seenHubIds = new Set();
  for (const opt of hubOptions || []) {
    if (opt?.id && !seenHubIds.has(opt.id)) {
      seenHubIds.add(opt.id);
      allHubChoices.push({ id: opt.id, label: opt.label || opt.id });
    }
  }
  for (const w of owned) {
    if (w?.id && !seenHubIds.has(w.id)) {
      seenHubIds.add(w.id);
      allHubChoices.push({ id: w.id, label: w.label || w.id });
    }
  }

  if (initialTab === "model" || initialTab === "hub") {
    upload.tab = initialTab;
  } else if (!upload.tab) {
    upload.tab = allHubChoices.length > 0 ? "model" : "hub";
  }
  if (upload.tab === "model" && !allHubChoices.length && !modelDraft.selection) {
    upload.tab = "hub";
  }

  if (!modelDraft.hubId || !allHubChoices.some((hOpt) => hOpt.id === modelDraft.hubId)) {
    modelDraft.hubId = (currentHubId && allHubChoices.some((hOpt) => hOpt.id === currentHubId))
      ? currentHubId
      : (allHubChoices[0]?.id || "");
  }

  if (!auth.authenticated) {
    upload.tier = "ephem";
  } else if (upload.tier !== "persistent" && upload.tier !== "ephem") {
    upload.tier = "persistent";
  }
  const activeTier = () => (auth.authenticated && upload.tier === "persistent" ? "persistent" : "ephem");
  const armed = new Set();

  const root = h("div", { class: "mo-upload-wrap" });
  const contentRoot = h("div");
  const view = { root, draw: () => {}, ctx };

  const curChoices = allHubChoices;
  const canSingleModel = curChoices.length > 0;

  const usageFor = (t) => {
    const all = workspaces.all || [];
    const ofTier = (key, name) => (Array.isArray(workspaces[key]) ? workspaces[key] : all.filter((w) => w.tier === name));
    return {
      ownedCount: (t === "persistent" ? ofTier("persistent", "persistent") : ofTier("ephemeral", "ephem")).length,
      ownedModelCount: uploadedModels.filter((m) => (t === "persistent" ? m.tier === "persistent" : m.tier !== "persistent")).length,
      usedBytes: workspaces.user_used_bytes,
      quotaBytes: workspaces.user_quota_bytes ?? webStatus?.limits?.user_quota_bytes,
    };
  };

  const armRemove = (key, fn) => async () => {
    if (!armed.has(key)) {
      armed.add(key);
      draw();
      setTimeout(() => { if (armed.delete(key)) draw(); }, 3500);
      return;
    }
    armed.delete(key);
    try {
      await fn();
    } catch (err) {
      setNote(err?.message || "Could not remove item.", true);
      redrawAll();
    }
  };

  const attachMetadataDraft = (file) => {
    if (!file || !modelDraft.selection) return false;
    if (!isAllowedModelMetadataFile(file.name)) {
      setNote("Metadata file must end in .yml or .yaml.", true);
      redrawAll();
      return false;
    }
    const ext = extOf(file.name) === ".yaml" ? ".yaml" : ".yml";
    const prevMetaSize = modelDraft.selection.metadataFile?.size || 0;
    modelDraft.selection = {
      ...modelDraft.selection,
      metadataFile: { relPath: `metadata${ext}`, file, name: file.name, size: file.size },
      totalBytes: Math.max(0, modelDraft.selection.totalBytes - prevMetaSize + file.size),
    };
    setNote("");
    redrawAll();
    return true;
  };

  const hubFolderInput = h("input", { type: "file", webkitdirectory: "", multiple: true, hidden: true });
  const modelFilesInput = h("input", { type: "file", multiple: true, accept: ".parquet,.csv,.gz,.csv.gz,.yml,.yaml", hidden: true });
  const modelFolderInput = h("input", { type: "file", webkitdirectory: "", multiple: true, hidden: true });
  const metaFileInput = h("input", { type: "file", accept: ".yml,.yaml", hidden: true });
  const supportsFolderPicker = typeof HTMLInputElement !== "undefined" && "webkitdirectory" in hubFolderInput;
  root.append(h("div", { hidden: true }, hubFolderInput, modelFilesInput, modelFolderInput, metaFileInput), contentRoot);

  const clearPickerOpen = () => {
    clearTimeout(pickerTimer);
    pickerOpen = false;
  };
  const openNativePicker = (inputEl) => {
    pickerOpen = true;
    clearTimeout(pickerTimer);
    if (typeof window !== "undefined") {
      window.addEventListener("focus", () => {
        clearTimeout(pickerTimer);
        pickerTimer = setTimeout(() => { pickerOpen = false; }, 400);
      }, { once: true });
    }
    inputEl.click();
  };

  const beginUpload = (pct, label = "Scanning files…") => {
    if (upload.phase) return false;
    setNote("");
    upload.ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    upload.sent = false;
    upload.phase = label;
    upload.pct = pct;
    redrawAll();
    return true;
  };

  const endCancelled = (text = "Upload cancelled.", isError = false, suggestedHub = null) => {
    resetUpload();
    setNote(text, isError, suggestedHub);
    redrawAll();
  };

  const finishHubEntries = async (entries) => {
    const uploadTier = activeTier();
    try {
      const summary = normalizeSelectedFiles(entries);
      const usage = usageFor(uploadTier);
      const pre = validateFolderSelection(summary, limits, { ...usage, tier: uploadTier });
      if (pre.ok && pre.warning) {
        setNote(pre.warning);
        redrawAll();
      }
      const res = await uploadHubBundle(summary, {
        tier: uploadTier,
        limits,
        usage,
        signal: upload.ctrl?.signal,
        onBodySent: () => { upload.sent = true; redrawAll(); },
        onPhase: (phase, pct) => {
          upload.phase = phase;
          upload.pct = pct ?? 0.5;
          showProgress();
        },
      });
      resetUpload();
      setNote("");
      const target = outcomeView(view);
      await target.ctx.onUploaded?.(res, { detached: !target.root.isConnected });
    } catch (err) {
      const aborted = err?.name === "AbortError";
      endCancelled(aborted ? "Upload cancelled." : (err?.message || "Could not upload Hubverse folder."), !aborted);
      if (aborted) await outcomeView(view).ctx.onCancelled?.();
    }
  };

  const stageModelEntries = (entries) => {
    const sel = normalizeModelSelection(entries);
    if (!sel.valid) {
      setNote(sel.error || "Could not read selected model files.", true);
      redrawAll();
      return;
    }
    upload.tab = "model";
    modelDraft.selection = sel;
    modelDraft.modelName = sel.inferredName || "my-model";
    if (!modelDraft.hubId && curChoices.length) {
      modelDraft.hubId = (currentHubId && curChoices.some((hOpt) => hOpt.id === currentHubId))
        ? currentHubId
        : curChoices[0].id;
    }
    setNote("");
    redrawAll();
  };

  const submitStagedModel = async (overrideHubId = null) => {
    if (!modelDraft.selection) return;
    const targetHub = overrideHubId || modelDraft.hubId || curChoices[0]?.id || "";
    if (overrideHubId) modelDraft.hubId = overrideHubId;
    if (!beginUpload(0.08, "Preparing model upload…")) return;
    const uploadTier = activeTier();
    try {
      const res = await uploadSingleModel(modelDraft.selection, {
        hubId: targetHub,
        modelName: modelDraft.modelName,
        tier: uploadTier,
        existingModels: existingModelsByHub[targetHub] || [],
        uploadedModels,
        limits,
        usage: usageFor(uploadTier),
        signal: upload.ctrl?.signal,
        onBodySent: () => { upload.sent = true; redrawAll(); },
        onPhase: (phase, pct) => {
          upload.phase = phase;
          upload.pct = pct ?? 0.5;
          showProgress();
        },
      });
      modelDraft.selection = null;
      modelDraft.modelName = "";
      resetUpload();
      setNote("");
      const target = outcomeView(view);
      await target.ctx.onModelUploaded?.(res, { detached: !target.root.isConnected });
    } catch (err) {
      const aborted = err?.name === "AbortError";
      endCancelled(
        aborted ? "Upload cancelled." : (err?.message || "Could not upload model."),
        !aborted,
        err?.suggestedHub || null,
      );
      if (aborted) await outcomeView(view).ctx.onCancelled?.();
    }
  };

  const handleHubEntries = async (entries) => {
    if (!beginUpload(0.05, "Scanning folder…")) return;
    await finishHubEntries(entries);
  };

  for (const inp of [hubFolderInput, modelFilesInput, modelFolderInput, metaFileInput]) {
    inp.addEventListener("cancel", clearPickerOpen);
  }
  hubFolderInput.addEventListener("change", () => {
    clearPickerOpen();
    const files = [...(hubFolderInput.files || [])];
    hubFolderInput.value = "";
    if (!files.length) return;
    if (classifyDroppedSelection(files) === "model") {
      stageModelEntries(files);
    } else {
      upload.tab = "hub";
      handleHubEntries(files);
    }
  });
  modelFilesInput.addEventListener("change", () => {
    clearPickerOpen();
    const files = [...(modelFilesInput.files || [])];
    modelFilesInput.value = "";
    if (files.length) stageModelEntries(files);
  });
  modelFolderInput.addEventListener("change", () => {
    clearPickerOpen();
    const files = [...(modelFolderInput.files || [])];
    modelFolderInput.value = "";
    if (!files.length) return;
    if (classifyDroppedSelection(files) === "hub" && normalizeSelectedFiles(files).valid) {
      upload.tab = "hub";
      handleHubEntries(files);
    } else {
      stageModelEntries(files);
    }
  });
  metaFileInput.addEventListener("change", () => {
    clearPickerOpen();
    const f = metaFileInput.files?.[0];
    metaFileInput.value = "";
    if (f) attachMetadataDraft(f);
  });

  const draw = () => {
    const busyPhase = upload.phase;
    const pieces = [];
    const curTab = (upload.tab === "model" && canSingleModel) ? "model" : (upload.tab === "hub" ? "hub" : (canSingleModel ? "model" : "hub"));
    const curTier = activeTier();

    // 1. Optional SSO account row
    if (auth.enabled) {
      const accountText = auth.authenticated
        ? `Signed in as ${auth.email || auth.display_name}`
        : "Sign in to keep uploads across sessions";
      const logoutHref = safeHref(auth.logout_url, { allowRelative: true });
      const loginHref = safeHref(auth.login_url, { allowRelative: true });
      const accountAct = auth.authenticated
        ? (logoutHref === "/auth/logout"
          ? h("form", { method: "POST", action: "/auth/logout", style: { display: "inline", margin: 0 } },
            h("button", { type: "submit", class: "c-link mo-web-act" }, "Sign out"))
          : (logoutHref ? h("a", { class: "c-link mo-web-act", href: logoutHref }, "Sign out") : null))
        : (loginHref ? h("a", { class: "c-link mo-web-act", href: loginHref }, auth.login_label || "Sign in") : null);
      pieces.push(h("div", { class: "mo-auth" },
        h("div", { class: "mo-auth-text" },
          h("span", { class: "mo-auth-main" }, accountText),
          auth.authenticated && limits.user_quota_bytes
            ? h("span", { class: "mo-auth-sub" }, `${fmtBytesShort(workspaces.user_used_bytes || 0)} of ${fmtBytesShort(limits.user_quota_bytes)} used · archived after ${fmtIdleDuration(limits.user_cold_after_seconds, "hr")} idle`)
            : null),
        accountAct));
    }

    // 2. Owned single models & uploaded hubs
    const totalOwned = owned.length + uploadedModels.length;
    if (!compact) {
      pieces.push(h("div", { class: "c-section" },
        h("span", { class: "c-section-title" },
          h("span", null, "Your uploads"),
          totalOwned ? h("span", { class: "c-section-count" }, `${totalOwned}`) : null)));
    }

    for (const um of uploadedModels) {
      const key = `model::${um.hub_id}::${um.model_id}`;
      const isArmed = armed.has(key);
      const stateText = um.tier === "persistent" ? "Saved" : "Private";
      const meta = [
        um.hub_label || um.hub_id,
        `${(um.rounds || 0).toLocaleString()} round${um.rounds === 1 ? "" : "s"}`,
        fmtBytesShort(um.bytes || 0),
        um.has_metadata ? null : "no metadata",
        um.tier === "ephem" && um.ttl_seconds_remaining != null ? fmtTtl(um.ttl_seconds_remaining) : null,
      ].filter(Boolean).join(" · ");

      pieces.push(h("div", { class: "mo-src mo-web-row", "data-uploaded-model": um.model_id },
        h("div", { class: "mo-web-main" },
          h("div", { class: "mo-src-head" },
            h("span", { class: "mo-src-name" }, um.model_id),
            h("span", { class: "mo-src-state" }, stateText)),
          h("div", { class: "mo-src-meta" }, meta)),
        h("div", { class: "mo-web-acts" },
          onOpenModel
            ? h("button", {
              type: "button", class: "c-link mo-web-act",
              disabled: Boolean(busyPhase),
              onclick: () => onOpenModel?.(um),
            }, "Open")
            : null,
          h("button", {
            type: "button",
            class: ["mo-text-remove", isArmed && "armed"],
            disabled: Boolean(busyPhase),
            onclick: armRemove(key, () => onDeleteModel?.(um)),
          }, isArmed ? "Delete?" : "Remove"))));
    }

    for (const w of owned) {
      const isActive = currentHubId && w.id === currentHubId;
      const isArmed = armed.has(w.id);
      const isCold = w.state === "cold";
      const stateText = isActive ? "Active" : isCold ? "Archived" : w.tier === "persistent" ? "Saved" : "Private";
      const stateCls = isActive ? "is-live" : "";
      const meta = [
        `${(w.model_count || 0).toLocaleString()} model${w.model_count === 1 ? "" : "s"}`,
        `${(w.targets_count || 0).toLocaleString()} target${w.targets_count === 1 ? "" : "s"}`,
        fmtBytesShort(w.bytes || 0),
        w.tier === "ephem" && w.ttl_seconds_remaining != null ? fmtTtl(w.ttl_seconds_remaining) : (isCold ? "wakes on open" : "saved"),
      ].filter(Boolean).join(" · ");

      pieces.push(h("div", { class: "mo-src mo-web-row", "data-uploaded-hub": w.id },
        h("div", { class: "mo-web-main" },
          h("div", { class: "mo-src-head" },
            h("span", { class: "mo-src-name" }, w.label),
            h("span", { class: ["mo-src-state", stateCls] }, stateText)),
          h("div", { class: "mo-src-meta" }, meta)),
        h("div", { class: "mo-web-acts" },
          !isActive
            ? h("button", {
              type: "button", class: "c-link mo-web-act",
              disabled: Boolean(busyPhase),
              onclick: () => onOpenHub?.(w.id),
            }, isCold ? "Wake" : "Open")
            : null,
          h("button", {
            type: "button",
            class: ["mo-text-remove", isArmed && "armed"],
            disabled: Boolean(busyPhase),
            onclick: armRemove(w.id, () => onDeleteHub?.(w.id)),
          }, isArmed ? "Delete?" : "Remove"))));
    }

    const tierToggle = auth.authenticated
      ? h("div", { class: "mo-tier-tabs", role: "group", "aria-label": "Storage option" },
        h("button", {
          type: "button",
          class: "mo-tier-tab",
          "aria-pressed": String(curTier === "persistent"),
          disabled: Boolean(busyPhase),
          onclick: () => { upload.tier = "persistent"; draw(); },
        }, "Save to account"),
        h("button", {
          type: "button",
          class: "mo-tier-tab",
          "aria-pressed": String(curTier === "ephem"),
          disabled: Boolean(busyPhase),
          onclick: () => { upload.tier = "ephem"; draw(); },
        }, `${ephemMin}-min private`))
      : null;

    const modeTabs = canSingleModel
      ? h("div", { class: "mo-tier-tabs", role: "tablist", "aria-label": "Upload type" },
        h("button", {
          type: "button",
          role: "tab",
          class: "mo-tier-tab",
          "aria-selected": String(curTab === "model"),
          "aria-pressed": String(curTab === "model"),
          disabled: Boolean(busyPhase),
          onclick: () => { upload.tab = "model"; setNote(""); draw(); },
        }, "Single model"),
        h("button", {
          type: "button",
          role: "tab",
          class: "mo-tier-tab",
          "aria-selected": String(curTab === "hub"),
          "aria-pressed": String(curTab === "hub"),
          disabled: Boolean(busyPhase),
          onclick: () => { upload.tab = "hub"; setNote(""); draw(); },
        }, "Whole hub"))
      : null;

    const zoneChildren = [modeTabs].filter(Boolean);

    if (curTab === "model") {
      if (!modelDraft.selection) {
        zoneChildren.push(
          h("div", { class: "mo-upload-head" },
            h("span", { class: "mo-upload-title" }, "Upload a single model"),
            h("div", { class: "mo-upload-acts" },
              supportsFolderPicker
                ? h("button", {
                  type: "button",
                  class: "c-link mo-web-act",
                  disabled: Boolean(busyPhase),
                  onclick: () => openNativePicker(modelFolderInput),
                }, "Choose folder…")
                : null,
              h("button", {
                type: "button",
                class: "c-link mo-web-act",
                disabled: Boolean(busyPhase),
                onclick: () => openNativePicker(modelFilesInput),
              }, "Choose files…"))),
          h("span", { class: "mo-upload-sub" }, auth.authenticated
            ? `Drop forecast files (.parquet, .csv, .csv.gz) or a model folder, with optional .yml metadata (max ${maxCompText}).`
            : `Drop forecast files (.parquet, .csv, .csv.gz) or a model folder, with optional .yml metadata (max ${maxCompText}, expires after ${ephemMin} min idle).`),
          h("details", { class: "mo-upload-help" },
            h("summary", null, "What files are accepted?"),
            h("div", { class: "mo-upload-help-body" },
              h("p", null, "Forecast files (single round or multi-round) in ", h("code", null, ".parquet"), ", ", h("code", null, ".csv"), ", or ", h("code", null, ".csv.gz"), ". Include a ", h("code", null, "reference_date"), " column or ", h("code", null, "YYYY-MM-DD"), " in the filename or folder name."),
              h("p", null, "Model metadata (", h("code", null, ".yml"), ") is optional and can also be added later from the model’s details page."))));
      } else {
        const draftSel = modelDraft.selection;
        const validateDraft = () => validateModelSelection(draftSel, {
          modelName: modelDraft.modelName,
          existingModels: existingModelsByHub[modelDraft.hubId] || [],
          uploadedModels,
          hubId: modelDraft.hubId,
          limits,
          usage: { ...usageFor(curTier), tier: curTier },
        });
        let check = validateDraft();

        const nameInput = h("input", {
          type: "text",
          class: "mo-model-input",
          value: modelDraft.modelName,
          placeholder: "Team-Model",
          "aria-label": "Model name",
          disabled: Boolean(busyPhase),
        });
        const hubSelect = h("select", {
          class: "mo-model-select",
          "aria-label": "Target hub",
          disabled: Boolean(busyPhase),
        }, ...curChoices.map((opt) => h("option", { value: opt.id, selected: opt.id === modelDraft.hubId }, opt.label)));

        const nameFeedbackEl = h("div", { class: "mo-note is-error", "aria-live": "polite" });
        const submitBtn = h("button", {
          type: "button",
          class: "c-link mo-web-act",
          disabled: Boolean(busyPhase) || !check.ok,
          onclick: () => submitStagedModel(),
        }, "Add model");

        const syncDraftValidity = () => {
          check = validateDraft();
          submitBtn.disabled = Boolean(busyPhase) || !check.ok;
          if (!check.ok && check.error) {
            if (check.conflict && check.suggestedName) {
              nameFeedbackEl.replaceChildren(
                h("span", null, `Model “${modelDraft.modelName}” already exists here · `),
                h("button", {
                  type: "button",
                  class: "c-link",
                  onclick: () => {
                    modelDraft.modelName = check.suggestedName;
                    nameInput.value = check.suggestedName;
                    syncDraftValidity();
                  },
                }, `Use ${check.suggestedName}`));
            } else {
              nameFeedbackEl.textContent = check.error;
            }
          } else {
            nameFeedbackEl.replaceChildren();
          }
        };
        syncDraftValidity();

        nameInput.addEventListener("input", () => {
          modelDraft.modelName = nameInput.value;
          syncDraftValidity();
        });
        nameInput.addEventListener("keydown", (e) => {
          if (e.key === "Enter" && !submitBtn.disabled) {
            e.preventDefault();
            submitStagedModel();
          }
        });
        hubSelect.addEventListener("change", () => {
          modelDraft.hubId = hubSelect.value;
          setNote("", false, null);
          syncDraftValidity();
        });

        const metaRow = h("div", { class: "mo-model-meta" },
          draftSel.metadataFile
            ? h("span", { class: "mo-model-meta-name", title: draftSel.metadataFile.name }, `${draftSel.metadataFile.name} (${fmtBytesShort(draftSel.metadataFile.size)})`)
            : h("span", { class: "mo-model-meta-name mo-model-meta-none" }, "Optional — none attached (can add later)"),
          h("div", { class: "mo-upload-acts" },
            h("button", {
              type: "button",
              class: "mo-text-act",
              disabled: Boolean(busyPhase),
              onclick: () => openNativePicker(metaFileInput),
            }, draftSel.metadataFile ? "Replace…" : "Add .yml…"),
            draftSel.metadataFile
              ? h("button", {
                type: "button",
                class: "mo-text-remove",
                disabled: Boolean(busyPhase),
                onclick: () => {
                  const rmSize = draftSel.metadataFile?.size || 0;
                  modelDraft.selection = {
                    ...draftSel,
                    metadataFile: null,
                    totalBytes: Math.max(0, draftSel.totalBytes - rmSize),
                  };
                  draw();
                },
              }, "Remove")
              : null));

        metaRow.addEventListener("dragover", (e) => {
          e.preventDefault();
          e.stopPropagation();
          if (!busyPhase) metaRow.classList.add("is-drag");
        });
        metaRow.addEventListener("dragleave", () => metaRow.classList.remove("is-drag"));
        metaRow.addEventListener("drop", async (e) => {
          e.preventDefault();
          e.stopPropagation();
          metaRow.classList.remove("is-drag");
          if (busyPhase || upload.scanning) return;
          upload.scanning = true;
          try {
            const entries = await collectDroppedFiles(e.dataTransfer).catch(() => []);
            const yml = entries.find((x) => isAllowedModelMetadataFile(x.name || x.file?.name || ""));
            if (!yml) {
              setNote("Drop a .yml or .yaml metadata file here.", true);
              redrawAll();
              return;
            }
            attachMetadataDraft(yml.file || yml);
          } finally {
            upload.scanning = false;
          }
        });

        const filesMeta = [
          draftSel.folderName ? `${draftSel.folderName}/` : null,
          `${draftSel.forecastFiles.length} forecast file${draftSel.forecastFiles.length === 1 ? "" : "s"}`,
          fmtBytesShort(draftSel.totalBytes),
          draftSel.skippedCount ? `${draftSel.skippedCount} other skipped` : null,
        ].filter(Boolean).join(" · ");

        zoneChildren.push(
          h("div", { class: "mo-model-form" },
            h("div", { class: "mo-model-summary" },
              h("span", null, filesMeta),
              h("button", {
                type: "button",
                class: "mo-text-remove",
                disabled: Boolean(busyPhase),
                onclick: () => { modelDraft.selection = null; modelDraft.modelName = ""; setNote(""); draw(); },
              }, "Clear")),
            h("label", { class: "mo-model-field" },
              h("span", { class: "mo-model-label" }, "Model name"),
              nameInput),
            h("label", { class: "mo-model-field" },
              h("span", { class: "mo-model-label" }, "Hub"),
              hubSelect),
            h("div", { class: "mo-model-field" },
              h("span", { class: "mo-model-label" }, "Metadata"),
              metaRow),
            nameFeedbackEl,
            tierToggle,
            h("div", { class: "mo-model-submit" },
              submitBtn,
              h("span", { class: "mo-upload-sub" }, auth.authenticated ? "" : `Expires after ${ephemMin} min idle`))));
      }
    } else {
      zoneChildren.push(
        h("div", { class: "mo-upload-head" },
          h("span", { class: "mo-upload-title" }, "Open a local Hubverse folder"),
          h("button", {
            type: "button",
            class: "c-link mo-web-act",
            disabled: Boolean(busyPhase) || !supportsFolderPicker,
            onclick: () => openNativePicker(hubFolderInput),
          }, "Choose folder…")),
        h("span", { class: "mo-upload-sub" }, !supportsFolderPicker
          ? "Folder upload requires a desktop browser."
          : (auth.authenticated
            ? `Or drop a folder here. Reads Hubverse files in-browser and uploads them compressed (max ${maxCompText}); saved workspaces archive after ${coldHours} h idle.`
            : `Or drop a folder here. Reads Hubverse files in-browser, uploads compressed (max ${maxCompText}), and expires after ${ephemMin} min idle.`)),
        tierToggle,
        h("details", { class: "mo-upload-help" },
          h("summary", null, "What folder structure is expected?"),
          h("div", { class: "mo-upload-help-body" },
            h("p", null, "Select the root folder of your Hubverse hub containing ", h("code", null, "hub-config/"), ", ", h("code", null, "model-output/"), ", ", h("code", null, "model-metadata/"), ", ", h("code", null, "target-data/"), ", and optional ", h("code", null, "auxiliary-data/"), "."),
            h("p", null, "Unrelated files (READMEs, scripts, .git, docs) stay on your computer and are skipped before upload."))));
    }

    if (busyPhase) {
      zoneChildren.push(h("div", { class: "mo-progress", role: "status" },
        h("div", { class: "mo-progress-head", style: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: "8px" } },
          h("div", { class: "mo-progress-text" }, busyPhase),
          upload.ctrl
            ? h("button", {
              type: "button",
              class: "mo-text-act",
              disabled: upload.sent,
              onclick: () => upload.ctrl?.abort(),
            }, upload.sent ? "Finishing…" : "Cancel")
            : null),
        h("div", { class: "mo-bar" }, h("i", { style: { width: `${Math.round(upload.pct * 100)}%` } }))));
    }

    if (upload.note) {
      const sug = upload.suggestedHub;
      zoneChildren.push(h("div", { class: ["mo-note", upload.noteIsError && "is-error"], "aria-live": "polite" },
        h("span", null, upload.note),
        sug?.id
          ? h("span", null, " ", h("button", {
            type: "button",
            class: "c-link",
            disabled: Boolean(busyPhase),
            onclick: () => submitStagedModel(sug.id),
          }, `Switch to ${sug.label || sug.id} & upload`))
          : null));
    }

    const drop = h("div", { class: "mo-upload-zone" }, ...zoneChildren);
    drop.addEventListener("dragover", (e) => {
      e.preventDefault();
      if (!busyPhase && !upload.scanning) drop.classList.add("is-drag");
    });
    drop.addEventListener("dragleave", () => drop.classList.remove("is-drag"));
    drop.addEventListener("drop", async (e) => {
      e.preventDefault();
      drop.classList.remove("is-drag");
      if (upload.phase || upload.scanning) return;
      upload.scanning = true;
      try {
        const entries = await collectDroppedFiles(e.dataTransfer).catch(() => []);
        if (!entries.length) {
          setNote("No files found in dropped selection.", true);
          redrawAll();
          return;
        }
        if (modelDraft.selection && entries.length === 1 && isAllowedModelMetadataFile(entries[0].name || entries[0].file?.name || "")) {
          attachMetadataDraft(entries[0].file || entries[0]);
          return;
        }
        const kind = classifyDroppedSelection(entries);
        if ((kind === "hub" && normalizeSelectedFiles(entries).valid) || !canSingleModel) {
          upload.tab = "hub";
          handleHubEntries(entries);
        } else {
          stageModelEntries(entries);
        }
      } finally {
        upload.scanning = false;
      }
    });

    pieces.push(drop);
    contentRoot.replaceChildren(...pieces);
  };

  view.draw = draw;
  views.add(view);
  liveViews();
  draw();
  return root;
}

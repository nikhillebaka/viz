/* Web-mode API actions and shared upload/workspace callbacks used by app.js, Hubs.js, and ModelSheet.js. */
import {
  apiUrl,
  clearAllCaches,
  forgetManifest,
  isPrivateHubId,
  loadWebStatus,
  setActiveHub,
} from "./api.js";
import { fmtBytes } from "./format.js";
import { toast } from "../ui/controls.js";

export { fmtBytes, loadWebStatus };

const MAX_META_BYTES = 64 * 1024;
const META_EXT_RE = /\.(yml|yaml|json)$/i;

async function postWebJson(url, body, fallbackMsg) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `${fallbackMsg} (HTTP ${res.status})`);
  return data;
}

/** POST /api/web/workspaces/delete */
export function deleteWebWorkspace(id) {
  return postWebJson("/api/web/workspaces/delete", { id }, "Could not delete workspace");
}

/** POST /api/web/models/delete */
export function deleteUploadedModel(hubId, modelId) {
  return postWebJson(
    apiUrl("/api/web/models/delete"),
    { hub_id: hubId, model_id: modelId },
    "Could not remove model",
  );
}

/** POST /api/web/models/metadata */
export function attachModelMetadata(hubId, modelId, content) {
  return postWebJson(
    apiUrl("/api/web/models/metadata"),
    { hub_id: hubId, model_id: modelId, content },
    "Could not save metadata",
  );
}

/** Validate a user-picked `.yml`/`.yaml`/`.json` metadata file client-side and upload its text. */
export async function attachMetadataFile(hubId, modelId, file, { maxBytes = MAX_META_BYTES } = {}) {
  if (!file) throw new Error("Choose a metadata file.");
  const name = String(file.name || "").trim();
  if (!META_EXT_RE.test(name)) {
    throw new Error("Metadata file must end in .yml, .yaml, or .json.");
  }
  if (Number(file.size || 0) > maxBytes) {
    throw new Error(`Metadata file is too large (max ${Math.round(maxBytes / 1024)} KB).`);
  }
  const content = await file.text();
  return attachModelMetadata(hubId, modelId, content);
}

const hubModelUrl = (hubId, modelId = null) => (
  hubId
    ? `/next/?hub=${encodeURIComponent(hubId)}${modelId ? `&model=${encodeURIComponent(modelId)}` : ""}`
    : "/next/"
);

/**
 * Shared callbacks for `renderWebUploadSection` across the Data sources popover (`Hubs.js`)
 * and the web welcome page (`app.js`).
 */
export function createWebUploadCallbacks({
  currentHubId = null,
  activeCtx = null,
  isWelcome = false,
  closeLayer = null,
  openHubById = null,
  onStatusUpdated = null,
  onRefresh = null,
} = {}) {
  const canSwitch = () => Boolean(!isWelcome && activeCtx?.switchContext && activeCtx?.manifest?.hub_id);
  const navigateTo = (hubId, modelId = null) => location.assign(hubModelUrl(hubId, modelId));

  return {
    onOpenHub: (id) => (openHubById ? openHubById(id, onRefresh) : navigateTo(id)),

    onUploaded: async (res, meta) => {
      const id = res?.hub?.id;
      if (isWelcome || !activeCtx) {
        navigateTo(id);
        return;
      }
      clearAllCaches();
      await activeCtx.reloadCatalog?.().catch(() => {});
      if (meta?.detached || !closeLayer) {
        toast(`${res?.hub?.label || "Hub"} · ready`, {
          duration: 8000,
          action: id ? { label: "Open", onClick: () => (openHubById ? openHubById(id) : navigateTo(id)) } : undefined,
        });
        return;
      }
      toast(`${res?.hub?.label || "Hub"} · ready`);
      if (id) {
        if (openHubById) await openHubById(id, onRefresh);
        else navigateTo(id);
        return;
      }
      await onRefresh?.();
    },

    onModelUploaded: async (res, meta) => {
      const mid = res?.model?.model_id;
      const targetHubId = res?.hub_id || currentHubId;
      if (isWelcome || !activeCtx) {
        navigateTo(targetHubId, mid);
        return;
      }
      const warnN = res?.warnings?.length || 0;
      const noteSuffix = warnN ? ` (${warnN} note${warnN === 1 ? "" : "s"})` : "";
      clearAllCaches();
      await activeCtx.reloadCatalog?.().catch(() => {});
      if (meta?.detached || !closeLayer) {
        if (mid && targetHubId) {
          toast(`${mid} · added${noteSuffix}`, {
            duration: 8000,
            action: {
              label: "Open",
              onClick: () => {
                if (canSwitch()) activeCtx.switchContext({ hub: targetHubId, model: mid, forceReload: true }).catch(() => {});
                else navigateTo(targetHubId, mid);
              },
            },
          });
        }
        return;
      }
      closeLayer();
      if (targetHubId && canSwitch()) {
        try {
          await activeCtx.switchContext({ hub: targetHubId, model: mid || undefined, forceReload: true });
          if (mid) {
            toast(`${mid} · added${noteSuffix}`, {
              duration: 8000,
              action: {
                label: "Details",
                onClick: () => import("../features/ModelSheet.js").then((ms) => ms.openModel(mid, activeCtx)).catch(() => {}),
              },
            });
          }
        } catch (err) {
          toast(err?.message || "Could not open model", { tone: "error" });
        }
        return;
      }
      if (targetHubId) {
        navigateTo(targetHubId, mid);
        return;
      }
      await onRefresh?.();
    },

    onOpenModel: async (m) => {
      const targetHubId = m?.hub_id;
      const mid = m?.model_id;
      if (!targetHubId) return;
      if (isWelcome || !canSwitch()) {
        navigateTo(targetHubId, mid);
        return;
      }
      closeLayer?.();
      if (isPrivateHubId(targetHubId)) forgetManifest(targetHubId);
      try {
        await activeCtx.switchContext({ hub: targetHubId, model: mid || undefined });
      } catch (err) {
        if (!err?.hubGone) toast(err?.message || "Could not open model", { tone: "error" });
        await onRefresh?.();
      }
    },

    onDeleteHub: async (id) => {
      const r = await deleteWebWorkspace(id);
      clearAllCaches();
      if (!isWelcome) {
        toast("Uploaded hub removed");
        await activeCtx?.reloadCatalog?.().catch(() => {});
      }
      if (id === currentHubId) {
        setActiveHub(null);
        location.assign("/next/");
        return;
      }
      await onStatusUpdated?.(r);
    },

    onDeleteModel: async (m) => {
      const r = await deleteUploadedModel(m?.hub_id, m?.model_id);
      clearAllCaches();
      if (!isWelcome) {
        toast("Model removed");
        await activeCtx?.reloadCatalog?.().catch(() => {});
      }
      await onStatusUpdated?.(r);
      if (!isWelcome && m?.hub_id && m.hub_id === currentHubId && activeCtx?.switchContext) {
        closeLayer?.();
        await activeCtx.switchContext({ hub: currentHubId, forceReload: true });
      }
    },

    onCancelled: async () => {
      await onRefresh?.();
      if (!isWelcome) await activeCtx?.reloadCatalog?.().catch(() => {});
    },
  };
}

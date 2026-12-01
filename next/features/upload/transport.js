/* Streaming XHR/fetch transport for Hubverse folder and single-model VZB1 uploads. */
import {
  DEFAULT_LIMITS,
  fmtBytesShort,
  makeAbortError,
  packSummaryForUpload,
  validateFolderSelection,
  validateModelSelection,
} from "./bundle.js";

function sendXhrUpload(url, headers, body, { onUploadProgress, onBodySent, signal } = {}) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", url, true);
    for (const [k, v] of Object.entries(headers)) xhr.setRequestHeader(k, v);
    const onAbort = () => xhr.abort();
    if (signal) {
      if (signal.aborted) { reject(makeAbortError()); return; }
      signal.addEventListener("abort", onAbort, { once: true });
    }
    const cleanup = () => signal?.removeEventListener("abort", onAbort);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && e.total > 0) onUploadProgress?.(e.loaded / e.total);
    };
    xhr.upload.onload = () => onBodySent?.();
    xhr.onload = () => {
      cleanup();
      let data = {};
      try { data = JSON.parse(xhr.responseText || "{}"); } catch { data = {}; }
      resolve({ ok: xhr.status >= 200 && xhr.status < 300, status: xhr.status, data });
    };
    xhr.onerror = () => { cleanup(); reject(new Error("Network error during upload.")); };
    xhr.onabort = () => { cleanup(); reject(makeAbortError()); };
    xhr.send(body);
  });
}

async function postVzb1Stream(url, headers, payload, { signal, onBodySent, onUploadProgress, validateText }) {
  if (typeof XMLHttpRequest !== "undefined") {
    return sendXhrUpload(url, headers, payload, {
      signal,
      onBodySent: () => {
        onBodySent?.();
        onUploadProgress?.(1);
      },
      onUploadProgress,
    });
  }
  const res = await fetch(url, { method: "POST", headers, body: payload, signal });
  onBodySent?.();
  if (validateText) onUploadProgress?.(1);
  const data = await res.json().catch(() => ({}));
  return { ok: res.ok, status: res.status, data };
}

/**
 * Pack, gzip-compress in-browser, and POST a scanned Hubverse folder to `/api/web/upload`.
 */
export async function uploadHubBundle(summary, { tier = "ephem", limits = DEFAULT_LIMITS, usage = null, onPhase, onBodySent, signal } = {}) {
  const lim = { ...DEFAULT_LIMITS, ...(limits || {}) };
  const check = validateFolderSelection(summary, lim, usage ? { ...usage, tier } : {});
  if (!check.ok) throw new Error(check.error);

  onPhase?.("Compressing Hubverse files…", 0.1);
  const { payload, size, gzip } = await packSummaryForUpload(summary, {
    signal,
    maxBytes: lim.max_compressed_bytes,
    onProgress: (p) => onPhase?.("Compressing Hubverse files…", 0.1 + p * 0.45),
  });

  if (size > lim.max_compressed_bytes) {
    throw new Error(
      `Compressed upload (${fmtBytesShort(size)}) exceeds the ${fmtBytesShort(lim.max_compressed_bytes)} upload limit.`,
    );
  }

  onPhase?.(`Uploading ${fmtBytesShort(size)}…`, 0.55);
  const headers = {
    "Content-Type": "application/octet-stream",
    "X-Viz-Upload": "1",
    "X-Viz-Hub-Name": encodeURIComponent(summary.hubName || "Uploaded Hub"),
    "X-Viz-Storage-Tier": tier,
  };
  if (gzip) headers["Content-Encoding"] = "gzip";

  const { ok, status, data } = await postVzb1Stream("/api/web/upload", headers, payload, {
    signal,
    validateText: "Validating Hubverse schema…",
    onBodySent: () => {
      onBodySent?.();
      onPhase?.("Validating Hubverse schema…", 0.94);
    },
    onUploadProgress: (p) => onPhase?.(`Uploading ${fmtBytesShort(size)}…`, 0.55 + p * 0.35),
  });
  if (!ok) {
    throw new Error(data.error || `Upload failed (HTTP ${status})`);
  }
  return data;
}

/**
 * Pack, gzip-compress in-browser, and POST a single model selection to `/api/web/upload-model`.
 */
export async function uploadSingleModel(selection, {
  hubId,
  modelName,
  tier = "ephem",
  existingModels = [],
  uploadedModels = [],
  limits = DEFAULT_LIMITS,
  usage = null,
  onPhase,
  onBodySent,
  signal,
} = {}) {
  const lim = { ...DEFAULT_LIMITS, ...(limits || {}) };
  const check = validateModelSelection(selection, {
    modelName,
    existingModels,
    uploadedModels,
    hubId,
    limits: lim,
    usage: usage ? { ...usage, tier } : {},
  });
  if (!check.ok) throw new Error(check.error);

  const included = [...selection.forecastFiles, ...(selection.metadataFile ? [selection.metadataFile] : [])]
    .sort((a, b) => (a.relPath < b.relPath ? -1 : a.relPath > b.relPath ? 1 : 0));

  onPhase?.("Compressing model files…", 0.12);
  const { payload, size, gzip } = await packSummaryForUpload({ included }, {
    signal,
    maxBytes: lim.max_compressed_bytes,
    onProgress: (p) => onPhase?.("Compressing model files…", 0.12 + p * 0.43),
  });

  if (size > lim.max_compressed_bytes) {
    throw new Error(
      `Compressed upload (${fmtBytesShort(size)}) exceeds the ${fmtBytesShort(lim.max_compressed_bytes)} upload limit.`,
    );
  }

  onPhase?.(`Uploading ${fmtBytesShort(size)}…`, 0.55);
  const headers = {
    "Content-Type": "application/octet-stream",
    "X-Viz-Upload": "1",
    "X-Viz-Hub": String(hubId || ""),
    "X-Viz-Model-Name": encodeURIComponent(check.cleanName),
    "X-Viz-Storage-Tier": tier,
  };
  if (gzip) headers["Content-Encoding"] = "gzip";
  const url = hubId ? `/api/web/upload-model?workspace=${encodeURIComponent(hubId)}` : "/api/web/upload-model";

  const { ok, status, data } = await postVzb1Stream(url, headers, payload, {
    signal,
    validateText: "Validating and indexing forecasts…",
    onBodySent: () => {
      onBodySent?.();
      onPhase?.("Validating and indexing forecasts…", 0.92);
    },
    onUploadProgress: (p) => onPhase?.(`Uploading ${fmtBytesShort(size)}…`, 0.55 + p * 0.35),
  });
  if (!ok) {
    const err = new Error(data.error || `Model upload failed (HTTP ${status})`);
    err.status = status;
    err.suggestedHub = data.suggested_hub || null;
    throw err;
  }
  return data;
}

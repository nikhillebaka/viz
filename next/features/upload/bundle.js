/* Pure Hubverse and single-model file scanning, path validation, VZB1 framing, and gzip packing.
 * Zero DOM/network dependencies so Node unit tests verify every rule directly. */
import { fmtBytes } from "../../lib/format.js";

export const VZB1_MAGIC = "VZB1";
export const MAX_METADATA_FILE_BYTES = 64 * 1024;
export const MODEL_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const RESERVED_MODEL_IDS = new Set(["synthetic", "remote", "local", "merged", "all", "none"]);
const SAFE_SEG_RE = /^[A-Za-z0-9._-]+$/;
const RESERVED_MODEL_NAMES = new Set(["synthetic", "remote"]);
const MAX_PATH_LEN = 240;

export const DEFAULT_LIMITS = {
  max_compressed_bytes: 250 * 1024 * 1024,
  max_uncompressed_bytes: 2048 * 1024 * 1024,
  max_files: 10000,
  max_metadata_file_bytes: MAX_METADATA_FILE_BYTES,
  ephem_ttl_seconds: 1800,
  ephem_max_models_per_session: 10,
  user_quota_bytes: 250 * 1024 * 1024,
  user_max_models: 25,
};

export const STREAM_SLICE_BYTES = 256 * 1024;
export const ALLOWED_DROP_TOP_DIRS = new Set([
  "hub-config",
  "model-metadata",
  "model-output",
  "local-output",
  "target-data",
  "auxiliary-data",
]);
export const SKIP_DROP_DIRS = new Set([".git", ".venv", "__pycache__", "node_modules", ".cache", ".pytest_cache"]);

export const extOf = (name) => {
  const i = name.lastIndexOf(".");
  return i >= 0 ? name.slice(i).toLowerCase() : "";
};

export const fmtBytesShort = (n) => fmtBytes(n, { binary: true });

/**
 * Exact client-side mirror of `web/bundle.py:validate_hubverse_relpath`.
 * Only Hubverse config, metadata, forecasts, truth, and auxiliary CSV/JSON/Parquet files pass.
 * @param {string} rawPath
 * @returns {string | null}
 */
export function isAllowedHubversePath(rawPath) {
  if (typeof rawPath !== "string") return null;
  if (rawPath.includes("\0") || rawPath.includes("\\") || rawPath.includes(":")) return null;
  const clean = rawPath.trim();
  if (!clean || clean.startsWith("/") || clean.endsWith("/") || clean.length > MAX_PATH_LEN) return null;
  for (let i = 0; i < clean.length; i++) {
    if (clean.charCodeAt(i) < 32) return null;
  }
  const parts = clean.split("/");
  if (!parts.length || parts.length > 5) return null;
  for (const seg of parts) {
    if (!seg || seg === "." || seg === ".." || seg.startsWith(".") || !SAFE_SEG_RE.test(seg)) return null;
  }
  const norm = parts.join("/");

  const top = parts[0];
  const ext = extOf(parts.at(-1));
  if (top === "hub-config") return parts.length === 2 && ext === ".json" ? norm : null;
  if (top === "model-metadata") return parts.length === 2 && (ext === ".yml" || ext === ".yaml" || ext === ".json") ? norm : null;
  if (top === "model-output" || top === "local-output") {
    if (parts.length !== 3 || RESERVED_MODEL_NAMES.has(parts[1].toLowerCase())) return null;
    return ext === ".parquet" || ext === ".csv" ? norm : null;
  }
  if (top === "target-data") return (parts.length === 2 || parts.length === 3) && (ext === ".parquet" || ext === ".csv") ? norm : null;
  if (top === "auxiliary-data") return parts.length >= 2 && parts.length <= 4 && (ext === ".csv" || ext === ".json" || ext === ".parquet") ? norm : null;
  return null;
}

/**
 * Inspect selected/dropped folder entries, strip common root folder name, filter to Hubverse
 * allowlisted paths, and collect structural compatibility summary.
 * @param {Iterable<File | { file?: File, relPath?: string, webkitRelativePath?: string, name?: string, size?: number }>} rawEntries
 */
export function normalizeSelectedFiles(rawEntries) {
  const arr = [...(rawEntries || [])];
  if (!arr.length) {
    return {
      hubName: "",
      included: [],
      skippedCount: 0,
      totalBytes: 0,
      modelCount: 0,
      hasTasks: false,
      hasModelOutput: false,
      hasTargetData: false,
      dataFilesCount: 0,
      valid: false,
      error: "No files found in selection.",
    };
  }

  const withRawPath = arr.map((item) => {
    const file = item?.file || item;
    const raw = String(item?.relPath || item?.webkitRelativePath || file?.webkitRelativePath || file?.name || "").replace(/^\/+/, "");
    return { file, size: Number(item?.size ?? file?.size ?? 0), parts: raw.split("/").filter(Boolean) };
  }).filter((x) => x.parts.length > 0);

  // Strip common top-level directory name (e.g. "FluSight-forecast-hub/hub-config/tasks.json")
  const firstSegs = new Set(withRawPath.map((x) => x.parts[0]));
  const hasSharedRoot = firstSegs.size === 1 && withRawPath.some((x) => x.parts.length > 1);
  const hubName = hasSharedRoot ? [...firstSegs][0] : "Uploaded Hub";

  const included = [];
  const models = new Set();
  let skippedCount = 0;
  let totalBytes = 0;
  let hasTasks = false;
  let hasModelOutput = false;
  let hasTargetData = false;
  let dataFilesCount = 0;
  let rootLooksLikeSubfolder = false;

  for (const item of withRawPath) {
    const relParts = hasSharedRoot ? item.parts.slice(1) : item.parts;
    if (!relParts.length) continue;
    const rawRel = relParts.join("/");
    if (rawRel === "tasks.json" || rawRel === "admin.json" || rawRel === "oracle-output.csv" || rawRel === "oracle-output.parquet") {
      rootLooksLikeSubfolder = true;
    }
    const cleanRel = isAllowedHubversePath(rawRel);
    if (!cleanRel) {
      skippedCount++;
      continue;
    }
    included.push({ relPath: cleanRel, file: item.file, size: item.size });
    totalBytes += item.size;
    if (cleanRel === "hub-config/tasks.json") hasTasks = true;
    if (cleanRel.startsWith("model-output/") || cleanRel.startsWith("local-output/")) {
      hasModelOutput = true;
      dataFilesCount++;
      const m = cleanRel.split("/")[1];
      if (m) models.add(m);
    }
    if (cleanRel.startsWith("target-data/")) {
      hasTargetData = true;
      dataFilesCount++;
    }
  }

  included.sort((a, b) => (a.relPath < b.relPath ? -1 : a.relPath > b.relPath ? 1 : 0));

  let valid = true;
  let error = "";
  if (!hasTasks && !hasModelOutput && !hasTargetData) {
    valid = false;
    error = rootLooksLikeSubfolder
      ? "Select the top-level hub folder containing hub-config/, model-output/, or target-data/, not a subfolder inside it."
      : "This folder does not match Hubverse structure (expected hub-config/tasks.json, model-output/, or target-data/).";
  } else if (dataFilesCount === 0) {
    valid = false;
    error = "No forecast tables (.parquet or .csv) found inside model-output/.";
  } else if (!hasModelOutput) {
    valid = false;
    error = "Upload requires at least one forecast table in model-output/ (target-data alone is not supported).";
  }

  return {
    hubName,
    included,
    skippedCount,
    totalBytes,
    modelCount: models.size,
    hasTasks,
    hasModelOutput,
    hasTargetData,
    dataFilesCount,
    valid,
    error,
  };
}

const GENERIC_MODEL_STEMS = new Set([
  "metadata", "meta", "model", "models", "config", "info", "forecast", "forecasts",
  "prediction", "predictions", "output", "outputs", "model-output", "local-output",
  "results", "submission", "submissions", "data", "files", "upload",
]);

/** True for single-model forecast table names (`.parquet`, `.csv`, `.csv.gz`). */
export function isAllowedModelForecastFile(name) {
  const low = String(name || "").trim().toLowerCase();
  if (!low || low.startsWith(".")) return false;
  return low.endsWith(".parquet") || low.endsWith(".csv") || low.endsWith(".csv.gz");
}

/** True for optional model metadata files (`.yml`, `.yaml`). */
export function isAllowedModelMetadataFile(name) {
  const low = String(name || "").trim().toLowerCase();
  if (!low || low.startsWith(".")) return false;
  return low.endsWith(".yml") || low.endsWith(".yaml");
}

/** True for any file accepted by the single-model uploader. */
export function isAllowedModelUploadFile(name) {
  return isAllowedModelForecastFile(name) || isAllowedModelMetadataFile(name);
}

const stripForecastExt = (name) => String(name || "")
  .replace(/\.csv\.gz$/i, "")
  .replace(/\.(parquet|csv|yml|yaml|json)$/i, "");

const sanitizeModelCandidate = (raw) => String(raw || "")
  .trim()
  .replace(/[^A-Za-z0-9._-]+/g, "-")
  .replace(/^[^A-Za-z0-9]+/, "")
  .replace(/\.{2,}/g, ".")
  .slice(0, 64)
  .replace(/[-._]+$/, "");

const entryRawParts = (rawEntries) => (rawEntries || [])
  .map((item) => {
    const file = item?.file || item;
    const raw = String(item?.relPath || item?.webkitRelativePath || file?.webkitRelativePath || file?.name || "").replace(/^\/+/, "");
    return {
      file,
      size: Number(item?.size ?? file?.size ?? 0),
      parts: raw.split("/").filter(Boolean),
    };
  })
  .filter((x) => x.parts.length > 0);

/**
 * Inspect selected/dropped entries and classify whether they look like a full Hubverse hub
 * ("hub") or a single model ("model").
 * @param {Iterable<any>} rawEntries
 * @returns {"hub" | "model"}
 */
export function classifyDroppedSelection(rawEntries) {
  const items = entryRawParts(rawEntries);
  if (!items.length) return "model";
  const firstSegs = new Set(items.map((x) => x.parts[0]));
  const hasSharedRoot = firstSegs.size === 1 && items.some((x) => x.parts.length > 1);
  const rels = items.map((x) => (hasSharedRoot ? x.parts.slice(1) : x.parts));
  const outModels = new Set();
  for (const parts of rels) {
    if (!parts.length) continue;
    const joined = parts.join("/");
    if (joined === "hub-config/tasks.json" || parts[0] === "target-data" || parts[0] === "local-output") return "hub";
    if (parts[0] === "model-output" && parts.length >= 3) outModels.add(parts[1]);
  }
  if (outModels.size > 1) return "hub";
  if (hasSharedRoot && rels.some((p) => p[0] === "hub-config")) return "hub";
  return "model";
}

const cleanModelCandidate = (seg) => {
  if (
    !seg
    || GENERIC_MODEL_STEMS.has(seg.toLowerCase())
    || /^\d{4}[-_/]\d{2}[-_/]\d{2}$/.test(seg)
    || /^\d{4}[-–]\d{2,4}$/.test(seg)
  ) return "";
  const cand = sanitizeModelCandidate(seg);
  return (cand && MODEL_ID_RE.test(cand) && !RESERVED_MODEL_IDS.has(cand.toLowerCase())) ? cand : "";
};

/**
 * Infer a clean default model name from selected/dropped single-model entries.
 * Priority: non-generic `.yml` stem → single non-generic parent/model folder → date-stripped filename stem.
 * @param {Iterable<any>} rawEntries
 * @returns {string}
 */
export function inferModelName(rawEntries) {
  const items = entryRawParts(rawEntries);
  if (!items.length) return "my-model";

  for (const item of items) {
    const base = item.parts.at(-1) || "";
    if (!isAllowedModelMetadataFile(base)) continue;
    const cand = cleanModelCandidate(stripForecastExt(base));
    if (cand) return cand;
  }

  const firstSegs = new Set(items.map((x) => x.parts[0]));
  const hasSharedRoot = firstSegs.size === 1 && items.some((x) => x.parts.length > 1);
  if (hasSharedRoot) {
    const rootCand = cleanModelCandidate([...firstSegs][0]);
    if (rootCand) return rootCand;
  }

  const subParts = items.map((x) => (hasSharedRoot ? x.parts.slice(1) : x.parts));
  const outChildren = new Set();
  for (const parts of subParts) {
    if ((parts[0] === "model-output" || parts[0] === "local-output") && parts.length >= 3) {
      outChildren.add(parts[1]);
    }
  }
  if (outChildren.size === 1) {
    const cand = cleanModelCandidate([...outChildren][0]);
    if (cand) return cand;
  }
  if (hasSharedRoot) {
    const childDirs = new Set(subParts.filter((p) => p.length >= 2).map((p) => p[0]));
    if (childDirs.size === 1) {
      const cand = cleanModelCandidate([...childDirs][0]);
      if (cand) return cand;
    }
  }

  for (const item of items) {
    const base = item.parts.at(-1) || "";
    if (!isAllowedModelForecastFile(base)) continue;
    let stem = stripForecastExt(base);
    stem = stem.replace(/^\d{4}[-_/]\d{2}[-_/]\d{2}[-_.]?/, "");
    stem = stem.replace(/[-_.]?\d{4}[-_/]\d{2}[-_/]\d{2}$/, "");
    const cand = cleanModelCandidate(stem);
    if (cand) return cand;
  }

  return "my-model";
}

/**
 * Filter and normalize selected/dropped files for single-model upload (`forecasts/...` + optional `metadata.yml`).
 * @param {Iterable<any>} rawEntries
 */
export function normalizeModelSelection(rawEntries) {
  const items = entryRawParts(rawEntries);
  if (!items.length) {
    return {
      forecastFiles: [],
      metadataFile: null,
      skippedCount: 0,
      totalBytes: 0,
      folderName: null,
      inferredName: "my-model",
      valid: false,
      error: "No files selected.",
    };
  }

  const firstSegs = new Set(items.map((x) => x.parts[0]));
  const hasSharedRoot = firstSegs.size === 1 && items.some((x) => x.parts.length > 1);
  const folderName = hasSharedRoot ? [...firstSegs][0] : null;

  const containerChildren = new Set();
  const rootLow = String(folderName || "").toLowerCase();
  for (const item of items) {
    const rel = hasSharedRoot ? item.parts.slice(1) : item.parts;
    if ((rootLow === "model-output" || rootLow === "local-output") && rel.length >= 2) {
      containerChildren.add(rel[0]);
    } else if (rel.length >= 3 && (rel[0].toLowerCase() === "model-output" || rel[0].toLowerCase() === "local-output")) {
      containerChildren.add(rel[1]);
    }
  }
  if (containerChildren.size > 1) {
    const sample = [...containerChildren].slice(0, 3).join(", ");
    return {
      forecastFiles: [],
      metadataFile: null,
      skippedCount: 0,
      totalBytes: 0,
      folderName,
      inferredName: "my-model",
      valid: false,
      error: `This folder contains multiple model directories (${sample}). Select a single model's folder, or switch to Whole hub.`,
    };
  }

  const forecastFiles = [];
  const metaFiles = [];
  const seenRel = new Set();
  let skippedCount = 0;
  let totalBytes = 0;

  for (const item of items) {
    let relParts = hasSharedRoot ? item.parts.slice(1) : item.parts;
    if (!relParts.length) continue;
    const headLow = relParts[0].toLowerCase();
    if ((headLow === "forecasts" || headLow === "model-metadata" || headLow === "model-output" || headLow === "local-output") && relParts.length > 1) {
      relParts = relParts.slice(1);
    }
    const cleanParts = relParts
      .map((s) => s.replace(/[^A-Za-z0-9._-]+/g, "_"))
      .filter((s) => s && s !== "." && s !== ".." && !s.startsWith("."));
    const base = cleanParts.at(-1) || "";
    if (!cleanParts.length) {
      skippedCount++;
      continue;
    }

    if (isAllowedModelForecastFile(base)) {
      const tailParts = cleanParts.length > 3 ? [cleanParts.at(-2), cleanParts.at(-1)] : cleanParts;
      let relPath = `forecasts/${tailParts.join("/")}`;
      if (seenRel.has(relPath)) {
        const idx = seenRel.size + 1;
        relPath = `forecasts/${idx}_${tailParts.at(-1)}`;
      }
      if (relPath.length > MAX_PATH_LEN) relPath = `forecasts/${tailParts.at(-1).slice(0, MAX_PATH_LEN - 12)}`;
      seenRel.add(relPath);
      forecastFiles.push({ relPath, file: item.file, name: item.parts.at(-1), size: item.size });
      totalBytes += item.size;
      continue;
    }

    if (isAllowedModelMetadataFile(base)) {
      const ext = extOf(base) === ".yaml" ? ".yaml" : ".yml";
      metaFiles.push({ relPath: `metadata${ext}`, file: item.file, name: item.parts.at(-1), size: item.size });
      totalBytes += item.size;
      continue;
    }

    skippedCount++;
  }

  let metadataFile = null;
  let valid = true;
  let error = "";
  if (metaFiles.length > 1) {
    valid = false;
    error = "Multiple .yml files found; select at most one metadata file per model.";
  } else if (metaFiles.length === 1) {
    metadataFile = metaFiles[0];
  }
  if (valid && !forecastFiles.length) {
    valid = false;
    error = "Select at least one .parquet, .csv, or .csv.gz forecast file.";
  }

  return {
    forecastFiles,
    metadataFile,
    skippedCount,
    totalBytes,
    folderName,
    inferredName: inferModelName(rawEntries),
    valid,
    error,
  };
}

/**
 * Validate a single-model selection, chosen name, conflict state, and server limits.
 */
export function validateModelSelection(selection, {
  modelName = "",
  existingModels = [],
  uploadedModels = [],
  hubId = null,
  limits = DEFAULT_LIMITS,
  usage = {},
} = {}) {
  const lim = { ...DEFAULT_LIMITS, ...(limits || {}) };
  const use = usage || {};
  const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);

  if (!selection?.valid) {
    return { ok: false, error: selection?.error || "Select forecast files first." };
  }

  const clean = String(modelName || "").trim();
  if (!clean || clean.includes("..") || !MODEL_ID_RE.test(clean)) {
    return {
      ok: false,
      error: "Model name must start with a letter or digit (up to 64 chars: A-Z, 0-9, '.', '_', '-').",
    };
  }
  if (RESERVED_MODEL_IDS.has(clean.toLowerCase())) {
    return { ok: false, error: `Model name '${clean}' is reserved; choose a different name.` };
  }

  const takenLower = new Set();
  for (const m of existingModels || []) {
    const id = typeof m === "string" ? m : m?.id || m?.model_id;
    if (id) takenLower.add(String(id).toLowerCase());
  }
  for (const um of uploadedModels || []) {
    if ((!hubId || um?.hub_id === hubId) && um?.model_id) {
      takenLower.add(String(um.model_id).toLowerCase());
    }
  }
  if (takenLower.has(clean.toLowerCase())) {
    let n = 2;
    let cand = `${clean.slice(0, 58)}_${n}`;
    while (takenLower.has(cand.toLowerCase())) {
      n += 1;
      cand = `${clean.slice(0, 58)}_${n}`;
    }
    return {
      ok: false,
      conflict: true,
      suggestedName: cand,
      error: `Model “${clean}” already exists in this hub. Rename it or click to use “${cand}”.`,
    };
  }

  const included = [...selection.forecastFiles, ...(selection.metadataFile ? [selection.metadataFile] : [])];
  if (included.length > lim.max_files) {
    return {
      ok: false,
      error: `Too many files (${included.length.toLocaleString()}; limit is ${lim.max_files.toLocaleString()}).`,
    };
  }
  const streamBytes = (Number(selection.totalBytes) || 0) + vzb1FramingBytes(included);
  if (streamBytes > lim.max_uncompressed_bytes) {
    return {
      ok: false,
      error: `Model files (${fmtBytesShort(streamBytes)}) exceed the ${fmtBytesShort(lim.max_uncompressed_bytes)} limit.`,
    };
  }
  const maxMetaBytes = lim.max_metadata_file_bytes ?? MAX_METADATA_FILE_BYTES;
  if (selection.metadataFile && Number(selection.metadataFile.size || 0) > maxMetaBytes) {
    return {
      ok: false,
      error: `Metadata file (${fmtBytesShort(selection.metadataFile.size)}) exceeds the ${fmtBytesShort(maxMetaBytes)} limit.`,
    };
  }

  const owned = num(use.ownedModelCount);
  if (use.tier === "persistent") {
    const maxM = num(lim.user_max_models);
    if (maxM != null && owned != null && owned >= maxM) {
      return { ok: false, error: `Account limit reached (${maxM} saved models). Remove one first.` };
    }
    const quota = num(use.quotaBytes), used = num(use.usedBytes);
    if (quota != null && quota > 0 && used != null) {
      const left = Math.max(0, quota - used);
      const nonCsvBytes = included.reduce((acc, x) => acc + (/\.csv(\.gz)?$/i.test(x?.relPath || "") ? 0 : (Number(x?.size) || 0)), 0);
      if (nonCsvBytes > left) {
        return { ok: false, error: `Upload exceeds remaining account storage (${fmtBytesShort(left)}).` };
      }
    }
  } else if (use.tier === "ephem") {
    const maxEphem = num(lim.ephem_max_models_per_session);
    if (maxEphem != null && owned != null && owned >= maxEphem) {
      return { ok: false, error: `Session limit reached (${maxEphem} temporary models). Remove one first.` };
    }
  }

  return { ok: true, cleanName: clean };
}

/**
 * Bytes the VZB1 framing adds around the files' own bytes: magic + terminator, and per file a path
 * length, the UTF-8 path and a body length.
 * @param {{ relPath?: string }[]} included
 * @returns {number}
 */
export function vzb1FramingBytes(included) {
  const enc = new TextEncoder();
  let n = VZB1_MAGIC.length + 4;
  for (const item of included || []) n += 4 + enc.encode(String(item?.relPath || "")).length + 8;
  return n;
}

/**
 * Validate folder scan summary against server-enforced upload limits.
 */
export function validateFolderSelection(summary, limits = DEFAULT_LIMITS, usage = {}) {
  const lim = { ...DEFAULT_LIMITS, ...(limits || {}) };
  const use = usage || {};
  const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
  if (!summary?.valid) {
    return { ok: false, error: summary?.error || "Not a compatible Hubverse hub folder." };
  }
  if (summary.included.length > lim.max_files) {
    return {
      ok: false,
      error: `Too many files (${summary.included.length.toLocaleString()} Hubverse files; limit is ${lim.max_files.toLocaleString()}).`,
    };
  }
  const streamBytes = (Number(summary.totalBytes) || 0) + vzb1FramingBytes(summary.included);
  if (streamBytes > lim.max_uncompressed_bytes) {
    return {
      ok: false,
      error: `Folder data size (${fmtBytesShort(streamBytes)}) exceeds the ${fmtBytesShort(lim.max_uncompressed_bytes)} limit.`,
    };
  }
  const maxMetaBytes = lim.max_metadata_file_bytes ?? MAX_METADATA_FILE_BYTES;
  for (const item of summary.included) {
    if (typeof item?.relPath === "string" && item.relPath.startsWith("model-metadata/") && Number(item.size || 0) > maxMetaBytes) {
      return {
        ok: false,
        error: `Metadata file ${item.relPath} (${fmtBytesShort(item.size)}) exceeds the ${fmtBytesShort(maxMetaBytes)} limit.`,
      };
    }
  }
  const owned = num(use.ownedCount);
  if (use.tier === "persistent") {
    const maxHubs = num(lim.user_max_hubs);
    if (maxHubs != null && owned != null && owned >= maxHubs) {
      return { ok: false, error: `Account limit reached (${maxHubs} saved hub${maxHubs === 1 ? "" : "s"}). Delete a saved hub first.` };
    }
    const quota = num(use.quotaBytes), used = num(use.usedBytes);
    if (quota != null && quota > 0 && used != null) {
      const left = Math.max(0, quota - used);
      const hasPaths = summary.included.some((x) => typeof x?.relPath === "string" && x.size != null);
      const nonCsvBytes = hasPaths
        ? summary.included.reduce((acc, x) => acc + (/^(model-output|local-output)\/.*\.csv$/i.test(x?.relPath || "") ? 0 : (Number(x?.size) || 0)), 0)
        : (Number(summary.totalBytes) || 0);
      if (nonCsvBytes > left) {
        return {
          ok: false,
          error: `Folder data size (${fmtBytesShort(nonCsvBytes)}) exceeds your remaining account storage (${fmtBytesShort(left)} of ${fmtBytesShort(quota)}). Delete a saved hub to free space.`,
        };
      }
    }
  } else if (use.tier === "ephem") {
    const maxEphem = num(lim.ephem_max_hubs_per_session);
    if (maxEphem != null && owned != null && owned >= maxEphem) {
      return {
        ok: true,
        warning: `You already have ${owned} temporary hub${owned === 1 ? "" : "s"} (limit ${maxEphem}); the oldest will be replaced.`,
      };
    }
  }
  return { ok: true };
}

/**
 * Assemble a `VZB1` binary stream from `{ relPath, bytes: Uint8Array }[]`. Pure and synchronous for unit tests.
 * @param {{ relPath: string, bytes: Uint8Array }[]} records
 * @returns {Uint8Array}
 */
export function buildVzb1Bytes(records) {
  const enc = new TextEncoder();
  const magic = enc.encode(VZB1_MAGIC);
  let total = magic.length + 4;
  const encoded = records.map((r) => {
    const pathBytes = enc.encode(r.relPath);
    const body = r.bytes instanceof Uint8Array ? r.bytes : new Uint8Array(r.bytes);
    total += 4 + pathBytes.length + 8 + body.length;
    return { pathBytes, body };
  });

  const out = new Uint8Array(total);
  const dv = new DataView(out.buffer);
  out.set(magic, 0);
  let pos = magic.length;
  for (const { pathBytes, body } of encoded) {
    dv.setUint32(pos, pathBytes.length, true);
    pos += 4;
    out.set(pathBytes, pos);
    pos += pathBytes.length;
    dv.setBigUint64(pos, BigInt(body.length), true);
    pos += 8;
    out.set(body, pos);
    pos += body.length;
  }
  dv.setUint32(pos, 0, true);
  return out;
}

export function makeAbortError(msg = "Upload cancelled.") {
  const err = new Error(msg);
  err.name = "AbortError";
  return err;
}

async function writeVzb1Records(included, writeChunk, onProgress, checkAborted) {
  const enc = new TextEncoder();
  await writeChunk(enc.encode(VZB1_MAGIC));
  const n = included.length;
  for (let i = 0; i < n; i++) {
    checkAborted();
    const item = included[i];
    const pathBytes = enc.encode(item.relPath);
    const body = new Uint8Array(await item.file.arrayBuffer());
    const hdr = new Uint8Array(4 + pathBytes.length + 8);
    const dv = new DataView(hdr.buffer);
    dv.setUint32(0, pathBytes.length, true);
    hdr.set(pathBytes, 4);
    dv.setBigUint64(4 + pathBytes.length, BigInt(body.byteLength), true);
    await writeChunk(hdr);
    for (let off = 0; off < body.byteLength; off += STREAM_SLICE_BYTES) {
      await writeChunk(body.subarray(off, off + STREAM_SLICE_BYTES));
    }
    if (onProgress && (i === n - 1 || i % 10 === 0)) onProgress((i + 1) / Math.max(1, n));
  }
  await writeChunk(new Uint8Array(4));
}

const tooLargeError = (size, max) => new Error(
  `Compressed upload (over ${fmtBytesShort(size)}) exceeds the ${fmtBytesShort(max)} upload limit. Remove some model-output files or upload a smaller hub.`,
);

/**
 * VZB1-frame and gzip the selected files. With `maxBytes`, stops as soon as the output passes it.
 * @param {ReturnType<typeof normalizeSelectedFiles>} summary
 * @param {{ onProgress?: (p: number) => void, signal?: AbortSignal, maxBytes?: number }} [opts]
 * @returns {Promise<{ payload: Blob, size: number, gzip: boolean }>}
 */
export async function packSummaryForUpload(summary, { onProgress, signal, maxBytes = Infinity } = {}) {
  let overLimit = null;
  const checkAborted = () => {
    if (overLimit) throw overLimit;
    if (signal?.aborted) throw makeAbortError();
  };
  checkAborted();
  if (typeof CompressionStream === "function") {
    const cs = new CompressionStream("gzip");
    const compressedChunks = [];
    let compressedBytes = 0;
    const reader = cs.readable.getReader();
    const drainPromise = (async () => {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        if (value?.byteLength) {
          compressedChunks.push(value);
          compressedBytes += value.byteLength;
          if (compressedBytes > maxBytes) {
            overLimit = tooLargeError(compressedBytes, maxBytes);
            compressedChunks.length = 0;
            await reader.cancel(overLimit).catch(() => {});
            return;
          }
        }
      }
    })();
    drainPromise.catch(() => {});
    const writer = cs.writable.getWriter();
    const writeChunk = async (chunk) => {
      checkAborted();
      await writer.write(chunk);
    };
    try {
      await writeVzb1Records(summary.included, writeChunk, onProgress, checkAborted);
      await writer.close();
      await drainPromise;
      checkAborted();
    } catch (err) {
      await writer.abort(err).catch(() => {});
      await drainPromise.catch(() => {});
      throw overLimit || err;
    }
    return {
      payload: new Blob(compressedChunks, { type: "application/octet-stream" }),
      size: compressedBytes,
      gzip: true,
    };
  }
  const rawChunks = [];
  let rawBytes = 0;
  await writeVzb1Records(summary.included, async (chunk) => {
    checkAborted();
    rawChunks.push(chunk);
    rawBytes += chunk.byteLength;
    if (rawBytes > maxBytes) throw (overLimit = tooLargeError(rawBytes, maxBytes));
  }, onProgress, checkAborted);
  return {
    payload: new Blob(rawChunks, { type: "application/octet-stream" }),
    size: rawBytes,
    gzip: false,
  };
}

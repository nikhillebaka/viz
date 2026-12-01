/* Drag-and-drop directory/file walker for Hubverse hubs and single-model uploads. */
import { ALLOWED_DROP_TOP_DIRS, SKIP_DROP_DIRS } from "./bundle.js";

export async function collectDroppedFiles(dataTransfer) {
  const out = [];
  // Synchronously snapshot all webkitGetAsEntry() handles before any await
  // (browsers invalidate DataTransfer.items after the first microtask).
  const items = [...(dataTransfer?.items || [])];
  const rootEntries = [];
  const hasEntryApi = items.some((it) => typeof it.webkitGetAsEntry === "function");
  if (hasEntryApi) {
    for (const it of items) {
      const ent = it.webkitGetAsEntry?.();
      if (ent) rootEntries.push(ent);
    }
  }
  const hasSingleRootDir = rootEntries.length === 1 && rootEntries[0]?.isDirectory;

  const walkEntry = async (entry, prefix, depth, hubRootOnly = false) => {
    if (!entry) return;
    if (entry.isFile) {
      try {
        const file = await new Promise((res, rej) => entry.file(res, rej));
        out.push({ file, relPath: prefix ? `${prefix}/${entry.name}` : entry.name, size: file.size });
      } catch { /* skip unreadable files or broken symlinks inside dropped folders */ }
      return;
    }
    if (entry.isDirectory) {
      if (depth > 0) {
        if (!entry.name || entry.name.startsWith(".") || SKIP_DROP_DIRS.has(entry.name)) return;
        if (hubRootOnly && depth === 1 && !ALLOWED_DROP_TOP_DIRS.has(entry.name)) return;
      }
      const reader = entry.createReader();
      const entries = [];
      while (true) {
        const batch = await new Promise((res, rej) => reader.readEntries(res, rej));
        if (!batch.length) break;
        entries.push(...batch);
      }
      const nextHubOnly = depth === 0 && hasSingleRootDir
        ? entries.some((c) => c.isDirectory && ALLOWED_DROP_TOP_DIRS.has(c.name))
        : hubRootOnly;
      const nextPrefix = prefix ? `${prefix}/${entry.name}` : entry.name;
      for (const child of entries) await walkEntry(child, nextPrefix, depth + 1, nextHubOnly);
    }
  };

  if (rootEntries.length) {
    for (const ent of rootEntries) await walkEntry(ent, "", 0);
    return out;
  }
  return [...(dataTransfer?.files || [])];
}

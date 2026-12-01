import { test } from "node:test";
import assert from "node:assert/strict";
import zlib from "node:zlib";
import { apiUrl, indexManifest } from "../../lib/api.js";
import { shouldShowOnboarding } from "../../features/Onboarding.js";
import { copyLinkNotice } from "../../features/More.js";
import * as BundleHelpers from "../../features/upload/bundle.js";
import {
  isAllowedHubversePath,
  normalizeSelectedFiles,
  validateFolderSelection,
  classifyDroppedSelection,
  inferModelName,
  normalizeModelSelection,
  validateModelSelection,
  buildVzb1Bytes,
  uploadHubBundle,
  uploadSingleModel,
} from "../../features/WebUpload.js";

test("isAllowedHubversePath enforces strict Hubverse directory and extension allowlist", () => {
  assert.equal(isAllowedHubversePath("hub-config/tasks.json"), "hub-config/tasks.json");
  assert.equal(isAllowedHubversePath("hub-config/admin.json"), "hub-config/admin.json");
  assert.equal(isAllowedHubversePath("model-metadata/Team-Mod.yml"), "model-metadata/Team-Mod.yml");
  assert.equal(
    isAllowedHubversePath("model-output/Team-Mod/2025-11-22-Team-Mod.parquet"),
    "model-output/Team-Mod/2025-11-22-Team-Mod.parquet",
  );
  assert.equal(isAllowedHubversePath("target-data/oracle-output.csv"), "target-data/oracle-output.csv");
  assert.equal(
    isAllowedHubversePath("auxiliary-data/target-data-archive/target-hospital-admissions_2025-11-01.csv"),
    "auxiliary-data/target-data-archive/target-hospital-admissions_2025-11-01.csv",
  );

  for (const bad of [
    "../secret.json",
    "/etc/passwd",
    "hub-config\\tasks.json",
    "hub-config/tasks.json\0.txt",
    ".git/HEAD",
    "README.md",
    "scripts/train.py",
    "model-output/Team-Mod/run.R",
    "model-output/synthetic/2025-11-22.parquet",
    "model-output/Team-Mod/nested/too-deep.parquet",
  ]) {
    assert.equal(isAllowedHubversePath(bad), null, `expected rejection for ${bad}`);
  }
});

test("normalizeSelectedFiles strips root folder name, filters noise, and flags structural errors", () => {
  const validFolder = normalizeSelectedFiles([
    { webkitRelativePath: "my-flu-hub/README.md", size: 500 },
    { webkitRelativePath: "my-flu-hub/.git/config", size: 200 },
    { webkitRelativePath: "my-flu-hub/hub-config/tasks.json", size: 1024 },
    { webkitRelativePath: "my-flu-hub/model-metadata/Team-Alpha.yml", size: 300 },
    { webkitRelativePath: "my-flu-hub/model-output/Team-Alpha/2025-11-22-Team-Alpha.parquet", size: 4096 },
    { webkitRelativePath: "my-flu-hub/target-data/oracle-output.csv", size: 800 },
  ]);
  assert.equal(validFolder.valid, true);
  assert.equal(validFolder.hubName, "my-flu-hub");
  assert.equal(validFolder.included.length, 4);
  assert.equal(validFolder.skippedCount, 2);
  assert.equal(validFolder.modelCount, 1);
  assert.equal(validFolder.totalBytes, 1024 + 300 + 4096 + 800);

  // Subfolder mistakenly chosen instead of hub root
  const wrongLevel = normalizeSelectedFiles([
    { webkitRelativePath: "hub-config/tasks.json", size: 1024 },
    { webkitRelativePath: "hub-config/admin.json", size: 256 },
  ]);
  assert.equal(wrongLevel.valid, false);
  assert.match(wrongLevel.error, /top-level hub folder/i);

  // Random non-Hubverse directory
  const unrelated = normalizeSelectedFiles([
    { webkitRelativePath: "photos/vacation.jpg", size: 10000 },
    { webkitRelativePath: "photos/notes.txt", size: 200 },
  ]);
  assert.equal(unrelated.valid, false);
  assert.match(unrelated.error, /does not match Hubverse/i);
});

test("validateFolderSelection enforces max file count and uncompressed byte cap", () => {
  const okSummary = { valid: true, included: [{}, {}], totalBytes: 5000 };
  assert.equal(validateFolderSelection(okSummary, { max_files: 10, max_uncompressed_bytes: 10000 }).ok, true);

  const tooMany = validateFolderSelection(okSummary, { max_files: 1, max_uncompressed_bytes: 10000 });
  assert.equal(tooMany.ok, false);
  assert.match(tooMany.error, /Too many files/);

  const tooBig = validateFolderSelection(okSummary, { max_files: 10, max_uncompressed_bytes: 1000 });
  assert.equal(tooBig.ok, false);
  assert.match(tooBig.error, /exceeds/);
});

test("buildVzb1Bytes emits exact little-endian VZB1 frame sequence", () => {
  const recA = { relPath: "hub-config/tasks.json", bytes: new Uint8Array([123, 125]) };
  const recB = { relPath: "target-data/oracle.csv", bytes: Buffer.from("a,b\n1,2\n") };
  const frame = buildVzb1Bytes([recA, recB]);
  const gz = zlib.gzipSync(frame);
  const raw = zlib.gunzipSync(gz);

  assert.equal(raw.subarray(0, 4).toString("utf8"), "VZB1");
  const dv = new DataView(raw.buffer, raw.byteOffset, raw.byteLength);
  let pos = 4;

  const lenA = dv.getUint32(pos, true);
  pos += 4;
  assert.equal(raw.subarray(pos, pos + lenA).toString("utf8"), recA.relPath);
  pos += lenA;
  const bodyLenA = Number(dv.getBigUint64(pos, true));
  pos += 8;
  assert.deepEqual(raw.subarray(pos, pos + bodyLenA), Buffer.from(recA.bytes));
  pos += bodyLenA;

  const lenB = dv.getUint32(pos, true);
  pos += 4;
  assert.equal(raw.subarray(pos, pos + lenB).toString("utf8"), recB.relPath);
  pos += lenB;
  const bodyLenB = Number(dv.getBigUint64(pos, true));
  pos += 8;
  assert.equal(raw.subarray(pos, pos + bodyLenB).toString("utf8"), "a,b\n1,2\n");
  pos += bodyLenB;

  assert.equal(dv.getUint32(pos, true), 0);
  assert.equal(pos + 4, raw.length);
});

test("apiUrl leaves /api/web/* paths global (no workspace param appended)", () => {
  assert.equal(apiUrl("/api/web/status"), "/api/web/status");
  assert.equal(apiUrl("/api/web/upload"), "/api/web/upload");
});

test("shouldShowOnboarding only triggers on fresh web visits without deep links", () => {
  const webMan = { mode: "web", empty: false };
  assert.equal(shouldShowOnboarding(webMan, { seen: false, search: "", hash: "" }), true);
  assert.equal(shouldShowOnboarding(webMan, { seen: true, search: "", hash: "" }), false);
  assert.equal(shouldShowOnboarding(webMan, { seen: false, search: "?hub=remote_flusight", hash: "" }), false);
  assert.equal(shouldShowOnboarding(webMan, { seen: false, search: "", hash: "#globe" }), false);
  assert.equal(shouldShowOnboarding({ mode: "local", empty: false }, { seen: false, search: "", hash: "" }), false);
  assert.equal(shouldShowOnboarding({ mode: "web", empty: true }, { seen: false, search: "", hash: "" }), false);
});

test("single-model helpers classify, infer model names, normalize files, and validate conflicts", () => {
  assert.equal(
    classifyDroppedSelection([
      { relPath: "my-hub/hub-config/tasks.json", size: 100 },
      { relPath: "my-hub/model-output/Team-A/2025-11-22-Team-A.parquet", size: 500 },
    ]),
    "hub",
  );
  assert.equal(
    classifyDroppedSelection([
      { relPath: "Team-Cool/2025-11-22-Team-Cool.parquet", size: 500 },
      { relPath: "Team-Cool/Team-Cool.yml", size: 100 },
    ]),
    "model",
  );

  assert.equal(inferModelName([{ relPath: "MyLab-Model/2025-11-22-MyLab-Model.csv", name: "2025-11-22-MyLab-Model.csv" }]), "MyLab-Model");
  assert.equal(inferModelName([{ name: "2025-11-22-Direct-File.parquet" }]), "Direct-File");

  const ok = normalizeModelSelection([
    { relPath: "Team-Solo/2025-11-22-Team-Solo.csv.gz", size: 1200 },
    { relPath: "Team-Solo/README.md", size: 100 },
  ]);
  assert.equal(ok.valid, true);
  assert.equal(ok.forecastFiles.length, 1);
  assert.equal(ok.metadataFile, null);
  assert.equal(ok.skippedCount, 1);

  const multiYml = normalizeModelSelection([
    { name: "pred.csv", size: 500 },
    { name: "a.yml", size: 50 },
    { name: "b.yaml", size: 50 },
  ]);
  assert.equal(multiYml.valid, false);
  assert.match(multiYml.error, /Multiple \.yml/);

  const noForecasts = normalizeModelSelection([{ name: "only.yml", size: 50 }]);
  assert.equal(noForecasts.valid, false);
  assert.match(noForecasts.error, /forecast file/);

  const conflict = validateModelSelection(ok, {
    modelName: "Team-Solo",
    existingModels: ["Team-Solo"],
    hubId: "remote_flusight",
    limits: { max_files: 10, max_uncompressed_bytes: 100000, max_ephem_models: 10 },
  });
  assert.equal(conflict.ok, false);
  assert.equal(conflict.conflict, true);
  assert.equal(conflict.suggestedName, "Team-Solo_2");

  const overCount = validateModelSelection(ok, {
    modelName: "Team-Fresh",
    existingModels: [],
    uploadedModels: [{ hub_id: "remote_flusight", model_id: "m1" }],
    hubId: "remote_flusight",
    limits: { max_files: 10, max_uncompressed_bytes: 100000, ephem_max_models_per_session: 1 },
    usage: { tier: "ephem", ownedModelCount: 1 },
  });
  assert.equal(overCount.ok, false);
  assert.match(overCount.error, /Session limit reached/);

  const overPersistent = validateModelSelection(ok, {
    modelName: "Team-Fresh",
    existingModels: [],
    uploadedModels: [],
    hubId: "remote_flusight",
    limits: { max_files: 10, max_uncompressed_bytes: 100000, user_max_models: 2 },
    usage: { tier: "persistent", ownedModelCount: 2 },
  });
  assert.equal(overPersistent.ok, false);
  assert.match(overPersistent.error, /Account limit reached/);

  const valid = validateModelSelection(ok, {
    modelName: "Team-Fresh",
    existingModels: ["Other"],
    hubId: "remote_flusight",
    limits: { max_files: 10, max_uncompressed_bytes: 100000, max_ephem_models: 10 },
  });
  assert.equal(valid.ok, true);
  assert.equal(valid.cleanName, "Team-Fresh");
});

test("single-model uploader supports model output folders, nested round/season folders, and rejects multi-model containers", () => {
  // 1. Standard Hubverse model folder `UMass-AR2/*.csv`
  const modelFolder = [
    { webkitRelativePath: "UMass-AR2/2025-11-22-UMass-AR2.csv", size: 4096 },
    { webkitRelativePath: "UMass-AR2/2025-11-29-UMass-AR2.csv", size: 4096 },
    { webkitRelativePath: "UMass-AR2/NOTES.txt", size: 120 },
  ];
  assert.equal(classifyDroppedSelection(modelFolder), "model");
  assert.equal(inferModelName(modelFolder), "UMass-AR2");
  const normFolder = normalizeModelSelection(modelFolder);
  assert.equal(normFolder.valid, true);
  assert.equal(normFolder.folderName, "UMass-AR2");
  assert.equal(normFolder.inferredName, "UMass-AR2");
  assert.equal(normFolder.forecastFiles.length, 2);
  assert.equal(normFolder.skippedCount, 1);

  // 2. Single-model folder organized with season and date subfolders
  const nestedModel = [
    { relPath: "MyModel/2024-2025/2024-11-02.csv", size: 1200 },
    { relPath: "MyModel/2025-11-22/pred.parquet", size: 2200 },
  ];
  assert.equal(classifyDroppedSelection(nestedModel), "model");
  const normNested = normalizeModelSelection(nestedModel);
  assert.equal(normNested.valid, true);
  assert.equal(normNested.folderName, "MyModel");
  assert.equal(normNested.inferredName, "MyModel");
  assert.deepEqual(
    normNested.forecastFiles.map((f) => f.relPath).sort(),
    ["forecasts/2024-2025/2024-11-02.csv", "forecasts/2025-11-22/pred.parquet"],
  );

  // 3. Submission folder containing a single model under `model-output/` + `model-metadata/`
  const submissionFolder = [
    { relPath: "submission/model-output/Team-X/2025-11-22.parquet", size: 3000 },
    { relPath: "submission/model-metadata/Team-X.yml", size: 200 },
  ];
  assert.equal(classifyDroppedSelection(submissionFolder), "model");
  assert.equal(inferModelName(submissionFolder), "Team-X");
  const normSub = normalizeModelSelection(submissionFolder);
  assert.equal(normSub.valid, true);
  assert.equal(normSub.inferredName, "Team-X");
  assert.equal(normSub.metadataFile?.relPath, "metadata.yml");
  assert.equal(normSub.forecastFiles[0]?.relPath, "forecasts/Team-X/2025-11-22.parquet");

  // 4. Selecting `model-output/` containing a single child model infers the child model name
  const singleOutDir = [
    { relPath: "model-output/Team-SoloFolder/2025-11-22-Team-SoloFolder.csv", size: 1500 },
  ];
  assert.equal(classifyDroppedSelection(singleOutDir), "model");
  assert.equal(inferModelName(singleOutDir), "Team-SoloFolder");
  assert.equal(normalizeModelSelection(singleOutDir).valid, true);

  // 5. Selecting `model-output/` containing multiple distinct model directories fails with clear guidance
  const multiOutDir = [
    { relPath: "model-output/Team-One/2025-11-22.csv", size: 1500 },
    { relPath: "model-output/Team-Two/2025-11-22.csv", size: 1500 },
  ];
  const normMulti = normalizeModelSelection(multiOutDir);
  assert.equal(normMulti.valid, false);
  assert.match(normMulti.error, /multiple model directories/i);
});

test("copyLinkNotice warns on uploaded models, synthetic ensembles, and private hubs in web mode", () => {
  const pubMan = indexManifest({
    mode: "web",
    hub_id: "remote_flusight",
    models: [
      { id: "Hub-M", source: "repo" },
      { id: "Up-M", source: "uploaded" },
      { id: "synth_1", source: "synthetic" },
    ],
  });
  assert.equal(copyLinkNotice(pubMan, ["Hub-M"]), "Link copied");
  assert.match(copyLinkNotice(pubMan, ["Hub-M", "Up-M"]), /uploaded models stay in your session/i);
  assert.match(copyLinkNotice(pubMan, ["Hub-M", "synth_1"]), /combined ensembles stay in your session/i);

  const privMan = indexManifest({ mode: "web", hub_id: "ephem_0123456789ab_demo", models: [] });
  assert.match(copyLinkNotice(privMan, []), /private hub/i);
  assert.equal(typeof uploadHubBundle, "function");
  assert.equal(typeof uploadSingleModel, "function");
  assert.equal(isAllowedHubversePath, BundleHelpers.isAllowedHubversePath);
});

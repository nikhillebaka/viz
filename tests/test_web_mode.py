import gzip
import http.cookies
import io
import json
import os
from pathlib import Path
import shutil
import socketserver
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

from core._bootstrap import ensure_viz_package

ensure_viz_package()

import polars as pl
import server
from viz.core.ingest import (
    SingleModelIncompatibleError,
    SingleModelTooLargeError,
    decompress_gzip_bounded,
    inspect_parquet_limits,
)
from viz.core.overlay import OverlayModel, RequestOverlay, request_overlay_scope
from viz.core.synthetic_ensemble import SyntheticEnsembleConfig, ensemble_owner_scope
from viz.core.yaml_lite import MetadataValidationError, parse_yaml_mapping, validate_metadata_yaml_text
from viz.core.workspace import HubManager
from viz.remote.hubs import BUILTIN_HUBS
from viz.web.auth import RequestIdentity, auth_public_info, hash_identity, resolve_request_user
from viz.web.bundle import (
    UploadIncompatibleError,
    UploadTooLargeError,
    UploadValidationError,
    compact_uploaded_csvs,
    extract_vzb1_stream,
    validate_extracted_hub,
    validate_hubverse_relpath,
)
from viz.web.config import WebConfig
from viz.web.sessions import WebWorkspaceStore


def _pack_vzb1(entries: list[tuple[str, bytes]], *, compress: bool = True) -> bytes:
    buf = bytearray(b"VZB1")
    for rel_path, body in entries:
        p = rel_path.encode("utf-8")
        buf.extend(struct.pack("<I", len(p)))
        buf.extend(p)
        buf.extend(struct.pack("<Q", len(body)))
        buf.extend(body)
    buf.extend(struct.pack("<I", 0))
    raw = bytes(buf)
    return gzip.compress(raw, compresslevel=6) if compress else raw


def _sample_hub_entries() -> list[tuple[str, bytes]]:
    admin = json.dumps({
        "name": "Test Epi Hub",
        "maintainer": "Epi Team",
        "repository": {"owner": "example", "name": "test-epi-hub"},
    }).encode("utf-8")
    tasks = json.dumps({
        "schema_version": "https://raw.githubusercontent.com/hubverse-org/schemas/main/v3.0.1/tasks-schema.json",
        "rounds": [{
            "round_id_from_variable": True,
            "round_id": "reference_date",
            "model_tasks": [{
                "task_ids": {
                    "reference_date": {"required": ["2025-11-22"], "optional": None},
                    "target": {"required": ["wk inc flu hosp"], "optional": None},
                    "horizon": {"required": [0, 1], "optional": [2]},
                    "location": {"required": ["US", "25"], "optional": None},
                },
                "output_type": {
                    "quantile": {
                        "output_type_id": {"required": [0.025, 0.25, 0.5, 0.75, 0.975]},
                        "value": {"type": "double", "minimum": 0},
                    }
                },
                "target_metadata": [{
                    "target_id": "wk inc flu hosp",
                    "target_name": "Weekly incident flu hospitalizations",
                    "target_units": "count",
                    "target_keys": {"target": "wk inc flu hosp"},
                    "target_type": "discrete",
                    "is_step_ahead": True,
                    "time_unit": "week",
                }],
            }],
        }],
    }).encode("utf-8")

    fc_csv = (
        "reference_date,target,horizon,target_end_date,location,output_type,output_type_id,value\n"
        "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.025,10\n"
        "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.25,14\n"
        "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.5,18\n"
        "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.75,24\n"
        "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.975,32\n"
        "2025-11-22,wk inc flu hosp,1,2025-11-29,25,quantile,0.025,12\n"
        "2025-11-22,wk inc flu hosp,1,2025-11-29,25,quantile,0.25,16\n"
        "2025-11-22,wk inc flu hosp,1,2025-11-29,25,quantile,0.5,22\n"
        "2025-11-22,wk inc flu hosp,1,2025-11-29,25,quantile,0.75,29\n"
        "2025-11-22,wk inc flu hosp,1,2025-11-29,25,quantile,0.975,38\n"
    ).encode("utf-8")

    oracle_csv = (
        "as_of,target,target_end_date,location,output_type,oracle_value\n"
        "2025-12-06,wk inc flu hosp,2025-11-15,25,quantile,15\n"
        "2025-12-06,wk inc flu hosp,2025-11-22,25,quantile,19\n"
        "2025-12-06,wk inc flu hosp,2025-11-29,25,quantile,21\n"
    ).encode("utf-8")

    locs_csv = (
        "abbreviation,location,location_name,population,count_rate1per100k\n"
        "US,US,US,331449281,3.31449281\n"
        "MA,25,Massachusetts,7029917,0.07029917\n"
    ).encode("utf-8")

    meta_yml = b"team_name: Test\nmodel_name: ModelA\nmodel_abbr: Test-ModelA\n"

    return [
        ("hub-config/admin.json", admin),
        ("hub-config/tasks.json", tasks),
        ("auxiliary-data/locations.csv", locs_csv),
        ("model-metadata/Test-ModelA.yml", meta_yml),
        ("model-output/Test-ModelA/2025-11-22-Test-ModelA.csv", fc_csv),
        ("target-data/oracle-output.csv", oracle_csv),
    ]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TestWebModeSecurityAndWorkspaces(unittest.TestCase):
    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="viz_web_test_"))
        self.data_dir = self._tmp / "data"
        self.scratch_dir = self._tmp / "scratch"
        self.data_dir.mkdir(parents=True)
        self.scratch_dir.mkdir(parents=True)
        self._orig_env = os.environ.copy()
        self._prev_mgr = server.HUB_MANAGER
        self._prev_handler_mgr = server.SandboxRequestHandler.hub_manager

    def tearDown(self):
        server.HUB_MANAGER = self._prev_mgr
        server.SandboxRequestHandler.hub_manager = self._prev_handler_mgr
        os.environ.clear()
        os.environ.update(self._orig_env)
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _start_web_server(self, extra_env: dict[str, str] | None = None):
        os.environ["VIZ_MODE"] = "web"
        os.environ["VIZ_DATA_DIR"] = str(self.data_dir)
        os.environ["VIZ_SCRATCH_DIR"] = str(self.scratch_dir)
        os.environ["VIZ_AUTO_SYNC"] = "0"
        if extra_env:
            os.environ.update(extra_env)

        mgr = HubManager(data_dir=self.data_dir, mode="web", include_enclosing=False)
        server.HUB_MANAGER = mgr
        server.SandboxRequestHandler.hub_manager = mgr
        socketserver.ThreadingTCPServer.allow_reuse_address = True
        httpd = server.BoundedThreadingTCPServer(("127.0.0.1", 0), server.SandboxRequestHandler, max_workers=8)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return mgr, httpd, port

    def _http(self, method: str, port: int, path: str, body: bytes | None = None, headers: dict | None = None):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, method=method)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(req, timeout=10) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers.items()), err.read()

    # ---- bundle path & stream security ----

    def test_validate_hubverse_relpath_strict_allowlist(self):
        self.assertEqual(validate_hubverse_relpath("hub-config/tasks.json"), "hub-config/tasks.json")
        self.assertEqual(
            validate_hubverse_relpath("model-output/Team-Mod/2025-11-22-Team-Mod.parquet"),
            "model-output/Team-Mod/2025-11-22-Team-Mod.parquet",
        )
        self.assertEqual(validate_hubverse_relpath("model-metadata/Team-Mod.yml"), "model-metadata/Team-Mod.yml")
        self.assertEqual(validate_hubverse_relpath("target-data/oracle-output.csv"), "target-data/oracle-output.csv")
        self.assertEqual(
            validate_hubverse_relpath("auxiliary-data/target-data-archive/target-hospital-admissions_2025-11-01.csv"),
            "auxiliary-data/target-data-archive/target-hospital-admissions_2025-11-01.csv",
        )

        bad_paths = [
            "../etc/passwd",
            "model-output/../../evil.parquet",
            "/etc/passwd",
            "hub-config\\tasks.json",
            "model-output/Team-Mod/evil\x00.parquet",
            "model-output/Team-Mod/run.py",
            "model-output/Team-Mod/script.sh",
            ".git/config",
            "model-output/.hidden/a.parquet",
            "model-output/synthetic/2025-11-22.parquet",
            "src/app.py",
            "README.md",
            "index.html",
        ]
        for p in bad_paths:
            self.assertIsNone(validate_hubverse_relpath(p), f"expected rejection for {p!r}")

    def test_vzb1_rejects_traversal_and_gzip_bombs(self):
        cfg = WebConfig.from_env(self.data_dir)
        # Disallowed file path inside archive
        evil_payload = _pack_vzb1([("../etc/passwd", b"root:x:0:0")], compress=True)
        with self.assertRaises(UploadValidationError):
            extract_vzb1_stream(io.BytesIO(evil_payload), len(evil_payload), self.scratch_dir / "stage1", cfg, is_gzip=True)

        # Bad magic
        bad_magic = gzip.compress(b"NOT_VZB1_PAYLOAD")
        with self.assertRaises(UploadValidationError):
            extract_vzb1_stream(io.BytesIO(bad_magic), len(bad_magic), self.scratch_dir / "stage2", cfg, is_gzip=True)

        # Zip bomb bounded during streaming decompression (small uncompressed cap)
        os.environ["VIZ_UPLOAD_MAX_UNCOMPRESSED_MB"] = "1"
        small_cfg = WebConfig.from_env(self.data_dir)
        bomb = _pack_vzb1([("target-data/huge.csv", b"0" * (2 * 1024 * 1024))], compress=True)
        self.assertLess(len(bomb), small_cfg.max_compressed_bytes)
        with self.assertRaises(UploadTooLargeError):
            extract_vzb1_stream(io.BytesIO(bomb), len(bomb), self.scratch_dir / "stage3", small_cfg, is_gzip=True)

        # Incompatible tasks.json rejected with 422-mapped UploadIncompatibleError
        bad_tasks = json.dumps({"rounds": []}).encode("utf-8")
        incompat = _pack_vzb1([
            ("hub-config/tasks.json", bad_tasks),
            ("target-data/oracle-output.csv", b"target_end_date,location,oracle_value\n2025-11-22,25,10\n"),
        ], compress=False)
        stage4 = self.scratch_dir / "stage4"
        extract_vzb1_stream(io.BytesIO(incompat), len(incompat), stage4, cfg, is_gzip=False)
        with self.assertRaises(UploadIncompatibleError):
            validate_extracted_hub(stage4)

    # ---- Tier 1 HTTP upload, isolation, security headers, TTL ----

    def test_ephemeral_upload_isolation_ttl_and_security_headers(self):
        mgr, httpd, port = self._start_web_server({"VIZ_UPLOAD_RATE_PER_MIN": "3"})
        try:
            # 1. Health / ready probes + CSP security headers
            st, hdrs, raw = self._http("GET", port, "/healthz")
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["ok"], True)
            self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(hdrs.get("X-Frame-Options"), "SAMEORIGIN")
            csp = hdrs.get("Content-Security-Policy", "")
            self.assertIn("script-src 'self'", csp)
            self.assertNotIn("'unsafe-inline' 'self'", csp.split("script-src", 1)[1].split(";", 1)[0])
            self.assertNotIn("Access-Control-Allow-Origin", hdrs)

            st_r, _, raw_r = self._http("GET", port, "/readyz")
            self.assertEqual(st_r, 200)
            self.assertTrue(json.loads(raw_r)["ready"])

            # 2. Missing X-Viz-Upload fails CSRF check
            payload = _pack_vzb1(_sample_hub_entries(), compress=True)
            st_nohdr, _, _ = self._http(
                "POST",
                port,
                "/api/web/upload",
                body=payload,
                headers={"Content-Type": "application/octet-stream", "Content-Encoding": "gzip"},
            )
            self.assertEqual(st_nohdr, 400)

            # 3. Upload valid Hubverse folder ephemerally (with X-Forwarded-Proto: https -> Secure cookie)
            st_up, up_hdrs, up_raw = self._http(
                "POST",
                port,
                "/api/web/upload",
                body=payload,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Encoding": "gzip",
                    "X-Viz-Upload": "1",
                    "X-Viz-Hub-Name": "My%20Local%20Hub",
                    "X-Forwarded-Proto": "https",
                },
            )
            self.assertEqual(st_up, 201, up_raw.decode("utf-8", "replace"))
            set_cookie = up_hdrs.get("Set-Cookie", "")
            self.assertIn("viz_sid=", set_cookie)
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=Lax", set_cookie)
            self.assertIn("Secure", set_cookie)
            jar = http.cookies.SimpleCookie()
            jar.load(set_cookie)
            cookie_hdr = f"viz_sid={jar['viz_sid'].value}"

            hub_info = json.loads(up_raw)["hub"]
            hid = hub_info["id"]
            self.assertTrue(hid.startswith("ephem_"))

            # 4. Owner can query manifest, forecast, metrics, status (with Cache-Control: private, no-store)
            for ep in (
                f"/api/next/manifest?workspace={hid}",
                f"/api/forecast?workspace={hid}&target=wk%20inc%20flu%20hosp&location=25&date=2025-11-22&models=Test-ModelA",
                f"/api/next/metrics?workspace={hid}&target=wk%20inc%20flu%20hosp&location=25&season=2025-2026&horizons=0,1",
                "/api/web/status",
            ):
                st_ok, h_ok, _ = self._http("GET", port, ep, headers={"Cookie": cookie_hdr})
                self.assertEqual(st_ok, 200, f"failed endpoint {ep}")
                self.assertEqual(h_ok.get("Cache-Control"), "private, no-store")

            # 5. Another visitor / no cookie gets 404 and private hub never leaks into global catalog/workspace
            st_anon, _, _ = self._http("GET", port, f"/api/next/manifest?workspace={hid}")
            self.assertEqual(st_anon, 404)
            st_other, _, _ = self._http(
                "GET", port, f"/api/next/manifest?workspace={hid}", headers={"Cookie": "viz_sid=DifferentSessionToken123456"}
            )
            self.assertEqual(st_other, 404)

            _, _, raw_cat = self._http("GET", port, "/api/next/catalog")
            self.assertNotIn(hid, json.dumps(json.loads(raw_cat)))
            _, _, raw_ws = self._http("GET", port, "/api/workspace")
            self.assertNotIn(hid, json.dumps(json.loads(raw_ws)))

            # 6. Rate limiting triggers 429 on rapid bursts (rate limit = 3/min; upload #2 & #3 ok, #4 triggers 429)
            for idx in range(2):
                st_burst, _, _ = self._http(
                    "POST",
                    port,
                    "/api/web/upload",
                    body=payload,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Encoding": "gzip",
                        "X-Viz-Upload": "1",
                        "Cookie": cookie_hdr,
                    },
                )
                self.assertEqual(st_burst, 201, f"burst {idx} failed")

            st_429, _, _ = self._http(
                "POST",
                port,
                "/api/web/upload",
                body=payload,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Encoding": "gzip",
                    "X-Viz-Upload": "1",
                    "Cookie": cookie_hdr,
                },
            )
            self.assertEqual(st_429, 429)

            # 7. TTL reaper deletes expired ephemeral folders & evicts private HubContext
            reaped = mgr.web_store.reap_expired(now=9e12)
            self.assertGreaterEqual(reaped, 1)
            st_exp, _, _ = self._http("GET", port, f"/api/next/manifest?workspace={hid}", headers={"Cookie": cookie_hdr})
            self.assertEqual(st_exp, 404)

            # 8. Multi-chunk (>400 KiB) upload streams cleanly without BufferError
            big_csv_rows = "\n".join(
                f"2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.5,{i}" for i in range(9000)
            )
            big_fc = (
                "reference_date,target,horizon,target_end_date,location,output_type,output_type_id,value\n"
                + big_csv_rows + "\n"
            ).encode("utf-8")
            self.assertGreater(len(big_fc), 400_000)
            large_payload = _pack_vzb1([
                e if not e[0].startswith("model-output/") else (e[0], big_fc)
                for e in _sample_hub_entries()
            ], compress=True)
            multi_stage = self.scratch_dir / "stage_multi"
            m_stats = extract_vzb1_stream(
                io.BytesIO(large_payload),
                len(large_payload),
                multi_stage,
                WebConfig.from_env(self.data_dir),
                is_gzip=True,
            )
            self.assertGreater(m_stats.extracted_bytes, 400_000)
            self.assertEqual((multi_stage / "model-output/Test-ModelA/2025-11-22-Test-ModelA.csv").read_bytes(), big_fc)

            # 9. Scheduler telemetry covers all BUILTIN_HUBS dynamically
            tele = mgr.web_scheduler.get_telemetry()
            self.assertEqual([h["id"] for h in tele["hubs"]], [s.id for s in BUILTIN_HUBS])
        finally:
            httpd.shutdown()
            httpd.server_close()

    # ---- Tier 2 SSO proxy trust gating, hot/cold compression & quotas ----

    def test_sso_proxy_trust_gating_hot_cold_archival_and_quotas(self):
        # 1. With VIZ_TRUST_PROXY_AUTH=0, forged proxy headers MUST be ignored
        untrusted_cfg = WebConfig.from_env(self.data_dir)
        self.assertIsNone(
            resolve_request_user({"X-Auth-Request-Email": "attacker@umass.edu", "X-Auth-Request-User": "attacker"}, untrusted_cfg)
        )

        # 2. Launch with VIZ_TRUST_PROXY_AUTH=1 and VIZ_PROXY_SECRET (fails closed without secret)
        proxy_secret = "test-proxy-secret"
        mgr, httpd, port = self._start_web_server({
            "VIZ_TRUST_PROXY_AUTH": "1",
            "VIZ_PROXY_SECRET": proxy_secret,
            "VIZ_SSO_LOGIN_URL": "/oauth2/start",
            "VIZ_USER_MAX_HUBS": "2",
        })
        try:
            payload = _pack_vzb1(_sample_hub_entries(), compress=True)
            # Missing or wrong proxy secret fails closed even when X-Auth-Request-Email is set
            for bad_hdr in (
                {"X-Auth-Request-Email": "alice@umass.edu"},
                {"X-Auth-Request-Email": "alice@umass.edu", "X-Viz-Proxy-Secret": "wrong-secret"},
            ):
                st_bad, _, raw_bad = self._http("GET", port, "/api/web/status", headers=bad_hdr)
                self.assertEqual(st_bad, 200)
                self.assertFalse(json.loads(raw_bad)["auth"]["authenticated"])

            # Anonymous caller trying tier=persistent gets 401
            st_401, _, _ = self._http(
                "POST",
                port,
                "/api/web/upload",
                body=payload,
                headers={
                    "X-Auth-Request-Email": "alice@umass.edu",
                    "Content-Type": "application/octet-stream",
                    "Content-Encoding": "gzip",
                    "X-Viz-Upload": "1",
                    "X-Viz-Storage-Tier": "persistent",
                },
            )
            self.assertEqual(st_401, 401)

            # Authenticated User A (with valid proxy secret) uploads to persistent tier
            hdr_a = {
                "X-Auth-Request-Email": "alice@umass.edu",
                "X-Auth-Request-Preferred-Username": "Alice",
                "X-Viz-Proxy-Secret": proxy_secret,
            }
            st_a, _, raw_a = self._http(
                "POST",
                port,
                "/api/web/upload",
                body=payload,
                headers={
                    **hdr_a,
                    "Content-Type": "application/octet-stream",
                    "Content-Encoding": "gzip",
                    "X-Viz-Upload": "1",
                    "X-Viz-Storage-Tier": "persistent",
                    "X-Viz-Hub-Name": "Alice Research Hub",
                },
            )
            self.assertEqual(st_a, 201, raw_a.decode("utf-8", "replace"))
            hub_a = json.loads(raw_a)["hub"]
            hid_a = hub_a["id"]
            self.assertTrue(hid_a.startswith("user_"))
            self.assertEqual(hub_a["state"], "hot")

            # Authenticated User B cannot access User A's persistent hub
            hdr_b = {"X-Auth-Request-Email": "bob@github.com", "X-Viz-Proxy-Secret": proxy_secret}
            st_b, _, _ = self._http("GET", port, f"/api/next/manifest?workspace={hid_a}", headers=hdr_b)
            self.assertEqual(st_b, 404)

            # Delete blocked for User B (404)
            st_del_b, _, _ = self._http(
                "POST",
                port,
                "/api/web/workspaces/delete",
                body=json.dumps({"id": hid_a}).encode("utf-8"),
                headers={**hdr_b, "Content-Type": "application/json"},
            )
            self.assertEqual(st_del_b, 404)

            # Trigger cold compression after >24h idle
            user_hash_a = hash_identity("alice@umass.edu")
            ws_dir = next((self.data_dir / "users" / user_hash_a).iterdir())
            archived_n = mgr.web_store.archive_cold_workspaces(now=9e12)
            self.assertEqual(archived_n, 1)
            self.assertTrue((ws_dir / "archive.tar.gz").is_file())
            self.assertFalse((ws_dir / "hub").exists())

            # Next access by User A transparently wakes cold archive & returns valid manifest
            st_wake, _, raw_wake = self._http("GET", port, f"/api/next/manifest?workspace={hid_a}", headers=hdr_a)
            self.assertEqual(st_wake, 200)
            man = json.loads(raw_wake)
            self.assertEqual(man["hub_id"], hid_a)
            self.assertTrue((ws_dir / "hub").is_dir())

            # Upload 2nd hub ok; 3rd exceeds VIZ_USER_MAX_HUBS=2 -> 413
            st_a2, _, _ = self._http(
                "POST",
                port,
                "/api/web/upload",
                body=payload,
                headers={
                    **hdr_a,
                    "Content-Type": "application/octet-stream",
                    "Content-Encoding": "gzip",
                    "X-Viz-Upload": "1",
                    "X-Viz-Storage-Tier": "persistent",
                    "X-Viz-Hub-Name": "Hub 2",
                },
            )
            self.assertEqual(st_a2, 201)
            st_a3, _, _ = self._http(
                "POST",
                port,
                "/api/web/upload",
                body=payload,
                headers={
                    **hdr_a,
                    "Content-Type": "application/octet-stream",
                    "Content-Encoding": "gzip",
                    "X-Viz-Upload": "1",
                    "X-Viz-Storage-Tier": "persistent",
                    "X-Viz-Hub-Name": "Hub 3",
                },
            )
            self.assertEqual(st_a3, 413)

            # Owner can delete persistent hub cleanly
            st_del_a, _, _ = self._http(
                "POST",
                port,
                "/api/web/workspaces/delete",
                body=json.dumps({"id": hid_a}).encode("utf-8"),
                headers={**hdr_a, "Content-Type": "application/json"},
            )
            self.assertEqual(st_del_a, 200)
            st_gone, _, _ = self._http("GET", port, f"/api/next/manifest?workspace={hid_a}", headers=hdr_a)
            self.assertEqual(st_gone, 404)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_auth_public_info_hides_when_unconfigured(self):
        cfg = WebConfig.from_env(self.data_dir)
        info = auth_public_info(None, cfg)
        self.assertFalse(info["enabled"])
        self.assertFalse(info["authenticated"])

    def test_compact_uploaded_csvs_converts_and_shrinks(self):
        stage = self.scratch_dir / "compact_stage"
        entries = list(_sample_hub_entries())
        big_csv = (
            "reference_date,target,horizon,target_end_date,location,output_type,output_type_id,value\n"
            + "\n".join(f"2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.5,{i * 1.5}" for i in range(4000))
            + "\n"
        ).encode("utf-8")
        entries = [
            e if not e[0].startswith("model-output/") else (e[0], big_csv)
            for e in entries
        ]
        for rel, body in entries:
            p = stage / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(body)

        raw_bytes = sum(p.stat().st_size for p in stage.rglob("*") if p.is_file())
        final_bytes = compact_uploaded_csvs(stage)
        self.assertLess(final_bytes, raw_bytes // 3)
        self.assertFalse((stage / "model-output/Test-ModelA/2025-11-22-Test-ModelA.csv").exists())
        pq = stage / "model-output/Test-ModelA/2025-11-22-Test-ModelA.parquet"
        self.assertTrue(pq.is_file())
        self.assertEqual(len(pl.read_parquet(pq)), 4000)
        self.assertTrue((stage / "target-data/oracle-output.csv").is_file())

    def test_web_per_session_synthetic_ensembles_and_isolation(self):
        # Populate a 2-model synced public hub under data/remote/flusight
        hub_dir = self.data_dir / "remote" / "flusight"
        entries = list(_sample_hub_entries())
        fc_b = (
            "reference_date,target,horizon,target_end_date,location,output_type,output_type_id,value\n"
            "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.025,20\n"
            "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.25,26\n"
            "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.5,32\n"
            "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.75,40\n"
            "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.975,52\n"
            "2025-11-22,wk inc flu hosp,1,2025-11-29,25,quantile,0.025,22\n"
            "2025-11-22,wk inc flu hosp,1,2025-11-29,25,quantile,0.25,28\n"
            "2025-11-22,wk inc flu hosp,1,2025-11-29,25,quantile,0.5,34\n"
            "2025-11-22,wk inc flu hosp,1,2025-11-29,25,quantile,0.75,42\n"
            "2025-11-22,wk inc flu hosp,1,2025-11-29,25,quantile,0.975,56\n"
        ).encode("utf-8")
        entries.append(("model-metadata/Test-ModelB.yml", b"team_name: Test\nmodel_name: ModelB\nmodel_abbr: Test-ModelB\n"))
        entries.append(("model-output/Test-ModelB/2025-11-22-Test-ModelB.csv", fc_b))
        for rel, body in entries:
            p = hub_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(body)
        (hub_dir / "manifest.json").write_text(
            json.dumps({
                "version": 1,
                "files": {
                    "model-output/Test-ModelA/2025-11-22-Test-ModelA.csv": {
                        "model": "Test-ModelA",
                        "reference_date": "2025-11-22",
                        "path": "model-output/Test-ModelA/2025-11-22-Test-ModelA.csv",
                        "targets": ["wk inc flu hosp"],
                        "output_types": ["quantile"],
                    },
                    "model-output/Test-ModelB/2025-11-22-Test-ModelB.csv": {
                        "model": "Test-ModelB",
                        "reference_date": "2025-11-22",
                        "path": "model-output/Test-ModelB/2025-11-22-Test-ModelB.csv",
                        "targets": ["wk inc flu hosp"],
                        "output_types": ["quantile"],
                    },
                },
                "metadata": {},
            }),
            encoding="utf-8",
        )

        mgr, httpd, port = self._start_web_server({"VIZ_AUTO_SYNC": "0", "VIZ_UPLOAD_RATE_PER_MIN": "30"})
        try:
            # 1. Visitor A creates a synthetic ensemble (mints viz_sid automatically)
            st_c, hdr_c, raw_c = self._http(
                "POST",
                port,
                "/api/ensemble/create",
                body=json.dumps({
                    "name": "Session Mean AB",
                    "method": "mean",
                    "models": ["Test-ModelA", "Test-ModelB"],
                    "missing_policy": "flexible",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(st_c, 200, raw_c.decode("utf-8", "replace"))
            ens_id = json.loads(raw_c)["ensemble"]["id"]
            set_cookie = hdr_c.get("Set-Cookie", "")
            self.assertIn("viz_sid=", set_cookie)
            jar = http.cookies.SimpleCookie()
            jar.load(set_cookie)
            cookie_a = f"viz_sid={jar['viz_sid'].value}"

            # 2. Visitor A sees the ensemble in list, manifest, fan, and metrics with private Cache-Control
            for ep in (
                "/api/ensemble/list",
                "/api/next/manifest",
                "/api/next/fan?target=wk%20inc%20flu%20hosp&season=2025-2026&location=25",
                f"/api/next/metrics?target=wk%20inc%20flu%20hosp&season=2025-2026&location=25&models=Test-ModelA,Test-ModelB,{ens_id}",
            ):
                st, hdrs, body = self._http("GET", port, ep, headers={"Cookie": cookie_a})
                self.assertEqual(st, 200, f"{ep} failed")
                self.assertEqual(hdrs.get("Cache-Control"), "private, no-store")
                if ep == "/api/ensemble/list":
                    self.assertEqual([e["id"] for e in json.loads(body)["ensembles"]], [ens_id])
                elif ep == "/api/next/manifest":
                    mids = [m["id"] for m in json.loads(body)["models"]]
                    self.assertIn(ens_id, mids)
                elif ep.startswith("/api/next/fan"):
                    self.assertIn(ens_id.encode("utf-8"), body)
                else:
                    rows = json.loads(body)["rankings"]
                    self.assertIn(ens_id, [r["model_id"] for r in rows])

            # 3. Visitor B (no cookie or different cookie) does NOT see Visitor A's ensemble
            cookie_b = "viz_sid=OtherVisitorSessionToken12345"
            for hdr in ({}, {"Cookie": cookie_b}):
                st_l, _, raw_l = self._http("GET", port, "/api/ensemble/list", headers=hdr)
                self.assertEqual(st_l, 200)
                self.assertEqual(json.loads(raw_l)["ensembles"], [])
                st_m, _, raw_m = self._http("GET", port, "/api/next/manifest", headers=hdr)
                self.assertEqual(st_m, 200)
                self.assertNotIn(ens_id, [m["id"] for m in json.loads(raw_m)["models"]])
                st_f, _, raw_f = self._http("GET", port, "/api/next/fan?target=wk%20inc%20flu%20hosp&season=2025-2026&location=25", headers=hdr)
                self.assertEqual(st_f, 200)
                self.assertNotIn(ens_id.encode("utf-8"), raw_f)
                st_e, _, raw_e = self._http("GET", port, "/api/next/metrics?target=wk%20inc%20flu%20hosp&season=2025-2026&location=25", headers=hdr)
                self.assertEqual(st_e, 200)
                self.assertNotIn(ens_id, [r["model_id"] for r in json.loads(raw_e)["rankings"]])

            # Visitor B cannot delete Visitor A's ensemble
            st_del_b, _, _ = self._http(
                "POST",
                port,
                "/api/ensemble/delete",
                body=json.dumps({"ensemble_id": ens_id}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_b},
            )
            self.assertEqual(st_del_b, 404)

            # 4. /api/ensemble/save stays disabled (403) in web mode
            st_save, _, _ = self._http(
                "POST",
                port,
                "/api/ensemble/save",
                body=json.dumps({"ensemble_id": ens_id}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_a},
            )
            self.assertEqual(st_save, 403)

            # 5. Per-session cap enforces max 5 ensembles
            for i in range(2, 6):
                st_i, _, _ = self._http(
                    "POST",
                    port,
                    "/api/ensemble/create",
                    body=json.dumps({"name": f"Ens {i}", "method": "median", "models": ["Test-ModelA", "Test-ModelB"]}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Cookie": cookie_a},
                )
                self.assertEqual(st_i, 200)
            st_cap, _, _ = self._http(
                "POST",
                port,
                "/api/ensemble/create",
                body=json.dumps({"name": "Ens 6", "method": "median", "models": ["Test-ModelA", "Test-ModelB"]}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_a},
            )
            self.assertEqual(st_cap, 400)

            # 6. Visitor A can delete their ensemble cleanly
            st_del_a, _, _ = self._http(
                "POST",
                port,
                "/api/ensemble/delete",
                body=json.dumps({"ensemble_id": ens_id}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_a},
            )
            self.assertEqual(st_del_a, 200)
            st_m_after, _, raw_m_after = self._http("GET", port, "/api/next/manifest", headers={"Cookie": cookie_a})
            self.assertEqual(st_m_after, 200)
            self.assertNotIn(ens_id, [m["id"] for m in json.loads(raw_m_after)["models"]])

            # 7. NextData._base_stamp() keeps _truth_cache shared even when Visitor A has synthetic ensembles
            ctx = mgr.get_context()
            sid_a = jar["viz_sid"].value
            with ensemble_owner_scope(None):
                base_stamp = ctx.next_data._base_stamp()
                _ = ctx.next_data._observed("wk inc flu hosp")
            with ensemble_owner_scope(f"sid:{hash_identity(f'sid:{sid_a}')}"):
                self.assertEqual(ctx.next_data._base_stamp(), base_stamp)
                self.assertNotEqual(ctx.next_data._stamp(), base_stamp)
                _ = ctx.next_data._observed("wk inc flu hosp")
                self.assertEqual(ctx.next_data._truth_cache["wk inc flu hosp"][0], base_stamp[1:])

            # 8. Web /api/ensemble/preview enforces 30-model cap with 400
            st_prev, _, raw_prev = self._http(
                "POST",
                port,
                "/api/ensemble/preview",
                body=json.dumps({
                    "method": "median",
                    "models": [f"Model-{i}" for i in range(31)],
                    "missing_policy": "flexible",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_a},
            )
            self.assertEqual(st_prev, 400)
            self.assertFalse(json.loads(raw_prev).get("valid"))

            # 9. /next?hub=foo preserves query parameters across redirect
            opener = urllib.request.build_opener(_NoRedirect)
            with self.assertRaises(urllib.error.HTTPError) as ctx_err:
                opener.open(f"http://127.0.0.1:{port}/next?hub=remote_flusight&loc=25")
            self.assertEqual(ctx_err.exception.code, 301)
            self.assertEqual(ctx_err.exception.headers.get("Location"), "/next/?hub=remote_flusight&loc=25")

            # 10. Web-mode /api/ensemble/create rate limit returns 429 after burst
            server._ENSEMBLE_LIMITER.clear()
            for _ in range(server._MAX_ENSEMBLE_CREATE_PER_MIN):
                self.assertTrue(server._check_ensemble_create_rate("198.51.100.42"))
            self.assertFalse(server._check_ensemble_create_rate("198.51.100.42"))
            server._ENSEMBLE_LIMITER.clear()
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_compact_uppercase_csv_and_cleanup_leftovers_default(self):
        # 1. compact_uploaded_csvs handles uppercase .CSV case-insensitively via streaming Parquet
        stage = self._tmp / "upper_stage"
        m_dir = stage / "model-output" / "Team-Upper"
        m_dir.mkdir(parents=True)
        (stage / "hub-config").mkdir()
        (stage / "hub-config" / "tasks.json").write_text('{"schema_version":"v3.0.0","rounds":[]}')
        csv_file = m_dir / "2025-11-22-Team-Upper.CSV"
        csv_file.write_text(
            "reference_date,target,horizon,target_end_date,location,output_type,output_type_id,value\n"
            + ("2025-11-22,wk inc flu hosp,0,2025-11-22,US,quantile,0.5,100.0\n" * 50)
        )
        compacted_bytes = compact_uploaded_csvs(stage)
        self.assertGreater(compacted_bytes, 0)
        self.assertFalse(csv_file.exists())
        self.assertTrue((m_dir / "2025-11-22-Team-Upper.parquet").is_file())

        # 2. cleanup_leftovers(max_age_seconds=None) must not crash on .tmp.* inside workspace dirs
        os.environ["VIZ_SCRATCH_DIR"] = str(self.scratch_dir)
        cfg = WebConfig.from_env(self.data_dir)
        store = WebWorkspaceStore(self.data_dir, cfg)
        ws_dir = store.ephem_root / "deadbeefdeadbeefdeadbeef" / "demo_hub"
        ws_dir.mkdir(parents=True, exist_ok=True)
        stale_tmp = ws_dir / "model.tmp.123.456.parquet"
        stale_tmp.write_bytes(b"tmp")
        future_now = time.time() + 10000.0
        cleaned = store.cleanup_leftovers(now=future_now)
        self.assertGreaterEqual(cleaned, 1)
        self.assertFalse(stale_tmp.exists())

    def _seed_remote_flusight(self) -> None:
        hub_dir = self.data_dir / "remote" / "flusight"
        entries = list(_sample_hub_entries())
        fc_b = (
            "reference_date,target,horizon,target_end_date,location,output_type,output_type_id,value\n"
            "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.025,20\n"
            "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.25,26\n"
            "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.5,32\n"
            "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.75,40\n"
            "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.975,52\n"
            "2025-11-22,wk inc flu hosp,1,2025-11-29,25,quantile,0.025,22\n"
            "2025-11-22,wk inc flu hosp,1,2025-11-29,25,quantile,0.25,28\n"
            "2025-11-22,wk inc flu hosp,1,2025-11-29,25,quantile,0.5,34\n"
            "2025-11-22,wk inc flu hosp,1,2025-11-29,25,quantile,0.75,42\n"
            "2025-11-22,wk inc flu hosp,1,2025-11-29,25,quantile,0.975,56\n"
        ).encode("utf-8")
        entries.append(("model-metadata/Test-ModelB.yml", b"team_name: Test\nmodel_name: ModelB\nmodel_abbr: Test-ModelB\n"))
        entries.append(("model-output/Test-ModelB/2025-11-22-Test-ModelB.csv", fc_b))
        for rel, body in entries:
            p = hub_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(body)
        (hub_dir / "manifest.json").write_text(
            json.dumps({
                "version": 1,
                "files": {
                    "model-output/Test-ModelA/2025-11-22-Test-ModelA.csv": {
                        "model": "Test-ModelA",
                        "reference_date": "2025-11-22",
                        "path": "model-output/Test-ModelA/2025-11-22-Test-ModelA.csv",
                        "targets": ["wk inc flu hosp"],
                        "output_types": ["quantile"],
                    },
                    "model-output/Test-ModelB/2025-11-22-Test-ModelB.csv": {
                        "model": "Test-ModelB",
                        "reference_date": "2025-11-22",
                        "path": "model-output/Test-ModelB/2025-11-22-Test-ModelB.csv",
                        "targets": ["wk inc flu hosp"],
                        "output_types": ["quantile"],
                    },
                },
                "metadata": {},
            }),
            encoding="utf-8",
        )

    def test_uploaded_private_hub_retains_compatible_live_public_hubs(self):
        self._seed_remote_flusight()
        # Private hub with a distinct local model on the same flu target + locations
        priv_entries = [
            e for e in _sample_hub_entries()
            if not e[0].startswith("model-output/") and not e[0].startswith("model-metadata/")
        ]
        fc_priv = (
            "reference_date,target,horizon,target_end_date,location,output_type,output_type_id,value\n"
            "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.025,8\n"
            "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.25,11\n"
            "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.5,15\n"
            "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.75,20\n"
            "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.975,28\n"
        ).encode("utf-8")
        priv_entries.append(("model-output/Priv-Only/2025-11-22-Priv-Only.csv", fc_priv))
        priv_entries.append(("model-metadata/Priv-Only.yml", b"team_name: Priv\nmodel_name: Only\nmodel_abbr: Priv-Only\n"))

        mgr, httpd, port = self._start_web_server({"VIZ_AUTO_SYNC": "0", "VIZ_UPLOAD_RATE_PER_MIN": "30"})
        try:
            st_up, hdr_up, raw_up = self._http(
                "POST",
                port,
                "/api/web/upload",
                body=_pack_vzb1(priv_entries, compress=True),
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Encoding": "gzip",
                    "X-Viz-Upload": "1",
                    "X-Viz-Hub-Name": "PrivFluHub",
                },
            )
            self.assertEqual(st_up, 201, raw_up.decode("utf-8", "replace"))
            jar = http.cookies.SimpleCookie()
            jar.load(hdr_up["Set-Cookie"])
            cookie = f"viz_sid={jar['viz_sid'].value}"
            priv_id = json.loads(raw_up)["hub"]["id"]

            st_m, _, raw_m = self._http(
                "GET",
                port,
                f"/api/next/manifest?workspace={priv_id}",
                headers={"Cookie": cookie},
            )
            self.assertEqual(st_m, 200)
            man = json.loads(raw_m)
            models_by_id = {m["id"]: m for m in man["models"]}
            self.assertIn("Priv-Only", models_by_id)
            # Synced public FluSight models remain visible alongside private hub models
            hub_models = [m for m in man["models"] if m.get("source") == "hub"]
            self.assertTrue(any(m["id"].endswith(":Test-ModelA") for m in hub_models), models_by_id)
            self.assertTrue(any(m["id"].endswith(":Test-ModelB") for m in hub_models), models_by_id)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_single_model_upload_metadata_isolation_and_ttl(self):
        self._seed_remote_flusight()
        # Also seed a second synced public hub with a distinct target so 422 suggested_hub can match it
        metro_dir = self.data_dir / "remote" / "flu_metrocast"
        metro_tasks = json.dumps({
            "schema_version": "https://raw.githubusercontent.com/hubverse-org/schemas/main/v3.0.1/tasks-schema.json",
            "rounds": [{
                "round_id_from_variable": True,
                "round_id": "reference_date",
                "model_tasks": [{
                    "task_ids": {
                        "reference_date": {"required": ["2025-11-22"], "optional": None},
                        "target": {"required": ["Flu ED visits pct"], "optional": None},
                        "horizon": {"required": [0, 1], "optional": None},
                        "location": {"required": ["boston", "nyc"], "optional": None},
                    },
                    "output_type": {"quantile": {"output_type_id": {"required": [0.025, 0.25, 0.5, 0.75, 0.975]}}},
                }],
            }],
        }).encode("utf-8")
        metro_fc = (
            "reference_date,target,horizon,target_end_date,location,output_type,output_type_id,value\n"
            "2025-11-22,Flu ED visits pct,0,2025-11-22,boston,quantile,0.5,2.5\n"
        ).encode("utf-8")
        metro_locs = "location,location_name,abbreviation\nboston,Boston MA,Bos\nnyc,New York NY,NYC\n".encode("utf-8")
        metro_oracle = "as_of,target,target_end_date,location,output_type,oracle_value\n2025-12-06,Flu ED visits pct,2025-11-22,boston,quantile,2.4\n".encode("utf-8")
        for rel, body in (
            ("hub-config/tasks.json", metro_tasks),
            ("auxiliary-data/locations.csv", metro_locs),
            ("target-data/oracle-output.csv", metro_oracle),
            ("model-output/Metro-Base/2025-11-22-Metro-Base.csv", metro_fc),
            ("manifest.json", b"{}"),
        ):
            p = metro_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(body)

        mgr, httpd, port = self._start_web_server({"VIZ_AUTO_SYNC": "0", "VIZ_UPLOAD_RATE_PER_MIN": "30"})
        try:
            # 1. Single-model CSV upload without metadata.yml -> no fabricated fallback metadata
            csv_body = (
                "reference_date,target,horizon,target_end_date,location,output_type,output_type_id,value\n"
                "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.025,11\n"
                "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.25,16\n"
                "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.5,24\n"
                "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.75,33\n"
                "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.975,45\n"
            ).encode("utf-8")
            st_a, hdr_a, raw_a = self._http(
                "POST",
                port,
                "/api/web/upload-model?workspace=remote_flusight",
                body=_pack_vzb1([("forecasts/pred.csv", csv_body)], compress=True),
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Encoding": "gzip",
                    "X-Viz-Upload": "1",
                    "X-Viz-Model-Name": "Single-CsvNoMeta",
                },
            )
            self.assertEqual(st_a, 201, raw_a.decode("utf-8", "replace"))
            jar_a = http.cookies.SimpleCookie()
            jar_a.load(hdr_a["Set-Cookie"])
            cookie_a = f"viz_sid={jar_a['viz_sid'].value}"

            st_det, _, raw_det = self._http(
                "GET", port, "/api/model_details?model=Single-CsvNoMeta", headers={"Cookie": cookie_a}
            )
            self.assertEqual(st_det, 200)
            det = json.loads(raw_det)
            self.assertTrue(det["is_uploaded"])
            self.assertTrue(det["can_edit_metadata"])
            self.assertFalse(det["metadata"]["has_metadata_file"])
            self.assertIsNone(det["metadata"].get("model_name"))
            self.assertIsNone(det["metadata"].get("methods"))
            self.assertIsNone(det["metadata"].get("data_inputs"))
            self.assertEqual(det["metadata"].get("model_contributors"), [])

            # 2. Strict cross-session isolation on remote_flusight
            cookie_b = "viz_sid=VisitorBSessionIsoToken999999"
            st_ma, _, raw_ma = self._http("GET", port, "/api/next/manifest", headers={"Cookie": cookie_a})
            st_mb, _, raw_mb = self._http("GET", port, "/api/next/manifest", headers={"Cookie": cookie_b})
            self.assertEqual(st_ma, 200)
            self.assertEqual(st_mb, 200)
            self.assertIn("Single-CsvNoMeta", [m["id"] for m in json.loads(raw_ma)["models"]])
            self.assertNotIn("Single-CsvNoMeta", [m["id"] for m in json.loads(raw_mb)["models"]])

            st_det_b, _, _ = self._http("GET", port, "/api/model_details?model=Single-CsvNoMeta", headers={"Cookie": cookie_b})
            self.assertEqual(st_det_b, 404)

            st_fan_a, _, raw_fan_a = self._http(
                "GET",
                port,
                "/api/next/fan?target=wk%20inc%20flu%20hosp&season=2025-2026&location=25&models=Single-CsvNoMeta",
                headers={"Cookie": cookie_a},
            )
            st_fan_b, _, raw_fan_b = self._http(
                "GET",
                port,
                "/api/next/fan?target=wk%20inc%20flu%20hosp&season=2025-2026&location=25&models=Single-CsvNoMeta",
                headers={"Cookie": cookie_b},
            )
            self.assertEqual(st_fan_a, 200)
            self.assertEqual(st_fan_b, 200)
            hdr_len_a = struct.unpack("<I", raw_fan_a[4:8])[0]
            hdr_len_b = struct.unpack("<I", raw_fan_b[4:8])[0]
            self.assertIn("Single-CsvNoMeta", {m["id"] for m in json.loads(raw_fan_a[8:8 + hdr_len_a])["models"]})
            self.assertNotIn("Single-CsvNoMeta", {m["id"] for m in json.loads(raw_fan_b[8:8 + hdr_len_b])["models"]})

            # PreScore disk cache must NOT write scores for uploaded models
            st_met_a, _, raw_met_a = self._http(
                "GET",
                port,
                "/api/next/metrics?target=wk%20inc%20flu%20hosp&location=25&season=2025-2026&horizons=0&models=Single-CsvNoMeta,Test-ModelA",
                headers={"Cookie": cookie_a},
            )
            self.assertEqual(st_met_a, 200)
            self.assertIn("Single-CsvNoMeta", {r["model_id"] for r in json.loads(raw_met_a)["rankings"]})
            st_met_b, _, raw_met_b = self._http(
                "GET",
                port,
                "/api/next/metrics?target=wk%20inc%20flu%20hosp&location=25&season=2025-2026&horizons=0&models=Single-CsvNoMeta,Test-ModelA",
                headers={"Cookie": cookie_b},
            )
            self.assertEqual(st_met_b, 200)
            self.assertNotIn("Single-CsvNoMeta", {r["model_id"] for r in json.loads(raw_met_b)["rankings"]})

            # 3. Synthetic ensemble combining uploaded model + hub model stays isolated to Session A
            st_ens, _, raw_ens = self._http(
                "POST",
                port,
                "/api/ensemble/create",
                body=json.dumps({
                    "name": "Ens With Uploaded",
                    "method": "median",
                    "models": ["Single-CsvNoMeta", "Test-ModelA"],
                    "missing_policy": "flexible",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_a},
            )
            self.assertEqual(st_ens, 200, raw_ens.decode("utf-8", "replace"))
            ens_id = json.loads(raw_ens)["ensemble"]["id"]
            st_mb2, _, raw_mb2 = self._http("GET", port, "/api/next/manifest", headers={"Cookie": cookie_b})
            self.assertEqual(st_mb2, 200)
            self.assertNotIn(ens_id, [m["id"] for m in json.loads(raw_mb2)["models"]])

            # 4. Deferred .yml metadata attachment & replacement (+ invalid / oversized rejection)
            st_meta_bad, _, _ = self._http(
                "POST",
                port,
                "/api/web/models/metadata",
                body=json.dumps({"hub_id": "remote_flusight", "model_id": "Single-CsvNoMeta", "content": ":\n  - ["}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_a},
            )
            self.assertEqual(st_meta_bad, 422)

            st_meta_big, _, _ = self._http(
                "POST",
                port,
                "/api/web/models/metadata",
                body=json.dumps({"hub_id": "remote_flusight", "model_id": "Single-CsvNoMeta", "content": "methods: " + ("a" * 70000)}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_a},
            )
            self.assertEqual(st_meta_big, 413)

            yml_v1 = "team_name: Custom Lab\nmodel_name: CsvModel\nmethods: Initial description\n"
            st_meta_ok, _, raw_meta_ok = self._http(
                "POST",
                port,
                "/api/web/models/metadata",
                body=json.dumps({"hub_id": "remote_flusight", "model_id": "Single-CsvNoMeta", "content": yml_v1}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_a},
            )
            self.assertEqual(st_meta_ok, 200, raw_meta_ok.decode("utf-8", "replace"))
            det_ok = json.loads(raw_meta_ok)["details"]
            self.assertTrue(det_ok["metadata"]["has_metadata_file"])
            self.assertEqual(det_ok["metadata"]["team_name"], "Custom Lab")

            # Other visitor cannot overwrite Session A's metadata
            st_meta_b, _, _ = self._http(
                "POST",
                port,
                "/api/web/models/metadata",
                body=json.dumps({"hub_id": "remote_flusight", "model_id": "Single-CsvNoMeta", "content": yml_v1}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_b},
            )
            self.assertEqual(st_meta_b, 404)

            # 5. Parquet without reference_date column -> extracts date from filename
            pq_buf = io.BytesIO()
            pl.DataFrame({
                "target": ["wk inc flu hosp"],
                "horizon": [0],
                "location": ["25"],
                "output_type": ["quantile"],
                "output_type_id": [0.5],
                "value": [17.0],
            }).write_parquet(pq_buf)
            st_pq, _, raw_pq = self._http(
                "POST",
                port,
                "/api/web/upload-model?workspace=remote_flusight",
                body=_pack_vzb1([("forecasts/2025-11-22-Single-Pq.parquet", pq_buf.getvalue())], compress=True),
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Encoding": "gzip",
                    "X-Viz-Upload": "1",
                    "X-Viz-Model-Name": "Single-PqFile",
                    "Cookie": cookie_a,
                },
            )
            self.assertEqual(st_pq, 201, raw_pq.decode("utf-8", "replace"))

            # 6. csv.gz multi-round with date only in parent folder
            gz_csv = gzip.compress(
                b"target,horizon,location,output_type,output_type_id,value\n"
                b"wk inc flu hosp,0,25,quantile,0.5,19.0\n"
            )
            st_gz, _, raw_gz = self._http(
                "POST",
                port,
                "/api/web/upload-model?workspace=remote_flusight",
                body=_pack_vzb1([("forecasts/2025-11-22/pred.csv.gz", gz_csv)], compress=True),
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Encoding": "gzip",
                    "X-Viz-Upload": "1",
                    "X-Viz-Model-Name": "Single-GzFolder",
                    "Cookie": cookie_a,
                },
            )
            self.assertEqual(st_gz, 201, raw_gz.decode("utf-8", "replace"))

            # 7. 409 conflicts (hub model & session model) and 422 suggested_hub
            for bad_name in ("Test-ModelA", "Single-CsvNoMeta"):
                st_c, _, _ = self._http(
                    "POST",
                    port,
                    "/api/web/upload-model?workspace=remote_flusight",
                    body=_pack_vzb1([("forecasts/pred.csv", csv_body)], compress=True),
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Encoding": "gzip",
                        "X-Viz-Upload": "1",
                        "X-Viz-Model-Name": bad_name,
                        "Cookie": cookie_a,
                    },
                )
                self.assertEqual(st_c, 409)

            st_sug, _, raw_sug = self._http(
                "POST",
                port,
                "/api/web/upload-model?workspace=remote_flusight",
                body=_pack_vzb1([("forecasts/metro.csv", metro_fc)], compress=True),
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Encoding": "gzip",
                    "X-Viz-Upload": "1",
                    "X-Viz-Model-Name": "WrongHub-Model",
                    "Cookie": cookie_a,
                },
            )
            self.assertEqual(st_sug, 422)
            self.assertEqual(json.loads(raw_sug).get("suggested_hub", {}).get("id"), "remote_flu_metrocast")

            # 8. Attaching metadata to a model inside caller-owned uploaded private hub
            priv_entries = _sample_hub_entries()
            st_ph, hdr_ph, raw_ph = self._http(
                "POST",
                port,
                "/api/web/upload",
                body=_pack_vzb1(priv_entries, compress=True),
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Encoding": "gzip",
                    "X-Viz-Upload": "1",
                    "X-Viz-Hub-Name": "PrivMetaHub",
                    "Cookie": cookie_a,
                },
            )
            self.assertEqual(st_ph, 201, raw_ph.decode("utf-8", "replace"))
            priv_hid = json.loads(raw_ph)["hub"]["id"]
            st_pm, _, raw_pm = self._http(
                "POST",
                port,
                "/api/web/models/metadata",
                body=json.dumps({
                    "hub_id": priv_hid,
                    "model_id": "Test-ModelA",
                    "content": "team_name: EditedPrivTeam\nmodel_name: EditedPrivModel\n",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_a},
            )
            self.assertEqual(st_pm, 200, raw_pm.decode("utf-8", "replace"))
            self.assertEqual(json.loads(raw_pm)["details"]["metadata"]["team_name"], "EditedPrivTeam")

            # 9. Delete endpoint & TTL reaper cleanup
            st_del, _, raw_del = self._http(
                "POST",
                port,
                "/api/web/models/delete",
                body=json.dumps({"hub_id": "remote_flusight", "model_id": "Single-CsvNoMeta"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_a},
            )
            self.assertEqual(st_del, 200, raw_del.decode("utf-8", "replace"))
            remaining_ids = {m["model_id"] for m in json.loads(raw_del)["uploaded_models"]}
            self.assertNotIn("Single-CsvNoMeta", remaining_ids)

            reaped = mgr.user_models.reap_expired(now=time.time() + mgr.web_config.ephem_ttl_seconds + 100.0)
            self.assertGreaterEqual(reaped, 2)
            st_after_reap, _, raw_after_reap = self._http("GET", port, "/api/web/status", headers={"Cookie": cookie_a})
            self.assertEqual(st_after_reap, 200)
            self.assertEqual(json.loads(raw_after_reap)["uploaded_models"], [])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_security_audit_controls_and_isolation(self):
        # 1. Pure ingest & YAML hardening: depth > 32, gzip bombs, Parquet column/row caps
        deep_yaml = "\n".join(("  " * i) + f"k{i}:" for i in range(40)) + "\n" + ("  " * 40) + "leaf: 1\n"
        with self.assertRaises(MetadataValidationError):
            validate_metadata_yaml_text(deep_yaml)
        with self.assertRaises(MetadataValidationError):
            validate_metadata_yaml_text("a: " + ("[" * 40) + "1" + ("]" * 40))

        bomb_gz = self._tmp / "bomb.csv.gz"
        bomb_csv = b"reference_date,target,horizon,location,output_type,output_type_id,value\n" + (b"2025-11-22,wk inc flu hosp,0,25,quantile,0.5,10\n" * 200)
        with gzip.open(bomb_gz, "wb") as gf:
            gf.write(bomb_csv)
        with self.assertRaises(SingleModelTooLargeError):
            decompress_gzip_bounded(bomb_gz, bomb_gz.with_suffix(".out"), max_bytes=128)

        wide_pq = self._tmp / "wide.parquet"
        pl.DataFrame({f"c{i}": [1.0] for i in range(70)}).write_parquet(wide_pq)
        with self.assertRaises(SingleModelTooLargeError):
            inspect_parquet_limits(wide_pq, max_columns=64)

        # 2. HTTP web-mode hardening: CSRF/Sec-Fetch-Site/Origin, CSP, HSTS, /next/tests 404,
        # /api/remote/* restrictions, hashed manifest stamp, synthetic-as-constituent rejection, and no forecasts/ dir
        self._seed_remote_flusight()
        mgr, httpd, port = self._start_web_server({"VIZ_AUTO_SYNC": "0"})
        try:
            # Cross-origin Sec-Fetch-Site and mismatched Origin rejected on POST
            st_sfs, _, _ = self._http(
                "POST", port, "/api/ensemble/delete",
                body=b"{}",
                headers={"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(st_sfs, 403)
            st_org, _, _ = self._http(
                "POST", port, "/api/ensemble/delete",
                body=b"{}",
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
            )
            self.assertEqual(st_org, 403)

            # Security headers on GET (/next/ gives CSP object-src 'none'; HTTPS proxy header gives HSTS)
            st_idx, hdr_idx, _ = self._http("GET", port, "/next/", headers={"X-Forwarded-Proto": "https"})
            self.assertEqual(st_idx, 200)
            self.assertIn("object-src 'none'", hdr_idx.get("Content-Security-Policy") or "")
            self.assertIn("max-age=31536000", hdr_idx.get("Strict-Transport-Security") or "")
            self.assertIsNone(hdr_idx.get("Access-Control-Allow-Methods"))

            # Static test harness and internal /api/remote/{job,warnings} blocked in web mode
            st_test_asset, _, _ = self._http("GET", port, "/next/tests/unit/api.test.mjs")
            self.assertEqual(st_test_asset, 404)
            st_rjob, _, _ = self._http("GET", port, "/api/remote/job?hub=flusight")
            self.assertEqual(st_rjob, 403)
            st_rwarn, _, _ = self._http("GET", port, "/api/remote/warnings?hub=flusight")
            self.assertEqual(st_rwarn, 403)
            st_rhubs, _, raw_rhubs = self._http("GET", port, "/api/remote/hubs")
            self.assertEqual(st_rhubs, 200)
            rhubs = json.loads(raw_rhubs)
            for h in rhubs["hubs"]:
                self.assertNotIn("warnings", h)
                self.assertNotIn("local_path", h)

            # Manifest stamp is hashed hex (never raw filesystem paths)
            st_man, _, raw_man = self._http("GET", port, "/api/next/manifest")
            self.assertEqual(st_man, 200)
            man = json.loads(raw_man)
            self.assertRegex(man.get("stamp", ""), r"^[a-f0-9]{16}$")

            # Unlisted model traversal & invalid reference_date fail safely without probing paths
            ctx = mgr.get_context("remote_flusight")
            self.assertIsNone(ctx.loader.get_model_details("../etc/passwd"))
            self.assertIsNone(ctx.loader.get_model_details("local:../../secret"))
            self.assertIsNone(ctx.loader.load_forecast_file("Test-ModelA", "../../etc/passwd"))

            # Synthetic-as-constituent rejected (400) + recursion cycle guard
            st_e1, hdr_e1, raw_e1 = self._http(
                "POST", port, "/api/ensemble/create",
                body=json.dumps({"name": "BaseEns", "method": "median", "models": ["Test-ModelA", "Test-ModelB"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(st_e1, 200, raw_e1.decode("utf-8", "replace"))
            ens_id = json.loads(raw_e1)["ensemble"]["id"]
            jar = http.cookies.SimpleCookie()
            jar.load(hdr_e1["Set-Cookie"])
            cookie_ens = f"viz_sid={jar['viz_sid'].value}"
            st_e2, _, _ = self._http(
                "POST", port, "/api/ensemble/create",
                body=json.dumps({"name": "NestedEns", "method": "median", "models": [ens_id, "Test-ModelA"]}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_ens},
            )
            self.assertEqual(st_e2, 400)

            # Uploaded single model stores only consolidated cache/*.parquet (no duplicate forecasts/ dir)
            csv_body = (
                "reference_date,target,horizon,target_end_date,location,output_type,output_type_id,value\n"
                "2025-11-22,wk inc flu hosp,0,2025-11-22,25,quantile,0.5,24\n"
            ).encode("utf-8")
            st_up, _, raw_up = self._http(
                "POST", port, "/api/web/upload-model?workspace=remote_flusight",
                body=_pack_vzb1([("forecasts/pred.csv", csv_body)], compress=True),
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Encoding": "gzip",
                    "X-Viz-Upload": "1",
                    "X-Viz-Model-Name": "Consolidated-Only",
                },
            )
            self.assertEqual(st_up, 201, raw_up.decode("utf-8", "replace"))
            ephem_models_root = mgr.user_models.ephem_root
            found_dirs = list(ephem_models_root.rglob("Consolidated-Only"))
            self.assertEqual(len(found_dirs), 1)
            self.assertTrue((found_dirs[0] / "cache" / "quantiles.parquet").is_file())
            self.assertFalse((found_dirs[0] / "forecasts").exists())
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()

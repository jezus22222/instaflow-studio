import atexit
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
from PIL import Image

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

# Keep test execution completely isolated inside a temporary DATA_DIR
_TEST_TMP_ROOT = tempfile.mkdtemp(prefix="instaflow_test_")
atexit.register(shutil.rmtree, _TEST_TMP_ROOT, True)
os.environ["DATA_DIR"] = os.path.join(_TEST_TMP_ROOT, "data")
os.environ["DISABLE_WATCHER"] = "1"

import config  # noqa: E402
import account_store  # noqa: E402
import instagram_client  # noqa: E402
import influencer_pipeline  # noqa: E402
import supoclip_agent  # noqa: E402
import watch_agent  # noqa: E402
import dashboard_app  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402


class TestConfigAndSecurity(unittest.TestCase):
    def test_atomic_save_json_and_load(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "nested", "data.json")
            payload = {"hello": "world", "items": [1, 2, 3]}
            config.atomic_save_json(target, payload)
            self.assertEqual(config.load_json_safe(target), payload)
            self.assertEqual(len(os.listdir(os.path.dirname(target))), 1)

    def test_safe_resolve_under_blocks_traversal_and_sibling_prefix(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = os.path.join(tmpdir, "app")
            sibling = os.path.join(tmpdir, "app_secret")
            os.makedirs(base, exist_ok=True)
            os.makedirs(sibling, exist_ok=True)
            secret_file = os.path.join(sibling, "leak.txt")
            with open(secret_file, "w", encoding="utf-8") as f:
                f.write("topsecret")
            ok_file = os.path.join(base, "ok.mp4")
            with open(ok_file, "w", encoding="utf-8") as f:
                f.write("ok")

            self.assertIsNone(config.safe_resolve_under(base, "../app_secret/leak.txt"))
            self.assertIsNone(config.safe_resolve_under(base, secret_file))
            self.assertIsNone(config.safe_resolve_under(base, base, allow_base=False))
            self.assertEqual(config.safe_resolve_under(base, "ok.mp4"), os.path.realpath(ok_file))

    def test_update_env_vars_blocks_newline_injection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = os.path.join(tmpdir, ".env")
            config.update_env_vars({"GEMINI_API_KEY": "test_key_123456"}, env_path=env_file)
            with self.assertRaises(ValueError):
                config.update_env_vars({"GEMINI_API_KEY": "abc\nMALICIOUS=1"}, env_path=env_file)
            with self.assertRaises(ValueError):
                config.update_env_vars({"invalid-key": "abc"}, env_path=env_file)
            with open(env_file, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertNotIn("MALICIOUS", content)
            os.environ.pop("GEMINI_API_KEY", None)

    def test_telemetry_and_low_memory_override(self):
        with patch.dict(os.environ, {"LOW_MEMORY_MODE": "1", "LOW_CPU_MODE": "1"}):
            self.assertTrue(config.is_low_memory_host())
            self.assertEqual(config.effective_cpu_count(), 1)
            tel = config.get_system_telemetry()
            self.assertIn("disk_free_gb", tel)
            self.assertTrue(tel["low_memory_mode"])


class TestAccountStoreAndClient(unittest.TestCase):
    def setUp(self):
        self.orig_data_dir = config.DATA_DIR
        self.tmp_dir = tempfile.mkdtemp(prefix="instaflow_acc_")
        os.environ["DATA_DIR"] = self.tmp_dir
        config.DATA_DIR = self.tmp_dir
        config.ensure_data_dirs()

    def tearDown(self):
        config.DATA_DIR = self.orig_data_dir
        os.environ["DATA_DIR"] = self.orig_data_dir
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_account_crud_and_secret_redaction(self):
        created = account_store.upsert_account(
            {
                "provider": "graph_api",
                "access_token": "SECRET_TOKEN_XYZ_987654321",
                "username": "creator_demo",
                "modes": ["ugc"],
                "niche": "Fitness",
            }
        )
        acc_id = created["id"]
        sanitized = account_store.list_accounts(include_secrets=False)
        self.assertEqual(len(sanitized), 1)
        self.assertNotIn("access_token", sanitized[0])
        self.assertTrue(sanitized[0]["has_access_token"])
        self.assertTrue(sanitized[0]["masked_token"].startswith("SECR"))

        updated = account_store.update_account(acc_id, {"modes": ["ugc", "clipping"], "niche": "Travel"})
        self.assertEqual(updated["modes"], ["ugc", "clipping"])
        self.assertEqual(updated["niche"], "Travel")
        self.assertEqual(updated["access_token"], "SECRET_TOKEN_XYZ_987654321")

        self.assertTrue(account_store.delete_account(acc_id))
        self.assertEqual(account_store.list_accounts(), [])

    def test_bootstrap_accounts_from_env(self):
        with patch.dict(
            os.environ,
            {
                "IG_PROVIDER": "graph_api",
                "IG_ACCESS_TOKEN": "IG_DEMO_TOKEN_12345",
                "IG_USER_ID": "99887766",
                "IG_USERNAME": "bootstrapped_ig",
                "IG_MODES": "clipping",
            },
            clear=False,
        ):
            count = account_store.bootstrap_accounts_from_env()
            self.assertEqual(count, 1)
            accs = account_store.list_accounts(include_secrets=True)
            self.assertEqual(accs[0]["username"], "bootstrapped_ig")
            self.assertEqual(accs[0]["modes"], ["clipping"])
            # Calling again when accounts already exist is a no-op
            self.assertEqual(account_store.bootstrap_accounts_from_env(), 0)

    def test_public_base_url_token_staging_and_mock_graph_publish(self):
        sample_mp4 = os.path.join(self.tmp_dir, "demo.mp4")
        with open(sample_mp4, "wb") as f:
            f.write(b"fake_mp4")
        with patch.dict(os.environ, {"PUBLIC_BASE_URL": "https://studio.example.com/"}):
            url = instagram_client.stage_media_public_url(sample_mp4, is_video=True)
            self.assertTrue(url.startswith("https://studio.example.com/public-media/"))
            token = url.rsplit("/", 1)[-1]
            resolved = instagram_client.resolve_public_media_token(token)
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved["path"], os.path.abspath(sample_mp4))

        acc = {"provider": "graph_api", "access_token": "tok123", "ig_user_id": "12345", "username": "demo"}
        mock_responses = [
            MagicMock(status_code=200, json=lambda: {"id": "cont_1"}),
            MagicMock(status_code=200, json=lambda: {"status_code": "FINISHED"}),
            MagicMock(status_code=200, json=lambda: {"id": "pub_999"}),
            MagicMock(status_code=200, json=lambda: {"permalink": "https://www.instagram.com/reel/XYZ/"}),
        ]
        with patch("instagram_client.requests.request", side_effect=mock_responses), patch("instagram_client.time.sleep"):
            pub = instagram_client.publish_media(acc, "https://studio.example.com/public-media/x", "VIDEO", "Hello!")
            self.assertEqual(pub["published_id"], "pub_999")
            self.assertEqual(pub["permalink"], "https://www.instagram.com/reel/XYZ/")


class TestDashboardAPI(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(dashboard_app.app)
        os.environ.pop("DASHBOARD_PASSWORD", None)
        os.environ.pop("DASHBOARD_API_KEY", None)

    def tearDown(self):
        os.environ.pop("DASHBOARD_PASSWORD", None)
        os.environ.pop("DASHBOARD_API_KEY", None)

    def test_health_and_telemetry(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["status"], "ok")
        self.assertIn("capabilities", body)
        self.assertIn("telemetry", body)

    def test_optional_auth_middleware(self):
        with patch.dict(os.environ, {"DASHBOARD_PASSWORD": "supersecret_pw"}):
            # Health stays open for Docker HEALTHCHECK
            self.assertEqual(self.client.get("/api/health").status_code, 200)
            # Protected route rejects unauthenticated calls
            self.assertEqual(self.client.get("/api/accounts?refresh=false").status_code, 401)
            # Accepts HTTP Basic Auth
            b64 = base64.b64encode(b"admin:supersecret_pw").decode("ascii")
            self.assertEqual(
                self.client.get("/api/accounts?refresh=false", headers={"Authorization": f"Basic {b64}"}).status_code,
                200,
            )
            # Accepts X-API-Key
            self.assertEqual(
                self.client.get("/api/accounts?refresh=false", headers={"X-API-Key": "supersecret_pw"}).status_code,
                200,
            )

    def test_account_crud_and_upload_compile_reel_and_security_guards(self):
        # Create account (draft mode with username)
        r_create = self.client.post(
            "/api/accounts",
            json={
                "provider": "graph_api",
                "username": "test_studio_page",
                "niche": "Tech & AI",
                "modes": ["ugc", "clipping"],
                "auto_discover": False,
            },
        )
        self.assertEqual(r_create.status_code, 200, r_create.text)
        acc_id = r_create.json()["account"]["id"]

        # Reject path traversal in reference upload
        r_bad_ref = self.client.post(
            "/api/influencer/upload-reference",
            data={"account_id": acc_id},
            files={"file": ("../../evil.py", b"print(1)", "text/plain")},
        )
        self.assertEqual(r_bad_ref.status_code, 400)

        # Reject exfiltration of .env via /api/pipeline/publish
        env_candidate = os.path.join(REPO_ROOT, ".env.example")
        r_bad_pub = self.client.post(
            "/api/pipeline/publish",
            json={"account_id": acc_id, "media_path": env_candidate, "media_type": "IMAGE"},
        )
        self.assertEqual(r_bad_pub.status_code, 400)

        # Reject media traversal via /media/
        self.assertIn(self.client.get("/media/..%2Frequirements.txt").status_code, (400, 404))

        # Upload a synthetic JPEG and compile a real 9:16 Photo Reel via FFmpeg + Mixkit audio
        with tempfile.TemporaryDirectory() as tmpdir:
            img_path = os.path.join(tmpdir, "sample.jpg")
            arr = np.full((320, 240, 3), 180, dtype=np.uint8)
            Image.fromarray(arr, mode="RGB").save(img_path, format="JPEG")
            with open(img_path, "rb") as f:
                r_up = self.client.post(
                    "/api/ugc/upload",
                    data={"account_id": acc_id, "mode": "photo_reel", "duration": "2"},
                    files={"file": ("sample.jpg", f, "image/jpeg")},
                )
        self.assertEqual(r_up.status_code, 200, r_up.text)
        up_json = r_up.json()
        self.assertEqual(up_json["media_type"], "VIDEO")
        self.assertTrue(up_json["media_url"].startswith("/media/"))

        # Verify /media/ serves the generated reel
        media_path_only = up_json["media_url"].split("?")[0]
        r_media = self.client.get(media_path_only)
        self.assertEqual(r_media.status_code, 200)
        self.assertGreater(len(r_media.content), 2000)

        # Clean up created account
        self.assertEqual(self.client.delete(f"/api/accounts/{acc_id}").status_code, 200)


class TestSupoClipAndWatchAgent(unittest.TestCase):
    def test_audio_library_has_five_mixkit_tracks_and_rotates(self):
        tracks = influencer_pipeline.list_audio_library()
        self.assertEqual(len(tracks), 5)
        picks = [influencer_pipeline.get_random_audio() for _ in range(5)]
        self.assertTrue(all(os.path.isfile(p) for p in picks))
        # No back-to-back repeats with 5 tracks and avoid_n=3
        self.assertEqual(len(set(picks[:4])), 4)

    def test_versatile_highlight_planner_and_vertical_render(self):
        segs = supoclip_agent.plan_supoclip_highlights(
            duration_sec=360.0,
            count=3,
            clip_duration=20,
            topic_focus="",
            title="Solo Strategy Guide for Space Explorers",
            platform="youtube",
            chapters=[
                {"start_time": 0, "end_time": 25, "title": "Opening Setup."},
                {"start_time": 25, "end_time": 55, "title": "Core Route."},
                {"start_time": 55, "end_time": 90, "title": "Final Boss."},
            ],
            tags=["strategy", "guide"],
            uploader="CreatorOne",
            target_username="my_clips_page",
        )
        self.assertEqual(len(segs), 3)
        for seg in segs:
            self.assertIn("@my_clips_page", seg["caption"])
            self.assertNotIn("gta", seg["caption"].lower())

        with tempfile.TemporaryDirectory() as tmpdir:
            src_mp4 = os.path.join(tmpdir, "src.mp4")
            out_mp4 = os.path.join(tmpdir, "out.mp4")
            subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-f", "lavfi", "-i", "testsrc=duration=3:size=1280x720:rate=24",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    src_mp4,
                ],
                check=True,
                capture_output=True,
            )
            rendered = supoclip_agent.render_supoclip_vertical(
                source_video=src_mp4,
                output_path=out_mp4,
                start_sec=0.0,
                duration_sec=2.0,
                layout="blur_gaming",
                hook_text="EPIC MOMENT",
                has_audio=True,
            )
            self.assertTrue(os.path.isfile(rendered))
            self.assertTrue(os.path.isfile(f"{rendered}.jpg"))
            info = supoclip_agent.probe_video_info(rendered)
            self.assertGreaterEqual(info["fps"], 30.0)

    def test_watch_agent_multi_account_queue_dedup_and_restricted_filters(self):
        # Restricted stream/VOD checks
        self.assertTrue(watch_agent.is_subscriber_or_member_only_error("This video is available to this channel's members"))
        self.assertTrue(watch_agent._is_twitch_token_restricted({"chansub": {"restricted_bitrates": ["chunked", "720p60", "480p"]}}))
        self.assertFalse(watch_agent._is_twitch_token_restricted({"chansub": {"restricted_bitrates": []}}))

        # Reject clips outside DATA_DIR and schedule valid clips independently per target_account_id
        with tempfile.TemporaryDirectory() as outside_dir:
            outside_clip = os.path.join(outside_dir, "outside.mp4")
            with open(outside_clip, "wb") as f:
                f.write(b"0" * 128)
            self.assertIsNone(watch_agent._resolve_queue_item_path({"file_path": outside_clip, "filename": "outside.mp4"}))

        os.makedirs(supoclip_agent.SUPOCLIP_CLIPS_DIR, exist_ok=True)
        clip_a = os.path.join(supoclip_agent.SUPOCLIP_CLIPS_DIR, "test_a.mp4")
        clip_b = os.path.join(supoclip_agent.SUPOCLIP_CLIPS_DIR, "test_b.mp4")
        try:
            for p in (clip_a, clip_b):
                with open(p, "wb") as f:
                    f.write(b"0" * 128)
            now = int(time.time())
            st = {
                "last_ig_published_at": now - 100,
                "last_ig_published_at_by_account": {"acc_1": now - 100, "acc_2": 0},
                "publish_queue": [
                    {"queue_id": "q1", "clip_id": "c1", "target_account_id": "acc_1", "filename": "test_a.mp4", "file_path": clip_a, "hook": "HOOK ONE"},
                    {"queue_id": "q2", "clip_id": "c2", "target_account_id": "acc_2", "filename": "test_b.mp4", "file_path": clip_b, "hook": "HOOK TWO"},
                ],
                "published_ledger": [],
                "recent_events": [],
            }
            with patch.object(watch_agent, "get_publish_interval_seconds", return_value=3600):
                q = watch_agent._recompute_queue_schedule(st, interval_sec=3600)
                self.assertEqual(len(q), 2)
                # acc_1 waits ~3500s, while independent acc_2 can publish immediately
                self.assertGreater(q[0]["scheduled_publish_at"], now + 3000)
                self.assertLessEqual(q[1]["scheduled_publish_at"], now + 5)
        finally:
            for p in (clip_a, clip_b):
                if os.path.isfile(p):
                    os.remove(p)


class TestSetupCLI(unittest.TestCase):
    def test_setup_check_and_non_interactive(self):
        setup_script = os.path.join(REPO_ROOT, "scripts", "setup.py")
        chk = subprocess.run([sys.executable, setup_script, "--check", "--json"], capture_output=True, text=True, check=True)
        chk_data = json.loads(chk.stdout)
        self.assertEqual(chk_data["status"], "ok")
        self.assertIn(chk_data["recommended_profile"], ("lite", "full"))

        with tempfile.TemporaryDirectory() as tmpdir:
            env_f = os.path.join(tmpdir, ".env")
            data_d = os.path.join(tmpdir, "data")
            run = subprocess.run(
                [
                    sys.executable,
                    setup_script,
                    "--non-interactive",
                    "--json",
                    "--env-file", env_f,
                    "--data-dir", data_d,
                    "--provider", "graph_api",
                    "--access-token", "DUMMY_TEST_TOKEN_123456",
                    "--username", "cli_demo_user",
                    "--modes", "ugc,clipping",
                    "--gemini-key", "DUMMY_GEMINI_KEY_12345",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            out = json.loads(run.stdout)
            self.assertEqual(out["status"], "ok")
            self.assertEqual(out["account"]["username"], "cli_demo_user")
            self.assertNotIn("access_token", out["account"])
            self.assertTrue(os.path.isfile(env_f))
            self.assertTrue(os.path.isfile(os.path.join(data_d, "accounts.json")))

    def test_privacy_check_passes_on_repo(self):
        priv_script = os.path.join(REPO_ROOT, "scripts", "privacy_check.py")
        res = subprocess.run([sys.executable, priv_script, REPO_ROOT], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()

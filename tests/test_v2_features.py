"""
Offline unit & security test suite for InstaFlow Studio v2.0 features:
  - Anti-slop caption validation & hashtag hygiene
  - Forensic Vision QC JSON parsing & graceful degradation
  - Carousel propositions & multi-slide Graph API publisher
  - SupoClip direct MP4 detection, SSRF guard & ?t= offset parsing
  - Pinterest proxy SSRF allowlist
  - Whop Used Tracker deduplication (Twitch VOD / YouTube ?t= offsets)
  - Whop Campaign compliance auditor (NSFW / dedicated-account / non-English / slideshow blocks)
  - Whop compliant caption builder
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

_TEST_DATA_DIR = tempfile.mkdtemp(prefix="instaflow_v2_test_")
os.environ["DATA_DIR"] = _TEST_DATA_DIR
os.environ["DISABLE_WATCHER"] = "1"

import ai_assistant
import config
import instagram_client
import whop_used_tracker


class TestAIAssistantV2(unittest.TestCase):
    def test_validate_and_clean_caption_strips_leaked_meta_and_spam_tags(self):
        dirty = (
            "Caption: Golden hour walk downtown.\n"
            "SEO: minimalist autumn style\n"
            "Would you wear this? #fyp #explorepage #minimaliststyle #outfitinspo #minimaliststyle #viral #citydiaries"
        )
        res = ai_assistant.validate_and_clean_caption(dirty, strict_niche_tags=True, max_hashtags=5)
        cap = res["caption"]
        self.assertNotIn("SEO:", cap)
        self.assertNotIn("Caption:", cap)
        self.assertNotIn("#fyp", cap.lower())
        self.assertNotIn("#explorepage", cap.lower())
        self.assertNotIn("#viral", cap.lower())
        self.assertIn("#minimaliststyle", cap)
        self.assertIn("#outfitinspo", cap)
        self.assertIn("#citydiaries", cap)
        self.assertEqual(res["hashtag_count"], 3)
        self.assertTrue(res["warnings"])

    def test_carousel_propositions_offline_fallback(self):
        with patch.object(ai_assistant, "_resolve_gemini_key", return_value=""):
            props = ai_assistant.generate_carousel_propositions(
                topic="minimalist coffee shop morning",
                niche="Lifestyle & Fashion",
                slides_per_carousel=4,
                num_propositions=2,
            )
        self.assertEqual(len(props), 2)
        self.assertEqual(len(props[0]["slides"]), 4)
        self.assertIn("prompt", props[0]["slides"][0])

    def test_vision_qc_handles_missing_file_and_missing_key(self):
        res_missing = ai_assistant.run_forensic_vision_qc("/nonexistent/path.jpg")
        self.assertEqual(res_missing["status"], "unavailable")
        self.assertTrue(res_missing["pass"])

        tmp_img = os.path.join(_TEST_DATA_DIR, "qc_dummy.jpg")
        with open(tmp_img, "wb") as f:
            f.write(b"\xff\xd8\xff\xe0dummyjpeg")
        with patch.object(ai_assistant, "_resolve_gemini_key", return_value=""):
            res_nokey = ai_assistant.run_forensic_vision_qc(tmp_img)
        self.assertEqual(res_nokey["status"], "unavailable")
        self.assertTrue(res_nokey["pass"])


class TestCarouselPublisherV2(unittest.TestCase):
    def test_publish_carousel_graph_api_validation_and_flow(self):
        acc = {
            "id": "acc_demo",
            "provider": "graph_api",
            "access_token": "tok_test_123456",
            "ig_user_id": "17841400000000001",
            "username": "demo_creator",
            "graph_api_base": "https://graph.instagram.com/v21.0",
        }
        with self.assertRaises(ValueError):
            instagram_client.publish_carousel(acc, [{"url": "https://example.com/1.jpg", "media_type": "IMAGE"}])

        calls = []

        def fake_graph_req(method, url, account, params=None, data=None, timeout=30):
            calls.append((method, url, data))
            if url.endswith("/media") and (data or {}).get("is_carousel_item") == "true":
                return {"id": f"child_{len(calls)}"}
            if url.endswith("/media") and (data or {}).get("media_type") == "CAROUSEL":
                return {"id": "parent_999"}
            if url.endswith("/media_publish"):
                return {"id": "pub_carousel_777"}
            return {"status_code": "FINISHED", "permalink": "https://www.instagram.com/p/DEMO123/"}

        with patch.object(instagram_client, "_graph_request", side_effect=fake_graph_req), patch("time.sleep", return_value=None):
            res = instagram_client.publish_carousel(
                acc,
                [
                    {"url": "https://example.com/s1.jpg", "media_type": "IMAGE"},
                    {"url": "https://example.com/s2.jpg", "media_type": "IMAGE"},
                ],
                caption="Slide test #studio",
            )
        self.assertEqual(res["published_id"], "pub_carousel_777")
        self.assertEqual(res["slide_count"], 2)
        self.assertIn("instagram.com", res["permalink"])


class TestWhopTrackerAndSafetyV2(unittest.TestCase):
    def test_whop_used_tracker_deduplicates_twitch_vod_timestamps(self):
        tracker = whop_used_tracker.WhopUsedTracker(
            storage_file=os.path.join(_TEST_DATA_DIR, "test_used_whop.json")
        )
        u1 = "https://www.twitch.tv/videos/2965352724?t=00h45m50s"
        u2 = "https://www.twitch.tv/videos/2965352724?t=01h10m00s"
        self.assertFalse(tracker.is_source_url_used(u1))
        tracker.mark_video_as_used(
            filename="clip_1.mp4",
            source_url=u1,
            campaign_id="camp_1",
            instagram_url="https://www.instagram.com/reel/ABC123/",
        )
        self.assertTrue(tracker.is_source_url_used(u1))
        self.assertFalse(tracker.is_source_url_used(u2))
        self.assertTrue(tracker.is_video_used(instagram_url="https://www.instagram.com/reel/ABC123"))

        stats = tracker.get_campaign_usage_stats("camp_1", [u1, u2])
        self.assertEqual(stats["used_sources_count"], 1)
        self.assertEqual(stats["unused_sources_count"], 1)
        self.assertFalse(stats["all_used"])

    def test_privacy_scanner_still_clean(self):
        from scripts import privacy_check

        findings = privacy_check.scan_directory(REPO_ROOT)
        self.assertEqual(findings, [], f"Unexpected privacy findings: {findings}")

    def test_supoclip_v2_direct_mp4_offset_and_ssrf_guard(self):
        import supoclip_agent

        self.assertEqual(supoclip_agent.detect_source_platform("https://cdn.example.com/asset.mp4"), "direct")
        self.assertEqual(supoclip_agent._parse_url_start_offset("https://www.twitch.tv/videos/12345?t=00h45m50s"), 2750.0)
        self.assertEqual(supoclip_agent._parse_url_start_offset("https://youtu.be/abc123?t=90"), 90.0)
        self.assertFalse(supoclip_agent._is_safe_public_media_url("http://127.0.0.1/internal.mp4"))
        self.assertFalse(supoclip_agent._is_safe_public_media_url("http://169.254.169.254/latest/meta-data/"))
        self.assertFalse(supoclip_agent._is_safe_public_media_url("file:///etc/passwd"))

    def test_pinterest_proxy_ssrf_allowlist(self):
        import influencer_pipeline

        with self.assertRaises(ValueError):
            influencer_pipeline.fetch_pinterest_proxy_bytes("http://127.0.0.1/secret.jpg")
        with self.assertRaises(ValueError):
            influencer_pipeline.fetch_pinterest_proxy_bytes("https://evil.example.com/a.jpg")

    def test_whop_campaign_compliance_and_caption_builder(self):
        import whop_campaign_agent

        self.assertTrue(bool(whop_campaign_agent._ADULT_NSFW_RE.search("OnlyFans VIP Promo")))
        self.assertTrue(bool(whop_campaign_agent._NEW_OR_DEDICATED_ACCOUNT_RE.search("Must create a brand new Instagram account")))
        self.assertTrue(bool(whop_campaign_agent._SLIDESHOW_ONLY_RE.search("[Slideshows] Photo carousels only")))
        cap = whop_campaign_agent.build_campaign_compliant_caption(
            "Wild clutch moment!",
            rules={"required_hashtags": ["#gamingbounty"], "required_mentions": ["@streamer"]},
        )
        self.assertIn("#gamingbounty", cap)
        self.assertIn("@streamer", cap)


if __name__ == "__main__":
    unittest.main()

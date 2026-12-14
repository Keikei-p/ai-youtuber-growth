from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import product_core
import scheduler
import storage
import webapp


UTC = timezone.utc


class ProductRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = storage.DB_PATH
        storage.DB_PATH = Path(self.tmp.name) / "product-runtime.db"
        storage.init_db()
        webapp._dashboard_cache.clear()

    def tearDown(self) -> None:
        storage.DB_PATH = self.old_db
        self.tmp.cleanup()
        webapp._dashboard_cache.clear()

    def _video(self, title: str = "ready") -> int:
        video_id = storage.save_video(
            idea=title,
            angle="test",
            title=title,
            script="safe",
            description="safe",
            tags=["mirai"],
            status="rendered",
        )
        return video_id

    def test_gallery_thumbnail_is_existing_local_raster_only(self) -> None:
        root = Path(self.tmp.name) / "generated"
        folder = root / "thumbnails"
        folder.mkdir(parents=True)
        local = folder / "video 1.jpg"
        local.write_bytes(b"fixture")
        outside = Path(self.tmp.name) / "outside.jpg"
        outside.write_bytes(b"fixture")
        bad = folder / "file.html"
        bad.write_text("fixture", encoding="utf-8")
        with patch.object(webapp, "GENERATED_ROOT", root):
            self.assertEqual(webapp._gallery_thumbnail_url(str(local)),
                             "/studio-assets/thumbnails/video%201.jpg")
            for path in (outside, bad, folder / "missing.jpg"):
                self.assertIsNone(webapp._gallery_thumbnail_url(str(path)))
            self.assertIsNone(webapp._gallery_thumbnail_url(None))

    def test_one_video_local_acceptance_never_uploads(self) -> None:
        output = Path(self.tmp.name) / "video.mp4"
        output.write_bytes(b"fixture")
        videos = [{"id": 1, "output_path": str(output), "quality_passed": True}]
        with (
            patch.object(webapp, "execution_mode", return_value="local"),
            patch.object(webapp, "paid_google_video_unlocked", return_value=False),
            patch.object(webapp, "run_generation", return_value=videos) as generate,
        ):
            result = webapp._run_local_acceptance(1)
        self.assertTrue(result["passed"])
        generate.assert_called_once_with(render=True, upload=False, target_override=1)

    def test_one_video_local_acceptance_refuses_invalid_execution(self) -> None:
        for mode, paid in (("cloud", False), ("local", True)):
            with (
                patch.object(webapp, "execution_mode", return_value=mode),
                patch.object(webapp, "paid_google_video_unlocked", return_value=paid),
                patch.object(webapp, "run_generation") as generate,
                self.assertRaises(RuntimeError),
            ):
                webapp._run_local_acceptance(1)
            generate.assert_not_called()

    def test_three_video_local_acceptance_never_uploads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            videos = []
            for index in range(1, 4):
                output = Path(tmp) / f"video-{index}.mp4"
                output.write_bytes(b"verified-test-video")
                videos.append({
                    "id": index,
                    "title": f"Local acceptance {index}",
                    "output_path": str(output),
                    "quality_passed": True,
                })

            with (
                patch.object(webapp, "execution_mode", return_value="local"),
                patch.object(webapp, "paid_google_video_unlocked", return_value=False),
                patch.object(
                    webapp,
                    "run_generation",
                    return_value=videos,
                ) as generate,
            ):
                result = webapp._run_three_video_offline_acceptance()

        generate.assert_called_once_with(
            render=True,
            upload=False,
            target_override=3,
        )
        self.assertTrue(result["passed"])
        self.assertEqual(len(result["videos"]), 3)

    def test_three_video_local_acceptance_fails_closed_on_quality_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            videos = []
            for index in range(1, 4):
                output = Path(tmp) / f"video-{index}.mp4"
                output.write_bytes(b"verified-test-video")
                videos.append({
                    "id": index,
                    "title": f"Local acceptance {index}",
                    "output_path": str(output),
                    "quality_passed": index != 2,
                })

            with (
                patch.object(webapp, "execution_mode", return_value="local"),
                patch.object(webapp, "paid_google_video_unlocked", return_value=False),
                patch.object(webapp, "run_generation", return_value=videos) as generate,
                self.assertRaisesRegex(RuntimeError, "3本ローカル制作テスト未達"),
            ):
                webapp._run_three_video_offline_acceptance()

        generate.assert_called_once_with(
            render=True,
            upload=False,
            target_override=3,
        )

    def test_three_video_local_acceptance_refuses_cloud_execution(self) -> None:
        with (
            patch.object(webapp, "execution_mode", return_value="cloud"),
            patch.object(webapp, "paid_google_video_unlocked", return_value=False),
            patch.object(webapp, "run_generation") as generate,
            self.assertRaisesRegex(RuntimeError, "LOCAL_ACCEPTANCE_REQUIRES_LOCAL_EXECUTION"),
        ):
            webapp._run_three_video_offline_acceptance()
        generate.assert_not_called()

    def test_three_video_local_acceptance_refuses_paid_api_unlock(self) -> None:
        with (
            patch.object(webapp, "execution_mode", return_value="local"),
            patch.object(webapp, "paid_google_video_unlocked", return_value=True),
            patch.object(webapp, "run_generation") as generate,
            self.assertRaisesRegex(RuntimeError, "LOCAL_ACCEPTANCE_PAID_API_UNLOCKED"),
        ):
            webapp._run_three_video_offline_acceptance()
        generate.assert_not_called()

    def test_dashboard_heavy_block_is_cached(self) -> None:
        calls = []

        def builder():
            calls.append(1)
            return {"value": len(calls)}

        first = webapp._cached_dashboard_block(
            "test-heavy",
            60,
            builder,
        )
        second = webapp._cached_dashboard_block(
            "test-heavy",
            60,
            builder,
        )

        self.assertEqual(first, {"value": 1})
        self.assertEqual(second, {"value": 1})
        self.assertEqual(len(calls), 1)

    def test_queue_full_does_not_boot_ai_services(self) -> None:
        now = datetime(2026, 10, 6, 10, 0, tzinfo=UTC)
        video_id = self._video("future")
        storage.queue_video(
            video_id,
            "2026-10-06T12:00+00:00",
        )

        with (
            patch.object(scheduler, "_now", return_value=now),
            patch.object(
                scheduler,
                "reschedule_missed",
                return_value=0,
            ),
            patch.object(
                scheduler,
                "ensure_first_episode_delivery",
                return_value={"status": "uploaded"},
            ),
            patch.object(
                scheduler,
                "posts_per_day",
                return_value=1,
            ),
            patch.object(
                scheduler,
                "_catchup_slot",
                return_value=None,
            ),
            patch.object(
                scheduler,
                "bootstrap_runtime",
            ) as bootstrap,
            patch.object(
                scheduler,
                "run_generation",
            ) as generation,
        ):
            scheduler.prepare_upcoming()

        bootstrap.assert_not_called()
        generation.assert_not_called()

    def test_missing_generation_boots_runtime_only_at_generation_boundary(self) -> None:
        now = datetime(2026, 10, 6, 10, 0, tzinfo=UTC)
        slot = datetime(2026, 10, 6, 12, 0, tzinfo=UTC)
        decision = SimpleNamespace(
            allowed=True,
            mode="autopilot",
            reason="safe",
            snapshot={},
        )

        with (
            patch.object(scheduler, "_now", return_value=now),
            patch.object(
                scheduler,
                "reschedule_missed",
                return_value=0,
            ),
            patch.object(
                scheduler,
                "ensure_first_episode_delivery",
                return_value={"status": "uploaded"},
            ),
            patch.object(
                scheduler,
                "posts_per_day",
                return_value=1,
            ),
            patch.object(
                scheduler,
                "_catchup_slot",
                return_value=None,
            ),
            patch.object(
                scheduler,
                "_next_free_slots",
                return_value=[slot],
            ),
            patch.object(
                scheduler,
                "background_production_decision",
                return_value=decision,
            ),
            patch.object(
                scheduler,
                "bootstrap_runtime",
                return_value={
                    "ready": False,
                    "blockers": ["voice"],
                },
            ) as bootstrap,
            patch.object(
                scheduler,
                "run_generation",
            ) as generation,
        ):
            scheduler.prepare_upcoming()

        bootstrap.assert_called_once()
        generation.assert_not_called()

    def test_safe_support_snapshot_never_reads_secret_files(self) -> None:
        snapshot = product_core.safe_support_snapshot(
            Path(".")
        )
        raw = str(snapshot).lower()

        self.assertFalse(snapshot["secrets_included"])
        self.assertNotIn("client_secret.json", raw)
        self.assertNotIn("api_key", raw)
        self.assertIn(
            "Mirai Production OS",
            snapshot["product"]["name"],
        )

    def test_productization_foundation_files_exist(self) -> None:
        root = Path(".")
        for relative in (
            "docs/PRIVACY_POLICY_DRAFT.md",
            "docs/TERMS_DRAFT.md",
            "docs/PRODUCT_RELEASE_CHECKLIST.md",
            "packaging/build_windows.ps1",
            "requirements-packaging.txt",
        ):
            self.assertTrue(
                (root / relative).is_file(),
                relative,
            )

        status = product_core.product_status(root)
        self.assertEqual(
            status["name"],
            "Mirai Production OS",
        )
        self.assertGreaterEqual(
            status["readiness"]["score"],
            70,
        )


if __name__ == "__main__":
    unittest.main()

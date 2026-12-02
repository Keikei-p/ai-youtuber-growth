from __future__ import annotations

import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import main
import runtime_control
import scheduler
import storage
from upload_recovery import (
    classify_upload_failure,
    recover_upload_failure,
)


JST = timezone(timedelta(hours=9))


class AutonomousUploadRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_db = storage.DB_PATH
        storage.DB_PATH = self.root / "recovery.db"
        storage.init_db()

    def tearDown(self) -> None:
        storage.DB_PATH = self.old_db
        self.tmp.cleanup()

    def _video(self, *, first_episode: bool = False) -> tuple[int, Path]:
        video_id = storage.save_video(
            idea="episode one" if first_episode else "recovery",
            angle="test",
            title="Episode one" if first_episode else "Recovery test",
            script="safe script",
            description="safe description",
            tags=["mirai", "test"],
            status="rendered",
        )
        output = self.root / f"{video_id}.mp4"
        output.write_bytes(b"fake-mp4")
        storage.update_video_output(video_id, str(output), status="rendered")
        if first_episode:
            storage.set_channel_state(
                "mirai_first_episode_video_id",
                str(video_id),
            )
            storage.set_channel_state(
                "mirai_first_episode_completed",
                "true",
            )
            storage.set_channel_state(
                "mirai_first_episode_uploaded",
                "false",
            )
        return video_id, output

    def test_first_episode_rendered_is_still_pending_until_youtube_id_exists(self) -> None:
        video_id, _ = self._video(first_episode=True)
        now = datetime(2026, 9, 27, 0, 30, tzinfo=JST)

        with patch.object(scheduler, "_now", return_value=now):
            result = scheduler.ensure_first_episode_delivery()

        self.assertEqual(result["status"], "queued_priority")
        queue = storage.queue_item_for_video(video_id)
        self.assertIsNotNone(queue)
        self.assertEqual(queue["status"], "queued")
        self.assertEqual(
            queue["scheduled_for"],
            "2026-09-27T00:30+09:00",
        )
        self.assertEqual(
            storage.get_channel_state(
                "mirai_first_episode_uploaded",
                "",
            ),
            "false",
        )

    def test_first_episode_auto_posts_even_if_general_auto_upload_is_off(self) -> None:
        video_id, _ = self._video(first_episode=True)
        storage.set_channel_state("production_autonomy_armed", "true")
        now = datetime(2026, 9, 27, 0, 30, tzinfo=JST)

        with (
            patch.object(scheduler, "_now", return_value=now),
            patch.object(
                scheduler,
                "auto_upload_enabled",
                return_value=False,
            ),
            patch.object(
                scheduler,
                "automation_enabled",
                return_value=True,
            ),
            patch.object(
                scheduler,
                "_upload_runtime_block_reason",
                return_value="",
            ),
            patch.object(
                scheduler,
                "voice_attribution_status",
                return_value={"resolved": True, "credit": ""},
            ),
            patch.object(
                scheduler,
                "publish_gate",
                return_value={"allowed": True, "risks": []},
            ),
            patch.object(
                scheduler,
                "upload_video",
                return_value="youtube-episode-auto",
            ) as upload,
            patch.object(
                scheduler,
                "verify_uploaded_video",
                return_value={
                    "verified": True,
                    "exists": True,
                    "processing_status": "succeeded",
                    "upload_status": "processed",
                    "privacy_status": "private",
                    "title_match": True,
                    "description_match": True,
                    "privacy_match": True,
                    "duration_present": True,
                    "thumbnail_present": True,
                    "playback_ready": True,
                },
            ),
            patch.object(scheduler, "cleanup_uploaded_media"),
        ):
            scheduler.run_due()

        upload.assert_called_once()
        self.assertEqual(
            storage.video_by_id(video_id)["youtube_video_id"],
            "youtube-episode-auto",
        )
        self.assertEqual(
            storage.get_channel_state(
                "mirai_first_episode_uploaded",
                "",
            ),
            "true",
        )

    def test_unarmed_test_mode_does_not_force_first_episode_upload(self) -> None:
        video_id, _ = self._video(first_episode=True)
        storage.set_channel_state("production_autonomy_armed", "false")
        storage.set_channel_state("automation_enabled", "true")
        storage.set_channel_state("auto_upload_enabled", "false")
        now = datetime(2026, 9, 27, 0, 30, tzinfo=JST)

        with (
            patch.object(scheduler, "_now", return_value=now),
            patch.object(
                scheduler,
                "_upload_runtime_block_reason",
                return_value="",
            ),
            patch.object(scheduler, "upload_video") as upload,
        ):
            scheduler.run_due()

        upload.assert_not_called()
        self.assertIsNone(
            storage.video_by_id(video_id)["youtube_video_id"]
        )
        self.assertEqual(
            storage.get_channel_state("auto_upload_enabled", ""),
            "false",
        )

    def test_generation_never_clears_explicit_safe_stop(self) -> None:
        runtime_control.request_runtime_cancel()
        self.assertTrue(runtime_control.runtime_cancel_requested())

        with patch.object(main, "load_character", return_value={}):
            result = main.run_generation(
                render=False,
                upload=False,
                target_override=1,
            )

        self.assertEqual(result, [])
        self.assertTrue(runtime_control.runtime_cancel_requested())

    def test_reenabling_automation_clears_stale_safe_stop_latch(self) -> None:
        import runtime_control

        runtime_control.request_runtime_cancel()
        self.assertTrue(runtime_control.runtime_cancel_requested())
        runtime_control.set_automation_enabled(True)
        self.assertFalse(runtime_control.runtime_cancel_requested())

    def test_first_episode_upload_marks_delivery_complete(self) -> None:
        video_id, _ = self._video(first_episode=True)
        storage.mark_uploaded(
            video_id,
            "youtube-episode-one",
            privacy_status="private",
            source="auto_schedule",
        )
        self.assertEqual(
            storage.get_channel_state(
                "mirai_first_episode_uploaded",
                "",
            ),
            "true",
        )
        history = storage.upload_history(video_id)
        self.assertEqual(history[0]["youtube_video_id"], "youtube-episode-one")
        self.assertEqual(history[0]["source"], "auto_schedule")

    def test_repost_keeps_old_youtube_id_in_history(self) -> None:
        video_id, _ = self._video()
        storage.mark_uploaded(
            video_id,
            "youtube-old",
            privacy_status="private",
            source="auto_schedule",
        )

        with (
            patch.object(
                scheduler,
                "voice_attribution_status",
                return_value={"resolved": True, "credit": ""},
            ),
            patch.object(
                scheduler,
                "publish_gate",
                return_value={"allowed": True, "risks": []},
            ),
            patch.object(
                scheduler,
                "upload_video",
                return_value="youtube-new",
            ),
            patch.object(
                scheduler,
                "verify_uploaded_video",
                return_value={
                    "verified": True,
                    "exists": True,
                    "processing_status": "succeeded",
                    "upload_status": "processed",
                    "privacy_status": "private",
                    "title_match": True,
                    "description_match": True,
                    "privacy_match": True,
                    "duration_present": True,
                    "thumbnail_present": True,
                    "playback_ready": True,
                },
            ),
        ):
            result = scheduler.upload_saved_video_now(
                video_id,
                "private",
                force_reupload=True,
            )

        self.assertEqual(result["status"], "reuploaded")
        self.assertEqual(result["previous_youtube_video_id"], "youtube-old")
        self.assertEqual(
            storage.video_by_id(video_id)["youtube_video_id"],
            "youtube-new",
        )
        history = storage.upload_history(video_id)
        self.assertEqual(
            [row["youtube_video_id"] for row in history[:2]],
            ["youtube-new", "youtube-old"],
        )
        self.assertEqual(
            history[0]["replaced_youtube_video_id"],
            "youtube-old",
        )

    def test_runtime_lock_is_atomic_under_thread_race(self) -> None:
        barrier = threading.Barrier(2)
        results: list[bool] = []
        errors: list[Exception] = []

        def worker(owner: str) -> None:
            try:
                barrier.wait(timeout=5)
                results.append(
                    storage.acquire_runtime_lock(
                        "race-lock",
                        owner=owner,
                    )
                )
            except Exception as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=("a",)),
            threading.Thread(target=worker, args=("b",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [False, True])
        storage.release_runtime_lock("race-lock")

    def test_upload_lock_is_atomic_under_thread_race(self) -> None:
        video_id, _ = self._video()
        barrier = threading.Barrier(2)
        results: list[bool] = []
        errors: list[Exception] = []

        def worker(owner: str) -> None:
            try:
                barrier.wait(timeout=5)
                results.append(
                    storage.acquire_upload_lock(
                        video_id,
                        owner=owner,
                    )
                )
            except Exception as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=("a",)),
            threading.Thread(target=worker, args=("b",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [False, True])
        storage.release_upload_lock(video_id)

    def test_runtime_cycle_lock_blocks_second_process(self) -> None:
        self.assertTrue(
            storage.acquire_runtime_lock(
                "scheduler_tick",
                owner="first",
            )
        )
        self.assertFalse(
            storage.acquire_runtime_lock(
                "scheduler_tick",
                owner="second",
            )
        )
        storage.release_runtime_lock("scheduler_tick")
        self.assertTrue(
            storage.acquire_runtime_lock(
                "scheduler_tick",
                owner="third",
            )
        )
        storage.release_runtime_lock("scheduler_tick")

    def test_tick_skips_when_another_process_holds_cycle_lock(self) -> None:
        storage.acquire_runtime_lock(
            "scheduler_tick",
            owner="other-process",
        )
        with patch.object(
            scheduler,
            "_tick_unlocked",
        ) as unlocked:
            scheduler.tick()
        unlocked.assert_not_called()
        storage.release_runtime_lock("scheduler_tick")

    def test_upload_lock_blocks_second_process(self) -> None:
        video_id, _ = self._video()
        self.assertTrue(
            storage.acquire_upload_lock(video_id, owner="first")
        )
        self.assertFalse(
            storage.acquire_upload_lock(video_id, owner="second")
        )
        storage.release_upload_lock(video_id)
        self.assertTrue(
            storage.acquire_upload_lock(video_id, owner="third")
        )

    def test_network_failure_is_rescheduled_automatically(self) -> None:
        video_id, _ = self._video()
        storage.queue_video(
            video_id,
            "2026-09-27T00:20+09:00",
        )
        row = storage.queue_item_for_video(video_id)
        now = datetime(2026, 9, 27, 0, 30, tzinfo=JST)
        result = recover_upload_failure(
            row,
            "Connection reset by peer",
            now=now,
        )
        self.assertEqual(result["code"], "network")
        self.assertTrue(result["handled"])
        queue = storage.queue_item_for_video(video_id)
        self.assertEqual(
            queue["scheduled_for"],
            "2026-09-27T00:40+09:00",
        )
        self.assertEqual(int(queue["attempts"]), 1)

    def test_repeated_network_failure_trips_circuit_breaker(self) -> None:
        video_id, _ = self._video()
        storage.queue_video(
            video_id,
            "2026-09-27T00:20+09:00",
        )
        now = datetime(2026, 9, 27, 0, 30, tzinfo=JST)
        last = {}

        for _ in range(7):
            row = storage.queue_item_for_video(video_id)
            last = recover_upload_failure(
                row,
                "network timeout",
                now=now,
            )

        queue = storage.queue_item_for_video(video_id)
        self.assertEqual(queue["status"], "failed")
        self.assertTrue(last.get("circuit_breaker"))
        self.assertEqual(
            last.get("safe_action"),
            "circuit_breaker_attention",
        )
        self.assertTrue(
            storage.get_channel_state(
                f"upload_recovery_attention_{video_id}",
                "",
            )
        )

    def test_oauth_failure_waits_for_human_reauthentication(self) -> None:
        video_id, _ = self._video()
        storage.queue_video(
            video_id,
            "2026-09-27T00:20+09:00",
        )
        row = storage.queue_item_for_video(video_id)
        now = datetime(2026, 9, 27, 0, 30, tzinfo=JST)
        result = recover_upload_failure(
            row,
            "invalid_grant: refresh token expired",
            now=now,
        )
        self.assertEqual(result["code"], "oauth")
        self.assertTrue(result["handled"])
        self.assertEqual(
            storage.get_channel_state("youtube_auth_attention", ""),
            "true",
        )

    def test_failure_classifier_covers_quota_and_missing_file(self) -> None:
        self.assertEqual(
            classify_upload_failure("quotaExceeded")["code"],
            "quota",
        )
        self.assertEqual(
            classify_upload_failure(
                "動画ファイルが見つかりません"
            )["code"],
            "missing_file",
        )

    def test_channel_upload_limit_waits_at_least_24_hours(self) -> None:
        video_id, _ = self._video()
        storage.queue_video(video_id, "2026-11-10T21:00+09:00")
        row = storage.queue_item_for_video(video_id)
        now = datetime(2026, 11, 10, 22, 5, tzinfo=JST)
        with patch("upload_recovery.post_times", return_value="09:00,15:00,21:00"):
            result = recover_upload_failure(
                row,
                'HttpError 400: The user has exceeded the number of videos they may upload',
                now=now,
            )

        queue = storage.queue_item_for_video(video_id)
        self.assertEqual(result["code"], "quota")
        self.assertTrue(result["handled"])
        self.assertEqual(queue["status"], "queued")
        self.assertEqual(queue["attempts"], 0)
        self.assertEqual(queue["scheduled_for"], "2026-11-12T09:00+09:00")
        self.assertGreaterEqual(
            datetime.fromisoformat(queue["scheduled_for"]),
            now + timedelta(hours=24),
        )

    def test_api_quota_keeps_existing_next_day_behavior(self) -> None:
        video_id, _ = self._video()
        storage.queue_video(video_id, "2026-11-10T21:00+09:00")
        row = storage.queue_item_for_video(video_id)
        now = datetime(2026, 11, 10, 22, 5, tzinfo=JST)
        with patch("upload_recovery.post_times", return_value="09:00,15:00"):
            result = recover_upload_failure(
                row,
                "quotaExceeded",
                now=now,
            )

        self.assertEqual(result["code"], "quota")
        self.assertEqual(
            storage.queue_item_for_video(video_id)["scheduled_for"],
            "2026-11-11T09:00+09:00",
        )

    def test_dry_run_blocks_real_auto_upload(self) -> None:
        video_id, _ = self._video(first_episode=True)
        now = datetime(2026, 9, 27, 0, 30, tzinfo=JST)

        with (
            patch.object(scheduler, "_now", return_value=now),
            patch.object(scheduler, "automation_enabled", return_value=True),
            patch.object(scheduler, "auto_upload_enabled", return_value=True),
            patch.object(
                scheduler,
                "_upload_runtime_block_reason",
                return_value="DRY_RUN=true",
            ),
            patch.object(scheduler, "upload_video") as upload,
        ):
            scheduler.run_due()

        upload.assert_not_called()
        self.assertIsNone(
            storage.video_by_id(video_id)["youtube_video_id"]
        )

    def test_windows_wake_cycle_prioritizes_upload_and_self_update(self) -> None:
        cycle = Path("automation/windows_cycle.ps1").read_text(
            encoding="utf-8"
        )
        install = Path("automation/install_windows_task.ps1").read_text(
            encoding="utf-8"
        )
        self.assertIn("MIRAI_DUE_FIRST", cycle)
        self.assertIn('"--run-due"', cycle)
        self.assertIn("safe_self_update.py", cycle)
        self.assertLess(
            cycle.index("due-first start"),
            cycle.index("safe self-update check"),
        )
        self.assertIn("MIRAI_RECOVERY_TRIGGERS", install)
        self.assertIn("@(5, 15, 30, 60)", install)

    def test_web_cycle_runs_due_before_heavy_generation_cycle(self) -> None:
        source = Path("webapp.py").read_text(encoding="utf-8")
        worker_start = source.index("def _cycle_worker")
        worker_end = source.index("def _read_log_tail", worker_start)
        worker = source[worker_start:worker_end]
        self.assertLess(
            worker.index('期限投稿優先'),
            worker.index('自動サイクル'),
        )
        self.assertNotIn("_ensure_local_services()", worker)

        run_start = source.index("def run(open_browser")
        run_block = source[run_start:]
        self.assertIn("worker.start()", run_block)
        self.assertNotIn(
            "_ensure_local_services()",
            run_block,
        )

    def test_web_worker_restarts_before_running_stale_code(self) -> None:
        source = Path("webapp.py").read_text(encoding="utf-8")
        worker_start = source.index("def _cycle_worker")
        worker_end = source.index("def _read_log_tail", worker_start)
        worker = source[worker_start:worker_end]
        self.assertIn("_process_git_sha", worker)
        self.assertIn("_restart_for_external_code_update()", worker)
        self.assertLess(
            worker.index("_restart_for_external_code_update()"),
            worker.index("if automation_enabled():"),
        )

    def test_explicit_stop_paths_disarm_production(self) -> None:
        source = Path("webapp.py").read_text(encoding="utf-8")
        self.assertIn(
            "status = disable_daily_auto()\n                    disarm_production_autonomy()",
            source,
        )
        self.assertIn(
            'if action == "safe_stop":',
            source,
        )
        self.assertIn(
            "disarm_production_autonomy()",
            source,
        )
        self.assertIn(
            "# 無料・安全なローカルテスト。YouTubeには自動投稿しない。",
            source,
        )

    def test_library_ui_contains_repost_flow(self) -> None:
        source = Path("webapp.py").read_text(encoding="utf-8")
        self.assertIn("repostLibraryVideo", source)
        self.assertIn("repost_library_video", source)
        self.assertIn("旧IDも履歴に残します", source)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class WebappScriptSyntaxTests(unittest.TestCase):
    def test_dashboard_uses_adaptive_app_navigation(self) -> None:
        source = Path("webapp.py").read_text(encoding="utf-8")
        for page in ("home", "posts", "create", "growth", "settings"):
            self.assertIn(f'data-app-tab="{page}"', source)
        self.assertIn('class="sidebar-brand"', source)
        self.assertIn('class="sidebar-footer"', source)
        self.assertIn("@media(max-width:900px)", source)
        self.assertIn("bottom:calc(env(safe-area-inset-bottom,0px) + 8px)", source)

    def test_dashboard_design_tokens_and_accessibility_are_present(self) -> None:
        source = Path("webapp.py").read_text(encoding="utf-8")
        for token in (
            "--app-bg:",
            "--app-surface:",
            "--app-accent:",
            "--app-cyan:",
            "--app-success:",
            "--app-warning:",
            "--app-danger:",
        ):
            self.assertIn(token, source)
        self.assertIn(":focus-visible", source)
        self.assertIn("@media(prefers-reduced-motion:reduce)", source)

    def test_home_shortcuts_hide_outside_home_page(self) -> None:
        source = Path("webapp.py").read_text(encoding="utf-8")
        self.assertIn('id="homeShortcuts"', source)
        self.assertIn("if(shortcuts) shortcuts.hidden=!isHome;", source)
        self.assertIn("aria-current", source)
        for page in ("create", "posts", "settings"):
            self.assertIn(f"showAppPage('{page}')", source)

    def test_activity_view_does_not_report_false_progress_or_stale_idle(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable")
        source = Path("webapp.py").read_text(encoding="utf-8")
        start = source.index("function activityView(")
        end = source.index("function renderActivity(", start)
        js = source[start:end] + """
const assert = require('node:assert/strict');
const busy = activityView({current_job:'動画制作',current_job_started_at:'2026-12-14T10:00:00'},false,'10:01:00');
assert.equal(busy.status,'busy');
assert.equal(busy.title,'動画制作');
assert.ok(busy.detail.includes('完了率は未計測'));
assert.ok(busy.detail.includes('2026-12-14 10:00:00'));
const idle = activityView({},false,'10:02:00');
assert.equal(idle.status,'idle');
assert.ok(idle.detail.includes('外部タスク'));
const stale = activityView({current_job:'動画制作'},true,'10:01:00');
assert.equal(stale.status,'stale');
assert.equal(stale.connection,'状態未更新');
assert.ok(stale.detail.includes('10:01:00'));
assert.equal(activityView(null,true,'').status,'stale');
"""
        result = subprocess.run([node, "-e", js], capture_output=True,
                                text=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_gallery_filter_and_local_cover_validation(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable")
        source = Path("webapp.py").read_text(encoding="utf-8")
        start = source.index("function filterGallery(")
        end = source.index("function renderGallery(", start)
        js = source[start:end] + """
const assert = require('node:assert/strict');
const rows = [{id:1,title:'ミライ ABC',has_local_file:true,quality_passed:true},
{id:2,title:'動物',youtube_video_id:'yt',quality_passed:false},
{id:3,title:'科学',quality_passed:null},{id:'bad',title:'invalid'}];
assert.equal(filterGallery(rows,'ＡＢＣ','all')[0].id,1);
assert.equal(filterGallery(rows,'#2','posted').length,1);
assert.equal(filterGallery(rows,'','local').length,1);
assert.equal(filterGallery(rows,'','unposted').length,2);
assert.deepEqual(filterGallery(rows,'','attention').map(x=>x.id),[2]);
assert.equal(filterGallery(rows,'none','all').length,0);
assert.equal(galleryCoverUrl('https://example.com/a.jpg'),'');
assert.equal(galleryCoverUrl('/studio-assets/thumbnails/a.jpg'),'/studio-assets/thumbnails/a.jpg');
"""
        result = subprocess.run([node, "-e", js], capture_output=True,
                                text=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_gallery_player_is_outside_refreshed_list(self) -> None:
        source = Path("webapp.py").read_text(encoding="utf-8")
        self.assertIn('id="galleryPlayer"', source)
        self.assertIn('id="galleryPlayback"', source)
        self.assertIn("if(markup!==lastGalleryMarkup)", source)
        self.assertIn("player.removeAttribute('src')", source)

    def test_creator_action_guard_and_layout(self) -> None:
        source = Path("webapp.py").read_text(encoding="utf-8")
        self.assertIn('class="creator-intro"', source)
        self.assertIn('class="creator-advanced"', source)
        self.assertIn("generate_one_offline", source)
        self.assertIn("generate_three_offline", source)
        self.assertIn("studioGuestSelect.dataset.options", source)
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable")
        start = source.index("function creatorRequestAllowed(")
        end = source.index("async function submitCreatorAction(", start)
        js = source[start:end] + """
const assert = require('node:assert/strict');
assert.equal(creatorRequestAllowed({},'idle',false),true);
assert.equal(creatorRequestAllowed(null,'idle',false),false);
assert.equal(creatorRequestAllowed({},'stale',false),false);
assert.equal(creatorRequestAllowed({},'checking',false),false);
assert.equal(creatorRequestAllowed({},'idle',true),false);
assert.equal(creatorRequestAllowed({current_job:'busy'},'busy',false),false);
"""
        result = subprocess.run([node, "-e", js], capture_output=True,
                                text=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_embedded_dashboard_javascript_parses(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable")

        source = Path("webapp.py").read_text(
            encoding="utf-8",
        )
        start = source.index("<script>") + len("<script>")
        end = source.index("</script>", start)
        script = source[start:end]

        with tempfile.TemporaryDirectory() as tmp:
            js = Path(tmp) / "dashboard.js"
            js.write_text(script, encoding="utf-8")
            completed = subprocess.run(
                [node, "--check", str(js)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=20,
            )

        self.assertEqual(
            completed.returncode,
            0,
            msg=(completed.stdout + completed.stderr),
        )


if __name__ == "__main__":
    unittest.main()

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

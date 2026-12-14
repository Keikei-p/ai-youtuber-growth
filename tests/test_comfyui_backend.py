from __future__ import annotations

import io
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from types import SimpleNamespace

from studio import image_generator
from studio.comfyui_client import ComfyUIClient, build_sdxl_workflow


class FakeResponse:
    def __init__(self, payload=None, *, content=b"") -> None:
        self.payload = payload or {}
        self.content = content

    def raise_for_status(self) -> None:
        return None

    def json(self):
        return self.payload


class ComfyUIClientTests(unittest.TestCase):
    def test_ensure_comfyui_ready_uses_existing_portable_without_installing(self) -> None:
        from unittest.mock import Mock
        fake = SimpleNamespace(
            base_url="http://127.0.0.1:8188",
            ensure_running=Mock(return_value={
                "available": True,
                "checkpoint_available": True,
                "checkpoint": "sd_xl_base_1.0.safetensors",
                "reason": "",
            }),
        )
        settings = SimpleNamespace(
            studio_image_backend="comfyui",
            comfyui_auto_start=True,
            comfyui_root="C:/Existing/ComfyUI_windows_portable",
            data_dir="C:/MiraiData",
        )
        with (
            patch.object(image_generator, "settings", settings),
            patch.object(image_generator, "_comfyui_client", return_value=fake),
        ):
            result = image_generator.ensure_comfyui_ready()
        self.assertTrue(result["available"])
        self.assertTrue(result["checkpoint_available"])
        fake.ensure_running.assert_called_once_with(
            root="C:/Existing/ComfyUI_windows_portable",
            log_dir=Path("C:/MiraiData") / "logs",
            startup_timeout=180,
        )

    def test_ensure_comfyui_ready_rejects_remote_url(self) -> None:
        from unittest.mock import Mock
        fake = SimpleNamespace(
            base_url="http://192.0.2.10:8188",
            status=Mock(),
        )
        settings = SimpleNamespace(
            studio_image_backend="comfyui",
            comfyui_auto_start=True,
            comfyui_root="C:/Existing/ComfyUI_windows_portable",
            data_dir="C:/MiraiData",
        )
        with (
            patch.object(image_generator, "settings", settings),
            patch.object(image_generator, "_comfyui_client", return_value=fake),
            self.assertRaisesRegex(RuntimeError, "COMFYUI_AUTOSTART_LOCAL_ONLY"),
        ):
            image_generator.ensure_comfyui_ready()
        fake.status.assert_not_called()

    def test_ensure_comfyui_ready_rejects_non_comfyui_backend(self) -> None:
        settings = SimpleNamespace(studio_image_backend="auto")
        with patch.object(image_generator, "settings", settings):
            with self.assertRaisesRegex(RuntimeError, "STUDIO_IMAGE_BACKEND"):
                image_generator.ensure_comfyui_ready()

    def test_first_generation_resolves_backend_after_lazy_start(self) -> None:
        from unittest.mock import Mock
        cold = {"selected": None, "configured": "comfyui",
                "comfyui_status": {"available": False}}
        ready = {"selected": "comfyui", "configured": "comfyui",
                 "comfyui_status": {"available": True, "checkpoint_available": True}}
        fake = SimpleNamespace(ensure_running=Mock())
        settings = SimpleNamespace(comfyui_auto_start=True,
                                   comfyui_root="existing-portable", data_dir="data")
        with (
            patch.object(image_generator, "settings", settings),
            patch.object(image_generator, "studio_status", side_effect=[cold, ready]),
            patch.object(image_generator, "_comfyui_client", return_value=fake),
            patch.object(image_generator, "_image_batch_active", return_value=False),
            patch.object(image_generator, "_generate_comfyui",
                         return_value=("image", "comfyui-sdxl")) as generate,
        ):
            preset = SimpleNamespace()
            self.assertEqual(image_generator._generate("Mirai", preset, seed=42),
                             ("image", "comfyui-sdxl"))
        fake.ensure_running.assert_called_once()
        generate.assert_called_once_with("Mirai", preset, seed=42)

    def test_lazy_start_does_not_accept_missing_checkpoint(self) -> None:
        from unittest.mock import Mock
        cold = {"selected": None, "configured": "comfyui",
                "comfyui_status": {"available": False}}
        missing = {"selected": None, "configured": "comfyui",
                   "comfyui_status": {"available": True, "checkpoint_available": False}}
        settings = SimpleNamespace(comfyui_auto_start=True,
                                   comfyui_root="existing-portable", data_dir="data")
        with (
            patch.object(image_generator, "settings", settings),
            patch.object(image_generator, "studio_status", side_effect=[cold, missing]),
            patch.object(image_generator, "_comfyui_client",
                         return_value=SimpleNamespace(ensure_running=Mock())),
            patch.object(image_generator, "_image_batch_active", return_value=False),
            self.assertRaisesRegex(RuntimeError, "checkpoint"),
        ):
            image_generator._resolve_backend()

    def test_txt2img_workflow_uses_core_sdxl_nodes_and_preset(self) -> None:
        graph = build_sdxl_workflow(
            prompt="Mirai portrait",
            negative_prompt="blurry",
            checkpoint="sd_xl_base_1.0.safetensors",
            width=512,
            height=768,
            steps=18,
            cfg=6.5,
            seed=123,
        )
        self.assertEqual(graph["4"]["class_type"], "CheckpointLoaderSimple")
        self.assertEqual(graph["4"]["inputs"]["ckpt_name"], "sd_xl_base_1.0.safetensors")
        self.assertEqual(graph["5"]["inputs"]["width"], 512)
        self.assertEqual(graph["5"]["inputs"]["height"], 768)
        self.assertEqual(graph["3"]["inputs"]["steps"], 18)
        self.assertEqual(graph["3"]["inputs"]["sampler_name"], "dpmpp_2m")
        self.assertEqual(graph["3"]["inputs"]["latent_image"], ["5", 0])
        self.assertNotIn("10", graph)

    def test_img2img_workflow_uses_reference_latent_and_denoise(self) -> None:
        graph = build_sdxl_workflow(
            prompt="same Mirai, smiling",
            negative_prompt="blurry",
            checkpoint="sd_xl_base_1.0.safetensors",
            width=512,
            height=768,
            steps=20,
            cfg=6.0,
            seed=456,
            reference_image="mirai_reference.png",
            denoise=0.3,
        )
        self.assertEqual(graph["10"]["class_type"], "LoadImage")
        self.assertEqual(graph["11"]["class_type"], "VAEEncode")
        self.assertEqual(graph["3"]["inputs"]["latent_image"], ["11", 0])
        self.assertEqual(graph["3"]["inputs"]["denoise"], 0.3)
        self.assertNotIn("5", graph)

    def test_status_checks_checkpoint_without_installing_anything(self) -> None:
        client = ComfyUIClient(checkpoint="sd_xl_base_1.0.safetensors")
        with patch(
            "studio.comfyui_client.requests.get",
            side_effect=[
                FakeResponse({"devices": [{"name": "NVIDIA"}]}),
                FakeResponse({
                    "CheckpointLoaderSimple": {
                        "input": {
                            "required": {
                                "ckpt_name": [
                                    ["sd_xl_base_1.0.safetensors", "other.safetensors"],
                                    {},
                                ]
                            }
                        }
                    }
                }),
            ],
        ):
            status = client.status()
        self.assertTrue(status["available"])
        self.assertTrue(status["checkpoint_available"])
        self.assertEqual(status["device_count"], 1)

    def test_generation_uploads_reference_submits_and_downloads_result(self) -> None:
        image = Image.new("RGB", (16, 16), (12, 34, 56))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        png = buffer.getvalue()
        client = ComfyUIClient(timeout_seconds=30, poll_seconds=0.25)
        preset = type(
            "Preset",
            (),
            {
                "width": 512,
                "height": 768,
                "steps": 8,
                "guidance_scale": 6.5,
                "sampler_name": "DPM++ 2M",
            },
        )()
        post_responses = [
            FakeResponse({"name": "mirai_reference.png", "subfolder": "", "type": "input"}),
            FakeResponse({"prompt_id": "prompt-123"}),
        ]
        get_responses = [
            FakeResponse({
                "prompt-123": {
                    "status": {"status_str": "success", "completed": True},
                    "outputs": {
                        "9": {
                            "images": [
                                {"filename": "result.png", "subfolder": "", "type": "output"}
                            ]
                        }
                    },
                }
            }),
            FakeResponse(content=png),
        ]
        with (
            patch("studio.comfyui_client.requests.post", side_effect=post_responses) as post,
            patch("studio.comfyui_client.requests.get", side_effect=get_responses),
        ):
            result = client.generate(
                "Mirai",
                negative_prompt="blur",
                preset=preset,
                seed=123,
                reference=image,
                denoise=0.25,
            )
        self.assertEqual(result.size, (16, 16))
        self.assertEqual(post.call_count, 2)



    def test_ensure_running_launches_existing_portable_with_lowvram(self) -> None:
        import tempfile
        from pathlib import Path

        client = ComfyUIClient()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "python_embeded").mkdir()
            (root / "ComfyUI" / "models" / "checkpoints").mkdir(parents=True)
            (root / "python_embeded" / "python.exe").write_bytes(b"test")
            (root / "ComfyUI" / "main.py").write_text("# existing", encoding="utf-8")
            (root / "ComfyUI" / "models" / "checkpoints" / "sd_xl_base_1.0.safetensors").write_bytes(b"existing")
            states = [
                {"available": False, "checkpoint_available": False},
                {"available": True, "checkpoint_available": True},
            ]
            class FakeProcess:
                def poll(self):
                    return None
            with (
                patch.object(client, "status", side_effect=states),
                patch.object(client, "_port_open", return_value=False),
                patch("studio.comfyui_client.subprocess.Popen", return_value=FakeProcess()) as popen,
                patch("studio.comfyui_client.time.sleep"),
            ):
                result = client.ensure_running(
                    root=root,
                    log_dir=root / "logs",
                    startup_timeout=30,
                )
            self.assertTrue(result["checkpoint_available"])
            command = popen.call_args.args[0]
            self.assertIn("--lowvram", command)
            self.assertIn("--listen", command)
            self.assertIn("127.0.0.1", command)
            self.assertIn("--port", command)
            self.assertNotIn("pip", " ".join(command).lower())

    def test_ensure_running_rejects_remote_host_and_missing_install(self) -> None:
        import tempfile
        from pathlib import Path

        remote = ComfyUIClient(base_url="http://192.0.2.10:8188")
        with self.assertRaisesRegex(RuntimeError, "COMFYUI_AUTOSTART_LOCAL_ONLY"):
            with patch.object(remote, "status", return_value={"available": False}):
                remote.ensure_running(root=".")

        local = ComfyUIClient()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(FileNotFoundError, "COMFYUI_PORTABLE_RUNTIME_NOT_FOUND"):
                with patch.object(local, "status", return_value={"available": False}):
                    local.ensure_running(root=Path(tmp))

    def test_missing_prompt_id_is_rejected(self) -> None:
        client = ComfyUIClient()
        preset = type(
            "Preset",
            (),
            {
                "width": 512,
                "height": 768,
                "steps": 8,
                "guidance_scale": 6.5,
                "sampler_name": "DPM++ 2M",
            },
        )()
        with (
            patch(
                "studio.comfyui_client.requests.post",
                return_value=FakeResponse({"node_errors": {"4": "missing checkpoint"}}),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "COMFYUI_PROMPT_REJECTED"):
                client.generate("Mirai", negative_prompt="", preset=preset, seed=1)


if __name__ == "__main__":
    unittest.main()

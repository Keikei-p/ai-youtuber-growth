from __future__ import annotations

import io
import unittest
from unittest.mock import patch

from PIL import Image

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

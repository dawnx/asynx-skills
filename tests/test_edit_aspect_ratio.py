from __future__ import annotations

import base64
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).parents[1] / "skills/asynx/runtime"))

from asxlib import images, reference_media, uploads
from asxlib.errors import AsxError
from test_audit_regressions import FakeClient, catalog_model

SAMPLE_MODEL = "gpt-image-2.5-sunburst"  # any catalog name; the Skill has no default of its own


# Tier areas as a catalog states them: megapixel billing labels, and named tiers.
MEGAPIXEL_TIERS = {"1K": 1_000_000, "1.5K": 2_000_000, "2K": 4_000_000,
                   "2.5K": 8_000_000, "3.5K": 12_000_000, "4K": 16_000_000}
NAMED_TIERS = {"768sq": 768**2, "1K": 1024**2, "1.5K": 1536**2, "2K": 2048**2, "4K": 16_822_272}

class EditAspectRatioTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ, {"ASYNX_CACHE_PATH": str(self.root / "models.json")})
        environment.start()
        self.addCleanup(environment.stop)
        self.client = FakeClient()

    def image(self, name, size, *, orientation=None):
        path = self.root / name
        source = Image.new("RGB", size, "red")
        exif = Image.Exif()
        if orientation:
            exif[274] = orientation
        source.save(path, exif=exif)
        return str(path)

    def build(self, references, **overrides):
        options = {
            "task_type": "image.edit", "model_selector": None, "prompt": "换成蓝色",
            "image_size": None, "aspect_ratio": None, "quality": None, "count": 1,
            "output_format": None, "references": references,
        }
        options.update(overrides)
        return images.build_task(self.client, **options)[0]

    def default_model(self, sizes, *, name=SAMPLE_MODEL, pixels=None):
        model = catalog_model(name)
        model["image_parameters"] = {"image_sizes": sizes}
        if pixels is not None:
            # What the catalog states for tiers whose label is not a square's edge.
            model["image_parameters"]["image_size_pixels"] = {tier: pixels[tier] for tier in sizes}
        model["default_for"] = [{"task_types": ["image.edit"], "output_formats": []}]
        self.client.catalog = [model]

    def test_edit_uploads_large_original_unchanged_and_keeps_its_ratio(self):
        path = self.image("large.png", (3000, 2000))
        with patch.object(reference_media, "_webp", wraps=reference_media._webp) as encode:
            body = self.build([path])
        self.assertEqual(body["input"]["aspect_ratio"], "3:2")
        self.assertEqual(encode.call_count, 0)
        self.assertEqual(uploads.read(body["input"]["images"][0]), Path(path).read_bytes())

    # Without a tier the service used the model default, so a 2K image came back at 1K.
    def test_edit_keeps_the_source_resolution_tier_the_model_offers(self):
        self.default_model(["1K", "2K", "4K"])
        cases = {(1024, 1024): "1K", (1536, 1024): "1K", (2048, 1152): "2K", (2048, 2048): "2K",
                 (3840, 2160): "4K"}
        for size, tier in cases.items():
            with self.subTest(size=size):
                path = self.image(f"{size[0]}x{size[1]}.png", size)
                self.assertEqual(self.build([path])["input"]["image_size"], tier)
        self.default_model(["2K", "3K", "4K"])
        (self.root / "models.json").unlink(missing_ok=True)
        path = self.image("small.png", (1024, 1024))
        self.assertEqual(self.build([path])["input"]["image_size"], "2K")

    def test_named_size_wins_and_unknown_model_leaves_the_tier_to_the_service(self):
        self.default_model(["1K", "2K"])
        path = self.image("large.png", (2048, 2048))
        self.assertEqual(self.build([path], image_size="1K")["input"]["image_size"], "1K")
        self.client.catalog = [catalog_model(SAMPLE_MODEL)]
        (self.root / "models.json").unlink(missing_ok=True)
        self.assertNotIn("image_size", self.build([path])["input"])

    def test_edits_match_the_catalogs_tier_pixel_areas_without_upgrading_cost(self):
        # Reading a billing label as a square's edge would pick a costlier tier.
        cases = [
            ("megapixel-tiers", MEGAPIXEL_TIERS, (3200, 2500), "2.5K", "32:25"),
            ("megapixel-tiers", MEGAPIXEL_TIERS, (4000, 3000), "3.5K", "4:3"),
            ("named-tiers", NAMED_TIERS, (768, 768), "768sq", "1:1"),
        ]
        for name, pixels, size, tier, ratio in cases:
            with self.subTest(model=name, size=size):
                self.default_model(list(pixels), name=name, pixels=pixels)
                (self.root / "models.json").unlink(missing_ok=True)
                source = self.image(f"{name}-{size[0]}.png", size)
                body = self.build([source], model_selector=name)
                self.assertEqual(body["model"], name)
                self.assertEqual(body["input"]["image_size"], tier)
                self.assertEqual(body["input"]["aspect_ratio"], ratio)

    def test_auto_size_uses_first_reference_and_only_available_tiers(self):
        self.default_model(["1K", "2K", "2.5K", "4K"], name="megapixel-tiers", pixels=MEGAPIXEL_TIERS)
        sources = [self.image("large.png", (3200, 2500)), self.image("small.png", (320, 250))]
        self.assertEqual(self.build(sources)["input"]["image_size"], "2.5K")
        self.default_model(["1K", "2K"], name="megapixel-tiers", pixels=MEGAPIXEL_TIERS)
        (self.root / "models.json").unlink(missing_ok=True)
        self.assertEqual(self.build(sources)["input"]["image_size"], "2K")
        # An explicitly empty parameter list must not fall back to older
        # capabilities and submit a tier unavailable to this account.
        self.default_model([], name="megapixel-tiers", pixels=MEGAPIXEL_TIERS)
        (self.root / "models.json").unlink(missing_ok=True)
        self.assertNotIn("image_size", self.build(sources)["input"])

    def test_explicit_size_and_ratio_are_preserved(self):
        self.default_model(["1K", "2K", "2.5K", "4K"], name="megapixel-tiers", pixels=MEGAPIXEL_TIERS)
        source = self.image("source.png", (3200, 2500))
        for size in ("1K", "auto", "match_first_image"):
            with self.subTest(size=size):
                task_input = self.build([source], image_size=size, aspect_ratio="auto")["input"]
                self.assertEqual(task_input["image_size"], size)
                self.assertEqual(task_input["aspect_ratio"], "auto")
        exact = self.build([source], options={"size": "1024x1024"})["input"]
        self.assertEqual(exact["size"], "1024x1024")
        self.assertNotIn("image_size", exact)
        self.assertNotIn("aspect_ratio", exact)

    def test_tier_without_a_stated_or_conventional_area_is_not_guessed(self):
        self.default_model(["2.5K", "3.5K"], name="megapixel-tiers")
        source = self.image("source.png", (3200, 2500))
        self.assertNotIn("image_size", self.build([source])["input"])

    def test_exif_display_orientation_is_used(self):
        path = self.image("rotated.jpg", (180, 120), orientation=6)
        self.assertEqual(self.build([path])["input"]["aspect_ratio"], "2:3")

    def test_data_url_and_original_encoding_also_inherit_ratio(self):
        path = self.image("source.png", (120, 180))
        url = "data:image/png;base64," + base64.b64encode(Path(path).read_bytes()).decode()
        for source in (path, url):
            for keep in (False, True):
                with self.subTest(source=source[:20], keep=keep):
                    self.assertEqual(
                        self.build([source], keep_reference_original=keep)["input"]["aspect_ratio"], "2:3"
                    )

    def test_explicit_ratio_overrides_input(self):
        source = self.image("portrait.png", (120, 180))
        self.assertEqual(self.build([source], aspect_ratio="16:9")["input"]["aspect_ratio"], "16:9")
        exact = self.build([source], options={"size": "1536x1024"})["input"]
        self.assertEqual(exact["size"], "1536x1024")
        self.assertNotIn("aspect_ratio", exact)
        self.assertNotIn("image_size", exact)
        for explicit in ({"aspect_ratio": "16:9"}, {"image_size": "2K"}):
            with self.subTest(explicit=explicit), self.assertRaises(AsxError) as caught:
                self.build([source], options={"size": "1536x1024"}, **explicit)
            self.assertEqual(caught.exception.code, "conflicting_image_options")

    def test_generation_with_reference_leaves_ratio_default_to_server(self):
        source = self.image("portrait.png", (120, 180))
        self.assertNotIn("aspect_ratio", self.build([source], task_type="image.generate")["input"])

    def test_equal_ratio_multiple_images_can_inherit(self):
        sources = [self.image("a.png", (60, 90)), self.image("b.png", (120, 180))]
        self.assertEqual(self.build(sources)["input"]["aspect_ratio"], "2:3")

    def test_mixed_ratios_require_explicit_choice(self):
        sources = [self.image("a.png", (60, 90)), self.image("b.png", (90, 60))]
        with self.assertRaises(AsxError) as caught:
            self.build(sources)
        self.assertEqual(caught.exception.code, "ambiguous_edit_aspect_ratio")
        self.assertEqual(self.build(sources, aspect_ratio="1:1")["input"]["aspect_ratio"], "1:1")

    def test_url_edit_requires_ratio_without_downloading_reference(self):
        sources = ["https://example.test/image.png"]
        with self.assertRaises(AsxError) as caught:
            self.build(sources)
        self.assertEqual(caught.exception.code, "edit_aspect_ratio_required")
        self.assertEqual(self.build(sources, aspect_ratio="2:3")["input"]["aspect_ratio"], "2:3")

    def test_catalog_does_not_replace_inherited_ratio(self):
        images.cache_models(self.client.base_url, [catalog_model(SAMPLE_MODEL)], scope=self.client.cache_scope)
        source = self.image("portrait.png", (120, 180))
        self.assertEqual(self.build([source])["input"]["aspect_ratio"], "2:3")
        self.assertEqual(self.build([source], aspect_ratio="1:1")["input"]["aspect_ratio"], "1:1")


if __name__ == "__main__":
    unittest.main()

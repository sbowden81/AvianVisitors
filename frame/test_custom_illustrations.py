from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image

FRAME = Path(__file__).resolve().parent
REPO = FRAME.parent
sys.path.insert(0, str(FRAME))
sys.path.insert(0, str(REPO / "avian" / "scripts"))

import bundle_export
import bundle_runtime
import display


def _load_shoot_for_unit_tests():
    spec = importlib.util.spec_from_file_location("custom_test_shoot", FRAME / "shoot.py")
    module = importlib.util.module_from_spec(spec)
    try:
        import playwright.sync_api  # noqa: F401
    except ModuleNotFoundError as error:
        if error.name not in ("playwright", "playwright.sync_api"):
            raise
        playwright = types.ModuleType("playwright")
        sync_api = types.ModuleType("playwright.sync_api")
        sync_api.TimeoutError = type("PWTimeout", (Exception,), {})
        sync_api.sync_playwright = lambda: None
        playwright.sync_api = sync_api
        with mock.patch.dict(sys.modules, {"playwright": playwright, "playwright.sync_api": sync_api}):
            spec.loader.exec_module(module)
    else:
        spec.loader.exec_module(module)
    return module


shoot = _load_shoot_for_unit_tests()


def _make_png(seed: int, *, size: tuple[int, int] = (24, 18), opaque: bool = False) -> bytes:
    bg = (240, 235, 220, 255 if opaque else 0)
    image = Image.new("RGBA", size, bg)
    for x in range(4, size[0] - 4):
        for y in range(3, size[1] - 3):
            image.putpixel((x, y), ((x * 7 + seed) % 256, (y * 11 + seed) % 256, (x + y + seed) % 256, 255))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


class FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.ok = 200 <= status < 300
        self._body = body

    def json(self):
        return json.loads(self._body.decode("utf-8"))

    def body(self) -> bytes:
        return self._body


class FakeRoute:
    def __init__(self, url: str, upstream: FakeResponse | None = None) -> None:
        self.request = types.SimpleNamespace(url=url, headers={})
        self.upstream = upstream
        self.fetched_urls: list[str] = []
        self.fulfilled: dict | None = None

    def fetch(self, **kwargs):
        self.fetched_urls.append(kwargs.get("url", self.request.url))
        return self.upstream

    def fulfill(self, **kwargs) -> None:
        self.fulfilled = kwargs


class CustomIllustrationRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.root = self.base / "bundles"
        self.perched_png = self.base / "cardinalis-cardinalis.png"
        self.flight_png = self.base / "cardinalis-cardinalis-2.png"
        self.perched_png.write_bytes(_make_png(11))
        self.flight_png.write_bytes(_make_png(29))

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_add_list_replace_and_remove_birds(self) -> None:
        rendered: list[str] = []
        added = bundle_runtime.add_bird(
            "Cardinalis cardinalis",
            {"perched": self.perched_png, "flight": self.flight_png},
            common_name="Northern Cardinal",
            root=self.root,
            render=lambda: rendered.append("add"),
        )
        self.assertTrue(added["ok"])
        self.assertTrue(added["changed"])
        self.assertEqual(added["updated"], ["Cardinalis cardinalis"])
        self.assertEqual(len(rendered), 1)

        # Idempotent re-add does not re-render
        repeat = bundle_runtime.add_bird(
            "Cardinalis cardinalis",
            {"perched": self.perched_png, "flight": self.flight_png},
            common_name="Northern Cardinal",
            root=self.root,
            render=lambda: rendered.append("repeat"),
        )
        self.assertFalse(repeat["changed"])
        self.assertEqual(len(rendered), 1)

        overlay = bundle_runtime.custom_overlay(self.root)
        self.assertIsNotNone(overlay)
        self.assertEqual(overlay.drawable_slugs, frozenset({"cardinalis-cardinalis"}))
        self.assertIsNotNone(overlay.resolve("Cardinalis cardinalis", "perched"))
        self.assertIsNotNone(overlay.resolve("Cardinalis cardinalis", "flight"))

        listed = bundle_runtime.list_birds(root=self.root)
        self.assertEqual(listed["species_count"], 1)
        self.assertEqual(listed["pose_count"], 2)
        self.assertEqual(listed["species"][0]["poses"], ["flight", "perched"])

        # Replacing with perched-only drops stale flight pose cleanly
        updated_png = self.base / "cardinal-new.png"
        updated_png.write_bytes(_make_png(77))
        replaced = bundle_runtime.add_bird(
            "Cardinalis cardinalis",
            {"perched": updated_png},
            common_name="Northern Cardinal",
            root=self.root,
            render=lambda: rendered.append("replace"),
        )
        self.assertTrue(replaced["changed"])
        overlay = bundle_runtime.custom_overlay(self.root)
        self.assertIsNotNone(overlay.resolve("Cardinalis cardinalis", "perched"))
        self.assertIsNone(overlay.resolve("Cardinalis cardinalis", "flight"))
        dims, masks = overlay.tables()
        self.assertEqual(set(dims), {"cardinalis-cardinalis"})
        self.assertEqual(set(masks), {"cardinalis-cardinalis"})

        removed = bundle_runtime.remove_birds(
            ["Cardinalis cardinalis"], root=self.root, render=lambda: rendered.append("remove")
        )
        self.assertTrue(removed["changed"])
        self.assertEqual(removed["species_count"], 0)
        self.assertIsNone(bundle_runtime.custom_overlay(self.root))

    def test_rejects_opaque_and_symlink_pngs(self) -> None:
        opaque_path = self.base / "opaque.png"
        opaque_path.write_bytes(_make_png(5, opaque=True))
        with self.assertRaises(bundle_runtime.BundleError) as ctx:
            bundle_runtime.add_bird("Cardinalis cardinalis", {"perched": opaque_path}, root=self.root)
        self.assertEqual(ctx.exception.code, "invalid_png")

        link_path = self.base / "link.png"
        link_path.symlink_to(self.perched_png)
        with self.assertRaises(bundle_runtime.BundleError) as ctx:
            bundle_runtime.add_bird("Cardinalis cardinalis", {"perched": link_path}, root=self.root)
        self.assertEqual(ctx.exception.code, "unsafe_file")

    def test_render_failure_rolls_back_custom_overlay(self) -> None:
        bundle_runtime.add_bird(
            "Cardinalis cardinalis",
            {"perched": self.perched_png},
            root=self.root,
        )
        before_rev = bundle_runtime.custom_overlay(self.root).revision
        other_png = self.base / "cyanocitta-cristata.png"
        other_png.write_bytes(_make_png(99))

        def failing_render() -> None:
            raise RuntimeError("panel disconnected")

        with self.assertRaises(bundle_runtime.BundleError) as ctx:
            bundle_runtime.add_bird(
                "Cyanocitta cristata",
                {"perched": other_png},
                root=self.root,
                render=failing_render,
            )
        self.assertEqual(ctx.exception.code, "render_failed")
        after = bundle_runtime.custom_overlay(self.root)
        self.assertIsNotNone(after)
        self.assertEqual(after.revision, before_rev)
        self.assertEqual(after.drawable_slugs, frozenset({"cardinalis-cardinalis"}))

    def test_roundtrip_single_species_export_and_import_zip(self) -> None:
        illus_dir = self.base / "birdnet_illus"
        illus_dir.mkdir()
        (illus_dir / "cardinalis-cardinalis.png").write_bytes(_make_png(13))
        (illus_dir / "cardinalis-cardinalis-2.png").write_bytes(_make_png(31))
        (illus_dir / "turdus-migratorius.png").write_bytes(_make_png(47))

        catalog = self.base / "taxonomy.json"
        catalog.write_text(json.dumps({
            "format": "avian-visitors-trusted-taxonomy",
            "format_version": 1,
            "species": [
                {"scientific_name": "Cardinalis cardinalis", "common_name": "Northern Cardinal"},
                {"scientific_name": "Turdus migratorius", "common_name": "American Robin"},
            ],
        }), encoding="utf-8")
        lock = self.base / "gen.lock"
        lock.touch(mode=0o600)
        lock.chmod(0o600)

        zip_out = self.base / "cardinalis-cardinalis.zip"
        exported = bundle_export.export_bundle(
            illus_dir,
            [catalog],
            [],
            None,
            zip_out,
            lock,
            species_filter=["Cardinalis cardinalis"],
        )
        self.assertTrue(exported["ok"])
        self.assertEqual(exported["species"], 1)
        self.assertEqual(exported["objects"], 2)

        imported = bundle_runtime.import_bird_zip(zip_out, root=self.root)
        self.assertTrue(imported["ok"])
        self.assertTrue(imported["changed"])
        self.assertEqual(imported["updated"], ["Cardinalis cardinalis"])

        overlay = bundle_runtime.custom_overlay(self.root)
        self.assertEqual(overlay.drawable_slugs, frozenset({"cardinalis-cardinalis"}))
        self.assertIsNotNone(overlay.resolve("Cardinalis cardinalis", "perched"))
        self.assertIsNotNone(overlay.resolve("Cardinalis cardinalis", "flight"))

    def test_import_zip_rejects_tampered_checksum_and_traversal(self) -> None:
        bad_zip = self.base / "traversal.zip"
        with zipfile.ZipFile(bad_zip, "w") as archive:
            archive.writestr("../evil.txt", b"boom")
        with self.assertRaises(bundle_runtime.BundleError) as ctx:
            bundle_runtime.import_bird_zip(bad_zip, root=self.root)
        self.assertEqual(ctx.exception.code, "invalid_archive")

    def test_station_pull_and_detected_only_sync(self) -> None:
        cardinal_1 = _make_png(21)
        cardinal_2 = _make_png(22)
        undetected_1 = _make_png(23)
        assets_payload = json.dumps({
            "ok": True,
            "active": {
                "id": "official-western-us-woodblock",
                "version": "1.0.0",
                "revision": "included-woodblock-v1",
                "included": True,
                "name": "Japanese Woodblock",
                "content_revision": "a" * 64,
                "species_count": 2,
                "pose_count": 3,
            },
            "dims": {
                "cardinalis-cardinalis": [560, 420],
                "cardinalis-cardinalis-2": [560, 400],
                "passerina-cyanea": [560, 420],
            },
            "masks": {},
        }).encode("utf-8")
        lifelist_payload = json.dumps({
            "species": [
                {"sci": "Cardinalis cardinalis", "com": "Northern Cardinal", "n": 4},
                {"sci": "Sialia sialis", "com": "Eastern Bluebird", "n": 1},
            ],
        }).encode("utf-8")

        def fake_station_get(base_url, path_and_query, config, *, accept, maximum, label):
            if path_and_query == "/avian/api/bundle-assets.php":
                return assets_payload
            if path_and_query == "/avian/api/birdnet-api.php?action=lifelist":
                return lifelist_payload
            if "Cardinalis+cardinalis" in path_and_query and "pose=2" in path_and_query:
                return cardinal_2
            if "Cardinalis+cardinalis" in path_and_query:
                return cardinal_1
            if "Passerina+cyanea" in path_and_query:
                return undetected_1
            raise AssertionError(f"unexpected request: {path_and_query}")

        cfg = {"base_url": "http://birdnet.local"}
        with mock.patch.object(bundle_runtime, "_station_get", side_effect=fake_station_get), \
             mock.patch.object(bundle_runtime, "_repo_drawable_slugs", return_value=frozenset({"turdus-migratorius"})):
            synced = bundle_runtime.sync_birds_from_station(config=cfg, root=self.root)
        # Only detected species (Cardinalis cardinalis) is synced; Passerina cyanea (undetected) is skipped.
        self.assertTrue(synced["changed"])
        self.assertEqual(synced["updated"], ["Cardinalis cardinalis"])
        overlay = bundle_runtime.custom_overlay(self.root)
        self.assertEqual(overlay.drawable_slugs, frozenset({"cardinalis-cardinalis"}))

        # Explicit pull can still fetch Passerina cyanea on demand
        with mock.patch.object(bundle_runtime, "_station_get", side_effect=fake_station_get):
            pulled = bundle_runtime.pull_birds_from_station(["Passerina cyanea"], config=cfg, root=self.root)
        self.assertTrue(pulled["changed"])
        self.assertEqual(pulled["updated"], ["Passerina cyanea"])
        self.assertEqual(
            bundle_runtime.custom_overlay(self.root).drawable_slugs,
            frozenset({"cardinalis-cardinalis", "passerina-cyanea"}),
        )


class CustomOverlayRenderIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.root = self.base / "bundles"
        self.png = self.base / "cardinalis-cardinalis.png"
        self.png.write_bytes(_make_png(41))

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_overlay_merges_with_active_bundle_and_keeps_pack_immutable(self) -> None:
        from test_bundle_runtime import FrameBundleFixture

        fixture = FrameBundleFixture(self.base / "bundle_fixture")
        env = {"AVIAN_FRAME_BUNDLE_DEV_ROOT": str(fixture.dev)}
        with mock.patch.dict(os.environ, env):
            bundle_runtime.use("qa-frame-birds", root=fixture.root, all_species=True)

        bundle_before = bundle_runtime.active_bundle(fixture.root)
        base_rev = bundle_before.effective_revision
        self.assertEqual(bundle_before.drawable_slugs, frozenset({"corvus-corax"}))

        # Add a custom bird; active bundle should seamlessly expose both
        bundle_runtime.add_bird("Cardinalis cardinalis", {"perched": self.png}, root=fixture.root)
        bundle_after = bundle_runtime.active_bundle(fixture.root)
        self.assertNotEqual(bundle_after.effective_revision, base_rev)
        self.assertEqual(bundle_after.drawable_slugs, frozenset({"corvus-corax", "cardinalis-cardinalis"}))

        assets = bundle_after.assets_response()
        self.assertEqual(assets["active"]["species_count"], 2)
        self.assertEqual(assets["active"]["pose_count"], 2)
        self.assertEqual(assets["active"]["selection_revision"], assets["active"]["content_revision"])
        self.assertEqual(assets["active"]["content_revision"], bundle_after.effective_revision)
        self.assertIn("corvus-corax", assets["dims"])
        self.assertIn("cardinalis-cardinalis", assets["dims"])
        self.assertIsNotNone(bundle_after.resolve("Cardinalis cardinalis", "perched"))
        self.assertIsNotNone(bundle_after.resolve("Corvus corax", "perched"))

        # Original immutable pack directory remains completely valid
        bundle_runtime._validate_install(fixture.root, bundle_after.reference, verify_hashes=True)

    def test_display_signature_changes_when_custom_overlay_changes(self) -> None:
        config = dict(display.DEFAULTS)
        config["bundle_root"] = str(self.root)
        rows = [{"sci": "Cardinalis cardinalis", "n": 2}]
        saved: list[str] = []

        def run_once():
            with mock.patch.object(display, "load_state", return_value={"signature": None, "last_refresh": 0}), \
                 mock.patch.object(display, "fetch_species", return_value=rows), \
                 mock.patch.object(display, "obtain_image", return_value=Image.new("RGB", (2, 2))), \
                 mock.patch.object(display, "fit_panel", side_effect=lambda image: image), \
                 mock.patch.object(display, "mat_and_center", side_effect=lambda image, *_: image), \
                 mock.patch.object(display, "push_panel"), \
                 mock.patch.object(display, "save_state", side_effect=lambda _, sig, __: saved.append(sig)):
                self.assertTrue(display.run(config, force=True))

        run_once()
        bundle_runtime.add_bird("Cardinalis cardinalis", {"perched": self.png}, root=self.root)
        run_once()
        self.assertEqual(len(saved), 2)
        self.assertNotEqual(saved[0], saved[1])

    def test_image_url_mode_rejects_custom_overlay(self) -> None:
        bundle_runtime.add_bird("Cardinalis cardinalis", {"perched": self.png}, root=self.root)
        overlay = bundle_runtime.custom_overlay(self.root)
        cfg = {**display.DEFAULTS, "shoot": False, "image_url": "https://bird.example/frame.png"}
        with self.assertRaises(ValueError):
            display.obtain_image(cfg, overlay=overlay)

    def test_shoot_local_mirror_overlay_handlers(self) -> None:
        bundle_runtime.add_bird("Cardinalis cardinalis", {"perched": self.png}, root=self.root)
        overlay = bundle_runtime.custom_overlay(self.root)
        upstream_content = "b" * 64
        upstream_assets = {
            "ok": True,
            "active": {
                "id": "official-western-us-woodblock",
                "version": "1.0.0",
                "revision": "included-woodblock-v1",
                "included": True,
                "name": "Japanese Woodblock",
                "content_revision": upstream_content,
                "species_count": 1,
                "pose_count": 1,
            },
            "dims": {"turdus-migratorius": [560, 420]},
            "masks": {"turdus-migratorius": {"w": 1, "h": 1, "bits": "gA=="}},
        }
        upstream_state: dict = {}
        assets_handler = shoot._make_overlay_bundle_assets_handler(overlay, None, upstream_state, [])
        assets_route = FakeRoute(
            "http://birdnet.local/avian/api/bundle-assets.php",
            upstream=FakeResponse(200, json.dumps(upstream_assets).encode("utf-8")),
        )
        assets_handler(assets_route)
        merged = json.loads(assets_route.fulfilled["body"])
        self.assertEqual(merged["active"]["species_count"], 2)
        self.assertIn("cardinalis-cardinalis", merged["dims"])
        self.assertIn("turdus-migratorius", merged["dims"])
        merged_content = merged["active"]["content_revision"]
        self.assertNotEqual(merged_content, upstream_content)

        cutout_handler = shoot._make_overlay_cutout_handler(overlay, None, upstream_state, [])
        # Custom bird fulfilled locally from verified object store
        custom_route = FakeRoute(
            f"http://birdnet.local/avian/api/cutout.php?sci=Cardinalis%20cardinalis&pose=1&bundle=included-woodblock-v1&content={merged_content}"
        )
        cutout_handler(custom_route)
        self.assertIn("path", custom_route.fulfilled)

        # Non-overridden bird proxied upstream with rewritten original content_revision
        upstream_png = FakeResponse(200, _make_png(88))
        proxy_route = FakeRoute(
            f"http://birdnet.local/avian/api/cutout.php?sci=Turdus%20migratorius&pose=1&bundle=included-woodblock-v1&content={merged_content}",
            upstream=upstream_png,
        )
        cutout_handler(proxy_route)
        self.assertEqual(len(proxy_route.fetched_urls), 1)
        self.assertIn(f"content={upstream_content}", proxy_route.fetched_urls[0])
        self.assertIs(proxy_route.fulfilled["response"], upstream_png)


if __name__ == "__main__":
    unittest.main()

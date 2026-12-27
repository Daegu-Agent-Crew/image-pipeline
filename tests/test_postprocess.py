"""pipeline.postprocess — 한글 오버레이 · 크로마키/스프라이트 정규화 · 웹 최적화 테스트."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, features

from pipeline import postprocess as pp
from pipeline.postprocess import (
    KoreanFontNotFoundError,
    PostprocessError,
    alpha_ratio,
    crop_to_alpha,
    detect_corner_key_color,
    find_korean_font,
    main,
    normalize_sprite_sheet,
    optimize_for_web,
    overlay_text,
    parse_color,
    remove_chroma_key,
    wrap_text,
)

GREEN = (0, 255, 0)


def _has_webp() -> bool:
    return bool(features.check("webp"))


def _open(path):
    with Image.open(path) as im:
        return im.copy()


def _diff_mask(a: Image.Image, b: Image.Image, threshold: int = 8) -> np.ndarray:
    arr_a = np.asarray(a.convert("RGBA"), dtype=np.int16)
    arr_b = np.asarray(b.convert("RGBA"), dtype=np.int16)
    return np.any(np.abs(arr_a - arr_b) > threshold, axis=-1)


def _sprite_sheet(path: Path, cols: int, rows: int, cell: int = 120, shapes=None, bg=GREEN) -> Path:
    """단색 배경 위에 타원(스프라이트)을 그린 시트를 만든다. shapes: [(cx, cy, hw, hh), ...] 셀별."""
    sheet = Image.new("RGB", (cols * cell, rows * cell), bg)
    draw = ImageDraw.Draw(sheet)
    shapes = shapes or []
    for i in range(cols * rows):
        if i >= len(shapes) or shapes[i] is None:
            continue
        cx, cy, hw, hh = shapes[i]
        col, row = i % cols, i // cols
        ox, oy = col * cell, row * cell
        draw.ellipse([ox + cx - hw, oy + cy - hh, ox + cx + hw, oy + cy + hh], fill=(200, 60, 50))
    sheet.save(path)
    return path


class ColorTest(unittest.TestCase):
    def test_parse_color(self) -> None:
        self.assertEqual(parse_color("#FF8000"), (255, 128, 0, 255))
        self.assertEqual(parse_color("#000000AA"), (0, 0, 0, 170))
        self.assertEqual(parse_color("255,0,10"), (255, 0, 10, 255))
        self.assertEqual(parse_color((1, 2, 3)), (1, 2, 3, 255))
        self.assertEqual(parse_color((1, 2, 3, 4)), (1, 2, 3, 4))
        self.assertEqual(parse_color("white"), (255, 255, 255, 255))
        with self.assertRaises(PostprocessError):
            parse_color("#12345")
        with self.assertRaises(PostprocessError):
            parse_color("not-a-color")


class FontDiscoveryTest(unittest.TestCase):
    def test_missing_font_gives_explicit_guidance(self) -> None:
        saved = os.environ.pop(pp.KOREAN_FONT_ENV, None)
        try:
            with self.assertRaises(KoreanFontNotFoundError) as ctx:
                find_korean_font(candidate_paths=[], search_dirs=[], use_fc_list=False)
            message = str(ctx.exception)
            self.assertIn("No Korean-capable font", message)
            self.assertIn(pp.KOREAN_FONT_ENV, message)
            self.assertIn("fonts-noto-cjk", message)
        finally:
            if saved is not None:
                os.environ[pp.KOREAN_FONT_ENV] = saved

    def test_env_override_missing_or_invalid(self) -> None:
        saved = os.environ.get(pp.KOREAN_FONT_ENV)
        try:
            os.environ[pp.KOREAN_FONT_ENV] = "/nonexistent/font.otf"
            with self.assertRaises(KoreanFontNotFoundError) as ctx:
                find_korean_font()
            self.assertIn(pp.KOREAN_FONT_ENV, str(ctx.exception))

            tmp = tempfile.NamedTemporaryFile(suffix=".ttf", delete=False)
            tmp.write(b"not a font")
            tmp.close()
            try:
                os.environ[pp.KOREAN_FONT_ENV] = tmp.name
                with self.assertRaises(KoreanFontNotFoundError):
                    find_korean_font()
            finally:
                os.unlink(tmp.name)
        finally:
            if saved is None:
                os.environ.pop(pp.KOREAN_FONT_ENV, None)
            else:
                os.environ[pp.KOREAN_FONT_ENV] = saved

    def test_finds_installed_korean_font(self) -> None:
        saved = os.environ.pop(pp.KOREAN_FONT_ENV, None)
        try:
            try:
                font = find_korean_font()
            except KoreanFontNotFoundError:
                self.skipTest("no Korean font installed in this environment")
            self.assertTrue(font.is_file())
            self.assertIn(font.suffix.lower(), (".ttf", ".otf", ".ttc"))
        finally:
            if saved is not None:
                os.environ[pp.KOREAN_FONT_ENV] = saved


class OverlayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        saved = os.environ.pop(pp.KOREAN_FONT_ENV, None)
        try:
            try:
                cls.font = find_korean_font()
            except KoreanFontNotFoundError:
                cls.font = None
        finally:
            if saved is not None:
                os.environ[pp.KOREAN_FONT_ENV] = saved

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        if self.font is None:
            self.skipTest("no Korean font installed in this environment")
        self.src = self.tmp / "base.png"
        Image.new("RGB", (640, 360), (20, 30, 60)).save(self.src)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_overlay_bottom_box_draws_korean_caption(self) -> None:
        base = _open(self.src).convert("RGBA")
        dst = self.tmp / "caption.png"
        out = overlay_text(self.src, "안녕하세요\n첫 캡션", dst, font_path=self.font, font_size=48,
                           position="bottom", box_padding=16)
        self.assertEqual(out.size, (640, 360))
        self.assertTrue(dst.is_file())
        self.assertEqual(_open(dst).size, (640, 360))

        diff = _diff_mask(base, out)
        self.assertGreater(int(diff.sum()), 1000)
        self.assertGreater(int(diff[200:, :].sum()), 1000, "caption must be drawn in the bottom area")
        self.assertEqual(int(diff[:120, :100].sum()), 0, "top-left must stay untouched")

    def test_different_text_produces_different_pixels(self) -> None:
        base = _open(self.src).convert("RGBA")
        a = overlay_text(base, "가나다라", font_path=self.font, font_size=56, position="center")
        b = overlay_text(base, "마바사아", font_path=self.font, font_size=56, position="center")
        self.assertGreater(int(np.any(np.asarray(a) != np.asarray(b), axis=-1).sum()), 100)

    def test_overlay_without_box_at_custom_position(self) -> None:
        base = _open(self.src).convert("RGBA")
        out = overlay_text(base, "제목", font_path=self.font, font_size=36, position=(20, 30),
                           box_color=None, stroke_width=2)
        diff = _diff_mask(base, out)
        ys, xs = np.nonzero(diff)
        self.assertGreater(len(xs), 50)
        self.assertLess(int(ys.min()), 80)
        self.assertLess(int(xs.min()), 80)
        self.assertEqual(int(diff[220:, :].sum()), 0, "bottom must stay untouched when placed top-left")

    def test_auto_shrink_keeps_caption_inside_height_limit(self) -> None:
        base = _open(self.src).convert("RGBA")
        long_text = "가나다라마바사아자차카타파하 " * 4
        out = overlay_text(base, long_text, font_path=self.font, font_size=200, box_padding=8,
                           max_height_ratio=0.5, position="bottom")
        diff = _diff_mask(base, out)
        ys, xs = np.nonzero(diff)
        self.assertGreater(len(xs), 100)
        self.assertLessEqual(int(ys.max() - ys.min()) + 1, int(360 * 0.5) + 2)

    def test_wrap_text_breaks_long_korean_lines(self) -> None:
        from PIL import ImageFont

        font = ImageFont.truetype(str(self.font), 36)
        text = "가나다라마바사 아자차카타파하 " * 3
        lines = wrap_text(text, font, 300)
        self.assertGreaterEqual(len(lines), 3)
        for line in lines:
            self.assertLessEqual(font.getlength(line), 300.5)
        self.assertEqual("".join(lines).replace(" ", ""), text.replace(" ", ""))
        # 긴 낱말 하나(공백 없음)도 글자 단위로 나뉜다
        chunks = wrap_text("가" * 60, font, 200)
        self.assertGreater(len(chunks), 1)

    def test_explicit_newlines_are_kept(self) -> None:
        from PIL import ImageFont

        font = ImageFont.truetype(str(self.font), 32)
        lines = wrap_text("첫 줄\n둘째 줄", font, 1000)
        self.assertEqual(lines, ["첫 줄", "둘째 줄"])

    def test_overlay_cli(self) -> None:
        dst = self.tmp / "cli.png"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["overlay", "--src", str(self.src), "--dst", str(dst), "--text", "CLI 캡션",
                         "--font", str(self.font), "--font-size", "40"])
        self.assertEqual(code, 0)
        self.assertTrue(dst.is_file())
        self.assertTrue(json.loads(out.getvalue())["ok"])


def _chroma_test_image(path: Path) -> Path:
    img = Image.new("RGB", (200, 200), GREEN)
    draw = ImageDraw.Draw(img)
    draw.rectangle([70, 100, 129, 159], fill=(220, 30, 30))
    img.save(path)
    return path


class ChromaKeyTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_detect_corner_key_color(self) -> None:
        img = _chroma_test_image(self.tmp / "in.png")
        self.assertEqual(detect_corner_key_color(_open(img).convert("RGB")), GREEN)

    def test_remove_chroma_key_auto(self) -> None:
        img = _open(_chroma_test_image(self.tmp / "in.png"))
        out = remove_chroma_key(img, "auto", tolerance=45, softness=18)
        arr = np.asarray(out)
        self.assertEqual(out.mode, "RGBA")
        self.assertEqual(arr[0, 0, 3], 0)
        self.assertEqual(arr[0, -1, 3], 0)
        self.assertEqual(arr[-1, 0, 3], 0)
        self.assertEqual(arr[130, 100, 3], 255)
        self.assertAlmostEqual(alpha_ratio(out), 3600 / 40000, places=2)  # 빨간 사각형(60x60)만 남는다

    def test_key_color_and_binary_softness(self) -> None:
        img = Image.new("RGB", (60, 60), (10, 240, 10))  # 약간 먼 녹색
        img.paste((0, 0, 200), (20, 20, 40, 40))
        out = remove_chroma_key(img, "#00FF00", tolerance=45, softness=0, despill=False)
        arr = np.asarray(out)
        self.assertEqual(arr[0, 0, 3], 0, "distance 20.6 <= tolerance 45 → transparent")
        self.assertEqual(arr[30, 30, 3], 255)
        self.assertEqual(int((arr[..., 3] > 0).sum()), 20 * 20)

    def test_tolerance_controls_removal(self) -> None:
        img = Image.new("RGB", (60, 60), (10, 240, 10))
        out = remove_chroma_key(img, "#00FF00", tolerance=5, softness=0, despill=False)
        arr = np.asarray(out)
        self.assertEqual(arr[0, 0, 3], 255, "distance 20.6 > tolerance 5 → kept")

    def test_despill_removes_green_fringe(self) -> None:
        img = Image.new("RGB", (80, 80), GREEN)
        draw = ImageDraw.Draw(img)
        draw.rectangle([20, 20, 59, 59], fill=(60, 180, 60))  # 초록 번짐 경계
        draw.rectangle([30, 30, 49, 49], fill=(220, 30, 30))
        out = remove_chroma_key(img, "auto", tolerance=45, softness=60, despill=True)
        arr = np.asarray(out)
        fringe = arr[25, 25]  # 번짐 픽셀
        self.assertGreater(fringe[3], 0)
        self.assertLessEqual(int(fringe[1]), max(int(fringe[0]), int(fringe[2])) + 1)
        self.assertLess(int(fringe[1]), 180)

    def test_crop_to_alpha_and_alpha_ratio(self) -> None:
        img = _chroma_test_image(self.tmp / "in.png")
        out = remove_chroma_key(img, "auto", tolerance=45, softness=0, despill=False)
        cropped, bbox = crop_to_alpha(out)
        self.assertEqual(bbox, (70, 100, 130, 160))
        self.assertEqual(cropped.size, (60, 60))
        self.assertAlmostEqual(alpha_ratio(cropped), 1.0, places=3)
        empty, empty_bbox = crop_to_alpha(Image.new("RGBA", (20, 20), (0, 0, 0, 0)))
        self.assertIsNone(empty_bbox)

    def test_chroma_cli_writes_file(self) -> None:
        src = _chroma_test_image(self.tmp / "in.png")
        dst = self.tmp / "out.png"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["chroma", "--src", str(src), "--dst", str(dst), "--key", "auto"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertAlmostEqual(payload["alpha_ratio"], 3600 / 40000, places=2)
        with Image.open(dst) as im:
            self.assertEqual(im.mode, "RGBA")


class SpriteSheetTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_normalize_aligns_bottom_center_and_reports_alpha(self) -> None:
        # 셀(120)마다 키 큰 타원을 서로 다른 위치·크기로 배치
        sheet_path = _sprite_sheet(self.tmp / "sheet.png", 2, 2, 120, shapes=[
            (50, 45, 16, 30), (75, 70, 13, 26), (55, 85, 10, 34), (65, 40, 20, 28),
        ])
        result = normalize_sprite_sheet(sheet_path, cols=2, rows=2, cell_size=(128, 128),
                                        key_color="auto", scale_margin=0.1)
        self.assertTrue(result["ok"], result["warnings"])
        self.assertEqual(result["warnings"], [])
        out = result["image"]
        self.assertEqual(out.size, (256, 256))
        self.assertEqual(out.mode, "RGBA")
        self.assertEqual(len(result["frames"]), 4)

        margin_px = round(128 * 0.1)  # 13
        target_h = 128 - margin_px * 2  # 102
        for i, frame in enumerate(result["frames"]):
            col, row = frame["cell"]
            self.assertEqual(frame["status"], "ok")
            self.assertIsNotNone(frame["placed_bbox"])
            x0, y0, x1, y1 = frame["placed_bbox"]
            origin_x, origin_y = col * 128, row * 128
            # 바닥 앵커: 높이 제한 타원이라 높이가 target_h 로 꽉 차고, 바닥은 셀 아래에서 margin 만큼 위
            self.assertEqual(y1, origin_y + 128 - margin_px)
            self.assertEqual(y1 - y0, target_h)
            # 가로 중앙 정렬
            self.assertLessEqual(abs(((x0 + x1) / 2.0) - (origin_x + 64)), 1.0)
            self.assertGreater(frame["alpha_ratio"], 0.3)
            self.assertLess(frame["alpha_ratio"], 0.95)
            self.assertGreater(frame["cell_fill_ratio"], 0.02)

        arr = np.asarray(out)
        self.assertEqual(arr[0, 0, 3], 0, "background must be removed and cells transparent")

    def test_frame_count_without_rows(self) -> None:
        sheet_path = _sprite_sheet(self.tmp / "sheet3.png", 2, 2, 120, shapes=[
            (50, 45, 16, 30), (75, 70, 13, 26), (55, 85, 10, 34), None,
        ])
        result = normalize_sprite_sheet(sheet_path, cols=2, frame_count=3, cell_size=(64, 64), scale_margin=0.1)
        self.assertEqual((result["cols"], result["rows"]), (2, 2))
        self.assertEqual(len(result["frames"]), 3)
        self.assertTrue(result["ok"], result["warnings"])

    def test_empty_frame_is_flagged(self) -> None:
        sheet_path = _sprite_sheet(self.tmp / "empty.png", 2, 1, 120, shapes=[(50, 45, 16, 30), None])
        result = normalize_sprite_sheet(sheet_path, cols=2, rows=1, cell_size=(128, 128))
        self.assertFalse(result["ok"])
        self.assertEqual(result["frames"][0]["status"], "ok")
        self.assertEqual(result["frames"][1]["status"], "empty")
        self.assertTrue(any("frame 1" in w for w in result["warnings"]))

    def test_unremoved_background_is_flagged_alpha_high(self) -> None:
        img = Image.new("RGB", (240, 120), (200, 40, 40))  # 배경이 전부 스프라이트 색 → 제거 실패 상황
        p = self.tmp / "solid.png"
        img.save(p)
        result = normalize_sprite_sheet(p, cols=2, rows=1, cell_size=(128, 128), key_color="none")
        self.assertFalse(result["ok"])
        self.assertTrue(all(f["status"] == "alpha_high" for f in result["frames"]))
        self.assertTrue(any("background removal may have failed" in w for w in result["warnings"]))

    def test_existing_alpha_with_key_none(self) -> None:
        img = Image.new("RGBA", (120, 120), (0, 0, 0, 0))
        ImageDraw.Draw(img).ellipse([40, 30, 80, 110], fill=(40, 120, 220, 255))
        p = self.tmp / "alpha.png"
        img.save(p)
        result = normalize_sprite_sheet(p, cols=1, rows=1, cell_size=(64, 64), key_color="none")
        self.assertTrue(result["ok"], result["warnings"])
        self.assertGreater(result["frames"][0]["alpha_ratio"], 0.3)

    def test_invalid_parameters(self) -> None:
        p = _sprite_sheet(self.tmp / "s.png", 1, 1, 60, shapes=[(30, 30, 15, 25)])
        with self.assertRaises(PostprocessError):
            normalize_sprite_sheet(p, cols=0)
        with self.assertRaises(PostprocessError):
            normalize_sprite_sheet(p, cols=1, rows=1, cell_size=(1, 1))
        with self.assertRaises(PostprocessError):
            normalize_sprite_sheet(p, cols=1, rows=1, anchor="top-center")

    def test_spritesheet_cli(self) -> None:
        src = _sprite_sheet(self.tmp / "s.png", 2, 1, 120, shapes=[(50, 45, 16, 30), (75, 70, 13, 26)])
        dst = self.tmp / "sheet-norm.png"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["spritesheet", "--src", str(src), "--dst", str(dst), "--cols", "2", "--rows", "1",
                         "--cell", "128x128", "--key", "auto"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["image"]["width"], 256)
        self.assertTrue(dst.is_file())


class OptimizeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _gradient(self, path: Path, size=(2400, 1200), mode="RGB") -> Path:
        w, h = size
        x = np.linspace(0, 255, w, dtype=np.uint8)[None, :]
        y = np.linspace(0, 255, h, dtype=np.uint8)[:, None]
        rgb = np.dstack([np.broadcast_to(x, (h, w)), np.broadcast_to(y, (h, w)),
                         np.broadcast_to(((x.astype(np.int32) + y) // 2).astype(np.uint8), (h, w))])
        img = Image.fromarray(rgb, "RGB")
        if mode == "RGBA":
            img = img.convert("RGBA")
        img.save(path)
        return path

    @unittest.skipUnless(_has_webp(), "Pillow built without WebP support")
    def test_resize_and_convert_to_webp(self) -> None:
        src = self._gradient(self.tmp / "big.png")
        dst = self.tmp / "web" / "big.webp"
        info = optimize_for_web(src, dst, max_dimension=1200, format="webp", quality=80)
        self.assertEqual((info["width"], info["height"]), (1200, 600))
        self.assertEqual((info["original_width"], info["original_height"]), (2400, 1200))
        self.assertTrue(info["resized"])
        self.assertEqual(info["format"], "webp")
        self.assertTrue(dst.is_file())
        self.assertEqual(info["bytes"], dst.stat().st_size)
        self.assertLess(info["bytes"], info["src_bytes"])
        with Image.open(dst) as im:
            self.assertEqual(im.size, (1200, 600))
            self.assertEqual(im.format, "WEBP")

    def test_jpeg_from_rgba_flattens_on_white(self) -> None:
        src = self.tmp / "alpha.png"
        img = Image.new("RGBA", (300, 200), (255, 0, 0, 0))  # 완전 투명
        ImageDraw.Draw(img).rectangle([0, 0, 149, 199], fill=(0, 0, 255, 255))
        img.save(src)
        dst = self.tmp / "flat.jpg"
        info = optimize_for_web(src, dst, max_dimension=1600, format="jpeg", quality=85)
        self.assertFalse(info["resized"], "must not upscale")
        self.assertEqual((info["width"], info["height"]), (300, 200))
        with Image.open(dst) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertEqual(im.mode, "RGB")
            right = im.getpixel((250, 100))
            self.assertGreater(min(right), 245, "transparent area must become white, not black")

    @unittest.skipUnless(_has_webp(), "Pillow built without WebP support")
    def test_max_bytes_lowers_quality_until_it_fits(self) -> None:
        rng = np.random.default_rng(7)
        noise = rng.integers(0, 256, size=(600, 600, 3), dtype=np.uint8)
        src = self.tmp / "noise.png"
        Image.fromarray(noise, "RGB").save(src)
        dst = self.tmp / "noise.webp"
        info = optimize_for_web(src, dst, max_dimension=600, format="webp", quality=92, min_quality=40,
                                max_bytes=40000)
        self.assertTrue(info["within_limit"])
        self.assertLessEqual(dst.stat().st_size, 40000)
        self.assertLessEqual(info["quality"], 92)

    def test_default_dst_and_format_from_suffix(self) -> None:
        src = self._gradient(self.tmp / "small.png", size=(320, 180))
        info = optimize_for_web(src, max_dimension=1600)
        self.assertEqual(Path(info["dst"]), src.with_suffix(".webp") if _has_webp() else Path(info["dst"]))
        self.assertTrue(Path(info["dst"]).is_file())

    def test_png_optimize_and_no_upscale(self) -> None:
        src = self._gradient(self.tmp / "small.png", size=(320, 180))
        dst = self.tmp / "small-opt.png"
        info = optimize_for_web(src, dst, max_dimension=1600, format="png")
        self.assertFalse(info["resized"])
        self.assertEqual((info["width"], info["height"]), (320, 180))
        self.assertTrue(dst.is_file())

    def test_invalid_inputs(self) -> None:
        with self.assertRaises(PostprocessError):
            optimize_for_web(self.tmp / "missing.png", self.tmp / "x.webp")
        src = self._gradient(self.tmp / "small.png", size=(64, 64))
        with self.assertRaises(PostprocessError):
            optimize_for_web(src, self.tmp / "x.bmp", format="bmp")
        with self.assertRaises(PostprocessError):
            overlay_text(src, "x", font_path=self.tmp / "missing-font.ttf")

    def test_optimize_cli(self) -> None:
        src = self._gradient(self.tmp / "cli.png", size=(800, 400))
        dst = self.tmp / "cli-out.webp" if _has_webp() else self.tmp / "cli-out.png"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["optimize", "--src", str(src), "--dst", str(dst), "--max-dim", "400",
                         "--format", "webp" if _has_webp() else "png"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["width"], 400)


if __name__ == "__main__":
    unittest.main()

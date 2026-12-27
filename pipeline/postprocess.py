#!/usr/bin/env python3
"""Pillow 후처리 유틸리티 — 한글 캡션 오버레이 · 크로마키/스프라이트 정규화 · 웹 배포 최적화.

세 갈래:
  1) ``overlay_text``      이미지에 한글 텍스트/캡션을 박스·줄바꿈·테두리와 함께 조판 (한글 폰트 자동 탐색)
  2) ``remove_chroma_key`` / ``normalize_sprite_sheet``
                           단색 배경(크로마키) 제거 → 바운딩 박스 크롭 → 셀 크기 정규화 → 바닥 앵커 정렬 → alpha 비율 QA
  3) ``optimize_for_web``  리사이즈 + JPEG/WebP 변환 (+ max_bytes 맞춤 품질 조정)

CLI:
    python -m pipeline.postprocess overlay     --src in.png --dst out.png --text "한글 캡션" --position bottom
    python -m pipeline.postprocess chroma      --src in.png --dst out.png --key auto
    python -m pipeline.postprocess spritesheet --src sheet.png --dst norm.png --cols 2 --rows 2 --cell 256x256
    python -m pipeline.postprocess optimize    --src in.png --dst out.webp --max-dim 1600 --format webp
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFont, UnidentifiedImageError

__all__ = [
    "PostprocessError",
    "KoreanFontNotFoundError",
    "KOREAN_FONT_ENV",
    "find_korean_font",
    "parse_color",
    "wrap_text",
    "overlay_text",
    "detect_corner_key_color",
    "remove_chroma_key",
    "alpha_ratio",
    "crop_to_alpha",
    "normalize_sprite_sheet",
    "optimize_for_web",
    "main",
]


class PostprocessError(Exception):
    """후처리 공통 오류."""


class KoreanFontNotFoundError(PostprocessError):
    """한글 글리프를 가진 폰트를 찾지 못함 — 설치·지정 방법을 안내한다."""


KOREAN_FONT_ENV = "IMAGE_PIPELINE_KO_FONT"

# 알려진 한글 폰트 경로 (Linux·macOS·Windows, 배포판마다 흔한 순서대로)
_KOREAN_FONT_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/pickle-hwp/NotoSansCJKkr-Regular.otf",
    "/usr/share/fonts/pickle-hwp/NotoSansCJKkr-Regular.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJKkr-Regular.otf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJKkr-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansKR-Regular.ttf",
    "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
    "/usr/share/fonts/truetype/nanum/NanumBarunGothic.ttf",
    "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
    "/Library/Fonts/AppleSDGothicNeo.ttc",
    "/System/Library/Fonts/AppleSDGothicNeo.ttc",
    "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
    "C:/Windows/Fonts/malgun.ttf",
    "C:/Windows/Fonts/malgunbd.ttf",
)

_KOREAN_FONT_DIRS: tuple[str, ...] = (
    "/usr/share/fonts",
    "/usr/local/share/fonts",
    "~/.local/share/fonts",
    "~/.fonts",
    "/Library/Fonts",
    "/System/Library/Fonts",
    "C:/Windows/Fonts",
)

# 파일 이름에 이 조각이 들어가면 한글 폰트 후보 (품질 순서)
_KOREAN_NAME_HINTS: tuple[str, ...] = (
    "notosanscjk",
    "notosanskr",
    "notoserifcjk",
    "nanumgothic",
    "nanumbarungothic",
    "applesdgothic",
    "malgun",
    "pretendard",
    "spoqa",
    "gothicneo",
    "unifont",
)

_FONT_SUFFIXES = (".ttf", ".otf", ".ttc")


# ---------------------------------------------------------------------------
# 색·이미지 공통 도우미
# ---------------------------------------------------------------------------


def parse_color(value: Any, *, alpha: int | None = None) -> tuple[int, int, int, int]:
    """'#RRGGBB' · '#RRGGBBAA' · 'r,g,b[,a]' · (r,g,b[,a]) · 색 이름 → (R,G,B,A)."""
    if isinstance(value, (tuple, list)):
        nums = list(value)
        if len(nums) == 3:
            nums.append(255)
        if len(nums) != 4:
            raise PostprocessError(f"color tuple must have 3 or 4 values, got {value!r}")
        rgb = [int(round(float(v))) for v in nums]
        if any(v < 0 or v > 255 for v in rgb):
            raise PostprocessError(f"color values must be 0..255, got {value!r}")
        rgba = (rgb[0], rgb[1], rgb[2], rgb[3])
        return rgba if alpha is None else (rgba[0], rgba[1], rgba[2], int(alpha))

    if not isinstance(value, str):
        raise PostprocessError(f"unsupported color value: {value!r}")
    text = value.strip()
    if text.startswith("#"):
        hexpart = text[1:]
        if len(hexpart) == 6:
            r, g, b = (int(hexpart[i:i + 2], 16) for i in (0, 2, 4))
            a = 255
        elif len(hexpart) == 8:
            r, g, b, a = (int(hexpart[i:i + 2], 16) for i in (0, 2, 4, 6))
        elif len(hexpart) == 3:
            r, g, b = (int(ch * 2, 16) for ch in hexpart)
            a = 255
        else:
            raise PostprocessError(f"unsupported hex color: {value!r}")
        rgba = (r, g, b, a)
        return rgba if alpha is None else (r, g, b, int(alpha))

    if "," in text:
        parts = [p.strip() for p in text.split(",") if p.strip() != ""]
        if len(parts) in (3, 4):
            return parse_color([int(p) for p in parts], alpha=alpha)

    try:
        r, g, b = ImageColor.getrgb(text)[:3]
    except ValueError as exc:
        raise PostprocessError(f"unsupported color name: {value!r}") from exc
    return (r, g, b, 255) if alpha is None else (r, g, b, int(alpha))


def _open_image(src: str | Path | Image.Image) -> Image.Image:
    if isinstance(src, Image.Image):
        return src
    try:
        with Image.open(src) as img:
            img.load()
            return img.copy()
    except FileNotFoundError as exc:
        raise PostprocessError(f"image not found: {src}") from exc
    except UnidentifiedImageError as exc:
        raise PostprocessError(f"not a readable image: {src}") from exc


def _save_image(img: Image.Image, dst: str | Path) -> Path:
    dst_path = Path(dst)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    suffix = dst_path.suffix.lower()
    if suffix in (".jpg", ".jpeg"):
        rgb = _flatten_on_white(img)
        rgb.save(dst_path, format="JPEG", quality=95, optimize=True)
    elif suffix == ".webp":
        img.save(dst_path, format="WEBP", quality=95, method=6)
    elif suffix == ".png":
        img.save(dst_path, format="PNG", optimize=True)
    else:
        raise PostprocessError(f"unsupported output format: {dst_path.suffix!r} (use .png, .jpg, .webp)")
    return dst_path


def _flatten_on_white(img: Image.Image, background: tuple[int, int, int] = (255, 255, 255)) -> Image.Image:
    if img.mode == "RGBA":
        base = Image.new("RGB", img.size, background)
        base.paste(img.convert("RGB"), mask=img.getchannel("A"))
        return base
    return img.convert("RGB")


# ---------------------------------------------------------------------------
# 1) 한글 폰트 탐색 + 텍스트 오버레이
# ---------------------------------------------------------------------------


def _font_covers_korean(path: Path) -> bool:
    """폰트 cmap 이 한글 음절을 실제로 갖고 있는지 확인. fontTools 가 없으면 이름을 신뢰한다."""
    try:
        from fontTools.ttLib import TTCollection, TTFont  # type: ignore
    except Exception:
        return True
    probe = "가나다라마바사한글"

    def _covers(font_obj: Any) -> bool:
        cmap = font_obj.getBestCmap() or {}
        return all(ord(ch) in cmap for ch in probe)

    try:
        if path.suffix.lower() == ".ttc":
            coll = TTCollection(str(path), lazy=True)
            try:
                return any(_covers(font_obj) for font_obj in coll.fonts)
            finally:
                coll.close()
        font_obj = TTFont(str(path), lazy=True, fontNumber=0)
        try:
            return _covers(font_obj)
        finally:
            font_obj.close()
    except Exception:
        return False


def _guidance(looked: Iterable[str]) -> str:
    checked = ", ".join(list(looked)[:8]) or "(none)"
    return (
        "No Korean-capable font was found, so Korean text cannot be rendered.\n"
        "Fix one of these:\n"
        "  - install a Korean font: Debian/Ubuntu `sudo apt-get install -y fonts-noto-cjk` or `fonts-nanum`; "
        "macOS `brew install --cask font-noto-sans-cjk-kr`\n"
        "  - or pass an explicit font: overlay_text(..., font_path='/path/to/NotoSansCJKkr-Regular.otf')\n"
        f"  - or set the environment variable {KOREAN_FONT_ENV}=/path/to/font\n"
        f"(looked in: {checked})"
    )


def find_korean_font(
    *,
    candidate_paths: Sequence[str | Path] | None = None,
    search_dirs: Sequence[str | Path] | None = None,
    use_fc_list: bool = True,
    env_var: str = KOREAN_FONT_ENV,
    verify: bool = True,
) -> Path:
    """설치된 한글 폰트를 찾아 경로를 반환. 못 찾으면 KoreanFontNotFoundError(안내 포함)."""
    looked: list[str] = []

    env_value = os.environ.get(env_var)
    if env_value:
        env_path = Path(env_value).expanduser()
        if not env_path.is_file():
            raise KoreanFontNotFoundError(
                f"{env_var} points to a missing file: {env_path}. Unset it or point it to a Korean font file (.ttf/.otf/.ttc)."
            )
        if verify and not _font_covers_korean(env_path):
            raise KoreanFontNotFoundError(
                f"{env_var} points to a font without Hangul glyphs: {env_path}. Point it to a Korean font such as NotoSansCJKkr."
            )
        return env_path.resolve()

    candidates = _KOREAN_FONT_CANDIDATES if candidate_paths is None else candidate_paths
    for raw in candidates:
        p = Path(raw).expanduser()
        looked.append(str(p))
        if p.is_file() and (not verify or _font_covers_korean(p)):
            return p.resolve()

    dirs = _KOREAN_FONT_DIRS if search_dirs is None else search_dirs
    found: list[tuple[int, str, Path]] = []
    for raw_dir in dirs:
        d = Path(raw_dir).expanduser()
        if not d.is_dir():
            continue
        for path in d.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in _FONT_SUFFIXES:
                continue
            name = path.name.lower()
            rank = next((i for i, hint in enumerate(_KOREAN_NAME_HINTS) if hint in name), None)
            if rank is None:
                continue
            found.append((rank, str(path), path))
    for _rank, _s, path in sorted(found):
        looked.append(str(path))
        if not verify or _font_covers_korean(path):
            return path.resolve()

    if use_fc_list and shutil.which("fc-list"):
        try:
            proc = subprocess.run(
                ["fc-list", ":lang=ko", "-f", "%{file}\n"],
                capture_output=True, text=True, timeout=15,
            )
            fc_paths: list[Path] = []
            for line in proc.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                p = Path(line.replace("\\:", ":"))
                looked.append(line)
                if p.is_file():
                    fc_paths.append(p)
            fc_paths.sort(key=lambda p: (
                -next((i for i, h in enumerate(_KOREAN_NAME_HINTS) if h in p.name.lower()), 99),
                "mono" in p.name.lower(),
                "serif" in p.name.lower(),
                p.name,
            ))
            for p in fc_paths:
                if not verify or _font_covers_korean(p):
                    return p.resolve()
        except (OSError, subprocess.SubprocessError):
            pass

    raise KoreanFontNotFoundError(_guidance(looked))


def _measure(font: ImageFont.FreeTypeFont, text: str) -> float:
    if not text:
        return 0.0
    try:
        return float(font.getlength(text))
    except AttributeError:  # pragma: no cover - very old Pillow
        bbox = font.getbbox(text)
        return float(bbox[2] - bbox[0])


def _split_long_token(token: str, font: ImageFont.FreeTypeFont, max_width: float) -> list[str]:
    """max_width 보다 긴 낱말을 글자 단위로 쪼갠다 (한글은 띄어쓰기 없이도 줄바꿈 가능)."""
    chunks: list[str] = []
    current = ""
    for ch in token:
        if _measure(font, current + ch) <= max_width or not current:
            current += ch
        else:
            chunks.append(current)
            current = ch
    if current:
        chunks.append(current)
    return chunks


def wrap_text(text: str, font: ImageFont.FreeTypeFont, max_width: float) -> list[str]:
    """픽셀 폭 기준 줄바꿈. 명시적 '\\n' 문단을 먼저 나누고, 공백 우선·한글은 글자 단위로도 나눈다."""
    if text == "":
        return []
    lines: list[str] = []
    for paragraph in text.split("\n"):
        if paragraph == "":
            lines.append("")
            continue
        current = ""
        for word in paragraph.split(" "):
            if word == "":
                continue
            candidate = word if current == "" else current + " " + word
            if _measure(font, candidate) <= max_width:
                current = candidate
                continue
            if current:
                lines.append(current)
                current = ""
            if _measure(font, word) <= max_width:
                current = word
            else:
                pieces = _split_long_token(word, font, max_width)
                lines.extend(pieces[:-1])
                current = pieces[-1] if pieces else ""
        lines.append(current)
    return lines


def _scaled_alpha(rgba: tuple[int, int, int, int], opacity: int) -> tuple[int, int, int, int]:
    a = int(round(rgba[3] * max(0, min(255, opacity)) / 255))
    return rgba[0], rgba[1], rgba[2], a


def _resolve_position(position: Any, width: int, height: int, box_w: int, box_h: int, margin: int) -> tuple[int, int]:
    if isinstance(position, (tuple, list)) and len(position) == 2:
        x, y = int(position[0]), int(position[1])
    elif isinstance(position, str):
        key = position.strip().lower().replace("_", "-")
        if key == "top":
            x, y = (width - box_w) // 2, margin
        elif key == "bottom":
            x, y = (width - box_w) // 2, height - margin - box_h
        elif key in ("center", "middle"):
            x, y = (width - box_w) // 2, (height - box_h) // 2
        elif key == "top-left":
            x, y = margin, margin
        elif key == "top-right":
            x, y = width - margin - box_w, margin
        elif key == "bottom-left":
            x, y = margin, height - margin - box_h
        elif key == "bottom-right":
            x, y = width - margin - box_w, height - margin - box_h
        else:
            raise PostprocessError(
                f"unknown position {position!r}; use top/bottom/center/top-left/top-right/bottom-left/bottom-right or (x, y)"
            )
    else:
        raise PostprocessError(f"position must be a string or (x, y) tuple, got {position!r}")
    x = max(0, min(width - box_w, x))
    y = max(0, min(height - box_h, y))
    return x, y


def overlay_text(
    src: str | Path | Image.Image,
    text: str,
    dst: str | Path | None = None,
    *,
    font_path: str | Path | None = None,
    font_size: int = 64,
    color: Any = (255, 255, 255, 255),
    stroke_width: int = 0,
    stroke_color: Any = (0, 0, 0, 255),
    position: Any = "bottom",
    margin: int = 48,
    box_color: Any = (0, 0, 0, 170),
    box_radius: int = 24,
    box_padding: int = 28,
    max_width_ratio: float = 0.88,
    max_height_ratio: float = 0.65,
    line_spacing: float = 1.18,
    align: str = "center",
    min_font_size: int = 16,
    auto_shrink: bool = True,
    opacity: int = 255,
) -> Image.Image:
    """이미지에 한글 텍스트/캡션을 박스·줄바꿈·테두리와 함께 그린다.

    - 글꼴은 ``font_path`` → 환경변수 ``IMAGE_PIPELINE_KO_FONT`` → 설치된 한글 폰트 자동 탐색 순.
    - ``position``: 'top' | 'bottom' | 'center' | 'top-left' | ... 문자열 또는 박스 좌상단 (x, y).
    - ``box_color=None`` 이면 배경 박스 없이 글자(테두리)만 그린다.
    - 박스 폭을 넘는 글자는 줄바꿈되고, 그래도 세로가 넘치면 ``auto_shrink`` 가 글자 크기를 줄인다.
    - ``dst`` 가 있으면 저장(.png/.jpg/.webp) 후 RGBA 이미지를 반환한다.
    """
    if not isinstance(text, str):
        raise PostprocessError("text must be a string")
    base = _open_image(src).convert("RGBA")
    width, height = base.size
    resolved_font = Path(font_path).expanduser() if font_path else find_korean_font()
    if font_path and not resolved_font.is_file():
        raise KoreanFontNotFoundError(f"font_path does not exist: {resolved_font}")

    fill = parse_color(color)
    stroke_fill = parse_color(stroke_color)
    has_box = box_color is not None
    box_rgba = parse_color(box_color) if has_box else None
    pad = int(box_padding) if has_box else 0
    m = int(margin)
    max_text_width = max(1.0, float(width - 2 * m - 2 * pad))
    max_text_height = float(max(1, int(height * max_height_ratio)))
    size = max(int(min_font_size), int(font_size))

    scratch = ImageDraw.Draw(base)
    while True:
        font = ImageFont.truetype(str(resolved_font), size)
        lines = wrap_text(text, font, max_text_width)
        joined = "\n".join(lines)
        spacing = int(round(size * max(0.0, line_spacing - 1.0)))
        bbox = scratch.multiline_textbbox((0, 0), joined or " ", font=font, spacing=spacing,
                                          align=align, stroke_width=stroke_width)
        block_w = max(1, int(math.ceil(bbox[2] - bbox[0])))
        block_h = max(1, int(math.ceil(bbox[3] - bbox[1])))
        fits_width = block_w <= max_text_width + 0.5
        fits_height = (block_h + 2 * pad) <= max_text_height + 0.5
        if not auto_shrink or (fits_width and fits_height) or size <= int(min_font_size):
            break
        next_size = max(int(min_font_size), size - max(1, size // 12))
        if next_size == size:
            break
        size = next_size

    box_w = min(width, block_w + 2 * pad)
    box_h = min(height, block_h + 2 * pad)
    box_x, box_y = _resolve_position(position, width, height, box_w, box_h, m)

    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    if has_box and box_rgba is not None:
        draw.rounded_rectangle(
            [box_x, box_y, box_x + box_w, box_y + box_h],
            radius=max(0, int(box_radius)),
            fill=_scaled_alpha(box_rgba, opacity),
        )

    if text != "":
        text_x = box_x + (box_w - block_w) / 2.0 - bbox[0]
        text_y = box_y + (box_h - block_h) / 2.0 - bbox[1]
        draw.multiline_text(
            (text_x, text_y),
            joined,
            font=font,
            fill=_scaled_alpha(fill, opacity),
            spacing=spacing,
            align=align,
            stroke_width=int(stroke_width),
            stroke_fill=_scaled_alpha(stroke_fill, opacity) if stroke_width else None,
        )

    result = Image.alpha_composite(base, overlay)
    if dst is not None:
        _save_image(result, dst)
    return result


# ---------------------------------------------------------------------------
# 2) 크로마키 제거 + 스프라이트 시트 정규화
# ---------------------------------------------------------------------------


def _rgba_array(image: Image.Image) -> np.ndarray:
    return np.asarray(image.convert("RGBA"), dtype=np.float32)


def detect_corner_key_color(image: Image.Image, corner_fraction: float = 0.04) -> tuple[int, int, int]:
    """네 모서리 패치 중 가장 균일한 패치의 중앙값 RGB 를 배경색으로 추정."""
    arr = np.asarray(image.convert("RGB"), dtype=np.float32)
    h, w = arr.shape[:2]
    ph = max(2, int(round(h * corner_fraction)))
    pw = max(2, int(round(w * corner_fraction)))
    patches = [arr[:ph, :pw], arr[:ph, -pw:], arr[-ph:, :pw], arr[-ph:, -pw:]]
    best: tuple[float, tuple[int, int, int]] | None = None
    for patch in patches:
        pixels = patch.reshape(-1, 3)
        median = np.median(pixels, axis=0)
        spread = float(np.mean(np.abs(pixels - median)))
        key = (int(round(median[0])), int(round(median[1])), int(round(median[2])))
        if best is None or spread < best[0]:
            best = (spread, key)
    assert best is not None
    return best[1]


def _resolve_key_color(key_color: Any, image: Image.Image, corner_fraction: float) -> tuple[int, int, int]:
    if key_color is None or (isinstance(key_color, str) and key_color.strip().lower() == "auto"):
        return detect_corner_key_color(image, corner_fraction)
    rgba = parse_color(key_color)
    return rgba[0], rgba[1], rgba[2]


def remove_chroma_key(
    image: str | Path | Image.Image,
    key_color: Any = None,
    *,
    tolerance: float = 45.0,
    softness: float = 18.0,
    despill: bool = True,
    corner_fraction: float = 0.04,
) -> Image.Image:
    """단색 배경(크로마키)을 alpha 0 으로 제거한 RGBA 이미지를 반환.

    - ``key_color``: None/'auto' → 모서리에서 자동 추정, 또는 '#00FF00'/(0,255,0).
    - ``tolerance``: 키 색과의 RGB 유클리드 거리가 이 값 이하면 완전 투명.
    - ``softness``: tolerance 바깥 이 폭만큼 alpha 를 부드럽게 올린다(0 이면 이진 마스크).
    - ``despill``: 경계의 키 색 번짐(예: 초록 테두리)을 이웃 채널 최댓값으로 깎아 낸다.
    """
    img = _open_image(image).convert("RGBA")
    arr = _rgba_array(img).copy()
    rgb = arr[..., :3]
    alpha = arr[..., 3]
    key = _resolve_key_color(key_color, img, corner_fraction)
    key_vec = np.array(key, dtype=np.float32)
    dist = np.sqrt(np.sum((rgb - key_vec) ** 2, axis=-1))
    if softness and softness > 0:
        key_alpha = np.clip((dist - tolerance) / float(softness), 0.0, 1.0)
    else:
        key_alpha = (dist > tolerance).astype(np.float32)
    new_alpha = np.clip(alpha * key_alpha, 0.0, 255.0)

    if despill:
        dominant = [c for c in range(3) if key_vec[c] - np.mean([key_vec[o] for o in range(3) if o != c]) > 24.0]
        if dominant:
            edge = (key_alpha > 0.0) & (new_alpha > 0.0) & (dist <= tolerance + max(softness, 0.0) * 2.0 + 24.0)
            for c in dominant:
                others = [o for o in range(3) if o != c]
                cap = rgb[..., others].max(axis=-1)
                rgb[..., c] = np.where(edge & (rgb[..., c] > cap), cap, rgb[..., c])

    out = np.dstack([rgb, new_alpha]).clip(0, 255).astype(np.uint8)
    return Image.fromarray(out, "RGBA")


def alpha_ratio(image: Image.Image, alpha_threshold: int = 16) -> float:
    """이미지에서 alpha >= threshold 인 픽셀 비율 (0..1)."""
    rgba = _rgba_array(image)
    return float(np.mean(rgba[..., 3] >= alpha_threshold))


def crop_to_alpha(image: Image.Image, *, alpha_threshold: int = 16, padding: int = 0) -> tuple[Image.Image, tuple[int, int, int, int] | None]:
    """alpha 가 있는 픽셀들의 바운딩 박스로 크롭. (cropped, (left, top, right, bottom)) — 비어 있으면 bbox None."""
    img = image.convert("RGBA")
    rgba = np.asarray(img)
    ys, xs = np.nonzero(rgba[..., 3] >= alpha_threshold)
    if len(xs) == 0:
        return Image.new("RGBA", (0, 0), (0, 0, 0, 0)), None
    left = max(0, int(xs.min()) - padding)
    top = max(0, int(ys.min()) - padding)
    right = min(img.width, int(xs.max()) + 1 + padding)
    bottom = min(img.height, int(ys.max()) + 1 + padding)
    return img.crop((left, top, right, bottom)), (left, top, right, bottom)


def normalize_sprite_sheet(
    image: str | Path | Image.Image,
    *,
    cols: int,
    rows: int | None = None,
    frame_count: int | None = None,
    cell_size: tuple[int, int] = (256, 256),
    key_color: Any = "auto",
    tolerance: float = 45.0,
    softness: float = 18.0,
    despill: bool = True,
    scale_margin: float = 0.06,
    bottom_padding: int | None = None,
    anchor: str = "bottom-center",
    min_alpha_ratio: float = 0.02,
    max_alpha_ratio: float = 0.90,
    alpha_threshold: int = 16,
) -> dict[str, Any]:
    """크로마키 제거 → 프레임별 바운딩 박스 크롭 → 셀 정규화 → 앵커 정렬 → alpha 비율 QA.

    반환 dict: ``{"image": PIL.Image, "frames": [...], "warnings": [...], "ok": bool, ...}``.
    각 frame: index, cell(col,row), source_bbox, placed_bbox, scale, alpha_ratio, status.
    """
    if cols < 1:
        raise PostprocessError("cols must be >= 1")
    if rows is None:
        if frame_count is None:
            raise PostprocessError("rows or frame_count is required")
        rows = int(math.ceil(frame_count / cols))
    if rows < 1:
        raise PostprocessError("rows must be >= 1")
    if frame_count is None:
        frame_count = cols * rows
    if frame_count < 1 or frame_count > cols * rows:
        raise PostprocessError(f"frame_count must be in 1..{cols * rows}, got {frame_count}")
    if anchor not in ("bottom-center", "center", "bottom-left", "bottom-right", "center-left", "center-right"):
        raise PostprocessError(f"unsupported anchor: {anchor!r}")

    cell_w, cell_h = int(cell_size[0]), int(cell_size[1])
    if cell_w < 2 or cell_h < 2:
        raise PostprocessError("cell_size must be at least 2x2")

    src = _open_image(image)
    if key_color is not None and not (isinstance(key_color, str) and key_color.strip().lower() == "none"):
        work = remove_chroma_key(src, key_color, tolerance=tolerance, softness=softness,
                                 despill=despill)
    else:
        work = src.convert("RGBA")

    src_w, src_h = work.size
    src_cell_w = src_w // cols
    src_cell_h = src_h // rows
    if src_cell_w < 1 or src_cell_h < 1:
        raise PostprocessError(f"source {src_w}x{src_h} is too small for a {cols}x{rows} grid")

    margin_px = max(1, int(round(min(cell_w, cell_h) * float(scale_margin))))
    bottom_pad = margin_px if bottom_padding is None else int(bottom_padding)
    target_w = max(1, cell_w - 2 * margin_px)
    target_h = max(1, cell_h - bottom_pad - margin_px)

    sheet = Image.new("RGBA", (cols * cell_w, rows * cell_h), (0, 0, 0, 0))
    frames: list[dict[str, Any]] = []
    warnings: list[str] = []

    for index in range(frame_count):
        col = index % cols
        row = index // cols
        cell = work.crop((col * src_cell_w, row * src_cell_h,
                          (col + 1) * src_cell_w, (row + 1) * src_cell_h))
        cropped, bbox = crop_to_alpha(cell, alpha_threshold=alpha_threshold)
        info: dict[str, Any] = {
            "index": index,
            "cell": [col, row],
            "source_bbox": list(bbox) if bbox else None,
            "placed_bbox": None,
            "scale": None,
            "alpha_ratio": 0.0,
            "status": "ok",
        }
        frames.append(info)
        if bbox is None:
            info["status"] = "empty"
            warnings.append(f"frame {index}: no visible pixels (empty cell)")
            continue

        bw, bh = cropped.size
        scale = min(target_w / bw, target_h / bh)
        new_w = max(1, int(round(bw * scale)))
        new_h = max(1, int(round(bh * scale)))
        resized = cropped.resize((new_w, new_h), Image.LANCZOS)

        origin_x = col * cell_w
        origin_y = row * cell_h
        if anchor == "bottom-center":
            px = origin_x + (cell_w - new_w) // 2
            py = origin_y + cell_h - bottom_pad - new_h
        elif anchor == "bottom-left":
            px = origin_x + margin_px
            py = origin_y + cell_h - bottom_pad - new_h
        elif anchor == "bottom-right":
            px = origin_x + cell_w - margin_px - new_w
            py = origin_y + cell_h - bottom_pad - new_h
        elif anchor == "center":
            px = origin_x + (cell_w - new_w) // 2
            py = origin_y + (cell_h - new_h) // 2
        elif anchor == "center-left":
            px = origin_x + margin_px
            py = origin_y + (cell_h - new_h) // 2
        else:  # center-right
            px = origin_x + cell_w - margin_px - new_w
            py = origin_y + (cell_h - new_h) // 2

        sheet.alpha_composite(resized, (px, py))
        ratio = alpha_ratio(resized, alpha_threshold)
        cell_fill = ratio * (new_w * new_h) / float(cell_w * cell_h)
        info.update({
            "placed_bbox": [px, py, px + new_w, py + new_h],
            "scale": round(scale, 6),
            "alpha_ratio": round(ratio, 6),
            "cell_fill_ratio": round(cell_fill, 6),
        })
        if cell_fill < min_alpha_ratio:
            info["status"] = "alpha_low"
            warnings.append(
                f"frame {index}: visible pixels fill {cell_fill:.2%} of the cell (< {min_alpha_ratio:.2%}); "
                "frame may be nearly empty"
            )
        elif ratio > max_alpha_ratio:
            info["status"] = "alpha_high"
            warnings.append(
                f"frame {index}: visible pixels fill {ratio:.2%} of the sprite box (> {max_alpha_ratio:.2%}); "
                "background removal may have failed"
            )

    return {
        "image": sheet,
        "cols": cols,
        "rows": rows,
        "frame_count": frame_count,
        "cell_size": [cell_w, cell_h],
        "anchor": anchor,
        "key_color": key_color if not (key_color is None or key_color == "auto") else "auto",
        "frames": frames,
        "warnings": warnings,
        "ok": all(f["status"] == "ok" for f in frames),
    }


# ---------------------------------------------------------------------------
# 3) 웹 배포용 최적화
# ---------------------------------------------------------------------------

_FORMAT_ALIASES = {
    "jpg": "jpeg",
    "jpeg": "jpeg",
    "webp": "webp",
    "png": "png",
}


def _resize_to_max(img: Image.Image, max_dimension: int) -> tuple[Image.Image, bool]:
    w, h = img.size
    longest = max(w, h)
    if longest <= max_dimension:
        return img, False
    factor = max_dimension / float(longest)
    new_size = (max(1, int(round(w * factor))), max(1, int(round(h * factor))))
    return img.resize(new_size, Image.LANCZOS), True


def _encode(img: Image.Image, fmt: str, quality: int) -> bytes:
    buf = io.BytesIO()
    if fmt == "jpeg":
        img.save(buf, format="JPEG", quality=int(quality), optimize=True, progressive=True)
    elif fmt == "webp":
        img.save(buf, format="WEBP", quality=int(quality), method=6)
    else:
        img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def optimize_for_web(
    src: str | Path | Image.Image,
    dst: str | Path | None = None,
    *,
    max_dimension: int = 1600,
    format: str | None = None,
    quality: int = 82,
    min_quality: int = 40,
    max_bytes: int | None = None,
    background: Any = (255, 255, 255, 255),
) -> dict[str, Any]:
    """긴 변을 ``max_dimension`` 이하로 줄이고 JPEG/WebP/PNG 로 저장. ``max_bytes`` 면 품질·크기를 낮춰 맞춘다."""
    if max_dimension < 1:
        raise PostprocessError("max_dimension must be >= 1")
    img = _open_image(src)
    src_bytes = Path(src).stat().st_size if isinstance(src, (str, Path)) and Path(src).is_file() else None
    original_size = img.size

    if format is None:
        if dst is not None:
            format = Path(dst).suffix.lstrip(".").lower() or "webp"
        else:
            format = "webp"
    fmt = _FORMAT_ALIASES.get(format.lower())
    if fmt is None:
        raise PostprocessError(f"unsupported format: {format!r} (use webp, jpeg, png)")

    if dst is None:
        suffix = ".jpg" if fmt == "jpeg" else f".{fmt}"
        if isinstance(src, (str, Path)):
            dst = Path(src).with_suffix(suffix)
        else:
            raise PostprocessError("dst is required when src is an in-memory image")
    dst_path = Path(dst)

    if fmt == "jpeg":
        prepared = _flatten_on_white(img.convert("RGBA") if img.mode != "RGB" else img,
                                     parse_color(background)[:3])
    elif fmt == "webp":
        prepared = img.convert("RGBA") if ("A" in img.mode or "transparency" in img.info) else img.convert("RGB")
    else:
        prepared = img.convert("RGBA") if ("A" in img.mode or "transparency" in img.info) else img.convert("RGB")

    resized_img, did_resize = _resize_to_max(prepared, int(max_dimension))

    q = max(int(min_quality), min(int(quality), 95))
    data = _encode(resized_img, fmt, q)
    rounds = 0
    within_limit: bool | None = None
    if max_bytes is not None:
        while True:
            rounds += 1
            if len(data) <= max_bytes:
                within_limit = True
                break
            if fmt == "png":
                within_limit = False
                break
            if q > int(min_quality):
                q = max(int(min_quality), q - 8)
                data = _encode(resized_img, fmt, q)
                continue
            # 최저 품질에서도 초과 → 크기를 줄여 최저 품질 그대로 다시 시도
            w, h = resized_img.size
            if min(w, h) <= 16 or rounds > 40:
                within_limit = False
                break
            resized_img = resized_img.resize((max(1, int(w * 0.75)), max(1, int(h * 0.75))), Image.LANCZOS)
            did_resize = True
            data = _encode(resized_img, fmt, q)

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    dst_path.write_bytes(data)

    return {
        "src": str(src) if isinstance(src, (str, Path)) else None,
        "dst": str(dst_path),
        "format": fmt,
        "width": resized_img.size[0],
        "height": resized_img.size[1],
        "original_width": original_size[0],
        "original_height": original_size[1],
        "bytes": len(data),
        "src_bytes": src_bytes,
        "saved_ratio": round(len(data) / src_bytes, 4) if src_bytes else None,
        "resized": did_resize,
        "quality": q,
        "max_dimension": int(max_dimension),
        "max_bytes": max_bytes,
        "within_limit": within_limit,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _json_safe_sheet_result(result: dict[str, Any], dst: str) -> dict[str, Any]:
    out = {k: v for k, v in result.items() if k != "image"}
    out["image"] = {"path": dst, "width": result["image"].width, "height": result["image"].height}
    return out


def _parse_cell(value: str) -> tuple[int, int]:
    parts = value.lower().replace("×", "x").split("x")
    if len(parts) != 2:
        raise argparse.ArgumentTypeError("cell must look like 256x256")
    return int(parts[0]), int(parts[1])


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m pipeline.postprocess",
                                     description="Pillow 후처리: 한글 오버레이 · 크로마키/스프라이트 · 웹 최적화")
    sub = parser.add_subparsers(dest="command", required=True)

    p_overlay = sub.add_parser("overlay", help="한글 텍스트/캡션 오버레이")
    p_overlay.add_argument("--src", required=True)
    p_overlay.add_argument("--dst", required=True)
    p_overlay.add_argument("--text", required=True)
    p_overlay.add_argument("--font", default=None, help="한글 폰트 경로 (없으면 자동 탐색)")
    p_overlay.add_argument("--font-size", type=int, default=64)
    p_overlay.add_argument("--color", default="#FFFFFF")
    p_overlay.add_argument("--stroke-width", type=int, default=0)
    p_overlay.add_argument("--stroke-color", default="#000000")
    p_overlay.add_argument("--position", default="bottom")
    p_overlay.add_argument("--margin", type=int, default=48)
    p_overlay.add_argument("--box-color", default="#000000AA", help="'none' 이면 박스 없음")
    p_overlay.add_argument("--box-radius", type=int, default=24)
    p_overlay.add_argument("--box-padding", type=int, default=28)
    p_overlay.add_argument("--max-width-ratio", type=float, default=0.88)
    p_overlay.add_argument("--line-spacing", type=float, default=1.18)
    p_overlay.add_argument("--align", default="center", choices=["left", "center", "right"])
    p_overlay.add_argument("--opacity", type=int, default=255)

    p_chroma = sub.add_parser("chroma", help="크로마키 단색 배경 제거")
    p_chroma.add_argument("--src", required=True)
    p_chroma.add_argument("--dst", required=True)
    p_chroma.add_argument("--key", default="auto", help="'auto' 또는 '#00FF00'")
    p_chroma.add_argument("--tolerance", type=float, default=45.0)
    p_chroma.add_argument("--softness", type=float, default=18.0)
    p_chroma.add_argument("--no-despill", action="store_true")

    p_sheet = sub.add_parser("spritesheet", help="스프라이트 시트 정규화(바닥 앵커·alpha QA)")
    p_sheet.add_argument("--src", required=True)
    p_sheet.add_argument("--dst", required=True)
    p_sheet.add_argument("--cols", type=int, required=True)
    p_sheet.add_argument("--rows", type=int, default=None)
    p_sheet.add_argument("--frame-count", type=int, default=None)
    p_sheet.add_argument("--cell", type=_parse_cell, default=(256, 256))
    p_sheet.add_argument("--key", default="auto", help="'auto' | 'none' | '#00FF00'")
    p_sheet.add_argument("--tolerance", type=float, default=45.0)
    p_sheet.add_argument("--softness", type=float, default=18.0)
    p_sheet.add_argument("--scale-margin", type=float, default=0.06)
    p_sheet.add_argument("--anchor", default="bottom-center")
    p_sheet.add_argument("--min-alpha-ratio", type=float, default=0.02)
    p_sheet.add_argument("--max-alpha-ratio", type=float, default=0.90)

    p_opt = sub.add_parser("optimize", help="웹 배포용 리사이즈 + JPEG/WebP 변환")
    p_opt.add_argument("--src", required=True)
    p_opt.add_argument("--dst", required=True)
    p_opt.add_argument("--max-dim", type=int, default=1600)
    p_opt.add_argument("--format", default=None, choices=["webp", "jpeg", "jpg", "png"])
    p_opt.add_argument("--quality", type=int, default=82)
    p_opt.add_argument("--min-quality", type=int, default=40)
    p_opt.add_argument("--max-bytes", type=int, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "overlay":
            box_color = None if str(args.box_color).strip().lower() in ("none", "") else args.box_color
            img = overlay_text(
                args.src, args.text, args.dst,
                font_path=args.font, font_size=args.font_size, color=args.color,
                stroke_width=args.stroke_width, stroke_color=args.stroke_color,
                position=args.position, margin=args.margin, box_color=box_color,
                box_radius=args.box_radius, box_padding=args.box_padding,
                max_width_ratio=args.max_width_ratio, line_spacing=args.line_spacing,
                align=args.align, opacity=args.opacity,
            )
            print(json.dumps({"ok": True, "command": "overlay", "dst": args.dst,
                              "width": img.width, "height": img.height}, ensure_ascii=False))
            return 0
        if args.command == "chroma":
            out = remove_chroma_key(args.src, args.key, tolerance=args.tolerance, softness=args.softness,
                                    despill=not args.no_despill)
            _save_image(out, args.dst)
            print(json.dumps({"ok": True, "command": "chroma", "dst": args.dst,
                              "alpha_ratio": round(alpha_ratio(out), 6)}, ensure_ascii=False))
            return 0
        if args.command == "spritesheet":
            result = normalize_sprite_sheet(
                args.src, cols=args.cols, rows=args.rows, frame_count=args.frame_count,
                cell_size=args.cell, key_color=args.key, tolerance=args.tolerance,
                softness=args.softness, scale_margin=args.scale_margin, anchor=args.anchor,
                min_alpha_ratio=args.min_alpha_ratio, max_alpha_ratio=args.max_alpha_ratio,
            )
            _save_image(result["image"], args.dst)
            summary = _json_safe_sheet_result(result, args.dst)
            summary["command"] = "spritesheet"
            print(json.dumps(summary, ensure_ascii=False))
            return 0 if result["ok"] else 1
        if args.command == "optimize":
            info = optimize_for_web(
                args.src, args.dst, max_dimension=args.max_dim, format=args.format,
                quality=args.quality, min_quality=args.min_quality, max_bytes=args.max_bytes,
            )
            info["ok"] = info.get("within_limit") is not False
            info["command"] = "optimize"
            print(json.dumps(info, ensure_ascii=False))
            return 0 if info["ok"] else 1
    except PostprocessError as exc:
        print(json.dumps({"ok": False, "code": type(exc).__name__, "message": str(exc)}, ensure_ascii=False))
        return 2
    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    sys.exit(main())

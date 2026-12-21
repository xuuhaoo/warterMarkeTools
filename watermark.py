#!/usr/bin/env python3
"""为图片、视频或整个目录添加可见水印和可读取的隐藏追踪标记。"""

from __future__ import annotations

import sys

if __name__ == "__main__":
    # A standalone invocation must not leave bytecode next to local source or
    # in an interpreter installed outside the tool's storage directory.
    sys.dont_write_bytecode = True

import argparse
import errno
import io
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import unicodedata
import uuid
import zlib
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

try:
    import numpy as np
    from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps
    import provenance
except ImportError:
    sys.exit("缺少依赖或 provenance.py。请确认脚本文件齐全，并先运行 bash watermaker.sh。")


FORMATS = {
    ".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP",
    ".bmp": "BMP", ".tif": "TIFF", ".tiff": "TIFF",
}
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm"}
DOWNLOAD_LIMIT = 64 * 1024 * 1024
PROVENANCE_SETTINGS = (
    "text", "watermark_image", "opacity", "color", "angle", "density", "font_size",
    "font", "bold", "watermark_width", "watermark_ratio", "layout", "quality",
)
TRACE_MAGIC = b"WMT1"
TRACE_METADATA_PREFIX = "watermaker-trace-v1:"
TRACE_STRING_MAGIC = b"WMT2"
TRACE_STRING_METADATA_PREFIX = "watermaker-trace-v2:"
TRACE_MAX_BYTES = 64
TRACE_STRING_FRAME_BYTES = (24, 48, 80)
# v1 固定使用 8×8 DCT、(3,2)/(2,3) 系数对、幅度差 40、12×16 块重复帧。
# 4 字节版本 + 16 字节 UUID + 4 字节 CRC32 = 192 bit；读取不需要原图。
# v2 保留同一 DCT 编码，载荷为 UTF-8 原文；按长度选择 12/24/40 行、16 列的重复帧。
TRACE_DCT = (np.cos(np.pi * (2 * np.arange(8) + 1)[None, :]
                    * np.arange(8)[:, None] / 16) * math.sqrt(2 / 8)).astype(np.float32)
TRACE_DCT[0] /= math.sqrt(2)


def normalize_trace_id(value: str) -> str:
    """CLI 和两种标记解码共用 ID 约束；保留普通字符串原文及旧 UUID 规范化语义。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("追踪 ID 不能为空或全为空白")
    if any(unicodedata.category(character) in ("Cc", "Zl", "Zp") for character in value):
        raise ValueError("追踪 ID 不能包含换行、制表符等控制字符")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError("追踪 ID 必须是有效的 UTF-8 字符串") from error
    if len(encoded) > TRACE_MAX_BYTES:
        raise ValueError(f"追踪 ID 最多 {TRACE_MAX_BYTES} 个 UTF-8 字节，当前为 {len(encoded)} 字节；不会自动截断")
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return value


def parse_args() -> argparse.Namespace:
    state_dir = Path(os.environ.get("WATERMAKER_HOME") or Path.home() / ".xuhaos_watermaker").expanduser().resolve()
    parser = argparse.ArgumentParser(
        description="给图片、视频每一帧或目录添加可见水印 / 隐藏字符串追踪，或只读检测标记；默认另存。",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("input", help="本地图片 / 视频文件、目录路径，或单张图片的 HTTP(S) URL")
    kind = parser.add_mutually_exclusive_group()
    kind.add_argument("--text", help="文字水印内容；与 --watermark-image 二选一")
    kind.add_argument("--watermark-image", metavar="PATH", help="图片水印的本地文件路径，推荐透明 PNG")
    parser.add_argument("--trace", action="store_true", help="添加隐藏追踪；每个输出独立 UUID，同一视频所有帧共用 UUID")
    parser.add_argument("--trace-id", metavar="TEXT", help="自定义追踪字符串，支持中文 / 空格 / 表情，最多 64 个 UTF-8 字节")
    inspect_mode = parser.add_mutually_exclusive_group()
    inspect_mode.add_argument("--read-trace", action="store_true", help="只读提取追踪 ID，并验证/检索本地来源档案；无匹配来源时不显示来源部分，视频逐帧检测")
    inspect_mode.add_argument("--verify-source", action="store_true", help="只读验证来源：先核对文件摘要、签名和受信公钥，再检索相似候选")
    inspect_mode.add_argument("--search-source", action="store_true", help="只读检索来源档案，区分精确文件匹配与内容相似候选")
    parser.add_argument("--provenance", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS,
                        help="默认关闭；--provenance 同时开启来源归档、数字签名和内容指纹，--no-provenance 关闭")
    parser.add_argument("--archive-dir", type=Path, default=state_dir / "archive", help="来源档案目录")
    parser.add_argument("--key-file", type=Path, default=state_dir / "identity" / "signing-key.pem", help="持久 Ed25519 私钥；首次归档自动生成，验证时不读取私钥")
    parser.add_argument("--trusted-key", type=Path, default=argparse.SUPPRESS, help="独立受信公钥 PEM 文件；来源验证默认使用本机公钥")
    parser.add_argument("--proof", type=Path, help="只验证/检索指定的签名凭证 JSON，可与 --trusted-key 跨机核验")
    parser.add_argument("--json", action="store_true", help="--verify-source / --search-source 输出 JSON；相似候选不等于精确验证通过")
    parser.add_argument("-o", "--output", help="输出目录或单文件路径；视频只输出 MP4")
    parser.add_argument("--opacity", type=float, default=0.2, help="不透明度 0～1；越小越透明")
    parser.add_argument("--color", default=argparse.SUPPRESS,
                        help="文字颜色，如 '#FF0000' 或 white (default: #FFFFFF)；图片未指定时保留原色")
    parser.add_argument("--angle", type=float, default=30, help="旋转角度 -360～360；正数逆时针，负数顺时针")
    parser.add_argument("--density", type=float, default=4, help="平铺密度 0.1～10；越大间隔越小")
    parser.add_argument("--font-size", type=int, default=argparse.SUPPRESS,
                        help="手动指定固定文字字号（像素）；默认随画面宽度缩放，1080 像素宽时为 36")
    parser.add_argument("--font", metavar="PATH", help="字体文件路径（TTF / TTC / OTF）；默认寻找 Mac 中文字体")
    parser.add_argument("--bold", action=argparse.BooleanOptionalAction, default=True,
                        help="文字默认加粗；--no-bold 使用普通字重")
    watermark_size = parser.add_mutually_exclusive_group()
    watermark_size.add_argument("--watermark-width", type=int, default=argparse.SUPPRESS,
                                help="手动指定图片水印旋转前的固定像素宽度；默认按画面宽度 10%% 自动缩放")
    watermark_size.add_argument("--watermark-ratio", type=float, default=0.1,
                                help="图片水印旋转前宽度占画面宽度的比例，范围 (0, 1]，保持原图比例")
    parser.add_argument("--layout", choices=("tile", "center"), default="tile", help="tile 全图平铺；center 单个居中")
    parser.add_argument("-r", "--recursive", action="store_true", help="图片 / 视频批处理时包含子目录，并保留目录结构")
    parser.add_argument("--overwrite", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS,
                        help="默认覆盖已有输出；--no-overwrite 跳过已有文件；始终保护输入原文件和水印文件")
    parser.add_argument("--quality", type=int, default=100, help="JPEG / WebP 图片输出质量 1～100；视频使用固定 H.264 CRF 18")
    args = parser.parse_args()
    args.state_dir = state_dir
    args.work_dir = state_dir / "work"
    args.archive_dir = args.archive_dir.expanduser().resolve()
    args.key_file = args.key_file.expanduser().resolve()
    trusted_key_specified = hasattr(args, "trusted_key")
    args.trusted_key = (args.trusted_key.expanduser().resolve() if trusted_key_specified
                        else args.key_file.with_name(args.key_file.stem + ".pub.pem"))
    if args.proof is not None:
        args.proof = args.proof.expanduser().resolve()
    args.font_size = getattr(args, "font_size", None)
    args.watermark_width = getattr(args, "watermark_width", None)
    if not hasattr(args, "color"):
        args.color = "#FFFFFF" if args.text is not None else None
    overwrite_specified = hasattr(args, "overwrite")
    provenance_specified = hasattr(args, "provenance")
    source_inspection = args.verify_source or args.search_source
    if args.read_trace or source_inspection:
        if (args.text is not None or args.watermark_image or args.trace or args.trace_id is not None
                or args.output or overwrite_specified or provenance_specified):
            parser.error("只读检测不能与水印写入、--trace、--trace-id、--output、覆盖或归档开关一起使用")
    elif args.text is None and not args.watermark_image and not args.trace and args.trace_id is None:
        parser.error("请指定 --text、--watermark-image、--trace 或 --trace-id；读取标记使用 --read-trace")
    if not overwrite_specified:
        args.overwrite = True
    if not provenance_specified:
        args.provenance = False
    if args.provenance:
        for path, option in ((args.archive_dir, "--archive-dir"), (args.key_file, "--key-file")):
            if not path.is_relative_to(state_dir):
                parser.error(f"{option} 的保存位置必须在工具目录 {state_dir} 内")
    if not (source_inspection or args.read_trace) and (args.proof is not None or trusted_key_specified):
        parser.error("--proof 和 --trusted-key 仅用于 --read-trace、--verify-source 或 --search-source")
    if not source_inspection and args.json:
        parser.error("--json 仅用于 --verify-source 或 --search-source")
    if (args.read_trace and urlsplit(args.input).scheme.lower() in ("http", "https")
            and (args.proof is not None or trusted_key_specified)):
        parser.error("来源凭证核验仅支持本地文件，请先下载待核验图片")
    if args.trace_id is not None:
        try:
            args.trace_id = normalize_trace_id(args.trace_id)
        except ValueError as error:
            parser.error(str(error))
    for valid, message in (
        (math.isfinite(args.opacity) and 0 <= args.opacity <= 1, "--opacity 必须在 0～1 之间"),
        (math.isfinite(args.angle) and -360 <= args.angle <= 360, "--angle 必须在 -360～360 之间"),
        (math.isfinite(args.density) and 0.1 <= args.density <= 10, "--density 必须在 0.1～10 之间"),
        (args.font_size is None or 1 <= args.font_size <= 4096, "--font-size 必须在 1～4096 之间"),
        (args.watermark_width is None or 1 <= args.watermark_width <= 16384, "--watermark-width 必须在 1～16384 之间"),
        (math.isfinite(args.watermark_ratio) and 0 < args.watermark_ratio <= 1,
         "--watermark-ratio 必须是大于 0、不超过 1 的有限数值"),
        (1 <= args.quality <= 100, "--quality 必须在 1～100 之间"),
        (args.text is None or bool(args.text.strip()), "--text 不能为空或全为空白"),
    ):
        if not valid:
            parser.error(message)
    if args.color is not None:
        try:
            args.color = ImageColor.getrgb(args.color)
        except ValueError:
            parser.error("--color 无效，请使用 '#RRGGBB'、'rgb(255,0,0)' 或颜色名称")
        if len(args.color) != 3:
            parser.error("--color 请使用不带透明度的 RGB 颜色；透明度通过 --opacity 设置")
    return args


def make_watermark(args: argparse.Namespace, target_size: tuple[int, int]) -> Image.Image:
    """按最终画面尺寸直接生成水印；视频在进入逐帧循环前生成一次并复用。"""
    scale = target_size[0] / 1080
    if args.watermark_image:
        watermark_width = args.watermark_width if args.watermark_width is not None else max(1, round(target_size[0] * args.watermark_ratio))
        if watermark_width > 16384:
            raise ValueError("按比例计算的图片水印宽度超过 16384 像素，请减小 --watermark-ratio 或指定 --watermark-width")
        with Image.open(Path(args.watermark_image).expanduser()) as source:
            if getattr(source, "n_frames", 1) != 1:
                raise ValueError("图片水印必须是静态、单帧图片")
            mark = ImageOps.exif_transpose(source).convert("RGBA")
        height = max(1, round(mark.height * watermark_width / mark.width))
        if watermark_width * height > Image.MAX_IMAGE_PIXELS:
            raise ValueError("缩放后的水印过大，请减小 --watermark-width")
        mark = mark.resize((watermark_width, height), Image.Resampling.LANCZOS)
        if args.color is not None:
            # 用原图 alpha 做蒙版，不把透明区域染成实色。
            alpha = mark.getchannel("A")
            mark = Image.new("RGBA", mark.size, args.color + (255,))
            mark.putalpha(alpha)
    else:
        font_size = args.font_size if args.font_size is not None else max(1, round(36 * scale))
        if font_size > 4096:
            raise ValueError("按比例计算的字号超过 4096 像素，请通过 --font-size 指定较小字号")
        text_scale = scale if args.font_size is None else 1
        padding = max(1, round(4 * text_scale))
        spacing = max(1, round(4 * text_scale))
        if args.font:
            candidates = [str(Path(args.font).expanduser())]
        else:
            candidates = [
                "/System/Library/Fonts/PingFang.ttc",
                "/System/Library/Fonts/STHeiti Light.ttc",
                "/System/Library/Fonts/STHeiti Medium.ttc",
                "/System/Library/Fonts/Supplemental/Songti.ttc",
                "/Library/Fonts/Arial Unicode.ttf",
            ]
        font = None
        for candidate in candidates:
            try:
                font = ImageFont.truetype(candidate, font_size)
                break
            except OSError:
                continue
        if font is None:
            raise ValueError("无法加载字体，请通过 --font 指定有效的中文 TTF / TTC / OTF 文件")
        stroke_width = max(1, round(font_size / 24)) if args.bold else 0
        color = (args.color or (255, 255, 255)) + (255,)
        probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
        left, top, right, bottom = probe.multiline_textbbox(
            (0, 0), args.text, font=font, spacing=spacing, stroke_width=stroke_width,
        )
        size = (max(1, math.ceil(right - left)) + 2 * padding, max(1, math.ceil(bottom - top)) + 2 * padding)
        if size[0] * size[1] > Image.MAX_IMAGE_PIXELS:
            raise ValueError("文字水印过大，请缩短文本或减小字号")
        mark = Image.new("RGBA", size)
        ImageDraw.Draw(mark).multiline_text(
            (padding - left, padding - top), args.text, font=font,
            fill=color, spacing=spacing, stroke_width=stroke_width, stroke_fill=color,
        )
    if mark.getchannel("A").getbbox() is None:
        raise ValueError("水印没有可见内容，请检查文字或图片的透明通道")
    mark = mark.rotate(args.angle, resample=Image.Resampling.BICUBIC, expand=True)
    # 在缩放、旋转后统一乘透明度，保留图片原有半透明边缘。
    mark.putalpha(mark.getchannel("A").point([round(i * args.opacity) for i in range(256)]))
    return mark


def apply_watermark(image: Image.Image, mark: Image.Image, args: argparse.Namespace) -> Image.Image:
    result = image.convert("RGBA")
    width, height = result.size
    if args.opacity == 0:
        return result
    center_x, center_y = (width - mark.width) // 2, (height - mark.height) // 2
    if args.layout == "center":
        result.alpha_composite(mark, (center_x, center_y))
    else:
        # 从中心向四周平铺，保证小图也会落到水印；缩小间距不会改变水印尺寸。
        automatic_size = args.watermark_width is None if args.watermark_image else args.font_size is None
        scale = width / 1080 if automatic_size else 1
        step_x = mark.width + max(1, round(120 * scale / args.density))
        step_y = mark.height + max(1, round(90 * scale / args.density))
        start_x = center_x - math.ceil((center_x + mark.width) / step_x) * step_x
        start_y = center_y - math.ceil((center_y + mark.height) / step_y) * step_y
        for y in range(start_y, height, step_y):
            for x in range(start_x, width, step_x):
                result.alpha_composite(mark, (x, y))
    return result


def embed_trace(image: Image.Image, trace_id: str) -> Image.Image:
    """在亮度频域重复嵌入 ID；普通字符串原文存储，UUID 保持旧版帧格式。"""
    trace_id = normalize_trace_id(trace_id)
    if image.mode == "RGBA" and image.getchannel("A").getextrema() != (255, 255):
        raise ValueError("隐藏追踪暂不支持透明图片，请先将透明区域合成到不透明背景")
    width, height = image.size
    rows, columns = height // 8, width // 8
    try:
        identifier = uuid.UUID(trace_id)
    except ValueError:
        encoded = trace_id.encode("utf-8")
        frame_bytes = next(size for size in TRACE_STRING_FRAME_BYTES if len(encoded) <= size - 9)
        payload = (TRACE_STRING_MAGIC + bytes([len(encoded)]) + encoded).ljust(frame_bytes - 4, b"\0")
    else:
        payload = TRACE_MAGIC + identifier.bytes
    frame = payload + zlib.crc32(payload).to_bytes(4, "big")
    tile_rows = len(frame) // 2  # 每行 16 bit，即 2 字节；每个 bit 使用一个 8×8 像素块。
    if (rows // tile_rows) * (columns // 16) < 3:
        raise ValueError(f"隐藏追踪容量不足：该 ID 需至少 3 个完整的 128×{tile_rows * 8} 像素帧，建议图片不小于 512×512")
    bits = np.unpackbits(np.frombuffer(frame, dtype=np.uint8))
    rgb = np.array(image.convert("RGB"), dtype=np.float32)
    luminance = rgb[:rows * 8, :columns * 8] @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    blocks = luminance.reshape(rows, 8, columns, 8).transpose(0, 2, 1, 3)
    coefficients = TRACE_DCT @ blocks @ TRACE_DCT.T
    indices = (np.arange(rows)[:, None] % tile_rows) * 16 + np.arange(columns)[None, :] % 16
    want_one = bits[indices].astype(bool)
    a, b = coefficients[:, :, 3, 2].copy(), coefficients[:, :, 2, 3].copy()
    aa, bb = np.abs(a), np.abs(b)
    needs_change = np.where(want_one, aa - bb < 40, bb - aa < 40)
    total = np.maximum(aa + bb, 40)
    new_a = np.where(want_one, (total + 40) / 2, (total - 40) / 2)
    new_b = np.where(want_one, (total - 40) / 2, (total + 40) / 2)
    coefficients[:, :, 3, 2] = np.where(needs_change, new_a * np.where(a < 0, -1, 1), a)
    coefficients[:, :, 2, 3] = np.where(needs_change, new_b * np.where(b < 0, -1, 1), b)
    restored = TRACE_DCT.T @ coefficients @ TRACE_DCT
    difference = (restored - blocks).transpose(0, 2, 1, 3).reshape(rows * 8, columns * 8)
    rgb[:rows * 8, :columns * 8] += difference[:, :, None]
    result = Image.fromarray(np.rint(np.clip(rgb, 0, 255)).astype(np.uint8)).convert("RGBA")
    return result


def read_pixel_trace(image: Image.Image) -> str | None:
    """逐位置有界软投票；帧版本和 CRC 均正确才返回 ID，不能作为防伪认证。"""
    width, height = image.size
    rows, columns = height // 8, width // 8
    if rows < 12 or columns < 16:
        return None
    rgb = np.asarray(image.convert("RGB"), dtype=np.float32)
    luminance = rgb[:rows * 8, :columns * 8] @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    blocks = luminance.reshape(rows, 8, columns, 8).transpose(0, 2, 1, 3)
    coefficients = TRACE_DCT @ blocks @ TRACE_DCT.T
    aa, bb = np.abs(coefficients[:, :, 3, 2]), np.abs(coefficients[:, :, 2, 3])
    score = (aa - bb) / (aa + bb + 1e-6)
    for frame_bytes in TRACE_STRING_FRAME_BYTES:
        tile_rows = frame_bytes // 2
        if rows < tile_rows:
            continue
        votes = np.array([score[y::tile_rows, x::16].sum() for y in range(tile_rows) for x in range(16)])
        frame = np.packbits(votes > 0).tobytes()
        if zlib.crc32(frame[:-4]) != int.from_bytes(frame[-4:], "big"):
            continue
        if frame_bytes == 24 and frame[:4] == TRACE_MAGIC:
            return str(uuid.UUID(bytes=frame[4:20]))
        if frame[:4] != TRACE_STRING_MAGIC:
            continue
        length = frame[4]
        if not 1 <= length <= TRACE_MAX_BYTES or length > frame_bytes - 9:
            continue
        if frame_bytes != next(size for size in TRACE_STRING_FRAME_BYTES if length <= size - 9):
            continue
        if any(frame[5 + length:-4]):
            continue
        try:
            return normalize_trace_id(frame[5:5 + length].decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
    return None


def read_metadata_trace(description: str) -> str | None:
    if isinstance(description, str):
        for line in description.splitlines():
            try:
                if line.startswith(TRACE_METADATA_PREFIX):
                    return str(uuid.UUID(line[len(TRACE_METADATA_PREFIX):]))
                if line.startswith(TRACE_STRING_METADATA_PREFIX):
                    return normalize_trace_id(json.loads(line[len(TRACE_STRING_METADATA_PREFIX):]))
            except ValueError:
                continue
    return None


def commit_output(temporary: Path, destination: Path, overwrite: bool) -> None:
    """同卷原子提交；跨卷只排他创建新输出，始终保护已有文件。"""
    if overwrite:
        try:
            os.replace(temporary, destination)
            return
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            if destination.exists() or destination.is_symlink():
                raise ValueError("跨磁盘时不能直接覆盖已有结果，已保留原文件；请使用新的输出文件名") from error
    else:
        try:
            os.link(temporary, destination)
            return
        except OSError as error:
            if error.errno not in (errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM, errno.ENOSYS):
                raise
    # Encoding and validation stay in the tool directory. An external volume
    # can receive a new final output without creating a staging file beside it.
    with destination.open("xb") as target:
        try:
            with temporary.open("rb") as encoded:
                shutil.copyfileobj(encoded, target)
            target.flush()
            os.fsync(target.fileno())
        except BaseException:
            destination.unlink(missing_ok=True)
            raise


def save_image(image: Image.Image, destination: Path, source: Image.Image, args: argparse.Namespace,
               trace_id: str | None = None, *, source_record: dict | None = None,
               source_name: str | None = None) -> None:
    """先编码、自检，按开关生成签名来源档案后提交输出。"""
    fmt = FORMATS.get(destination.suffix.lower())
    if fmt is None:
        raise ValueError(f"不支持的输出格式：{destination.suffix}；可用 {', '.join(FORMATS)}")
    options = {}
    if fmt in ("JPEG", "WEBP"):
        options["quality"] = args.quality
    if fmt == "JPEG":
        options["subsampling"] = 0
    if fmt in ("JPEG", "BMP"):
        background = Image.new("RGB", image.size, "white")
        background.paste(image, mask=image.getchannel("A"))
        image = background
    if fmt in ("JPEG", "PNG", "WEBP", "TIFF"):
        exif = source.getexif()
        if trace_id is not None:
            description = exif.get(270, "")
            previous = [line for line in description.splitlines()
                        if not line.startswith((TRACE_METADATA_PREFIX, TRACE_STRING_METADATA_PREFIX))] if isinstance(description, str) else []
            # 标准 ImageDescription 标签；保留已有说明，同时替换旧追踪行。
            exif[270] = "\n".join([TRACE_STRING_METADATA_PREFIX + json.dumps(trace_id, ensure_ascii=True)] + previous)
        if exif:
            options["exif"] = exif.tobytes()
        if source.info.get("icc_profile") and source.mode in ("RGB", "RGBA"):
            options["icc_profile"] = source.info["icc_profile"]
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    work = None
    try:
        if not args.work_dir.resolve().is_relative_to(args.state_dir):
            raise ValueError("工具的 work 目录不能指向工具目录以外的位置")
        args.work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        work = tempfile.TemporaryDirectory(dir=args.work_dir, prefix="image-")
        with tempfile.NamedTemporaryFile(dir=work.name, prefix=".watermark-", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            image.save(handle, format=fmt, **options)
        if trace_id is not None:
            with Image.open(temporary) as saved:
                if read_pixel_trace(saved) != trace_id:
                    raise ValueError("保存后隐藏追踪自检失败，未提交输出；请尝试 PNG、提高质量或使用更大图片")
        proof = None
        if args.provenance:
            if source_record is None:
                filename = getattr(source, "filename", None)
                if not filename:
                    raise ValueError("缺少原始文件快照，未生成来源档案或提交输出")
                source_record = provenance.stage_source(Path(filename), args.archive_dir)
            proof = provenance.create_record(
                args.archive_dir, args.key_file, source_record, temporary,
                source_name=source_name or Path(getattr(source, "filename", args.input)).name,
                output_name=destination.name,
                media_kind="image", trace_id=trace_id,
                settings={name: getattr(args, name) for name in PROVENANCE_SETTINGS},
            )
        commit_output(temporary, destination, args.overwrite)
        if proof is not None:
            print(f"[来源档案] {proof['record_path']}")
            print(f"[签名公钥] {proof['public_key_path']}（密钥 ID：{proof['key_id']}）")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        if work is not None:
            work.cleanup()


def read_video_trace(path: Path, expected_id: str | None = None,
                     expected_frames: int | None = None, report: bool = True) -> bool:
    """逐帧读取像素追踪；保存自检同样遍历全部帧，不以少量采样代替。"""
    try:
        import av
    except ImportError as error:
        raise ValueError("缺少视频依赖 PyAV，请运行 bash watermaker.sh 安装视频依赖") from error
    try:
        with av.open(str(path)) as container:
            if len(container.streams.video) != 1:
                raise ValueError("视频追踪检测仅支持单视频轨文件")
            metadata_id = read_metadata_trace(container.metadata.get("comment", ""))
            if expected_id is not None and metadata_id is not None and metadata_id != expected_id:
                raise ValueError("视频元数据追踪 ID 与预期 ID 冲突")
            total = found = 0
            identifiers = set()
            # 无暗水印的保存自检仅验证视频能完整解码和帧数，不做无意义的像素探测。
            check_pixels = report or expected_id is not None or expected_frames is None
            for frame in container.decode(video=0):
                total += 1
                if frame.is_corrupt:
                    raise ValueError(f"视频第 {total} 帧损坏，不能完成逐帧验证")
                if check_pixels:
                    identifier = read_pixel_trace(frame.to_image())
                    if identifier is not None:
                        found += 1
                        identifiers.add(identifier)
                    if expected_id is not None and identifier != expected_id:
                        raise ValueError(f"视频保存后第 {total} 帧隐藏追踪自检失败，未提交输出")
                if report and total % 300 == 0:
                    print(f"[视频检测进度] 已检查 {total} 帧", flush=True)
            if total == 0:
                raise ValueError("视频中没有可解码的画面帧")
            if expected_frames is not None and total != expected_frames:
                raise ValueError(f"视频保存后帧数自检失败：预期 {expected_frames}，实际 {total}，未提交输出")
            if report:
                labels = ", ".join(sorted(str(value) for value in identifiers)) or "未发现"
                print(f"[检测] {path}")
                print(f"[元数据追踪] {metadata_id if metadata_id is not None else '未发现'}")
                print(f"[像素追踪] {labels}")
                print(f"[像素追踪帧] {found}/{total}")
            if metadata_id is not None and any(value != metadata_id for value in identifiers):
                raise ValueError("视频元数据与像素追踪 ID 冲突，标记可能被修改")
            if not check_pixels:
                return True
            return found == total and len(identifiers) == 1
    except av.error.FFmpegError as error:
        raise ValueError(f"视频读取或解码失败：{error}") from error


def save_video(input_path: Path, destination: Path, args: argparse.Namespace,
               trace_id: str | None = None, *, source_record: dict | None = None) -> None:
    """逐帧复用现有水印流程，音轨转 AAC，完整验证临时 MP4 后再提交。"""
    from fractions import Fraction

    try:
        import av
    except ImportError as error:
        raise ValueError("缺少视频依赖 PyAV，请运行 bash watermaker.sh 安装视频依赖") from error
    if destination.suffix.lower() != ".mp4":
        raise ValueError("视频输出请使用 .mp4 扩展名（H.264 视频 / AAC 音频）")
    temporary = None
    work = None
    try:
        if args.provenance and source_record is None:
            source_record = provenance.stage_source(input_path, args.archive_dir)
        processing_path = Path(source_record["path"]) if args.provenance else input_path
        # 先读取首帧的显示方向；所有输出轨道必须在首个 mux 之前配置完成。
        with av.open(str(processing_path)) as probe:
            if len(probe.streams.video) != 1:
                raise ValueError("仅支持单视频轨文件，不会静默丢弃其他视频轨")
            first = next(probe.decode(video=0), None)
            if first is None:
                raise ValueError("输入视频中没有可解码的画面帧")
            rotation = first.rotation % 360
            if rotation % 90:
                raise ValueError("暂不支持非 90° 倍数的视频显示旋转，请先将方向烘焙为像素")
            matrix = first.side_data.get("DISPLAYMATRIX")
            if matrix is not None:
                values = np.frombuffer(matrix, dtype=np.int32)
                if (len(values) != 9 or int(values[0]) * int(values[4]) - int(values[1]) * int(values[3]) <= 0
                        or int(values[2]) != 0 or int(values[5]) != 0):
                    raise ValueError("暂不支持镜像或投影显示矩阵，请先将其烘焙为像素")
            if (max(component.bits for component in first.format.components) > 8
                    or first.color_trc in (16, 18)):
                raise ValueError("视频水印暂支持 8 位 SDR，请先将 HDR / 高位深视频正确转换为 SDR")
            coded_size = (first.width, first.height)
            output_size = coded_size[::-1] if rotation in (90, 270) else coded_size
            if output_size[0] % 2 or output_size[1] % 2:
                raise ValueError("H.264 yuv420p 输出需要偶数宽高，请先调整视频尺寸")

        mark = make_watermark(args, output_size) if args.text is not None or args.watermark_image else None
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not args.work_dir.resolve().is_relative_to(args.state_dir):
            raise ValueError("工具的 work 目录不能指向工具目录以外的位置")
        args.work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        work = tempfile.TemporaryDirectory(dir=args.work_dir, prefix="video-")
        with tempfile.NamedTemporaryFile(dir=work.name, prefix=".watermark-", suffix=".mp4", delete=False) as handle:
            temporary = Path(handle.name)
        frame_count = 0
        with av.open(str(processing_path)) as incoming, av.open(
                str(temporary), "w", format="mp4", options={"movflags": "+faststart"}) as outgoing:
            video_in = incoming.streams.video[0]
            if not video_in.time_base:
                raise ValueError("视频缺少有效时间基，不能保持原始帧时间")
            video_out = outgoing.add_stream("libx264", rate=video_in.average_rate or 25,
                                            options={"crf": "18", "preset": "medium"})
            video_out.width, video_out.height = output_size
            video_out.pix_fmt = "yuv420p"
            video_out.codec_context.time_base = video_in.time_base
            video_out.time_base = video_in.time_base
            ratio = video_in.sample_aspect_ratio
            ratio = Fraction(ratio.numerator, ratio.denominator) if ratio else Fraction(1, 1)
            if rotation in (90, 270):
                ratio = 1 / ratio
            video_out.codec_context.sample_aspect_ratio = ratio
            outgoing.metadata.update(incoming.metadata)
            if trace_id is not None:
                comment = outgoing.metadata.get("comment", "")
                previous = [line for line in comment.splitlines()
                            if not line.startswith((TRACE_METADATA_PREFIX, TRACE_STRING_METADATA_PREFIX))]
                outgoing.metadata["comment"] = "\n".join([TRACE_STRING_METADATA_PREFIX + json.dumps(trace_id, ensure_ascii=True)] + previous)
            audio = {}
            supported_rates = av.codec.Codec("aac", "w").audio_rates
            for stream in incoming.streams.audio:
                rate, layout = stream.codec_context.sample_rate, stream.codec_context.layout
                if not rate or (supported_rates and rate not in supported_rates):
                    raise ValueError(f"音轨 {stream.index} 的采样率 {rate} 不受 AAC 支持，请先转换为 44100 或 48000 Hz")
                layout_name = layout.name
                if layout.channels and all(channel.name == "NONE" for channel in layout.channels):
                    # PCM 等容器可能只记声道数；单/双声道有标准布局，多声道不能猜测。
                    layout_name = {1: "mono", 2: "stereo"}.get(len(layout.channels))
                if not layout.channels or not layout_name or "unknown" in layout_name.lower():
                    raise ValueError(f"音轨 {stream.index} 缺少可识别的声道布局，不能安全保留声道")
                audio_out = outgoing.add_stream("aac", rate=rate)
                audio_out.layout = layout_name
                audio_out.bit_rate = 192000
                audio_out.metadata.update(stream.metadata)
                resampler = av.AudioResampler(format="fltp", layout=layout_name, rate=rate)
                audio[stream.index] = (audio_out, resampler)
            last_time = None
            for packet in incoming.demux(video_in, *incoming.streams.audio):
                # DTS=None 的末尾空包也要 decode，以释放解码器中延迟的尾帧。
                for frame in packet.decode():
                    if packet.stream.type == "video":
                        frame_count += 1
                        if frame.is_corrupt:
                            raise ValueError(f"输入视频第 {frame_count} 帧损坏")
                        if (frame.width, frame.height) != coded_size:
                            raise ValueError("暂不支持播放中改变帧尺寸的视频")
                        if frame.pts is None or not frame.time_base:
                            raise ValueError(f"视频第 {frame_count} 帧缺少时间戳，不能保持原始播放时间")
                        current_time = frame.pts * frame.time_base
                        if last_time is not None and current_time <= last_time:
                            raise ValueError("视频帧时间戳不是严格递增，不能保持原始播放时间")
                        last_time = current_time
                        frame_matrix = frame.side_data.get("DISPLAYMATRIX")
                        if frame_matrix is not None:
                            values = np.frombuffer(frame_matrix, dtype=np.int32)
                            if (len(values) != 9 or int(values[0]) * int(values[4]) - int(values[1]) * int(values[3]) <= 0
                                    or int(values[2]) != 0 or int(values[5]) != 0
                                    or frame.rotation % 360 != rotation):
                                raise ValueError("暂不支持镜像、投影或播放中改变方向的视频")
                        image = frame.to_image()
                        if rotation:
                            image = image.rotate(rotation, expand=True)
                        if mark is not None:
                            image = apply_watermark(image, mark, args)
                        if trace_id is not None:
                            image = embed_trace(image, trace_id)
                        encoded_frame = av.VideoFrame.from_image(image.convert("RGB"))
                        encoded_frame.pts = frame.pts
                        encoded_frame.time_base = frame.time_base
                        encoded_frame.duration = frame.duration
                        for encoded_packet in video_out.encode(encoded_frame):
                            outgoing.mux(encoded_packet)
                        if frame_count % 100 == 0:
                            print(f"[视频处理进度] 已处理 {frame_count} 帧：{input_path.name}", flush=True)
                    else:
                        audio_out, resampler = audio[packet.stream.index]
                        for converted in resampler.resample(frame):
                            for encoded_packet in audio_out.encode(converted):
                                outgoing.mux(encoded_packet)
            for encoded_packet in video_out.encode(None):
                outgoing.mux(encoded_packet)
            for audio_out, resampler in audio.values():
                for converted in resampler.resample(None):
                    if converted is not None:
                        for encoded_packet in audio_out.encode(converted):
                            outgoing.mux(encoded_packet)
                for encoded_packet in audio_out.encode(None):
                    outgoing.mux(encoded_packet)
        print(f"[视频自检] 正在逐帧检查 {frame_count} 帧：{input_path.name}", flush=True)
        read_video_trace(temporary, expected_id=trace_id, expected_frames=frame_count, report=False)
        proof = None
        if args.provenance:
            proof = provenance.create_record(
                args.archive_dir, args.key_file, source_record, temporary,
                source_name=input_path.name, output_name=destination.name,
                media_kind="video", trace_id=trace_id,
                settings={name: getattr(args, name) for name in PROVENANCE_SETTINGS},
            )
        commit_output(temporary, destination, args.overwrite)
        if proof is not None:
            print(f"[来源档案] {proof['record_path']}")
            print(f"[签名公钥] {proof['public_key_path']}（密钥 ID：{proof['key_id']}）")
    except av.error.FFmpegError as error:
        raise ValueError(f"视频解码、编码或音轨转换失败：{error}") from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        if work is not None:
            work.cleanup()


def inspect_sources(args: argparse.Namespace, input_path: Path) -> int | None:
    """共用来源验证/检索；追踪读取中无来源匹配时安静返回 None。"""
    if (args.read_trace and args.proof is None
            and not any((args.archive_dir / "records").glob("*.json"))):
        return None
    if input_path.is_dir():
        files = sorted(
            path for path in (input_path.rglob("*") if args.recursive else input_path.iterdir())
            if path.is_file() and path.suffix.lower() in (FORMATS.keys() | VIDEO_SUFFIXES)
            and not path.resolve().is_relative_to(args.state_dir)
            and not path.resolve().is_relative_to(args.archive_dir)
            and path.resolve() not in (args.key_file, args.trusted_key)
        )
    elif input_path.is_file():
        files = [input_path]
    else:
        raise ValueError("来源验证输入必须是普通文件或目录")
    if not files:
        raise ValueError("目录中没有可验证的图片或视频")
    results = []
    messages = {
        "exact": "文件摘要及受信公钥签名校验通过；不等于作者身份或原创认证",
        "candidate": "找到内容相似候选；未通过精确文件来源验证",
        "not_found": "未找到可核验的来源记录；不能据此判断是否为你的作品",
        "invalid": "来源凭证、签名或归档内容校验失败",
        "untrusted": "签名公钥未受信任，未通过来源验证",
    }
    for path in files:
        try:
            result = provenance.verify_source(
                path, args.archive_dir, trusted_key=args.trusted_key,
                proof_path=args.proof, search_only=args.search_source,
            )
        except (OSError, ValueError) as error:
            result = {"status": "invalid", "matches": [], "warnings": [str(error)]}
        if (args.read_trace and not result.get("matches")
                and (args.proof is None or result["status"] == "not_found")):
            continue
        result["query"] = str(path)
        results.append(result)
        if not args.json:
            print(f"[来源检测] {path}")
            print(f"[结果] {messages.get(result['status'], result['status'])}")
            for match in result.get("matches", []):
                print(f"[记录] {match.get('record_id', '?')}；匹配：{match.get('match_type', '?')}；密钥：{match.get('key_id', '?')}")
                print(f"[来源文件] {match.get('source_name', '?')}；输出文件：{match.get('output_name', '?')}")
                if match.get("trace_id") is not None:
                    print(f"[档案追踪 ID] {match['trace_id']}（签名档案中的记录，不代表当前像素仍有标记）")
                print(f"[签名/信任] {match.get('signature_valid', False)} / {match.get('trusted_signer', False)}")
                archived = match.get("archive_integrity")
                print(f"[归档完整性] {'原始与输出副本均已校验' if archived == 'verified' else '未提供完整归档副本，仅核验所给文件与签名凭证'}")
                print(f"[记录时间] {match.get('created_at', '?')}（本地系统时间，非可信时间戳）")
                if "exact" not in match.get("match_type", "") and match.get("score") is not None:
                    print(f"[相似分数] {match['score']}（检索分数，不是原创概率）")
            for warning in result.get("warnings", []):
                print(f"[说明] {warning}")
    if not results:
        return None
    statuses = {result["status"] for result in results}
    exit_code = 1 if statuses - {"exact", "candidate"} else (3 if "candidate" in statuses else 0)
    if args.json:
        print(json.dumps(results[0] if not input_path.is_dir() else {"results": results}, ensure_ascii=False, indent=2))
    return exit_code


def main() -> int:
    args = parse_args()
    try:
        is_url = urlsplit(args.input).scheme.lower() in ("http", "https")
        if is_url and Path(urlsplit(args.input).path).suffix.lower() in VIDEO_SUFFIXES:
            raise ValueError("视频暂只支持本地文件或目录，请先下载视频，再传入本地路径")
        input_path = None if is_url else Path(args.input).expanduser().resolve()
        if input_path is not None and not input_path.exists():
            raise ValueError(f"输入路径不存在：{input_path}")
        is_directory = input_path is not None and input_path.is_dir()
        if args.recursive and not is_directory:
            raise ValueError("--recursive 仅用于目录输入")
        if args.verify_source or args.search_source:
            if is_url:
                raise ValueError("来源验证仅支持本地文件或目录，请先下载待核验文件")
            return inspect_sources(args, input_path)
        public_key_path = args.key_file.with_name(args.key_file.stem + ".pub.pem")
        key_inodes = {(key.stat().st_dev, key.stat().st_ino)
                      for key in (args.key_file, public_key_path) if key.is_file()}
        if (args.provenance and not args.read_trace and input_path is not None
                and (input_path.is_relative_to(args.archive_dir) or input_path in (args.key_file, public_key_path))):
            raise ValueError("不能将来源档案内部文件或签名密钥作为媒体处理输入")
        if (not args.read_trace and input_path is not None and input_path.is_file()
                and (input_path.stat().st_dev, input_path.stat().st_ino) in key_inodes):
            raise ValueError("不能将签名密钥或其文件链接作为媒体处理输入")
        watermark_path = Path(args.watermark_image).expanduser().resolve() if args.watermark_image else None
        remote_data = None
        if is_url:
            request = Request(args.input, headers={"User-Agent": "Watermark/1.0"})
            with urlopen(request, timeout=30) as response:
                if urlsplit(response.url).scheme.lower() not in ("http", "https"):
                    raise ValueError("图片 URL 必须使用 HTTP(S)")
                remote_data = response.read(DOWNLOAD_LIMIT + 1)
            if len(remote_data) > DOWNLOAD_LIMIT:
                raise ValueError("远程图片超过 64 MiB 下载上限")
            remote_data = io.BytesIO(remote_data)
            with Image.open(remote_data) as probe:
                suffix = next((ext for ext, fmt in FORMATS.items() if fmt == probe.format), None)
            if suffix is None:
                raise ValueError("远程图片格式不受支持")
            stem = Path(unquote(urlsplit(args.input).path)).stem or "download"
            # URL 的文件名只作为本地名称使用，不接收路径分隔符。
            input_name = Path(stem).name + suffix
            sources = [None]
        elif is_directory:
            sources = []  # 先确定输出路径，再枚举，排除输出子树。
        else:
            if not input_path.is_file():
                raise ValueError("输入必须是普通图片 / 视频文件或目录")
            input_name = input_path.name
            sources = [input_path]

        if is_directory:
            output = None if args.read_trace else (Path(args.output).expanduser().resolve()
                                                   if args.output else input_path / "watermarked")
            if output is not None:
                if output == input_path or input_path.is_relative_to(output):
                    raise ValueError("批处理输出目录不能与输入相同，也不能是输入的父目录")
                if output.exists() and not output.is_dir():
                    raise ValueError(f"输出路径不是目录：{output}")
            for candidate in (input_path.rglob("*") if args.recursive else input_path.iterdir()):
                resolved = candidate.resolve()
                if (candidate.is_file() and candidate.suffix.lower() in (FORMATS.keys() | VIDEO_SUFFIXES)
                        and (output is None or not resolved.is_relative_to(output)) and resolved != watermark_path
                        and not resolved.is_relative_to(args.state_dir)
                        and not resolved.is_relative_to(args.archive_dir)
                        and resolved not in (args.key_file, public_key_path)
                        and (candidate.stat().st_dev, candidate.stat().st_ino) not in key_inodes):
                    sources.append(candidate)
            sources.sort()
            if not sources:
                raise ValueError("目录中没有可处理的图片或视频")
        elif not args.read_trace:
            name = Path(input_name)
            video_input = input_path is not None and input_path.suffix.lower() in VIDEO_SUFFIXES
            default_name = name.stem + "_watermarked" + (".mp4" if video_input else name.suffix)
            if args.output:
                output = Path(args.output).expanduser().resolve()
                if output.is_dir() or args.output.endswith(os.sep) or not output.suffix:
                    output = output / default_name
            else:
                output = (input_path.parent if input_path else Path.cwd()) / default_name
            if video_input and output.suffix.lower() != ".mp4":
                raise ValueError("视频输出路径必须使用 .mp4 扩展名")
            if not video_input and output.suffix.lower() not in FORMATS:
                raise ValueError("不支持的输出扩展名，请使用 JPG / PNG / WebP / BMP / TIFF")
        else:
            output = None

        destinations = {}
        if is_directory and output is not None:
            for path in sources:
                relative = path.relative_to(input_path)
                destinations[path] = output / (relative.with_suffix(".mp4")
                                               if path.suffix.lower() in VIDEO_SUFFIXES else relative)
            if len({str(target).casefold() for target in destinations.values()}) != len(destinations):
                raise ValueError("多个同名视频转换后会生成相同的 MP4 路径，请分别处理或先调整输入文件名")
        protected = {path.resolve() for path in sources if path is not None}
        if watermark_path is not None:
            protected.add(watermark_path)
        protected.update((args.key_file, public_key_path))
        protected_inodes = {(p.stat().st_dev, p.stat().st_ino) for p in protected if p.exists()}
        succeeded = skipped = failed = candidates = 0
        for path in sources:
            destination = destinations[path] if is_directory and output is not None else output
            label = str(path) if path else args.input
            try:
                if destination is not None and destination.resolve() in protected:
                    raise ValueError("输出指向输入原文件或水印文件，请指定其他输出路径")
                if destination is not None and destination.resolve().is_relative_to(args.archive_dir):
                    raise ValueError("媒体输出不能写入来源档案内部，请使用独立输出路径")
                if destination is not None and any(
                        destination.resolve().is_relative_to(args.state_dir / directory)
                        for directory in ("runtime", "downloads", "work", "identity")):
                    raise ValueError("输出不能写入工具的内部目录，请使用独立输出路径")
                if destination is not None and destination.exists():
                    stat = destination.stat()
                    if (stat.st_dev, stat.st_ino) in protected_inodes:
                        raise ValueError("输出与输入原文件或水印文件是同一文件，请更换路径")
                    if not args.overwrite:
                        print(f"[跳过] 已存在：{destination}")
                        skipped += 1
                        continue
                if args.read_trace:
                    if path is not None and path.suffix.lower() in VIDEO_SUFFIXES:
                        trace_found = read_video_trace(path)
                    else:
                        if path is None:
                            remote_data.seek(0)
                        with Image.open(path if path is not None else remote_data) as raw:
                            if raw.format not in set(FORMATS.values()):
                                raise ValueError(f"不支持的输入格式：{raw.format}")
                            if getattr(raw, "n_frames", 1) != 1:
                                raise ValueError("仅支持静态单帧图片，动画或多页图片不会被截成首帧")
                            original = ImageOps.exif_transpose(raw)
                            metadata_id = read_metadata_trace(original.getexif().get(270, ""))
                            pixel_id = read_pixel_trace(original)
                            print(f"[检测] {label}")
                            print(f"[元数据追踪] {metadata_id if metadata_id is not None else '未发现'}")
                            print(f"[像素追踪] {pixel_id if pixel_id is not None else '未发现'}")
                            if metadata_id is not None and pixel_id is not None and metadata_id != pixel_id:
                                raise ValueError("元数据与像素追踪 ID 冲突，标记可能被修改")
                            trace_found = metadata_id is not None or pixel_id is not None
                    source_status = inspect_sources(args, path) if path is not None else None
                    if source_status == 1:
                        failed += 1
                    elif source_status == 3:
                        candidates += 1
                    elif trace_found or source_status == 0:
                        succeeded += 1
                    else:
                        failed += 1
                    continue
                trace_id = (args.trace_id or str(uuid.uuid4())) if args.trace or args.trace_id is not None else None
                if path is not None and path.suffix.lower() in VIDEO_SUFFIXES:
                    save_video(path, destination, args, trace_id)
                    succeeded += 1
                    print(f"[完成] {destination}")
                    if trace_id is not None:
                        print(f"[追踪 ID] {trace_id}（保存后已逐帧自检）")
                    continue
                if path is None:
                    remote_data.seek(0)
                source_record = None
                image_input = path if path else remote_data
                if args.provenance and not args.read_trace:
                    source_record = provenance.stage_source(path if path else remote_data.getvalue(), args.archive_dir)
                    image_input = source_record["path"]
                with Image.open(image_input) as raw:
                    if raw.format not in set(FORMATS.values()):
                        raise ValueError(f"不支持的输入格式：{raw.format}")
                    if getattr(raw, "n_frames", 1) != 1:
                        raise ValueError("仅支持静态单帧图片，动画或多页图片不会被截成首帧")
                    original = ImageOps.exif_transpose(raw)
                    mark = make_watermark(args, original.size) if args.text is not None or args.watermark_image else None
                    result = apply_watermark(original, mark, args) if mark is not None else original.convert("RGBA")
                    if trace_id is not None:
                        result = embed_trace(result, trace_id)
                    save_image(result, destination, original, args, trace_id, source_record=source_record,
                               source_name=path.name if path is not None else input_name)
                succeeded += 1
                print(f"[完成] {destination}")
                if trace_id is not None:
                    print(f"[追踪 ID] {trace_id}（保存后的像素标记已自检）")
            except FileExistsError:
                skipped += 1
                print(f"[跳过] 已存在：{destination}")
            except (OSError, ValueError, Image.DecompressionBombError) as error:
                failed += 1
                print(f"[失败] {label}：{error}", file=sys.stderr)
        print(f"处理结束：成功 {succeeded}，跳过 {skipped}，失败 {failed}")
        if candidates:
            print(f"[来源候选] {candidates} 个文件仅匹配到内容相似候选，未通过精确来源验证")
        return 1 if failed else (3 if candidates else 0)
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        if args.json:
            print(json.dumps({"status": "invalid", "matches": [], "warnings": [str(error)]}, ensure_ascii=False))
        else:
            print(f"错误：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        sys.exit("\n已取消。")

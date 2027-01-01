"""Rasterize Gallery strokes and protect the unselected pixels of a frozen result."""
from io import BytesIO

from PIL import Image, ImageChops, ImageDraw, ImageOps

from .generation_result_recovery import MAX_RESULT_BYTES
from .image_store import MAX_IMAGE_PIXELS

_MASK_LIMIT = 4 * 1024 * 1024
_WIRE_LIMIT = 50_000_000


def _frame(data: bytes, *, mask=False) -> Image.Image:
    if not isinstance(data, bytes) or not data or len(data) > MAX_RESULT_BYTES or (mask and len(data) >= _MASK_LIMIT):
        raise ValueError("局部编辑图片为空或文件过大。")
    formats = ("PNG",) if mask else ("PNG", "JPEG", "WEBP")
    try:
        with Image.open(BytesIO(data), formats=formats) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS or max(image.size) > 16384:
                raise ValueError
            # Pillow decodes 16-bit RGB PNG as 8-bit, changing protected pixels.
            if image.format == "PNG" and data[24:25] == b"\x10":
                raise ValueError
            image.verify()
        with Image.open(BytesIO(data), formats=formats) as image:
            image.load()
            if getattr(image, "is_animated", False) or image.getexif().get(274, 1) != 1:
                raise ValueError
            if mask and image.mode != "RGBA":
                raise ValueError
            frame = image.convert("RGBA")
            frame.info = {k: v for k, v in image.info.items() if k == "icc_profile"}
            return frame
    except (OSError, ValueError, SyntaxError, TypeError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValueError("请使用方向正常、每通道最多 8 位的静态 PNG、JPEG 或 WebP，单边不超过 16384 像素。") from None


def _png(frame: Image.Image) -> bytes:
    output = BytesIO()
    frame.save(output, "PNG")
    return output.getvalue()


def edit_input_png(source: bytes) -> bytes:
    """Match the PNG mask on the wire only. The version and frozen source stay byte-exact."""
    png = source if source.startswith(b"\x89PNG\r\n\x1a\n") else _png(_frame(source))
    if len(png) >= _WIRE_LIMIT:
        raise ValueError("编辑原图转换为 PNG 后达到接口大小上限，未发送请求。")
    return png


def _number(value, low=0, high=1):
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError("笔刷大小或位置超出范围。")
    return value


def _check_region(alpha: Image.Image) -> None:
    counts = alpha.histogram()
    if not counts[0] or not counts[255] or any(counts[1:255]):
        raise ValueError("请涂抹要修改的区域，并保留部分原图。")


def _check_ratio(width, height, proposed_width, proposed_height):
    if abs(proposed_width * height - proposed_height * width) * 50 > proposed_height * width:
        raise ValueError("图片比例与原图不一致，无法安全合成。")


def prepare_mask(source: bytes, spec: dict, size="auto") -> bytes:
    """Encode a binary RGBA PNG with transparency only where the user painted."""
    if (not isinstance(spec, dict) or spec.keys() != {"version", "width", "height", "strokes"}
            or type(spec["version"]) is not int or spec["version"] != 1
            or type(spec["width"]) is not int or type(spec["height"]) is not int):
        raise ValueError("局部编辑参数不完整或版本不支持。")
    strokes = spec["strokes"]
    if not isinstance(strokes, list) or not 1 <= len(strokes) <= 128:
        raise ValueError("请使用 1 至 128 笔标记选区。")
    coverage = _frame(source).getchannel("A")
    width, height = coverage.size
    if (width, height) != (spec["width"], spec["height"]):
        raise ValueError("选区与原图尺寸不一致，请重新选择。")
    if size != "auto":
        # The provider's normalizer has already validated WxH.
        _check_ratio(width, height, *map(int, size.split("x")))
    alpha = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(alpha)
    total = work = 0
    for stroke in strokes:
        if (not isinstance(stroke, dict) or stroke.keys() != {"action", "radius", "points"}
                or stroke["action"] not in ("paint", "erase")):
            raise ValueError("局部编辑笔画无效。")
        points = stroke["points"]
        if not isinstance(points, list) or not 1 <= len(points) <= 2048 or total + len(points) > 8192:
            raise ValueError("选区笔画过长，请简化后重试。")
        total += len(points)
        radius = max(1, int(_number(stroke["radius"], .001, .2) * min(width, height) + .5))
        diameter = 2 * radius + 1
        color = 0 if stroke["action"] == "paint" else 255
        previous = None
        for point in points:
            if not isinstance(point, list) or len(point) != 2:
                raise ValueError("局部编辑坐标无效。")
            x = int(_number(point[0]) * (width - 1) + .5)
            y = int(_number(point[1]) * (height - 1) + .5)
            if previous == (x, y):
                continue
            # Bound total brush coverage, including repeated long diagonals.
            distance = abs(x - previous[0]) + abs(y - previous[1]) if previous else 0
            work += diameter * (diameter + distance)
            if work > 512_000_000:
                raise ValueError("选区笔画过于复杂，请简化后重试。")
            if previous:
                draw.line([previous, (x, y)], fill=color, width=diameter)
            draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=color)
            previous = (x, y)
    _check_region(alpha)
    if not ImageChops.subtract(coverage, alpha).getbbox():
        raise ValueError("请在原图可见内容上标记选区。")
    mask = Image.new("RGBA", alpha.size)
    mask.putalpha(alpha)
    encoded = _png(mask)
    if len(encoded) >= _MASK_LIMIT:
        raise ValueError("选区文件过大，请简化笔画。")
    return encoded


def composite_edit(source: bytes, mask: bytes, proposal: bytes) -> bytes:
    """Keep the original frame and alpha even when a provider redraws the whole image."""
    base = _frame(source)
    alpha = _frame(mask, mask=True).getchannel("A")
    if base.size != alpha.size:
        raise ValueError("选区与原图尺寸不一致。")
    _check_region(alpha)
    patch = _frame(proposal)
    _check_ratio(*base.size, *patch.size)
    if patch.size != base.size:
        patch = patch.resize(base.size, Image.Resampling.LANCZOS)
    coverage = base.getchannel("A")
    editable = ImageChops.multiply(ImageOps.invert(alpha), patch.getchannel("A"))
    editable = ImageChops.multiply(editable, coverage.point([0] + [255] * 255))
    if not editable.getbbox():
        raise ValueError("选区内没有可合成的图像内容。")
    patch.putalpha(coverage)
    base.paste(patch, mask=editable)
    result = _png(base)
    if len(result) > MAX_RESULT_BYTES:
        raise ValueError("局部编辑合成文件过大。")
    return result

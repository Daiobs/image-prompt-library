"""Offline Gallery brush geometry, wire alpha and final pixel protection."""
from io import BytesIO

import pytest
from PIL import Image

from backend.services.gallery_mask import composite_edit, prepare_mask


def raster(size=(101, 61), color=(16, 45, 20, 255), **kwargs):
    stream = BytesIO()
    Image.new("RGBA", size, color).save(stream, "PNG", **kwargs)
    return stream.getvalue()


def stroke(points, action="paint", radius=.1):
    return {"action": action, "radius": radius, "points": points}


def spec(*strokes):
    return {"width": 101, "height": 61, "version": 1, "strokes": list(strokes)}


def test_round_strokes_follow_short_edge_and_subtraction_order():
    strokes = spec(stroke([[0, .5], [1, .5]]), stroke([[.5, .5]], "erase", .05),
                   stroke([[.5, .5]], radius=.001))
    mask = prepare_mask(raster(), strokes)
    assert mask == prepare_mask(raster(), strokes)
    with Image.open(BytesIO(mask)) as wire:
        assert (wire.format, wire.mode, wire.size) == ("PNG", "RGBA", (101, 61))
        alpha = wire.getchannel("A")
        assert set(alpha.tobytes()) == {0, 255}
        assert [alpha.getpixel((x, 30)) for x in (0, 47, 49, 50, 53, 100)] == [0, 255, 0, 0, 255, 0]
        assert [alpha.getpixel((10, y)) for y in (23, 24, 30, 36, 37)] == [255, 0, 0, 0, 255]


def test_opaque_and_transparent_protection_survives_resized_provider_response():
    source = Image.new("RGBA", (101, 61), (19, 39, 25, 128))
    source.putpixel((51, 30), (93, 77, 10, 0))
    stream = BytesIO()
    source.save(stream, "PNG")
    original = stream.getvalue()
    mask = prepare_mask(original, spec(stroke([[.5, .5]])))
    proposal = raster((202, 122), (255, 32, 128, 255))
    with Image.open(BytesIO(composite_edit(original, mask, proposal))) as result:
        assert result.format == "PNG" and result.size == source.size
        assert result.getpixel((50, 30)) == (255, 32, 128, 128)
        assert result.getpixel((51, 30)) == (93, 77, 10, 0)
        with Image.open(BytesIO(mask)) as wire:
            protected = wire.getchannel("A")
        assert all(result.getpixel((x, y)) == source.getpixel((x, y))
                   for x in range(101) for y in range(61) if protected.getpixel((x, y)))


@pytest.mark.parametrize("invalid", [
    spec(), spec(stroke([[0, 0]], "erase")), spec(stroke([[.5, .5]]), stroke([[.5, .5]], "erase")),
    spec(stroke([[.5, .5]], "unknown")), spec(stroke([[.5, .5]], radius=.21)),
    spec(stroke([[0, 0]], radius=float("nan"))), spec(stroke([[0, float("inf")]])),
    spec(stroke([[True, .5]])), spec(stroke([[1.1, .5]])), spec(stroke([[.5]])),
    spec(stroke([[0, 0]] * 2049)), spec(*([stroke([[0, 0]])] * 129)),
    spec(*([stroke([[0, 0]] * 2048)] * 5)), spec(stroke([[0, 0]])) | {"version": True},
    spec(stroke([[0, 0]])) | {"width": 100}, spec(stroke([[0, 0]])) | {"unexpected": 0},
])
def test_invalid_selections_fail_before_generation(invalid):
    with pytest.raises(ValueError):
        prepare_mask(raster(), invalid)


def test_entire_image_selected_is_not_a_local_edit():
    with pytest.raises(ValueError, match="保留部分原图"):
        prepare_mask(raster((1, 1)), spec(stroke([[0, 0]])) | {"width": 1, "height": 1})


def test_rotated_animated_or_high_bit_depth_inputs_are_not_silently_flattened():
    exif = Image.Exif()
    exif[274] = 6
    animation = raster(save_all=True, append_images=[Image.new("RGBA", (101, 61), "navy")])
    gray = BytesIO()
    Image.new("I;16", (101, 61), 1000).save(gray, "PNG")
    for data in (animation, raster(exif=exif), gray.getvalue()):
        with pytest.raises(ValueError, match="静态"):
            prepare_mask(data, spec(stroke([[0, 0]])))


def test_selected_pixels_must_be_visible_before_dispatch():
    with pytest.raises(ValueError, match="可见"):
        prepare_mask(raster(color=(0, 0, 0, 0)), spec(stroke([[.5, .5]])))


def test_path_cost_and_mask_size_limits(monkeypatch):
    spec_large = spec(stroke([[0, 0], [1, 1]] * 400, radius=.2)) | {"width": 1024, "height": 1024}
    with pytest.raises(ValueError, match="复杂"):
        prepare_mask(raster((1024, 1024)), spec_large)
    monkeypatch.setattr("backend.services.gallery_mask._MASK_LIMIT", 10)
    with pytest.raises(ValueError, match="选区文件过大"):
        prepare_mask(raster(), spec(stroke([[.5, .5]])))


def test_invalid_proposals_and_masks_never_fall_back_to_full_frame():
    original = raster()
    mask = prepare_mask(original, spec(stroke([[.5, .5]])))
    for bad in (b"broken", raster((61, 101)), raster(color=(255, 0, 0, 0))):
        with pytest.raises(ValueError):
            composite_edit(original, mask, bad)
    for bad in (b"broken", raster((100, 61)), raster(), raster(color=(1, 2, 3, 0)),
                raster(color=(1, 2, 3, 127))):
        with pytest.raises(ValueError):
            composite_edit(original, bad, original)

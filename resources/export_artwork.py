#!/usr/bin/env python3
"""Export matplotlib make_figure() artwork and preflight the actual output file.

Exact runtime interface:
    python export_artwork.py <requirements.json> <plot_script.py> <output_dir>

The supplied script is imported once and only make_figure() is called. Scientific
arrays/values are never edited. Size, font, line style, and export color handling
are recorded as presentation operations. All compliance conclusions are derived
from reopening the written TIFF/PDF/EPS, not from in-memory claims alone.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import platform
import re
import sys
import tempfile
import traceback
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import matplotlib
matplotlib.use("Agg", force=True)
import matplotlib.pyplot as plt
from matplotlib import font_manager
from matplotlib.backend_bases import FigureCanvasBase
from matplotlib.colors import to_rgba, to_rgba_array
from matplotlib.figure import Figure
from matplotlib.collections import Collection
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
from matplotlib.text import Text
import numpy as np

# PyMuPDF is the preferred PDF inspector, but a broken/minimal container must not
# prevent TIFF/EPS export or the measured Poppler PDF fallback from starting.
fitz = None
FITZ_IMPORT_ERROR = None
if os.environ.get("ARTWORK_DISABLE_PYMUPDF") == "1":
    FITZ_IMPORT_ERROR = "disabled by ARTWORK_DISABLE_PYMUPDF=1"
else:
    try:
        import pymupdf as fitz
    except Exception as exc:
        FITZ_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"
from PIL import Image, ImageCms

from artwork_requirements import RequirementError, load_requirements
from artwork_inspect import inspect_artifact, sha256

TOOL_VERSION = "1.0.0"
PREVIEW_NAME = "preview.png"


def json_write(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def file_hash(path):
    return sha256(path)


def source_case(requirements_path):
    requirements_path = Path(requirements_path).resolve()
    env_case, env_task = os.environ.get("HARBOR_CASE"), os.environ.get("HARBOR_TASK")
    candidates = []
    if env_case and env_task:
        candidates.append((Path(env_case), Path(env_task)))
    for directory in (requirements_path.parent, Path("/input")):
        candidates.append((directory / "case.json", directory / "task.md"))
    for case, task in candidates:
        if case.is_file() and task.is_file():
            return case.resolve(), task.resolve()
    return None, None


def load_figure(plot_path):
    plot_path = Path(plot_path).resolve()
    if not plot_path.is_file():
        raise ValueError(f"plot script does not exist: {plot_path.name}")
    module_name = "artwork_input_" + hashlib.sha256(str(plot_path).encode("utf-8")).hexdigest()[:16]
    spec = importlib.util.spec_from_file_location(module_name, plot_path)
    if spec is None or spec.loader is None:
        raise ValueError("could not import the plotting script")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    sys.path.insert(0, str(plot_path.parent))
    old_cwd = Path.cwd()
    try:
        # Local data imports in a supplied plot script resolve relative to that script.
        os.chdir(plot_path.parent)
        spec.loader.exec_module(module)
        maker = getattr(module, "make_figure", None)
        if not callable(maker):
            raise ValueError("plot script must define callable make_figure()")
        figure = maker()
    finally:
        os.chdir(old_cwd)
        if sys.path and sys.path[0] == str(plot_path.parent):
            sys.path.pop(0)
    if not isinstance(figure, Figure):
        raise ValueError(f"make_figure() must return matplotlib.figure.Figure, got {type(figure).__name__}")
    if figure.canvas is None:
        FigureCanvasBase(figure)
    return figure


def _iter_artists(figure):
    yield figure
    for artist in figure.findobj(include_self=True):
        if artist is not figure:
            yield artist


def _gray_values(value):
    array = to_rgba_array(value)
    luminance = 0.2126 * array[:, 0] + 0.7152 * array[:, 1] + 0.0722 * array[:, 2]
    array[:, 0] = luminance
    array[:, 1] = luminance
    array[:, 2] = luminance
    # Multiple colors require an array; a single color is also accepted as an array.
    return array


def apply_grayscale(figure):
    """Convert vector/style colors only; never rewrite scientific image arrays."""
    converted = 0
    failures = []
    pairs = (("get_color", "set_color"), ("get_facecolor", "set_facecolor"),
             ("get_edgecolor", "set_edgecolor"), ("get_markerfacecolor", "set_markerfacecolor"),
             ("get_markeredgecolor", "set_markeredgecolor"))
    for artist in _iter_artists(figure):
        for getter_name, setter_name in pairs:
            getter, setter = getattr(artist, getter_name, None), getattr(artist, setter_name, None)
            if not callable(getter) or not callable(setter):
                continue
            try:
                value = getter()
                if value is None or (isinstance(value, str) and value.lower() == "none"):
                    continue
                if isinstance(artist, Line2D) and getter_name == "get_color" and isinstance(value, str):
                    converted_value = tuple(_gray_values(value)[0])
                elif getter_name in {"get_markerfacecolor", "get_markeredgecolor"} and isinstance(value, str):
                    converted_value = tuple(_gray_values(value)[0])
                else:
                    converted_value = _gray_values(value)
                setter(converted_value)
                converted += 1
            except Exception as exc:
                failures.append(f"{type(artist).__name__}.{getter_name}: {type(exc).__name__}")
    return {"vector_style_colors_converted": converted, "conversion_warnings": failures,
            "scientific_image_arrays_modified": False,
            "limitation": "RGB image arrays are not rewritten; non-gray embedded images cause actual color preflight failure"}


def _has_visible_marker(line):
    marker = line.get_marker()
    return marker is not None and not (isinstance(marker, str) and marker in {"", "None", "none", " "})


def enforce_presentation(figure, requirements):
    operations = []
    original_size = list(figure.get_size_inches())
    if requirements["width_mm"] is not None:
        width_in = requirements["width_mm"] / 25.4
        height_in = requirements["height_mm"] / 25.4
        figure.set_size_inches(width_in, height_in, forward=True)
        operations.append({"operation": "set_figure_size_inches", "width_in": width_in, "height_in": height_in,
                           "scientific_data_modified": False})
    if requirements["font_family"]:
        for artist in figure.findobj(match=Text, include_self=True):
            artist.set_family(requirements["font_family"])
        operations.append({"operation": "set_text_font_family", "families": requirements["font_family"],
                           "scientific_data_modified": False})
    if requirements["font_min_size_pt"] is not None:
        minimum = float(requirements["font_min_size_pt"])
        changed = 0
        for artist in figure.findobj(match=Text, include_self=True):
            if artist.get_visible() and artist.get_text() and artist.get_fontsize() < minimum:
                artist.set_fontsize(minimum)
                changed += 1
        operations.append({"operation": "raise_small_text_to_minimum", "minimum_pt": minimum, "text_artists_changed": changed,
                           "scientific_data_modified": False})
    if requirements["min_line_width_pt"] is not None:
        minimum = float(requirements["min_line_width_pt"])
        changed = 0
        for artist in _iter_artists(figure):
            try:
                if isinstance(artist, Line2D):
                    width = float(artist.get_linewidth())
                    if artist.get_visible() and 0 < width < minimum:
                        artist.set_linewidth(minimum)
                        changed += 1
                    if artist.get_visible() and _has_visible_marker(artist):
                        marker_width = float(artist.get_markeredgewidth())
                        if 0 < marker_width < minimum:
                            artist.set_markeredgewidth(minimum)
                            changed += 1
                elif isinstance(artist, (Collection, Patch)):
                    getter = artist.get_linewidths if isinstance(artist, Collection) else artist.get_linewidth
                    values = np.atleast_1d(getter()).astype(float)
                    if values.size and np.any((values > 0) & (values < minimum)):
                        adjusted = np.where((values > 0) & (values < minimum), minimum, values)
                        if isinstance(artist, Collection):
                            artist.set_linewidths(adjusted)
                        else:
                            artist.set_linewidth(float(adjusted[0]))
                        changed += 1
            except Exception:
                # Unmeasurable exotic artists are reported by source analysis rather than silently assigned a width.
                continue
        operations.append({"operation": "raise_positive_line_widths_to_minimum", "minimum_pt": minimum,
                           "artists_changed": changed, "zero_width_lines_changed": False, "scientific_data_modified": False})
    if requirements["color_mode"] == "grayscale" and requirements["format"] in {"pdf", "eps"}:
        operations.append({"operation": "grayscale_vector_color_conversion", **apply_grayscale(figure)})
    return original_size, operations


def _bbox_list(bbox):
    return [round(float(bbox.x0), 3), round(float(bbox.y0), 3), round(float(bbox.x1), 3), round(float(bbox.y1), 3)]


def analyze_figure(figure, original_size, requirements, rc_used):
    figure.canvas.draw()
    renderer = figure.canvas.get_renderer()
    canvas_bbox = figure.bbox
    texts, clipped, font_sizes = [], [], []
    for artist in figure.findobj(match=Text, include_self=True):
        if not artist.get_visible() or not artist.get_text():
            continue
        size = float(artist.get_fontsize())
        font_sizes.append(round(size, 4))
        try:
            bbox = artist.get_window_extent(renderer=renderer)
            record = {"type": type(artist).__name__, "text": artist.get_text()[:160], "bbox_display_px": _bbox_list(bbox), "font_size_pt": round(size, 4)}
            texts.append(record)
            if bbox.x0 < canvas_bbox.x0 - 1 or bbox.y0 < canvas_bbox.y0 - 1 or bbox.x1 > canvas_bbox.x1 + 1 or bbox.y1 > canvas_bbox.y1 + 1:
                clipped.append(record)
        except Exception as exc:
            clipped.append({"type": type(artist).__name__, "text": artist.get_text()[:160], "measurement_error": f"{type(exc).__name__}: {exc}"})
    legends = []
    for artist in figure.findobj(include_self=True):
        if artist.__class__.__name__ == "Legend" and artist.get_visible():
            try:
                bbox = artist.get_window_extent(renderer=renderer)
                record = {"bbox_display_px": _bbox_list(bbox)}
                legends.append(record)
                if bbox.x0 < canvas_bbox.x0 - 1 or bbox.y0 < canvas_bbox.y0 - 1 or bbox.x1 > canvas_bbox.x1 + 1 or bbox.y1 > canvas_bbox.y1 + 1:
                    clipped.append({"type": "Legend", **record})
            except Exception as exc:
                clipped.append({"type": "Legend", "measurement_error": f"{type(exc).__name__}: {exc}"})
    # A bounded heuristic: at least 20% of the smaller text box and 16 display px^2.
    overlaps = []
    for index, first in enumerate(texts):
        a = first["bbox_display_px"]
        for second in texts[index + 1:]:
            b = second["bbox_display_px"]
            width = min(a[2], b[2]) - max(a[0], b[0])
            height = min(a[3], b[3]) - max(a[1], b[1])
            if width <= 1 or height <= 1:
                continue
            area = width * height
            smaller = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
            if area >= 16 and smaller > 0 and area / smaller >= 0.20:
                overlaps.append({"first": first["text"], "second": second["text"], "overlap_display_px2": round(area, 3),
                                 "smaller_box_fraction": round(area / smaller, 4)})
                if len(overlaps) >= 100:
                    break
        if len(overlaps) >= 100:
            break
    line_widths = []
    unmeasurable = []
    for artist in _iter_artists(figure):
        if not getattr(artist, "get_visible", lambda: True)():
            continue
        try:
            if isinstance(artist, Line2D):
                values = [float(artist.get_linewidth())]
                if _has_visible_marker(artist):
                    values.append(float(artist.get_markeredgewidth()))
            elif isinstance(artist, (Collection, Patch)):
                values = np.atleast_1d(artist.get_linewidths() if isinstance(artist, Collection) else artist.get_linewidth()).astype(float).tolist()
            else:
                continue
            line_widths.extend(round(value, 5) for value in values if math.isfinite(value) and value > 0)
        except Exception as exc:
            unmeasurable.append({"artist": type(artist).__name__, "error": f"{type(exc).__name__}: {exc}"})
    translucent = []
    for artist in _iter_artists(figure):
        if not getattr(artist, "get_visible", lambda: True)():
            continue
        alpha_values = []
        try:
            alpha = artist.get_alpha() if hasattr(artist, "get_alpha") else None
            if alpha is not None:
                alpha_values.append(float(alpha))
        except Exception:
            pass
        for getter_name in ("get_color", "get_facecolor", "get_edgecolor"):
            getter = getattr(artist, getter_name, None)
            if not callable(getter):
                continue
            try:
                color_value = getter()
                if color_value is not None and not (isinstance(color_value, str) and color_value.lower() == "none"):
                    alpha_values.extend(float(value) for value in to_rgba_array(color_value)[:, 3])
            except Exception:
                pass
        if any(math.isfinite(value) and value < 0.999999 for value in alpha_values):
            translucent.append({"artist": type(artist).__name__, "alpha": round(min(alpha_values), 6)})
        if len(translucent) >= 100:
            break
    raster = []
    try:
        from matplotlib.image import AxesImage
        for image in figure.findobj(match=AxesImage, include_self=True):
            if not image.get_visible():
                continue
            bbox = image.get_window_extent(renderer=renderer)
            shape = getattr(image.get_array(), "shape", ())
            if len(shape) >= 2 and bbox.width > 0 and bbox.height > 0:
                native_height, native_width = int(shape[0]), int(shape[1])
                width_in, height_in = bbox.width / figure.dpi, bbox.height / figure.dpi
                raster.append({"native_width_px": native_width, "native_height_px": native_height,
                               "displayed_width_in": round(width_in, 6), "displayed_height_in": round(height_in, 6),
                               "native_effective_dpi_x": round(native_width / width_in, 4),
                               "native_effective_dpi_y": round(native_height / height_in, 4),
                               "detail_upscaled_by_exporter": False})
    except Exception as exc:
        raster.append({"measurement_error": f"{type(exc).__name__}: {exc}"})
    selected_font = None
    font_error = None
    if requirements["font_family"]:
        try:
            selected = font_manager.findfont(font_manager.FontProperties(family=requirements["font_family"]), fallback_to_default=False)
            selected_font = {"file_name": Path(selected).name, "sha256": sha256(selected)}
        except Exception as exc:
            font_error = f"{type(exc).__name__}: {exc}"
    return {
        "original_figure_size_in": [round(value, 6) for value in original_size],
        "original_physical_width_mm": round(original_size[0] * 25.4, 6), "original_physical_height_mm": round(original_size[1] * 25.4, 6),
        "figure_dpi_for_layout_coordinates": float(figure.dpi), "canvas_bbox_display_px": _bbox_list(canvas_bbox),
        "text_artists": texts, "clipped_artists": clipped, "significant_text_overlaps": overlaps,
        "overlap_heuristic": "intersection >1 px each way, >=16 px^2, >=20% of smaller text box; heuristic only",
        "legend_bboxes": legends, "positive_line_widths_pt": sorted(set(line_widths)),
        "unmeasurable_line_artists": unmeasurable, "raster_components": raster, "translucent_artists": translucent,
        "visible_text_font_sizes_pt": sorted(set(font_sizes)), "selected_font": selected_font,
        "selected_font_error": font_error, "rcParams_at_export": rc_used,
        "visual_confirmation": "pending; source geometry is not human visual approval",
    }


def resolve_save_dpi(figure, requirements):
    if requirements["dpi"] is not None:
        return float(requirements["dpi"])
    configured = matplotlib.rcParams.get("savefig.dpi", "figure")
    if isinstance(configured, str) and configured.lower() == "figure":
        return float(figure.dpi)
    return float(configured)


def save_tiff(figure, target, dpi, requirements):
    buffer = BytesIO()
    savefig_facecolor = (requirements["background"] if requirements["background"] is not None else "auto")
    if requirements["transparent"]:
        savefig_facecolor = "none"
    figure.savefig(buffer, format="png", dpi=dpi, facecolor=savefig_facecolor,
                   edgecolor="none" if requirements["transparent"] else figure.get_edgecolor(), transparent=bool(requirements["transparent"]),
                   bbox_inches=None, pad_inches=0)
    buffer.seek(0)
    with Image.open(buffer) as rendered:
        rendered.load()
        rgba = rendered.convert("RGBA")
    requested = requirements["color_mode"]
    transparent = bool(requirements["transparent"])
    color_conversion = "none beyond matplotlib RGBA rasterization"
    if requested == "CMYK":
        if transparent:
            raise RequirementError("CMYK TIFF has no supported alpha channel here; use flattened opaque output")
        if requirements["icc_profile"] not in {None, "none", "sRGB"}:
            source_profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
            destination = ImageCms.getOpenProfile(str(requirements["icc_profile"]))
            image = ImageCms.profileToProfile(rgba.convert("RGB"), source_profile, destination, outputMode="CMYK")
            color_conversion = "ICC profileToProfile from sRGB to supplied CMYK profile (raster color conversion)"
        else:
            image = rgba.convert("RGB").convert("CMYK")
            color_conversion = "Pillow RGBA->RGB->CMYK naive raster conversion; not an ICC-calibrated or PDF/EPS CMYK claim"
    elif requested == "grayscale":
        image = rgba.convert("LA" if transparent else "L")
        color_conversion = "Pillow RGBA luminance conversion after rasterization"
    elif transparent:
        image = rgba
    else:
        image = rgba.convert("RGB")
    icc = None
    if requirements["icc_profile"] == "sRGB":
        icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    elif requirements["icc_profile"] not in {None, "none"}:
        icc = Path(requirements["icc_profile"]).read_bytes()
    if requirements["icc_profile"] == "none":
        icc = None
    compression = {"none": "raw", "lzw": "tiff_lzw", "deflate": "tiff_adobe_deflate", "packbits": "tiff_packbits"}[requirements["compression"]]
    save_kwargs = {"format": "TIFF", "compression": compression, "dpi": (dpi, dpi)}
    if icc:
        save_kwargs["icc_profile"] = icc
    temporary = target.with_name(target.name + ".tmp")
    try:
        image.save(temporary, **save_kwargs)
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return {"raster_color_conversion": color_conversion, "requested_icc_profile": requirements["icc_profile"],
            "icc_bytes_embedded": len(icc) if icc else 0, "pixel_resampling_for_detail_enhancement": False}


def save_vector(figure, target, dpi, requirements):
    metadata = {"Creator": "publication-export-check", "CreationDate": datetime(2000, 1, 1, tzinfo=timezone.utc)}
    if requirements["format"] == "pdf":
        metadata.update({"Producer": "publication-export-check", "Title": "scientific artwork"})
    savefig_facecolor = requirements["background"] if requirements["background"] is not None else "auto"
    if requirements["transparent"]:
        savefig_facecolor = "none"
    temporary = target.with_name(target.name + ".tmp")
    try:
        figure.savefig(temporary, format=requirements["format"], dpi=dpi, facecolor=savefig_facecolor,
                       edgecolor=figure.get_edgecolor(), transparent=bool(requirements["transparent"]),
                       bbox_inches=None, pad_inches=0, metadata=metadata)
        if requirements["format"] == "eps":
            # backend_ps 3.11 does not consistently honor datetime CreationDate and records the
            # temporary filename in Title. Only deterministic DSC comment metadata is normalized.
            data = temporary.read_bytes()
            title = target.name.encode("latin-1", errors="replace")
            data = re.sub(rb"(?m)^%%Title:.*$", b"%%Title: " + title, data)
            data = re.sub(rb"(?m)^%%CreationDate:.*$", b"%%CreationDate: Sat Jan  1 00:00:00 2000", data)
            if b"%%EOF" not in data:
                data += b"\n%%EOF\n"
            temporary.write_bytes(data)
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return {"vector_format": requirements["format"], "savefig_dpi_for_raster_components_only": dpi,
            "vector_output_dpi_claimed": False, "cmyk_conversion_claimed": False}


def actual_line_widths(measured):
    return measured.get("drawing_line_widths_pt") or []


def _font_names(measured):
    return [item.get("basefont") or "" for item in measured.get("font_resources", []) if isinstance(item, dict)]


def _font_name_matches(requirements, measured, source):
    if source.get("selected_font_error"):
        return False
    names = _font_names(measured)
    if measured.get("container") == "tiff":
        return source.get("selected_font") is not None
    if not names:
        return not source.get("visible_text_font_sizes_pt")
    normalized_names = [name.split("+")[-1].lower().replace(" ", "").replace("_", "").replace("-", "") for name in names]
    for family in requirements["font_family"]:
        generic = {"sans-serif", "serif", "monospace", "cursive", "fantasy"}
        if family.lower() in generic:
            continue
        token = family.lower().replace(" ", "").replace("_", "").replace("-", "")
        if any(token in name or name in token for name in normalized_names):
            return True
    # Generic families need the independently resolved selected file, not an arbitrary family-name match.
    if all(family.lower() in {"sans-serif", "serif", "monospace", "cursive", "fantasy"} for family in requirements["font_family"]):
        return source.get("selected_font") is not None
    return False


def check(required, measured, passed, **extra):
    value = {"required": required, "measured": measured, "pass": bool(passed)}
    value.update(extra)
    return value


def build_checks(requirements, measured, source, target):
    req = requirements
    fmt = req["format"]
    checks = {}
    checks["configuration"] = check("known, non-conflicting, supported requirements", {"accepted_mappings": len(req["_mapping"])}, True)
    checks["file_name"] = check(req["file_name"], {"actual_name": target.name, "exists": target.is_file()}, target.is_file() and target.name == req["file_name"])
    checks["format"] = check(fmt, {"container": measured.get("container"), "signature_valid": measured.get("signature_valid", measured.get("header_valid")), "pil_format": measured.get("pil_format")},
                             measured.get("container") == fmt and bool(measured.get("signature_valid", measured.get("header_valid"))))
    expected_width = req["width_mm"] if req["width_mm"] is not None else source["original_physical_width_mm"]
    expected_height = req["height_mm"] if req["height_mm"] is not None else source["original_physical_height_mm"]
    actual_width, actual_height = measured.get("physical_width_mm"), measured.get("physical_height_mm")
    tolerance_mm = 0.06 if fmt == "tiff" else 0.025
    if fmt == "tiff" and req["width_mm"] is None and measured.get("dpi_x"):
        tolerance_mm = max(tolerance_mm, 25.4 / measured["dpi_x"] * 1.01)  # unavoidable whole-pixel canvas quantization, explicitly reported
    physical_pass = actual_width is not None and actual_height is not None and abs(actual_width - expected_width) <= tolerance_mm and abs(actual_height - expected_height) <= tolerance_mm
    checks["physical_size"] = check({"width_mm": expected_width, "height_mm": expected_height, "tolerance_mm_each": tolerance_mm},
                                    {"width_mm": actual_width, "height_mm": actual_height,
                                     "basis": "pixels/DPI from reopened TIFF" if fmt == "tiff" else "actual PDF page points" if fmt == "pdf" else "actual EPS HiResBoundingBox/BoundingBox"}, physical_pass)
    if fmt == "tiff":
        expected_pixels = None
        pixels_pass = measured.get("width_px", 0) > 0 and measured.get("height_px", 0) > 0
        if req["width_mm"] is not None and req["dpi"] is not None:
            expected_pixels = [int(round(req["width_mm"] / 25.4 * req["dpi"])), int(round(req["height_mm"] / 25.4 * req["dpi"]))]
            pixels_pass = [measured.get("width_px"), measured.get("height_px")] == expected_pixels
        checks["pixel_dimensions"] = check(expected_pixels or "positive native decoded dimensions", [measured.get("width_px"), measured.get("height_px")], pixels_pass)
        dpi_required = req["dpi"] if req["dpi"] is not None else "preserve actual savefig/figure DPI"
        dpi_values = [measured.get("dpi_x"), measured.get("dpi_y")]
        dpi_pass = all(value is not None and value > 0 for value in dpi_values)
        if req["dpi"] is not None:
            dpi_pass = dpi_pass and all(abs(value - req["dpi"]) <= 0.02 for value in dpi_values)
        checks["dpi"] = check(dpi_required, {"dpi_x": measured.get("dpi_x"), "dpi_y": measured.get("dpi_y"), "basis": "reopened TIFF rational DPI tags"}, dpi_pass)
        expected_compression = req["compression"]
        checks["compression"] = check(expected_compression, {"normalized": measured.get("compression"), "raw_info": measured.get("compression_raw"), "tag_259": measured.get("compression_tag"), "frames": measured.get("n_frames")},
                                      measured.get("compression") == expected_compression)
    elif req["dpi"] is not None:
        components = measured.get("raster_components") or source.get("raster_components", [])
        effective = []
        for item in components:
            for key in ("effective_dpi_x", "effective_dpi_y", "native_effective_dpi_x", "native_effective_dpi_y"):
                if item.get(key) is not None:
                    effective.append(item[key])
        raster_pass = all(value >= req["dpi"] - 0.05 for value in effective) if effective else True
        checks["dpi_raster_components_only"] = check({"minimum_effective_native_dpi": req["dpi"], "vector_dpi": "not applicable"},
                                                       {"raster_components": components, "vector_dpi": None, "measurement_basis": "native raster pixels/displayed physical size; no vector DPI"},
                                                       raster_pass, scientific_detail_enhanced=False)
    color_required = req["color_mode"] or "not specified; report decoded color mode"
    base_color = measured.get("base_color_mode")
    color_pass = base_color not in {None, "not_determined"}
    if req["color_mode"] == "grayscale":
        color_pass = base_color == "grayscale"
        if fmt == "eps" and measured.get("has_raster_syntax"):
            color_pass = False  # embedded EPS raster color cannot be certified from setrgbcolor operators alone
    elif req["color_mode"] == "CMYK":
        color_pass = base_color == "CMYK" and measured.get("file_mode") == "CMYK"
    elif req["color_mode"] == "RGB":
        color_pass = base_color in {"RGB", "grayscale"}
    color_measured = {"file_mode": measured.get("file_mode"), "base_color_mode": base_color,
                      "alpha_channel": measured.get("alpha_channel"), "icc_profile_bytes": measured.get("icc_profile_bytes"),
                      "color_evidence": measured.get("color_evidence"),
                      "raster_color_measurement_limitation": "EPS embedded raster color is not certified from vector color operators" if fmt == "eps" and measured.get("has_raster_syntax") else None}
    if fmt == "tiff" and req["color_mode"] == "CMYK":
        color_measured["conversion_scope"] = "actual raster conversion only; no vector CMYK claim"
    checks["color_mode"] = check(color_required, color_measured, color_pass)
    alpha_evidence = measured.get("alpha_evidence", measured.get("pixel_evidence", {}))
    if fmt == "eps" and not alpha_evidence:
        translucent = source.get("translucent_artists", [])
        transparency_pass = not req["transparent"] and not (req["flatten"] and translucent)
        transparency_measured = {"eps_alpha_semantics": "not supported", "background": req["background"],
                                 "source_translucent_artists": translucent,
                                 "flatten_verified": False if req["flatten"] and translucent else not bool(translucent),
                                 "limitation": "without Ghostscript, actual compositing cannot be visually confirmed; EPS alpha cannot be truthfully flattened by this exporter when translucent artists are present"}
    else:
        has_transparency = alpha_evidence.get("transparency_present", False)
        transparency_pass = has_transparency if req["transparent"] else not has_transparency
        opacity_minimum = measured.get("drawing_opacity_min", 1.0)
        opacity_unresolved = fmt == "pdf" and (
            opacity_minimum is None or measured.get("drawing_opacity_measurement_complete", True) is False)
        if req["flatten"] and fmt == "pdf" and (opacity_unresolved or opacity_minimum < 0.999999):
            transparency_pass = False
        transparency_measured = {"transparency_present": has_transparency, "alpha_min": alpha_evidence.get("alpha_min"),
                                 "alpha_max": alpha_evidence.get("alpha_max"), "file_mode": measured.get("file_mode"),
                                 "background": req["background"], "flatten_requested": req["flatten"],
                                 "drawing_opacity_min": measured.get("drawing_opacity_min"),
                                 "flatten_note": "PDF alpha graphics resources remain when vector opacity is <1; white rendering alone is not called flattening"}
    checks["transparency"] = check({"transparent": req["transparent"], "flatten": req["flatten"], "background": req["background"]}, transparency_measured, transparency_pass)
    checks["readable"] = check("actual file signature, parser/decode, and non-empty content",
                               {"readable": measured.get("readable"), "decode_ok": measured.get("decode_ok"), "has_content": measured.get("has_content"), "errors": measured.get("errors")},
                               bool(measured.get("readable")))
    render = measured.get("render", {"status": "fail", "pass": False})
    checks["render"] = check("actual TIFF decode/PDF PyMuPDF or Poppler render; EPS Ghostscript render when available (otherwise non_pass limitation)", render, bool(render.get("pass")), status="pass" if render.get("pass") else "non_pass")
    if fmt in {"pdf", "eps"}:
        has_vector = bool(measured.get("has_vector_content"))
        vector_pass = has_vector if req["vector"] is True else bool(measured.get("has_content"))
        checks["vector"] = check(req["vector"] if req["vector"] is not None else "non-empty content; vector state measured",
                                 {"has_vector_content": has_vector, "raster_image_count_or_syntax": measured.get("image_count", measured.get("has_raster_syntax")),
                                  "drawing_count": measured.get("drawing_count"), "operators": measured.get("operators"), "vector_dpi": None}, vector_pass)
    if req["font_family"]:
        checks["font_family"] = check(req["font_family"], {"selected_font": source.get("selected_font"), "selection_error": source.get("selected_font_error"),
                                                            "file_font_names": _font_names(measured),
                                                            "basis": "fontconfig/matplotlib resolved file plus actual vector font resources; raster TIFF glyphs cannot be reverse-identified reliably"},
                                      _font_name_matches(req, measured, source))
    if req["font_min_size_pt"] is not None:
        source_sizes = source.get("visible_text_font_sizes_pt", [])
        file_sizes = measured.get("text_font_sizes_pt", [])
        minimum = req["font_min_size_pt"]
        source_pass = not source_sizes or min(source_sizes) >= minimum - 0.01
        file_available = fmt == "tiff" or bool(file_sizes) or not source_sizes
        file_pass = fmt == "tiff" or not file_sizes and not source_sizes or bool(file_sizes) and min(file_sizes) >= minimum - 0.01
        checks["font_min_size"] = check({"minimum_pt": minimum, "basis": "visible text artists and parsed vector text operators/spans"},
                                         {"source_text_sizes_pt": source_sizes, "file_text_sizes_pt": file_sizes,
                                          "raster_note": "TIFF font point size is measured before rasterization; pixels do not retain font objects" if fmt == "tiff" else None},
                                         source_pass and file_available and file_pass)
    if fmt in {"pdf", "eps"}:
        resources = measured.get("font_resources", [])
        has_source_text = bool(source.get("visible_text_font_sizes_pt"))
        checks["font_resources"] = check("actual font resource inventory when visible text exists",
                                         {"resources": resources, "visible_source_text": has_source_text}, bool(resources) or not has_source_text)
    if req["font_embed"] is False and fmt == "tiff":
        checks["font_embed"] = check(False, {"embedded_font_objects": False, "basis": "TIFF contains raster glyph pixels, never PDF/EPS font objects"}, True)
    if req["font_embed"] is not None and fmt in {"pdf", "eps"}:
        resources = measured.get("font_resources", [])
        embedded = [item.get("embedded") for item in resources]
        has_source_text = bool(source.get("visible_text_font_sizes_pt"))
        if req["font_embed"]:
            embed_pass = (not has_source_text or bool(resources)) and all(value is True for value in embedded)
        else:
            embed_pass = all(value is False for value in embedded)
        checks["font_embed"] = check(req["font_embed"], {"font_resources": resources, "basis": "actual PDF font programs/Type3 CharProcs or EPS embedded resource blocks; unknown is not pass"}, embed_pass)
    if req["font_type"] is not None and fmt in {"pdf", "eps"}:
        type_map = {1: {"Type1", "Type 1", 1}, 3: {"Type3", "Type 3", 3}, 42: {"TrueType", "Type42", "Type 42", 42}}
        actual_types = sorted({str(item.get("resolved_type", item.get("type"))) for item in measured.get("font_resources", [])})
        type_pass = bool(actual_types) and all(str(item.get("resolved_type", item.get("type"))) in type_map[req["font_type"]] for item in measured.get("font_resources", []))
        # Composite Type0 storage is resolved to TrueType from its actual embedded TTF program.
        checks["font_type"] = check(req["font_type"], {"actual_types": actual_types, "resources": measured.get("font_resources", [])}, type_pass)
    if req["min_line_width_pt"] is not None:
        source_widths = source.get("positive_line_widths_pt", [])
        file_widths = actual_line_widths(measured)
        source_pass = not source_widths or min(source_widths) >= req["min_line_width_pt"] - 0.005
        file_pass = fmt == "tiff" or not source_widths or bool(file_widths) and min(file_widths) >= req["min_line_width_pt"] - 0.005
        checks["line_width"] = check({"minimum_positive_width_pt": req["min_line_width_pt"], "zero_width_invisible_lines_excluded": True},
                                      {"source_positive_widths_pt": source_widths, "file_drawing_widths_pt": file_widths,
                                       "unmeasurable_artists": source.get("unmeasurable_line_artists"),
                                       "raster_basis": "positive artist widths at render; pixel features are not falsely assigned exact point widths" if fmt == "tiff" else "actual vector drawing operators"},
                                      source_pass and file_pass and not source.get("unmeasurable_line_artists"))
    size = target.stat().st_size if target.is_file() else 0
    size_required = {"maximum_bytes": req["max_file_size_bytes"]} if req["max_file_size_bytes"] is not None else {"minimum_bytes": 1, "maximum_bytes": None}
    size_pass = size > 0 and (req["max_file_size_bytes"] is None or size <= req["max_file_size_bytes"])
    checks["file_size"] = check(size_required, {"bytes": size, "sha256": file_hash(target) if target.is_file() else None}, size_pass)
    if fmt == "tiff" or measured.get("pixel_evidence"):
        edge = measured.get("pixel_evidence", {})
        actual_edge_pass = not edge.get("touching_edge", True)
    else:
        edge = None
        actual_edge_pass = True
    overlaps = source.get("significant_text_overlaps", [])
    clipped = source.get("clipped_artists", [])
    checks["layout"] = check({"clipped_key_artists": 0, "significant_text_overlap_candidates": 0, "nonbackground_pixels_touching_output_edge": 0},
                              {"clipped_artists": clipped, "overlap_candidates": overlaps, "actual_pixel_edge_evidence": edge,
                               "visual_review": "pending", "limitation": "EPS has no rendered edge result without Ghostscript" if fmt == "eps" and edge is None else None,
                               "heuristic": source.get("overlap_heuristic")},
                              not clipped and not overlaps and actual_edge_pass)
    raster_source = source.get("raster_components", [])
    if raster_source:
        required_dpi = req["dpi"]
        effective = [value for item in raster_source for key, value in item.items() if key in {"native_effective_dpi_x", "native_effective_dpi_y"} and isinstance(value, (int, float))]
        native_pass = not required_dpi or all(value >= required_dpi - 0.05 for value in effective)
        checks["native_raster_resolution"] = check({"no_upscaling_to_claim_new_detail": True, "minimum_native_effective_dpi": required_dpi},
                                                    {"components": raster_source, "file_components": measured.get("raster_components"),
                                                     "note": "native array pixels/displayed size; canvas DPI does not create detail"}, native_pass)
    if req["icc_profile"] is not None:
        expected = req["icc_profile"]
        if fmt != "tiff":
            icc_pass = expected in {"none", "sRGB"} and (expected != "sRGB" or fmt == "pdf")
            # Only claim PDF sRGB if an OutputIntent was actually found; this exporter does not invent one.
            icc_pass = expected == "none"
        else:
            bytes_count = measured.get("icc_profile_bytes", 0)
            icc_pass = bytes_count == 0 if expected == "none" else bytes_count > 0
        checks["icc_profile"] = check(expected, {"icc_profile_bytes": measured.get("icc_profile_bytes"), "format": fmt,
                                                  "limitation": "PDF/EPS ICC OutputIntent/resource embedding is not claimed"}, icc_pass)
    return checks


def preflight_document(requirements, source, measured, checks, target, requirements_path, plot_path, operations):
    technical = all(item["pass"] is True for item in checks.values())
    return {
        "schema_version": "1.0", "all_pass": technical, "technical_all_pass": technical,
        "aggregation": "all_pass is the logical AND of every checks[*].pass; visual_review is separately pending and is not relabeled as visually approved",
        "visual_review": {"status": "pending", "confirmed": False, "preview": PREVIEW_NAME if measured.get("preview_file") else None,
                          "uncertainty": "Geometry/render/edge checks are heuristics and do not replace human inspection; no visual pass is claimed"},
        "requirements_file": {"name": Path(requirements_path).name, "sha256": file_hash(requirements_path)},
        "plot_script": {"name": Path(plot_path).name, "sha256": file_hash(plot_path)},
        "normalized_requirements": {key: value for key, value in requirements.items() if not key.startswith("_")},
        "requirement_mapping": requirements["_mapping"],
        "checks": checks, "artifact": {"file_name": target.name, "bytes": target.stat().st_size, "sha256": file_hash(target)},
        "independent_measurements": measured, "source_geometry_metrics": source,
        "presentation_operations": operations,
        "limitations": ["Human visual approval remains pending.", "ICC profile presence is not a colorimetric certification.",
                        "EPS render is non_pass when Ghostscript is unavailable.", "No compatibility with untested publisher software is claimed."],
    }


def failure_document(error, stage, requirements_path=None, plot_path=None, requirements=None):
    item = check(f"successful {stage}", {"stage": stage, "error": f"{type(error).__name__}: {error}"}, False, status="non_pass")
    return {"schema_version": "1.0", "all_pass": False, "technical_all_pass": False,
            "visual_review": {"status": "unavailable", "confirmed": False},
            "normalized_requirements": {key: value for key, value in requirements.items() if not key.startswith("_")} if requirements else None,
            "requirement_mapping": requirements.get("_mapping", []) if requirements else [],
            "checks": {stage: item}, "errors": [{"stage": stage, "type": type(error).__name__, "message": str(error)}],
            "requirements_file": {"name": Path(requirements_path).name, "sha256": file_hash(requirements_path)} if requirements_path and Path(requirements_path).is_file() else None,
            "plot_script": {"name": Path(plot_path).name, "sha256": file_hash(plot_path)} if plot_path and Path(plot_path).is_file() else None,
            "limitations": ["No unreadable or uncertain artifact is marked as passing."]}


def base_result(preflight, target_name=None):
    all_pass = bool(preflight.get("all_pass"))
    artifact_exists = bool(target_name and preflight.get("artifact"))
    status = "passed" if all_pass else "partial" if artifact_exists else "failed"
    result = {
        "case_id": None,
        "status": status, "all_pass": all_pass, "technical_all_pass": bool(preflight.get("technical_all_pass")),
        "pipeline_status": "actual file export and reopened-file preflight completed" if artifact_exists else "export or input validation failed",
        "summary": "Technical preflight passed; human visual review remains pending." if all_pass else "See preflight.json for actual failed/non-pass checks and limitations.",
        "output_file": target_name, "artwork_file": target_name, "preflight_path": "preflight.json", "preflight_file": "preflight.json",
        "visual_review": preflight.get("visual_review"),
        "uncertainty": [] if all_pass else ["At least one required or necessary technical check did not pass; see preflight.json."],
        "artifacts": {"artwork_file": target_name, "output_file": target_name, "preflight_path": "preflight.json", "preflight_file": "preflight.json"},
    }
    if all_pass:
        result["uncertainty"] = ["Human visual review is pending; technical all_pass is not a claim of human visual approval."]
    return result


def finalize_result(output_dir, requirements_path):
    case, task = source_case(requirements_path)
    if not case:
        result_path = Path(output_dir) / "result.json"
        result = json.loads(result_path.read_text(encoding="utf-8-sig"))
        fields = result.get("output_contract_fields", [])
        result["contract_complete"] = not fields
        result["unresolved_contract_fields"] = fields
        result["artifacts"] = [{"path": path.relative_to(output_dir).as_posix(), "bytes": path.stat().st_size, "sha256": sha256(path)}
                               for path in sorted(Path(output_dir).rglob("*")) if path.is_file() and path.name != "result.json" and not path.is_symlink()]
        json_write(result_path, result)
        return not fields
    import harbor_case
    return harbor_case.finalize(str(case), str(task), str(output_dir)) == 0


def run_export(requirements_path, plot_path, output_dir):
    requirements_path, plot_path, output_dir = Path(requirements_path), Path(plot_path), Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    requirements = None
    target = None
    stage = "configuration"
    try:
        requirements = load_requirements(requirements_path)
        target = output_dir / requirements["file_name"]
        if target.exists():
            target.unlink()
        stage = "input_script"
        figure = load_figure(plot_path)
        try:
            stage = "presentation_preparation"
            dpi = resolve_save_dpi(figure, requirements)
            original_size, operations = enforce_presentation(figure, requirements)
            if requirements["format"] == "tiff" and requirements["width_mm"] is not None:
                # Agg truncates the final canvas bbox. Quantize the figure inches to the nearest
                # whole pixels rather than accepting an accidental one-pixel crop or resampling pixels.
                pixel_width = int(round(requirements["width_mm"] / 25.4 * dpi))
                pixel_height = int(round(requirements["height_mm"] / 25.4 * dpi))
                figure.set_size_inches(pixel_width / dpi, pixel_height / dpi, forward=True)
                operations.append({"operation": "quantize_raster_figsize_to_native_pixels",
                                   "target_pixels": [pixel_width, pixel_height],
                                   "quantized_physical_mm": [pixel_width / dpi * 25.4, pixel_height / dpi * 25.4],
                                   "pixel_interpolation_or_detail_upscaling": False})
            rc_used = {
                "pdf.fonttype": requirements["font_type"] if requirements["font_type"] is not None and requirements["format"] == "pdf" else matplotlib.rcParams["pdf.fonttype"],
                "ps.fonttype": requirements["font_type"] if requirements["font_type"] is not None and requirements["format"] == "eps" else matplotlib.rcParams["ps.fonttype"],
                "svg.fonttype": requirements["svg_fonttype"] or matplotlib.rcParams["svg.fonttype"],
                "pdf.use14corefonts": requirements["use14corefonts"] if requirements["use14corefonts"] is not None else matplotlib.rcParams["pdf.use14corefonts"],
            }
            if requirements["font_embed"] is True:
                rc_used["pdf.use14corefonts"] = False
                if requirements["font_type"] is None:
                    if requirements["format"] == "pdf":
                        rc_used["pdf.fonttype"] = 42
                    else:
                        rc_used["ps.fonttype"] = 42
            rc_used["savefig.dpi_actual"] = dpi
            rc_used["svg.fonttype_not_used_for_non_svg_export"] = True
            rc_override = {
                "pdf.fonttype": int(rc_used["pdf.fonttype"]), "ps.fonttype": int(rc_used["ps.fonttype"]),
                "svg.fonttype": rc_used["svg.fonttype"], "pdf.use14corefonts": bool(rc_used["pdf.use14corefonts"]),
            }
            if requirements["min_line_width_pt"] is not None:
                # Axis.draw can reapply tick widths from rcParams after artist-level enforcement.
                for key in ("xtick.major.width", "xtick.minor.width", "ytick.major.width", "ytick.minor.width",
                            "axes.linewidth", "grid.linewidth", "lines.linewidth", "lines.markeredgewidth", "patch.linewidth"):
                    rc_override[key] = max(float(matplotlib.rcParams[key]), float(requirements["min_line_width_pt"]))
                    rc_used[key] = rc_override[key]
            with matplotlib.rc_context(rc=rc_override):
                source = analyze_figure(figure, original_size, requirements, rc_used)
                stage = "file_export"
                if requirements["format"] == "tiff":
                    export_details = save_tiff(figure, target, dpi, requirements)
                else:
                    export_details = save_vector(figure, target, dpi, requirements)
                operations.append({"operation": "savefig", "format": requirements["format"], "dpi_for_raster": dpi,
                                   "transparent": requirements["transparent"], "background": requirements["background"], **export_details,
                                   "scientific_data_modified": False})
                stage = "reopened_file_inspection"
                measured = inspect_artifact(target, requirements["format"], output_dir / PREVIEW_NAME)
                checks = build_checks(requirements, measured, source, target)
                preflight = preflight_document(requirements, source, measured, checks, target, requirements_path, plot_path, operations)
                audit = {"tool_version": TOOL_VERSION, "python": platform.python_version(), "matplotlib": matplotlib.__version__,
                         "pillow": Image.__version__, "pymupdf": fitz.VersionBind if fitz is not None else None,
                         "pymupdf_status": "disabled_by_ARTWORK_DISABLE_PYMUPDF" if os.environ.get("ARTWORK_DISABLE_PYMUPDF") == "1"
                                           else "available" if fitz is not None else "unavailable",
                         "pymupdf_module_loaded": bool(sys.modules.get("pymupdf") or sys.modules.get("fitz")),
                         "pdf_inspection_engine": measured.get("engine") if requirements["format"] == "pdf" else None,
                         "requirements": {"name": requirements_path.name, "sha256": sha256(requirements_path)},
                         "plot_script": {"name": plot_path.name, "sha256": sha256(plot_path)},
                         "target": preflight["artifact"], "presentation_operations": operations,
                         "reproduce": {"command": "python export_artwork.py <requirements.json> <plot_script.py> <output_dir>",
                                       "note": "Use the original input files identified by SHA-256; no personal absolute path is recorded."}}
        finally:
            try:
                plt.close(figure)
            except Exception:
                pass
        json_write(output_dir / "preflight.json", preflight)
        json_write(output_dir / "run_audit.json", audit)
        json_write(output_dir / "result.json", base_result(preflight, target.name))
        contract_complete = finalize_result(output_dir, requirements_path)
        return 0 if preflight["all_pass"] and contract_complete else 1
    except Exception as error:
        preflight = failure_document(error, stage, requirements_path, plot_path, requirements)
        json_write(output_dir / "preflight.json", preflight)
        json_write(output_dir / "result.json", base_result(preflight, target.name if target else None))
        try:
            finalize_result(output_dir, requirements_path)
        except Exception as finalize_error:
            result_path = output_dir / "result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            result["status"] = "failed"
            result["finalize_error"] = f"{type(finalize_error).__name__}: {finalize_error}"
            json_write(result_path, result)
        print(f"export_artwork: {stage}: {type(error).__name__}: {error}", file=sys.stderr)
        return 2


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 3:
        print("usage: python export_artwork.py <requirements.json> <plot_script.py> <output_dir>", file=sys.stderr)
        return 2
    return run_export(argv[0], argv[1], argv[2])


if __name__ == "__main__":
    raise SystemExit(main())

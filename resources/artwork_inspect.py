#!/usr/bin/env python3
"""Reopen exported artwork and measure properties from the actual bytes.

No function in this module accepts a claimed DPI, mode, font, or page size from
matplotlib as a substitute for file inspection. Preview generation is optional.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pymupdf as fitz
import numpy as np
from PIL import Image, ImageCms

MM_PER_POINT = 25.4 / 72.0


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def finite_number(value, digits=6):
    value = float(value)
    if not math.isfinite(value):
        return None
    return round(value, digits)


def pixel_evidence(image, edge_inset_px=0):
    """Return native-pixel content and edge evidence without resizing."""
    rgba = np.asarray(image.convert("RGBA"), dtype=np.int16)
    height, width = rgba.shape[:2]
    if not width or not height:
        return {"width_px": width, "height_px": height, "nonempty_content": False,
                "touching_edge": True, "edge_nonbackground_pixels": 0, "alpha_min": None, "alpha_max": None}
    inset = max(0, min(int(edge_inset_px), (min(width, height) - 1) // 2))
    right, bottom = width - 1 - inset, height - 1 - inset
    corners = np.stack((rgba[inset, inset], rgba[inset, right], rgba[bottom, inset], rgba[bottom, right]), axis=0)
    background = np.median(corners, axis=0).astype(np.int16)
    difference = np.max(np.abs(rgba - background), axis=2)
    mask = difference > 16
    border = np.concatenate((mask[inset, inset:right + 1], mask[bottom, inset:right + 1],
                             mask[inset:bottom + 1, inset], mask[inset:bottom + 1, right]))
    alpha = rgba[:, :, 3]
    core_alpha = alpha[2:-2, 2:-2] if width > 4 and height > 4 else alpha
    return {
        "width_px": int(width), "height_px": int(height),
        "background_rgba_corner_median": [int(item) for item in background],
        "nonempty_content": bool(np.any(mask)),
        "touching_edge": bool(np.any(border)),
        "edge_nonbackground_pixels": int(np.sum(border)), "edge_inset_px": inset,
        "edge_inset_reason": "exclude only renderer boundary antialias pixels" if inset else "actual outer TIFF/flat raster edge",
        "alpha_min": int(alpha.min()), "alpha_max": int(alpha.max()),
        "alpha_interior_min": int(core_alpha.min()), "alpha_interior_max": int(core_alpha.max()),
        "transparency_present": bool(core_alpha.min() < 255),
        "method": "native pixels; max RGBA channel difference >16 from corner-median background; heuristic, not semantic proof",
    }


def tiff_color_mode(mode):
    if mode in {"CMYK", "CMYK;I", "CMYK;16"}:
        return "CMYK", False
    if mode in {"L", "I;16", "I", "1"}:
        return "grayscale", False
    if mode == "LA":
        return "grayscale", True
    if mode in {"RGBA", "RGBa", "RGBX"}:
        return "RGB", True
    if mode == "RGB":
        return "RGB", False
    return mode, "A" in mode


def inspect_tiff(path, preview_path=None):
    measured = {"container": "tiff", "decode_ok": False, "errors": []}
    with Path(path).open("rb") as handle:
        signature = handle.read(8)
    measured["signature_hex"] = signature.hex()
    measured["signature_valid"] = signature[:4] in {b"II*\x00", b"MM\x00*"}
    try:
        with Image.open(path) as original:
            original.load()
            info = dict(original.info)
            tags = dict(original.tag_v2) if hasattr(original, "tag_v2") else {}
            measured.update({
                "pil_format": original.format, "decode_ok": True,
                "width_px": int(original.width), "height_px": int(original.height),
                "file_mode": original.mode, "n_frames": int(getattr(original, "n_frames", 1)),
                "compression_tag": int(tags.get(259, 1)),
                "compression_raw": info.get("compression"),
                "dpi_raw": [float(value) for value in info.get("dpi", ())] if info.get("dpi") else None,
                "icc_profile_bytes": len(info.get("icc_profile", b"")),
                "icc_profile_sha256": hashlib.sha256(info["icc_profile"]).hexdigest() if info.get("icc_profile") else None,
                "has_transparency_info": "transparency" in info,
            })
            image = original.copy()
    except Exception as exc:
        measured["errors"].append(f"Pillow TIFF decode failed: {type(exc).__name__}: {exc}")
        measured["readable"] = False
        measured["render"] = {"status": "fail", "pass": False, "errors": measured["errors"]}
        return measured
    compression_map = {1: "none", 5: "lzw", 8: "deflate", 32946: "deflate", 32773: "packbits"}
    measured["compression"] = compression_map.get(measured["compression_tag"], f"tag_{measured['compression_tag']}")
    dpi = measured.get("dpi_raw")
    measured["dpi_x"] = finite_number(dpi[0]) if dpi and len(dpi) >= 2 else None
    measured["dpi_y"] = finite_number(dpi[1]) if dpi and len(dpi) >= 2 else None
    measured["physical_width_mm"] = finite_number(measured["width_px"] / measured["dpi_x"] * 25.4) if measured["dpi_x"] else None
    measured["physical_height_mm"] = finite_number(measured["height_px"] / measured["dpi_y"] * 25.4) if measured["dpi_y"] else None
    base_mode, has_alpha = tiff_color_mode(measured["file_mode"])
    measured["base_color_mode"] = base_mode
    measured["alpha_channel"] = has_alpha or measured["has_transparency_info"]
    measured["readable"] = bool(measured["signature_valid"] and measured["pil_format"] == "TIFF")
    measured["pixel_evidence"] = pixel_evidence(image)
    if preview_path is not None:
        preview = image.convert("RGBA")
        preview.save(preview_path, format="PNG", optimize=False)
        measured["preview_file"] = Path(preview_path).name
    measured["render"] = {
        "status": "rendered_with_pillow_decode", "pass": bool(measured["readable"] and measured["pixel_evidence"]["nonempty_content"]),
        "engine": f"Pillow {Image.__version__}", "preview_native_pixels": True,
        "note": "decode and native-pixel content inspection; no claim of third-party publisher compatibility",
    }
    return measured


def _font_record(doc, item):
    xref = int(item[0]) if len(item) > 0 else 0
    record = {"xref": xref, "extension": item[1] if len(item) > 1 else None,
              "type": item[2] if len(item) > 2 else None,
              "resolved_type": "TrueType" if len(item) > 1 and str(item[1]).lower() in {"ttf", "ttc", "otf"} else item[2] if len(item) > 2 else None,
              "basefont": item[3] if len(item) > 3 else None,
              "resource_name": item[4] if len(item) > 4 else None,
              "encoding": item[5] if len(item) > 5 else None, "embedded": False,
              "embedded_basis": "no extractable font program"}
    objects = []
    if xref > 0:
        try:
            objects.append(doc.xref_object(xref, compressed=False))
        except Exception:
            pass
        # TrueType/CID fonts commonly store FontFile2 on a descendant object.
        for obj in list(objects):
            for descendant in re.findall(r"(\d+)\s+0\s+R", obj):
                try:
                    text = doc.xref_object(int(descendant), compressed=False)
                    if "FontFile" in text or "CharProcs" in text:
                        objects.append(text)
                except Exception:
                    pass
        try:
            extracted = doc.extract_font(xref)
            program = extracted[3] if extracted and len(extracted) > 3 else b""
            if program:
                record.update({"embedded": True, "font_program_bytes": len(program),
                               "font_program_sha256": hashlib.sha256(program).hexdigest(),
                               "embedded_basis": "PyMuPDF extract_font returned a non-empty font program"})
        except Exception as exc:
            record["extract_error"] = f"{type(exc).__name__}: {exc}"
    if not record["embedded"] and any(re.search(r"/FontFile(?:2|3)?\b", obj) for obj in objects):
        record.update({"embedded": True, "embedded_basis": "FontFile/FontFile2/FontFile3 found in actual font objects"})
    if not record["embedded"] and record.get("type") == "Type3" and any("/CharProcs" in obj for obj in objects):
        record.update({"embedded": True, "embedded_basis": "Type 3 CharProcs glyph programs are embedded in the PDF"})
    return record


def _pdf_color_evidence(page, drawings, spans, doc):
    colors = []
    for drawing in drawings:
        for key in ("color", "fill"):
            value = drawing.get(key)
            if value is not None and len(value) >= 3:
                colors.append(tuple(float(v) for v in value[:3]))
    for span in spans:
        color = int(span.get("color", 0))
        colors.append(((color >> 16 & 255) / 255.0, (color >> 8 & 255) / 255.0, (color & 255) / 255.0))
    image_items = page.get_images(full=True)
    image_spaces = sorted({str(item[5]) for item in image_items if len(item) > 5})
    non_gray = [color for color in colors if max(color) - min(color) > 0.002]
    raster_evidence = []
    for item in image_items:
        xref = int(item[0])
        record = {"xref": xref, "decoded": False, "non_gray_sampled_pixels": 0, "sampled_pixels": 0}
        try:
            extracted = doc.extract_image(xref)
            with Image.open(io.BytesIO(extracted["image"])) as embedded:
                rgb = np.asarray(embedded.convert("RGB"), dtype=np.int16)
            stride = max(1, int(math.ceil(max(rgb.shape[:2]) / 256)))
            sampled = rgb[::stride, ::stride, :]
            delta = sampled.max(axis=2) - sampled.min(axis=2)
            record.update({"decoded": True, "non_gray_sampled_pixels": int(np.sum(delta > 1)),
                           "sampled_pixels": int(delta.size), "sample_stride_px": stride})
        except Exception as exc:
            record["error"] = f"{type(exc).__name__}: {exc}"
        raster_evidence.append(record)
    cmyk_spaces = [space for space in image_spaces if "CMYK" in space.upper()]
    raster_non_gray = any(record["non_gray_sampled_pixels"] for record in raster_evidence)
    raster_unknown = any(not record["decoded"] for record in raster_evidence)
    if cmyk_spaces:
        base = "CMYK"
    elif non_gray or raster_non_gray:
        base = "RGB"
    elif raster_unknown:
        base = "not_determined"
    elif colors or image_spaces:
        base = "grayscale"
    else:
        base = "not_determined"
    return {"sampled_vector_and_text_color_count": len(colors), "non_gray_vector_or_text_colors": len(non_gray),
            "image_color_spaces": image_spaces, "raster_color_evidence": raster_evidence, "base_color_mode": base,
            "channel_equality_tolerance": 0.002, "raster_channel_difference_threshold_8bit": 1,
            "method": "actual PyMuPDF drawing colors, text spans, decoded embedded raster pixels (bounded subsampling), and image color spaces; not a colorimetric certification"}


def inspect_pdf(path, preview_path=None):
    measured = {"container": "pdf", "decode_ok": False, "errors": []}
    signature = Path(path).read_bytes()[:8]
    measured.update({"signature": signature.decode("latin-1", errors="replace"), "signature_valid": signature.startswith(b"%PDF-")})
    try:
        with fitz.open(path) as doc:
            measured["page_count"] = int(doc.page_count)
            measured["needs_password"] = bool(doc.needs_pass)
            if doc.page_count != 1 or doc.needs_pass:
                raise ValueError(f"expected one unencrypted page, got pages={doc.page_count}, password={bool(doc.needs_pass)}")
            page = doc[0]
            rect = page.rect
            measured.update({"page_width_pt": finite_number(rect.width), "page_height_pt": finite_number(rect.height),
                             "physical_width_mm": finite_number(rect.width * MM_PER_POINT),
                             "physical_height_mm": finite_number(rect.height * MM_PER_POINT), "decode_ok": True})
            drawings = page.get_drawings()
            text_dict = page.get_text("dict")
            spans = [span for block in text_dict.get("blocks", []) if block.get("type") == 0
                     for line in block.get("lines", []) for span in line.get("spans", [])]
            text_characters = sum(len(span.get("text", "")) for span in spans)
            font_sizes = sorted({finite_number(span.get("size", 0)) for span in spans if float(span.get("size", 0)) > 0})
            fonts = []
            seen = set()
            for item in page.get_fonts(full=True):
                key = tuple(str(value) for value in item[:6])
                if key not in seen:
                    seen.add(key)
                    fonts.append(_font_record(doc, item))
            images = page.get_images(full=True)
            content = page.read_contents()
            measured.update({
                "drawing_count": len(drawings), "text_span_count": len(spans), "text_character_count": text_characters,
                "text_font_sizes_pt": font_sizes, "font_resources": fonts,
                "image_count": len(images), "content_stream_bytes": len(content),
                "has_vector_content": bool(drawings or text_characters),
                "has_content": bool(drawings or text_characters or images),
            })
            widths = sorted({finite_number(item.get("width")) for item in drawings
                             if item.get("width") is not None and float(item.get("width")) > 0.005})
            measured["drawing_line_widths_pt"] = widths
            measured["minimum_drawing_line_width_pt"] = widths[0] if widths else None
            opacity_values = [1.0]
            for item in drawings:
                for key in ("fill_opacity", "stroke_opacity"):
                    value = item.get(key)
                    if value is not None and math.isfinite(float(value)):
                        opacity_values.append(float(value))
            measured["drawing_opacity_min"] = finite_number(min(opacity_values))
            image_components = []
            for info in page.get_image_info(xrefs=True):
                bbox = info.get("bbox", (0, 0, 0, 0))
                width_in = (float(bbox[2]) - float(bbox[0])) / 72.0
                height_in = (float(bbox[3]) - float(bbox[1])) / 72.0
                image_components.append({"xref": int(info.get("xref", 0)), "native_width_px": int(info.get("width", 0)),
                                         "native_height_px": int(info.get("height", 0)),
                                         "displayed_width_in": finite_number(width_in), "displayed_height_in": finite_number(height_in),
                                         "effective_dpi_x": finite_number(info.get("width", 0) / width_in) if width_in > 0 else None,
                                         "effective_dpi_y": finite_number(info.get("height", 0) / height_in) if height_in > 0 else None})
            measured["raster_components"] = image_components
            measured["color_evidence"] = _pdf_color_evidence(page, drawings, spans, doc)
            measured["base_color_mode"] = measured["color_evidence"]["base_color_mode"]
            # Rendering the actual PDF is mandatory; vector pages are never assigned a DPI.
            pix = page.get_pixmap(matrix=fitz.Matrix(96 / 72, 96 / 72), alpha=True)
            rgba = Image.frombytes("RGBA", (pix.width, pix.height), pix.samples)
            measured["render_preview_pixels"] = [int(pix.width), int(pix.height)]
            measured["render_dpi_preview_only"] = 96
            measured["vector_dpi"] = None
            measured["alpha_evidence"] = pixel_evidence(rgba)
            # Edge/layout evidence uses an explicit white composite so that antialiased page boundaries
            # are not mistaken for clipped content; the uncomposited alpha evidence is retained above.
            white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            composited = Image.alpha_composite(white, rgba)
            measured["pixel_evidence"] = pixel_evidence(composited, edge_inset_px=2)
            if preview_path is not None:
                rgba.save(preview_path, format="PNG")
                measured["preview_file"] = Path(preview_path).name
            measured["render"] = {"status": "rendered_with_pymupdf", "pass": bool(measured["has_content"] and measured["pixel_evidence"]["nonempty_content"]),
                                  "engine": f"PyMuPDF {fitz.VersionBind}", "preview_dpi": 96,
                                  "note": "actual page render; preview DPI is not a vector-page DPI"}
            measured["readable"] = bool(measured["signature_valid"] and measured["decode_ok"] and measured["has_content"])
    except Exception as exc:
        measured["errors"].append(f"PyMuPDF PDF inspection failed: {type(exc).__name__}: {exc}")
        measured["readable"] = False
        measured["render"] = {"status": "fail", "pass": False, "errors": measured["errors"]}
    return measured


def find_ghostscript():
    configured = os.environ.get("GHOSTSCRIPT")
    candidates = [configured] if configured else []
    candidates += ["gswin64c", "gswin32c", "gs"]
    for candidate in candidates:
        if not candidate:
            continue
        found = shutil.which(candidate)
        if found:
            return found
        if Path(candidate).is_file():
            return str(Path(candidate))
    for root in (Path(os.environ.get("ProgramFiles", "C:/Program Files")), Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)"))):
        try:
            matches = sorted(root.glob("gs/*/bin/gswin*c.exe"), reverse=True)
            if matches:
                return str(matches[0])
        except OSError:
            pass
    return None


def _eps_uncommented(text):
    lines = []
    in_hex = False
    for line in text.splitlines():
        if re.fullmatch(r"\s*[0-9A-Fa-f\s]{80,}\s*", line):
            continue
        if not line.lstrip().startswith("%"):
            lines.append(line)
    return "\n".join(lines)


def inspect_eps(path, preview_path=None, ghostscript=None):
    measured = {"container": "eps", "decode_ok": False, "errors": []}
    raw = Path(path).read_bytes()
    text = raw.decode("latin-1", errors="replace")
    first_line = text.splitlines()[0].strip() if text.splitlines() else ""
    header = re.match(r"%!PS-Adobe-\d+(?:\.\d+)?\s+EPSF-\d+(?:\.\d+)?", first_line)
    bbox_match = re.search(r"^%%BoundingBox:\s*(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)", text, re.M)
    hires_match = re.search(r"^%%HiResBoundingBox:\s*(-?[\d.eE+-]+)\s+(-?[\d.eE+-]+)\s+(-?[\d.eE+-]+)\s+(-?[\d.eE+-]+)", text, re.M)
    chosen = hires_match or bbox_match
    bbox = [float(value) for value in chosen.groups()] if chosen else None
    content = _eps_uncommented(text)
    body_source = re.split(r"^%%EndProlog\s*$", text, maxsplit=1, flags=re.M)[-1]
    body = _eps_uncommented(body_source)
    operators = {name: len(re.findall(pattern, body, re.M)) for name, pattern in {
        "moveto": r"\bmoveto\b", "lineto": r"\blineto\b", "curveto": r"\bcurveto\b",
        "stroke": r"\bstroke\b", "fill": r"\bfill\b", "show": r"\bshow\b", "glyphshow": r"\bglyphshow\b",
        "image": r"\b(?:colorimage|imagemask|image)\b", "setlinewidth": r"\bsetlinewidth\b"}.items()}
    dsc_font_lines = sorted(set(re.findall(r"^%%(?:DocumentNeededResources|DocumentSuppliedResources|IncludeResource):\s*font\s+([^\r\n%]+)", text, re.M)))
    resource_names = {name.strip() for line in dsc_font_lines for name in line.split() if name.strip()}
    resource_names.update(re.findall(r"/([A-Za-z][\w+.-]*)\s+findfont\b", content))
    resource_names.update(re.findall(r"/FontName\s*/([^\s/]+)\s+def\b", content))
    inline_fonts = {}
    for match in re.finditer(r"/FontName\s*/([^\s/]+)\s+def\b", content):
        name = match.group(1)
        nearby = content[max(0, match.start() - 2500):match.end() + 2500]
        candidates = list(re.finditer(r"/FontType\s+(\d+)\s+def\b", nearby))
        type_match = min(candidates, key=lambda item: abs(item.start() - (match.start() - max(0, match.start() - 2500)))) if candidates else None
        if not type_match:
            continue
        font_type = int(type_match.group(1))
        has_program = bool(re.search(r"/(?:CharStrings|CharProcs|sfnts|FontMatrix)\b", nearby))
        inline_fonts[name] = {
            "basefont": name, "type": f"Type{font_type}", "resolved_type": "TrueType" if font_type == 42 else f"Type{font_type}",
            "embedded": has_program,
            "embedded_basis": "inline /FontName and /FontType with actual font dictionary/program tokens" if has_program else "font dictionary found without a confirmed embedded program",
        }
    font_resources = []
    for name in sorted(resource_names):
        font_resources.append(inline_fonts.get(name, {"basefont": name, "type": None, "resolved_type": None,
                                                       "embedded": False, "embedded_basis": "DSC/findfont resource name only; no inline font program found"}))
    measured["font_resource_names"] = sorted(resource_names)
    # Matplotlib emits selectfont; scalefont covers other reasonable EPS writers.
    font_sizes = sorted({finite_number(value) for value in re.findall(r"([0-9]*\.?[0-9]+)\s+(?:scalefont|selectfont)\b", body) if float(value) > 0})
    line_widths = sorted({finite_number(value) for value in re.findall(r"([0-9]*\.?[0-9]+)\s+setlinewidth\b", body) if float(value) > 0.005})
    showpage = bool(re.search(r"\bshowpage\b", body))
    eof_marker = "%%EOF" in text
    has_paths = any(operators[name] for name in ("stroke", "fill", "show", "glyphshow"))
    measured.update({
        "header": first_line, "header_valid": bool(header), "bounding_box_pt": bbox,
        "bounding_box_kind": "HiResBoundingBox" if hires_match else "BoundingBox" if bbox_match else None,
        "showpage": showpage, "eof_marker": eof_marker, "content_uncommented_bytes": len(body.encode("latin-1", errors="replace")),
        "effective_content_basis": "operators after %%EndProlog; inline font/resource definitions are not mistaken for visible page content",
        "operators": operators, "font_resources": font_resources, "font_resources_detail": font_resources,
        "text_font_sizes_pt": font_sizes, "drawing_line_widths_pt": line_widths,
        "minimum_drawing_line_width_pt": line_widths[0] if line_widths else None,
        "has_vector_content": has_paths, "has_raster_syntax": operators["image"] > 0,
        "has_content": has_paths or operators["image"] > 0,
    })
    if bbox:
        measured.update({"page_width_pt": finite_number(bbox[2] - bbox[0]), "page_height_pt": finite_number(bbox[3] - bbox[1]),
                         "physical_width_mm": finite_number((bbox[2] - bbox[0]) * MM_PER_POINT),
                         "physical_height_mm": finite_number((bbox[3] - bbox[1]) * MM_PER_POINT)})
    rgb_colors = [tuple(float(item) for item in match) for match in re.findall(r"([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+setrgbcolor\b", body)]
    non_gray = [color for color in rgb_colors if max(color) - min(color) > 1e-5]
    measured["color_evidence"] = {"setrgbcolor_count": len(rgb_colors), "non_gray_colors": len(non_gray),
                                  "base_color_mode": "RGB" if non_gray else "grayscale" if rgb_colors else "not_determined",
                                  "method": "parsed actual setrgbcolor operands; no DeviceCMYK claim"}
    measured["base_color_mode"] = measured["color_evidence"]["base_color_mode"]
    measured["decode_ok"] = bool(header and bbox and (eof_marker or showpage))
    measured["readable"] = bool(measured["decode_ok"] and measured["has_content"])
    gs = find_ghostscript() if ghostscript is None else ghostscript
    measured["ghostscript_path"] = gs
    if not gs:
        measured["render"] = {"status": "limitation", "pass": False,
                              "limitation": "Ghostscript executable not found; EPS syntax/resources were parsed but no EPS render is claimed"}
        if preview_path is not None:
            measured["preview_file"] = None
    else:
        temporary = None
        try:
            if preview_path is None:
                temporary = tempfile.TemporaryDirectory(prefix="eps_verify_")
                preview_path = Path(temporary.name) / "preview.png"
            command = [gs, "-dSAFER", "-dBATCH", "-dNOPAUSE", "-sDEVICE=pngalpha", "-r96", "-dEPSCrop",
                       f"-sOutputFile={Path(preview_path)}", str(Path(path))]
            completed = subprocess.run(command, capture_output=True, text=True, timeout=90)
            render_errors = (completed.stdout + "\n" + completed.stderr).strip()[-4000:]
            if completed.returncode == 0 and Path(preview_path).is_file():
                with Image.open(preview_path) as rendered:
                    rendered.load()
                    rgba = rendered.convert("RGBA")
                measured["pixel_evidence"] = pixel_evidence(rgba)
                measured["render"] = {"status": "rendered_with_ghostscript", "pass": bool(measured["pixel_evidence"]["nonempty_content"]),
                                      "returncode": completed.returncode, "engine_output": render_errors, "preview_dpi": 96,
                                      "preview_file": Path(preview_path).name if temporary is None else None}
            else:
                measured["render"] = {"status": "fail", "pass": False, "returncode": completed.returncode,
                                      "engine_output": render_errors, "limitation": "Ghostscript did not produce a readable preview"}
        except Exception as exc:
            measured["render"] = {"status": "fail", "pass": False, "error": f"{type(exc).__name__}: {exc}"}
        finally:
            if temporary is not None:
                temporary.cleanup()
    return measured


def inspect_artifact(path, output_format, preview_path=None, ghostscript=None):
    if output_format == "tiff":
        return inspect_tiff(path, preview_path)
    if output_format == "pdf":
        return inspect_pdf(path, preview_path)
    if output_format == "eps":
        return inspect_eps(path, preview_path, ghostscript)
    raise ValueError(f"unsupported output format {output_format!r}")

#!/usr/bin/env python3
"""Reopen exported artwork and measure properties from the actual bytes.

No function in this module accepts a claimed DPI, mode, font, or page size from
matplotlib as a substitute for file inspection. Preview generation is optional.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import zlib
from pathlib import Path

# Keep import-time startup independent of PyMuPDF.  The environment switch is
# deliberately test-only: it forces the same fallback used when the import fails.
fitz = None
FITZ_IMPORT_ERROR = None
if os.environ.get("ARTWORK_DISABLE_PYMUPDF") == "1":
    FITZ_IMPORT_ERROR = "disabled by ARTWORK_DISABLE_PYMUPDF=1"
else:
    try:
        import pymupdf as fitz
    except Exception as exc:
        FITZ_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"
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


POPPLER_TOOL_NAMES = ("pdfinfo", "pdffonts", "pdfimages", "pdftotext", "pdftoppm")
PDF_NUMBER = rb"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
PDF_NUMBER_TEXT = PDF_NUMBER.decode("ascii")


class PopplerCommandError(RuntimeError):
    """An actual Poppler invocation or parse could not support a measurement."""


def _poppler_tools():
    # No installation path is assumed: PATH/shutil.which is the sole discovery rule.
    return {name: shutil.which(name) for name in POPPLER_TOOL_NAMES}


def _poppler_command_records(tools):
    return {
        name: {
            "discovered_by": "shutil.which",
            "available": path is not None,
            "executable": Path(path).name if path else None,
            "resolved_path": path,
            "status": "not_run" if path else "unavailable",
            "returncode": None,
            "executions": [],
            "limitation": None if path else f"{name} executable not found on PATH",
        }
        for name, path in tools.items()
    }


def _command_text(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _run_poppler(name, executable, arguments, records, input_path=None, render_prefix=None, timeout=90):
    """Execute one real command, retain deterministic evidence, and raise on failure."""
    actual = [executable] + [str(item) for item in arguments]
    display_arguments = []
    for item in actual[1:]:
        if input_path is not None and os.path.normcase(os.path.abspath(item)) == os.path.normcase(os.path.abspath(str(input_path))):
            display_arguments.append("<input.pdf>")
        elif render_prefix is not None and os.path.normcase(os.path.abspath(item)) == os.path.normcase(os.path.abspath(str(render_prefix))):
            display_arguments.append("<render-prefix>")
        else:
            display_arguments.append(item)
    record = {"arguments": display_arguments, "status": "started", "returncode": None}
    records[name]["executions"].append(record)
    records[name]["status"] = "started"
    try:
        completed = subprocess.run(actual, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        record.update({"status": "timeout", "error": f"command exceeded {timeout} seconds"})
        records[name]["status"] = "timeout"
        raise PopplerCommandError(f"{name} timed out after {timeout} seconds") from exc
    except OSError as exc:
        record.update({"status": "error", "error": f"{type(exc).__name__}: {exc}"})
        records[name]["status"] = "error"
        raise PopplerCommandError(f"{name} could not be executed: {exc}") from exc
    stdout = completed.stdout or b""
    stderr = completed.stderr or b""
    record.update({
        "status": "completed" if completed.returncode == 0 else "error",
        "returncode": int(completed.returncode),
        "stdout_bytes": len(stdout), "stderr_bytes": len(stderr),
        "stdout_sha256": hashlib.sha256(stdout).hexdigest(),
        "stderr_sha256": hashlib.sha256(stderr).hexdigest(),
    })
    records[name]["status"] = record["status"]
    records[name]["returncode"] = int(completed.returncode)
    if completed.returncode != 0:
        output = (_command_text(stdout) + "\n" + _command_text(stderr)).strip()[-4000:]
        record["error_output_tail"] = output
        raise PopplerCommandError(f"{name} returned {completed.returncode}: {output or 'no diagnostic output'}")
    return _command_text(stdout), _command_text(stderr)


def _parse_pdfinfo(text):
    fields = {}
    for line in text.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            fields[key.strip().lower()] = value.strip()
    try:
        page_count = int(fields["pages"])
    except (KeyError, ValueError) as exc:
        raise PopplerCommandError("pdfinfo output has no parseable Pages integer") from exc
    encrypted_text = fields.get("encrypted", "")
    if not encrypted_text:
        raise PopplerCommandError("pdfinfo output has no Encrypted field")
    needs_password = encrypted_text.lower().startswith("yes")
    size_pattern = rf"(?mi)^\s*Page(?:\s+1)?\s+size:\s*({PDF_NUMBER_TEXT})\s+x\s+({PDF_NUMBER_TEXT})\s+pts\b"
    size_match = re.search(size_pattern, text)
    if not size_match:
        raise PopplerCommandError("pdfinfo -box output has no parseable first-page point size")
    width, height = float(size_match.group(1)), float(size_match.group(2))
    if not math.isfinite(width) or not math.isfinite(height) or width <= 0 or height <= 0:
        raise PopplerCommandError("pdfinfo reported a non-positive or non-finite page size")
    return {
        "page_count": page_count, "needs_password": needs_password,
        "page_width_pt": finite_number(width), "page_height_pt": finite_number(height),
        "physical_width_mm": finite_number(width * MM_PER_POINT),
        "physical_height_mm": finite_number(height * MM_PER_POINT),
        "page_size_measurement_basis": "pdfinfo -f 1 -l 1 -box first-page size in actual PDF points",
        "pdf_version_from_pdfinfo": fields.get("pdf version"),
    }


def _poppler_font_type(raw_type):
    normalized = re.sub(r"\s+", " ", raw_type.strip())
    lower = normalized.lower()
    if "truetype" in lower:
        return "TrueType"
    if lower.startswith("type 3") or lower.startswith("type3"):
        return "Type3"
    if lower.startswith("type 1") or lower.startswith("type1"):
        return "Type1"
    return normalized or None


def _parse_pdffonts(text):
    lines = text.splitlines()
    try:
        separator = next(index for index, line in enumerate(lines)
                         if line.strip().startswith("----") and "name" in lines[max(0, index - 1)].lower())
    except (StopIteration, IndexError) as exc:
        raise PopplerCommandError("pdffonts output header/separator was not recognized") from exc
    # This end-anchored form accommodates multi-word types, including
    # 'CID TrueType', 'Type 1C (CID)', and both old/new spacing conventions.
    row_pattern = re.compile(
        r"^(?P<name>\S+)\s{2,}(?P<type>.*?)\s{2,}(?P<encoding>\S+)\s+"
        r"(?P<emb>yes|no)\s+(?P<sub>yes|no)\s+(?P<uni>yes|no)\s+"
        r"(?P<object>\d+)\s+(?P<generation>\d+)\s*$", re.I)
    resources = []
    for line in lines[separator + 1:]:
        if not line.strip():
            continue
        match = row_pattern.match(line)
        if not match:
            raise PopplerCommandError(f"pdffonts resource row was not parsed safely: {line!r}")
        raw_type = match.group("type").strip()
        embedded = match.group("emb").lower() == "yes"
        resources.append({
            "xref": int(match.group("object")), "generation": int(match.group("generation")),
            "type": raw_type, "resolved_type": _poppler_font_type(raw_type),
            "basefont": match.group("name"), "encoding": match.group("encoding"),
            "embedded": embedded, "subset": match.group("sub").lower() == "yes",
            "unicode_mapping": match.group("uni").lower() == "yes",
            "embedded_basis": f"actual pdffonts emb={match.group('emb').lower()} flag for this PDF font resource",
        })
    return resources


def _pdfimages_float(value):
    try:
        number = float(value)
    except ValueError:
        return None
    return finite_number(number) if math.isfinite(number) else None


def _parse_pdfimages(text):
    lines = text.splitlines()
    try:
        separator = next(index for index, line in enumerate(lines)
                         if line.strip().startswith("----") and "page" in lines[max(0, index - 1)].lower())
    except (StopIteration, IndexError) as exc:
        raise PopplerCommandError("pdfimages -list output header/separator was not recognized") from exc
    components = []
    for line in lines[separator + 1:]:
        if not line.strip():
            continue
        parts = line.split()
        if len(parts) < 16:
            raise PopplerCommandError(f"pdfimages -list resource row was not parsed safely: {line!r}")
        try:
            native_width, native_height = int(parts[3]), int(parts[4])
            x_dpi = _pdfimages_float(parts[12])
            y_dpi = _pdfimages_float(parts[13])
            record = {
                "page": int(parts[0]), "image_number": int(parts[1]), "image_type": parts[2],
                "native_width_px": native_width, "native_height_px": native_height,
                "color_space": parts[5], "color_components": int(parts[6]), "bits_per_component": int(parts[7]),
                "encoding": parts[8], "interpolated": parts[9].lower() == "yes",
                "xref": int(parts[10]), "generation": int(parts[11]),
                "effective_dpi_x": x_dpi, "effective_dpi_y": y_dpi,
                "displayed_width_in": finite_number(native_width / x_dpi) if x_dpi and x_dpi > 0 else None,
                "displayed_height_in": finite_number(native_height / y_dpi) if y_dpi and y_dpi > 0 else None,
                "encoded_size_from_pdfimages": parts[14], "compression_ratio_from_pdfimages": parts[15],
                "measurement_basis": "actual pdfimages -list native pixels and displayed-effective x/y PPI",
            }
        except (ValueError, IndexError) as exc:
            raise PopplerCommandError(f"pdfimages -list numeric fields were not parsed safely: {line!r}") from exc
        if native_width < 0 or native_height < 0:
            raise PopplerCommandError("pdfimages reported negative native image dimensions")
        components.append(record)
    return components


def _pdf_indirect_objects(raw):
    """Read traditional indirect objects; compressed object streams are an explicit limitation."""
    objects = {}
    for match in re.finditer(rb"(?m)(?<![\d.])(\d+)\s+(\d+)\s+obj\b", raw):
        end = raw.find(b"endobj", match.end())
        if end < 0:
            raise ValueError("unterminated indirect object in PDF byte parser")
        objects[(int(match.group(1)), int(match.group(2)))] = raw[match.end():end]
    if not objects:
        raise ValueError("no traditional indirect objects found; compressed/cross-reference-only PDFs need PyMuPDF")
    return objects


def _pdf_run_length_decode(data):
    result = bytearray()
    index = 0
    while index < len(data):
        length = data[index]
        index += 1
        if length == 128:
            break
        if length <= 127:
            count = length + 1
            result.extend(data[index:index + count])
            index += count
        else:
            if index >= len(data):
                raise ValueError("invalid PDF RunLengthDecode stream")
            result.extend(data[index:index + 1] * (257 - length))
            index += 1
    return bytes(result)


def _decode_pdf_stream(objects, key):
    body = objects[key]
    marker = re.search(rb"\bstream(?:\r\n|\n|\r)", body)
    if not marker:
        raise ValueError(f"indirect object {key[0]} has no stream")
    dictionary = body[:marker.start()]
    data_start = marker.end()
    direct_length = None
    indirect_length = re.search(rb"/Length\s+(\d+)\s+(\d+)\s+R\b", dictionary)
    if indirect_length:
        length_key = (int(indirect_length.group(1)), int(indirect_length.group(2)))
        length_body = objects.get(length_key)
        if length_body is None or not re.fullmatch(rb"\s*\d+\s*", length_body):
            raise ValueError("indirect PDF stream /Length could not be resolved")
        direct_length = int(length_body.strip())
    else:
        length_match = re.search(rb"/Length\s+(\d+)\b", dictionary)
        if length_match:
            direct_length = int(length_match.group(1))
    if direct_length is not None and data_start + direct_length <= len(body):
        encoded = body[data_start:data_start + direct_length]
    else:
        end = body.find(b"endstream", data_start)
        if end < 0:
            raise ValueError(f"unterminated stream in indirect object {key[0]}")
        encoded = body[data_start:end]
        encoded = re.sub(rb"(?:\r\n|\n|\r)$", b"", encoded)
    filter_match = re.search(rb"/Filter\s*(\[[^\]]*\]|/[A-Za-z0-9]+)", dictionary, re.S)
    filters = [item.decode("ascii") for item in re.findall(rb"/([A-Za-z0-9]+)", filter_match.group(1))] if filter_match else []
    parameters_match = re.search(rb"/DecodeParms\s*([^/\s<>\[\]]+|\[[^\]]*\]|<<.*?>>)", dictionary, re.S)
    if parameters_match and parameters_match.group(1).strip() not in {b"null", b"[ null ]", b"[null]"}:
        raise ValueError("PDF content stream DecodeParms/predictors are not supported by the standard-library fallback")
    decoded = encoded
    for filter_name in filters:
        try:
            if filter_name in {"FlateDecode", "Fl"}:
                decoded = zlib.decompress(decoded)
            elif filter_name in {"ASCIIHexDecode", "AHx"}:
                compact = b"".join(decoded.split()).split(b">", 1)[0]
                if len(compact) % 2:
                    compact += b"0"
                decoded = binascii.unhexlify(compact)
            elif filter_name in {"ASCII85Decode", "A85"}:
                compact = b"".join(decoded.split())
                if compact.startswith(b"<~"):
                    decoded = base64.a85decode(compact, adobe=True)
                elif compact.endswith(b"~>"):
                    decoded = base64.a85decode(b"<~" + compact, adobe=True)
                else:
                    decoded = base64.a85decode(compact, adobe=False)
            elif filter_name in {"RunLengthDecode", "RL"}:
                decoded = _pdf_run_length_decode(decoded)
            else:
                raise ValueError(f"unsupported PDF content stream filter {filter_name}")
        except (zlib.error, ValueError, binascii.Error) as exc:
            raise ValueError(f"could not decode PDF content stream filter {filter_name}: {exc}") from exc
    return decoded, {
        "xref": key[0], "generation": key[1], "filters": filters,
        "encoded_bytes": len(encoded), "decoded_bytes": len(decoded),
        "decoded_sha256": hashlib.sha256(decoded).hexdigest(),
    }


def _pdf_page_content(raw, objects):
    pages = [key for key, body in objects.items() if re.search(rb"/Type\s*/Page(?![A-Za-z])", body)]
    if len(pages) != 1:
        raise ValueError(f"standard-library fallback expected exactly one traditional /Page object, found {len(pages)}")
    page_body = objects[pages[0]]
    contents_match = re.search(rb"/Contents\s*(\[[^\]]*\]|\d+\s+\d+\s+R)", page_body, re.S)
    pending = []
    if contents_match:
        pending = [(int(number), int(generation)) for number, generation in
                   re.findall(rb"(\d+)\s+(\d+)\s+R\b", contents_match.group(1))]
    decoded_streams, stream_details = [], []
    visited = set()
    while pending:
        key = pending.pop(0)
        if key in visited:
            continue
        visited.add(key)
        if len(visited) > 64 or key not in objects:
            raise ValueError("PDF /Contents references are missing, cyclic, or unreasonably deep")
        if re.search(rb"\bstream(?:\r\n|\n|\r)", objects[key]):
            decoded, details = _decode_pdf_stream(objects, key)
            decoded_streams.append(decoded)
            stream_details.append(details)
        else:
            pending.extend((int(number), int(generation)) for number, generation in
                           re.findall(rb"(\d+)\s+(\d+)\s+R\b", objects[key]))
    content = b"\n".join(decoded_streams)
    return content, stream_details, {
        "page_object_xref": pages[0][0], "traditional_indirect_object_count": len(objects),
        "content_reference_count": len(visited),
        "supported_filters": ["FlateDecode", "ASCII85Decode", "ASCIIHexDecode", "RunLengthDecode", "unfiltered"],
        "limitation": "traditional indirect /Page and /Contents objects only; object streams, LZW content streams and DecodeParms predictors remain unsupported",
    }


def _mask_pdf_strings_and_comments(content):
    """Blank string/comment payloads without altering actual PDF operators."""
    masked = bytearray(content)
    index = 0
    while index < len(content):
        token = content[index]
        if token == 37:  # % comment
            end = index
            while end < len(content) and content[end] not in {10, 13}:
                masked[end] = 32
                end += 1
            index = end
            continue
        if token == 40:  # nested literal string
            depth, cursor, escaped = 1, index + 1, False
            masked[index] = 32
            while cursor < len(content) and depth:
                value = content[cursor]
                if value not in {10, 13}:
                    masked[cursor] = 32
                if escaped:
                    escaped = False
                elif value == 92:
                    escaped = True
                elif value == 40:
                    depth += 1
                elif value == 41:
                    depth -= 1
                cursor += 1
            index = cursor
            continue
        if token == 60 and index + 1 < len(content) and content[index + 1] != 60:  # hex string, not dictionary
            end = content.find(b">", index + 1)
            if end >= 0:
                payload = content[index + 1:end]
                if re.fullmatch(rb"[0-9A-Fa-f\s]*", payload):
                    for cursor in range(index, end + 1):
                        if content[cursor] not in {10, 13}:
                            masked[cursor] = 32
                    index = end + 1
                    continue
        index += 1
    text = masked.decode("latin-1")
    inline_images = len(re.findall(r"(?<![A-Za-z0-9])BI(?![A-Za-z0-9])", text))
    if inline_images:
        text = re.sub(r"(?s)(?<![A-Za-z0-9])BI(?![A-Za-z0-9]).*?(?<![A-Za-z0-9])EI(?![A-Za-z0-9])", " ", text)
    return text, inline_images


def _pdf_content_metrics(content, text_characters, image_components):
    syntax, inline_images = _mask_pdf_strings_and_comments(content)
    number = PDF_NUMBER_TEXT
    widths = sorted({finite_number(value) for value in re.findall(rf"({number})\s+w(?![A-Za-z0-9])", syntax)
                     if float(value) > 0.005})
    font_sizes = sorted({finite_number(value) for value in re.findall(rf"/[^\s/]+\s+({number})\s+Tf(?![A-Za-z0-9])", syntax)
                         if float(value) > 0})
    paint_matches = re.findall(r"(?<![A-Za-z0-9*])(?:S|s|F|f\*?|B\*?|b\*?)(?![A-Za-z0-9*])", syntax)
    text_shows = len(re.findall(r"\b(?:Tj|TJ)\b|(?<!\S)'(?!\S)|(?<!\S)\"(?!\S)", syntax))
    path_construction = {name: len(re.findall(pattern, syntax)) for name, pattern in {
        "moveto": r"\bm\b", "lineto": r"\bl\b", "curveto": r"\b[cvy]\b", "closepath": r"\bh\b", "rectangle": r"\bre\b",
    }.items()}
    xobject_draws = len(re.findall(r"/[^\s/]+\s+Do(?![A-Za-z0-9])", syntax))
    image_count = sum(item.get("image_type") in {"image", "stencil"} for item in image_components)
    rgb_colors, gray_colors, cmyk_colors = [], [], []
    for match in re.finditer(rf"({number})\s+({number})\s+({number})\s+(rg|RG)(?![A-Za-z0-9])", syntax):
        color = tuple(float(match.group(index)) for index in (1, 2, 3))
        if all(math.isfinite(value) for value in color):
            rgb_colors.append(color)
    for match in re.finditer(rf"({number})\s+(g|G)(?![A-Za-z0-9])", syntax):
        value = float(match.group(1))
        if math.isfinite(value):
            gray_colors.append((value, value, value))
    for match in re.finditer(rf"({number})\s+({number})\s+({number})\s+({number})\s+(k|K)(?![A-Za-z0-9])", syntax):
        color = tuple(float(match.group(index)) for index in (1, 2, 3, 4))
        if all(math.isfinite(value) for value in color):
            cmyk_colors.append(color)
    unknown_color_operators = len(re.findall(r"(?<![A-Za-z0-9])(?:scn?|SCN?)(?![A-Za-z0-9])", syntax))
    non_gray = [color for color in rgb_colors if max(color) - min(color) > 0.002]
    image_spaces = sorted({str(item.get("color_space")) for item in image_components if item.get("color_space")})
    cmyk_spaces = [space for space in image_spaces if "cmyk" in space.lower()]
    ambiguous_spaces = [space for space in image_spaces if space.lower() not in {"gray", "grey", "cmyk", "devicegray", "devicecmyk"}]
    raster_color_evidence = [{
        "xref": item.get("xref"), "image_number": item.get("image_number"),
        "color_space": item.get("color_space"), "pixel_decoding_performed": False,
        "pixel_channel_equality": "not_determined" if str(item.get("color_space", "")).lower() not in {"gray", "grey", "devicegray"} else "gray_by_actual_color_space",
        "basis": "pdfimages -list color space and native dimensions; no pixel-channel claim",
    } for item in image_components]
    raster_limitations = []
    if ambiguous_spaces:
        raster_limitations.append("RGB/ICC/Lab/indexed raster color-space labels do not prove whether decoded pixels are gray or non-gray; pdfimages -list does not decode pixel channel equality")
    if unknown_color_operators:
        raster_limitations.append("sc/scn/SC/SCN operands require color-space resource resolution and were not assigned an invented RGB/gray value")
    if cmyk_colors or cmyk_spaces:
        base_color = "CMYK"
    elif non_gray:
        base_color = "RGB"
    elif ambiguous_spaces or unknown_color_operators:
        base_color = "not_determined"
    elif rgb_colors or gray_colors or image_spaces:
        base_color = "grayscale"
    else:
        base_color = "not_determined"
    color_evidence = {
        "sampled_vector_and_text_color_count": len(rgb_colors) + len(gray_colors) + len(cmyk_colors),
        "non_gray_vector_or_text_colors": len(non_gray),
        "gray_operator_color_count": len(gray_colors), "cmyk_operator_color_count": len(cmyk_colors),
        "unresolved_generic_color_operator_count": unknown_color_operators,
        "image_color_spaces": image_spaces, "raster_color_evidence": raster_color_evidence,
        "base_color_mode": base_color, "channel_equality_tolerance": 0.002,
        "method": "actual PDF content-stream rg/RG/g/G/k/K operators plus pdfimages -list native color spaces; unresolved raster pixels or generic color operators never become an RGB/gray pass",
        "limitations": raster_limitations,
    }
    metrics = {
        "drawing_count": len(paint_matches), "text_character_count": int(text_characters),
        "text_show_operator_count": text_shows, "text_font_sizes_pt": font_sizes,
        "content_stream_bytes": len(content), "inline_image_count": inline_images,
        "has_vector_content": bool(paint_matches or text_characters),
        "has_content": bool(paint_matches or text_characters or image_count or inline_images),
        "image_count": image_count, "raster_components": image_components,
        "drawing_line_widths_pt": widths, "minimum_drawing_line_width_pt": widths[0] if widths else None,
        "operators": {
            **path_construction, "path_paint": len(paint_matches), "text_show": text_shows,
            "xobject_invoke": xobject_draws, "setlinewidth": len(re.findall(rf"{number}\s+w(?![A-Za-z0-9])", syntax)),
            "font_selection": len(re.findall(rf"/[^\s/]+\s+{number}\s+Tf(?![A-Za-z0-9])", syntax)),
            "rgb_color_set": len(rgb_colors), "gray_color_set": len(gray_colors), "cmyk_color_set": len(cmyk_colors),
        },
        "vector_evidence_basis": "actual decompressed path-painting and/or pdftotext text evidence; non-empty rendering is not used as vector proof",
        "base_color_mode": base_color, "color_evidence": color_evidence,
    }
    return metrics


def _pdf_opacity_evidence(content, objects):
    syntax, _ = _mask_pdf_strings_and_comments(content)
    invoked_names = sorted(set(re.findall(r"/([^\s/]+)\s+gs(?![A-Za-z0-9])", syntax)))
    graphics_states = {key: body for key, body in objects.items() if re.search(rb"/Type\s*/ExtGState\b", body)}
    states, values, unresolved = [], [1.0], []
    for name in invoked_names:
        encoded_name = re.escape(name.encode("latin-1"))
        reference_pattern = rb"/" + encoded_name + rb"\s+(\d+)\s+(\d+)\s+R\b"
        inline_pattern = rb"/" + encoded_name + rb"\s*<<(.*?)>>"
        resolved_bodies = []
        for owner_key, owner_body in objects.items():
            for match in re.finditer(reference_pattern, owner_body):
                key = (int(match.group(1)), int(match.group(2)))
                if key in graphics_states and not any(item[0] == key for item in resolved_bodies):
                    resolved_bodies.append((key, graphics_states[key], False))
            # Matplotlib stores an /ExtGState resource dictionary inline. Parse
            # only the exact invoked name; unrelated resources are not evidence.
            for match in re.finditer(inline_pattern, owner_body, re.S):
                state_body = match.group(1)
                if re.search(rb"/Type\s*/ExtGState\b", state_body):
                    location = (owner_key, match.start())
                    if not any(item[0] == location for item in resolved_bodies):
                        resolved_bodies.append((location, state_body, True))
        if not resolved_bodies:
            unresolved.append(name)
            states.append({"resource_name": name, "resolved": False})
            continue
        for key, body, inline in resolved_bodies:
            state = {"resource_name": name, "xref": key[0][0] if inline else key[0], "resolved": True,
                     "dictionary_storage": "inline" if inline else "indirect",
                     "inline_resource_byte_offset": key[1] if inline else None}
            for operator in ("ca", "CA"):
                match = re.search(rb"/" + operator.encode("ascii") + rb"\s+(" + PDF_NUMBER + rb")(?![A-Za-z0-9])", body)
                if match:
                    value = float(match.group(1))
                    if math.isfinite(value):
                        state[operator] = finite_number(value)
                        values.append(value)
                    else:
                        unresolved.append(name)
                else:
                    state[operator] = 1.0
            if re.search(rb"/SMask\s*(?!/None\b)[/<\w]", body):
                state["soft_mask"] = "present_or_unresolved"
                unresolved.append(name)
            else:
                state["soft_mask"] = "none_found"
            states.append(state)
    return {
        "drawing_opacity_min": finite_number(min(values)) if values else None,
        "drawing_opacity_measurement_complete": not unresolved,
        "opacity_states": states,
        "unresolved_opacity_resources": sorted(set(unresolved)),
        "opacity_basis": "invoked /Name gs resources resolved to actual /ca, /CA and /SMask entries in inline or indirect traditional ExtGState dictionaries",
    }


def _poppler_limitation(measured, message):
    measured.setdefault("limitations", []).append(message)


def inspect_pdf_poppler(path, preview_path=None):
    """Measure a one-page PDF using real Poppler commands and stdlib stream parsing."""
    measured = {
        "container": "pdf", "decode_ok": False, "readable": False, "errors": [],
        "engine": "poppler", "pymupdf_used": False,
        "pymupdf_unavailable_reason": FITZ_IMPORT_ERROR,
    }
    signature = Path(path).read_bytes()[:8]
    measured.update({"signature": signature.decode("latin-1", errors="replace"), "signature_valid": signature.startswith(b"%PDF-")})
    tools = _poppler_tools()
    records = _poppler_command_records(tools)
    measured["poppler_commands"] = records
    missing = [name for name, executable in tools.items() if not executable]
    if missing:
        message = "PyMuPDF unavailable and required Poppler executables were not found via shutil.which: " + ", ".join(missing)
        _poppler_limitation(measured, message)
        _poppler_limitation(measured, "No PDF page/content measurement or render is claimed without the required real command set")
        measured["render"] = {"status": "limitation", "pass": False, "engine": "poppler", "limitation": message}
        measured["errors"].append(message)
        measured["preview_file"] = None
        return measured
    temporary = None
    try:
        if not measured["signature_valid"]:
            raise ValueError("actual file signature is not %PDF-")
        version_stdout, version_stderr = _run_poppler("pdfinfo", tools["pdfinfo"], ["-v"], records)
        version_output = version_stdout + "\n" + version_stderr
        version_match = re.search(r"pdfinfo(?:\.exe)?\s+version\s+([^\s]+)", version_output, re.I)
        measured["poppler_version"] = version_match.group(1) if version_match else "not_determined"
        if not version_match:
            _poppler_limitation(measured, "pdfinfo -v succeeded but its version field was not recognized")
        info_stdout, _ = _run_poppler("pdfinfo", tools["pdfinfo"], ["-f", "1", "-l", "1", "-box", str(path)], records, input_path=path)
        measured.update(_parse_pdfinfo(info_stdout))
        if measured["page_count"] != 1 or measured["needs_password"]:
            raise ValueError(f"expected one unencrypted page, got pages={measured['page_count']}, password={measured['needs_password']}")
        font_stdout, _ = _run_poppler("pdffonts", tools["pdffonts"], ["-f", "1", "-l", "1", str(path)], records, input_path=path)
        measured["font_resources"] = _parse_pdffonts(font_stdout)
        image_stdout, _ = _run_poppler("pdfimages", tools["pdfimages"], ["-f", "1", "-l", "1", "-list", str(path)], records, input_path=path)
        image_components = _parse_pdfimages(image_stdout)
        text_stdout, _ = _run_poppler("pdftotext", tools["pdftotext"], ["-f", "1", "-l", "1", "-enc", "UTF-8", str(path), "-"], records, input_path=path)
        # pdftotext line breaks/page-feed characters are extraction layout, not extra glyphs.
        text_characters = len(text_stdout.replace("\r", "").replace("\n", "").replace("\f", ""))
        raw = Path(path).read_bytes()
        objects = _pdf_indirect_objects(raw)
        content, stream_details, parser_details = _pdf_page_content(raw, objects)
        measured.update(_pdf_content_metrics(content, text_characters, image_components))
        measured["content_streams"] = stream_details
        measured["stdlib_pdf_parser"] = parser_details
        measured.update(_pdf_opacity_evidence(content, objects))
        measured["decode_ok"] = True
        measured["poppler_capabilities"] = {
            "page_and_encryption": "pdfinfo -box", "font_inventory": "pdffonts actual emb/sub/type/encoding fields",
            "native_raster_and_effective_dpi": "pdfimages -list", "text": "pdftotext UTF-8 plus actual Tf/show operators",
            "content_and_vector": "standard-library page /Contents extraction and token/operator evidence",
            "render": "pdftoppm -singlefile -f 1 -l 1 -r 96 -png", "pymupdf_measurement_claimed": False,
        }
        _poppler_limitation(measured, "Poppler fallback measurements do not use or claim PyMuPDF drawings, spans or font-program extraction")
        _poppler_limitation(measured, "pdfimages -list measures native pixels, effective DPI and color space but not decoded RGB/ICC raster channel equality; uncertainty remains not_determined")
        _poppler_limitation(measured, "pdftoppm output is a composite render; it is not by itself proof of page-alpha preservation or vector content")
        if measured["color_evidence"]["limitations"]:
            for limitation in measured["color_evidence"]["limitations"]:
                _poppler_limitation(measured, limitation)
        temporary = tempfile.TemporaryDirectory(prefix="pdf_poppler_render_")
        render_prefix = Path(temporary.name) / "page"
        _run_poppler("pdftoppm", tools["pdftoppm"],
                     ["-f", "1", "-l", "1", "-singlefile", "-r", "96", "-png", str(path), str(render_prefix)],
                     records, input_path=path, render_prefix=render_prefix)
        rendered_path = render_prefix.with_suffix(".png")
        if not rendered_path.is_file() or rendered_path.stat().st_size <= 0:
            raise PopplerCommandError("pdftoppm returned zero but did not create a non-empty PNG")
        with Image.open(rendered_path) as rendered:
            rendered.load()
            if rendered.format != "PNG":
                raise PopplerCommandError(f"pdftoppm output decoded as {rendered.format}, not PNG")
            rendered_mode = rendered.mode
            rgba = rendered.convert("RGBA")
        measured["render_source_png_mode"] = rendered_mode
        measured["render_preview_pixels"] = [int(rgba.width), int(rgba.height)]
        measured["render_dpi_preview_only"] = 96
        measured["vector_dpi"] = None
        measured["alpha_evidence"] = pixel_evidence(rgba)
        white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        composited = Image.alpha_composite(white, rgba)
        measured["pixel_evidence"] = pixel_evidence(composited, edge_inset_px=2)
        if preview_path is not None:
            rgba.save(preview_path, format="PNG")
            measured["preview_file"] = Path(preview_path).name
        else:
            measured["preview_file"] = None
        measured["render"] = {
            "status": "rendered_with_poppler", "pass": bool(measured["has_content"] and measured["pixel_evidence"]["nonempty_content"]),
            "returncode": 0, "engine": f"Poppler pdftoppm {measured['poppler_version']}", "preview_dpi": 96,
            "note": "actual pdftoppm 96-DPI PNG render decoded by Pillow; preview DPI is not a vector-page DPI",
        }
        measured["readable"] = bool(measured["signature_valid"] and measured["decode_ok"] and measured["has_content"])
    except Exception as exc:
        measured["errors"].append(f"Poppler PDF inspection failed: {type(exc).__name__}: {exc}")
        _poppler_limitation(measured, "A Poppler command, output parse, content-stream extraction or render failed; affected measurements are not marked as passed")
        measured["decode_ok"] = False
        measured["readable"] = False
        measured["render"] = {"status": "fail", "pass": False, "engine": "poppler", "errors": measured["errors"]}
        measured["preview_file"] = None
    finally:
        if temporary is not None:
            temporary.cleanup()
    return measured


def inspect_pdf(path, preview_path=None):
    if fitz is None:
        return inspect_pdf_poppler(path, preview_path)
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

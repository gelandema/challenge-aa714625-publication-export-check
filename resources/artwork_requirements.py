#!/usr/bin/env python3
"""Strict, alias-aware normalization for publication artwork requirements.

Only standard-library code lives here. Every accepted source key is recorded;
unknown keys, duplicate conflicts, and cross-format impossible requests fail.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path


class RequirementError(ValueError):
    """A requirement is invalid, unknown, conflicting, or unsupported."""


ALIASES = {
    "file_name": "file_name", "filename": "file_name", "output_file": "file_name",
    "output_filename": "file_name", "output_name": "file_name", "target_file": "file_name",
    "format": "format", "file_format": "format", "output_format": "format",
    "export_format": "format", "fmt": "format",
    "width_mm": "width_mm", "figure_width_mm": "width_mm", "image_width_mm": "width_mm",
    "output_width_mm": "width_mm", "physical_width_mm": "width_mm",
    "height_mm": "height_mm", "figure_height_mm": "height_mm", "image_height_mm": "height_mm",
    "output_height_mm": "height_mm", "physical_height_mm": "height_mm",
    "width_in": "width_in", "width_inch": "width_in", "width_inches": "width_in",
    "height_in": "height_in", "height_inch": "height_in", "height_inches": "height_in",
    "width_pt": "width_pt", "height_pt": "height_pt",
    "dpi": "dpi", "resolution_dpi": "dpi", "raster_dpi": "dpi",
    "color_mode": "color_mode", "colour_mode": "color_mode", "color_space": "color_mode",
    "colour_space": "color_mode", "colorspace": "color_mode", "mode": "color_mode",
    "compression": "compression", "tiff_compression": "compression",
    "compression_method": "compression",
    "font_family": "font_family", "font_name": "font_family", "family": "font_family",
    "font_min_size_pt": "font_min_size_pt", "min_font_size_pt": "font_min_size_pt",
    "minimum_font_size_pt": "font_min_size_pt", "min_size_pt": "font_min_size_pt",
    "font_embed": "font_embed", "embed_fonts": "font_embed", "embed": "font_embed",
    "font_type": "font_type", "type": "font_type",
    "transparent": "transparent", "preserve_transparency": "transparent", "alpha": "transparent",
    "background": "background", "background_color": "background", "facecolor": "background",
    "min_line_width_pt": "min_line_width_pt", "minimum_line_width_pt": "min_line_width_pt",
    "line_width_min_pt": "min_line_width_pt", "min_linewidth_pt": "min_line_width_pt",
    "max_file_size": "max_file_size_bytes", "max_file_size_bytes": "max_file_size_bytes",
    "file_size_limit": "max_file_size_bytes", "max_size_bytes": "max_file_size_bytes",
    "max_file_size_mb": "max_file_size_mb", "max_file_size_kb": "max_file_size_kb",
    "vector": "vector", "preserve_vector": "vector", "require_vector": "vector",
    "pdf_vector": "vector", "eps_vector": "vector",
    "pdf_use14corefonts": "use14corefonts", "use14corefonts": "use14corefonts",
    "icc_profile": "icc_profile", "embed_icc": "icc_profile", "color_profile": "icc_profile",
}

METADATA_KEYS = {"case_id", "id", "schema_version", "$schema", "description", "title", "comment", "_comment", "output_contract"}
DEFAULTS = {
    "file_name": None, "format": None, "width_mm": None, "height_mm": None, "dpi": None,
    "color_mode": None, "compression": "none", "font_family": None,
    "font_min_size_pt": None, "font_embed": None, "font_type": None,
    "svg_fonttype": None, "use14corefonts": None, "transparent": False,
    "flatten": False, "background": None, "min_line_width_pt": None,
    "max_file_size_bytes": None, "vector": None, "icc_profile": None,
}


def _bool(value, source):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "yes", "on", "1", "required", "require", "preserve", "enabled"}:
            return True
        if text in {"false", "no", "off", "0", "none", "disabled", "not_required"}:
            return False
    raise RequirementError(f"{source}: expected a boolean, got {value!r}")


def _positive(value, source, unit=""):
    if isinstance(value, bool):
        raise RequirementError(f"{source}: numeric value required")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise RequirementError(f"{source}: numeric value required, got {value!r}") from None
    if not math.isfinite(number) or number <= 0:
        raise RequirementError(f"{source}: value must be finite and > 0, got {value!r}")
    if number.is_integer():
        number = int(number)
    return number


def parse_length_mm(value, source, default_unit="mm"):
    if isinstance(value, str):
        match = re.fullmatch(r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(mm|cm|in|inch|inches|pt|px)?\s*", value)
        if not match:
            raise RequirementError(f"{source}: invalid physical length {value!r}")
        number = _positive(match.group(1), source)
        unit = (match.group(2) or default_unit).lower()
    else:
        number = _positive(value, source)
        unit = default_unit
    factors = {"mm": 1.0, "cm": 10.0, "in": 25.4, "inch": 25.4, "inches": 25.4, "pt": 25.4 / 72.0}
    if unit == "px":
        raise RequirementError(f"{source}: pixels need an explicit DPI; use mm, cm, in, or pt")
    return number * factors[unit]


def parse_bytes(value, source, multiplier=1):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = _positive(value, source)
        return int(math.ceil(number * multiplier))
    if isinstance(value, str):
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(b|bytes?|kb|kib|mb|mib|gb|gib)?\s*", value, re.I)
        if match:
            unit = (match.group(2) or "b").lower()
            factors = {"b": 1, "byte": 1, "bytes": 1, "kb": 1000, "kib": 1024,
                       "mb": 1000**2, "mib": 1024**2, "gb": 1000**3, "gib": 1024**3}
            return int(math.ceil(float(match.group(1)) * factors[unit] * multiplier))
    raise RequirementError(f"{source}: expected bytes or a string such as '2 MiB', got {value!r}")


def _format(value, source):
    if not isinstance(value, str):
        raise RequirementError(f"{source}: format must be a string")
    text = value.strip().lower().lstrip(".")
    aliases = {"tif": "tiff", "tiff": "tiff", "image/tiff": "tiff", "image/tif": "tiff",
               "pdf": "pdf", "application/pdf": "pdf", "eps": "eps", "ps": "eps",
               "postscript": "eps", "application/postscript": "eps"}
    if text not in aliases:
        raise RequirementError(f"{source}: only TIFF, PDF, and EPS are supported, got {value!r}")
    return aliases[text]


def _color(value, source):
    if not isinstance(value, str):
        raise RequirementError(f"{source}: color mode must be a string")
    text = value.strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    aliases = {"rgb": "RGB", "rgba": "RGBA", "cmyk": "CMYK", "gray": "grayscale",
               "grey": "grayscale", "grayscale": "grayscale", "greyscale": "grayscale",
               "l": "grayscale", "la": "grayscale"}
    if text not in aliases:
        raise RequirementError(f"{source}: unsupported color mode {value!r}")
    return aliases[text]


def _compression(value, source):
    if value is None or value is False:
        return "none"
    if not isinstance(value, str):
        raise RequirementError(f"{source}: compression must be a string or null")
    text = value.strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {"none": "none", "off": "none", "false": "none", "raw": "none", "uncompressed": "none",
               "lzw": "lzw", "tiff_lzw": "lzw", "deflate": "deflate", "zip": "deflate",
               "adobe_deflate": "deflate", "tiff_adobe_deflate": "deflate", "tiff_deflate": "deflate",
               "packbits": "packbits", "tiff_packbits": "packbits"}
    if text not in aliases:
        raise RequirementError(f"{source}: unsupported TIFF compression {value!r}")
    return aliases[text]


def _font_type(value, source):
    if isinstance(value, (int, float)) and int(value) == value:
        value = int(value)
    if isinstance(value, int) and value in (1, 3, 42):
        return value
    if isinstance(value, str):
        text = value.strip().lower().replace("_", " ").replace("-", " ")
        compact = text.replace(" ", "")
        if compact in {"1", "type1"}:
            return 1
        if compact in {"3", "type3"}:
            return 3
        if compact in {"42", "type42", "truetype", "ttf"}:
            return 42
    raise RequirementError(f"{source}: font type must be Type 1, Type 3, or Type 42/TrueType")


def _family(value, source):
    if isinstance(value, str):
        values = [value.strip()]
    elif isinstance(value, list) and value and all(isinstance(item, str) and item.strip() for item in value):
        values = [item.strip() for item in value]
    else:
        raise RequirementError(f"{source}: font family must be a non-empty string or list")
    return values


def _background(value, source):
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise RequirementError(f"{source}: background cannot be empty")
        return text
    if isinstance(value, (list, tuple)) and len(value) in (3, 4):
        try:
            channels = [float(item) for item in value]
        except (TypeError, ValueError):
            raise RequirementError(f"{source}: RGB channels must be numeric") from None
        if any(not math.isfinite(item) or item < 0 for item in channels):
            raise RequirementError(f"{source}: RGB channels must be finite and non-negative")
        if any(item > 1 for item in channels):
            channels = [item / 255.0 for item in channels]
        if any(item > 1 for item in channels):
            raise RequirementError(f"{source}: RGB channels must be in 0..1 or 0..255")
        return channels
    raise RequirementError(f"{source}: background must be a matplotlib color string or RGB(A) array")


def _equivalent(a, b):
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-9)
    return a == b


class Normalizer:
    def __init__(self):
        self.values = {key: [] for key in DEFAULTS}
        self.mapping = []
        self.unknown = []
        self.metadata = {}

    def add(self, field, value, source, transform=None):
        try:
            canonical = transform(value, source) if transform else value
        except RequirementError:
            raise
        except Exception as exc:
            raise RequirementError(f"{source}: {exc}") from exc
        duplicates = [v for v, _ in self.values[field] if _equivalent(v, canonical)]
        self.values[field].append((canonical, source))
        self.mapping.append({"source": source, "canonical": field, "raw": value,
                             "normalized": canonical, "duplicate_equivalent": bool(duplicates)})

    def generic(self, obj, prefix=""):
        if not isinstance(obj, dict):
            raise RequirementError(f"{prefix or 'requirements'}: expected a JSON object")
        for raw_key, value in obj.items():
            key = str(raw_key).strip()
            path = f"{prefix}.{key}" if prefix else key
            lowered = key.lower()
            if not prefix and lowered in METADATA_KEYS:
                self.metadata[lowered] = value
                self.mapping.append({"source": path, "canonical": "metadata", "raw": value, "normalized": value})
            elif not prefix and lowered in {"requirements", "export", "export_requirements"}:
                self.generic(value, path)
            elif lowered in {"size", "size_mm", "physical_size", "figure_size", "physical_dimensions"}:
                self.size(value, path, "mm")
            elif lowered in {"size_in", "size_inches", "physical_size_inches"}:
                self.size(value, path, "in")
            elif lowered == "resolution":
                self.resolution(value, path)
            elif lowered == "font":
                self.font(value, path)
            elif lowered in {"transparency", "alpha_handling"}:
                self.transparency(value, path)
            elif lowered in {"tiff", "pdf", "eps", "limits", "file_size"}:
                self.nested(value, path, lowered)
            elif lowered in {"rcparams", "rc_params"}:
                self.rcparams(value, path)
            elif lowered in {"svg_fonttype", "svg.fonttype"}:
                if not isinstance(value, str) or value not in {"none", "path"}:
                    raise RequirementError(f"{path}: svg.fonttype must be 'none' or 'path'")
                self.add("svg_fonttype", value, path)
            elif lowered in {"min_line_width_mm", "line_width_min_mm"}:
                self.add("min_line_width_pt", parse_length_mm(value, path) * 72 / 25.4, path)
            elif lowered in ALIASES:
                self.aliased(ALIASES[lowered], value, path)
            else:
                self.unknown.append(path)
        if self.unknown:
            raise RequirementError("unknown requirement keys (not ignored): " + ", ".join(self.unknown))

    def aliased(self, field, value, source):
        transforms = {
            "dpi": _positive, "font_min_size_pt": _positive, "min_line_width_pt": _positive,
            "color_mode": _color, "format": _format, "compression": _compression,
            "font_family": _family, "font_type": _font_type, "background": _background,
        }
        if field in {"width_mm", "height_mm"}:
            self.add(field, parse_length_mm(value, source), source)
        elif field in {"width_in", "height_in", "width_pt", "height_pt"}:
            unit = "in" if field.endswith("_in") else "pt"
            target = field.rsplit("_", 1)[0] + "_mm"
            self.add(target, parse_length_mm(value, source, unit), source)
        elif field == "max_file_size_bytes":
            self.add(field, parse_bytes(value, source), source)
        elif field == "max_file_size_mb":
            self.add("max_file_size_bytes", parse_bytes(value, source, 1000**2), source)
        elif field == "max_file_size_kb":
            self.add("max_file_size_bytes", parse_bytes(value, source, 1000), source)
        elif field in {"font_embed", "transparent", "vector", "use14corefonts"}:
            self.add(field, _bool(value, source), source)
        elif field == "icc_profile":
            if isinstance(value, bool):
                canonical = "sRGB" if value else "none"
            elif isinstance(value, str) and value.strip():
                canonical = value.strip()
            else:
                raise RequirementError(f"{source}: ICC profile must be a boolean or profile name/path")
            self.add(field, canonical, source)
        else:
            self.add(field, value, source, transforms.get(field))

    def size(self, value, source, unit):
        if isinstance(value, (list, tuple)) and len(value) == 2:
            self.add("width_mm", parse_length_mm(value[0], source + "[0]", unit), source + "[0]")
            self.add("height_mm", parse_length_mm(value[1], source + "[1]", unit), source + "[1]")
            return
        if not isinstance(value, dict):
            raise RequirementError(f"{source}: expected [width, height] or an object")
        local_unit = str(value.get("unit", value.get("units", unit))).lower()
        if local_unit not in {"mm", "cm", "in", "inch", "inches", "pt"}:
            raise RequirementError(f"{source}.unit: unsupported unit {local_unit!r}")
        allowed = {"unit", "units", "width", "height", "width_mm", "height_mm", "width_in", "height_in", "width_pt", "height_pt"}
        unknown = set(value) - allowed
        if unknown:
            raise RequirementError(f"{source}: unknown size keys {sorted(unknown)}")
        for dimension in ("width", "height"):
            candidates = []
            if dimension in value:
                candidates.append((value[dimension], local_unit, f"{source}.{dimension}"))
            for suffix, forced in (("mm", "mm"), ("in", "in"), ("pt", "pt")):
                key = f"{dimension}_{suffix}"
                if key in value:
                    candidates.append((value[key], forced, f"{source}.{key}"))
            if not candidates:
                continue
            canonical_values = [parse_length_mm(v, p, u) for v, u, p in candidates]
            if any(not _equivalent(canonical_values[0], item) for item in canonical_values[1:]):
                raise RequirementError(f"{source}: conflicting {dimension} values")
            for (raw, used_unit, path), canonical in zip(candidates, canonical_values):
                self.add(dimension + "_mm", canonical, path)

    def resolution(self, value, source):
        if isinstance(value, dict):
            allowed = {"dpi", "value", "unit", "units"}
            if set(value) - allowed:
                raise RequirementError(f"{source}: unknown resolution keys {sorted(set(value) - allowed)}")
            unit = str(value.get("unit", value.get("units", "dpi"))).lower()
            if unit not in {"dpi", "dots/inch", "dots_per_inch"}:
                raise RequirementError(f"{source}: only DPI resolution is supported")
            if "dpi" not in value and "value" not in value:
                raise RequirementError(f"{source}: missing dpi")
            if "dpi" in value:
                self.add("dpi", _positive(value["dpi"], source + ".dpi"), source + ".dpi")
            if "value" in value:
                self.add("dpi", _positive(value["value"], source + ".value"), source + ".value")
        else:
            self.add("dpi", _positive(value, source), source)

    def font(self, value, source):
        if isinstance(value, str):
            self.add("font_family", _family(value, source), source)
            return
        if not isinstance(value, dict):
            raise RequirementError(f"{source}: expected a font object or family string")
        for key, item in value.items():
            path = f"{source}.{key}"
            lowered = key.lower()
            if lowered in {"family", "name", "font_family"}:
                self.add("font_family", _family(item, path), path)
            elif lowered in {"min_size", "min_size_pt", "minimum_size_pt", "min_font_size_pt"}:
                self.add("font_min_size_pt", _positive(item, path), path)
            elif lowered in {"min_size_mm"}:
                self.add("font_min_size_pt", parse_length_mm(item, path) * 72 / 25.4, path)
            elif lowered in {"embed", "embedded", "embed_fonts"}:
                self.add("font_embed", _bool(item, path), path)
            elif lowered in {"type", "font_type", "fonttype"}:
                self.add("font_type", _font_type(item, path), path)
            else:
                raise RequirementError(f"unknown requirement key (not ignored): {path}")

    def transparency(self, value, source):
        if isinstance(value, dict):
            allowed = {"transparent", "preserve", "enabled", "required", "flatten", "background", "background_color"}
            if set(value) - allowed:
                raise RequirementError(f"{source}: unknown transparency keys {sorted(set(value) - allowed)}")
            for key, item in value.items():
                path = f"{source}.{key}"
                if key in {"transparent", "preserve", "enabled", "required"}:
                    self.add("transparent", _bool(item, path), path)
                elif key == "flatten":
                    self.add("flatten", _bool(item, path), path)
                else:
                    self.add("background", _background(item, path), path)
            return
        if isinstance(value, str) and value.strip().lower() in {"preserve", "alpha", "keep"}:
            self.add("transparent", True, source)
        elif isinstance(value, str) and value.strip().lower() in {"flatten", "opaque", "composite"}:
            self.add("transparent", False, source)
            self.add("flatten", True, source)
        else:
            self.add("transparent", _bool(value, source), source)

    def nested(self, value, source, kind):
        if not isinstance(value, dict):
            raise RequirementError(f"{source}: expected an object")
        allowed = {
            "tiff": {"compression", "color_mode", "dpi", "icc_profile"},
            "pdf": {"vector", "font_type", "fonttype", "embed_fonts", "font_embed", "use14corefonts", "dpi", "color_mode"},
            "eps": {"vector", "font_type", "fonttype", "embed_fonts", "font_embed", "dpi", "color_mode"},
            "limits": {"max_file_size", "max_file_size_bytes", "max_file_size_mb", "max_file_size_kb"},
            "file_size": {"max_bytes", "max_mb", "max_kb", "limit"},
        }[kind]
        for key, item in value.items():
            path = f"{source}.{key}"
            lowered = key.lower()
            if lowered not in allowed:
                raise RequirementError(f"unknown or misplaced requirement key (not ignored): {path}")
            if kind == "file_size":
                field = {"max_bytes": "max_file_size_bytes", "max_mb": "max_file_size_mb",
                         "max_kb": "max_file_size_kb", "limit": "max_file_size_bytes"}[lowered]
                self.aliased(field, item, path)
            elif lowered == "fonttype":
                self.aliased("font_type", item, path)
            else:
                self.aliased(ALIASES.get(lowered, lowered), item, path)

    def rcparams(self, value, source):
        if not isinstance(value, dict):
            raise RequirementError(f"{source}: expected an object")
        mapping = {
            "font.family": ("font_family", _family), "font.size": ("font_min_size_pt", _positive),
            "pdf.fonttype": ("font_type", _font_type), "ps.fonttype": ("font_type", _font_type),
            "pdf.use14corefonts": ("use14corefonts", _bool), "savefig.transparent": ("transparent", _bool),
            "savefig.facecolor": ("background", _background),
        }
        for key, item in value.items():
            path = f"{source}.{key}"
            if key == "svg.fonttype":
                if item not in {"none", "path"}:
                    raise RequirementError(f"{path}: expected 'none' or 'path'")
                self.add("svg_fonttype", item, path)
            elif key in mapping:
                field, transform = mapping[key]
                self.add(field, transform(item, path), path)
            else:
                raise RequirementError(f"unsupported rcParam requirement (not ignored): {path}")

    def finish(self):
        conflicts = []
        result = dict(DEFAULTS)
        present = set()
        for field, entries in self.values.items():
            if not entries:
                continue
            present.add(field)
            first = entries[0][0]
            bad = [(v, src) for v, src in entries[1:] if not _equivalent(first, v)]
            if bad:
                conflicts.append({"field": field, "values": [{"value": v, "source": src} for v, src in entries]})
            else:
                result[field] = first
        if conflicts:
            raise RequirementError("conflicting requirement aliases: " + json.dumps(conflicts, ensure_ascii=False))
        if not isinstance(result["file_name"], str) or not result["file_name"].strip():
            raise RequirementError("file_name is required and must be a non-empty basename")
        result["file_name"] = result["file_name"].strip()
        name = result["file_name"]
        if name in {".", ".."} or Path(name).name != name or "/" in name or "\\" in name or "\x00" in name:
            raise RequirementError("file_name must be a basename without directory traversal")
        suffix = Path(name).suffix.lower()
        inferred = {".tif": "tiff", ".tiff": "tiff", ".pdf": "pdf", ".eps": "eps"}.get(suffix)
        if inferred is None:
            raise RequirementError(f"file_name extension must be .tif, .tiff, .pdf, or .eps; got {name!r}")
        if result["format"] is not None and result["format"] != inferred:
            raise RequirementError(f"format {result['format']!r} conflicts with file_name extension {suffix!r}")
        result["format"] = inferred
        if (result["width_mm"] is None) != (result["height_mm"] is None):
            raise RequirementError("width_mm and height_mm must be supplied together")
        if result["transparent"] and result["flatten"]:
            raise RequirementError("preserve transparency and flatten transparency are conflicting requirements")
        if result["transparent"] and result["background"] is not None and str(result["background"]).strip().lower() not in {"none", "transparent"}:
            raise RequirementError("a non-transparent background conflicts with preserving alpha; choose transparency.flatten instead")
        if result["color_mode"] == "RGBA":
            result["color_mode"] = "RGB"
            if "transparent" in self.values and not result["transparent"]:
                raise RequirementError("RGBA requires transparency preservation")
            result["transparent"] = True
            self.mapping.append({"source": "derived: RGBA", "canonical": "transparent", "raw": "RGBA", "normalized": True})
        if result["format"] != "tiff" and "compression" in present:
            raise RequirementError("TIFF compression is not applicable to PDF/EPS and will not be ignored")
        if result["format"] != "tiff" and result["color_mode"] == "CMYK":
            raise RequirementError("CMYK conversion is implemented only for TIFF; PDF/EPS CMYK is not claimed")
        if result["format"] == "eps" and result["transparent"]:
            raise RequirementError("EPS cannot preserve alpha transparency; request an explicit flattened opaque export instead")
        if result["format"] == "tiff" and result["color_mode"] == "CMYK" and result["transparent"]:
            raise RequirementError("CMYK TIFF cannot preserve alpha in this exporter; request explicit flattened opaque output")
        if result["format"] == "pdf" and result["font_type"] == 1:
            raise RequirementError("matplotlib PDF supports font types 3 and 42, not Type 1")
        if result["format"] == "eps" and result["font_type"] == 1:
            raise RequirementError("matplotlib ps.fonttype supports 3 and 42; Type 1 is not falsely substituted")
        if result["format"] == "tiff" and result["font_type"] is not None:
            raise RequirementError("font_type controls vector PDF/EPS resources and is not applicable to TIFF")
        if result["format"] == "tiff" and result["font_embed"] is True:
            raise RequirementError("font embedding is not applicable to raster TIFF; rasterized glyph pixels are not embedded fonts")
        if result["format"] == "tiff" and result["vector"] is not None:
            raise RequirementError("vector/preserve_vector is not applicable to raster TIFF and will not be ignored")
        if result["format"] != "pdf" and "use14corefonts" in present:
            raise RequirementError("pdf.use14corefonts is only applicable to PDF output")
        if result["font_embed"] is True and result["use14corefonts"] is True:
            raise RequirementError("embed_fonts=true conflicts with pdf.use14corefonts=true")
        if result["icc_profile"] not in {None, "none", "sRGB"} and result["format"] != "tiff":
            raise RequirementError("custom ICC embedding is implemented only for TIFF")
        if result["icc_profile"] == "sRGB" and result["color_mode"] == "CMYK":
            raise RequirementError("an sRGB ICC profile cannot be attached to a CMYK TIFF; provide a CMYK profile")
        result["_present"] = sorted(present)
        result["_mapping"] = self.mapping
        result["_metadata"] = self.metadata
        return result


def load_requirements(path):
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise RequirementError(f"requirements JSON is invalid: {exc}") from exc
    if not isinstance(raw, dict):
        raise RequirementError("requirements JSON top level must be an object")
    normalizer = Normalizer()
    normalizer.generic(raw)
    return normalizer.finish()

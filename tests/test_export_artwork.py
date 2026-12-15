"""Local synthetic integration tests. No outputs are committed to the Skill."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from PIL import Image
import pymupdf

ROOT = Path(__file__).resolve().parents[1]
RESOURCES = ROOT / "resources"
sys.path.insert(0, str(RESOURCES))
from artwork_inspect import find_ghostscript, inspect_artifact  # noqa: E402
from artwork_requirements import RequirementError, load_requirements  # noqa: E402


class ExportIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="artwork_skill_test_")
        self.work = Path(self.temporary.name)
        self.counter = 0

    def tearDown(self):
        self.temporary.cleanup()

    def example(self, name):
        return json.loads((ROOT / "examples" / f"requirements_{name}.json").read_text(encoding="utf-8"))

    def execute(self, requirements, plot_text=None, contract=None, case_id="synthetic-case", verify=False, env_overrides=None):
        self.counter += 1
        case_dir = self.work / f"input_{self.counter}"
        out = self.work / f"output_{self.counter}"
        case_dir.mkdir()
        req_path = case_dir / "requirements.json"
        req_path.write_text(json.dumps(requirements), encoding="utf-8")
        plot_path = case_dir / "plot.py"
        text = plot_text if plot_text is not None else (ROOT / "examples" / "synthetic_plot.py").read_text(encoding="utf-8")
        plot_path.write_text(text, encoding="utf-8")
        if contract is not None:
            (case_dir / "case.json").write_text(json.dumps({"case_id": case_id, "output_contract": contract}), encoding="utf-8")
            (case_dir / "task.md").write_text("Synthetic dynamic-contract test", encoding="utf-8")
        command = [sys.executable, str(RESOURCES / "export_artwork.py"), str(req_path), str(plot_path), str(out)]
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        if env_overrides:
            env.update(env_overrides)
        completed = subprocess.run(command, capture_output=True, text=True, timeout=150, env=env)
        preflight = json.loads((out / "preflight.json").read_text(encoding="utf-8"))
        result = json.loads((out / "result.json").read_text(encoding="utf-8"))
        verification = None
        verified = None
        if verify:
            verified = subprocess.run([sys.executable, str(RESOURCES / "verify_export.py"), str(req_path), str(out)],
                                      capture_output=True, text=True, timeout=150, env=env)
            verification = json.loads((out / "verify.json").read_text(encoding="utf-8"))
        return {"completed": completed, "out": out, "requirements": req_path, "plot": plot_path,
                "preflight": preflight, "result": result, "verified": verified, "verification": verification}

    def assertTechnicalPass(self, run):
        self.assertEqual(run["completed"].returncode, 0, run["completed"].stdout + run["completed"].stderr)
        self.assertTrue(run["preflight"]["all_pass"])
        self.assertTrue(run["preflight"]["technical_all_pass"])
        self.assertTrue(all(item["pass"] is True for item in run["preflight"]["checks"].values()))
        self.assertEqual(run["preflight"]["visual_review"]["status"], "pending")

    def test_01_rgb_tiff_lzw_positive_and_verify(self):
        run = self.execute(self.example("tiff_rgb"), verify=True)
        self.assertTechnicalPass(run)
        target = run["out"] / "synthetic_rgb.tiff"
        with Image.open(target) as image:
            image.load()
            self.assertEqual(image.size, (945, 709))
            self.assertEqual(image.mode, "RGB")
            self.assertEqual(image.info["compression"], "tiff_lzw")
            self.assertEqual(tuple(round(v) for v in image.info["dpi"]), (300, 300))
        self.assertTrue((run["out"] / "preview.png").is_file())
        self.assertEqual(run["verified"].returncode, 0, run["completed"].stderr)
        self.assertTrue(run["verification"]["verification_pass"])
        self.assertEqual(run["verification"]["mismatch_count"], 0)

    def test_02_cmyk_tiff_real_lzw(self):
        run = self.execute(self.example("tiff_cmyk"))
        self.assertTechnicalPass(run)
        with Image.open(run["out"] / "synthetic_cmyk.tif") as image:
            self.assertEqual(image.mode, "CMYK")
            self.assertEqual(image.tag_v2[259], 5)
        operation = next(item for item in run["preflight"]["presentation_operations"] if item["operation"] == "savefig")
        self.assertIn("raster", operation["raster_color_conversion"])
        self.assertFalse(operation["cmyk_conversion_claimed"] if "cmyk_conversion_claimed" in operation else False)

    def test_03_rgb_transparent_deflate(self):
        run = self.execute(self.example("tiff_transparent"))
        self.assertTechnicalPass(run)
        with Image.open(run["out"] / "synthetic_transparent.tiff") as image:
            self.assertEqual(image.mode, "RGBA")
            self.assertEqual(image.getchannel("A").getextrema()[0], 0)
            self.assertEqual(image.tag_v2[259], 8)
        self.assertTrue(run["preflight"]["checks"]["color_mode"]["pass"])

    def test_04_pdf_page_fonts_vector_render_and_no_fake_dpi(self):
        run = self.execute(self.example("pdf"), verify=True)
        self.assertTechnicalPass(run)
        measured = run["preflight"]["independent_measurements"]
        self.assertAlmostEqual(measured["physical_width_mm"], 90, places=3)
        self.assertAlmostEqual(measured["physical_height_mm"], 65, places=3)
        self.assertTrue(measured["has_vector_content"])
        self.assertIsNone(measured["vector_dpi"])
        self.assertNotIn("dpi", measured)
        self.assertTrue(all(item["embedded"] for item in measured["font_resources"]))
        self.assertTrue(all(item["resolved_type"] == "TrueType" for item in measured["font_resources"]))
        self.assertEqual(measured["render"]["status"], "rendered_with_pymupdf")
        with pymupdf.open(run["out"] / "synthetic_vector.pdf") as document:
            self.assertEqual(document.page_count, 1)
            self.assertTrue(document[0].get_pixmap().samples)
        self.assertTrue(run["verification"]["verification_pass"])

    def test_05_eps_structure_fonts_bbox_and_honest_renderer_limit(self):
        run = self.execute(self.example("eps"), verify=True)
        preflight = run["preflight"]
        measured = preflight["independent_measurements"]
        self.assertTrue(measured["header_valid"])
        self.assertTrue(measured["readable"])
        self.assertTrue(measured["has_vector_content"])
        self.assertTrue(measured["showpage"])
        self.assertTrue(measured["eof_marker"])
        self.assertEqual(measured["bounding_box_kind"], "HiResBoundingBox")
        self.assertTrue(measured["text_font_sizes_pt"])
        self.assertTrue(all(item["embedded"] for item in measured["font_resources"]))
        self.assertTrue(all(item["resolved_type"] == "Type3" for item in measured["font_resources"]))
        self.assertTrue(preflight["checks"]["line_width"]["pass"])
        if find_ghostscript():
            self.assertEqual(run["completed"].returncode, 0, run["completed"].stderr)
            self.assertTrue(measured["render"]["pass"])
        else:
            # This is an executed test of the limitation path, not a skipped render marked as passed.
            self.assertEqual(run["completed"].returncode, 1, run["completed"].stderr)
            self.assertFalse(preflight["all_pass"])
            self.assertFalse(measured["render"]["pass"])
            self.assertEqual(measured["render"]["status"], "limitation")
            self.assertIn("not found", measured["render"]["limitation"])
        self.assertTrue(run["verification"]["verification_pass"])

    def test_06_alias_equivalence_and_mapping(self):
        path = self.work / "aliases.json"
        path.write_text(json.dumps({"file_name": "a.tif", "size_in": [3.2, 2.4], "width_mm": 81.28,
                                    "height_mm": 60.96, "resolution": "300", "colour_space": "gray",
                                    "tiff_compression": False, "font_name": "DejaVu Sans"}), encoding="utf-8")
        normalized = load_requirements(path)
        self.assertEqual(normalized["width_mm"], 81.28)
        self.assertEqual(normalized["dpi"], 300)
        self.assertEqual(normalized["color_mode"], "grayscale")
        self.assertEqual(normalized["compression"], "none")
        self.assertTrue(any(item["duplicate_equivalent"] for item in normalized["_mapping"]))

    def test_07_unknown_requirement_is_not_ignored(self):
        req = self.example("tiff_rgb")
        req["mystery_requirement"] = True
        run = self.execute(req)
        self.assertEqual(run["completed"].returncode, 2)
        self.assertFalse(run["preflight"]["all_pass"])
        self.assertIn("mystery_requirement", run["completed"].stderr)

    def test_08_conflicting_aliases_rejected(self):
        req = self.example("tiff_rgb")
        req["size_mm"] = [80, 60]
        req["width_mm"] = 81
        run = self.execute(req)
        self.assertEqual(run["completed"].returncode, 2)
        self.assertIn("conflicting", run["completed"].stderr)

    def test_09_wrong_extension_format_conflict(self):
        req = self.example("tiff_rgb")
        req["file_name"] = "wrong.png"
        run = self.execute(req)
        self.assertEqual(run["completed"].returncode, 2)
        self.assertFalse(run["preflight"]["all_pass"])
        self.assertFalse((run["out"] / "wrong.png").exists())

    def test_10_invalid_dpi_rejected(self):
        req = self.example("tiff_rgb")
        req["resolution"] = {"dpi": 0}
        run = self.execute(req)
        self.assertEqual(run["completed"].returncode, 2)
        self.assertIn("dpi", run["completed"].stderr)

    def test_11_invalid_dimensions_rejected(self):
        req = self.example("tiff_rgb")
        req["size_mm"] = [-80, 60]
        run = self.execute(req)
        self.assertEqual(run["completed"].returncode, 2)
        self.assertFalse(run["preflight"]["checks"]["configuration"]["pass"])

    def test_12_invalid_min_line_width_rejected(self):
        req = self.example("pdf")
        req["min_line_width_pt"] = -0.5
        run = self.execute(req)
        self.assertEqual(run["completed"].returncode, 2)
        self.assertIn("line", run["completed"].stderr)

    def test_13_actual_file_size_limit_failure(self):
        req = self.example("tiff_rgb")
        req["max_file_size"] = 100
        run = self.execute(req, verify=True)
        self.assertEqual(run["completed"].returncode, 1)
        self.assertFalse(run["preflight"]["checks"]["file_size"]["pass"])
        self.assertGreater(run["preflight"]["artifact"]["bytes"], 100)
        self.assertTrue(run["verification"]["verification_pass"])
        self.assertFalse(run["verification"]["all_pass"])

    def test_14_minimum_line_width_is_really_enforced(self):
        req = self.example("pdf")
        req["min_line_width_pt"] = 1.0
        run = self.execute(req)
        self.assertTechnicalPass(run)
        source_widths = run["preflight"]["source_geometry_metrics"]["positive_line_widths_pt"]
        file_widths = run["preflight"]["independent_measurements"]["drawing_line_widths_pt"]
        self.assertGreaterEqual(min(source_widths), 1.0)
        self.assertGreaterEqual(min(file_widths), 1.0)

    def test_15_clipped_text_is_detected(self):
        plot = """import matplotlib.pyplot as plt\ndef make_figure():\n    fig, ax = plt.subplots(figsize=(4,3), constrained_layout=True)\n    ax.plot([0,1],[0,1])\n    fig.text(-0.15, 0.5, 'deliberately clipped text', fontsize=16)\n    return fig\n"""
        run = self.execute(self.example("tiff_rgb"), plot_text=plot)
        self.assertEqual(run["completed"].returncode, 1)
        self.assertFalse(run["preflight"]["checks"]["layout"]["pass"])
        self.assertTrue(run["preflight"]["source_geometry_metrics"]["clipped_artists"])

    def test_16_missing_make_figure_fails(self):
        run = self.execute(self.example("tiff_rgb"), plot_text="VALUE = 42\n")
        self.assertEqual(run["completed"].returncode, 2)
        self.assertFalse(run["preflight"]["checks"]["input_script"]["pass"])
        self.assertFalse(run["result"]["all_pass"])

    def test_17_non_figure_return_fails(self):
        plot = "def make_figure():\n    return {'not': 'a Figure'}\n"
        run = self.execute(self.example("pdf"), plot_text=plot)
        self.assertEqual(run["completed"].returncode, 2)
        self.assertIn("must return", run["completed"].stderr)
        self.assertFalse(run["preflight"]["all_pass"])

    def test_18_fake_tampered_file_fails_independent_measurement(self):
        run = self.execute(self.example("tiff_rgb"))
        self.assertTechnicalPass(run)
        (run["out"] / "synthetic_rgb.tiff").write_bytes(b"this is not a TIFF or an image")
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        completed = subprocess.run([sys.executable, str(RESOURCES / "verify_export.py"), str(run["requirements"]), str(run["out"])],
                                   capture_output=True, text=True, timeout=120, env=env)
        verification = json.loads((run["out"] / "verify.json").read_text(encoding="utf-8"))
        self.assertEqual(completed.returncode, 1)
        self.assertTrue(verification["artifact_was_modified_or_fake"])
        self.assertFalse(verification["verification_pass"])
        self.assertFalse(verification["reopened_measurements"]["readable"])

    def test_19_preflight_claim_tampering_is_detected(self):
        run = self.execute(self.example("tiff_rgb"))
        self.assertTechnicalPass(run)
        path = run["out"] / "preflight.json"
        report = json.loads(path.read_text(encoding="utf-8"))
        report["checks"]["dpi"]["measured"]["dpi_x"] = 72
        report["checks"]["dpi"]["measured"]["dpi_y"] = 72
        report["checks"]["dpi"]["pass"] = True
        path.write_text(json.dumps(report), encoding="utf-8")
        subprocess.run([sys.executable, str(RESOURCES / "verify_export.py"), str(run["requirements"]), str(run["out"])],
                       capture_output=True, text=True, timeout=120)
        verification = json.loads((run["out"] / "verify.json").read_text(encoding="utf-8"))
        self.assertFalse(verification["verification_pass"])
        self.assertTrue(any(item["path"].startswith("checks.dpi.measured") for item in verification["mismatches"]))

    def test_20_dynamic_contract_complete_artifacts(self):
        run = self.execute(self.example("pdf"), contract=["artwork_file", "preflight_path", "summary"], case_id="case-dynamic-ok")
        self.assertTechnicalPass(run)
        result = run["result"]
        self.assertEqual(result["case_id"], "case-dynamic-ok")
        self.assertEqual(result["artwork_file"], "synthetic_vector.pdf")
        self.assertEqual(result["preflight_path"], "preflight.json")
        self.assertTrue(result["contract_complete"])
        self.assertEqual(result["unresolved_contract_fields"], [])
        self.assertTrue(any(item["path"] == "synthetic_vector.pdf" for item in result["artifacts"]))

    def test_21_dynamic_contract_missing_field_null_partial(self):
        run = self.execute(self.example("tiff_rgb"), contract=["artwork_file", "preflight_path", "missing_official"], case_id="case-dynamic-missing")
        self.assertEqual(run["completed"].returncode, 1)
        self.assertTrue(run["preflight"]["all_pass"])
        self.assertEqual(run["result"]["status"], "partial")
        self.assertIsNone(run["result"]["missing_official"])
        self.assertEqual(run["result"]["unresolved_contract_fields"], ["missing_official"])
        self.assertFalse(run["result"]["contract_complete"])

    def test_22_cmyk_pdf_is_not_falsely_claimed(self):
        req = self.example("pdf")
        req["color_mode"] = "CMYK"
        run = self.execute(req)
        self.assertEqual(run["completed"].returncode, 2)
        self.assertIn("CMYK conversion", run["completed"].stderr)
        self.assertFalse(run["preflight"]["all_pass"])

    def test_23_eps_flatten_with_translucent_artists_is_nonpass(self):
        req = self.example("eps")
        req.pop("transparent", None)
        req["transparency"] = "flatten"
        plot = """import matplotlib.pyplot as plt\ndef make_figure():\n    fig, ax = plt.subplots(figsize=(4,3), constrained_layout=True)\n    ax.plot([0,1],[0,1], color=(1,0,0,0.25), linewidth=2)\n    ax.set_title('alpha flatten test')\n    return fig\n"""
        run = self.execute(req, plot_text=plot)
        self.assertFalse(run["preflight"]["checks"]["transparency"]["pass"])
        self.assertTrue(run["preflight"]["source_geometry_metrics"]["translucent_artists"])

    def test_24_missing_font_is_not_claimed_as_satisfied(self):
        req = self.example("tiff_rgb")
        req["font"]["family"] = "Definitely-Not-An-Installed-Font-aa714625"
        run = self.execute(req)
        self.assertEqual(run["completed"].returncode, 1)
        self.assertFalse(run["preflight"]["checks"]["font_family"]["pass"])
        self.assertIsNotNone(run["preflight"]["source_geometry_metrics"]["selected_font_error"])

    def test_25_pdf_core_fonts_not_marked_embedded(self):
        req = self.example("pdf")
        req.pop("font")
        req["font_embed"] = False
        req["pdf"] = {"use14corefonts": True, "vector": True}
        run = self.execute(req)
        self.assertTechnicalPass(run)
        resources = run["preflight"]["independent_measurements"]["font_resources"]
        self.assertTrue(resources)
        self.assertTrue(all(item["embedded"] is False for item in resources))
        self.assertTrue(run["preflight"]["checks"]["font_embed"]["pass"])

    def test_26_eps_type42_inline_font_syntax(self):
        req = self.example("eps")
        req["font"]["type"] = "TrueType"
        run = self.execute(req)
        preflight = run["preflight"]
        self.assertTrue(preflight["checks"]["font_resources"]["pass"])
        self.assertTrue(preflight["checks"]["font_embed"]["pass"])
        self.assertTrue(preflight["checks"]["font_type"]["pass"])
        resources = preflight["independent_measurements"]["font_resources"]
        self.assertTrue(all(item["resolved_type"] == "TrueType" for item in resources))
        if not find_ghostscript():
            self.assertFalse(preflight["all_pass"])
            self.assertEqual(preflight["checks"]["render"]["status"], "non_pass")

    def test_27_grayscale_tiff(self):
        req = self.example("tiff_rgb")
        req["file_name"] = "gray.tiff"
        req["color_mode"] = "grayscale"
        run = self.execute(req)
        self.assertTechnicalPass(run)
        with Image.open(run["out"] / "gray.tiff") as image:
            self.assertEqual(image.mode, "L")

    def test_28_grayscale_pdf_vectors(self):
        req = self.example("pdf")
        req["color_mode"] = "grayscale"
        run = self.execute(req)
        self.assertTechnicalPass(run)
        evidence = run["preflight"]["independent_measurements"]["color_evidence"]
        self.assertEqual(evidence["non_gray_vector_or_text_colors"], 0)
        self.assertFalse(run["preflight"]["source_geometry_metrics"].get("scientific_image_arrays_modified", False))

    def test_29_fixed_metadata_reproducible_target_bytes(self):
        for example, filename in (("tiff_rgb", "synthetic_rgb.tiff"), ("pdf", "synthetic_vector.pdf"), ("eps", "synthetic_vector.eps")):
            with self.subTest(format=example):
                first = self.execute(self.example(example))
                second = self.execute(self.example(example))
                first_hash = first["preflight"]["artifact"]["sha256"]
                second_hash = second["preflight"]["artifact"]["sha256"]
                self.assertEqual(first_hash, second_hash, filename)

    def test_30_fake_eps_never_passes_readable_or_render(self):
        path = self.work / "fake.eps"
        path.write_text("%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 10 10\n%%EOF\n", encoding="ascii")
        measured = inspect_artifact(path, "eps")
        self.assertFalse(measured["readable"])
        self.assertFalse(measured["render"]["pass"])

    def test_31_invalid_file_size_and_cmyk_alpha_conflicts(self):
        for mutation, message in ((lambda r: r.update(max_file_size="not-a-size"), "size"),
                                  (lambda r: r.update(transparency="preserve"), "alpha")):
            with self.subTest(message=message):
                req = self.example("tiff_cmyk") if message == "alpha" else self.example("tiff_rgb")
                mutation(req)
                run = self.execute(req)
                self.assertEqual(run["completed"].returncode, 2)
                self.assertFalse(run["preflight"]["all_pass"])
                self.assertFalse(run["result"]["all_pass"])


    def test_32_pdf_transparency_is_actual_page_alpha(self):
        req = self.example("pdf")
        req.pop("background", None)
        req["transparent"] = True
        run = self.execute(req)
        self.assertTechnicalPass(run)
        alpha = run["preflight"]["independent_measurements"]["alpha_evidence"]
        self.assertTrue(alpha["transparency_present"])
        self.assertLess(alpha["alpha_interior_min"], 255)
        self.assertIsNone(run["preflight"]["independent_measurements"]["vector_dpi"])

    def test_33_native_raster_detail_limit_is_not_hidden_by_canvas_dpi(self):
        req = self.example("tiff_rgb")
        req["font"].pop("family", None)
        plot = """import matplotlib.pyplot as plt\nimport numpy as np\ndef make_figure():\n    fig, ax = plt.subplots(figsize=(4,3), constrained_layout=True)\n    ax.imshow(np.arange(2500).reshape(50,50), cmap='viridis')\n    ax.axis('off')\n    return fig\n"""
        run = self.execute(req, plot_text=plot)
        self.assertEqual(run["completed"].returncode, 1)
        self.assertFalse(run["preflight"]["checks"]["native_raster_resolution"]["pass"])
        components = run["preflight"]["source_geometry_metrics"]["raster_components"]
        self.assertTrue(components)
        self.assertTrue(all(item["native_effective_dpi_x"] < 300 for item in components))
        self.assertTrue(all(item["detail_upscaled_by_exporter"] is False for item in components))
        with Image.open(run["out"] / "synthetic_rgb.tiff") as image:
            self.assertEqual(image.size, (945, 709))

    def test_34_colored_pdf_raster_is_not_called_grayscale(self):
        req = self.example("pdf")
        req.pop("font", None)
        plot = """import matplotlib.pyplot as plt\nimport numpy as np\ndef make_figure():\n    fig, ax = plt.subplots(figsize=(4,3), constrained_layout=True)\n    ax.imshow(np.array([[[1.,0.,0.],[0.,1.,0.]],[[0.,0.,1.],[1.,1.,0.]]]))\n    ax.axis('off')\n    return fig\n"""
        req["color_mode"] = "grayscale"
        run = self.execute(req, plot_text=plot)
        self.assertEqual(run["completed"].returncode, 1)
        self.assertFalse(run["preflight"]["checks"]["color_mode"]["pass"])
        raster = run["preflight"]["independent_measurements"]["color_evidence"]["raster_color_evidence"]
        self.assertTrue(any(item["decoded"] and item["non_gray_sampled_pixels"] for item in raster))
        self.assertFalse(run["preflight"]["source_geometry_metrics"]["raster_components"][0]["detail_upscaled_by_exporter"])


    def test_35_pdf_poppler_fallback_real_export_and_verify(self):
        missing = [name for name in ("pdfinfo", "pdffonts", "pdfimages", "pdftotext", "pdftoppm")
                   if shutil.which(name) is None]
        if missing:
            self.skipTest("real Poppler integration requires: " + ", ".join(missing))
        environment = {"ARTWORK_DISABLE_PYMUPDF": "1"}
        run = self.execute(self.example("pdf"), verify=True, env_overrides=environment)
        self.assertTechnicalPass(run)
        measured = run["preflight"]["independent_measurements"]
        self.assertEqual(measured["engine"], "poppler")
        self.assertFalse(measured["pymupdf_used"])
        self.assertEqual(measured["page_count"], 1)
        self.assertFalse(measured["needs_password"])
        self.assertAlmostEqual(measured["physical_width_mm"], 90, places=3)
        self.assertAlmostEqual(measured["physical_height_mm"], 65, places=3)
        self.assertTrue(measured["has_vector_content"])
        self.assertGreater(measured["drawing_count"], 0)
        self.assertGreater(measured["content_stream_bytes"], 0)
        self.assertGreater(measured["text_character_count"], 0)
        self.assertGreater(measured["operators"]["path_paint"], 0)
        self.assertEqual(measured["text_font_sizes_pt"], [6.0, 7.0, 10.0, 12.0])
        self.assertTrue(measured["font_resources"])
        self.assertTrue(all(item["embedded"] for item in measured["font_resources"]))
        self.assertTrue(all(item["resolved_type"] == "TrueType" for item in measured["font_resources"]))
        self.assertEqual(measured["image_count"], 0)
        self.assertEqual(measured["raster_components"], [])
        self.assertEqual(measured["render"]["status"], "rendered_with_poppler")
        self.assertEqual(measured["render"]["returncode"], 0)
        self.assertIsNone(measured["vector_dpi"])
        for name, record in measured["poppler_commands"].items():
            with self.subTest(command=name):
                self.assertTrue(record["available"])
                self.assertEqual(record["status"], "completed")
                self.assertEqual(record["returncode"], 0)
                self.assertTrue(record["executions"])
        with Image.open(run["out"] / "preview.png") as preview:
            preview.load()
            self.assertEqual(preview.format, "PNG")
            self.assertEqual(list(preview.size), measured["render_preview_pixels"])
            self.assertEqual(preview.size, (341, 246))
        audit = json.loads((run["out"] / "run_audit.json").read_text(encoding="utf-8"))
        self.assertIsNone(audit["pymupdf"])
        self.assertEqual(audit["pymupdf_status"], "disabled_by_ARTWORK_DISABLE_PYMUPDF")
        self.assertFalse(audit["pymupdf_module_loaded"])
        self.assertEqual(audit["pdf_inspection_engine"], "poppler")
        self.assertEqual(run["verified"].returncode, 0, run["verified"].stdout + run["verified"].stderr)
        self.assertTrue(run["verification"]["verification_pass"])
        self.assertTrue(run["verification"]["all_pass"])
        self.assertEqual(run["verification"]["mismatch_count"], 0)
        self.assertEqual(run["verification"]["reopened_measurements"]["engine"], "poppler")

        # Exercise a real embedded image as well as the no-raster example above.
        raster_plot = """import matplotlib.pyplot as plt
import numpy as np
def make_figure():
    x = np.linspace(0, 2*np.pi, 40)
    fig, ax = plt.subplots(figsize=(3.6, 2.7), dpi=120, constrained_layout=True)
    ax.imshow(np.arange(120).reshape(10, 12), cmap='viridis', origin='lower', resample=False,
              extent=(0, 2*np.pi, -1, 1), aspect='auto', interpolation='nearest')
    ax.plot(x, np.sin(x), color='#bf4e30', linewidth=1.2)
    ax.set_xticks([0, 2*np.pi], labels=['0', '2π'])
    ax.set_yticks([-1, 1])
    ax.set_title('native raster measurement', fontfamily='DejaVu Sans')
    return fig
"""
        raster_run = self.execute(self.example("pdf"), plot_text=raster_plot, verify=True, env_overrides=environment)
        self.assertTechnicalPass(raster_run)
        raster_measured = raster_run["preflight"]["independent_measurements"]
        components = [item for item in raster_measured["raster_components"] if item["image_type"] == "image"]
        self.assertTrue(components)
        # Independently rerun the actual executable: the PDF backend may rasterize
        # at canvas resolution, so the test compares embedded-file pixels, not the
        # pre-export NumPy array shape or an exporter claim.
        image_listing = subprocess.run(
            [shutil.which("pdfimages"), "-f", "1", "-l", "1", "-list",
             str(raster_run["out"] / "synthetic_vector.pdf")],
            capture_output=True, text=True, timeout=90, check=True).stdout
        image_row = next(line.split() for line in image_listing.splitlines()
                         if len(line.split()) >= 16 and line.split()[2] == "image")
        self.assertEqual(components[0]["native_width_px"], int(image_row[3]))
        self.assertEqual(components[0]["native_height_px"], int(image_row[4]))
        self.assertEqual(components[0]["effective_dpi_x"], float(image_row[12]))
        self.assertEqual(components[0]["effective_dpi_y"], float(image_row[13]))
        self.assertGreater(components[0]["effective_dpi_x"], 0)
        self.assertGreater(components[0]["effective_dpi_y"], 0)
        self.assertAlmostEqual(components[0]["displayed_width_in"],
                               components[0]["native_width_px"] / components[0]["effective_dpi_x"], places=5)
        self.assertAlmostEqual(components[0]["displayed_height_in"],
                               components[0]["native_height_px"] / components[0]["effective_dpi_y"], places=5)
        self.assertEqual(raster_run["verification"]["mismatch_count"], 0)
        self.assertTrue(raster_run["verification"]["all_pass"])

    def test_36_pdf_without_fitz_or_poppler_is_real_nonpass(self):
        empty_path = self.work / "no_executables_here"
        empty_path.mkdir()
        environment = {"ARTWORK_DISABLE_PYMUPDF": "1", "PATH": str(empty_path)}
        run = self.execute(self.example("pdf"), verify=True, env_overrides=environment)
        self.assertEqual(run["completed"].returncode, 1, run["completed"].stdout + run["completed"].stderr)
        self.assertTrue((run["out"] / "synthetic_vector.pdf").is_file())
        self.assertFalse((run["out"] / "preview.png").exists())
        self.assertFalse(run["preflight"]["all_pass"])
        self.assertFalse(run["preflight"]["checks"]["readable"]["pass"])
        self.assertFalse(run["preflight"]["checks"]["render"]["pass"])
        self.assertEqual(run["preflight"]["checks"]["render"]["status"], "non_pass")
        measured = run["preflight"]["independent_measurements"]
        self.assertEqual(measured["engine"], "poppler")
        self.assertFalse(measured["pymupdf_used"])
        self.assertFalse(measured["readable"])
        self.assertFalse(measured["decode_ok"])
        self.assertEqual(measured["render"]["status"], "limitation")
        self.assertIn("not found", measured["render"]["limitation"])
        self.assertIn("PyMuPDF unavailable", measured["render"]["limitation"])
        self.assertTrue(all(record["status"] == "unavailable" for record in measured["poppler_commands"].values()))
        audit = json.loads((run["out"] / "run_audit.json").read_text(encoding="utf-8"))
        self.assertIsNone(audit["pymupdf"])
        self.assertFalse(audit["pymupdf_module_loaded"])
        self.assertEqual(run["verified"].returncode, 1, run["verified"].stdout + run["verified"].stderr)
        self.assertTrue(run["verification"]["verification_pass"])
        self.assertFalse(run["verification"]["all_pass"])
        self.assertEqual(run["verification"]["mismatch_count"], 0)

    def test_37_poppler_unknown_rgb_raster_color_is_not_faked_gray(self):
        missing = [name for name in ("pdfinfo", "pdffonts", "pdfimages", "pdftotext", "pdftoppm")
                   if shutil.which(name) is None]
        if missing:
            self.skipTest("real Poppler integration requires: " + ", ".join(missing))
        req = self.example("pdf")
        req.pop("font", None)
        req["color_mode"] = "grayscale"
        plot = """import matplotlib.pyplot as plt
import numpy as np
def make_figure():
    fig, ax = plt.subplots(figsize=(4,3), constrained_layout=True)
    ax.imshow(np.array([[[1.,0.,0.],[0.,1.,0.]],[[0.,0.,1.],[1.,1.,0.]]]))
    ax.axis('off')
    return fig
"""
        run = self.execute(req, plot_text=plot, verify=True, env_overrides={"ARTWORK_DISABLE_PYMUPDF": "1"})
        self.assertEqual(run["completed"].returncode, 1, run["completed"].stdout + run["completed"].stderr)
        measured = run["preflight"]["independent_measurements"]
        self.assertTrue(measured["readable"])
        self.assertTrue(measured["render"]["pass"])
        self.assertTrue(measured["raster_components"])
        self.assertEqual(measured["base_color_mode"], "not_determined")
        self.assertFalse(run["preflight"]["checks"]["color_mode"]["pass"])
        self.assertTrue(all(item["pixel_decoding_performed"] is False
                            for item in measured["color_evidence"]["raster_color_evidence"]))
        self.assertTrue(any(limitation for limitation in measured["limitations"]
                            if "does not decode pixel channel equality" in limitation))
        self.assertEqual(run["verified"].returncode, 1, run["verified"].stdout + run["verified"].stderr)
        self.assertTrue(run["verification"]["verification_pass"])
        self.assertFalse(run["verification"]["all_pass"])
        self.assertEqual(run["verification"]["mismatch_count"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

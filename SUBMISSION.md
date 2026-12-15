# 好任务

本 Skill 面向“已有 Matplotlib 科研图，需要按投稿/交付技术要求导出并检查实际文件”的任务。输入是要求 JSON 与提供 `make_figure()` 的 Python 作图脚本；期望产出是一个精确命名的真实 TIFF、PDF 或 EPS，以及可追溯到文件实测的 `preflight.json`、目检预览、审计和平台动态 `result.json`。

适用场景包括：毫米级页面尺寸与 TIFF DPI/像素检查、LZW/Deflate 压缩、RGB/RGBA/灰度/CMYK TIFF、透明背景、PDF 字体嵌入与 TrueType/Type 3 资源、EPS 页面框和字体语法、最小线宽、文件大小限制，以及边缘裁切、文字重叠、不可读文件和低原生分辨率内嵌图片检查。

明确不作为本工具职责：重新分析科研数据、替换平台作图逻辑、凭空恢复低分辨率图像细节、用 tight crop 掩盖裁切、对未运行的投稿软件作兼容性认证，或在没有 Ghostscript 时声称 EPS 已实际渲染。任意透明图元的矢量无损 flatten、PDF/EPS 通用 CMYK 转换也不被虚构为已实现。

这项工作值得做，是因为作图画布的外观和内存属性不能证明最终交付文件可打开、尺寸正确、字体资源真实存在或边缘没有裁切；预检必须绑定落盘字节并允许独立复验。

# 好作品

入口 `SKILL.md` 先要求读取实际 case/task 并定位真实输入，再给出盘点、核心导出、可选独立复验和 finalize 四条命令。合成接口材料只在 `examples/`，正式运行产物全部写到调用者输出目录。

资源职责如下：

- `resources/export_artwork.py`：精确三位置参数 CLI；导入 `make_figure()`；设置 figsize、字体、线宽、透明/背景和 Matplotlib 导出 rcParams；真实保存、重开、布局检查并生成报告和审计。
- `resources/artwork_requirements.py`：字段/单位/别名规范化，逐项映射，未知键与冲突拒绝，以及不支持的跨格式组合边界。
- `resources/artwork_inspect.py`：Pillow TIFF 解码、优先 PyMuPDF 的 PDF 页面/字体/矢量/图像/渲染，以及无 PyMuPDF 时的 Poppler+标准库 PDF 实测/渲染；EPS DSC/有效内容/字体解析及可选 Ghostscript 调用。预览参数与矢量 DPI 完全分开。
- `resources/verify_export.py`：不信任旧数值，重算实际文件和 checks；输出 mismatch 而不修改 preflight。
- `resources/harbor_case.py`：输入盘点、SHA-256、动态输出合同和未解析字段的 null/partial 处理。
- `tests/test_export_artwork.py`：可重复的本地合成集成测试，使用系统临时目录，不放二进制结果。

主要判断原则：

1. TIFF 整数像素量化避免 Agg 少一像素，LZW 等以真实压缩 tag 实测；CMYK 明确只是 TIFF 栅格颜色转换。
2. PDF 的真实页面点尺寸、字体程序/Type 3 CharProcs、drawing 和 PyMuPDF 渲染构成优先证据；无 PyMuPDF 时改用 Poppler 的实际命令输出、标准库内容流操作符和 `pdftoppm` 渲染，不混称测量引擎。EPS 在 `%%EndProlog` 后检查有效页面内容，避免把字体定义当作可见画面。
3. DPI 不作矢量页属性。对 AxesImage/PDF 内嵌位图计算原生像素与显示物理尺寸的 effective DPI；不以放大或画布标签声称细节恢复。
4. 字号、线宽和展示颜色调整不改科学数组；实际画布越界、重叠候选和导出像素边缘检查如实保留。任意透明图元无法真实矢量 flatten 时 non_pass。
5. `all_pass` 严格等于所有 check 的逻辑 AND。独立 `visual_review=pending` 防止把技术启发式称为人工目检。缺字体、不可测属性、不可读、伪文件和 EPS 无渲染器均不能假通过。
6. 固定矢量元数据、保存输入/输出哈希并支持二次复验；动态合同未绑定字段强制 partial，不能仅因图片存在就报完整成功。

# 好效果

在本机已安装的 Matplotlib 3.11.2、Pillow 12.3.0、PyMuPDF 2.2、NumPy 及 Poppler 24.04.0 环境完成了 37 个 `unittest` 集成测试；最终完整运行 `Ran 37 tests in 66.733s`、`OK`。测试实际调用核心 CLI，而不是仅测试配置函数。覆盖：

- 正向 TIFF/PDF/EPS 三格式，RGB/LZW、CMYK/LZW、RGBA/Deflate 透明、灰度 TIFF/PDF、PDF 透明页面、Type 42 内嵌 PDF 字体、Type 3/Type 42 EPS 字体；
- PDF 页面 mm、实际矢量与 PyMuPDF 渲染、Base 14 字体不误称嵌入、EPS 头/BBox/HiResBBox/showpage/EOF/有效内容；
- `ARTWORK_DISABLE_PYMUPDF=1` 子进程完整导出并复验 Poppler PDF：真实页面、字体/embedded、path/text、96 DPI 预览及 audit 均通过，`pymupdf_module_loaded=false`、复验 `mismatch_count=0`；测试还独立重跑 `pdfimages -list` 核对混合栅格/矢量 PDF 的实际嵌入像素和 x/y PPI；
- 无 fitz 且通过空 PATH 隐藏全部 Poppler 时仍实际导出 PDF，但 `readable/render` 诚实 limitation/non_pass、无 preview，复验无 mismatch；纯 RGB 栅格的灰度要求在 Poppler 未测像素通道时为 `not_determined`/non_pass，而非 RGB 假通过；
- 同义字段与冲突、未知配置、错误扩展/尺寸/DPI/线宽/文件大小、真实超小文件上限、最小线宽与刻度 marker 边宽；
- 裁切、缺 `make_figure()`、返回非 Figure、缺字体、不可真实 flatten 的半透明 EPS、低原生像素挑战高 DPI，以及彩色 PDF 位图不误称灰度；
- 伪 TIFF/EPS、替换目标文件、手工篡改 preflight DPI、独立复验 mismatch、动态合同完整与缺字段 null/partial；
- 相同输入重复导出 TIFF/PDF/EPS 的目标字节哈希一致。

`work/inspection/` 中另外保留了非提交的运行实物供主代理目检：

- `tiff_rgb/synthetic_rgb.tiff`：80×60 mm 请求，实际 945×709 pixels、300×300 DPI、RGB、LZW，技术检查全过；`preview.png` 为原生像素预览。
- `tiff_cmyk/synthetic_cmyk.tif`：实际 CMYK、945×709 pixels、300 DPI、LZW；naive RGB→CMYK 栅格转换已在审计说明，未虚构 ICC 认证。
- `tiff_transparent/synthetic_transparent.tiff`：960×720 pixels、300 DPI、RGBA、Deflate，实测存在 alpha=0 像素，技术检查全过。
- `pdf/synthetic_vector.pdf`：90×65 mm 单页、实际矢量内容、内嵌 TrueType 字体和 PyMuPDF 真实渲染；技术检查全过，`preview.png` 已保留。
- `pdf-poppler-fallback/synthetic_vector.pdf`：使用原有 `requirements_pdf.json` 与 `synthetic_plot.py`、以 `ARTWORK_DISABLE_PYMUPDF=1` 真实新子进程导出；Poppler 24.04.0 的 `pdfinfo/pdffonts/pdfimages/pdftotext/pdftoppm` 均实际返回 0。实测 90×65 mm（pdfinfo 点值换算 89.999961×65.0 mm）、23 个 path paint、110 个文本字符、6/7/10/12 pt、内嵌 CID TrueType、341×246 像素的 96 DPI PNG 预览；技术检查全过，独立复验零 mismatch，`run_audit.json` 明确 PyMuPDF 未加载。
- `eps/synthetic_vector.eps`：90×65 mm HiResBoundingBox、真实页面操作符和内嵌 Type 3 字体结构通过。系统未找到 Ghostscript，因此 `render.pass=false`，报告为 limitation/non_pass，总 `all_pass=false`，未留下伪造 EPS 预览。

独立 `verify_export.py` 对保留的 RGB/CMYK/透明 TIFF、PyMuPDF PDF 与 Poppler fallback PDF 均重算一致；EPS 复验如实保留 Ghostscript 限制。Poppler 降级不是通用 PDF 解析器：传统 indirect page/content 与已列过滤器之外的结构、未测栅格像素颜色及任意页 alpha 保留均不虚构通过；详细限制保留于 preflight 和 README。未测得任何组织方隐藏案例得分，也未声称已运行 Ghostscript、外部出版软件或人工视觉认证。布局/边缘/重叠算法仍需结合预览目检，复杂第三方 Matplotlib artist 可能不可测量；此时应保留失败或 partial，而不是补写乐观结论。

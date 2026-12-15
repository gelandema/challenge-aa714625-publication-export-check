---
name: weekly-skill
description: 按JSON技术要求调用既有make_figure()科研作图脚本，真实导出精确命名的TIFF/PDF/EPS并重开实测尺寸、DPI、颜色、压缩、字体、透明度、线宽、渲染与裁切，生成可信preflight.json、预览及动态合同result.json。
---

# 科研绘图规范导出与实际文件预检

## 先定位真实输入，不用示例代替案例

1. 先读取平台实际 `case.json`、`task.md`、全部要求 JSON 与作图脚本，确定唯一准确的 `$REQ` 和 `$PLOT`；无 `case.json` 时读取实际任务文本，不编造合同。
2. `$PLOT` 必须提供无参 `make_figure()` 且返回 `matplotlib.figure.Figure`。本 Skill 只导入脚本并调用此函数取得图，不重算或改写科学数据。
3. `examples/` 下的五份配置及 `synthetic_plot.py` 全部是**合成接口示例**，不是正式输入。正式输出只进输出目录，禁止把 TIFF/PDF/EPS/PNG 或 `preflight.json` 等运行产物写回本 Skill 包。
4. 官方要求优先。未知字段、同义字段冲突、扩展名冲突、无法支持的组合必须失败或 partial，不能静默忽略。字段与别名见 `README.md`。

## 正常流程（检查一次、导出、可复验、合同收尾）

入口相对本文件为 `resources/export_artwork.py`；标准安装位置的完整路径是 `/skills/weekly-skill/resources/export_artwork.py`。若安装位置不同，使用 Skill 包内同一相对路径，不依赖个人路径。

先做动态合同与输入盘点；实际 case/task 路径不同时替换为已定位的真实路径：

```bash
python /skills/weekly-skill/resources/harbor_case.py inspect --case /input/case.json --task /input/task.md --out /app/work/context.json
```

执行核心导出。下列 `export_artwork.py` 后**恰好三个位置参数**：要求 JSON、作图脚本、输出目录；不得添加自动裁边、数据分析或改图参数。

```bash
python /skills/weekly-skill/resources/export_artwork.py "$REQ" "$PLOT" /app/output
```

需要独立复验文件或检查文件/preflight 是否被改动时运行第二条位置参数命令。它重开真实产物、重算测量和 checks，不改写原 preflight：

```bash
python /skills/weekly-skill/resources/verify_export.py "$REQ" /app/output
```

打开实际 `preview.png` 目检标题、坐标轴、刻度、图例、文字、符号及边缘；EPS 仅在报告中明确记录 Ghostscript 实际渲染成功时才会有 EPS 渲染预览。目检问题不得通过手改检查器掩盖。最后按真实 case/task 生成平台动态 `result.json`；无 case 时核心导出已生成本地 result 基础合同，不重复伪造字段。

```bash
python /skills/weekly-skill/resources/harbor_case.py finalize --case /input/case.json --task /input/task.md --output-dir /app/output
```

## 不可违反的导出与检查规则

- 严格使用 `file_name` 指定的 basename 和实际格式。设置 `figsize=width_mm/25.4,height_mm/25.4`；TIFF 按整数像素量化画布，不以插值制造细节，禁止用 `bbox_inches='tight'` 偷偷改变物理页面。
- TIFF 用 Pillow 真正解码并检查签名、原生像素、DPI、物理尺寸、mode、压缩 tag、帧数和 ICC。LZW/Deflate 必须对应真实压缩。CMYK 只声明真实 TIFF 栅格转换；无 ICC 时不是色彩管理认证。
- PDF 优先用 PyMuPDF 检查单页页面点尺寸、字体资源与真实嵌入、矢量/内嵌栅格及实际渲染；无 PyMuPDF 时自动改用 PATH 中的 Poppler `pdfinfo/pdffonts/pdfimages/pdftotext/pdftoppm` 与标准库内容流解析，不依赖个人绝对路径。真实执行状态保存在 `independent_measurements.poppler_commands`。EPS 解析 `%!PS-Adobe-/EPSF`、BoundingBox/HiResBoundingBox、showpage、有效页面操作符与内嵌字体。
- 矢量页永远不附会 DPI。显式 DPI 仅用于并检查栅格组件；低原生像素图片不能靠画布 DPI 或放大变成高分辨率细节。
- 尊重 facecolor/transparent、`pdf.fonttype`、`ps.fonttype`、`svg.fonttype` 和 `pdf.use14corefonts`。TIFF 没有“嵌入字体对象”；缺字体、未嵌、类型不符或不可测量均不得报通过。
- EPS 本身不保留 alpha。有半透明 artist 时不能把忽略 alpha 说成已按背景 flatten；需要透明合成时必须真实合成。任意透明内容 flatten 与保留矢量冲突时保留 non_pass/限制。
- 仅调整导出尺寸、字体、线宽和要求的显示颜色，记录所有表现层操作，不改科学数组。字号或线宽调整造成越界/重叠时报告失败，不裁掉内容来消灭证据。
- `preflight.json` 的每个 `checks[*]` 都含 `required`、`measured`、布尔 `pass`；`all_pass` 是全部技术检查的逻辑 AND。技术性 `all_pass=true` 仍可带独立 `visual_review=pending`，这不等于人工目检通过；不可读、无法测量或 EPS 渲染限制不得写成 pass。

## 结果、退出码与能力边界

输出目标图、`preflight.json`、`preview.png`（可实际渲染时）、`run_audit.json`、`result.json`；独立复验另有 `verify.json`。核心命令退出码 0 表示技术全过且合同齐全，1 表示真实报告含 non_pass 或动态合同缺项，2 表示配置、输入或导出失败。保留真实失败文件供诊断，不能将缺输出伪造为成功。

没有 Ghostscript 时，EPS 结构检查可以真实通过，但 `render.pass=false`、`status=non_pass/limitation`，总 `all_pass=false`；不得把跳过渲染称为成功。可通过环境变量 `GHOSTSCRIPT` 指向真实可执行文件，成功运行后才允许改为渲染通过。布局/边缘/重叠均为已说明的启发式，需结合预览；未运行的外部出版软件兼容性一律不声称验证。

无 PyMuPDF 的 PDF 降级并不降低真实性要求：五个 Poppler 命令必须实际成功，标准库必须提取真实内容流，`pdftoppm` 必须产出能被 Pillow 解码的 96 DPI PNG。未知 RGB/索引色栅格像素颜色、未支持的内容流、缺工具或渲染失败均不得写成通过；非空预览不能单独证明矢量。`ARTWORK_DISABLE_PYMUPDF=1` 只供测试缺库场景，不是绕过失败的选项。

依赖：Python、Matplotlib、Pillow、NumPy；PyMuPDF 可选；PDF 无 PyMuPDF 时需要标准 Poppler 五命令；Ghostscript 可选。测试文件在 `tests/`，其临时输出不得进入提交包。安装与输入输出说明见 `README.md`，实际验证范围和限制见 `SUBMISSION.md`。

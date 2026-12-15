# Publication Export Check

从既有 Matplotlib 作图脚本进入，按 JSON 要求真实导出 TIFF/PDF/EPS，并重新打开**实际落盘文件**预检。该工具不重算科研数据，不把作图内存状态冒充输出文件属性，也不把外观正常冒充技术合规。

## 1. 运行环境与精确接口

依赖：Python 3、Matplotlib、Pillow、NumPy。PyMuPDF 是可选的 PDF 优先检查器，不再是顶层强制导入；没有它时，PDF 可通过 PATH 中由 `shutil.which` 发现的标准 Poppler `pdfinfo/pdffonts/pdfimages/pdftotext/pdftoppm` 做真实测量与渲染。没有任何个人安装绝对路径依赖；两组 PDF 检查能力都缺失时是明确 non_pass。Ghostscript 仅用于可选的 EPS 真实渲染，不作为结构检查的替代品，其降级边界不变。Pillow/PyMuPDF/Poppler 的解码或渲染不表示已验证任何外部投稿软件兼容性。

核心脚本位于 `resources/export_artwork.py`，必须且只接受以下三个位置参数：

```text
python export_artwork.py <requirements.json> <plot_script.py> <output_dir>
```

在 Skill 根目录运行时可写 `python resources/export_artwork.py ...`。正式执行前必须读取实际 case、task，定位平台提供的两个输入，不使用合成示例冒充案例。作图脚本必须实现：

```python
def make_figure():
    # 可以是平台原有科学作图逻辑
    return matplotlib_figure
```

导入脚本以加载其函数，调用一次 `make_figure()`，并检查返回对象确为 `matplotlib.figure.Figure`。脚本的相邻模块导入和相对数据读取以脚本目录为基准。工具只设置展示尺寸、要求的字体/线宽/显示颜色与导出参数，不改科学数组或曲线值。

退出码：

- `0`：真实文件技术检查全过，且发现的动态输出合同已完整绑定；
- `1`：生成了真实报告，但至少一项 non_pass，或动态合同存在缺项；
- `2`：配置、输入脚本、写文件或检查过程异常。仍会尽量留下真实失败的 `preflight.json` 和 `result.json`，不会把缺少目标文件记成成功。

## 2. 配置规范化：字段、别名、单位和冲突

配置顶层必须是 JSON object。`file_name` 必填且只能是 basename；可为 `.tif/.tiff/.pdf/.eps`。`format` 可省略而从扩展名推断，显式格式与扩展名冲突时拒绝运行。未知字段不忽略，同义字段若规范化后等价会记录重复映射，不等价则报冲突。

| 规范化字段 | 常见输入键或结构（非穷举，但未知键仍失败） | 规范值/含义 |
|---|---|---|
| 文件名、格式 | `file_name/filename/output_file`、`format/file_format/output_format` | `tiff/pdf/eps`；真实签名另测 |
| 物理尺寸 | `width_mm,height_mm`、`size_mm:[w,h]`、`physical_size:{width,height,unit}`、`size_inches`、`width_pt` 等 | 正数，内部 mm；支持 mm/cm/in/pt，尺寸必须成对 |
| 分辨率 | `dpi/resolution_dpi/raster_dpi`、`resolution:{dpi}` 或数值 `resolution` | 正数；TIFF 检查实际 tag，矢量只用于栅格组件 |
| 颜色 | `color_mode/colour_mode/color_space` | `RGB/RGBA/CMYK/grayscale`；RGBA 等价于 RGB+保留透明 |
| TIFF 压缩 | `compression/tiff_compression`、`tiff:{compression}` | `none/lzw/deflate/packbits`，支持常见同义名 |
| 字体 | `font:{family,min_size_pt,embed,type}` 或 `font_family/min_font_size_pt/font_embed/font_type` | Type 3、Type 42/TrueType；请求 Type 1 不与 Matplotlib 不支持的导出混同 |
| 透明与背景 | `transparent`、`transparency:{preserve,flatten,background}`、`background/facecolor` | 保留 alpha 或真实 RGB 栅格合成；不透明背景与 preserve 冲突会报错 |
| 最小线宽 | `min_line_width_pt/minimum_line_width_pt/line_width_min_pt` 或 mm 别名 | 正值；隐藏零线宽不擅自改成可见 |
| 文件上限 | `max_file_size(_bytes)`、`max_file_size_mb/kb`、`limits:{...}` | byte integer 或 `B/KB/KiB/MB/MiB/GB/GiB` 字符串；SI 与 IEC 不混用 |
| 矢量 | `vector/preserve_vector/require_vector` 或 `pdf/eps:{vector}` | 显式要求时必须存在实际矢量内容 |
| PDF 字体参数 | `pdf:{font_type,embed_fonts,use14corefonts}`、`pdf_use14corefonts` | 写入相应 rcParams，并以实际字体资源复核 |
| ICC | `icc_profile/embed_icc/color_profile` | `none`、`sRGB` 或真实 ICC 文件路径；不存在文件直接报错 |
| 受限 rcParams | `rcParams` 内的 `font.family/font.size/pdf.fonttype/ps.fonttype/svg.fonttype/pdf.use14corefonts/savefig.transparent/savefig.facecolor` | 映射到上述要求，其他键不静默忽略 |

`requirements`/`export` 可包住上述通用要求，内部合成元数据 `case_id/title/description/output_contract` 不会当作技术要求。默认不改未要求的物理尺寸；默认从实际 `savefig.dpi`（包括 `figure`）确定导出分辨率。默认 TIFF 不压缩。

明确限制：

- TIFF 压缩、字体类型/嵌入和 preserve-vector 对错误格式不会悄悄忽略。CMYK 转换仅实现于 TIFF；不声称 PDF/EPS 已 CMYK。
- CMYK TIFF 不透明；未提供 ICC 时使用 Pillow 的实际 RGB→CMYK 栅格转换并注明 naive，提供 CMYK ICC 时走 `profileToProfile`。sRGB 与 CMYK ICC 混用会拒绝。
- PDF/EPS 的任意透明图元无法在不损失矢量性的情况下普遍 flatten。若存在半透明 artist，不能把后端忽略 alpha 或观众看到白底称为成功合成。
- PDF/EPS 的 ICC OutputIntent 未实现时不会报通过。EPS 的嵌入位图颜色不能仅由 `setrgbcolor` 推断为灰度。

## 3. 导出方法

### TIFF

使用 Agg/PNG 内存渲染获得科学画面的栅格表现，再由 Pillow 保存为实际 TIFF；不写临时正式图名。尺寸先换算为 inch，并按 `round(mm/25.4*dpi)` 量化到整数像素，避免 Agg 向下取整造成少一像素；这不是为了“增强细节”进行图像重采样。

重新打开后检查 TIFF 签名、完整解码、精确文件名/字节数、原生像素、x/y DPI、像素/DPI 物理尺寸、mode、压缩 tag 259、frame、ICC bytes 和 alpha。RGB/LA/RGBA 转换在栅格上执行。`preview.png` 与实际 TIFF 保持原生像素尺寸，不放大。

### PDF

设置页面 `figsize`、背景/透明及 `pdf.fonttype/pdf.use14corefonts`，固定 Creator/Producer/Title/CreationDate 元数据。PyMuPDF 重开检查单页、加密状态、页面 points/mm、内容流、drawing、文字 span、实际字体程序与 Type 3 CharProcs、内嵌图像颜色/原生像素/effective DPI。

必须实际执行页面渲染，才写 `rendered_with_pymupdf`。预览的 96 DPI 只记录为预览采样参数，`vector_dpi=null`，不把页面称为某 DPI 的矢量文件。透明白底边缘采用已说明的两像素渲染边界抗锯齿排除；保留另一份未经白底合成的 alpha 实测。

PyMuPDF 导入失败时，`engine=poppler` 的降级路径仍然重开实际 PDF：`pdfinfo -box` 测页数、加密状态和首页 points/mm，`pdffonts` 测实际 type/encoding/emb/sub，`pdfimages -list` 测内嵌图像的原生像素与 effective x/y PPI，`pdftotext` 测文本字符。标准库定位真正的 `/Page` `/Contents` indirect objects、解码内容流并解析 `Tf/Tj/TJ`、路径 paint、`w`、`gs` 和颜色操作符；字号、线宽、矢量状态均不来自作图内存声明。`pdftoppm -r 96 -png` 实际渲染后由 Pillow 解码，并复用原生像素、alpha、白底合成边缘和预览函数，成功时才写 `rendered_with_poppler`。所有命令的 PATH 发现、返回码、执行参数与 stdout/stderr 哈希记录于 `poppler_commands`，非零返回或字段无法安全解析时不会通过。

标准库内容流路径当前支持传统 indirect `/Page`/`/Contents`、无过滤、Flate、ASCII85、ASCIIHex、RunLength；object stream、LZW 内容流及 DecodeParms predictor 会明确限制/失败，不套用 PyMuPDF 能力结论。真实 `rg/RG/g/G/k/K` 与 `pdfimages` color space 用于颜色证据；RGB/ICC/Lab/indexed 标签本身不能证明像素是彩色还是全灰，未解码颜色一律 `not_determined`，从而让相应颜色检查 non_pass。`pdftoppm` 合成图不自动证明矢量或 PDF 页 alpha 保留，透明度另由真实 ExtGState/图像与像素证据约束。缺少必要 Poppler 命令时 `readable/render` 均不通过且无伪预览。

`ARTWORK_DISABLE_PYMUPDF=1` 仅用于测试强制走上述真实降级路径并模拟官方容器缺库；正常调用不需要设置。原 PyMuPDF 正路径、Matplotlib 导出及 TIFF/EPS 检查不变。完整 37 项集成测试及保留产物见 `SUBMISSION.md`。

### EPS

设置 `ps.fonttype` 并写出真实 EPS，稳定 Title/CreationDate 元数据。解析 `%!PS-Adobe-... EPSF-...`、数值 BoundingBox/HiResBoundingBox、showpage/EOF、`%%EndProlog` 后的有效页面操作符、selectfont/scalefont 字号、setlinewidth 和实际颜色操作符。字体字典中的线条不会被冒充为可见页面内容。

内嵌 Type 3 或 Type 42 字体通过实际 `/FontName`、`/FontType`、CharStrings/CharProcs/sfnts/FontMatrix 等字体字典证据记录，不把只有资源名的外部字体说成已嵌入。

若 `gswin64c/gswin32c/gs` 或 `GHOSTSCRIPT` 存在，使用 `-dSAFER` 实际渲染并打开结果。若不可用，`render.pass=false`、状态为 `limitation/non_pass`，EPS 总 `all_pass=false`。语法可读不等于渲染已验证。

## 4. 完整性与原生图像证据

画布 draw 后检查可见非空 Text（含标题、轴标题、刻度、图例文字及文本）与 Legend window extent 的越界；文本重叠是明确记录的阈值启发式，不作为人类审美结论。TIFF/PDF 对实际像素的边缘内容作检查，PDF 另有真实渲染。不会为了消除溢出证据而设置 tight crop 或裁去文字。

对 `AxesImage` 记录原生 array pixels、显示物理尺寸和 native effective DPI 来源；PDF 亦重开内嵌图像测量。画布 DPI 提升不创建原图细节，若要求超过原生能力会 non_pass。表现层灰度转换不改 RGB 科学图像数组，因此彩色内嵌图像会让灰度要求真实失败。

## 5. 输出收据与复验

核心运行输出：

- 精确需求名的 TIFF/PDF/EPS；
- `preflight.json`：规范化要求、逐项来源映射、checks、独立文件实测、源布局证据、哈希和限制；
- `preview.png`：有实际解码/渲染能力时的运行预览，不属于 Skill 提交内容；
- `run_audit.json`：版本、输入/输出 SHA-256、表现层操作和不带个人路径的复现命令；
- `result.json`：基本结果与动态合同所需产物链接。

每个 check 具有 `required`、`measured`、`pass`；顶层 `all_pass` 和 `technical_all_pass` 是全部 check 的逻辑 AND。`visual_review=pending` 独立保留，不能把启发式技术通过宣传成人工目检通过。文件缺失/不可读/不确定不能用 `null` 测量搭配 `pass=true` 掩盖。

独立复验接口：

```text
python verify_export.py <requirements.json> <output_dir>
```

实际路径为 `resources/verify_export.py`。它重新规范化要求、计算目标 SHA-256、重开解码/渲染、重算 measurement 和 checks，并把差异写入 `verify.json`。目标被替换为伪文件或 preflight 数值被修改会产生 mismatch；原 preflight 不被复验器覆盖。该一致性检测不是防共同篡改全部文件的密码学签名。

## 6. Harbor 动态合同与复现

`resources/harbor_case.py` 是 stdlib 适配器，支持 `inspect/finalize/selftest`。核心导出在相邻 `/input`、要求文件目录或 `HARBOR_CASE`/`HARBOR_TASK` 环境变量指向真实 case/task 时自动收尾；之后再次 finalize 可纳入 `verify.json`。合同字段能由现有产物精确/合理语义绑定时使用相对路径，无法绑定则保留 `null`、列入 `unresolved_contract_fields` 并强制 partial；不同 `case_id` 直接报错。

TIFF/PDF/EPS 使用固定元数据，运行审计保存输入及输出哈希。相同环境、输入和配置下可通过原始三个位置参数复现；不要把含个人绝对路径的命令写入 Skill。文本 `examples/requirements_*.json` 分别覆盖 RGB/LZW TIFF、CMYK/LZW TIFF、透明 RGBA/Deflate TIFF、Type 42 矢量 PDF、Type 3 EPS，均配合 `examples/synthetic_plot.py` 的纯合成数据使用。

提交包只含文本，不放预生成图片、预览、PDF、EPS、检测报告或临时缓存。本地验证边界和实际测试记录见 `SUBMISSION.md`。

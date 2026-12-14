# 方法、依赖与适用边界

## 方法概述

解析器以 Poppler `pdftotext -bbox-layout` 的逐词坐标为输入，不直接采用其块顺序。主要步骤为：

1. **逐词保留**：保存每个词的原字符和 `[x0,y0,x1,y1]` 坐标，坐标单位为 PDF point，原点在页面左上角。Unicode 解码后的希腊字母、数学符号和上下标不被 ASCII 化。
2. **页眉页脚分离**：在页面顶部/底部 8% 区域识别跨页重复文本和独立页码。分离内容保留在 `running_furniture`，不会从证据中消失。短文档采用保守阈值，避免把正文误判为页眉。
3. **阅读顺序重建**：对每页正文执行递归 XY-cut。垂直空白带用于分栏，水平空白带用于分隔跨栏标题和段落；普通文本保留 Poppler 原始 `<block>` 边界，避免把另一栏正文并入题注。分栏后按左栏、右栏及纵向顺序输出。
4. **图中文字区域与题注核验**：以 Figure/Fig 题注为锚点，确定单栏或跨栏横向范围，向上排除正文、章节和前一题注，将符合稀疏短文本特征的坐标轴与图例标为 `figure_content`，不再送入表格识别。只有存在对应区域的图注才确认为 `caption`；无对应区域的短文本列为 `caption_candidates`，长段落保持正文。`figure_regions` 只覆盖文字标签，不代表完整图像边界。
5. **结构候选**：依据编号、常见章节名、题注前缀、数学符号和行内大间隙识别标题、章节、附录、题注、公式与表格候选。类别属于版面启发式结果，均保留原文和坐标供复核。
6. **表格网格**：先按基线重组同一物理行的 Poppler 行片段，再按显著水平间隙切分单元格，记录行列号、文本和单元格坐标。表头行数由首行是否含数字作保守推断；不自动臆测合并单元格或跨页合并。
7. **特殊字符与 OCR 降级**：XML 非法控制字符以对应 Unicode 控制图形（如 U+0001 → ␁）保留并标记。每页可提取词数低于阈值时，若 `pdftoppm` 和 Tesseract 同时可用，则只渲染这些页面并 OCR；OCR 结果标注为页面级文本，不伪造区块坐标。
8. **证据回链**：所有非 OCR 区块通过 `block_id` 关联物理页号、坐标和原始行；`document.md` 的来源注释与 `document.json` 使用同一标识。

## 运行依赖

- Python 3.10 或更新版本，仅使用标准库；
- Poppler 的 `pdftotext`，必须支持 `-bbox-layout`；
- 可选：Poppler `pdftoppm` 和 Tesseract OCR，用于文字层不足页面。

在 Debian/Ubuntu 上，依赖通常对应 `poppler-utils` 和可选的 `tesseract-ocr`；中文 OCR 还需要相应语言包。安装依赖需要环境所有者的授权，本 Skill 不会在解析时自行安装系统软件。也可用 `--pdftotext`、`--pdftoppm`、`--tesseract` 传入实际可执行文件路径。

实际版本不预先虚构，运行后查看 `run.json` 的 `tools`。可用以下命令自查：

```bash
python --version
pdftotext -v
pdftoppm -v
tesseract --version
```

## 输入与输出

必需输入是实际 PDF。推荐同时提供案例的 `case.json` 和任务说明，以便结果校验器检查字段。

```bash
python scripts/parse_pdf.py --pdf paper.pdf --out work/parsed --ocr auto
```

参数：

- `--min-words 10`：判定文字层不足的每页词数阈值；
- `--ocr never`：禁用 OCR，仅标注低文字层页面；
- `--lang eng`：Tesseract 语言，可设为环境已安装的语言组合；
- `--dpi 200`：OCR 页面渲染分辨率；
- `--timeout 180`：单个外部命令的超时秒数。

解析器成功或部分成功时退出码为 0，并生成 `document.json`、`document.md`、`layout.txt` 和 `run.json`。输入不存在、Poppler 失败、依赖缺失或全文无法解析时返回非零；具体原因写入标准错误，已能生成的运行记录写入 `run.json`。

结果校验器：

```bash
python scripts/check_result.py --case case.json --result output/result.json --parsed work/parsed/document.json
```

它检查案例标识、契约字段、运行状态、证据定位、区块存在性、不确定性和变更记录。它不打分，也不能证明科学答案正确。

## 适用范围

适合具有可提取文字层的科研论文、技术报告和书籍章节，尤其适合需要双栏阅读顺序、逐段证据定位和原文符号保留的任务。OCR 路径用于少量扫描页或文字层缺失页的降级恢复。

## 已知限制

- 递归 XY-cut 对常规单栏、双栏和含跨栏标题的版面有效，但复杂嵌栏、边注密集、文本绕图和非规则排版仍需页面图像复核。
- 图中文字检测依赖题注锚点和文字密度，可能漏掉无文字图片、照片或纯矢量图；`figure_regions` 不是像素级图像边界，正文中的图号引用仍需结合上下文复核。
- 表格网格依赖可见文本之间的大间隙；无线表、多层表头、合并单元格、多线行和跨页续表不能仅凭该网格认定为已正确还原。所有表格候选默认 `needs_review=true`。
- 公式按原文字符和结构位置保留，不保证自动恢复完整 LaTeX 语义。
- OCR 质量受分辨率、语言包和扫描质量影响；页面级 OCR 不提供可靠阅读顺序或精确坐标。
- PDF 可见页码与物理页号可能不同；结果中的 `page` 始终为从 1 开始的物理页号。
- 页眉页脚识别是保守启发式，极短文档或每页都重复的正式正文可能需要人工复核 `running_furniture`。

## 最小自查

先运行不依赖 PDF 的回归测试：

```bash
python -m unittest discover -s tests -p "test_*.py"
```

再检查实际解析结果：

1. `run.json.status` 不是未解释的 `failed`；
2. 总页数与 PDF 阅读器一致；
3. 选取一处跨栏位置和一处跨页位置，对照页面图像或 `layout.txt`；
4. 关键数值回到表格单元格或正文区块，不引用摘要中的同义转述代替原值；
5. `uncertainties` 中的项目在最终答复中没有被隐去。

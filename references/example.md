# 最小调用示例（示意，非正式案例结果）

以下展示接口和完整流程，不对应平台固定案例，也不是正式测试输出。

## 输入

- `paper.pdf`：一篇具有文字层的科研论文；
- `case.json`：包含 `"case_id": "demo-local-001"`，并要求字段 `answer`；
- 问题：论文在哪一页给出了某个实验参数？

## 调用

```bash
python scripts/parse_pdf.py --pdf paper.pdf --out work/parsed --ocr auto
# 阅读 work/parsed/document.json，核对参数所在区块与页面后编写 output/result.json
python scripts/check_result.py --case case.json --result output/result.json --parsed work/parsed/document.json
```

## 示意输出

```json
{
  "case_id": "demo-local-001",
  "example": true,
  "answer": "示意：参数位于物理第 4 页的实验设置段；实际值必须读取原文后填写。",
  "status": "partial",
  "sources": [
    {
      "block_id": "p0004-b002",
      "page": 4,
      "bbox": [50.0, 220.0, 300.0, 260.0],
      "quote": "<此处应为实际原文短引>"
    }
  ],
  "uncertainties": ["这是接口示例，未读取任何实际论文，因此不能作为案例答案。"],
  "source_pdf": {"sha256": "<实际解析后填写>"},
  "artifacts": [{"path": "document.md", "kind": "structured_extraction"}],
  "change_records": []
}
```

正式结果不得保留 `"example": true`、占位符或示意值；校验器会拒绝将示例作为实际案例结果。

# 调用、数据格式与最小示例

版本 1.0.0。维护方式：修改术语表后重新 prepare 并复核受影响段；修改脚本后重跑本地行为检查。核心依赖 Python 3.10+ 标准库，无 API 密钥或翻译模型依赖。翻译与语义审阅使用正在调用本 Skill 的 Agent；prepare/finalize 不会自动生成译文。

## 从真实材料到来源清单

已有可信的逐段 JSON 可直接进入 prepare。PDF 可先生成逐页候选：

```bash
python -c "import pypdf; print(pypdf.__version__)"
# 如果缺失，先检查 environment/resources.yaml 中的固定运行环境；允许安装时：
python -m pip install -r "$SKILL_DIR/requirements-pdf.txt"
python "$SKILL_DIR/scripts/source_adapter.py" \
  --input /input/material.pdf --output /app/work/source.raw.json \
  --source-language en --target-language zh-CN
```

可用 `--pages 1,2,5` 指定物理页。适配器退出 2 表示输出有待审项，不代表提取过程崩溃。逐页渲染实际 PDF，检查正文、图注、表内文字、公式与顺序；由 Agent 将原始候选整理成 `segments.json`，保留原始文件和修正依据。缺失文字层不会自动 OCR，扫描页必须另用可用工具读取并注明方法，否则保留不确定性。TXT/MD 输入按空行分块，locator 使用原始码点偏移；不能假装有 PDF 页码。

## 最小完整示例（合成示意，非正式案例）

把以下输入存为工作目录下 `segments.json`：

```json
{
  "source_id": "example-only",
  "source_language": "en",
  "target_language": "zh-CN",
  "segments": [{
    "id": "s1",
    "kind": "paragraph",
    "text": "The catalyst increased the rate by 12.5% [1].",
    "locator": {"paragraph": 1}
  }],
  "uncertainties": [],
  "changes": []
}
```

把词表存为 `glossary.json`：

```json
{"terms":[{"source":"catalyst","target":"催化剂","aliases":[],"case_sensitive":false}]}
```

运行 prepare：

```bash
python "$SKILL_DIR/scripts/translation_workflow.py" prepare \
  --source /app/work/segments.json --glossary /app/work/glossary.json \
  --output-dir /app/work/prepared --max-chars 5000
```

准备结果包括：

- `prepared.json`：实际来源、原文快照、哈希、词表、定位和保护项。不要编辑它。
- `batches.json`：`batches[].units[].protected_text` 为实际待翻译单元，`tokens` 说明每个 token 的 source/replacement。`context_only` 只提供相邻语境，不输出其译文。`over_budget` 表示单段太长，须据原文拆分或调整请求预算；字符限额只统计被保护正文，不含 JSON/上下文开销。
- `translations.template.json`：全部段 ID、空译文和待审状态的可编辑模板，包含当前源与准备版本的哈希。保留顶层哈希，将模板复制为 `/app/work/translations.json`。

先用空模板调用 finalize，保存诚实的未完成产物，再逐批翻译。读实际 prepared/batches 后编辑模板；此示例正文通常为 `The ⟦P0001⟧ increased the rate by ⟦P0002⟧ ⟦P0003⟧.`，token 编号以实际输出为准。保留顶层模板字段，把 s1 条目改为：

```json
{
  "id": "s1",
  "target": "⟦P0001⟧使速率提高了⟦P0002⟧ ⟦P0003⟧。",
  "review": {
    "status": "reviewed",
    "notes": ["合成示例：术语遵循词表，保留变化方向、数值和引用。"],
    "relations": [{
      "kind": "quantitative_relation",
      "source_quote": "increased the rate by 12.5%",
      "target_quote": "使速率提高了12.5%"
    }]
  }
}
```

公式、引用和数字单位按 token 原样保留。`relations` 的短引使用**恢复 token 后**的实际源文/译文，脚本会检查短引确实存在，但不会自动判断其语义。

```bash
python "$SKILL_DIR/scripts/translation_workflow.py" finalize \
  --prepared /app/work/prepared/prepared.json \
  --translations /app/work/translations.json --output-dir /app/output
```

示意结果：s1 的原文与“催化剂使速率提高了12.5% [1]。”对齐；`qa.json` 标记结构检查及 Agent 审阅声明。此例演示接口，不证明真实文献翻译质量或平台得分。

## 输出、状态与末端契约

通用 `result.json` 包含 `case_id`、`status`、`input`、`main_result.bilingual`、`sources`、`uncertainties`、`changes`、`quality_summary` 与产物位置。每段含 `id/source/target/locator/review/status`；无效或未译段 target 为 null，尝试文本可保留为 attempted_target，不冒充完成。主结果保留使用的术语表。

`qa.json` 记录段落覆盖、保护 token、来源完整性、引用/公式/数字增项及 Agent 审阅声明。覆盖率是“有有效结构译文的段数/所需段数”，**不是语义准确率**。术语约束只针对识别到的词表匹配项，不证明译名学术上正确。

退出码：prepare 0 表示生成成功；finalize 0 表示通用检查和审阅声明齐全，2 表示部分完成或无法判断，1 表示输入/完整性失败。输入失败时读 `diagnostic.json`；旧产物可能已过期，应根据本次诊断重跑，不能把旧成功文件当新结果。

正式案例调用 finalize 时增加 `--case /input/case.json`。脚本保留真实 case_id 与原契约，但设置 `contract_status=pending_agent_mapping`。**Agent 随后必须落实实际契约全部字段和类型**，包括嵌套字段、必需项和状态枚举，不能把复制的 output_contract 当作完成。先备份通用结果为 `canonical_result.json`，再写最终契约要求的 `result.json`。严格契约的附加诊断放在 `qa.json`；没有原文支持的字段使用契约允许的缺失表达并注明原因。若原契约是 JSON Schema，使用平台实际可用的验证器验证；其他形态按原说明逐字段检查。不要臆造契约。

`bilingual.md` 与 `bilingual.html` 是可编辑双语产物。HTML 自包含、无外部脚本或远程资源，支持浏览器查看与打印。若任务要求额外 PDF/Office，需另行真正生成并渲染核对。

## 修复与续译

根据 qa 的 segment_id 回到源文。缺段只补该段；重复/未知 ID 先纠正对齐；丢失/多余 token 回读实际 tokens；源快照或词表改变要重新 prepare，并重新绑定最新模板哈希、检查旧译文，不能只把新哈希贴到未经复核的旧译文。术语歧义优先调整短语粒度；不得为消除诊断删除科学限定条件。

对无法完成的页、表格或公式列出具体位置、失败原因和可接管动作。运行预算不足时先保存已译部分和剩余 ID，不将部分结果标成全篇成功。

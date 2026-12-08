# 数据画像与字段语义（V1.9 阶段 A）

## 目标

为通用 AI 数据分析建立可信的数据画像和可持久化的字段语义层。阶段 A 不修改 SQL Agent 推理流程，也不生成通用数据总览；它为后续阶段 B 提供数据基础。

## 处理流程

1. CSV / XLSX 导入并生成独立 SQLite 数据库。
2. 在本地 SQLite 数据库上计算数据画像。
3. 根据字段名称、存储类型和数据分布生成语义建议。
4. 高置信度建议自动应用；中置信度建议等待用户确认；低置信度字段保持未分类。
5. 用户可以修改字段角色、单位和指标聚合方式，配置保存在当前数据源旁边。

画像计算不调用模型服务，不把原始样本发送给模型，也不保存字段样本值或 Top-N 原始值。

## 数据画像字段

每张表：

- row_count：实际记录数。
- column_count：字段数。
- null_cells：空值单元格总数。
- null_ratio：空值单元格占比。

每个字段：

- storage_type：SQLite 存储类型。
- non_null_count / null_count：非空和空值数量。
- null_ratio：字段空值率。
- distinct_count / distinct_ratio：精确唯一值数量及其比例。
- minimum / maximum：仅对已自动应用或用户确认的数值指标计算最小值和最大值；标识符、状态码及待确认字段不暴露数值范围，避免将个人编码作为统计范围展示。
- date_parse_count / date_parse_ratio：文本值的日期解析数量及成功率。

画像基于当前导入限制执行：文件最大 10 MiB、每张表最多 50,000 行、最多 100 列、最多 1,000,000 个单元格。唯一值数量使用 SQLite COUNT(DISTINCT ...) 计算；日期解析只在本地执行。

## 语义角色

| 角色 | 含义 |
|---|---|
| time | 时间维度 |
| dimension | 分类维度 |
| measure | 数值指标 |
| identifier | 标识符 |
| status | 状态或枚举状态 |
| geo | 地理维度 |
| text | 描述性文本 |
| boolean | 布尔字段 |
| unknown | 用户明确确认的未分类字段 |

### 置信度规则

- confidence >= 0.90：status=auto，角色自动应用。
- 0.60 <= confidence < 0.90：status=needs_confirmation，只提供建议，不自动应用。
- confidence < 0.60：status=unclassified，不赋予业务角色。

置信度是规则评分，不是统计概率；评分由字段命名线索、存储类型和数据特征共同决定。它用于决定是否自动应用建议，不代表业务语义的客观概率。

role 是当前已应用角色；suggested_role 是系统建议。对于待确认字段，role 保持 null，避免把推测伪装成事实。

字段名后缀可以提供有限单位提示，例如 _ms → ms、_kg → kg。这类提示不会自动写入已确认的 unit。不会仅凭 amount、price 等字段名推断货币。

聚合方式只提供候选建议，不作为用户确认结果。sum、avg 等聚合配置必须明确保存；非 measure 字段不会保留聚合方式。

## 持久化

- 导入数据源：<source-id>/profile.json。
- 内置演示数据源：sources/.demo-profile.json。
- 原始 meta.json 和 SQLite 数据库格式不变。
- 缓存使用 SQLite 文件大小与修改时间作为数据签名；签名变化或画像版本变化时重新计算。
- 重新计算时，按表名和字段名保留用户已确认的语义配置。
- 画像文件使用临时文件写入后原子替换。

## API

### GET /api/sources/{source_id}/profile

返回当前数据源的全部表画像及字段语义。支持内置演示数据源和已归档数据源。

### PUT /api/sources/{source_id}/semantics

请求示例：

    {
      "updates": [
        {
          "table": "events",
          "column": "latency_ms",
          "role": "measure",
          "aggregation": "avg",
          "unit": "ms"
        }
      ]
    }

每次更新必须提供表名、字段名，并至少提供角色、聚合方式或单位之一。角色字段可以省略：只有显式提交角色时才标记为 source=user、status=confirmed；仅修改单位不会把待确认建议自动变成已确认角色。聚合方式仅允许用于已应用或已确认的 measure 字段，可选值为 sum、avg、min、max、count、count_distinct、none。单位最多 32 个字符。用户确认结果会保留原始自动识别建议和置信度供审计。

两个接口沿用现有本机访问与跨站请求保护策略；写接口必须使用 JSON。

## 当前限制

- 语义识别是保守的规则推断，不等同于理解业务定义。
- 字段名、存储类型和数据分布无法证明金额币种、指标口径或外键关系。
- 时间戳数值的单位不自动猜测。
- 阶段 A 不创建跨表关联，不改变 SQL Agent 的 Schema 读取与查询能力。
- 阶段 B 才会消费已确认的语义配置生成动态 KPI、筛选器和图表。

## 验收覆盖

- 常见字段角色识别：标识符、时间、指标、状态、分类、地理、布尔。
- 空值率、唯一值数量、数值范围和日期解析率。
- 中置信度字段可以显式采用建议。
- 用户确认的角色、单位和聚合方式在重新创建 SourceStore 后仍然存在。
- 演示数据源语义配置通过独立 sidecar 保存。
- 未知字段或不存在的字段不能被写入。
- 浏览器测试覆盖字段画像展示、语义编辑、保存和刷新持久化。

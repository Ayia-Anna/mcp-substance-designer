# 材质配方工具的 Token 开销

当前目录的 28 个子图分别读取详情、更改一个公开参数并预检。两条路径的编译载荷逐项一致。计数使用 `o200k_base`。

| 调用路径 | 请求与返回合计 | 单项中位数 |
|---|---:|---:|
| `sd_get_recipe` 完整详情与 `sd_build_graph_batch` | 81,804 | 2,592 |
| `sd_get_recipe(detail="summary")` 与 `sd_apply_recipe` | 9,803 | 348 |

每个子图取第一个可调参数的上限，默认已在上限时取下限。手动展开 DSL 时同步更新关联参数。脚本核对节点、参数、连线和布局。默认列表首屏 5 条，返回 174 Token。遍历 6 页共返回 1,012 Token，未计翻页请求。

## 组合预检

每条路径都只计算一次预检的请求与返回。手动路径的 DSL 由同一组合函数展开。结果可用于核对编译一致性，不能衡量美术效果。

| 子图 | 展开 DSL | `sd_compose_recipes` |
|---|---:|---:|
| `pooled_finish` + `island_splits` | 2,474 | 265 |
| `seated_caps` + `source_trails` | 2,496 | 211 |
| `broken_contour` + `pressed_borders` + `interrupted_trim` | 4,678 | 296 |

## 复测

在安装了本项目服务端依赖和 `tiktoken` 的 Python 环境中，从仓库根目录运行[基准脚本](../../scripts/benchmark_recipe_tokens.py)。将示例路径改成本机 Designer 的内置资源目录。

```powershell
python scripts/benchmark_recipe_tokens.py --packages "<Designer 安装目录>/resources/packages" --out "$env:TEMP/recipe-tokens.json"
```

- 脚本实际调用 MCP 工具处理器，使用固定空图和空节点尺寸响应代替 Designer RPC。全程使用 `dry_run=true`。结果不含搜索、授权、提交写入、图片、模型推理和界面交互。工具定义单独统计。
- 从模型角度，输入指工具返回的文本，输出指模型提交的工具名与参数。请求按紧凑 JSON 的 `name` 和 `arguments` 计数，响应只计一次文本，跳过 `structuredContent` 和 JSON-RPC 封装。实际账单还取决于客户端和缓存行为。
- 上表使用 Designer 15.1.3、MCP Python SDK 2.4.1、tiktoken 0.14.0 和 `o200k_base`。复测默认遍历当前目录中的全部配方。可通过 `--src "<另一份源码>/packages/sd-mcp-server/src"` 指定服务端。比较不同运行结果前，核对版本、`encoding`、`recipes`、`catalog_sha256` 与 `plans_sha256`。
- `mode="apply"` 时，顶层 `total` 为配方调用合计，`manual.total` 为展开 DSL 合计。`rows` 按配方记录两条路径的 Token 数和共同的编译摘要。未注册 `sd_apply_recipe` 的旧服务端仅返回 `mode="legacy"` 的展开路径结果。

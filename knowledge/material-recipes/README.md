# 材质子图索引

用 `sd_list_recipes` 查询[可编辑子图](./recipes.json)的分类和参数。用 `sd_search_knowledge` 检索技法、诊断和[组合定义](./materials.json)。两份目录共用检索索引。只有当前目录实际包含的基底与图层才能用于建图。

## 预览与接口

下表链接到 160×160 的离线灰度缩略图。白色表示所示通道的数值高。[预览清单](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/index.json)的 `port` 指明通道。修改输入或参数后需要重新预览。

| 分类 | 默认输出预览 |
|---|---|
| 木材 `wood` | [`grain_deflection`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/grain_deflection.png) |
| 织物 `fabric` | [`loop_pile_relief`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/loop_pile_relief.png) · [`stitch_turns`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/stitch_turns.png) |
| 铺装和瓦面 `masonry` | [`pooled_finish`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/pooled_finish.png) · [`fluted_courses`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/fluted_courses.png) |
| 地形 `terrain` | [`split_terraces`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/split_terraces.png) · [`scattered_chips`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/scattered_chips.png) |
| 有机形态 `organic` | [`branching_ridges`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/branching_ridges.png) · [`meadow_strokes`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/meadow_strokes.png) · [`immersion_boundary`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/immersion_boundary.png) · [`cupped_lobes`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/cupped_lobes.png) · [`bent_ribbons`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/bent_ribbons.png) |
| 工业部件 `industrial` | [`seated_caps`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/seated_caps.png) · [`recessed_lattice`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/recessed_lattice.png) · [`banded_stock`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/banded_stock.png) |
| 风格化 `stylized` | [`broken_wash`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/broken_wash.png) |
| 特效 `effects` | [`buried_fractures`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/buried_fractures.png) · [`advancing_front`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/advancing_front.png) · [`broken_contour`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/broken_contour.png) · [`source_trails`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/source_trails.png) |
| 表面处理 `finishes` | [`pressed_borders`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/pressed_borders.png) · [`creased_film`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/creased_film.png) · [`island_splits`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/island_splits.png) · [`interrupted_trim`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/interrupted_trim.png) · [`outside_band`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/outside_band.png) · [`crest_polish`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/crest_polish.png) · [`through_cut`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/through_cut.png) · [`island_shift`](../../packages/sd-mcp-server/src/sd_mcp_server/recipes/thumbnails/island_shift.png) |

- `sd_get_recipe(recipe_id="pooled_finish", thumbnail=true)` 返回单张预览和元数据。用 `detail="summary"` 查看控制项、可连接输入和输出。
- `sd_apply_recipe` 用于单个组件。先用 `dry_run=true` 检查节点库和参数。关联控制项会同步更新 `linked_refs` 指定的节点。
- `sd_compose_recipes` 一次组合 2 到 8 个子图。按上游到下游排列，检查返回的 `links`。多个来源匹配时须明确指定连接。闭合分区的 `unit_mask` 可接 `tile_mask`，分区色值 `tile_id` 只表示身份。
- `sd_plan_material` 检查基底、图层和输出用途。需要环境光遮蔽时请求 `ambientocclusion`，从最终高度生成。检索到通用技法并不表示存在同名材质。

## 维护

编辑目录后，在仓库根目录用项目 Python 同步数据和索引。修改子图后用 Designer 命令行工具更新缩略图。删除子图时同时移除对应的 PNG，并检查依赖它的材质、组合、文档与测试。

```powershell
python scripts/sync_knowledge.py
python scripts/build_vector_index.py
python scripts/recipe_previews.py --designer-dir "<Designer 安装目录>"
python scripts/sync_knowledge.py --check
python scripts/build_vector_index.py --check
```

[测试配置](../../README.md#4-run-tests) · [原生渲染回归](../../tests/integration/test_recipe_atlas.py) · [工具消息开销](./benchmark.md)

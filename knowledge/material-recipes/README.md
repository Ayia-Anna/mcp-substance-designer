# 材质子图 Recipe 索引

[配方源文件](./recipes.json)包含 64 个可编辑子图，分为 12 类。每个配方都提供中文别名、可调参数、建议范围和 `outputs` 端口映射。Agent 可先搜索再读取单个配方，无需把整份 JSON 放入上下文。

## 预览

源码压缩包省略了本文的历史插图。可在 [GitHub 上查看完整图表](https://github.com/Ayia-Anna/mcp-substance-designer/blob/main/knowledge/material-recipes/README.md)。

64 个配方都提供 160×160 灰度 PNG。调用 `sd_get_recipe(recipe_id="brick_wall_height", thumbnail=true)` 获取一张图片和简短说明，追加 `detail="summary"` 可同时查看输入、输出和参数。搜索、分页和普通详情均不带图。离线样图展示 `thumbnail.port` 指定的通道。高度转贴图、AO/曲率和缝隙污垢三个配方使用 `hull_access_panels` 作为示例高度源，见 `thumbnail.sample_height`。查看覆盖参数或多配方组合的实际结果仍需渲染目标图。

开发者修改配方后先同步知识库，再用装有服务端依赖的 Python 执行 `python scripts/recipe_previews.py --designer-dir "<Designer 2025 安装目录>"`。服务端发现图结构、参数或 PNG 与记录不一致时返回 `PREVIEW_UNAVAILABLE`，可以不带图重试。

下图展示早期版本中 20 个子图的首个输出。部分配方已更新，当前默认效果请以 `sd_get_recipe` 返回的缩略图为准。拼图由 Designer 2025 自带的 SAT 编译并渲染为 256×256 灰度图后缩小排版。白色表示高值。颜色分区、发光、湿润等遮罩需要下游着色。

![20 个材质子图首个输出](./atlas.png)

| 预览顺序 | Recipe ID | 建议用途 |
|---|---|---|
| 01 | `cel_cloud_bands` | 卡通云层。用 palette 接三到五色渐变，opacity 控制轮廓。 |
| 02 | `atlas_contour_lines` | 地图等高线。把自有高度图送入分阶节点，ink 用作描线。 |
| 03 | `facet_crystal_planes` | 低多边形宝石。用面片值选色，单独调节高光边。 |
| 04 | `carved_woodcut_grain` | 木刻版画。用黑墨叠在暖色纸张或木板上。 |
| 05 | `dragon_scale_armor` | 鳞甲、扇形屋瓦。用高度做浅浮雕，用分阶图给尖端提色。 |
| 06 | `glass_leaded_mosaic` | 彩窗与马赛克。玻璃按块取色，铅条单独控制金属度。 |
| 07 | `manga_speed_hatching` | 漫画速度线。用 ink 控制墨色覆盖，soft 控制底层晕染。 |
| 08 | `lava_emissive_fissures` | 熔岩、魔法裂隙。亮芯和外晕分开着色。 |
| 09 | `foam_shallow_water` | 浅海泡沫。乘岸线距离遮罩可限制浪花范围。 |
| 10 | `portal_swirl_ribbons` | 漩涡能量丝。传送门可再乘圆形遮罩。 |
| 11 | `frost_ice_shards` | 冰晶玻璃。用 roughness 控制磨砂感，mask 控制白霜。 |
| 12 | `rain_runoff_mask` | 玻璃、水泥墙雨痕。沿 wet 区域降低粗糙度。 |
| 13 | `hex_energy_shield` | 科幻蜂窝护盾。能量线、模糊光晕、板面独立输出。 |
| 14 | `vent_diamond_grille` | 菱形通风网。opacity 用于裁切，height 用于金属丝起伏。 |
| 15 | `hull_access_panels` | 舰体检修板。接缝与每块板的明度分开控制。 |
| 16 | `foil_crumpled_relief` | 金箔、铝箔包装。压低法线强度，以粗糙度区分折痕。 |
| 17 | `marble_vein_inlay` | 大理石、玉石、金色镶嵌。主脉和渗色分层。 |
| 18 | `paper_handmade_pulp` | 手工纸、水彩底纸。用低振幅高度保留纤维。 |
| 19 | `moss_patch_clusters` | 苔藓群落。与缝隙遮罩相乘，限制生长位置。 |
| 20 | `coral_porous_skeleton` | 珊瑚骨架与海绵。孔洞着色和表面起伏分离。 |

## Agent 调用示例

1. 调用 `sd_list_recipes(query="风格化 发光")`。空格分隔的关键词需要同时命中。按 `category="stylized"` 只查插画类，按 `query="stylized"` 还能找到风格化特效。
2. 列表默认返回 5 条 `compact`，按相关性排序。下一次查询保留筛选条件，把 `next_offset` 传给 `offset`，返回 null 时结束。`count` 是本页条数，`total` 是匹配总数。`limit` 接受 1–20，compact、summary、full 每页分别最多 20、5、2 条。
3. 调用 `sd_get_recipe(recipe_id="lava_emissive_fissures", detail="summary")` 读取 controls 和 outputs。完整 DSL 只在自定义接线时需要。单条查询为兼容旧客户端默认仍返回 full。已知 ID 且沿用默认值时，可直接进入预检。
4. 在 authoring 工具集启用 `sd_apply_recipe`。刷新内置节点目录，读取目标图的 graph_id 和 revision。以下是预检参数示例，替换目标句柄和版本号后使用。

```json
{
  "recipe_id": "lava_emissive_fissures",
  "graph_id": "<graph_id>",
  "expected_revision": "<revision>",
  "overrides": {"lava_breaks.edge_width": 3.0},
  "dry_run": true
}
```

5. overrides 只接受 controls 中声明的键、数值类型和范围。确认计划有效且没有未验证项后，保留原参数，改用 `dry_run=false` 并传入唯一 `operation_id`。多个 Designer 实例同时运行时传入 `instance_id`。提交后 `outputs` 的值可直接填入下一批连线的 `from`，使用新 revision。应用只建立子图，不会自动连接既有材质输出。
6. 需要修改结构时，用 `detail="full"` 取回配方，将 batch_dsl 内的字段展开传给 `sd_build_graph_batch`。拼接前处理重复引用、占位输入和已占用端口。

[查看 40 个模板的 Token 对照实测](./benchmark.md)

## 多配方自动接线

使用 `sd_compose_recipes` 将 2–8 个配方放入一次批量建图。先刷新节点目录并取得图版本，然后按上游到下游的顺序提交预检。

```json
{
  "recipes": [
    {"recipe_id": "brick_wall_height", "alias": "wall", "overrides": {"brick_tiles.x_amount": 6}},
    "surface_dirt_cavity_mask",
    "moss_patch_clusters"
  ],
  "graph_id": "<graph_id>",
  "expected_revision": "<revision>",
  "dry_run": true
}
```

预检应返回 `r2.height ← wall.height` 和 `r3.dirt_mask ← r2.dirt_mask`。苔藓的 `mask` 乘以污垢遮罩，保留自身高度输出。默认别名按位置为 r1、r2 等。核对 `parts`、`links`、`outputs`、警告和冲突后，沿用相同参数与版本，指定唯一 `operation_id` 和 `dry_run=false` 提交。结果中的 `outputs["r3.mask"]` 可用于后续批次。

- 自动接线只使用 summary 中声明的 inputs。高度可来自 height 或 rust_height，能驱动 PBR 贴图、AO/曲率、缝隙污垢、边缘磨损和地图等高线。接入时会移除声明为 replace 的占位节点，不能同时覆盖该节点参数。AO/曲率和缝隙污垢要求提供高度。
- 多个高度来源时，用 `links={"r3.height":"r1.height"}` 指定目标与来源。设 `auto_wire=false` 只执行显式连线。未连接的独立配方会在预检中提示。任意节点接线仍用 `sd_build_graph_batch`。
- 织物参数 `weave_gen.gap` 的标量覆盖会同步设置两个方向。金属磨损按默认细胞高度重新校准了 `wear_mask_levels.levelinlow`，新范围为 0–0.01。旧调用需调整该值。

下表保留旧版组合的 256×256 渲染和当时的预检开销。砖墙的结构和默认参数已更新，当前结果请以实际预检和渲染为准。表中仅统计一次预检请求和文字返回，使用 `o200k_base`。当时两种路径的编译结果哈希相同，未计查找、工具定义、图片、写入和模型推理。运行[基准脚本](../../scripts/benchmark_recipe_tokens.py)查看 `compositions`。

| 龙鳞 → 等高线 ink | 砖墙 → PBR roughness | 砖墙 → 污垢 → 苔藓 mask |
|---|---|---|
| ![龙鳞描线](./composed-scales.png) | ![砖墙粗糙度](./composed-brick.png) | ![苔藓分布](./composed-moss.png) |
| 手写批次 438 → 组合 199 | 743 → 229 | 1213 → 238 |

## 进一步手动组合的思路

- **雨后石墙**。用 `stone_wall_blocks_height` 的 height 驱动 `surface_dirt_cavity_mask`，以 dirt_mask 限制 `moss_patch_clusters` 的 mask，再用 `rain_runoff_mask` 的 wet 调节粗糙度。
- **手绘木版画**。将 `carved_woodcut_grain` 的 ink 与 `paper_handmade_pulp` 的 mask 组合，用纸张 height 做细微凹凸。
- **科幻装甲**。将 `hull_access_panels` 的 height 接入 `pbr_height_to_ao_curvature`，用 convexity 做边缘涂装，再将 `hex_energy_shield` 限制在选定面板内。

## 维护与参考

编辑源文件后运行 `python scripts/sync_knowledge.py`。本机命令行验证方法见[根目录说明](../../README.md#4-run-tests)。[集成测试](../../tests/integration/test_recipe_atlas.py)从库节点和端口生成临时 SBS，再用 SAT 编译、渲染。它验证灰度输出尺寸与变化，无法代替 Designer 内部的真实建图和艺术验收。

风格化方向参考 Adobe 的 [Stylized Art 材质分类](https://www.adobe.com/products/substance3d/magazine/stylized-art-a-starter-kit-of-100-materials.html)。分阶与切面分别参考 [Quantize Grayscale](https://experienceleague.adobe.com/en/docs/substance-3d-designer/using/substance-graphs/nodes-reference-for-substance-graphs/node-library/filters/adjustments/quantize-grayscale) 和 [Triangle Grid](https://experienceleague.adobe.com/en/docs/substance-3d-designer/using/substance-graphs/nodes-reference-for-substance-graphs/node-library/texture-generators/patterns/triangle-grid)。新增配方自行编排节点与参数，依赖本地安装的内置库。

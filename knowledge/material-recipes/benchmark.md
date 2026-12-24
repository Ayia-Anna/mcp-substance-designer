# Recipe Token 实测

以工作区修改前后两个版本的 MCP Server 为对照。使用同一份 40 个 Recipe、本机 Designer 2025 内置目录和相同的空图摘要。下表以模型视角计数，输入是工具返回的文本，输出是模型提交的工具名与参数。

| 工作流 | 优化前 | 优化后 | 降幅 |
|---|---:|---:|---:|
| 默认列表响应，40 条对 5 条 | 5,184 | 235 | 95.5% |
| 浏览全部 40 条，旧版摘要对新版 8 页 compact，响应合计 | 5,184 | 1,693 | 67.3% |
| 已知 ID，读取调参信息、修改一个参数并预检，平均输入 | 703.02 | 261.23 | 62.8% |
| 同一流程平均输出 | 400.88 | 76.70 | 80.9% |
| 同一流程 40 次输入和输出合计 | 44,156 | 13,517 | 69.4% |

整份工具定义的压缩 JSON 从 7,434 增至 7,565 Token，增加 131。客户端可能缓存或按需加载工具定义。默认列表只显示一页，翻页的请求成本不计入列表响应统计。compact 仅含标识、名称、分类和难度，summary 提供调参信息及输出映射，full 继续提供完整 DSL。

## 口径

- 实际调用 MCP Server 的工具处理器，以固定的空图和空节点尺寸响应代替 Designer RPC。每个模板把第一个可调参数设为范围上限，若已是上限则改用下限。
- 旧版调用 `sd_get_recipe` 和 `sd_build_graph_batch(dry_run=true)`。新版显式用 `sd_get_recipe(detail="summary")` 和 `sd_apply_recipe(dry_run=true)`。两边均为两次调用，未计搜索、授权、提交写入、模型推理或界面提示。
- 使用 tiktoken 0.14.0 的 `o200k_base`。请求计入紧凑 JSON 的 name 与 arguments，响应只计算一次文本内容，不重复计 structuredContent，也不计 JSON-RPC 封装。这是同口径的工具载荷测试，实际账单取决于客户端、模型分词器和缓存行为。
- 40 组编译后的提交载荷逐条一致，包含参数、节点、连线和布局。校验摘要为 `52f22dede4f516f5d24d0386e6b994386b9f22cbafc105ecab9e146a704086db`。
- 复测脚本为 [benchmark_recipe_tokens.py](../../scripts/benchmark_recipe_tokens.py)。在含服务端依赖和 tiktoken 的测试环境中，使用 `python scripts/benchmark_recipe_tokens.py --packages "<Designer安装目录>/resources/packages" --out new.json`。如有旧版源码，加 `--src "<旧版>/packages/sd-mcp-server/src"` 并指定另一个输出路径。脚本识别是否注册了 sd_apply_recipe。

## 分配方结果

| ID | 旧输入 | 旧输出 | 新输入 | 新输出 | 总降幅 |
|---|---:|---:|---:|---:|---:|
| `pbr_height_to_maps` | 826 | 391 | 332 | 78 | 66.3% |
| `pbr_height_to_ao_curvature` | 799 | 348 | 354 | 83 | 61.9% |
| `surface_dirt_cavity_mask` | 834 | 486 | 306 | 81 | 70.7% |
| `brick_wall_height` | 754 | 440 | 273 | 71 | 71.2% |
| `cobblestone_paving_height` | 1119 | 767 | 310 | 80 | 79.3% |
| `stone_wall_blocks_height` | 911 | 587 | 285 | 73 | 76.1% |
| `wood_planks_height` | 766 | 447 | 281 | 74 | 70.7% |
| `wood_bark_height` | 858 | 575 | 271 | 77 | 75.7% |
| `metal_edge_wear_mask` | 714 | 424 | 248 | 77 | 71.4% |
| `brushed_metal_anisotropy` | 843 | 484 | 313 | 84 | 70.1% |
| `metal_rust_patina_mask` | 752 | 426 | 266 | 78 | 70.8% |
| `fabric_weave_height` | 647 | 320 | 280 | 74 | 63.4% |
| `fabric_heavy_canvas_height` | 770 | 474 | 275 | 76 | 71.8% |
| `leather_grain_height` | 828 | 494 | 286 | 76 | 72.6% |
| `terrain_erosion_height` | 662 | 404 | 240 | 79 | 70.1% |
| `sand_dunes_ripples_height` | 818 | 544 | 256 | 81 | 75.3% |
| `cracked_mud_ground_height` | 859 | 510 | 307 | 76 | 72.0% |
| `plaster_stucco_wall_height` | 915 | 588 | 285 | 84 | 75.4% |
| `poured_concrete_wall_height` | 860 | 510 | 304 | 79 | 72.0% |
| `ceramic_wall_tiles_height` | 948 | 559 | 306 | 76 | 74.7% |
| `cel_cloud_bands` | 671 | 415 | 216 | 72 | 73.5% |
| `atlas_contour_lines` | 515 | 263 | 219 | 73 | 62.5% |
| `facet_crystal_planes` | 537 | 280 | 219 | 73 | 64.3% |
| `carved_woodcut_grain` | 618 | 347 | 242 | 81 | 66.5% |
| `dragon_scale_armor` | 541 | 279 | 221 | 73 | 64.1% |
| `glass_leaded_mosaic` | 604 | 331 | 231 | 74 | 67.4% |
| `manga_speed_hatching` | 629 | 351 | 240 | 77 | 67.7% |
| `lava_emissive_fissures` | 641 | 369 | 239 | 79 | 68.5% |
| `foam_shallow_water` | 629 | 368 | 228 | 73 | 69.8% |
| `portal_swirl_ribbons` | 586 | 321 | 229 | 75 | 66.5% |
| `frost_ice_shards` | 602 | 339 | 236 | 77 | 66.7% |
| `rain_runoff_mask` | 537 | 267 | 234 | 77 | 61.3% |
| `hex_energy_shield` | 553 | 258 | 245 | 74 | 60.7% |
| `vent_diamond_grille` | 520 | 262 | 227 | 75 | 61.4% |
| `hull_access_panels` | 635 | 332 | 249 | 77 | 66.3% |
| `foil_crumpled_relief` | 519 | 258 | 235 | 76 | 60.0% |
| `marble_vein_inlay` | 563 | 279 | 250 | 79 | 60.9% |
| `paper_handmade_pulp` | 550 | 283 | 233 | 74 | 63.1% |
| `moss_patch_clusters` | 597 | 333 | 236 | 74 | 66.7% |
| `coral_porous_skeleton` | 591 | 322 | 242 | 78 | 65.0% |

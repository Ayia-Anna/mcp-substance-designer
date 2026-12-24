<!-- Generated from knowledge/ (digest: 6d9062c31277) by scripts/sync_knowledge.py. Do not edit directly. -->

# Substance Designer PBR Procedural Material Best Practices

## 1. Height-First Procedural Pipeline

Always build procedural PBR materials from **structure to surface**:

1. **Macro Silhouette (Height)**: Primary tiles, bricks, planks, stone slabs, or fabric weave (`Tile Generator` / `Tile Sampler` / `Shape` / `Splatter`).
2. **Meso Breakup (Height)**: Edge chipping, bevels, cracks, mortar depth, directional warp, and `Slope Blur Grayscale` (mode `Min` for rock/brick erosion).
3. **Micro Surface Detail (Height)**: High-frequency grain, pores, noise blended at low opacity (`0.03–0.12`).
4. **Derived Maps**: Feed the finalized Height map into `Normal`, `Ambient Occlusion`, and `Curvature` so all surface lighting stays physically aligned.
5. **BaseColor (Albedo)**: Drive color gradients (`Gradient Map`) and color blends using Height, AO, Curvature, and Flood Fill random grayscale masks. Keep dielectric albedo luminance within `[0.04, 0.85]` (avoid pure black or clipped white).
6. **Roughness**: Invert or remap Cavity/AO/Wear masks so recessed grime is rougher (`0.70–0.92`) and worn/polished edges are smoother (`0.25–0.55`).
7. **Metallic**: Keep strictly near `0.0` for dielectrics and `1.0` for bare metals; avoid arbitrary mid-gray values except at oxidized transitions.

## 2. Visual + Quantitative QA Loop

- Build in modular batches (`sd_build_graph_batch` with `dry_run=true` first, then `dry_run=false`) wrapped in labeled Frames.
- After finishing Height, inspect with `sd_preview_node` AND run `sd_analyze_texture(checks=["histogram", "tiling"])` to confirm usable dynamic range and seamless borders.
- Before final delivery, call `sd_preview_contact_sheet` across all PBR outputs and run `sd_analyze_texture(checks=["normal", "tiling"])` on the Normal output.

## 3. Reusable Community Subgraph Recipe Library

Instead of authoring boilerplate node chains from scratch, query the built-in recipe catalog (`sd_list_recipes` / `sd_get_recipe` or `sd://recipes/index`):

- **Categories**: `masonry` (brick wall, cobblestone paving, ashlar stone blocks), `wood` (wood planks, tree bark), `metal` (edge wear mask, brushed metal anisotropy, rust/patina mask), `fabric` (woven textile, heavy canvas, pebbled leather), `terrain` (eroded rocky terrain, sand dunes/ripples, cracked mud), `wall` (plaster/stucco, poured concrete formwork, glazed ceramic tiles), and `pbr_utility` (atomic height-to-maps, Normal+HBAO+Curvature hub, cavity dirt mask).
- **Composable Workflow**:
  1. Refresh the local builtin node catalog once with `sd_refresh_node_catalog`.
  2. Pick a primary Height recipe (e.g., `brick_wall_height`, `poured_concrete_wall_height`, `cobblestone_paving_height`) and preflight its `batch_dsl` with `sd_build_graph_batch(dry_run=true)` before committing.
  3. Chain with `pbr_height_to_ao_curvature` and `surface_dirt_cavity_mask` (or `metal_edge_wear_mask` / `metal_rust_patina_mask`) by connecting the existing height node (`existing:<node_id>.<pin>`) according to each recipe's `recommended_wiring`.
  4. Use each recipe's `tunable_parameters` metadata to customize proportions or expose clean user controls via `sd_expose_parameter`.

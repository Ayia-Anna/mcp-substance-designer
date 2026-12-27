---
name: substance-designer
description: Build, inspect, organize, and QA procedural PBR material graphs in Adobe Substance 3D Designer via MCP.
---

<!-- Generated from knowledge/ (digest: b0a5354bf4be) by scripts/sync_knowledge.py. Do not edit directly. -->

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

---

# Substance 3D Designer MCP & API Conventions

## 1. Node Identity & Schema Verification

- **Atomic nodes**: `sbs::compositing::<id>` (e.g. `sbs::compositing::blend`, `sbs::compositing::uniform`, `sbs::compositing::output`).
- **Library nodes**: Always use the disambiguated URI `library://<alias>/<rel_pkg.sbs>#<graph_id>` (e.g. `library://builtin/pattern_tile_generator.sbs#tile_generator`, never an ambiguous bare graph name).
- Always run `sd_search_nodes` + `sd_inspect_node_schema` before referencing pins or parameters; identifiers are case-sensitive (`Samples`, `Intensity`, `Source`, `Effect`).

## 2. Strict Revisions, Idempotency & Recovery

- Every write on an existing graph or package requires `expected_revision` from `sd_get_graph_summary` / `sd_list_packages`.
- If a write returns `STALE_TARGET`, refresh the summary to preserve manual or concurrent edits and re-plan.
- If a write returns `OUTCOME_UNKNOWN` or disconnects mid-flight, **never blindly retry** — call `sd_get_operation_status(instance_id, operation_id)` first.
- Use `sd_disconnect_nodes(mode="single", ...)` by default; only pass `mode="all"` when intentionally clearing every edge on a pin.

- Native Blend uses opacitymult. Directional blur uses dirmotionblur and mblurangle. Warp uses input1 with inputgradient, directional warp uses input1 with inputintensity. Check live schema when working against a different Designer build.

## Recipe workflow

- Start with `sd_search_knowledge` for material families, effects, techniques or symptoms. Read selected IDs with `sd_get_material_guide`. Optional effects are alternatives. Respect exclusions and avoid adding unspecified layers.
- Search accepts English and Chinese descriptions. Check `retrieval.mode` for hybrid or keyword matching. Use `mode="keyword"` for literal lookup. A similarity score helps find candidates. Confirm channels, pins and dependencies before authoring.
- `sd_plan_material` accepts a material or assembly ID, recipe overrides by alias, optional output node IDs and required channel names. Review unsupported and unbound channels. Preflight via `sd_apply_recipe` with the same ID as recipe_id, options, graph_id, expected_revision and dry_run=true. Pass output_nodes from the PBR template, including AO. Use detail="full" and sd_build_graph_batch only for custom DSL. Check conflicts, unverified items and output bindings before any authorized write. Only the live graph and comparative renders can verify appearance.
- Follow knowledge hints on preflight, texture analysis and LookDev results. Request advanced checks only for intended effects. Missing measurements are unknown. Use `sd_plan_material_review` for a live graph and `sd_plan_material` for offline assembly.

- Search with `sd_list_recipes(query="风格化 发光")` or a short English query. Space-separated terms must all match. Use `category="stylized"` for the core illustration set and `query="stylized"` to include effects.
- Start with the default compact list (5 results). Follow `next_offset` only when needed. Use `sd_get_recipe(recipe_id=..., detail="summary")` for control keys, defaults, allowed ranges and output pins.
- Request `sd_get_recipe(recipe_id=..., thumbnail=true)` only for visual selection. It returns one offline grayscale sample plus compact metadata. Check the port and sample height. Custom edits need a live preview.
- For 2–8 parts, preflight `sd_compose_recipes(recipes=["brick_wall_height","surface_dirt_cavity_mask","moss_patch_clusters"], graph_id=..., expected_revision=..., dry_run=true)`. Order sources first. Read summary inputs, check links and independent parts. Resolve ambiguous inputs with e.g. `links={"r3.height":"r1.height"}`. Commit once with a unique operation ID and unchanged revision.
- Atomic Normal nodes use the boolean input "inversedy" (false for DirectX, true for OpenGL). For pbr_height_to_maps use overrides={"normal_from_height.inversedy": true} for OpenGL. Avoid a second green flip during export. PBR Render uses its own normal_format enum.
- For a standard recipe, refresh the builtin catalog if needed and call `sd_apply_recipe(recipe_id=..., graph_id=..., expected_revision=..., overrides={"brick_tiles.x_amount": 6}, dry_run=true)` using only controls declared by that recipe. Omit overrides for defaults. Inspect the plan before committing with the same revision, `dry_run=false` and a unique operation ID. The returned `outputs` map contains existing-node endpoints for later batches.
- Request `detail="full"` only for custom wiring or topology. Pass the fields inside `batch_dsl` to `sd_build_graph_batch`, first in dry-run mode. Rename duplicate refs and replace placeholder inputs when combining graphs. An inspect-only client must stop before authoring.
- If Designer Home covers a requested graph, use sd_close_home_screen(check_only=True) to inspect, then sd_close_home_screen() to dismiss it without changing startup preferences (bridge 0.5.2+).
- Native LookDev requires bridge 0.5.3+. Use the default preview quality for iteration and quality="final" for final output on sd_render_material or sd_review_material. Both use 128 diffuse samples. Beauty uses 4x4 SSAA except quick preview at 2x2. Bridge 0.6.0 can share a private graph across multiple views. Explicit supersampling overrides these defaults.
- Call sd_plan_material_review(graph_id=..., lighting="studio") before detailed QA. Auto measures raw source channels. Quick skips numerical evidence. Use the same controls and lighting when selecting sd_review_material(page=...) from the returned pages. Diagnostics shares one native compute across six passes. Channels pages show source evidence even for unsupported layers. Advanced overviews use a cylinder. An observed A/B response may include noise. Never infer physical correctness, transmission or thickness from display changes. Unknown, disabled and unsupported channels remain unverified.
- Start visual QA of connected PBR outputs with sd_review_material(graph_id=...). Use lighting="studio" and exposure=0 for neutral comparisons. Auto honors graph environments. Choose physical_sky for daylight. Compare front, grazing, closeup, tiling, sphere and the approximate software cube against unlit basecolor, normal and roughness. Optional views include cylinder, soft, rim, metallic, height and ambientocclusion. Inspect display_seam_checks and use sd_analyze_texture for full precision. Use sd_render_material for individual follow-ups. Frame warnings alone cannot certify a material.
- Palette and emission masks are grayscale. Choose colors and emission strength downstream. Preview the intended output, inspect seams and contrast, then tune. See `knowledge/material-recipes/README.md` in the source checkout for the preview sheet.

## 3. `$outputsize`, Annotations, and Function-Only Properties

- `$outputsize` always requires `{"mode": "absolute" | "relative_to_parent" | "relative_to_input", "value": [w, h]}`. Absolute axes must be powers of 2 `<= 4096` and are automatically encoded to log2 `int2`.
- Output node `identifier`, `label`, `group`, and `usages` belong to `annotations`, not `params`.
- Properties with `function_only=true` or `has_function_graph=true` reject constant overwrites (`FUNCTION_ONLY`).

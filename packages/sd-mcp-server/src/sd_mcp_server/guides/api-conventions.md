<!-- Generated from knowledge/ (digest: 9a742272f404) by scripts/sync_knowledge.py. Do not edit directly. -->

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
- For surface cracks, read `technique.fracture`, `diagnostic.fracture` and `diagnostic.opening` together before building. Check both banks on the final height and scan the actual opening mask with `sd_analyze_texture` (`opening`, or `opening_tiled` for two periodic axes). Compare the widest locations and typical sections with the reference at matched scale.
- Search accepts English and Chinese descriptions. Check `retrieval.mode` for hybrid or keyword matching. Use `mode="keyword"` for literal lookup. A similarity score helps find candidates. Confirm channels, pins and dependencies before authoring.
- `sd_plan_material` accepts a material or assembly ID, recipe overrides by alias, optional output node IDs and required channel names. Review unsupported and unbound channels. Preflight via `sd_apply_recipe` with the same ID as recipe_id, options, graph_id, expected_revision and dry_run=true. Pass output_nodes from the PBR template, including AO. Use detail="full" and sd_build_graph_batch only for custom DSL. Check conflicts, unverified items and output bindings before any authorized write. Only the live graph and comparative renders can verify appearance.
- Follow knowledge hints on preflight, texture analysis and LookDev results. Request advanced checks only for intended effects. Missing measurements are unknown. Use `sd_plan_material_review` for a live graph and `sd_plan_material` for offline assembly.

- Use sd_list_recipes(query="木结") or an English search term. Space-separated terms must all match. Look up category names in the current catalog.
- Start with the default compact list (5 results). Follow `next_offset` only when needed. Use `sd_get_recipe(recipe_id=..., detail="summary")` for control keys, defaults, allowed ranges and output pins.
- Request `sd_get_recipe(recipe_id=..., thumbnail=true)` only for visual selection. It returns one offline grayscale sample plus compact metadata. Check the port and sample height. Custom edits need a live preview.
- For 2–8 parts, preflight `sd_compose_recipes(recipes=["broken_contour","pressed_borders","interrupted_trim"], graph_id=..., expected_revision=..., dry_run=true)`. Order sources first. Read summary inputs, check links and independent parts. Resolve ambiguous inputs with e.g. `links={"r3.mask":"r2.mask"}`. Commit once with a unique operation ID and unchanged revision.
- Atomic Normal nodes use the boolean input "inversedy" (false for DirectX, true for OpenGL). Avoid a second green flip during export. PBR Render uses its own normal_format enum.
- For a standard recipe, refresh the builtin catalog if needed and call `sd_apply_recipe(recipe_id="pooled_finish", graph_id=..., expected_revision=..., overrides={"slab.x_amount": 6}, dry_run=true)` using only controls declared by that recipe. Omit overrides for defaults. Inspect the plan before committing with the same revision, `dry_run=false` and a unique operation ID. The returned `outputs` map contains existing-node endpoints for later batches.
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

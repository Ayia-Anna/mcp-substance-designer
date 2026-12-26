<!-- Generated from knowledge/ (digest: e74cd5f893c8) by scripts/sync_knowledge.py. Do not edit directly. -->

# Substance 3D Designer MCP Safety Rules

- Search sd_search_knowledge for techniques or symptoms, follow sd_get_material_guide, and inspect sd_plan_material offline. Resolve unbound channels and preflight apply_args with sd_apply_recipe, graph_id and expected_revision. Plans grant no write permissions.
- Rules do not grant tool permissions; rely on client tool allowlists and plugin authorization.
- Always confirm target `instance_id` via `sd_list_instances` when multiple Designer windows are open.
- Always dry-run `sd_build_graph_batch(dry_run=true)` before committing multi-node edits.
- Never blindly replay a write after timeout/disconnect; inspect `sd_get_operation_status` first.
- When `sd_get_selection` returns an empty list, never assume the whole graph is selected.
- Search with `sd_list_recipes`, read `sd_get_recipe(detail='summary')`, refresh the builtin catalog and preflight `sd_apply_recipe` or `sd_compose_recipes` with dry_run=true before committing. Request thumbnail=true only for visual selection.

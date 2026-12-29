# Substance 3D Designer MCP

Model Context Protocol (MCP) integration for **Adobe Substance 3D Designer**, following the dual-process architecture in [DESIGN.md](./DESIGN.md) (v1.3):

- **`packages/sd-mcp-plugin/sd_mcp_bridge`**: Zero-dependency thin plugin running inside Substance 3D Designer (Python stdlib + `sd` + `PySide6`/`PySide2`). Handles loopback TCP JSON-RPC 2.0, per-instance authentication, Qt `QueuedConnection` main-thread dispatch, strict graph revision checks, operation idempotency, and private texture handoff.
- **`packages/sd-mcp-server`**: Standalone Python MCP server (`stdio` and loopback `streamable-http` transports) exposing Phase 1–4 tools, MCP Resources/Prompts, SAT headless cooking/rendering, and procedural material recipes for **Codex**, **Google Antigravity**, and other MCP clients.

## Phase 1 (MVP) Included Tools

| Toolset | Tools |
| --- | --- |
| `inspect` (6 read-only) | `sd_list_instances`, `sd_get_status`, `sd_get_operation_status`, `sd_get_selection`, `sd_list_packages`, `sd_get_graph_summary` |
| `authoring` (5 editing) | `sd_create_package`, `sd_create_node`, `sd_connect_nodes`, `sd_disconnect_nodes`, `sd_set_node_parameters` |
| `vision` (2 compute/preview) | `sd_compute_graph`, `sd_preview_node` |
| `publishing` (1 save) | `sd_save_package` |

## Quick Start

### 1. Install the MCP Server

```powershell
uv sync --locked --all-extras
```

The server includes its own Bekko A25M Q4_0 model (75.39 MB), Windows x64 CPU runtime and precomputed knowledge index. Installing the server installs all three. Search works offline with no separate model, configuration, GPU or first-run indexing. Only the server package carries these files. The Designer plugin does not run the model.

### 2. Install the Substance Designer Plugin

```powershell
uv run python scripts/install_plugin.py --mode copy
```

The installer prints the directory to register in **Edit → Preferences → Projects → Python**. For development, use `uv run python scripts/install_plugin.py --print-env` to locate the source directory instead of copying it. Enable `sd_mcp_bridge` in **Tools → Plugin Manager**. The distributed plugin targets Designer 15.1.3 or later. Older versions are unverified.

### Phase 2 additions

Phase 2 brought the total to 29 tools. The Phase 1 table above lists the original 14.

| Toolset | Additional tools |
|---|---|
| inspect | `sd_get_node_detail`, `sd_search_nodes`, `sd_inspect_node_schema` |
| authoring | `sd_open_package`, `sd_create_graph`, `sd_open_graph`, `sd_refresh_node_catalog`, `sd_delete_nodes`, `sd_build_graph_batch`, `sd_auto_layout_graph`, `sd_manage_annotations`, `sd_setup_pbr_outputs` |
| vision | `sd_preview_contact_sheet`, `sd_analyze_texture` |
| advanced | `sd_set_graph_properties` |

Refresh the node catalog before searching builtin packages. Extra directories are searchable only. Use `dry_run=true` for batch preflight, inspect conflicts and unverified items, then submit with the same revision and `dry_run=false`. The plugin checks the revision again. Layout omits no nodes by default. Pass a nonempty subset to limit edits. Frame membership is inferred from node positions. PBR output setup sets annotations only and does not flip the normal Y channel.

### Phase 3 additions

Phase 3 brought the five standard toolsets to 37 tools.

| Toolset | Additional tools |
|---|---|
| authoring | `sd_import_resource` accepts bitmaps and static UTF-8 SVGs up to 8 MiB with local fragment references. Linked files can change after validation. |
| advanced | `sd_expose_parameter` and `sd_edit_function_graph` require an unbound parameter. Existing functions are protected even if `replace_function=true`. |
| advanced | `sd_manage_presets` lists without a write ID. Create and delete require a current graph revision. `sd_undo_redo` requires explicit consent and verified host support. |
| vision | `sd_capture_viewport` uses widget capture by default. Blank 3D frames trigger a labeled output contact sheet (fallback_used=true) or PREVIEW_UNAVAILABLE when fallback_contact_sheet=false. Desktop capture is disabled. Use `sd_get_3d_view_state(diagnostics=true)` for panel visibility, title hints and Qt metadata. `sd_render_viewport(max_width=1024)` reads an existing visible 3D framebuffer only, with no fallback or focus changes. Width (128–2048) limits the returned image, not native render resolution. Scene editing is unsupported. For independent previews use `sd_render_material(graph_id=..., mesh="plane", size=512)` on connected PBR outputs. A private package copy hosts Designer's PBR Render and the selected lighting nodes. Use preset `front`, `grazing`, `closeup` or `tiling` as a starting point. Explicit options override the preset. Choose plane, sphere or cylinder, square size 256/512/1024, normalized camera_xy and sun_xy, distance, FOV, tiling, displacement, exposure, environment_rotation (degrees), sun_intensity and sky_intensity. Auto lighting honors a connected environment_map. Both material preview tools default to 0.001 displacement to limit black speckling from fine height detail. Set displacement to 0 for normal-only shading or explicitly increase it for deeper relief (maximum 0.5). The cube ignores displacement. Inputs are limited to 2048 per axis. No live viewport edits or desktop grabs. |
| publishing | `sd_export_bitmaps` uses resolution as a compute limit. All selected channels must be available. `sd_publish_sbsar` requires a current package revision. Both stage files before replacing destinations. |

`sd_set_graph_properties` can also request a thumbnail. Poll a running job with a fresh operation ID. Reusing an ID replays the original response.

The optional developer tool, `sd_execute_python`, runs unsandboxed in Designer. It requires local stdio (hard-disabled over Streamable HTTP), `--enable-developer-tools`, the panel toggle and approval for each execution. The bridge starts with execution disabled. The Designer dock enables requests on first use and remembers your local checkbox preference across restarts. Approvals are never saved. The approval dialog still defaults to No. Review the full source in the dialog details. The code limit is 64 KiB in UTF-8.

### Phase 4 additions

The five standard toolsets now expose **51 core tools** by default (plus 1 optional `sd_execute_python` tool under local `stdio` only), alongside 7 static MCP Resources, 1 recipe resource template and 3 MCP Prompts.

### Multi-view material review

With bridge 0.5.2+, use `sd_close_home_screen(check_only=True)` to inspect the Designer welcome page. `sd_close_home_screen()` triggers the unique visible close button in Designer without changing startup preferences. It returns without clicking on ambiguous, disabled or missing controls or if a modal dialog is active. Opening a graph alone may leave the welcome page visible.

Version 0.6.0 adds batched review on compatible bridges. Older 0.5.3+ bridges use sequential views. Start with the plan to see actual inputs, available tests and cold render estimates.

```python
sd_plan_material_review(graph_id=gid, lighting="studio")
sd_review_material(graph_id=gid, page="overview", lighting="studio")
sd_render_material(graph_id=gid, lighting="studio", quality="final")
sd_review_material(graph_id=gid, page="diagnostics", lighting="studio")
sd_review_material(graph_id=gid, page="anisotropy", lighting="studio")
sd_review_material(graph_id=gid, page="clearcoat", controls={"clearcoat_weight": 0.8})
sd_render_material(graph_id=gid, mesh="sphere", render_pass="raw_specular")
```

- Native beauty uses 128 diffuse samples by default. Both render tools accept `quality="preview"` (4×4 SSAA except the quick sheet at 2×2) and `quality="final"` (4×4 SSAA). Explicit `supersampling=1`, `2` or `4` overrides the preset. Use `diffuse_samples=16`, `32`, `64` or `128` for controlled comparisons. The internal side is the output side times the factor, up to 2048 on sheets and 4096 for single beauty renders. Large final renders cost more GPU memory and remain subject to the 32 MiB PNG handoff limit. Data passes on sheets use nearest sampling. Single data passes stay at native size. The software Cube follows the same SSAA factor, shading each subpixel before box filtering. Unlit maps keep their original filters.
- The auto plan exports source NPYs at up to 2048 per axis. The quick profile skips measurement. Unknown and packed usages remain visible. Packed components can be measured but require separate outputs to bind. Joint albedo checks require explicit encoding. Raw linear 0.04 corresponds to about 56/255 sRGB.
- Choose `quick`, `overview`, `channels`, `channels_2` and subsequent pages, or `diagnostics` for six native outputs in one PBR compute. The sheet displays diagnostic RGB. Single-pass PNGs retain alpha. Native sheets use nonzero UV coordinates for coverage and report mask_source. Missing or empty UVs fall back to an estimated border mask or central crop.
- Feature pages include `metallic` (0/90/180 degree reflection and beauty), `anisotropy` (two light directions), `sss`, `ao`, `specular`, `height`, `normal` and scalar `clearcoat`. Comparisons override the selected factor in the private copy. Display differences can include noise. SSS needs translucency and cannot certify thickness response. Coat textures and transmission have no native binding.
- Supply the same `controls` to each call. Use `dielectric_f0_input=1` for specularlevel, `ambient_occlusion_intensity=1` for AO, `enable_sss=True` for translucency and `enable_clearcoat=True` with `clearcoat_weight` for scalar coat. The plan lists bridge control limits. The software cube ignores native overrides. Advanced overview pages prefer a cylinder.
- Native previews have a 48 MiB, 32-entry memory cache. Bridge 0.5.2 checks the private graph snapshot and transitive builtin dependencies for procedural graphs. Other inputs use exact pixel checks. Unsupported pixel formats bypass reuse. Set `cache=False` for fresh renders. Counts exclude input evaluations and map exports.

Use `sd_review_material(graph_id=...)` with exposure 0 for a repeatable nine-tile lookdev check. The server and the Designer bridge must both be updated for studio support (bridge 0.4.2+). Choose 2–9 distinct names in `views` and a tile size of 256 or 512.

| Row | Views | Check |
|---|---|---|
| Surface | front, grazing, closeup | Overall value, directional relief and detail scale |
| Mapping | tiling, sphere, cube | Three repeats per axis, highlights on curvature and adjacent face response |
| Unlit | basecolor, normal, roughness | Separate texture content from illumination |

Both preview tools accept `lighting`. The default `auto` uses a connected graph environment when present and neutral studio lighting otherwise. Explicit sun or sky controls select the physical sky in auto mode without a graph environment. Use `studio` to force the same white softbox and neutral fill across graphs, `physical_sky` for the outdoor model, or `graph` to require a connected environment. Studio disables post effects and uses a constant gray background. The grazing preset moves the key to the side. Custom environments keep their own lighting. Exposure is shared across lit views. Unlit display maps ignore it.

Optional views include `cylinder` for wraps, `soft` for diffuse fill, `rim` for edge response, and `metallic`, `height`, `ambientocclusion` for channel inspection. The cube always uses an approximate software studio shader with per-face UVs. It does not simulate displacement, transparency or custom environments. Use native views for those checks.

Each tile identifies its lighting source. Missing channels are labeled. The server pins the instance and graph revision, shares display maps across tiles and checks for possible seams on those maps when tiling is requested. The sheet is 8-bit RGBA. For full-precision checks use `sd_analyze_texture` on individual source nodes with `tiling`, `normal`, `histogram` or `pbr_range`. Warnings are review hints, especially on intentionally flat or non-tiling materials.

For a single-channel opening mask (white opens), `sd_analyze_texture` accepts `opening` or `opening_tiled` for two periodic axes. Each reports the area above three thresholds and locates a largest filled square in texels. Use the coordinates for inspection. The square size depends on orientation and does not measure physical width.

The following benchmark covers the original six views only. On Designer 15.1.3 each run used the same six-channel brick graph, explicit instance and exposure 1.25. Text counts cover compact tool name/arguments and one text response per call (`o200k_base`). PNG sizes exclude base64. Estimated totals add image inputs using [OpenAI high-detail rules](https://developers.openai.com/api/docs/guides/images-vision/), excluding tool definitions, reasoning and client overhead.

| Six separate calls → one review | Text tokens | PNG bytes | GPT-5.4 estimated total | GPT-4.1 estimated total | Seconds |
|---|---:|---:|---:|---:|---:|
| 256 px per view | 996 → 139 | 2,166,180 → 458,021 | 1,458 → 732 | 2,526 → 904 | 17.03 → 17.29 |
| 512 px per view | 978 → 147 | 8,551,121 → 1,732,999 | 2,826 → 2,247 | 2,508 → 1,252 | 17.78 → 18.20 |

With server dependencies and tiktoken installed, run `python scripts/benchmark_material_review.py --instance INSTANCE_ID --size 256 --exposure 1.25 --out review.png`. Keep the active graph unchanged during the twelve renders. The script selects six views explicitly. Extra label pixels can increase patch-based image costs.

| Capability | Details |
|---|---|
| **Streamable HTTP transport** | `--transport streamable-http --http-host 127.0.0.1 --http-port 8765 --http-token-env SD_MCP_HTTP_TOKEN`. Enforces loopback-only bind, strict `Origin` header validation (HTTP 403), independent constant-time Bearer Token verification (HTTP 401; never reuses `~/.sd_mcp/instances.json`), and unconditionally disables `sd_execute_python`. |
| **SAT Headless Backend** | `sd_sat_batch_render` (`publishing` toolset) runs `sbscooker` and `sbsrender` on saved `.sbs`/`.sbsar` files via `subprocess.run(..., shell=False)` with workspace root boundary checks and bounded timeouts. Works even when Designer GUI is closed. Set `SD_MCP_SAT_DIR` if SAT binaries are not on `PATH`. |
| **Procedural Material Recipes** | `sd_list_recipes` and `sd_get_recipe` (`inspect`), `sd_apply_recipe` and `sd_compose_recipes` (`authoring`), plus MCP Resources `sd://recipes/index` and `sd://recipes/{recipe_id}` synced from `knowledge/material-recipes/recipes.json` ([Recipe catalog with offline previews](./knowledge/material-recipes/README.md), English and Chinese search, tunable parameters and exact output pins). |
| **Antigravity Plugin & Release Packager** | The [Antigravity plugin](./integrations/antigravity/plugin/substance-designer-mcp/) requires `sd-mcp-server` on PATH. Run `uv run --no-sync python scripts/build_release.py` to validate the vector index and build the server wheel, Designer `.sdplugin` and Antigravity zip in `dist/`. Use `--plugins-only` to build just the plugins. |

The `inspect` toolset also provides three offline tools. Use `sd_search_knowledge` for bilingual technique, recipe, diagnostic, assembly and material search. Use `sd_get_material_guide` for checks, dependencies and reverse links. Use `sd_plan_material` to prepare a batch. A plan reports unresolved output bindings and unsupported channels. Preflight with `sd_apply_recipe` using the same ID as `recipe_id`, layer options and free template outputs. Use `detail="full"` and `sd_build_graph_batch` for custom DSL edits. Pass optional `expected_effects` to `sd_plan_material_review` to check intended advanced channels on a live graph.

On Windows x64, `sd_search_knowledge` ranks English and Chinese queries using keyword matches and semantic similarity. It starts the bundled llama.cpp process on loopback when needed and only embeds the query. The precomputed index is read-only. Exact IDs, browsing and recognized negations use keyword matching. Use `mode="keyword"` to bypass the worker. Check `retrieval.mode` and `retrieval.reason` for the actual search path. Unsupported systems, an invalid index or an unavailable engine retain keyword lookup. See the [model and runtime notices](./packages/sd-mcp-server/src/sd_mcp_server/knowledge/bekko/NOTICE.md).

Maintainers run `python scripts/sync_knowledge.py --check` and `python scripts/build_vector_index.py` after catalog changes. The index builder reuses matching entries, encodes changed documents and drops removed IDs. Use `--rebuild` after changing the encoding contract or `--check` to validate without inference. Commit both `index.json` and `vectors.npy` alongside the updated source. Run `python scripts/check_knowledge.py --base HEAD --neighbors` before committing to compare revisions and review related IDs. Use `--id` or `--term` for focused reviews.

Recipe lookup returns five compact matches by default. Pass `next_offset` as `offset` to continue. Use `sd_get_recipe(detail="summary")` for controls and `sd_apply_recipe` for standard builds. Use `sd_compose_recipes` to wire 2–8 parts in one batch. Single-recipe lookup defaults to `full`, or `compact` with `thumbnail=true` for one bundled 160×160 sample. See the [token benchmark](./knowledge/material-recipes/benchmark.md) for scope and results.

The HTTP Origin list is exclusive when configured. Without it, only loopback origins are accepted. Clients without an Origin header still need a Bearer token. Only share a server among trusted clients. They share one caller identity and operation history per Designer instance, so generate a unique operation ID for each new write.

For SAT, configure `SD_MCP_ALLOWED_ROOTS` in the server environment. An explicit `SD_MCP_SAT_DIR` takes precedence over PATH. Use trusted source packages and dependencies. SAT runs with the server account's filesystem access. The timeout covers the whole batch, up to 600 seconds. Use unique variant names, `output_size_log2` for resolution and `randomseed` for the seed. Each variant must produce a nonempty file of the requested format. Only files produced in this run are delivered. Existing unrelated files are preserved. SAT runs independently of Designer's operation ledger.

### 3. Configure Your Client

- **Codex (stdio)**: See [`integrations/codex/config.example.toml`](./integrations/codex/config.example.toml)
- **Codex (Streamable HTTP)**: See [`integrations/codex/config.http.example.toml`](./integrations/codex/config.http.example.toml)
- **Google Antigravity (stdio)**: See [`integrations/antigravity/mcp_config.example.json`](./integrations/antigravity/mcp_config.example.json)
- **Google Antigravity (Streamable HTTP)**: See [`integrations/antigravity/mcp_config.http.example.json`](./integrations/antigravity/mcp_config.http.example.json)
- **Google Antigravity Plugin Bundle**: Copy [`integrations/antigravity/plugin/substance-designer-mcp/`](./integrations/antigravity/plugin/substance-designer-mcp/) into `.agents/plugins/` or `~/.gemini/config/plugins/`.

Replace the executable path in the example. The stdio and HTTP examples allow six workspace inspection tools, two read-only recipe tools and three offline knowledge tools. To test edits, add the required tools to the client allowlist and reload the server. To limit the server itself to inspection, use `--toolsets inspect`. The plugin accepts local authenticated calls independently of client allowlists. Keep its state directory private to the current OS user.

For catalog-based authoring and LookDev, `--tool-profile material` (or `SD_MCP_TOOL_PROFILE=material`) limits registration to 18 tools, including package creation, saving and material application. It respects existing toolset restrictions. Combine with `--toolsets inspect` for nine read-only tools. The default `full` profile retains custom graphs, individual edits, extended previews and publishing. The material profile excludes Python execution.

### Editing and recovery

1. Select the instance using `sd_list_instances`. Pass `instance_id` explicitly when multiple instances exist. Endpoints are discovered from `~/.sd_mcp/instances.json`. Set `SD_MCP_STATE_DIR` in both processes to change this location.
2. Read `sd_get_graph_summary` before editing. Pass `graph_id` and its latest `expected_revision` on each graph write. Use the **package** revision from `sd_list_packages` for saves.
3. Supply and retain a unique `operation_id` before each write. After a disconnect, query `sd_get_operation_status` using the original instance and operation IDs. The default caller identity lasts for one MCP server process. Use a distinct stable `SD_MCP_CALLER_ID` per trusted client if reconnecting across server restarts. Operation records expire and do not survive Designer restarts. Inspect unknown outcomes before resubmitting. After incomplete recovery, read the affected graph summary before further edits or saves.
4. The default save root is `~/Documents/SubstanceDesignerMCP`. Set `SD_MCP_ALLOWED_ROOTS` **before starting Designer** to override it. Separate directories with `;` on Windows and `:` on Unix. Relative paths use the first root. New packages require `save_as`. All modes require `allow_overwrite=true` to replace an existing file. Only `.sbs` targets are accepted.

### 4. Run Tests

```powershell
uv run --locked --all-extras pytest -q
```

The suite exercises fake Designer objects, loopback TCP, two concurrent HTTP sessions and a real MCP stdio subprocess. The optional native SAT test uses Designer's bundled command-line tools and a temporary directory. Set the two variables below to also check all recipe schemas against the installed node catalog.

```powershell
$env:SD_MCP_TEST_DESIGNER_DIR = "C:\path\to\Substance 3D Designer 2025"
$env:SD_MCP_TEST_PACKAGES = "$env:SD_MCP_TEST_DESIGNER_DIR\resources\packages"
uv run --locked --all-extras pytest -q
```

To check Adobe's Python bindings and Qt queued dispatch separately, run the following with your installation path.

```powershell
$designer = 'E:\SteamLibrary\steamapps\common\Substance 3D Designer 2025'
& "$designer\plugins\pythonsdk\python.exe" -B tests/integration/designer_sdk_smoke.py "$designer"
```

For a live run, enable the bridge in a dedicated Designer session with one instance and a writable allowed root. Substitute the plugin's `SD_MCP_STATE_DIR` if configured.

```powershell
uv run --locked --all-extras python tests/integration/designer_live.py "$HOME/.sd_mcp"
```

This test calls the 14 Phase 1 tools via FastMCP and the live TCP bridge. It creates a uniquely named PBR package, checks the red pixel before and after connecting a Uniform Color node, disconnects and reconnects it, and verifies the saved SBS XML. It leaves the test package open for inspection. It does not exercise interactive Undo/Redo or an external MCP client.

Preview statistics describe PNG samples. Graph revisions cover topology, layout, node values, annotations, parent size and function attachment. They do not track edits inside an existing function graph or changes to external asset files.

## License

This project is licensed under the **MIT License** — see [`LICENSE`](./LICENSE) for details.

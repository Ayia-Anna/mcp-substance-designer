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
| vision | `sd_capture_viewport` uses widget capture by default. Blank 3D frames trigger a labeled output contact sheet (fallback_used=true) or PREVIEW_UNAVAILABLE when fallback_contact_sheet=false. Desktop capture is disabled. Use `sd_get_3d_view_state(diagnostics=true)` for panel visibility, title hints and Qt metadata. `sd_render_viewport(max_width=1024)` reads an existing visible 3D framebuffer only, with no fallback or focus changes. Width (128–2048) limits the returned image, not native render resolution. Scene editing is unsupported. For independent previews use `sd_render_material(graph_id=..., mesh="plane", size=512)` on connected PBR outputs. A private package copy hosts Designer's PBR Render and Physical Sun Sky nodes. Use preset `front`, `grazing`, `closeup` or `tiling` as a starting point. Explicit options override the preset. Choose plane, sphere or cylinder, square size 256/512/1024, normalized camera_xy and sun_xy, distance, FOV, tiling, displacement, exposure, environment_rotation (degrees), sun_intensity and sky_intensity. A connected environment_map takes precedence over sky controls. Inputs are limited to 2048 per axis. No live viewport edits or desktop grabs. |
| publishing | `sd_export_bitmaps` uses resolution as a compute limit. All selected channels must be available. `sd_publish_sbsar` requires a current package revision. Both stage files before replacing destinations. |

`sd_set_graph_properties` can also request a thumbnail. Poll a running job with a fresh operation ID. Reusing an ID replays the original response.

The optional developer tool, `sd_execute_python`, runs unsandboxed in Designer. It requires local stdio (hard-disabled over Streamable HTTP), `--enable-developer-tools`, the panel toggle and approval for each execution. Review the full source in the dialog details. The code limit is 64 KiB in UTF-8.

### Phase 4 additions

The five standard toolsets now expose **46 core tools** by default (plus 1 optional `sd_execute_python` tool under local `stdio` only), alongside 7 static MCP Resources, 1 recipe resource template and 3 MCP Prompts.

### Multi-view material review

Use `sd_review_material(graph_id=..., exposure=1.25)` for one 3x3 PNG. Choose 2-9 distinct names in `views` to change order or reduce work. Each tile is 256 or 512 px. The rows show front, grazing, closeup / tiling, sphere, cylinder / cube, soft, rim. Eight views use isolated Designer renders. Soft uses an angled plane without direct sun. Rim uses a sphere with dimmed sky and side lighting. A graph environment map overrides sun and sky settings.

The cube is a server-side rounded-box preview in neutral studio lighting. It samples display maps (base color, normal, roughness, metallic and AO) with independent face UVs. It does not simulate displacement, transparency or the Designer environment. Use native views for those checks. The server pins one instance and rejects mixed graph revisions. It flags transparent frames, luminance standard deviation below 2/255, and more than 20% black or white pixels. Inspect seams and material quality visually. Use `sd_render_material` for full-detail follow-up. The sheet uses 8-bit RGBA.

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
| **Procedural Material Recipes** | `sd_list_recipes` and `sd_get_recipe` (`inspect`), `sd_apply_recipe` and `sd_compose_recipes` (`authoring`), plus MCP Resources `sd://recipes/index` and `sd://recipes/{recipe_id}` synced from `knowledge/material-recipes/recipes.json` ([40 recipes in 12 categories with a rendered preview sheet](./knowledge/material-recipes/README.md), English and Chinese search, tunable parameters and exact output pins). |
| **Antigravity Plugin & Release Packager** | Antigravity plugin bundle (requires `sd-mcp-server` on PATH) at [`integrations/antigravity/plugin/substance-designer-mcp/`](./integrations/antigravity/plugin/substance-designer-mcp/) (`plugin.json`, `mcp_config.json`, synced `rules/AGENTS.md`, `skills/substance-designer/SKILL.md`, `LICENSE`). Build `.sdplugin` and Antigravity plugin zips with `uv run --no-sync python scripts/build_release.py`. |

Recipe lookup returns five compact matches by default. Pass `next_offset` as `offset` to continue. Use `sd_get_recipe(detail="summary")` for controls and `sd_apply_recipe` for standard builds. Use `sd_compose_recipes` to wire 2–8 parts in one batch. Single-recipe lookup defaults to `full`, or `compact` with `thumbnail=true` for one bundled 160×160 sample. See the [token benchmark](./knowledge/material-recipes/benchmark.md) for scope and results.

The HTTP Origin list is exclusive when configured. Without it, only loopback origins are accepted. Clients without an Origin header still need a Bearer token. Only share a server among trusted clients. They share one caller identity and operation history per Designer instance, so generate a unique operation ID for each new write.

For SAT, configure `SD_MCP_ALLOWED_ROOTS` in the server environment. An explicit `SD_MCP_SAT_DIR` takes precedence over PATH. Use trusted source packages and dependencies. SAT runs with the server account's filesystem access. The timeout covers the whole batch, up to 600 seconds. Use unique variant names, `output_size_log2` for resolution and `randomseed` for the seed. Each variant must produce a nonempty file of the requested format. Only files produced in this run are delivered. Existing unrelated files are preserved. SAT runs independently of Designer's operation ledger.

### 3. Configure Your Client

- **Codex (stdio)**: See [`integrations/codex/config.example.toml`](./integrations/codex/config.example.toml)
- **Codex (Streamable HTTP)**: See [`integrations/codex/config.http.example.toml`](./integrations/codex/config.http.example.toml)
- **Google Antigravity (stdio)**: See [`integrations/antigravity/mcp_config.example.json`](./integrations/antigravity/mcp_config.example.json)
- **Google Antigravity (Streamable HTTP)**: See [`integrations/antigravity/mcp_config.http.example.json`](./integrations/antigravity/mcp_config.http.example.json)
- **Google Antigravity Plugin Bundle**: Copy [`integrations/antigravity/plugin/substance-designer-mcp/`](./integrations/antigravity/plugin/substance-designer-mcp/) into `.agents/plugins/` or `~/.gemini/config/plugins/`.

Replace the executable path in the example. The stdio and HTTP examples allow six workspace inspection tools and two read-only recipe tools. To test edits, add the required tools to the client allowlist and reload the server. To limit the server itself to inspection, use `--toolsets inspect`. The plugin accepts local authenticated calls independently of client allowlists. Keep its state directory private to the current OS user.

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

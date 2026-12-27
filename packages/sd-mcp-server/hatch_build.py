"""Ship the same validated, offline search resources in wheels and source archives."""

import re
import runpy
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

BEKKO_FILE = re.compile(
    r"model\.gguf|index\.json|vectors\.npy|NOTICE\.md"
    r"|licenses/LICENSE-[\w.-]+|win-x64/(?:llama-server\.exe|[\w-]+\.dll)"
)


class CatalogHook(BuildHookInterface):
    def initialize(self, version, build_data):
        # The checkout itself supplies the data for editable installs. Developers
        # must be able to install the tools before repairing a stale index.
        if version == "editable":
            return
        root = Path(self.root).resolve()
        package = root / "src/sd_mcp_server"
        # Wheels built from an sdist have no access to the surrounding checkout.
        catalogs = package / "recipes"
        license_file = package / "LICENSE"
        if not (catalogs / "recipes.json").is_file():
            catalogs = root.parent.parent / "knowledge/material-recipes"
            license_file = root.parent.parent / "LICENSE"

        knowledge = package / "knowledge"
        assets = knowledge / "bekko"
        checks = runpy.run_path(str(knowledge / "vector_data.py"))
        checks["validate_release"](assets, catalogs)
        previews = package / "recipes"
        checks = runpy.run_path(str(previews / "thumbnail_data.py"))
        checks["validate_thumbnails"](previews / "thumbnails", catalogs)
        # Keep the license inventory in the notices alongside the corresponding files.
        notices = (assets / "NOTICE.md").read_text(encoding="utf-8")
        licenses = set(re.findall(r"\(licenses/(LICENSE-[\w.-]+)\)", notices))
        present = {p.name for p in (assets / "licenses").iterdir() if p.is_file()}
        if not licenses or licenses != present:
            raise ValueError("Bundled licenses must match NOTICE.md.")

        target = Path(
            "src/sd_mcp_server" if self.target_name == "sdist" else "sd_mcp_server"
        )
        files = build_data["force_include"]
        files[str(license_file)] = (target / "LICENSE").as_posix()
        for name in ("recipes.json", "materials.json"):
            files[str(catalogs / name)] = (target / "recipes" / name).as_posix()
        for path in assets.rglob("*"):
            name = path.relative_to(assets).as_posix()
            if path.resolve() != path:
                raise ValueError(f"Unexpected linked embedding resource: {name}")
            if path.is_dir():
                continue
            if not BEKKO_FILE.fullmatch(name) or not path.stat().st_size:
                raise ValueError(f"Unexpected bundled embedding resource: {name}")
            files[str(path)] = (target / "knowledge/bekko" / name).as_posix()

"""Direct wheel builds use the workspace sources. Sdists already carry both files."""

from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CatalogHook(BuildHookInterface):
    def initialize(self, version, build_data):
        root = Path(self.root)
        for name in ("recipes.json", "materials.json"):
            target = Path("sd_mcp_server/recipes") / name
            if not (root / "src" / target).is_file():
                source = root.parent.parent / "knowledge/material-recipes" / name
                build_data["force_include"][str(source)] = target.as_posix()

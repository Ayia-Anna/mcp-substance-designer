"""Evidence-based suggestions only. Never treat missing evidence as a failed measurement."""

from .index import index


def attach(report, signals):
    if signals:
        reasons = {
            f"diagnostic.{key}": value for key, value in list(signals.items())[:5]
        }
        report["knowledge"] = {
            "ids": list(reasons),
            "reasons": reasons,
            "checks": {k: index().rows[k]["check"] for k in reasons},
            "tool": "sd_get_material_guide",
        }
    return report


def texture(report):
    checks = report.get("checks", {})
    signals = {}
    if any(checks.get("histogram", {}).get("non_finite", {}).values()):
        signals["range"] = "nonfinite"
    seam = checks.get("tiling", {})
    if not seam.get("skipped") and seam.get("likely_seamless") is False:
        signals["seam"] = "border_jump"
    if any(name in checks and not checks[name].get("skipped") for name in ("opening", "opening_tiled")):
        signals["opening"] = "inspect_opening_mask"
    normal = checks.get("normal", {})
    if normal.get("valid") is False:
        signals["normal"] = "invalid_vector"
    elif (
        normal.get("valid") is True
        and not normal.get("skipped")
        and (normal.get("min_length", 1) < 0.9 or normal.get("max_length", 1) > 1.1)
    ):
        # A few opposing slopes can cancel during filtering without failing
        # the aggregate test. Flag the extrema without changing its verdict.
        signals["normal"] = "local_length_deviation"
    return attach(report, signals)


def review(report, expected=()):
    rows = report.get("channels", [])
    signals = {}
    if any(r["state"] in ("unsupported", "ambiguous") for r in rows):
        signals["binding"] = "unsupported_or_duplicate"
    if any(r.get("signal") == "invalid" for r in rows):
        signals["range"] = "nonfinite"
    for page, channel, diagnosis in [
        ("anisotropy", "anisotropylevel", "anisotropy"),
        ("sss", "translucency", "sss"),
        ("emissive", "emissive", "emission"),
        ("metallic", "metallic", "metal"),
        ("normal", "normal", "normal"),
    ]:
        row = next(
            (r for r in rows if r["channel"] == channel and r["source"] and r["pin"]),
            None,
        )
        requested = page in expected or (
            page == "anisotropy"
            and any(r["channel"] == "anisotropyangle" and r["source"] for r in rows)
        )
        if row and row.get("comparison") == "no_display_difference":
            signals[diagnosis] = "no_display_difference"
        elif requested:
            if not row:
                signals[diagnosis] = "missing_binding"
            elif row.get("signal") == "invalid":
                signals[diagnosis] = "invalid_samples"
            elif page != "normal" and row.get("stats", {}).get("max", 1) <= 0:
                signals[diagnosis] = "zero_signal"
            elif row["state"] == "disabled":
                signals[diagnosis] = "disabled_in_beauty"
            elif row.get("signal") == "untested":
                signals[diagnosis] = "unmeasured"
    if report.get("regions", {}).get("metal", {}).get("warnings"):
        signals["metal"] = "metal_region_warning"
    return attach(report, signals)


def composition(report, recipe, isolated):
    signals = {}
    parts = recipe.get("parts", {})
    if isolated:
        signals["binding"] = "independent:" + ",".join(isolated)
    if sum(k.endswith(".roughness") for k in recipe["outputs"]) > 1:
        signals["binding"] = "multiple_roughness_sources"
    for target, source in recipe.get("links", {}).items():
        alias, role = target.split(".", 1)
        if parts.get(alias) == "through_cut" and role == "fracture":
            # A valid role match can still be a partition guide or a shallow scratch.
            signals["opening"] = "verify_fracture_source"
            report.setdefault("warnings", []).append(
                f"Check {source} -> {target}. Use the visible opening for through cuts. "
                "Keep partition guides and scratches separate unless the entire line should cut."
            )
    if signals:
        attach(report, signals)
    elif parts:
        matches = [
            k
            for k, row in index().rows.items()
            if row["kind"] == "assembly"
            and row["layers"]
            and set(row["layers"].values()) <= set(parts.values())
            and set(row["bases"]).intersection(parts.values())
        ]
        if matches:
            report["knowledge"] = {
                "ids": matches,
                "tool": "sd_get_material_guide",
                "reason": "matching_parts",
            }
    return report

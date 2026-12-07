#!/usr/bin/env python3
"""Fail if any installed RUNTIME dependency of linux-handoff is not under a permissive license.

Walks the Requires-Dist tree of the `linux-handoff` distribution with importlib.metadata (extras and
dev dependency groups are not followed), reads each distribution's license metadata and checks it
against an allowlist. Run inside the project environment:  uv run python scripts/check_licenses.py
Exit codes: 0 all allowed, 1 a disallowed/unknown license, 2 root distribution not installed.
"""
from __future__ import annotations

import re
import sys
from importlib import metadata

ROOT = "linux-handoff"

# Normalised (lowercase) SPDX ids / common spellings of permissive licenses.
ALLOWED = {
    "mit", "mit license", "mit-0", "bsd", "bsd license", "bsd-2-clause", "bsd-3-clause", "bsd-3-clause-clear",
    "0bsd", "apache-2.0", "apache 2.0", "apache software license", "apache license 2.0", "apache-2.0 license",
    "isc", "isc license", "isc license (iscl)", "psf-2.0", "python software foundation license", "psf",
    "mpl-2.0", "mozilla public license 2.0 (mpl 2.0)", "unlicense", "the unlicense (unlicense)",
    "zlib", "cc0-1.0", "hpnd",
}
ALLOWED_CLASSIFIERS = {
    "license :: osi approved :: mit license", "license :: osi approved :: bsd license",
    "license :: osi approved :: apache software license", "license :: osi approved :: isc license (iscl)",
    "license :: osi approved :: python software foundation license",
    "license :: osi approved :: mozilla public license 2.0 (mpl 2.0)",
    "license :: osi approved :: the unlicense (unlicense)", "license :: osi approved :: zlib/libpng license",
    "license :: cc0 1.0 universal (cc0 1.0) public domain dedication",
}


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().lower())


def req_name(req: str) -> str | None:
    """Name of a Requires-Dist entry that applies at runtime (no extras); None to skip."""
    spec, _, marker = req.partition(";")
    if "extra" in marker:
        return None
    if marker.strip():
        try:
            from packaging.markers import Marker
            if not Marker(marker.strip()).evaluate({"extra": ""}):
                return None
        except ImportError:
            pass  # cannot evaluate: be conservative and include it
    m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", spec)
    return re.sub(r"[-_.]+", "-", m.group(1)).lower() if m else None


def licenses_of(dist: metadata.Distribution) -> list[str]:
    md = dist.metadata
    found: list[str] = []
    if expr := md.get("License-Expression"):
        found.append(expr)
    found += [c for c in (md.get_all("Classifier") or []) if c.startswith("License ::")]
    lic = md.get("License")
    if lic and len(lic) < 100 and "\n" not in lic:   # long values are pasted license texts
        found.append(lic)
    return found


def is_allowed(lic: str) -> bool:
    n = norm(lic)
    if n in ALLOWED or n in ALLOWED_CLASSIFIERS:
        return True
    parts = [p for p in re.split(r"\s+(?:and|or)\s+|[()]", n) if p.strip()]   # SPDX "A OR B" / "A AND B"
    return len(parts) > 1 and all(norm(p) in ALLOWED for p in parts)


def main() -> int:
    try:
        metadata.distribution(ROOT)
    except metadata.PackageNotFoundError:
        print(f"{ROOT} is not installed; run `uv sync` first", file=sys.stderr)
        return 2
    seen: dict[str, metadata.Distribution] = {}
    todo = [ROOT]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        try:
            d = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            print(f"warning: {name} required but not installed (platform-specific?)", file=sys.stderr)
            continue
        seen[name] = d
        todo += [n for r in (d.requires or []) if (n := req_name(r))]
    bad = 0
    for name, d in sorted(seen.items()):
        if name == ROOT:
            continue
        lics = licenses_of(d)
        ok = any(is_allowed(x) for x in lics)
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name}=={d.version}: {'; '.join(lics) or 'UNKNOWN'}")
    print(f"\n{len(seen) - 1} runtime dependencies checked, {bad} not on the permissive allowlist")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

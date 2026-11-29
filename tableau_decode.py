#!/usr/bin/env python3
"""Decode a Tableau bootstrapSession response into per-worksheet tables.
Response format: "<len>;{json}<len>;{json}". The second JSON holds a shared
data dictionary (values by type) and, per worksheet, columns that point into
it by index. Negative alias indices point into the cstring list.
decode(text) -> {worksheet_name: {column_caption: [values...]}}"""
import json, re


def split_parts(t):
    m = re.search(r"\d+;({.*})\d+;({.*})", t, re.S)
    if not m:
        raise ValueError("not a Tableau bootstrap response")
    return json.loads(m.group(1)), json.loads(m.group(2))


def _find_pmm(obj, depth=0):
    """First dict holding both 'dataDictionary' and 'vizData' anywhere in obj."""
    if depth > 12:
        return None
    if isinstance(obj, dict):
        if "dataDictionary" in obj and "vizData" in obj:
            return obj
        for v in obj.values():
            r = _find_pmm(v, depth + 1)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_pmm(v, depth + 1)
            if r is not None:
                return r
    return None


def _shape(obj, depth=0, maxd=4):
    if depth >= maxd or not isinstance(obj, dict):
        return type(obj).__name__
    return {k: _shape(v, depth + 1, maxd) for k, v in list(obj.items())[:25]}


def decode(t):
    info, data = split_parts(t)
    # USDA/Tableau moved the data inside the bootstrap in Nov 2026
    # (secondaryInfo.presModelMap went missing), so search for it.
    pmm = _find_pmm(data) or _find_pmm(info)
    if pmm is None:
        print("[decode] no data dictionary found. Layout of part 1:", json.dumps(_shape(info))[:3000])
        print("[decode] layout of part 2:", json.dumps(_shape(data))[:3000])
        raise KeyError("data dictionary not found in Tableau bootstrap")
    segs = pmm["dataDictionary"]["presModelHolder"]["genDataDictionaryPresModel"]["dataSegments"]
    full = {}
    for k in sorted(segs, key=lambda x: int(x)):
        for col in segs[k]["dataColumns"]:
            full.setdefault(col["dataType"], []).extend(col["dataValues"])
    sheets = pmm["vizData"]["presModelHolder"]["genPresModelMapPresModel"]["presModelMap"]
    out = {}
    for name, sh in sheets.items():
        try:
            pcd = sh["presModelHolder"]["genVizDataPresModel"]["paneColumnsData"]
        except KeyError:
            continue
        panes = pcd["paneColumnsList"]
        cols = {}
        for c in pcd["vizDataColumns"]:
            cap = c.get("fieldCaption")
            if not cap:
                continue
            vals = []
            for pi, ci in zip(c.get("paneIndices", []), c.get("columnIndices", [])):
                vp = panes[pi]["vizPaneColumns"][ci]
                pool = full.get(c.get("dataType"), [])
                for it in vp.get("aliasIndices", []):
                    vals.append(pool[it] if it >= 0 and it < len(pool) else
                                full.get("cstring", [])[abs(it) - 1] if it < 0 else None)
            cols[cap] = vals
        out[name] = cols
    return out


if __name__ == "__main__":
    import sys
    tables = decode(open(sys.argv[1], encoding="utf-8").read())
    for name, cols in tables.items():
        lens = {k: len(v) for k, v in cols.items()}
        print("\n=== WORKSHEET %r  columns/lengths: %s" % (name, lens))
        n = max(lens.values()) if lens else 0
        keys = [k for k in cols if lens[k] == n]
        for i in range(min(n, 8)):
            print("   ", " | ".join(str(cols[k][i])[:28] for k in keys))

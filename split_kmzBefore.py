#!/usr/bin/env python3
"""
split_kmz.py — Split a large KMZ file into smaller KML files.

Two modes:
  --mode layers   : One KML per Document layer (e.g. Cables, Manholes, …)
  --mode grid     : One KML per geographic grid cell (NxM grid)
  --mode both     : Layer split first; then grid-split any layer above --max-placemarks

Usage examples:
  python split_kmz.py input.kmz --mode layers
  python split_kmz.py input.kmz --mode grid  --grid-cols 3 --grid-rows 3
  python split_kmz.py input.kmz --mode both  --max-placemarks 500
"""

import argparse
import math
import os
import re
import shutil
import zipfile
from copy import deepcopy
from pathlib import Path

try:
    from lxml import etree as ET
except ImportError:
    raise SystemExit("lxml is required: pip install lxml")

KML_NS   = "http://www.opengis.net/kml/2.2"
GX_NS    = "http://www.google.com/kml/ext/2.2"
ATOM_NS  = "http://www.w3.org/2005/Atom"
XSI_NS   = "http://www.w3.org/2001/XMLSchema-instance"

NSMAP = {
    None  : KML_NS,
    "gx"  : GX_NS,
    "atom": ATOM_NS,
    "xsi" : XSI_NS,
}

def Q(tag):
    """Qualify a tag with the KML namespace."""
    return f"{{{KML_NS}}}{tag}"


# ──────────────────────────────────────────────
# Coordinate helpers
# ──────────────────────────────────────────────

def extract_coords(element):
    """Return list of (lon, lat) tuples found anywhere inside element."""
    pairs = []
    for c in element.iter(Q("coordinates")):
        text = (c.text or "").strip()
        for m in re.finditer(r"([-\d.]+),([-\d.]+)", text):
            pairs.append((float(m.group(1)), float(m.group(2))))
    return pairs


def placemark_centroid(pm):
    """Return (lon, lat) centroid for a Placemark, or None if no coords."""
    coords = extract_coords(pm)
    if not coords:
        return None
    return (
        sum(c[0] for c in coords) / len(coords),
        sum(c[1] for c in coords) / len(coords),
    )


# ──────────────────────────────────────────────
# KML I/O
# ──────────────────────────────────────────────

def load_kmz(kmz_path):
    """Extract KMZ and return (lxml tree, {filename: bytes} for files/)."""
    with zipfile.ZipFile(kmz_path) as zf:
        kml_bytes = zf.read("doc.kml")
        images = {}
        for name in zf.namelist():
            if name.startswith("files/"):
                images[name] = zf.read(name)
    parser = ET.XMLParser(recover=True, ns_clean=True)
    tree = ET.fromstring(kml_bytes, parser)
    return tree, images


def build_kml_doc(doc_element, author_name="split_kmz"):
    """Wrap a <Document> element in a minimal <kml> root."""
    root = ET.Element(Q("kml"), nsmap=NSMAP)
    root.append(deepcopy(doc_element))
    return ET.ElementTree(root)


def write_kml(tree, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tree.write(str(path), xml_declaration=True, encoding="UTF-8", pretty_print=True)


def collect_icon_hrefs(element):
    """Return set of 'files/…' hrefs referenced inside element."""
    hrefs = set()
    for icon in element.iter(Q("href")):
        text = (icon.text or "").strip()
        if text.startswith("files/"):
            hrefs.add(text)
    return hrefs


def copy_images(hrefs, images, dest_dir):
    """Copy referenced image bytes into dest_dir/files/."""
    for href in hrefs:
        dest = Path(dest_dir) / href
        dest.parent.mkdir(parents=True, exist_ok=True)
        if href in images:
            dest.write_bytes(images[href])


# ──────────────────────────────────────────────
# Split modes
# ──────────────────────────────────────────────

def split_by_layers(root, images, out_dir):
    """One KML file per <Document> inside the KML root."""
    docs = root.findall(f".//{Q('Document')}")
    if not docs:
        raise ValueError("No <Document> elements found in the KML.")

    results = []
    for doc in docs:
        name_el = doc.find(Q("name"))
        layer_name = (name_el.text or "unnamed").strip()
        safe_name  = re.sub(r"[^\w\-]", "_", layer_name)

        out_path  = Path(out_dir) / f"{safe_name}.kml"
        layer_dir = Path(out_dir) / safe_name

        tree = build_kml_doc(doc)
        write_kml(tree, out_path)

        hrefs = collect_icon_hrefs(doc)
        copy_images(hrefs, images, layer_dir)

        # Move files/ next to the kml (standard KML convention)
        files_src = layer_dir / "files"
        files_dst = Path(out_dir) / f"{safe_name}_files"
        if files_src.exists() and not files_dst.exists():
            shutil.copytree(files_src, files_dst)
            shutil.rmtree(layer_dir)

        pm_count = len(doc.findall(f".//{Q('Placemark')}"))
        results.append((out_path.name, layer_name, pm_count))
        print(f"  ✓  {out_path.name}  ({pm_count} placemarks)")

    return results


def split_document_by_grid(doc, images, out_dir, prefix, cols, rows):
    """Split one <Document>'s Placemarks into a cols×rows grid of KML files."""

    # ── Gather all Placemarks with centroids ──────────────────────────────
    placemarks = doc.findall(f".//{Q('Placemark')}")
    positioned  = []
    no_coords   = []
    for pm in placemarks:
        centroid = placemark_centroid(pm)
        if centroid:
            positioned.append((centroid, pm))
        else:
            no_coords.append(pm)

    if not positioned:
        print(f"  ⚠  {prefix}: no coordinate data — skipped grid split.")
        return []

    lons = [p[0][0] for p in positioned]
    lats = [p[0][1] for p in positioned]
    lon_min, lon_max = min(lons), max(lons)
    lat_min, lat_max = min(lats), max(lats)

    # Small padding so boundary points fall inside a cell
    lon_span = (lon_max - lon_min) or 0.001
    lat_span = (lat_max - lat_min) or 0.001
    lon_min -= lon_span * 0.001
    lat_min -= lat_span * 0.001
    lon_max += lon_span * 0.001
    lat_max += lat_span * 0.001

    cell_lon = (lon_max - lon_min) / cols
    cell_lat = (lat_max - lat_min) / rows

    # ── Collect styles at Document level (not inside Placemarks) ─────────
    style_elements = []
    for child in doc:
        tag = child.tag.split("}")[-1] if "}" in child.tag else child.tag
        if tag in ("Style", "StyleMap", "Schema"):
            style_elements.append(deepcopy(child))

    doc_name_el = doc.find(Q("name"))
    doc_name    = (doc_name_el.text or prefix).strip()

    # ── Assign each Placemark to a cell ──────────────────────────────────
    grid = {}  # (col, row) -> [Placemark, …]
    for (lon, lat), pm in positioned:
        c = min(int((lon - lon_min) / cell_lon), cols - 1)
        r = min(int((lat - lat_min) / cell_lat), rows - 1)
        grid.setdefault((c, r), []).append(pm)

    # No-coord placemarks go into cell (0,0)
    if no_coords:
        grid.setdefault((0, 0), []).extend(no_coords)

    results = []
    for (c, r), cell_pms in sorted(grid.items()):
        cell_label = f"col{c+1}_row{r+1}"
        safe_name  = f"{prefix}_{cell_label}"
        out_path   = Path(out_dir) / f"{safe_name}.kml"

        # Build Document clone with only this cell's Placemarks
        new_doc = ET.Element(Q("Document"), attrib={"id": doc.get("id", safe_name)})
        name_el = ET.SubElement(new_doc, Q("name"))
        name_el.text = f"{doc_name} ({cell_label})"

        for s in style_elements:
            new_doc.append(deepcopy(s))

        folder = ET.SubElement(new_doc, Q("Folder"))
        folder_name = ET.SubElement(folder, Q("name"))
        folder_name.text = doc_name
        for pm in cell_pms:
            folder.append(deepcopy(pm))

        tree = build_kml_doc(new_doc)
        write_kml(tree, out_path)

        hrefs = collect_icon_hrefs(new_doc)
        copy_images(hrefs, images, Path(out_dir) / safe_name)
        # Flatten files/ dir
        files_src = Path(out_dir) / safe_name / "files"
        files_dst = Path(out_dir) / f"{safe_name}_files"
        if files_src.exists() and not files_dst.exists():
            shutil.copytree(files_src, files_dst)
            shutil.rmtree(Path(out_dir) / safe_name)

        results.append((out_path.name, f"{doc_name} {cell_label}", len(cell_pms)))
        print(f"  ✓  {out_path.name}  ({len(cell_pms)} placemarks)")

    return results


def split_by_grid(root, images, out_dir, cols, rows):
    """Grid-split every Document in the KML."""
    docs = root.findall(f".//{Q('Document')}")
    all_results = []
    for doc in docs:
        name_el  = doc.find(Q("name"))
        layer    = (name_el.text or "unnamed").strip()
        safe     = re.sub(r"[^\w\-]", "_", layer)
        results  = split_document_by_grid(doc, images, out_dir, safe, cols, rows)
        all_results.extend(results)
    return all_results


def split_both(root, images, out_dir, cols, rows, max_placemarks):
    """
    Layer split first. For layers above max_placemarks, additionally
    grid-split into a sub-directory.
    """
    docs = root.findall(f".//{Q('Document')}")
    all_results = []

    for doc in docs:
        name_el   = doc.find(Q("name"))
        layer     = (name_el.text or "unnamed").strip()
        safe      = re.sub(r"[^\w\-]", "_", layer)
        pm_count  = len(doc.findall(f".//{Q('Placemark')}"))

        if pm_count <= max_placemarks:
            # Write as single KML
            out_path = Path(out_dir) / f"{safe}.kml"
            tree = build_kml_doc(doc)
            write_kml(tree, out_path)
            hrefs = collect_icon_hrefs(doc)
            copy_images(hrefs, images, Path(out_dir) / safe)
            files_src = Path(out_dir) / safe / "files"
            files_dst = Path(out_dir) / f"{safe}_files"
            if files_src.exists() and not files_dst.exists():
                shutil.copytree(files_src, files_dst)
                shutil.rmtree(Path(out_dir) / safe)
            all_results.append((out_path.name, layer, pm_count))
            print(f"  ✓  {out_path.name}  ({pm_count} placemarks)")
        else:
            # Grid-split into a sub-directory
            sub_dir = Path(out_dir) / safe
            sub_dir.mkdir(parents=True, exist_ok=True)
            print(f"  → {layer} has {pm_count} placemarks — grid splitting ({cols}×{rows}) into {sub_dir}/")
            results = split_document_by_grid(doc, images, sub_dir, safe, cols, rows)
            all_results.extend(results)

    return all_results


# ──────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Split a large KMZ file into smaller KML files.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("kmz", help="Path to the input .kmz file")
    parser.add_argument(
        "--mode", choices=["layers", "grid", "both"], default="layers",
        help="Split mode (default: layers)",
    )
    parser.add_argument(
        "--output-dir", "-o", default=None,
        help="Output directory (default: <kmz_stem>_split/)",
    )
    parser.add_argument(
        "--grid-cols", type=int, default=3,
        help="Number of grid columns (default: 3)",
    )
    parser.add_argument(
        "--grid-rows", type=int, default=3,
        help="Number of grid rows (default: 3)",
    )
    parser.add_argument(
        "--max-placemarks", type=int, default=500,
        help="In 'both' mode: grid-split layers exceeding this count (default: 500)",
    )
    args = parser.parse_args()

    kmz_path = Path(args.kmz)
    if not kmz_path.exists():
        raise SystemExit(f"File not found: {kmz_path}")

    out_dir = Path(args.output_dir) if args.output_dir else kmz_path.parent / f"{kmz_path.stem}_split"
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n📦  Loading {kmz_path.name} …")
    root, images = load_kmz(kmz_path)
    print(f"    {len(images)} image(s) found inside KMZ\n")

    print(f"🔪  Splitting ({args.mode} mode) → {out_dir}/\n")

    if args.mode == "layers":
        results = split_by_layers(root, images, out_dir)
    elif args.mode == "grid":
        results = split_by_grid(root, images, out_dir, args.grid_cols, args.grid_rows)
    else:  # both
        results = split_both(root, images, out_dir, args.grid_cols, args.grid_rows, args.max_placemarks)

    total = sum(r[2] for r in results)
    print(f"\n  Done. {len(results)} file(s), {total} placemarks total → {out_dir}/")


if __name__ == "__main__":
    main()

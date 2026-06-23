#!/usr/bin/env python3
"""
combine_kml.py - Combine multiple KML files into one or more My Maps-ready KML files.

My Maps imports one layer per file and limits each layer to about 2,000 features.

Examples:
    python combine_kml.py a.kml b.kml c.kml
    python combine_kml.py *.kml --max-features 2000
    python combine_kml.py input_dir --output-dir merged
"""

from __future__ import annotations

import argparse
from copy import deepcopy
import re
from pathlib import Path

try:
    from lxml import etree as ET
except ImportError:
    raise SystemExit("lxml is required: pip install lxml")


KML_NS = "http://www.opengis.net/kml/2.2"
GX_NS = "http://www.google.com/kml/ext/2.2"
ATOM_NS = "http://www.w3.org/2005/Atom"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"

NSMAP = {
    None: KML_NS,
    "gx": GX_NS,
    "atom": ATOM_NS,
    "xsi": XSI_NS,
}


def q(tag: str) -> str:
    return f"{{{KML_NS}}}{tag}"


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def parse_kml(path: Path) -> ET.Element:
    parser = ET.XMLParser(recover=True, ns_clean=True)
    tree = ET.parse(str(path), parser)
    return tree.getroot()


def source_document(root: ET.Element) -> ET.Element:
    if local_name(root.tag) == "Document":
        return root

    doc = root.find(q("Document"))
    if doc is None:
        raise ValueError("No <Document> element found in KML")
    return doc


def label_for(path: Path, doc: ET.Element) -> str:
    name_el = doc.find(q("name"))
    if name_el is not None and (name_el.text or "").strip():
        return name_el.text.strip()
    return path.stem


def element_label(element: ET.Element, fallback: str) -> str:
    name_el = element.find(q("name"))
    if name_el is not None and (name_el.text or "").strip():
        return name_el.text.strip()
    return fallback


FEATURE_TAGS = {
    "Placemark",
    "GroundOverlay",
    "PhotoOverlay",
    "ScreenOverlay",
    "NetworkLink",
    "Tour",
}

IGNORED_CHILD_TAGS = {
    "name",
    "description",
    "open",
    "visibility",
    "Snippet",
}

STYLE_TAGS = {"Style", "StyleMap", "Schema"}


def is_feature_element(element: ET.Element) -> bool:
    return local_name(element.tag) in FEATURE_TAGS


def collect_features(container: ET.Element) -> list[ET.Element]:
    features: list[ET.Element] = []
    for child in list(container):
        tag = local_name(child.tag)
        if tag in IGNORED_CHILD_TAGS or tag in STYLE_TAGS:
            continue
        if tag in {"Document", "Folder"}:
            features.extend(collect_features(child))
        elif is_feature_element(child):
            features.append(deepcopy(child))
    return features


def collect_styles(container: ET.Element) -> list[ET.Element]:
    styles: list[ET.Element] = []
    for child in list(container):
        tag = local_name(child.tag)
        if tag in STYLE_TAGS:
            styles.append(deepcopy(child))
    return styles


def chunk_list(items: list[ET.Element], max_items: int) -> list[list[ET.Element]]:
    return [items[index : index + max_items] for index in range(0, len(items), max_items)]


def prefix_style_ids(chunk: ET.Element, prefix: str) -> ET.Element:
    id_map: dict[str, str] = {}

    for element in chunk.iter():
        tag = local_name(element.tag)
        if tag in {"Style", "StyleMap", "Schema"}:
            old_id = element.get("id")
            if old_id:
                new_id = f"{prefix}_{old_id}"
                element.set("id", new_id)
                id_map[old_id] = new_id

    if id_map:
        for style_url in chunk.iter(q("styleUrl")):
            text = (style_url.text or "").strip()
            if text.startswith("#"):
                target = text[1:]
                if target in id_map:
                    style_url.text = f"#{id_map[target]}"

    return chunk


def chunk_feature_count(chunk: ET.Element) -> int:
    count = 0
    for child in list(chunk):
        tag = local_name(child.tag)
        if tag in STYLE_TAGS or tag in IGNORED_CHILD_TAGS:
            continue
        count += 1
    return count


def collect_inputs(inputs: list[str]) -> list[Path]:
    files: list[Path] = []
    for item in inputs:
        path = Path(item)
        if not path.exists():
            raise SystemExit(f"File or directory not found: {path}")
        if path.is_dir():
            files.extend(sorted(path.glob("*.kml")))
        elif path.suffix.lower() == ".kml":
            files.append(path)

    if not files:
        raise SystemExit("No .kml files found in the provided inputs")

    return files


def source_chunks_from_file(path: Path, max_features: int) -> list[ET.Element]:
    root = parse_kml(path)
    source_doc = source_document(root)
    source_label = label_for(path, source_doc)
    prefix = re.sub(r"[^A-Za-z0-9_-]", "_", str(path.resolve()))

    features = collect_features(source_doc)
    styles = collect_styles(source_doc)

    if not features:
        return []

    chunks: list[ET.Element] = []
    for index, feature_batch in enumerate(chunk_list(features, max_features), start=1):
        chunk = ET.Element(q("Document"))
        name_el = ET.SubElement(chunk, q("name"))
        name_el.text = f"{source_label} ({index})" if len(features) > max_features else source_label
        for style in styles:
            chunk.append(deepcopy(style))
        for feature in feature_batch:
            chunk.append(deepcopy(feature))
        chunks.append(prefix_style_ids(chunk, f"{prefix}_{index}"))

    return chunks


def build_tree(items: list[ET.Element], batch_name: str) -> ET.ElementTree:
    root = ET.Element(q("kml"), nsmap=NSMAP)
    document = ET.SubElement(root, q("Document"))
    name_el = ET.SubElement(document, q("name"))
    name_el.text = batch_name

    seen_style_ids: set[str] = set()

    for item in items:
        for child in list(item):
            tag = local_name(child.tag)
            if tag in IGNORED_CHILD_TAGS:
                continue
            if tag in STYLE_TAGS:
                style_id = child.get("id")
                if style_id and style_id in seen_style_ids:
                    continue
                document.append(deepcopy(child))
                if style_id:
                    seen_style_ids.add(style_id)
                continue
            document.append(deepcopy(child))

    return ET.ElementTree(root)


def serialize_tree(tree: ET.ElementTree) -> bytes:
    return ET.tostring(tree.getroot(), xml_declaration=True, encoding="UTF-8", pretty_print=True)


def batch_items(items: list[ET.Element], max_features: int) -> list[list[ET.Element]]:
    batches: list[list[ET.Element]] = []
    current: list[ET.Element] = []
    current_features = 0

    for item in items:
        item_features = chunk_feature_count(item)
        if item_features > max_features:
            raise ValueError("A chunk still exceeds the feature limit")

        if current and current_features + item_features > max_features:
            batches.append(current)
            current = [item]
            current_features = item_features
        else:
            current.append(item)
            current_features += item_features

    if current:
        batches.append(current)

    return batches


def write_batches(batches: list[list[ET.Element]], out_dir: Path, base_name: str, max_features: int) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    width = max(2, len(str(len(batches))))
    for index, batch in enumerate(batches, start=1):
        batch_name = base_name if len(batches) == 1 else f"{base_name}_{index:0{width}d}"
        tree = build_tree(batch, batch_name)
        content = serialize_tree(tree)
        out_path = out_dir / f"{batch_name}.kml"
        out_path.write_bytes(content)

        features = sum(chunk_feature_count(item) for item in batch)
        print(f"  ✓  {out_path.name} ({features} features)")

        written.append(out_path)

    return written


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Combine multiple KML files into one or more size-limited KML files.",
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        help="Input .kml files and/or directories containing .kml files",
    )
    parser.add_argument(
        "--output-dir",
        "-o",
        default="kml_combined",
        help="Directory for combined output files (default: kml_combined)",
    )
    parser.add_argument(
        "--base-name",
        default="combined",
        help="Base name for generated KML files (default: combined)",
    )
    parser.add_argument(
        "--max-features",
        type=int,
        default=2000,
        help="Maximum features per output file / layer (default: 2000)",
    )
    args = parser.parse_args()

    files = collect_inputs(args.inputs)

    items: list[ET.Element] = []
    for path in files:
        items.extend(source_chunks_from_file(path, args.max_features))

    batches = batch_items(items, args.max_features)

    print(f"Found {len(files)} input file(s)")
    print(f"Writing {len(batches)} output file(s) to {args.output_dir}")
    write_batches(batches, Path(args.output_dir), args.base_name, args.max_features)


if __name__ == "__main__":
    main()
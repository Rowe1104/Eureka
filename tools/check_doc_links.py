"""Check repository document references against the files shipped in verify."""

import argparse
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit


def check_doc_links(source: Path, image: Path | None = None) -> int:
    source = source.resolve()
    roots = (source,) if image is None else (source, image.resolve())
    docs = source / "docs"
    documents = [source / "README.md", source / "AGENTS.md", *docs.rglob("*.md")]
    targets = {path.relative_to(source) for path in (*documents, *docs.rglob("*.png"))}
    count = 0
    for document in documents:
        for link in re.findall(r"\[[^\]\n]*\]\(([^)\n]+)\)", document.read_text(encoding="utf-8")):
            url = urlsplit(link.removeprefix("<").removesuffix(">"))
            if url.scheme or url.netloc or not url.path or url.path.startswith("/"):
                continue
            targets.add(document.parent.relative_to(source) / unquote(url.path))
            count += 1
    for root in roots:
        for target in sorted(targets):
            path = (root / target).resolve()
            if not path.is_relative_to(root) or not path.exists():
                raise ValueError(f"Missing or invalid document path under {root}: {target}")
            if path.suffix.lower() == ".png":
                with path.open("rb") as handle:
                    if handle.read(8) != b"\x89PNG\r\n\x1a\n":
                        raise ValueError(f"Invalid PNG signature: {target}")
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path.cwd())
    parser.add_argument("--image", type=Path)
    args = parser.parse_args()
    print(f"Checked {check_doc_links(args.source, args.image)} local document links")

"""Compress raster assets to WebP without changing the source files.

Run: python scripts/optimize_images.py path/to/art.png [more.jpg] --quality 82
Requires Pillow: python -m pip install 'homebase[assets]' (or Pillow directly).
Vector SVGs remain native; this tool accepts Pillow-supported raster formats.
"""

from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path

try:
    from PIL import Image, ImageOps
except ImportError:
    raise SystemExit("Install the image compressor first: python -m pip install Pillow") from None


DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / "homebase" / "static" / "image"


def optimize(
    source: Path,
    output_dir: Path,
    *,
    quality: int,
    max_width: int | None,
    overwrite: bool = False,
) -> Path:
    source = source.resolve(strict=True)
    destination = output_dir.resolve() / f"{source.stem}.webp"
    with Image.open(source) as original:
        if getattr(original, "n_frames", 1) > 1:
            raise ValueError("Animated images need a dedicated animation export; source kept.")
        image = ImageOps.exif_transpose(original)
        image = image.convert(
            "RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB"
        )
        resized = bool(max_width and image.width > max_width)
        if max_width is not None and resized:
            image.thumbnail((max_width, image.height), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, format="WEBP", quality=quality, method=6, exact=True)
        encoded = buffer.getvalue()
        # Reusing an already optimized WebP avoids increasing its size or losing quality.
        if original.format == "WEBP" and not resized and source.stat().st_size <= len(encoded):
            encoded = source.read_bytes()
    # In-place recompression could destroy a source. Already-small WebP is a safe no-op.
    if destination == source:
        if encoded == source.read_bytes():
            return source
        raise ValueError("Output would replace the source. Choose a different --output directory.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and destination.read_bytes() != encoded and not overwrite:
        raise ValueError(
            f"Output already exists: {destination.name}. Choose a different output directory."
        )
    destination.write_bytes(encoded)
    return destination


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "sources", type=Path, nargs="+", help="PNG, JPEG, WebP, or another raster image"
    )
    parser.add_argument("--output", "-o", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--overwrite", action="store_true", help="Replace existing outputs; never replaces a source"
    )
    parser.add_argument("--quality", type=int, default=82, help="WebP quality, 1–100 (default: 82)")
    parser.add_argument(
        "--max-width", type=int, default=None, help="Resize wider images; never enlarge"
    )
    args = parser.parse_args()
    if not 1 <= args.quality <= 100:
        parser.error("--quality must be between 1 and 100")
    if args.max_width is not None and args.max_width < 1:
        parser.error("--max-width must be positive")
    failed = False
    for source in args.sources:
        try:
            destination = optimize(
                source,
                args.output,
                quality=args.quality,
                max_width=args.max_width,
                overwrite=args.overwrite,
            )
            before, after = source.stat().st_size, destination.stat().st_size
            saved = (1 - after / before) * 100 if before else 0
            print(f"{source.name} -> {destination} ({after:,} bytes; {saved:.0f}% smaller)")
        except (OSError, ValueError) as exc:
            print(f"{source}: {exc}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())

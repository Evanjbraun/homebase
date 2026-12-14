# Image assets

`icons.svg` vendors 24 icons from Lucide 1.7.0 as a local SVG sprite. Its original
paths come from the `lucide-react` package; the application needs neither React nor
an icon CDN. The full upstream ISC license and the included Feather MIT notice are
preserved in `LUCIDE-LICENSE.txt`.

Source: https://github.com/lucide-icons/lucide

Sprite IDs retain Homebase's UI names; each symbol's `data-lucide` attribute records
the upstream icon name. Icons inherit the current text color in both themes.
`brand-mark.svg` is Homebase's own geometric mark.

For future raster assets, run `python scripts/optimize_images.py path/to/image.png`.
The installed Pillow compressor writes WebP here without replacing the source file.

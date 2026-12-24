"""Render PDF pages with PDFium instead of Poppler's command-line tools.

Thumbnails, redaction, page images for agents and the FUNSD export all call
``pdf2image.convert_from_bytes``, some of them inside Doc Chipper and pdfredact.
It runs Poppler's ``pdftoppm``, which a Mac or Windows PC does not have.
``use_pdfium_for_pdf2image`` puts the function below in its place. ``pypdfium2``
is a wheel on every platform.

Like ``pdftoppm``, the renderer is a process of its own: PDFium must not be
called from two threads (it corrupts memory), and a PDF that crashes it must not
take the server down.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL.Image import Image

_DEFAULT_DPI = 200  # pdf2image's
_POINTS_PER_INCH = 72
_PNG_COMPRESSION = 1  # the files are read back at once
# Larger than any page (PDF allows 14,400 points), on every side of the origin.
_BEYOND_ANY_PAGE = 100_000


def convert_from_bytes(
    pdf_file: bytes,
    dpi: int = _DEFAULT_DPI,
    first_page: int | None = None,
    last_page: int | None = None,
    size: tuple[int | None, int | None] | None = None,
    fmt: str | None = None,
    poppler_path: str | None = None,
    use_pdftocairo: bool = False,
) -> list[Image]:
    """Stand-in for ``pdf2image.convert_from_bytes``: one RGB image per page.

    Pages count from 1. ``size`` is ``(width, height)`` in pixels and overrides
    ``dpi``; with one of the two ``None`` the page keeps its proportions.
    ``fmt``, ``poppler_path`` and ``use_pdftocairo`` say how Poppler hands the
    images over and have no meaning here. Any other option is an error rather
    than ignored.
    """
    from PIL import Image

    width, height = size or (None, None)
    options = {
        "dpi": dpi,
        "first-page": first_page,
        "last-page": last_page,
        "width": width,
        "height": height,
    }
    with tempfile.TemporaryDirectory() as folder:
        completed = subprocess.run(
            # -I: only the interpreter's own packages. -B: an installed app's
            # files must not change.
            [sys.executable, "-I", "-B", __file__, folder]
            + [f"--{name}={value}" for name, value in options.items() if value],
            input=pdf_file,
            capture_output=True,
            # Windows would open a console window for every document otherwise.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if completed.returncode != 0:
            reason = completed.stderr.decode(errors="replace").strip()
            raise ValueError(
                "Could not render the PDF: "
                f"{reason.splitlines()[-1] if reason else completed.returncode}"
            )
        images = []
        for path in sorted(Path(folder).iterdir()):
            with Image.open(path) as image:
                images.append(image.convert("RGB"))
        return images


def use_pdfium_for_pdf2image() -> None:
    """Make every later ``from pdf2image import convert_from_bytes`` use PDFium."""
    import pdf2image

    pdf2image.convert_from_bytes = convert_from_bytes  # type: ignore[assignment]


def _render_pages(options: argparse.Namespace) -> None:
    """Write one PNG per page of the PDF on standard input."""
    import pypdfium2

    with pypdfium2.PdfDocument(sys.stdin.buffer.read()) as pdf:
        pdf.init_forms()  # draw the values of filled-in form fields
        last_page = min(options.last_page or len(pdf), len(pdf))
        for number in range(options.first_page, last_page + 1):
            with closing(pdf[number - 1]) as page:
                # The whole page, as Poppler draws it and as PAWLs measures it. PDFium
                # draws the crop box, which would shift every redaction on the page.
                # It limits the crop box to the media box itself. get_mediabox()
                # cannot be used: it reports US Letter for a page that inherits its
                # media box.
                page.set_cropbox(
                    -_BEYOND_ANY_PAGE,
                    -_BEYOND_ANY_PAGE,
                    _BEYOND_ANY_PAGE,
                    _BEYOND_ANY_PAGE,
                )
                page_width, page_height = page.get_size()
                scale = options.dpi / _POINTS_PER_INCH
                if options.width or options.height:
                    scale = max(
                        (options.width or 0) / page_width,
                        (options.height or 0) / page_height,
                    )
                with closing(page.render(scale=scale)) as bitmap:
                    image = bitmap.to_pil().convert("RGB")
                exact = (options.width or image.width, options.height or image.height)
                if image.size != exact:
                    image = image.resize(exact)
                image.save(
                    Path(options.folder) / f"{number:08d}.png",
                    compress_level=_PNG_COMPRESSION,
                )


def main() -> None:
    """The child process."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder")
    parser.add_argument("--dpi", type=float, default=_DEFAULT_DPI)
    parser.add_argument("--first-page", type=int, default=1)
    parser.add_argument("--last-page", type=int)
    parser.add_argument("--width", type=int)
    parser.add_argument("--height", type=int)
    _render_pages(parser.parse_args())


if __name__ == "__main__":
    main()

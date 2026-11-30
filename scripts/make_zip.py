"""Create a ZIP archive of a folder (the folder itself is the archive root). Usage: make_zip.py <folder> <zip>"""
import sys
import zipfile
from pathlib import Path

src, dst = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as z:
    for f in sorted(src.rglob("*")):
        if f.is_file():
            z.write(f, Path(src.name) / f.relative_to(src))
print(f"{dst.name}: {dst.stat().st_size / 1048576:.1f} MB")

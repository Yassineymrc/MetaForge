"""Launcher used by the packaged executable (equivalent to ``python -m app``)."""
import sys

from app.ui.main import main

if __name__ == "__main__":
    sys.exit(main())

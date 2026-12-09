"""Double-clickable launcher (no console window)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from homecam.app import main  # noqa: E402

sys.exit(main(sys.argv))

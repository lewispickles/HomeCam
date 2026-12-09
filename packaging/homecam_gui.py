"""Entry point for the installed HomeCam.exe (no console window)."""
import sys

from homecam.app import main

sys.exit(main(sys.argv))

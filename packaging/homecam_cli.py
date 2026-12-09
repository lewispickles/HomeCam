"""Entry point for homecam-cli.exe: HomeCam starts this (hidden) to run the
EZVIZ command-line tool for streams and clip downloads."""
import sys

from homecam.ezcli import run

sys.exit(run(sys.argv[1:]))

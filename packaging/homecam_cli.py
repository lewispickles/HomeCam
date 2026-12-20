"""Entry point for homecam-cli.exe: HomeCam starts this (hidden) to run the
EZVIZ command-line tool for streams and clip downloads. The release build also
runs `homecam-cli.exe --selftest-webrtc` to prove Ring live view's WebRTC
component works inside the packaged app."""
import sys

if sys.argv[1:2] == ["--selftest-webrtc"]:
    from homecam.webrtc_selftest import main
    sys.exit(main())

from homecam.ezcli import run

sys.exit(run(sys.argv[1:]))

"""Entry point for homecam-cli.exe: HomeCam starts this (hidden) to run the
EZVIZ command-line tool for streams and clip downloads. The release build also
runs `homecam-cli.exe --selftest-webrtc` to prove Ring live view's WebRTC
component works inside the packaged app."""
import sys

if sys.argv[1:2] == ["--selftest-ring-push"]:
    try:
        from ring_doorbell import RingEventListener  # noqa: F401
        from firebase_messaging import FcmPushClient  # noqa: F401
        import http_ece  # noqa: F401
        print("RING PUSH SELFTEST OK")
        sys.exit(0)
    except Exception as e:  # noqa: BLE001
        print(f"FAIL: Ring push component missing: {type(e).__name__}: {e}")
        sys.exit(1)

if sys.argv[1:2] == ["--selftest-webrtc"]:
    from homecam.webrtc_selftest import main
    sys.exit(main())

from homecam.ezcli import run

sys.exit(run(sys.argv[1:]))

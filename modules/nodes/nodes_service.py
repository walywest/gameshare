"""Start the nodes service: python nodes_service.py --host 127.0.0.1 --port 8791"""
import argparse
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from nodesvc.server import serve  # noqa: E402

if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8791)
    a = p.parse_args()
    # SIGTERM (the supervisor's stop) unwinds through serve(), which stops harmonia.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    serve(a.host, a.port)

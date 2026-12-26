"""Quick Flask dev server for the static site in website/.

Usage:
    python3 dev_server.py            # http://127.0.0.1:5000
    python3 dev_server.py --port 8000
"""

import argparse
from pathlib import Path

from flask import Flask, send_from_directory

WEBSITE_DIR = Path(__file__).resolve().parent / "website"

app = Flask(__name__)


@app.route("/")
def index():
    return send_from_directory(WEBSITE_DIR, "index.html")


@app.route("/<path:filename>")
def static_files(filename: str):
    return send_from_directory(WEBSITE_DIR, filename)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    print(f"Serving {WEBSITE_DIR} on http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=True)

"""Run the server locally: ``python -m flightweb --host 0.0.0.0 --port 8000``.

For a long-lived deployment run behind waitress (bundled in requirements):
``waitress-serve --host=0.0.0.0 --port=8000 flightweb.app:create_app`` is
equivalent; the Dockerfile does exactly that.
"""

import argparse
import os


def main() -> None:
    parser = argparse.ArgumentParser(description="Self-hosted OpenFlight cloud server.")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--data", default=os.environ.get("DATA_DIR", "data"))
    args = parser.parse_args()

    from .app import create_app

    app = create_app(args.data)
    try:
        from waitress import serve

        print(f"FlightWeb self-hosted server on http://{args.host}:{args.port}")
        serve(app, host=args.host, port=args.port, threads=8)
    except ImportError:
        app.run(host=args.host, port=args.port)


if __name__ == "__main__":  # pragma: no cover
    main()

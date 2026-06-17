"""Entrypoint: `python -m lease`. Delegates to the fail-fast `main` in the server shell."""

import sys

from lease.server import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

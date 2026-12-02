"""Allow ``python -m memsync`` to run the same entry point as the console script."""

from memsync.cli import main

if __name__ == "__main__":
    raise SystemExit(main())

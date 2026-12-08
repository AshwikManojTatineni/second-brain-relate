"""Second Brain with Relate: a private taste graph that turns Muse activity into cited research."""

__version__ = "0.1.0"


def main() -> None:
    import sys

    from .cli import main as _main

    sys.exit(_main())

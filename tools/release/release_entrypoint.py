"""Thin developer-only console entrypoint forwarding `uv run release` to .github/scripts/release_cli.py."""

from pathlib import Path
from typing import Optional, Sequence

import sys


def main(argv: Optional[Sequence[str]] = None) -> int:
    repo_root = Path(__file__).resolve().parents[2]
    scripts_dir = repo_root / ".github" / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))

    import release_cli

    return release_cli.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())

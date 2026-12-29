# SPDX-License-Identifier: Apache-2.0
"""Load pytest from the trusted interpreter and test the selected checkout."""

from pathlib import Path
import sys


if __name__ == "__main__":
    import pytest

    root = Path.cwd()
    # Match python -m pytest while ignoring user site and inherited PYTHONPATH.
    # Prefer a local src layout over a package installed from a different tree.
    sys.path.insert(0, str(root))
    if (root / "src").is_dir():
        sys.path.insert(0, str(root / "src"))
    sys.exit(pytest.main(sys.argv[1:]))

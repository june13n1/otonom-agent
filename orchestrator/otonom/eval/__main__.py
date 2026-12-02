"""``python -m otonom.eval`` giriş noktası.

Kullanım::

    python -m otonom.eval
    python -m otonom.eval --suite evals/golden --json
"""

from __future__ import annotations

import sys

from .harness import main

if __name__ == "__main__":
    sys.exit(main())

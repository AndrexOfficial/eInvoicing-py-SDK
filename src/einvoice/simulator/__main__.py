"""``python -m einvoice.simulator --provider aruba --port 8080``."""
import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())

from pathlib import Path
import sys

# Ensure backend/ (containing bg_engines and app) is importable regardless of cwd.
_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

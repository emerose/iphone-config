import json
import sys

# Guard before any package import: on an older Python the imports below fail with an
# ImportError or SyntaxError that would read as a bug in iphonectl. Keep this block
# runnable on old Pythons (no newer syntax).
if sys.version_info < (3, 11):  # noqa: UP036
    major, minor = sys.version_info[:2]
    error = {
        "code": "LIBRARY_MISSING",
        "message": f"iphonectl needs Python 3.11 or later; this is Python {major}.{minor}.",
        "fix": "Install Python 3.11+ or uv on this Mac, then run again.",
    }
    print(json.dumps({"ok": False, "data": None, "error": error}))
    raise SystemExit(1)

from iphonectl.cli import main  # noqa: E402

raise SystemExit(main())

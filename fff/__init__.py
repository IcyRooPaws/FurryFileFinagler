"""FurryFileFinagler media archiving, source search, and library management toolkit."""

# The only place the version is set; pyproject.toml reads it. Every commit gets one, with a
# matching entry at the top of CHANGELOG.md (tests/test_docs.py checks they agree).
__version__ = "1.38.0"

# Nothing is ever moved, renamed or deleted out of a protected_directories entry, by any code path.
from fff.common import protected as _protected  # noqa: E402

_protected.install()

# A 'fff daily' stage records every file operation and warning for the daily report
# (only when 'fff daily' started this process; see fff/common/run_report.py).
from fff.common import run_report as _run_report  # noqa: E402

_run_report.install()

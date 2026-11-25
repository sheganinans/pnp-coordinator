"""Load in an authorized Python eval with `%load frontier_tools.py`; mount by exact name."""
from frontier import DEFAULT as _frontier_root
from frontier_read import read_page as _read_page


@tool  # type: ignore[name-defined]  # omp's Python eval prelude registers this capability.
def frontier_lookup(view: str, key: str, cursor: str = '', pin: str = '') -> dict:
    """Read one local frontier page: core/notes (topic), catalog (term), history (gap/PR), or commits (gap/path).

    Reuse the returned pin and cursor for the next accepted page. Continue if unavailable;
    an unavailable or empty page does not establish absence.
    This tool does not call a model, access a network, or write frontier state.
    """
    return _read_page(_frontier_root, view, key, cursor, pin)

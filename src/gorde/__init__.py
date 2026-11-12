"""gorde: multi-engine database backup and restore on restic."""

from gorde._version import __version__
from gorde.sdk import Gorde

__all__ = ["Gorde", "__version__"]

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("salamanda-orchestrator")
except PackageNotFoundError:  # source checkout before package installation
    __version__ = "0.6.2"

# Keep the established local executor implementation untouched while allowing
# configured multi-node installations to route execution through the additive
# node-aware bridge before plan_worker imports executor symbols.
from .executor_hooks import install as _install_executor_hooks

_install_executor_hooks()
del _install_executor_hooks

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("salamanda-orchestrator")
except PackageNotFoundError:  # source checkout before package installation
    __version__ = "0.7.0"

# Keep the established local executor implementation untouched while allowing
# configured multi-node installations to route execution through the additive
# node-aware bridge before plan_worker imports executor symbols.
from .executor_hooks import install as _install_executor_hooks

_install_executor_hooks()
del _install_executor_hooks

# A remote exit-0 is not controller-visible success when sync_back=True unless
# the node returns a valid delta and the exact bytes are present in the
# controller worktree. Install this after the multi-node bridge so it wraps the
# final MultiNodeExecutor implementation.
from .remote_output_guard import install as _install_remote_output_guard

_install_remote_output_guard()
del _install_remote_output_guard

# Bind persistent node-agent child jobs to the exact remote_job_runner.py source
# imported beside remote_node.py. This removes a second, ambiguous `-m`
# resolution step on Windows and records the runner source/python in job
# provenance.
from .remote_node_exact_runner import install as _install_remote_node_exact_runner

_install_remote_node_exact_runner()
del _install_remote_node_exact_runner

# Preserve fail-closed semantics for legacy host-loss evidence and managed-policy
# adoption after a task was already admitted. This is additive to the exact
# runner/output guards above and is exercised by the full integration suite.
from .regression_guards import install as _install_regression_guards

_install_regression_guards()
del _install_regression_guards

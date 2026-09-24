from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("salamanda-orchestrator")
except PackageNotFoundError:  # source checkout before package installation
    __version__ = "0.6.2"

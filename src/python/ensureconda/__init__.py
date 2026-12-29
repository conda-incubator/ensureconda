from .api import (
    CondaExecutable,
    DownloadedExecutableError,
    Flavor,
    InstallPolicy,
    NotPublishedError,
    UnsupportedPlatformError,
    ensure,
    ensureconda,
    identify,
    platform_subdir,
    which,
)

__all__ = [
    "CondaExecutable",
    "DownloadedExecutableError",
    "Flavor",
    "InstallPolicy",
    "NotPublishedError",
    "UnsupportedPlatformError",
    "ensure",
    "ensureconda",
    "identify",
    "platform_subdir",
    "which",
    "__version__",
]

try:
    from ._version import version as __version__
except ImportError:
    from importlib.metadata import version

    __version__ = version("ensureconda")

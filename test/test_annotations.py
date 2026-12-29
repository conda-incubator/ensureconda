from typing import Callable, get_type_hints

import pytest

import ensureconda
from ensureconda import api, installer, resolve


@pytest.mark.parametrize(
    "function",
    [
        api.ensure,
        api.ensureconda,
        api.identify,
        api.platform_subdir,
        api.which,
        api.determine_conda_version,
        api.determine_mamba_version,
        api.determine_micromamba_version,
        installer.install_conda_exe,
        installer.install_micromamba,
    ],
)
def test_public_annotations_can_be_evaluated(function: Callable[..., object]) -> None:
    """Documentation and runtime type tools must work on every supported Python."""
    assert get_type_hints(function)


def test_top_level_exports() -> None:
    for name in ensureconda.__all__:
        assert hasattr(ensureconda, name), name
    assert ensureconda.platform_subdir is resolve.platform_subdir
    assert ensureconda.which is resolve.which
    assert ensureconda.UnsupportedPlatformError is resolve.UnsupportedPlatformError
    assert ensureconda.NotPublishedError is installer.NotPublishedError
    assert ensureconda.DownloadedExecutableError is installer.DownloadedExecutableError
    assert ensureconda.Flavor is api.Flavor
    assert ensureconda.InstallPolicy is api.InstallPolicy
    assert isinstance(ensureconda.platform_subdir(), str)

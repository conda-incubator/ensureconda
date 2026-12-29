import errno
import logging
import os
from pathlib import Path
from typing import (
    Callable,
    Dict,
    Iterator,
    List,
    Literal,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from ensureconda.determine_versions import CondaExecutable as CondaExecutable
from ensureconda.determine_versions import Flavor as Flavor
from ensureconda.determine_versions import (
    _flavor_from_name,
    _flavor_from_output,
    _Observations,
    _parse_version,
    _StrPath,
    _version_output,
    _VersionConstraint,
    check_executable,
)
from ensureconda.determine_versions import (
    determine_conda_version as determine_conda_version,
)
from ensureconda.determine_versions import (
    determine_mamba_version as determine_mamba_version,
)
from ensureconda.determine_versions import (
    determine_micromamba_version as determine_micromamba_version,
)
from ensureconda.determine_versions import has_version_constraint, requirement_text
from ensureconda.installer import DownloadedExecutableError as DownloadedExecutableError
from ensureconda.installer import NoCompatibleVersionError
from ensureconda.installer import NotPublishedError as NotPublishedError
from ensureconda.installer import install_conda_exe, install_micromamba
from ensureconda.resolve import UnsupportedPlatformError as UnsupportedPlatformError
from ensureconda.resolve import (
    _executable_from_env,
    _is_bare_command_name,
    _is_directory_spelling,
    absolute_path,
    conda_executables,
    conda_standalone_executables,
    mamba_executables,
    micromamba_executables,
)
from ensureconda.resolve import platform_subdir as platform_subdir
from ensureconda.resolve import which as which

logger = logging.getLogger(__name__)

InstallPolicy = Literal["never", "fallback", "per-target", "force"]

_FLAVORS: Tuple[Flavor, ...] = ("mamba", "micromamba", "conda", "conda_standalone")
_TARGET_FLAVORS = {canonicalize_name(flavor): flavor for flavor in _FLAVORS}
_INSTALL_POLICIES: Tuple[InstallPolicy, ...] = (
    "never",
    "fallback",
    "per-target",
    "force",
)


def _legacy_targets(
    *,
    mamba: bool,
    micromamba: bool,
    conda: bool,
    conda_exe: bool,
    min_conda_version: Optional[Version],
    min_mamba_version: Optional[Version],
) -> List[Tuple[Flavor, Optional[Version]]]:
    """Translate the old API and CLI flags without stringifying minimums."""
    targets: List[Tuple[Flavor, Optional[Version]]] = []
    if mamba:
        targets.append(("mamba", min_mamba_version))
    if micromamba:
        targets.append(("micromamba", min_mamba_version))
    if conda:
        targets.append(("conda", min_conda_version))
    if conda_exe:
        targets.append(("conda_standalone", min_conda_version))
    return targets


def ensureconda(
    *,
    mamba: bool = True,
    micromamba: bool = True,
    conda: bool = True,
    conda_exe: bool = True,
    no_install: bool = False,
    min_conda_version: Optional[Version] = None,
    min_mamba_version: Optional[Version] = None,
) -> Optional[Path]:
    """Old API returning an executable path, or None.

    The booleans select targets in the legacy order: mamba, micromamba, conda,
    conda_standalone. Search and attempt installation for each target before
    moving on. Version probes run only when a minimum version is requested.
    The shell launcher search is the same as for ensure(). A conda-only search
    skips known mamba and micromamba executables. For compatibility it can
    still accept an unidentified conda wrapper with no minimum or a zero minimum.

    For an ordered target sequence and executable metadata, use :func:`ensure`.
    """
    targets = _legacy_targets(
        mamba=mamba,
        micromamba=micromamba,
        conda=conda,
        conda_exe=conda_exe,
        min_conda_version=min_conda_version,
        min_mamba_version=min_mamba_version,
    )
    result = _ensure(
        targets,
        install="never" if no_install else "per-target",
        probe_version=False,
    )
    return None if result is None else result.path


def _parse_target(target: str) -> Tuple[Flavor, SpecifierSet]:
    """Parse a tool name and optional version constraints.

    >>> _parse_target("Conda-Standalone")
    ('conda_standalone', <SpecifierSet('')>)
    >>> flavor, constraint = _parse_target("micromamba>=2,<3")
    >>> flavor
    'micromamba'
    >>> [constraint.contains(v) for v in ["1.9", "2.5", "3.0"]]
    [False, True, False]
    >>> _, constraint = _parse_target("conda==25.*")
    >>> constraint.contains("25.1")
    True
    >>> _parse_target("micromamba>=1.0+local")
    Traceback (most recent call last):
        ...
    ValueError: Invalid target 'micromamba>=1.0+local'
    >>> _parse_target("python")
    Traceback (most recent call last):
        ...
    ValueError: Unknown target 'python'; expected mamba, micromamba, conda, or conda_standalone, optionally followed by version constraints
    """
    try:
        requirement = Requirement(target)
    except InvalidRequirement as error:
        raise ValueError(f"Invalid target {target!r}") from error

    flavor = _TARGET_FLAVORS.get(canonicalize_name(requirement.name))
    if flavor is None:
        raise ValueError(
            f"Unknown target {target!r}; expected mamba, micromamba, conda, "
            "or conda_standalone, optionally followed by version constraints"
        )
    if requirement.extras or requirement.marker is not None or requirement.url:
        raise ValueError(f"Invalid target {target!r}")
    return flavor, requirement.specifier


def ensure(
    targets: Sequence[str] = _FLAVORS,
    *,
    install: InstallPolicy = "fallback",
    probe_version: bool = True,
) -> Optional[CondaExecutable]:
    """Find or install an executable matching an ordered sequence of targets.

    Each target names mamba, micromamba, conda, or conda_standalone, optionally
    followed by version constraints such as ">=2,<3". A constrained target
    skips prereleases unless it requests one, for example "micromamba>=2.0rc1".
    A bare target accepts an executable reporting any version, including a
    prerelease. When choosing a package to download, it selects a stable release.

    For mamba and micromamba, try MAMBA_EXE and then CONDA_EXE. For conda
    and conda_standalone, try CONDA_EXE. If the launchers do not satisfy
    the current target, continue with the data directory and PATH. The conda
    target also accepts a conda_standalone or conda-standalone launcher from
    CONDA_EXE. To find conda_standalone in the data directory or on PATH,
    include conda_standalone in targets.

    install selects when installation is attempted. Only micromamba and
    conda_standalone can be installed.

    - "fallback", the default: search all targets for installed matches, then
      attempt installation, using target order in each pass.
    - "per-target": search and attempt installation for each target before
      moving on to the next.
    - "never": search only.
    - "force": skip all existing executables and download installable tools in
      target order. Bypass the cache under the download lock, refreshing each
      tool at most once per call. Requires at least one installable target.

    Return the path, flavor, and version, or None if no compatible executable
    is found. Log and skip an installed candidate if its version command
    fails. An unconstrained target can accept version=None after a successful
    probe with an unreadable version. The output must identify a compatible
    tool or, when the output is inconclusive, the filename must do so.

    With probe_version=False, probe installed candidates only for constrained
    targets. A bare target returns version=None. It uses the filename or, if
    the file is known to be unchanged, output from an earlier probe in this
    call. Skip a candidate whose last probe exited unsuccessfully or reported
    an incompatible tool, unless the file is known to have changed.
    Downloaded executables must always run successfully. An unconstrained
    download can report an unreadable version.
    Select the newest package satisfying the constraint before downloading.
    Micromamba uses the latest redirect first, then release metadata if needed.
    A target with no matching published version permits later targets, including
    less restrictive requirements for the same tool. An unpublished installable
    tool may raise NotPublishedError once fallback options are exhausted.

    Validate downloaded executables before replacing the cached copy, even in
    force mode. A download that fails this check keeps the old cache and is
    skipped with a warning. If subsequent targets yield no match, raise the
    last DownloadedExecutableError. Package and executable versions may differ;
    the executable must independently satisfy the requested constraint.

    If ensureconda cannot determine which build to download for this Python
    environment, search existing executables only (unless install="force").
    They may still work without a download mapping. Raise
    UnsupportedPlatformError instead of returning
    None if installation would otherwise have been attempted.

    An empty target sequence returns None, except with install="force", which
    requires an installable target. Invalid targets and unknown install values
    raise ValueError before any search or installation.
    """
    if install not in _INSTALL_POLICIES:
        expected = ", ".join(repr(policy) for policy in _INSTALL_POLICIES)
        raise ValueError(
            f"Unknown install value {install!r}; expected one of {expected}"
        )
    if isinstance(targets, str):
        raise TypeError("targets must be a sequence of strings, not a single string")
    parsed = [_parse_target(target) for target in targets]
    return _ensure(parsed, install=install, probe_version=probe_version)


def _installed_candidates(
    paths: Iterator[Path], flavor: Flavor
) -> Iterator[Tuple[Path, bool]]:
    """Flag shell overrides for the finders that do not already include them."""
    seen: Set[Path] = set()
    if flavor != "conda":
        variables = (
            ("CONDA_EXE",)
            if flavor == "conda_standalone"
            else ("MAMBA_EXE", "CONDA_EXE")
        )
        for variable in variables:
            launcher = _executable_from_env(variable)
            if launcher is not None and launcher not in seen:
                seen.add(launcher)
                # Standalone and regular conda print the same version line.
                if (
                    flavor == "conda_standalone"
                    and _flavor_from_name(launcher) != flavor
                ):
                    continue
                yield launcher, True
    for path in paths:
        if path not in seen:
            seen.add(path)
            yield path, False


def _ensure(
    parsed: Sequence[Tuple[Flavor, _VersionConstraint]],
    *,
    install: InstallPolicy,
    probe_version: bool,
    selection_level: int = logging.DEBUG,
) -> Optional[CondaExecutable]:
    """Resolve typed targets shared by the old and new public APIs."""
    finders: Dict[Flavor, Callable[[], Iterator[Path]]] = {
        "mamba": mamba_executables,
        "micromamba": micromamba_executables,
        "conda": conda_executables,
        "conda_standalone": conda_standalone_executables,
    }
    installable = ("micromamba", "conda_standalone")
    if install == "force":
        if not any(flavor in installable for flavor, _ in parsed):
            raise ValueError(
                "force installation requires micromamba or conda_standalone"
            )

    rejection_level = logging.WARNING if install == "force" else logging.INFO
    observations = _Observations()

    # A missing download mapping need not prevent using an installed tool.
    unsupported_platform: Optional[UnsupportedPlatformError] = None
    if install != "never" and any(flavor in installable for flavor, _ in parsed):
        try:
            platform_subdir()
        except UnsupportedPlatformError as error:
            if install == "force":
                raise
            unsupported_platform = error
            install = "never"

    # False denotes searching; True denotes installation. "per-target"
    # interleaves the two, "fallback" puts every search first, and "force"
    # installs without searching.
    steps: List[Tuple[Flavor, _VersionConstraint, bool]] = []
    for flavor, constraint in parsed:
        if install != "force":
            steps.append((flavor, constraint, False))
        if install in ("per-target", "force") and flavor in installable:
            steps.append((flavor, constraint, True))
    if install == "fallback":
        steps.extend(
            (flavor, constraint, True)
            for flavor, constraint in parsed
            if flavor in installable
        )

    refreshed: Dict[Flavor, Path] = {}
    failed: Set[Flavor] = set()
    unpublished: Set[Flavor] = set()
    last_invalid_download: Optional[DownloadedExecutableError] = None
    exhausted: Optional[NotPublishedError] = None
    for index, (flavor, constraint, installing) in enumerate(steps):
        if flavor in failed:
            continue
        if installing:
            if flavor in unpublished:
                continue
            try:
                if install == "force" and flavor in refreshed:
                    installed_path = refreshed[flavor]
                else:
                    if flavor == "micromamba":
                        installed_path = install_micromamba(
                            constraint,
                            force=install == "force",
                            probe_version=probe_version,
                            observations=observations,
                        )
                    else:
                        installed_path = install_conda_exe(
                            constraint,
                            force=install == "force",
                            probe_version=probe_version,
                            observations=observations,
                        )
                    if install == "force":
                        refreshed[flavor] = installed_path
            except NoCompatibleVersionError as error:
                logger.log(rejection_level, "%s", error)
                continue
            except (DownloadedExecutableError, NotPublishedError) as error:
                if isinstance(error, DownloadedExecutableError):
                    last_invalid_download = error
                else:
                    unpublished.add(flavor)
                if install == "force":
                    failed.add(flavor)
                remaining = dict.fromkeys(
                    name.replace("_", "-")
                    for name, _, _ in steps[index + 1 :]
                    if name not in failed and name not in unpublished
                )
                if not remaining:
                    if (
                        isinstance(error, NotPublishedError)
                        and last_invalid_download is not None
                    ):
                        logger.warning("%s", error)
                        break
                    # A later target may still find an installed copy under a
                    # different constraint, even though it cannot be downloaded.
                    if isinstance(error, NotPublishedError) and any(
                        not later and name not in failed
                        for name, _, later in steps[index + 1 :]
                    ):
                        exhausted = error
                        logger.warning("%s; checking installed copies instead", error)
                        continue
                    raise
                logger.warning("%s; trying %s instead", error, " or ".join(remaining))
                continue
            candidates = iter([(installed_path, False)])
        else:
            if has_version_constraint(constraint) or probe_version:
                logger.debug(
                    "Searching for %s matching %s", flavor, requirement_text(constraint)
                )
            else:
                logger.debug("Searching for %s without probing its version", flavor)
            candidates = _installed_candidates(finders[flavor](), flavor)
        for path, from_env in candidates:
            result = check_executable(
                path,
                flavor,
                constraint,
                observations=observations,
                probe_version=probe_version,
                rejection_level=rejection_level,
                from_env=from_env,
            )
            if result is not None:
                if result.version is None:
                    logger.log(
                        selection_level, "Selected %s at %s", result.flavor, path
                    )
                else:
                    logger.log(
                        selection_level,
                        "Selected %s %s at %s",
                        result.flavor,
                        result.version,
                        path,
                    )
                return result
    if last_invalid_download is not None:
        raise last_invalid_download
    if unsupported_platform is not None:
        raise unsupported_platform
    if exhausted is not None:
        raise exhausted
    return None


def _resolve_identify_target(executable: _StrPath) -> Path:
    name = os.fspath(executable)
    if _is_directory_spelling(name):
        raise FileNotFoundError(errno.ENOENT, "No such executable", str(executable))
    resolved = which(name)
    if resolved is not None:
        return resolved
    if _is_bare_command_name(name):
        raise FileNotFoundError(
            errno.ENOENT, "No such executable on PATH", str(executable)
        )
    return absolute_path(Path(executable))


def identify(executable: _StrPath) -> CondaExecutable:
    """Describe a conda, mamba, micromamba, or conda-standalone executable.

    A bare command name is resolved across PATH via which() (skipping pyenv
    shims and without implicitly adding the working directory); a path with a
    directory is checked relative to the working directory, also trying
    PATHEXT extensions on Windows. Note that ``pathlib.Path("./conda")``
    normalizes to ``Path("conda")`` at construction time; pass a ``str`` to
    refer to a file in the working directory. The result includes the
    executable's absolute path whenever the working directory can be named.

    A ``mamba <version>`` line identifies mamba 1 even under another name.
    A bare version is shared by mamba 2 and micromamba. A conda version line
    is shared by conda and conda-standalone. The filename distinguishes tools
    within each pair, defaulting to micromamba and conda respectively.
    If ``--version`` exits 0 without reporting a readable version, a recognized
    tool still gives a result with ``version=None``.

    Raises FileNotFoundError if the executable doesn't exist or a bare command
    name isn't found on PATH, PermissionError if an explicit path isn't
    executable, OSError or subprocess.SubprocessError if ``--version`` cannot
    start, exits with a nonzero status, or times out, and ValueError if the
    executable can't be recognized.
    """
    path = _resolve_identify_target(executable)
    if not path.is_file():
        raise FileNotFoundError(errno.ENOENT, "No such executable", str(executable))
    if not os.access(path, os.X_OK):
        raise PermissionError(errno.EACCES, "Not an executable file", str(executable))
    flavor = _flavor_from_name(path)
    version = None
    try:
        output = _version_output(path, None)
        flavor = _flavor_from_output(output, flavor)
        if flavor is not None:
            version = _parse_version(output, flavor)
    except (InvalidVersion, UnicodeDecodeError):
        pass
    if flavor is None:
        raise ValueError(f"{executable} is not a recognized conda executable")
    return CondaExecutable(path, flavor, version)

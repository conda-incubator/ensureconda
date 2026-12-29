"""Version probes and matching shared by discovery and installation."""

import logging
import os
import subprocess
import tempfile
from contextlib import nullcontext
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import (
    Callable,
    Dict,
    Literal,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version

from ensureconda.resolve import _StrPath as _StrPath

logger = logging.getLogger(__name__)

_VERSION_TIMEOUT = 60


# The old version helpers use 0.0.0 as a sentinel for unrecognized output.
# Keep their return values compatible; new API probes report None for any
# version with base version 0, such as conda's 0.0.0.dev0+placeholder.
_LEGACY_UNKNOWN_VERSION = Version("0.0.0")

# Device, inode, size, and modification and change times in nanoseconds.
_Fingerprint = Tuple[int, int, int, int, int]
_ProbeResult = Union[str, Exception]
_Observation = Tuple[_Fingerprint, _ProbeResult]


@dataclass
class _Observations:
    """Version probes from one resolution, keyed by executable path."""

    verified: Dict[Path, _Observation] = field(default_factory=dict)
    # Only a bare target may consult this evidence, and only to skip a candidate.
    unverified: Dict[Path, _ProbeResult] = field(default_factory=dict)
    reported_failures: Dict[Path, Set[str]] = field(default_factory=dict)

    def probe(self, exe: _StrPath) -> _ProbeResult:
        key = _observation_key(exe)
        if key is None:
            return _run_version(exe)
        before = _fingerprint(exe)
        recorded = self.verified.get(key)
        if recorded is not None and recorded[0] == before:
            return recorded[1]
        if before is not None:
            self.verified.pop(key, None)
        result = _run_version(exe)
        # A failure to start, such as a busy text file, may not happen again.
        if not isinstance(result, OSError):
            if before is None:
                self.verified.pop(key, None)
                self.unverified[key] = result
            else:
                # A change during the probe moves the change time past this record.
                self.unverified.pop(key, None)
                self.verified[key] = (before, result)
        return result

    def for_bare_target(self, path: Path) -> Tuple[Optional[_ProbeResult], bool]:
        """Return earlier evidence and whether it identifies the current file."""
        key = _observation_key(path)
        if key is None:
            return None, False
        recorded = self.verified.get(key)
        if recorded is not None:
            current = _fingerprint(path)
            if current is None or recorded[0] == current:
                return recorded[1], current is not None
        return self.unverified.get(key), False


def _fingerprint(path: _StrPath) -> Optional[_Fingerprint]:
    # On Windows st_ctime is the creation time, which a change of contents or
    # attributes leaves alone. Each requested version probe must run again.
    if os.name == "nt":
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _observation_key(path: _StrPath) -> Optional[Path]:
    # A bare name is looked up on PATH and may run a different file.
    if not os.path.dirname(path):
        return None
    try:
        # Preserve '..' because the preceding directory could be a symlink.
        executable = path if isinstance(path, Path) else Path(path)
        return executable.absolute()
    except OSError:
        # The working directory was removed.
        return None


def _check_version_output(args: Sequence[_StrPath]) -> bytes:
    # On Windows subprocess drains stdout after killing the launcher. A child
    # that inherited a pipe could keep that read blocked past the timeout.
    with tempfile.TemporaryFile() if os.name == "nt" else nullcontext() as capture:
        result = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture is None else capture,
            stderr=subprocess.DEVNULL,
            timeout=_VERSION_TIMEOUT,
        )
        if capture is not None:
            capture.seek(0)
            result.stdout = capture.read()
    result.check_returncode()
    return result.stdout


def _run_version(exe: _StrPath) -> _ProbeResult:
    try:
        # Check the exit status before decoding stdout. A decode error on its
        # own means the command ran successfully and its version is unknown.
        output = _check_version_output([exe, "--version"])
        return output.decode("utf-8")
    except subprocess.CalledProcessError as error:
        # The public version helpers expose text output on a nonzero exit.
        if error.output is not None:
            text = error.output.decode("utf-8", errors="replace")
            error.output = text.replace("\r\n", "\n").replace("\r", "\n")
        return error
    except (subprocess.TimeoutExpired, OSError, UnicodeDecodeError) as error:
        return error


def _version_output(exe: _StrPath, observations: Optional[_Observations]) -> str:
    result = _run_version(exe) if observations is None else observations.probe(exe)
    if isinstance(result, Exception):
        raise result
    return result


def detach_observation(
    observations: Optional[_Observations], path: _StrPath
) -> Optional[_Observation]:
    """Remove the result for path, returning it if the file still matches it."""
    if observations is None:
        return None
    key = _observation_key(path)
    if key is None:
        return None
    observations.unverified.pop(key, None)
    recorded = observations.verified.pop(key, None)
    if recorded is None or recorded[0] != _fingerprint(path):
        return None
    return recorded


def attach_observation(
    observations: Optional[_Observations],
    path: _StrPath,
    recorded: Optional[_Observation],
) -> None:
    """Keep a detached result for the file it was renamed to at path."""
    if observations is None:
        return
    key = _observation_key(path)
    observations.reported_failures.pop(key or Path(path), None)
    if key is None:
        return
    # Replacement also invalidates evidence about a target without a fingerprint.
    observations.unverified.pop(key, None)
    observations.verified.pop(key, None)
    if recorded is None:
        return
    after = _fingerprint(path)
    # A rename updates the change time only.
    if after is not None and recorded[0][:4] == after[:4]:
        observations.verified[key] = (after, recorded[1])


def determine_mamba_version(exe: _StrPath) -> Version:
    """Determine the version of mamba on the given executable.

    Typical output of `mamba --version` for v1 is:
    ```
    mamba 1.4.7
    conda 23.5.0
    ```

    Typical output of `mamba --version` for v2 is identical to micromamba:
    ```
    2.0.8
    ```
    """
    return _mamba_version(_version_output(exe, None))


def _named_version(
    output: str, name: str, *, two_fields: bool = False
) -> Optional[str]:
    names = (
        ("conda", "conda-standalone", "conda_standalone")
        if name == "conda"
        else (name,)
    )
    fallback = None
    for line in output.splitlines():
        fields = line.split()
        if fields and fields[0] in names:
            if len(fields) == 2:
                # The first version declaration counts, even if malformed.
                return fields[1]
            if not two_fields and fallback is None:
                fallback = fields[-1]
    return fallback


def _bare_mamba_version(output: str) -> Optional[Version]:
    for line in output.strip().splitlines():
        fields = line.split()
        if len(fields) > 2 and fields[0] in ("mamba", "micromamba"):
            continue  # A shell integration banner can precede the version.
        try:
            return Version(line.strip())
        except InvalidVersion:
            break
    return None


def _mamba_version(output: str) -> Version:
    declared = _named_version(output, "mamba", two_fields=True)
    if declared is not None:
        return Version(declared)
    bare = _bare_mamba_version(output)
    if bare is not None:
        return bare
    version = _named_version(output, "mamba")
    if version is not None:
        return Version(version)
    return _micromamba_version(output)


def determine_micromamba_version(exe: _StrPath) -> Version:
    return _micromamba_version(_version_output(exe, None))


def _micromamba_version(output: str) -> Version:
    declared = _named_version(output, "micromamba", two_fields=True)
    if declared is not None:
        return Version(declared)
    bare = _bare_mamba_version(output)
    if bare is not None:
        return bare
    for line in output.strip().splitlines():
        return Version(line.split()[-1])
    return _LEGACY_UNKNOWN_VERSION


def determine_conda_version(exe: _StrPath) -> Version:
    return _conda_version(_version_output(exe, None))


def _conda_version(output: str) -> Version:
    version = _named_version(output, "conda")
    return _LEGACY_UNKNOWN_VERSION if version is None else Version(version)


Flavor = Literal["mamba", "micromamba", "conda", "conda_standalone"]
# The old API supplies a minimum Version or None. The new API supplies a
# SpecifierSet, including an empty one for a bare target.
_VersionConstraint = Optional[Union[Version, SpecifierSet]]


@dataclass(frozen=True)
class CondaExecutable:
    """An executable that ensureconda found, installed, or identified.

    ``bundled_conda_version`` records the underlying conda version reported by
    mamba 1 when probed, and is ``None`` otherwise.

    Read the fields by name. Later releases may add fields.
    """

    path: Path
    flavor: Flavor
    # None when unmeasured or when a successful probe reports no known version.
    version: Optional[Version]
    bundled_conda_version: Optional[Version] = None

    def to_json(self) -> Dict[str, Optional[str]]:
        """Return a JSON-serializable dict, as printed by ``ensureconda --json``."""
        return {
            "path": str(self.path),
            "flavor": self.flavor,
            "version": None if self.version is None else str(self.version),
        }


def _flavor_from_name(executable: _StrPath) -> Optional[Flavor]:
    name = Path(executable).name.lower()
    for suffix in (".exe", ".bat", ".cmd"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    flavors: Dict[str, Flavor] = {
        "mamba": "mamba",
        "micromamba": "micromamba",
        "conda": "conda",
        "conda_standalone": "conda_standalone",
        "conda-standalone": "conda_standalone",
    }
    return flavors.get(name)


def _flavor_from_output(
    output: str, named_flavor: Optional[Flavor]
) -> Optional[Flavor]:
    # Mamba 1 also prints its bundled conda version. Its own declaration wins.
    if _named_version(output, "mamba", two_fields=True) is not None:
        return "mamba"
    if _named_version(output, "conda", two_fields=True) is not None:
        return "conda_standalone" if named_flavor == "conda_standalone" else "conda"
    if _named_version(output, "micromamba", two_fields=True) is not None:
        return "micromamba"
    if _bare_mamba_version(output) is not None:
        return "mamba" if named_flavor == "mamba" else "micromamba"
    if named_flavor is not None:
        return named_flavor
    if _named_version(output, "conda") is not None:
        return "conda"
    if _named_version(output, "mamba") is not None:
        return "mamba"
    return None


_VERSION_PARSERS: Dict[Flavor, Callable[[str], Version]] = {
    "mamba": _mamba_version,
    "micromamba": _micromamba_version,
    "conda": _conda_version,
    "conda_standalone": _conda_version,
}


def _parse_version(output: str, flavor: Flavor) -> Optional[Version]:
    version = _VERSION_PARSERS[flavor](output)
    if Version(version.base_version) == _LEGACY_UNKNOWN_VERSION:
        return None
    return version


def _parse_bundled_conda_version(
    output: str, flavor: Optional[Flavor]
) -> Optional[Version]:
    if flavor != "mamba":
        return None
    for line in output.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] == "conda":
            try:
                version = Version(fields[1])
            except ValueError:
                return None
            if Version(version.base_version) == _LEGACY_UNKNOWN_VERSION:
                return None
            return version
    return None


class _UnexpectedFlavor(ValueError):
    def __init__(self, expected: Flavor, actual: Flavor) -> None:
        super().__init__(f"expected {expected}, but the executable reports {actual}")
        self.actual = actual


def _probe_version(
    executable: _StrPath, flavor: Flavor, observations: Optional[_Observations]
) -> Optional[Version]:
    if flavor not in _VERSION_PARSERS:
        raise ValueError(f"Unknown executable flavor: {flavor!r}")
    output = _version_output(executable, observations)
    actual = _flavor_from_output(output, flavor)
    if actual is not None and actual != flavor:
        raise _UnexpectedFlavor(flavor, actual)
    return _parse_version(output, flavor)


_DEFAULT_PROBE_VERSION = _probe_version


def _requests_prerelease(constraint: SpecifierSet) -> bool:
    for clause in constraint:
        if clause.operator != "!=":
            try:
                if Version(clause.version).is_prerelease:
                    return True
            except InvalidVersion:
                # Wildcards and arbitrary equality can contain non-versions.
                pass
    return False


def has_version_constraint(constraint: _VersionConstraint) -> bool:
    """A legacy minimum or a nonempty specifier requires a version probe."""
    return isinstance(constraint, Version) or bool(constraint)


def requirement_text(constraint: _VersionConstraint) -> str:
    if not has_version_constraint(constraint):
        return "any version"
    if isinstance(constraint, Version):
        return f">={constraint}"
    return str(constraint)


class VersionMatch(Enum):
    ACCEPTED = auto()
    UNKNOWN = auto()
    MISMATCH = auto()
    PRERELEASE_NOT_REQUESTED = auto()

    def rejection_text(self, constraint: _VersionConstraint) -> str:
        requirement = requirement_text(constraint)
        if self is VersionMatch.PRERELEASE_NOT_REQUESTED:
            if not has_version_constraint(constraint):
                requirement = "a stable release"
            return f"{requirement} (prereleases must be requested explicitly)"
        return requirement


def match_version(
    version: Optional[Version], constraint: _VersionConstraint
) -> VersionMatch:
    """Match the running executable, whose version can differ from its package."""
    if not has_version_constraint(constraint):
        return VersionMatch.ACCEPTED
    if version is None:
        # The old API compares unrecognized output as version 0.0.0.
        if isinstance(constraint, Version) and _LEGACY_UNKNOWN_VERSION >= constraint:
            return VersionMatch.ACCEPTED
        return VersionMatch.UNKNOWN
    return match_package_version(version, constraint)


def match_package_version(
    version: Version, constraint: _VersionConstraint
) -> VersionMatch:
    """A bare ensure() target selects only stable published versions."""
    if isinstance(constraint, Version):
        return VersionMatch.ACCEPTED if version >= constraint else VersionMatch.MISMATCH
    if constraint is None:
        return VersionMatch.ACCEPTED
    if not constraint.contains(version, prereleases=True):
        return VersionMatch.MISMATCH
    if version.is_prerelease and not _requests_prerelease(constraint):
        return VersionMatch.PRERELEASE_NOT_REQUESTED
    return VersionMatch.ACCEPTED


def version_satisfies(
    version: Optional[Version], constraint: _VersionConstraint
) -> bool:
    return match_version(version, constraint) is VersionMatch.ACCEPTED


def _matches_target_flavor(
    candidate: Optional[Flavor], target: Flavor, constraint: _VersionConstraint
) -> bool:
    if target != "conda":
        return candidate == target
    if candidate is None:
        # The old API allows an unidentified wrapper subject to its minimum.
        return not isinstance(constraint, SpecifierSet)
    return candidate in ("conda", "conda_standalone")


def _probe_failure_reason(error: Exception) -> str:
    if isinstance(error, subprocess.CalledProcessError):
        return f"`--version` exited with status {error.returncode}"
    if isinstance(error, subprocess.TimeoutExpired):
        return f"`--version` timed out after {_VERSION_TIMEOUT} seconds"
    return str(error)


def _warn_probe_failure(
    path: Path, error: Exception, observations: Optional[_Observations]
) -> None:
    reason = _probe_failure_reason(error)
    if observations is not None:
        reported = observations.reported_failures.setdefault(
            _observation_key(path) or path, set()
        )
        if reason in reported:
            return
        reported.add(reason)
    logger.warning("Skipping %s: could not determine its version (%s)", path, reason)


def check_executable(
    path: Path,
    flavor: Flavor,
    constraint: _VersionConstraint,
    *,
    observations: Optional[_Observations],
    probe_version: bool = True,
    rejection_level: Optional[int] = logging.INFO,
    from_env: bool = False,
) -> Optional[CondaExecutable]:
    # The conda finder can also yield a launcher with an arbitrary name.
    named_flavor = _flavor_from_name(path) if from_env or flavor == "conda" else flavor
    candidate_flavor = named_flavor
    version = None
    bundled_conda_version = None
    constrained = has_version_constraint(constraint)
    if constrained or probe_version:
        try:
            if (
                from_env
                or flavor == "conda"
                or _probe_version is _DEFAULT_PROBE_VERSION
            ):
                output = _version_output(path, observations)
                candidate_flavor = _flavor_from_output(output, candidate_flavor)
                if candidate_flavor is not None and _matches_target_flavor(
                    candidate_flavor, flavor, constraint
                ):
                    bundled_conda_version = _parse_bundled_conda_version(
                        output, candidate_flavor
                    )
                    version = _parse_version(output, candidate_flavor)
            else:
                version = _probe_version(path, flavor, observations)
        except _UnexpectedFlavor as error:
            candidate_flavor = error.actual
        except (
            subprocess.SubprocessError,
            OSError,
            InvalidVersion,
            UnicodeDecodeError,
        ) as error:
            # Unknown metadata is acceptable without a constraint, but a
            # command that cannot run must never pass a requested probe.
            if constrained or isinstance(error, (subprocess.SubprocessError, OSError)):
                if rejection_level is not None:
                    _warn_probe_failure(path, error, observations)
                return None
    elif observations is not None:
        recorded, verified = observations.for_bare_target(path)
        if isinstance(recorded, subprocess.SubprocessError):
            return None
        if isinstance(recorded, str):
            observed = _flavor_from_output(recorded, candidate_flavor)
            if verified or not _matches_target_flavor(observed, flavor, constraint):
                candidate_flavor = observed
    if not _matches_target_flavor(candidate_flavor, flavor, constraint):
        if rejection_level is not None:
            logger.log(
                (
                    logging.DEBUG
                    if from_env and named_flavor != flavor
                    else rejection_level
                ),
                "Rejected %s (%s): requires %s%s",
                path,
                candidate_flavor or "unknown flavor",
                flavor,
                requirement_text(constraint) if constrained else "",
            )
        return None
    match = match_version(version, constraint)
    if match is not VersionMatch.ACCEPTED:
        if rejection_level is not None:
            found_version = version if version is not None else "unknown version"
            logger.log(
                rejection_level,
                "Rejected %s %s: requires %s",
                path,
                found_version,
                match.rejection_text(constraint),
            )
        return None
    return CondaExecutable(
        path,
        candidate_flavor or flavor,
        version,
        bundled_conda_version=bundled_conda_version,
    )

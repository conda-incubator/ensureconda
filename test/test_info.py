import json
import logging
import os
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union, cast
from unittest.mock import Mock

import pytest
from click.testing import CliRunner
from packaging.version import Version

from ensureconda import api, cli, determine_versions, ensure
from ensureconda.api import CondaExecutable, Flavor, ensureconda, identify

MICROMAMBA = Path("data", "micromamba")


def executable_file(path: Path) -> Path:
    """Create an empty executable file at path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    path.chmod(0o755)
    return path


def fake_version_outputs(
    monkeypatch: pytest.MonkeyPatch, outputs: Dict[str, str]
) -> List[str]:
    """Answer `<exe> --version` from outputs, keyed by file name; return the calls."""
    calls: List[str] = []

    def check_output(args: List[Any], **kwargs: Any) -> bytes:
        name = Path(args[0]).name
        calls.append(name)
        if name not in outputs:
            raise subprocess.CalledProcessError(1, args)
        return outputs[name].encode()

    monkeypatch.setattr(determine_versions, "_check_version_output", check_output)
    return calls


@pytest.mark.parametrize("flavor", ["python", "conda-standalone"])
def test_probe_version_rejects_unknown_flavor_without_running_it(
    flavor: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = fake_version_outputs(monkeypatch, {})

    with pytest.raises(ValueError, match="Unknown executable flavor"):
        determine_versions._probe_version(Path("tool"), cast(Flavor, flavor), None)
    assert calls == []


@pytest.fixture
def only_micromamba(monkeypatch: pytest.MonkeyPatch) -> None:
    for finder in ["mamba_executables", "conda_executables"]:
        monkeypatch.setattr(api, finder, lambda: iter([]))
    monkeypatch.setattr(api, "micromamba_executables", lambda: iter([MICROMAMBA]))


@pytest.mark.usefixtures("only_micromamba")
def test_ensure_reports_flavor_and_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_version_outputs(monkeypatch, {"micromamba": "2.9.0\n"})

    info = ensure(install="never")

    assert info == CondaExecutable(MICROMAMBA, "micromamba", Version("2.9.0"))
    assert not isinstance(info, Iterable)
    assert {info} == {CondaExecutable(MICROMAMBA, "micromamba", Version("2.9.0"))}
    with pytest.raises(AttributeError):
        setattr(info, "path", Path("elsewhere"))
    assert info.to_json() == {
        "path": str(MICROMAMBA),
        "flavor": "micromamba",
        "version": "2.9.0",
    }


@pytest.mark.usefixtures("only_micromamba")
@pytest.mark.parametrize("output", ["garbage", ""])
def test_ensure_reports_unknown_version(
    output: str, monkeypatch: pytest.MonkeyPatch, log_messages: Callable[[], str]
) -> None:
    fake_version_outputs(monkeypatch, {"micromamba": output})

    assert ensure(install="never") == CondaExecutable(MICROMAMBA, "micromamba", None)
    assert log_messages() == ""


@pytest.mark.usefixtures("only_micromamba")
def test_ensureconda_still_runs_no_version_check_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = fake_version_outputs(monkeypatch, {"micromamba": "2.9.0\n"})

    assert ensureconda(no_install=True) == MICROMAMBA
    assert calls == []


@pytest.mark.usefixtures("only_micromamba")
def test_ensure_reuses_the_target_version_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = fake_version_outputs(monkeypatch, {"micromamba": "2.9.0\n"})

    info = ensure(["micromamba>=1.0"], install="never")

    assert info == CondaExecutable(MICROMAMBA, "micromamba", Version("2.9.0"))
    assert calls == ["micromamba"]


@pytest.mark.parametrize(
    "path, output, flavor, version",
    [
        ("bin/mamba", "mamba 1.5.12\nconda 24.11.3\n", "mamba", "1.5.12"),
        ("bin/mamba", "2.9.0\n", "mamba", "2.9.0"),
        ("bin/micromamba", "2.9.0\n", "micromamba", "2.9.0"),
        ("Scripts/conda.exe", "conda 26.5.2\n", "conda", "26.5.2"),
        ("condabin/conda.bat", "conda 26.5.2\n", "conda", "26.5.2"),
        ("data/conda_standalone", "conda 26.5.2\n", "conda_standalone", "26.5.2"),
        (
            "data/conda_standalone",
            "conda-standalone 24.1.2\n",
            "conda_standalone",
            "24.1.2",
        ),
        ("bin/conda", "conda-wrapper 9\nconda 24.1.2\n", "conda", "24.1.2"),
        ("bin/conda-standalone", "conda 26.5.2\n", "conda_standalone", "26.5.2"),
        ("bin/conda-standalone.exe", "conda 26.5.2\n", "conda_standalone", "26.5.2"),
        # Unrecognized names fall back to the shape of the output.
        ("bin/mm", "2.9.0\n", "micromamba", "2.9.0"),
        ("bin/my-mamba", "mamba 1.5.12\nconda 24.11.3\n", "mamba", "1.5.12"),
        (
            "bin/my-mamba",
            "conda 24.11.3\nmambaforge 9.0\nmamba 1.5.12",
            "mamba",
            "1.5.12",
        ),
        ("bin/my-conda", "conda 26.5.2\n", "conda", "26.5.2"),
        ("bin/conda", "2.9.0\n", "micromamba", "2.9.0"),
        ("bin/mamba", "conda 25.1.0\n", "conda", "25.1.0"),
        ("bin/micromamba", "conda 25.1.0\n", "conda", "25.1.0"),
        ("bin/mamba", "mamba shell integration enabled\n2.9.0", "mamba", "2.9.0"),
        (
            "bin/wrapper",
            "mamba shell integration enabled\n2.9.0",
            "micromamba",
            "2.9.0",
        ),
        ("bin/conda", "Loading profile\nmicromamba 2.9.0", "micromamba", "2.9.0"),
    ],
)
def test_identify(
    path: str,
    output: str,
    flavor: Flavor,
    version: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = executable_file(tmp_path / path)
    calls = fake_version_outputs(monkeypatch, {executable.name: output})

    bundled = (
        Version("24.11.3") if flavor == "mamba" and "conda 24.11.3" in output else None
    )
    assert identify(executable) == CondaExecutable(
        executable, flavor, Version(version), bundled_conda_version=bundled
    )
    assert calls == [executable.name]


@pytest.mark.parametrize("name", ["mamba", "conda", "wrapper"])
@pytest.mark.parametrize(
    "output",
    ["mamba garbage\nconda 24.11.3", "mamba garbage\nmamba 1.5.12\nconda 24.11.3"],
)
def test_malformed_first_mamba_version_still_identifies_mamba(
    name: str, output: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = executable_file(tmp_path / name)
    fake_version_outputs(monkeypatch, {name: output})
    assert identify(path) == CondaExecutable(
        path, "mamba", None, bundled_conda_version=Version("24.11.3")
    )


@pytest.mark.parametrize(
    "output, expected_version, expected_bundled",
    [
        ("mamba 1.5.3\nconda 23.11.0\n", Version("1.5.3"), Version("23.11.0")),
        (
            "mamba 1.5.3\nconda_standalone 23.11.0\nconda 22.1\n",
            Version("1.5.3"),
            Version("22.1"),
        ),
        ("2.10.0\n", Version("2.10.0"), None),
        ("conda wrapper 2\nmamba 2.10.0\n", Version("2.10.0"), None),
        ("mamba 1.5.12\nconda 0.0.0.dev0+placeholder\n", Version("1.5.12"), None),
        ("mamba 1.5.12\nconda garbage\n", Version("1.5.12"), None),
        (f"mamba 1.5.3\nconda {'9' * 4500}\n", Version("1.5.3"), None),
        ("mamba garbage\nconda 23.11.0\n", None, Version("23.11.0")),
    ],
    ids=[
        "mamba1-with-conda",
        "mamba1-ignores-conda-standalone",
        "mamba2-bare",
        "mamba2-with-conda-banner",
        "mamba1-placeholder-conda",
        "mamba1-malformed-conda",
        "mamba1-overlong-conda-digits",
        "mamba1-malformed-mamba",
    ],
)
def test_mamba_bundled_conda_version(
    output: str,
    expected_version: Optional[Version],
    expected_bundled: Optional[Version],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = "mamba.exe" if sys.platform == "win32" else "mamba"
    mamba = executable_file(tmp_path / "bin" / name)
    monkeypatch.delenv("CONDA_EXE", raising=False)
    monkeypatch.delenv("MAMBA_EXE", raising=False)
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(tmp_path / "empty"))
    monkeypatch.setenv("PATH", str(mamba.parent))
    monkeypatch.setenv("PATHEXT", ".exe")
    calls = fake_version_outputs(monkeypatch, {name: output})

    expected = CondaExecutable(
        mamba,
        "mamba",
        expected_version,
        bundled_conda_version=expected_bundled,
    )
    assert identify(mamba) == expected
    assert calls == [name]
    assert expected.to_json() == {
        "path": str(mamba),
        "flavor": "mamba",
        "version": None if expected_version is None else str(expected_version),
    }

    calls.clear()
    assert ensure(["mamba"], install="never") == expected
    assert calls == [name]

    calls.clear()
    assert ensure(["mamba"], install="never", probe_version=False) == CondaExecutable(
        mamba, "mamba", None
    )
    assert calls == []
    assert ensure(
        ["mamba>=99", "mamba"], install="never", probe_version=False
    ) == CondaExecutable(mamba, "mamba", None)


@pytest.fixture
def set_conda_exe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str], Path]:
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("PATHEXT", ".exe")

    def create(name: str) -> Path:
        executable = executable_file(tmp_path / name)
        monkeypatch.setenv("CONDA_EXE", str(executable))
        return executable

    return create


@pytest.mark.parametrize(
    "banner",
    [
        "Loading profile",
        "mambaforge build 9",
        "conda-wrapper 9",
        "mamba shell integration enabled",
        "conda shell integration enabled",
    ],
)
def test_conda_wrapper_reports_its_version_after_a_banner(
    banner: str,
    set_conda_exe: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wrapper = set_conda_exe("conda-wrapper")
    calls = fake_version_outputs(monkeypatch, {wrapper.name: f"{banner}\nconda 24.1.2"})
    expected = CondaExecutable(wrapper, "conda", Version("24.1.2"))

    assert ensure(["conda>=24"], install="never") == expected
    assert ensure(["conda"], install="never") == expected
    assert identify(wrapper) == expected
    assert ensureconda(min_conda_version=Version("24"), no_install=True) == wrapper
    assert calls == [wrapper.name] * 4


@pytest.mark.parametrize(
    "output, flavor, version",
    [
        ("mamba 1.5.12\nconda 24.11.3", "mamba", "1.5.12"),
        (
            "mamba shell integration enabled\nconda 24.11.3\nmamba 1.5.12",
            "mamba",
            "1.5.12",
        ),
        ("mamba shell integration enabled\nconda 24.11.3", "conda", "24.11.3"),
    ],
)
def test_conda_name_with_mamba_in_its_output(
    output: str,
    flavor: Flavor,
    version: str,
    set_conda_exe: Callable[[str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alias = set_conda_exe("conda")
    other = executable_file(tmp_path / "bin" / "conda.exe")
    monkeypatch.setenv("PATH", str(other.parent))
    calls = fake_version_outputs(
        monkeypatch, {alias.name: output, other.name: "conda 25.1"}
    )
    expected = CondaExecutable(
        alias,
        flavor,
        Version(version),
        bundled_conda_version=Version("24.11.3") if flavor == "mamba" else None,
    )

    assert identify(alias) == expected
    assert calls == [alias.name]
    for target, probe in [("conda", True), ("conda>=24", False)]:
        calls.clear()
        result = ensure([target], install="never", probe_version=probe)
        if flavor == "mamba":
            assert result == CondaExecutable(other, "conda", Version("25.1"))
            assert calls == [alias.name, other.name]
        else:
            assert result == expected
            assert calls == [alias.name]


@pytest.mark.parametrize(
    "name, output, flavor, version",
    [
        ("micromamba", "2.9.0", "micromamba", "2.9.0"),
        ("mamba.exe", "2.9.0", "mamba", "2.9.0"),
        ("mamba", "mamba 1.5.12\nconda 24.11.3", "mamba", "1.5.12"),
        ("wrapper", "mamba 1.5.12\nconda 24.11.3", "mamba", "1.5.12"),
        ("wrapper", "2.9.0", "micromamba", "2.9.0"),
        ("wrapper", "conda 24.11.3", "conda", "24.11.3"),
        ("conda-standalone", "conda 24.11.3", "conda_standalone", "24.11.3"),
    ],
)
def test_conda_target_requires_a_conda_family_override(
    name: str,
    output: str,
    flavor: Flavor,
    version: str,
    set_conda_exe: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = set_conda_exe(name)
    calls = fake_version_outputs(monkeypatch, {name: output})

    info = CondaExecutable(
        executable,
        flavor,
        Version(version),
        bundled_conda_version=(
            Version("24.11.3")
            if flavor == "mamba" and "conda 24.11.3" in output
            else None
        ),
    )
    assert identify(executable) == info
    calls.clear()
    in_family = flavor in ("conda", "conda_standalone")
    result = ensure(["conda"], install="never")
    assert result == (info if in_family else None)
    assert calls == [name]

    calls.clear()
    assert ensure(["conda"], install="never", probe_version=False) == (
        CondaExecutable(executable, flavor, None)
        if in_family and name != "wrapper"
        else None
    )
    assert ensureconda(no_install=True) == executable
    assert calls == []


@pytest.mark.parametrize(
    "name, output, actual, version",
    [
        ("conda", "2.9.0", "micromamba", "2.9.0"),
        ("mamba", "conda 25.1.0", "conda", "25.1.0"),
        ("micromamba", "conda 25.1.0", "conda", "25.1.0"),
    ],
)
def test_wrongly_named_launcher_can_only_satisfy_its_reported_family(
    name: str,
    output: str,
    actual: Flavor,
    version: str,
    set_conda_exe: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = set_conda_exe(name + ".exe")
    fake_version_outputs(monkeypatch, {path.name: output})
    expected = CondaExecutable(path, actual, Version(version))
    assert ensure([actual + ">=2", name], install="never") == expected
    assert ensure([name], install="never") is None

    monkeypatch.delenv("CONDA_EXE")
    monkeypatch.setenv("PATH", str(path.parent))
    assert ensure([name + ">=2"], install="never") is None
    assert ensure([name], install="never") is None


def test_micromamba_minimum_and_conda_fallback(
    set_conda_exe: Callable[[str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    override = set_conda_exe("micromamba")
    bin_dir = tmp_path / "bin"
    monkeypatch.setenv("PATH", str(bin_dir))
    outputs = {
        "micromamba": "1.5.8",
        "conda.exe": "conda 24.1.2",
        "micromamba.exe": "2.9.0",
    }
    calls = fake_version_outputs(monkeypatch, outputs)
    targets = ["micromamba>=2", "conda"]

    assert ensure(targets, install="never") is None
    assert ensure([*targets, "micromamba"], install="never") == CondaExecutable(
        override, "micromamba", Version("1.5.8")
    )
    conda = executable_file(bin_dir / "conda.exe")
    assert ensure(targets, install="never") == CondaExecutable(
        conda, "conda", Version("24.1.2")
    )
    outputs[override.name] = "3.0.0"
    assert ensure(targets, install="never") == CondaExecutable(
        override, "micromamba", Version("3.0.0")
    )
    micromamba = executable_file(bin_dir / "micromamba.exe")
    calls.clear()
    assert ensure(targets, install="never") == CondaExecutable(
        override, "micromamba", Version("3.0.0")
    )
    assert calls == [override.name]
    outputs[override.name] = "1.5.8"
    assert ensure(targets, install="never") == CondaExecutable(
        micromamba, "micromamba", Version("2.9.0")
    )


@pytest.mark.parametrize("flavor", ["mamba", "micromamba"])
def test_mamba_shell_launchers_precede_cache_and_path(
    flavor: Flavor,
    set_conda_exe: Callable[[str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preferred = executable_file(tmp_path / "shell" / f"{flavor}.cmd")
    monkeypatch.setenv("MAMBA_EXE", str(preferred))
    secondary = set_conda_exe(f"{flavor}.bat")
    cached = executable_file(tmp_path / "cache" / f"{flavor}.exe")
    on_path = executable_file(tmp_path / "bin" / f"{flavor}.exe")
    monkeypatch.setenv("PATH", str(on_path.parent))
    outputs = {preferred.name: "2.3", secondary.name: "2.2", cached.name: "2.1"}
    calls = fake_version_outputs(monkeypatch, outputs)
    targets = [f"{flavor}>=2"]

    assert ensure(targets, install="never") == CondaExecutable(
        preferred, flavor, Version("2.3")
    )
    assert calls == [preferred.name]
    outputs[preferred.name] = "1.9"
    assert ensure(targets, install="never") == CondaExecutable(
        secondary, flavor, Version("2.2")
    )
    secondary.unlink()
    assert ensure(targets, install="never") == CondaExecutable(
        cached, flavor, Version("2.1")
    )
    cached.unlink()
    assert ensure(targets, install="never") == CondaExecutable(
        on_path, flavor, Version("2.1")
    )


@pytest.mark.parametrize(
    "target, other", [("mamba", "micromamba"), ("micromamba", "mamba")]
)
def test_mamba_launcher_must_match_the_requested_tool(
    target: Flavor,
    other: Flavor,
    set_conda_exe: Callable[[str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wrong = executable_file(tmp_path / other)
    monkeypatch.setenv("MAMBA_EXE", str(wrong))
    matching = set_conda_exe(target)
    fake_version_outputs(monkeypatch, {wrong.name: "2.3", matching.name: "2.2"})

    assert ensure([f"{target}>=2"], install="never") == CondaExecutable(
        matching, target, Version("2.2")
    )
    assert ensure([target], install="never", probe_version=False) == CondaExecutable(
        matching, target, None
    )


@pytest.mark.parametrize(
    "name, output, flavor, version",
    [
        ("micromamba", "2.9.0", "micromamba", "2.9.0"),
        ("wrapper", "2.9.0", "micromamba", "2.9.0"),
        ("mamba.exe", "2.9.0", "mamba", "2.9.0"),
        ("conda", "mamba 1.5.12\nconda 24.11.3", "mamba", "1.5.12"),
        ("conda-standalone", "conda 24.11.3", "conda_standalone", "24.11.3"),
    ],
)
def test_other_targets_check_conda_exe_as_the_requested_tool(
    name: str,
    output: str,
    flavor: Flavor,
    version: str,
    set_conda_exe: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    override = set_conda_exe(name)
    calls = fake_version_outputs(monkeypatch, {name: output})

    assert ensure([f"{flavor}=={version}"], install="never") == CondaExecutable(
        override,
        flavor,
        Version(version),
        bundled_conda_version=(
            Version("24.11.3")
            if flavor == "mamba" and "conda 24.11.3" in output
            else None
        ),
    )
    assert calls == [name]
    calls.clear()
    named = name in ("micromamba", "mamba.exe", "conda-standalone")
    assert ensure([flavor], install="never", probe_version=False) == (
        CondaExecutable(override, flavor, None) if named else None
    )
    assert ensureconda(no_install=True, conda=False) == (override if named else None)
    assert calls == []


def test_shell_launchers_also_on_path_are_probed_once_per_target(
    set_conda_exe: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    override = set_conda_exe("micromamba.exe")
    monkeypatch.setenv("MAMBA_EXE", str(override))
    monkeypatch.setenv("PATH", str(override.parent))
    monkeypatch.setattr(determine_versions, "_fingerprint", lambda path: None)
    calls = fake_version_outputs(monkeypatch, {override.name: "1.5.8"})

    assert ensure(["micromamba>=2"], install="never") is None
    assert calls == [override.name]


@pytest.mark.parametrize("verifiable", [True, False], ids=["verified", "unverified"])
@pytest.mark.parametrize(
    "targets, name, output, verified_match",
    [
        (["conda>=25", "conda"], "conda", "mamba 1.5.12\nconda 24.11.3", None),
        (["mamba>=2", "conda"], "conda", "mamba 1.5.12\nconda 24.11.3", None),
        (["conda>=24", "mamba"], "conda", "mamba 1.5.12\nconda 24.11.3", "mamba"),
        (["conda>=25", "conda"], "wrapper", "conda 24.11.3", "conda"),
    ],
)
def test_earlier_probe_can_veto_but_only_verified_output_can_identify_a_launcher(
    targets: List[str],
    name: str,
    output: str,
    verified_match: Optional[Flavor],
    verifiable: bool,
    set_conda_exe: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = set_conda_exe(name + ".exe")
    fingerprint = (1, 2, 3, 4, 5) if verifiable else None
    monkeypatch.setattr(determine_versions, "_fingerprint", lambda path: fingerprint)
    calls = fake_version_outputs(monkeypatch, {launcher.name: output})

    result = ensure(targets, install="never", probe_version=False)

    assert result == (
        CondaExecutable(launcher, verified_match, None)
        if verifiable and verified_match is not None
        else None
    )
    assert calls == [launcher.name]


def test_unverified_mismatch_falls_through_to_conda_on_path(
    set_conda_exe: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alias = set_conda_exe("conda")
    conda = executable_file(tmp_path / "bin" / "conda.exe")
    monkeypatch.setenv("PATH", str(conda.parent))
    monkeypatch.setattr(determine_versions, "_fingerprint", lambda path: None)
    calls = fake_version_outputs(monkeypatch, {alias.name: "mamba 1.5.12"})

    assert ensure(["mamba>=2", "conda"], install="never", probe_version=False) == (
        CondaExecutable(conda, "conda", None)
    )
    assert calls == [alias.name]


def test_unprobed_conda_fallback_after_running_a_mamba_shell_launcher(
    set_conda_exe: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    if sys.platform == "win32":
        alias = set_conda_exe("conda.cmd")
        preamble = "@echo off\n"
    else:
        alias = set_conda_exe("conda")
        preamble = "#!/bin/sh\n"
    alias.write_text(
        preamble + "echo probe>>probes.txt\necho mamba 1.5.12\necho conda 24.11.3\n"
    )

    for first_target in ("conda>=25", "mamba>=2"):
        assert (
            ensure([first_target, "conda"], install="never", probe_version=False)
            is None
        )
    assert (tmp_path / "probes.txt").read_text().splitlines() == ["probe", "probe"]


@pytest.mark.parametrize(
    "first, accepted",
    [
        (subprocess.CalledProcessError(1, "conda"), False),
        (subprocess.TimeoutExpired("conda", 1), False),
        (OSError("busy"), True),
        (b"\xff", True),
    ],
    ids=["nonzero-exit", "timeout", "failed-to-start", "undecodable-output"],
)
def test_a_nonzero_exit_or_timeout_vetoes_a_later_unprobed_candidate(
    first: Union[Exception, bytes],
    accepted: bool,
    set_conda_exe: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conda = set_conda_exe("conda.exe")
    monkeypatch.setattr(determine_versions, "_fingerprint", lambda path: None)
    outputs = iter([first])

    def check_output(*args: object, **kwargs: object) -> bytes:
        output = next(outputs)
        if isinstance(output, Exception):
            raise output
        return output

    monkeypatch.setattr(determine_versions, "_check_version_output", check_output)
    result = ensure(["conda>=25", "conda"], install="never", probe_version=False)
    assert result == (CondaExecutable(conda, "conda", None) if accepted else None)
    assert ensure(["conda"], install="never", probe_version=False) == (
        CondaExecutable(conda, "conda", None)
    )


def test_unchanged_launcher_timeout_is_reused_across_targets(
    set_conda_exe: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    conda = set_conda_exe("conda.exe")
    monkeypatch.setattr(
        determine_versions, "_fingerprint", lambda path: (1, 2, 3, 4, 5)
    )
    probe = Mock(side_effect=subprocess.TimeoutExpired([conda, "--version"], 2))
    monkeypatch.setattr(determine_versions, "_check_version_output", probe)

    assert (
        ensure(
            ["conda>=25", "conda>=24", "conda"], install="never", probe_version=False
        )
        is None
    )
    probe.assert_called_once_with([conda, "--version"])


@pytest.mark.parametrize(
    "first",
    [b"mamba 1.5.12\nconda 24.11.3", subprocess.TimeoutExpired("conda", 60)],
    ids=["old-version", "timeout"],
)
def test_later_constrained_target_probes_an_unverifiable_launcher_again(
    first: Union[bytes, subprocess.TimeoutExpired],
    set_conda_exe: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conda = set_conda_exe("conda.exe")
    monkeypatch.setattr(determine_versions, "_fingerprint", lambda path: None)
    monkeypatch.setattr(
        determine_versions,
        "_check_version_output",
        Mock(side_effect=[first, b"conda 25.1"]),
    )

    assert ensure(["mamba>=2", "conda>=25"], install="never", probe_version=False) == (
        CondaExecutable(conda, "conda", Version("25.1"))
    )


@pytest.mark.parametrize("variable", ["MAMBA_EXE", "CONDA_EXE"])
def test_legacy_api_and_cli_select_mamba_under_its_own_target(
    variable: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mamba = executable_file(tmp_path / "mamba")
    monkeypatch.setenv(variable, str(mamba))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(tmp_path / "empty"))
    fake_version_outputs(monkeypatch, {mamba.name: "mamba 1.5.12\nconda 24.11.3"})

    assert ensureconda(no_install=True, min_mamba_version=Version("1.5")) == mamba
    runner = CliRunner()
    args = ["--no-install", "--verbosity", "0"]
    plain = runner.invoke(cli.ensureconda_cli, args)
    assert plain.exit_code == 0
    assert plain.stdout.strip() == str(mamba)
    metadata = runner.invoke(cli.ensureconda_cli, [*args, "--json"])
    assert metadata.exit_code == 0
    assert (
        json.loads(metadata.stdout)
        == CondaExecutable(mamba, "mamba", Version("1.5.12")).to_json()
    )


@pytest.mark.parametrize(
    "name, output",
    [("mamba", "mamba 1.5.12\nconda 24.11.3"), ("micromamba", "1.5.8")],
)
def test_only_conda_enabled_skips_a_known_mamba_launcher(
    name: str,
    output: str,
    set_conda_exe: Callable[[str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_conda_exe(name)
    calls = fake_version_outputs(monkeypatch, {name: output, "conda.exe": "conda 25.1"})
    for minimum in (None, Version("0"), Version("4.8.2")):
        assert (
            ensureconda(
                mamba=False,
                micromamba=False,
                conda_exe=False,
                min_conda_version=minimum,
                no_install=True,
            )
            is None
        )

    args = ["--no-install", "--no-mamba", "--no-micromamba", "--no-conda-exe"]
    runner = CliRunner()
    for minimum_arg in ([], ["--min-conda-version", "0"]):
        result = runner.invoke(cli.ensureconda_cli, [*args, *minimum_arg])
        assert result.exit_code == 1
    assert calls == [name] * 4

    conda = executable_file(tmp_path / "bin" / "conda.exe")
    monkeypatch.setenv("PATH", str(conda.parent))
    calls.clear()
    result = runner.invoke(cli.ensureconda_cli, [*args, "--json", "--verbosity", "0"])
    assert result.exit_code == 0
    assert (
        json.loads(result.stdout)
        == CondaExecutable(conda, "conda", Version("25.1")).to_json()
    )
    assert calls == [name, conda.name]


@pytest.mark.parametrize(
    "name, output, flavor",
    [
        ("mamba", "mamba 1.5.12\nconda 24.11.3", "mamba"),
        ("micromamba.exe", "garbage", "micromamba"),
        ("wrapper", "mamba 1.5.12\nconda 24.11.3", "mamba"),
        ("wrapper", "mamba garbage\nconda 24.11.3", "mamba"),
        ("wrapper", "2.9.0", "micromamba"),
    ],
)
def test_conda_constraint_skips_mamba_in_conda_exe(
    name: str,
    output: str,
    flavor: Flavor,
    set_conda_exe: Callable[[str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    executable = set_conda_exe(name)
    calls = fake_version_outputs(monkeypatch, {name: output, "conda.exe": "conda 25.1"})

    with caplog.at_level(logging.INFO, logger="ensureconda"):
        assert ensure(["conda>=24"], install="never", probe_version=False) is None
    assert caplog.record_tuples == [
        (
            determine_versions.__name__,
            logging.INFO,
            f"Rejected {executable} ({flavor}): requires conda>=24",
        )
    ]
    assert calls == [name]

    calls.clear()
    assert ensure(["conda>=1"], install="never") is None
    assert calls == [name]

    calls.clear()
    conda = executable_file(tmp_path / "cache" / "conda.exe")
    assert ensure(["conda>=24"], install="never") == CondaExecutable(
        conda, "conda", Version("25.1")
    )
    assert calls == [name, conda.name]


def test_cli_json_reports_conda_standalone_from_conda_exe(
    set_conda_exe: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = set_conda_exe("conda-standalone.exe")
    fake_version_outputs(monkeypatch, {executable.name: "conda 25.1"})

    result = CliRunner().invoke(cli.ensureconda_cli, ["--json", "--no-install"])

    assert result.exit_code == 0
    assert "Rejected" not in result.output
    assert f"Selected conda_standalone 25.1 at {executable}" in result.output
    assert (
        json.loads(result.stdout.splitlines()[-1])
        == CondaExecutable(executable, "conda_standalone", Version("25.1")).to_json()
    )


@pytest.mark.parametrize(
    "variable, flavor, output, version, minimum_option",
    [
        ("CONDA_EXE", "conda", "conda 25.1", "25.1", "--min-conda-version"),
        ("MAMBA_EXE", "micromamba", "2.9", "2.9", "--min-mamba-version"),
    ],
)
def test_cli_shows_cross_tool_launcher_checks_only_at_debug(
    variable: str,
    flavor: str,
    output: str,
    version: str,
    minimum_option: str,
    set_conda_exe: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = set_conda_exe(flavor + ".exe")
    monkeypatch.delenv("CONDA_EXE")
    monkeypatch.setenv(variable, str(launcher))
    monkeypatch.setattr(
        determine_versions, "_fingerprint", lambda path: (1, 2, 3, 4, 5)
    )
    calls = fake_version_outputs(monkeypatch, {launcher.name: output})
    runner = CliRunner()

    normal = runner.invoke(cli.ensureconda_cli, ["--no-install"])
    assert normal.exit_code == 0
    assert f"Selected {flavor} {version} at {launcher}" in normal.output
    assert "Rejected" not in normal.output
    assert calls == [launcher.name]

    debug = runner.invoke(cli.ensureconda_cli, ["--no-install", "-v", "2"])
    assert debug.exit_code == 0
    assert f"Rejected {launcher} ({flavor}): requires mamba" in debug.output

    too_old = runner.invoke(cli.ensureconda_cli, ["--no-install", minimum_option, "99"])
    assert too_old.exit_code == 1
    assert f"Rejected {launcher} {version}: requires >=99" in too_old.output


@pytest.mark.parametrize("verifiable", [True, False], ids=["verified", "unverified"])
def test_broken_launcher_warns_once_per_resolution(
    verifiable: bool,
    set_conda_exe: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = set_conda_exe("wrapper.exe")
    fingerprint = (1, 2, 3, 4, 5) if verifiable else None
    monkeypatch.setattr(determine_versions, "_fingerprint", lambda path: fingerprint)
    fake_version_outputs(monkeypatch, {})

    for _ in range(2):
        result = CliRunner().invoke(cli.ensureconda_cli, ["--no-install"])
        assert result.exit_code == 1
        assert result.output.count(f"Skipping {launcher}:") == 1


def test_probe_warnings_distinguish_files_and_exit_statuses(
    set_conda_exe: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    conda = set_conda_exe("conda.exe")
    mamba = executable_file(conda.with_name("mamba.exe"))
    monkeypatch.setenv("MAMBA_EXE", str(mamba))
    monkeypatch.setattr(determine_versions, "_fingerprint", lambda path: None)
    statuses = {mamba: iter([1, 1]), conda: iter([1, 2, 2])}

    def check_output(args: List[Any], **kwargs: Any) -> bytes:
        raise subprocess.CalledProcessError(next(statuses[args[0]]), args)

    monkeypatch.setattr(determine_versions, "_check_version_output", check_output)
    with caplog.at_level(logging.WARNING, logger="ensureconda"):
        assert ensure(["mamba", "micromamba", "conda"], install="never") is None
    assert caplog.messages == [
        f"Skipping {path}: could not determine its version (`--version` exited with status {status})"
        for path, status in [(mamba, 1), (conda, 1), (conda, 2)]
    ]


def test_unrecognized_conda_exe_is_only_a_legacy_fallback(
    set_conda_exe: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    wrapper = set_conda_exe("wrapper")
    fake_version_outputs(monkeypatch, {"wrapper": "unknown"})

    assert ensure(["conda"], install="never") is None
    assert ensure(["conda>=0"], install="never") is None
    assert ensureconda(no_install=True) == wrapper
    assert ensureconda(no_install=True, min_conda_version=Version("0")) == wrapper


def test_identify_rejects_unrecognized_executables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    python = executable_file(tmp_path / "bin" / "python")
    fake_version_outputs(monkeypatch, {"python": "Python 3.13.2\n"})

    with pytest.raises(ValueError, match="not a recognized conda executable"):
        identify(python)


@pytest.mark.parametrize("name", ["micromamba", "conda", "wrapper"])
@pytest.mark.parametrize(
    "failure",
    [
        subprocess.CalledProcessError(7, ["solver", "--version"]),
        subprocess.TimeoutExpired(["solver", "--version"], 60),
        OSError(8, "Exec format error"),
    ],
    ids=["nonzero-exit", "timeout", "exec-error"],
)
def test_identify_reraises_probe_execution_failures(
    name: str,
    failure: Exception,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_messages: Callable[[], str],
) -> None:
    executable = executable_file(tmp_path / name)
    monkeypatch.setattr(
        determine_versions, "_check_version_output", Mock(side_effect=failure)
    )

    with pytest.raises(type(failure)) as error:
        identify(executable)
    assert error.value is failure
    assert log_messages() == ""


@pytest.mark.parametrize(
    "name, output, flavor",
    [
        ("conda", b"conda 0.0.0.dev0+placeholder\n", "conda"),
        ("wrapper", b"conda 0.0.0.dev0+placeholder\n", "conda"),
        ("wrapper", b"conda garbage\n", "conda"),
        ("micromamba", b"garbage\n", "micromamba"),
        ("micromamba", b"\xff", "micromamba"),
    ],
    ids=[
        "dev-conda",
        "dev-wrapper",
        "invalid-version-wrapper",
        "invalid-version",
        "undecodable-output",
    ],
)
def test_identify_accepts_successful_probe_with_unknown_version(
    name: str,
    output: bytes,
    flavor: Flavor,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_messages: Callable[[], str],
) -> None:
    executable = executable_file(tmp_path / name)
    monkeypatch.setattr(
        determine_versions, "_check_version_output", lambda *a, **kw: output
    )

    assert identify(executable) == CondaExecutable(executable, flavor, None)
    assert log_messages() == ""


@pytest.mark.parametrize("output", [b"usage: wrapper\n", b"\xff"])
def test_identify_still_rejects_unrecognized_successful_output(
    output: bytes,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wrapper = executable_file(tmp_path / "wrapper")
    monkeypatch.setattr(
        determine_versions, "_check_version_output", lambda *a, **kw: output
    )

    with pytest.raises(ValueError, match="not a recognized conda executable"):
        identify(wrapper)


def test_identify_real_subprocess_failures(tmp_path: Path) -> None:
    windows = sys.platform == "win32"
    suffix = ".bat" if windows else ""
    header = "@echo off" if windows else "#!/bin/sh"

    failing = executable_file(tmp_path / "failing" / f"conda{suffix}")
    failing.write_text(f"{header}\nexit /b 3\n" if windows else f"{header}\nexit 3\n")
    with pytest.raises(subprocess.CalledProcessError) as called_error:
        identify(failing)
    assert called_error.value.returncode == 3

    dev = executable_file(tmp_path / "dev" / f"conda{suffix}")
    dev.write_text(f"{header}\necho conda 0.0.0.dev0+placeholder\n")
    assert identify(dev) == CondaExecutable(dev, "conda", None)

    if windows:
        invalid_exe = executable_file(tmp_path / "broken" / "conda.exe")
        invalid_exe.write_text("not a PE binary\n")
        with pytest.raises(OSError):
            identify(invalid_exe)
    else:
        broken_shebang = executable_file(tmp_path / "broken" / "conda")
        broken_shebang.write_text(f"#!{tmp_path / 'missing-interpreter'}\n")
        with pytest.raises(FileNotFoundError):
            identify(broken_shebang)


def test_identify_rejects_missing_and_unexecutable_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = fake_version_outputs(monkeypatch, {"conda": "conda 26.5.2\n"})

    with pytest.raises(FileNotFoundError):
        identify(tmp_path / "missing" / "conda")
    if sys.platform != "win32":  # Windows has no execute permission.
        conda = executable_file(tmp_path / "bin" / "conda")
        conda.chmod(0o644)
        with pytest.raises(PermissionError):
            identify(conda)
    assert calls == []


def test_identify_resolves_commands_on_path_and_windows_pathext(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    windows = sys.platform == "win32"
    suffix = ".bat" if windows else ""
    header = "@echo off" if windows else "#!/bin/sh"

    cwd_mm = executable_file(tmp_path / f"mm{suffix}")
    cwd_mm.write_text(f"{header}\necho conda 24.1.0\n")
    path_mm = executable_file(tmp_path / "bin" / f"mm{suffix}")
    path_mm.write_text(f"{header}\necho 2.9.0\n")
    cwd_only = executable_file(tmp_path / f"local-only{suffix}")
    cwd_only.write_text(f"{header}\nexit 1\n")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(path_mm.parent))
    if windows:
        monkeypatch.setenv("PATHEXT", ".EXE;.BAT")

    found_on_path = identify("mm")
    assert os.path.normcase(str(found_on_path.path)) == os.path.normcase(str(path_mm))
    assert (found_on_path.flavor, found_on_path.version) == (
        "micromamba",
        Version("2.9.0"),
    )

    found_in_cwd = identify(f".{os.sep}mm")
    assert os.path.normcase(str(found_in_cwd.path)) == os.path.normcase(str(cwd_mm))
    assert (found_in_cwd.flavor, found_in_cwd.version) == (
        "conda",
        Version("24.1.0"),
    )

    # Path("./mm") normalizes to Path("mm") at construction time, so it searches PATH.
    assert os.path.normcase(str(identify(Path("./mm")).path)) == os.path.normcase(
        str(path_mm)
    )

    with pytest.raises(FileNotFoundError, match="No such executable on PATH"):
        identify("local-only")
    for directory_arg in [
        "",
        ".",
        "..",
        str(tmp_path),
        f"{cwd_mm.name}/",
        f"{cwd_mm.name}/.",
        f".{os.sep}{cwd_mm.name}/",
        f"{path_mm}/",
    ]:
        calls = fake_version_outputs(monkeypatch, {})
        with pytest.raises(FileNotFoundError):
            identify(directory_arg)
        assert calls == []

    # Simulated Windows explicit path without extension prefers PATHEXT over bare file.
    monkeypatch.setattr("ensureconda.resolve.is_windows", True)
    monkeypatch.setattr(os, "pathsep", ";")
    monkeypatch.setenv("PATHEXT", ".EXE;.BAT")
    condabin = tmp_path / "condabin"
    executable_file(condabin / "conda")
    conda_bat = executable_file(condabin / "conda.BAT")
    fake_version_outputs(monkeypatch, {"conda.BAT": "conda 26.5.2\n"})
    assert identify(condabin / "conda") == CondaExecutable(
        conda_bat, "conda", Version("26.5.2")
    )


@pytest.mark.usefixtures("only_micromamba")
def test_cli_json(monkeypatch: pytest.MonkeyPatch) -> None:
    info = CondaExecutable(MICROMAMBA, "micromamba", Version("2.9.0"))
    calls = fake_version_outputs(monkeypatch, {"micromamba": "2.9.0\n"})

    result = CliRunner().invoke(cli.ensureconda_cli, ["--json", "--no-install"])

    assert result.exit_code == 0
    # Before click 8.2, the runner's stdout also includes stderr.
    assert json.loads(result.stdout.splitlines()[-1]) == info.to_json()
    assert calls == ["micromamba"]

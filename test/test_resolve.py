import os
import platform
import sys
import sysconfig
from pathlib import Path, PureWindowsPath
from test.test_info import executable_file
from typing import List, Optional

import pytest
from packaging.version import Version

from ensureconda import api, resolve
from ensureconda.resolve import (
    UnsupportedPlatformError,
    platform_subdir,
    subdir_for,
    windows_subdir,
)


@pytest.mark.parametrize("value", [None, ""])
def test_default_data_directory(
    value: Optional[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if value is None:
        monkeypatch.delenv("ENSURECONDA_DATA_DIR", raising=False)
    else:
        monkeypatch.setenv("ENSURECONDA_DATA_DIR", value)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "ensureconda.resolve.appdirs.user_data_dir", lambda app: "default"
    )
    assert resolve.site_path() == tmp_path / "default"


@pytest.mark.parametrize("relative", [False, True])
def test_data_directory_override(
    relative: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = Path("custom data") if relative else tmp_path / "custom data"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(directory))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "ignored"))
    assert resolve.site_path() == tmp_path / "custom data"
    assert not directory.exists()  # Discovery does not create the directory.


@pytest.mark.parametrize(
    "conda_exe, search_path, expected, version",
    [
        ("conda", "bin", "bin", "4.7.12"),
        ("./conda", "bin", ".", "25.1.0"),
        ("./conda", "empty", ".", "25.1.0"),
        ("bin/conda", ".", "bin", "4.7.12"),
        ("", ".", ".", "25.1.0"),
        ("", os.pathsep + "empty", ".", "25.1.0"),
        ("", "bin", "bin", "4.7.12"),
    ],
)
def test_relative_discovery_probes_and_returns_the_same_file(
    conda_exe: str,
    search_path: str,
    expected: str,
    version: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", search_path)
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", "cache")
    monkeypatch.setenv("PATHEXT", ".CMD")
    suffix = ".cmd" if sys.platform == "win32" else ""
    name = "conda" + suffix
    for directory, output in [(tmp_path, "25.1.0"), (tmp_path / "bin", "4.7.12")]:
        path = executable_file(directory / name)
        script = "@echo off" if suffix else "#!/bin/sh"
        path.write_text(f"{script}\necho conda {output}\n")
    # On Windows a path with a directory names the file including its extension.
    if os.path.dirname(conda_exe):
        conda_exe += suffix
    monkeypatch.setenv("CONDA_EXE", conda_exe)

    found = api.ensure(["conda"], install="never")
    assert found == api.CondaExecutable(
        tmp_path / expected / name, "conda", Version(version)
    )
    assert api.identify("." + os.sep + name) == api.CondaExecutable(
        tmp_path / name, "conda", Version("25.1.0")
    )
    monkeypatch.chdir(tmp_path.parent)
    assert found is not None and api.identify(found.path) == found


@pytest.mark.parametrize("flavor", ["conda", "mamba", "micromamba"])
@pytest.mark.parametrize(
    "first_command, first_passes",
    [
        ("echo {flavor} 1.0", False),
        ("exit 1", False),
        ("echo {flavor} 2.1 >&2", False),
        ("echo {flavor} unknown", False),
        ("echo {flavor} 2.1", True),
    ],
    ids=["too-old", "nonzero-exit", "stderr-only", "unrecognized", "compatible"],
)
def test_path_search_selects_first_compatible_match(
    flavor: api.Flavor,
    first_command: str,
    first_passes: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    windows = sys.platform == "win32"
    name = flavor + (".CMD" if windows else "")
    header = "@echo off" if windows else "#!/bin/sh"
    first = executable_file(tmp_path / "first" / name)
    second = executable_file(tmp_path / "second" / name)
    monkeypatch.chdir(tmp_path)
    first.write_text(
        f"{header}\n>>probes.log echo first\n{first_command.format(flavor=flavor)}\n"
    )
    second.write_text(f"{header}\n>>probes.log echo second\necho {flavor} 2.2\n")
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PATH", os.pathsep.join([str(first.parent), str(second.parent)]))
    monkeypatch.setenv("PATHEXT", ".CMD")
    if flavor == "conda":
        monkeypatch.setenv("CONDA_EXE", "conda")

    expected = first if first_passes else second
    version = Version("2.1" if first_passes else "2.2")
    assert api.ensure([f"{flavor}>=2"], install="never") == api.CondaExecutable(
        expected, flavor, version
    )
    assert (
        api.ensureconda(
            mamba=flavor == "mamba",
            micromamba=flavor == "micromamba",
            conda=flavor == "conda",
            conda_exe=False,
            no_install=True,
            min_mamba_version=Version("2"),
            min_conda_version=Version("2"),
        )
        == expected
    )
    probes_per_call = ["first"] if first_passes else ["first", "second"]
    assert (tmp_path / "probes.log").read_text().splitlines() == probes_per_call * 2


def test_path_search_keeps_windows_extension_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(resolve, "is_windows", True)
    monkeypatch.setenv("PATHEXT", os.pathsep.join([".EXE", ".BAT"]))
    data_bat = executable_file(tmp_path / "data" / "conda.BAT")
    first_bat = executable_file(tmp_path / "first" / "conda.BAT")
    second_exe = executable_file(tmp_path / "second" / "conda.EXE")
    third_exe = executable_file(tmp_path / "third" / "conda.EXE")
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(data_bat.parent))
    directories = [first_bat.parent, second_exe.parent, third_exe.parent]
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, directories)))

    assert list(resolve.resolve_executable("conda")) == [
        second_exe,
        third_exe,
        data_bat,
        first_bat,
    ]
    monkeypatch.setattr(
        "subprocess.run",
        lambda *a, **kw: pytest.fail("unexpected version probe"),
    )
    assert api.ensure(["conda"], install="never", probe_version=False) == (
        api.CondaExecutable(second_exe, "conda", None)
    )
    monkeypatch.setenv("CONDA_EXE", "conda")
    assert api.ensure(["conda"], install="never", probe_version=False) == (
        api.CondaExecutable(first_bat, "conda", None)
    )


@pytest.mark.parametrize("path_value", [None, ""])
def test_missing_or_empty_path_skips_the_working_directory(
    path_value: Optional[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", "cache")
    monkeypatch.setenv("CONDA_EXE", "conda")
    if path_value is None:
        monkeypatch.delenv("PATH", raising=False)
    else:
        monkeypatch.setenv("PATH", path_value)
    executable_file(tmp_path / ("conda.exe" if sys.platform == "win32" else "conda"))
    assert list(resolve.conda_executables()) == []


def test_path_lookup_skips_pyenv_shims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "conda.exe" if sys.platform == "win32" else "conda"
    shim = executable_file(tmp_path / ".pyenv" / "shims" / name)
    binary = executable_file(tmp_path / "bin" / name)
    monkeypatch.setenv("PATH", os.pathsep.join([str(shim.parent), str(binary.parent)]))
    assert resolve.which_no_shims(name) == str(binary)
    assert api.which(name) == binary
    # An explicitly supplied path already identifies the caller's executable.
    assert resolve.which_no_shims(str(shim)) == str(shim)
    assert api.which(shim) == shim


def test_which_resolves_bare_names_on_path_and_rejects_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suffix = ".exe" if sys.platform == "win32" else ""
    cwd_file = executable_file(tmp_path / f"mm{suffix}")
    path_file = executable_file(tmp_path / "bin" / f"mm{suffix}")
    monkeypatch.chdir(tmp_path)

    monkeypatch.setenv("PATH", "")
    assert api.which("mm") is None
    assert api.which("." + os.sep + cwd_file.name) == cwd_file

    monkeypatch.setenv("PATH", str(path_file.parent))
    assert api.which("mm") == path_file
    assert api.which("missing-mm") is None

    # Directory spellings never match, even if ..EXE exists on Windows.
    executable_file(tmp_path / "..EXE")
    executable_file(tmp_path / "...EXE")
    for directory_spelling in [
        "",
        ".",
        "..",
        "." + os.sep + ".",
        str(tmp_path),
        str(tmp_path) + os.sep,
        f"{cwd_file.name}/",
        f"{cwd_file.name}/.",
        f".{os.sep}{cwd_file.name}/",
        f"{path_file}/",
    ]:
        assert api.which(directory_spelling) is None
        monkeypatch.setenv("CONDA_EXE", directory_spelling)
        assert resolve._executable_from_env("CONDA_EXE") is None


def test_which_windows_explicit_path_prefers_pathext_over_extensionless_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(resolve, "is_windows", True)
    monkeypatch.setattr(os, "pathsep", ";")
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    monkeypatch.setenv("PATH", str(tmp_path / "on-path"))

    condabin = tmp_path / "condabin"
    bat = executable_file(condabin / "conda.BAT")
    assert api.which(condabin / "conda") == bat
    monkeypatch.setenv("CONDA_EXE", str(condabin / "conda"))
    assert resolve._executable_from_env("CONDA_EXE") == bat

    # A sibling file without extension (such as a POSIX shell script) loses to PATHEXT.
    scripts = tmp_path / "Scripts"
    executable_file(scripts / "conda")
    exe = executable_file(scripts / "conda.EXE")
    assert api.which(scripts / "conda") == exe
    monkeypatch.setenv("CONDA_EXE", str(scripts / "conda"))
    assert resolve._executable_from_env("CONDA_EXE") == exe

    # A version dot is not an extension: PATHEXT still wins over a sibling bare file.
    version_dir = tmp_path / "versioned"
    executable_file(version_dir / "conda-24.1")
    version_bat = executable_file(version_dir / "conda-24.1.BAT")
    assert api.which(version_dir / "conda-24.1") == version_bat
    monkeypatch.setenv("PATH", str(version_dir))
    assert api.which("conda-24.1") == version_bat

    # When no PATHEXT match exists alongside an explicit path (whether
    # extensionless or carrying an extension absent from PATHEXT), explicit
    # lookup falls back to the path as written.
    bare_only_dir = tmp_path / "bare-only"
    bare_only = executable_file(bare_only_dir / "conda")
    assert api.which(bare_only_dir / "conda") == bare_only

    monkeypatch.setenv("PATHEXT", ".BAT;.CMD")
    custom_ext_dir = tmp_path / "custom-ext"
    explicit_exe = executable_file(custom_ext_dir / "conda.exe")
    assert api.which(custom_ext_dir / "conda.exe") == explicit_exe

    # Windows backslash and drive-relative spellings use ntpath semantics even
    # when simulated on POSIX.
    assert resolve._is_directory_spelling("conda\\")
    assert not resolve._is_bare_command_name(r"condabin\conda")
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    monkeypatch.setenv("PATH", str(tmp_path / "on-path"))
    executable_file(tmp_path / "on-path" / "conda.EXE")
    if sys.platform != "win32":
        executable_file(tmp_path / "on-path" / "C:conda.EXE")
    assert api.which("C:conda.EXE") is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows executable extensions")
def test_unset_pathext_uses_default_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PATHEXT", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    executable_file(tmp_path / "conda.CMD")
    executable = executable_file(tmp_path / "conda.EXE")
    assert list(resolve.ext_candidates("conda")) == [
        "conda.COM",
        "conda.EXE",
        "conda.BAT",
        "conda.CMD",
    ]
    assert resolve.which_no_shims("conda") == str(executable)


def test_windows_drive_relative_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakePy38DriveRelPath(PureWindowsPath):
        def absolute(self) -> "_FakePy38DriveRelPath":
            return self

    monkeypatch.setattr(
        os.path,
        "abspath",
        lambda p: r"C:\Users\alice\work" if p == "C:" else os.fspath(p),
    )
    anchored = resolve.absolute_path(
        _FakePy38DriveRelPath(r"C:sub\..\conda.exe")  # type: ignore[arg-type]
    )
    assert anchored.is_absolute()
    assert str(anchored) == r"C:\Users\alice\work\sub\..\conda.exe"

    if sys.platform == "win32":
        monkeypatch.undo()
        monkeypatch.chdir(tmp_path)
        drive = os.path.splitdrive(str(tmp_path))[0]
        native = resolve.absolute_path(Path(rf"{drive}sub\..\conda.exe"))
        assert native.is_absolute()
        assert native == tmp_path / "sub" / ".." / "conda.exe"
        local_exe = executable_file(tmp_path / "conda.exe")
        found = api.which(f"{drive}conda.exe")
        assert found is not None
        assert found.is_absolute()
        assert found == local_exe


def test_trailing_pathext_separator_ignores_extensionless_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(resolve, "is_windows", True)
    monkeypatch.setattr(os, "pathsep", ";")
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(tmp_path / "data"))
    executable_file(tmp_path / "conda")
    assert resolve.which_no_shims("conda") is None
    assert list(resolve.resolve_executable("conda")) == []

    executable = executable_file(tmp_path / "conda.EXE")
    assert resolve.which_no_shims("conda") == str(executable)
    assert list(resolve.resolve_executable("conda")) == [executable]


@pytest.mark.parametrize(
    "pathext, extensions",
    [
        ("", [".COM", ".EXE", ".BAT", ".CMD"]),
        (";;", [".COM", ".EXE", ".BAT", ".CMD"]),
        (";.CMD;;.EXE;", [".CMD", ".EXE"]),
    ],
)
def test_empty_pathext_entries(
    pathext: str, extensions: List[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(resolve, "is_windows", True)
    monkeypatch.setattr(os, "pathsep", ";")
    monkeypatch.setenv("PATHEXT", pathext)
    assert list(resolve.ext_candidates("conda")) == [
        "conda" + ext for ext in extensions
    ]
    assert list(resolve.ext_candidates("conda.exe")) == ["conda.exe"]


@pytest.mark.parametrize("location", ["data", "bin"])
def test_standalone_discovery_keeps_the_old_filename(
    location: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suffix = ".exe" if sys.platform == "win32" else ""
    executable_file(tmp_path / location / f"conda-standalone{suffix}")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr(resolve, "site_path", lambda: tmp_path / "data")

    assert list(resolve.conda_standalone_executables()) == []
    assert (
        api.ensureconda(mamba=False, micromamba=False, conda=False, no_install=True)
        is None
    )

    other_location = "bin" if location == "data" else "data"
    canonical = executable_file(tmp_path / other_location / f"conda_standalone{suffix}")
    assert list(resolve.conda_standalone_executables()) == [canonical]
    assert (
        api.ensureconda(mamba=False, micromamba=False, conda=False, no_install=True)
        == canonical
    )
    assert api.ensure(
        ["conda-standalone"], install="never", probe_version=False
    ) == api.CondaExecutable(canonical, "conda_standalone", None)


@pytest.mark.parametrize(
    "sys_platform, machine, bits, expected",
    [
        ("linux", "x86_64", 64, "linux-64"),
        ("linux", "i686", 32, "linux-32"),
        ("linux", "", 64, "linux-64"),
        ("linux", "aarch64", 64, "linux-aarch64"),
        ("linux", "ppc64", 64, "linux-ppc64"),
        ("linux", "ppc64le", 64, "linux-ppc64le"),
        ("linux", "s390x", 64, "linux-s390x"),
        ("linux", "riscv64", 64, "linux-riscv64"),
        ("linux", "armv6l", 32, "linux-armv6l"),
        ("linux", "armv7l", 32, "linux-armv7l"),
        ("linux", "armv8l", 32, "linux-armv7l"),
        ("darwin", "x86_64", 64, "osx-64"),
        ("darwin", "", 64, "osx-64"),
        ("darwin", "arm64", 64, "osx-arm64"),
        # Machine names are matched in any case.
        ("linux", "X86_64", 64, "linux-64"),
        ("linux", "AArch64", 64, "linux-aarch64"),
        ("zos", "", 64, "zos-z"),
    ],
)
def test_subdir_for(sys_platform: str, machine: str, bits: int, expected: str) -> None:
    assert subdir_for(sys_platform, machine, bits) == expected


@pytest.mark.parametrize(
    "sysconfig_platform, bits, expected",
    [
        ("win-amd64", 64, "win-64"),
        ("win-arm64", 64, "win-arm64"),
        ("win32", 32, "win-32"),
        # MSYS2's MinGW builds of Python, as named before and from Python 3.12
        ("mingw_x86_64", 64, "win-64"),
        ("mingw_i686", 32, "win-32"),
        ("mingw_aarch64", 64, "win-arm64"),
        ("mingw_x86_64_ucrt_gnu", 64, "win-64"),
        ("mingw_aarch64_ucrt_llvm", 64, "win-arm64"),
    ],
)
def test_windows_subdir(sysconfig_platform: str, bits: int, expected: str) -> None:
    assert windows_subdir(sysconfig_platform, bits) == expected


# 32-bit ARM builds of CPython, and of MSYS2's Python before and from 3.12
@pytest.mark.parametrize(
    "sysconfig_platform", ["win-arm32", "mingw_armv7", "mingw_armv7_ucrt_llvm"]
)
def test_windows_subdir_unsupported(sysconfig_platform: str) -> None:
    with pytest.raises(
        UnsupportedPlatformError,
        match=f"Unsupported platform 'win32' \\({sysconfig_platform}\\)",
    ):
        windows_subdir(sysconfig_platform, 32)


def test_platform_subdir_goes_by_the_python_build_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An x86-64 Python on Windows on ARM. From Python 3.12 on,
    # platform.machine() reports the hardware there.
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sysconfig, "get_platform", lambda: "win-amd64")
    monkeypatch.setattr(platform, "machine", lambda: "ARM64")
    assert platform_subdir() == "win-64"


def test_platform_subdir_goes_by_the_machine_off_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    assert platform_subdir() == "linux-aarch64"


@pytest.mark.parametrize("sys_platform", ["freebsd14", "cygwin", "aix"])
def test_subdir_for_unsupported_platform(sys_platform: str) -> None:
    with pytest.raises(
        UnsupportedPlatformError, match=f"Unsupported platform '{sys_platform}'"
    ):
        subdir_for(sys_platform, "x86_64", 64)


@pytest.mark.parametrize(
    "sys_platform, machine",
    [("linux", "arm64"), ("darwin", "aarch64"), ("darwin", "s390x")],
)
def test_subdir_for_unsupported_combination(sys_platform: str, machine: str) -> None:
    with pytest.raises(UnsupportedPlatformError, match="Unsupported platform"):
        subdir_for(sys_platform, machine, 64)


@pytest.mark.parametrize("machine", ["mips64", "loongarch64", "sparc64"])
def test_subdir_for_unsupported_machine(machine: str) -> None:
    with pytest.raises(
        UnsupportedPlatformError,
        match=f"Unsupported platform 'linux' \\({machine}\\)",
    ):
        subdir_for("linux", machine, 64)


def test_unsupported_platform_error_names_the_machine_as_reported() -> None:
    with pytest.raises(UnsupportedPlatformError, match=r"\(Power Macintosh\)"):
        subdir_for("darwin", "Power Macintosh", 32)

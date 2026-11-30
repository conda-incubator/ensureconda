import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack
from test.helpers import run_container_test
from typing import Dict, List, Optional, Tuple

import docker.client
import docker.models.images
import pytest
from filelock import FileLock


@pytest.fixture()
def golang_exe() -> Optional[str]:
    exe = os.environ.get("ENSURECONDA_EXE")
    if exe is not None:
        if os.path.sep in exe:
            p = pathlib.Path(exe).resolve()
            if p.exists():
                return str(p)
        else:
            p = pathlib.Path(__file__).parent / exe
            if p.exists():
                return str(p)
            p = pathlib.Path(os.getcwd()) / exe
            if p.exists():
                return str(p)
        # Fail rather than skip, so a missing build can't pass CI unnoticed.
        pytest.fail(f"ENSURECONDA_EXE is set, but {exe} was not found")
    return None


@pytest.fixture()
def isolated_env(tmp_path: pathlib.Path) -> Dict[str, str]:
    """Give both implementations a fresh data directory on every platform."""
    return {
        **os.environ,
        "ENSURECONDA_DATA_DIR": str(tmp_path / "ensure-conda"),
        "XDG_DATA_HOME": str(tmp_path / "ignored-xdg"),
    }


@pytest.fixture()
def discovery_commands(golang_exe: Optional[str]) -> List[List[str]]:
    if golang_exe is None:
        pytest.skip("environment variable not set")
    return [[sys.executable, "-m", "ensureconda"], [golang_exe]]


def write_version_launcher(path: pathlib.Path, output: str) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        path = path.with_name(path.name + ".BAT")
        # Stream literal UTF-8 bytes under cmd's current console code page.
        path.with_suffix(".BAT.path").write_bytes(f"{path}\n".encode("utf-8"))
        path.with_suffix(".BAT.out").write_bytes(f"{output}\n".encode("utf-8"))
        script = (
            '@echo off\nif not "%*"=="--version" exit /b 1\n'
            'type "%~f0.path" >>probes\n'
            'type "%~f0.out"\n'
        )
    else:
        script = '#!/bin/sh\n[ "$*" = --version ] || exit 1\n'
        script += "printf '%s\\n' \"$0\" >>probes\n"
        script += f"printf '%s\\n' {shlex.quote(output)}\n"
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def test_version_launcher_preserves_output(tmp_path: pathlib.Path) -> None:
    output = "user's build (100% ready) & preview | v2 <alpha> ^ %PATH%\n\nconda 25.1.0"
    launcher = write_version_launcher(tmp_path / "café" / "conda", output)
    actual = subprocess.check_output(
        [str(launcher), "--version"], cwd=tmp_path, env={**os.environ, "PATH": ""}
    )
    assert actual.decode("utf-8").splitlines() == output.splitlines()
    record = (tmp_path / "probes").read_text(encoding="utf-8").splitlines()
    assert [pathlib.Path(line) for line in record] == [launcher]


def check_conda_discovery(
    command: List[str],
    cwd: pathlib.Path,
    env: Dict[str, str],
    expected: Optional[Tuple[pathlib.Path, str]],
    probes: List[pathlib.Path],
) -> str:
    log = cwd / "probes"
    log.write_text("")
    run = subprocess.run(
        [
            *command,
            "--no-install",
            "--no-mamba",
            "--no-micromamba",
            "--no-conda-exe",
            "--json",
        ],
        cwd=cwd,
        env={**env, "PATHEXT": ".EXE;.BAT", "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
    )
    stderr = run.stderr.decode("utf-8")
    if expected is None:
        assert run.returncode == 1, stderr
        assert run.stdout == b""
    else:
        assert run.returncode == 0, stderr
        result = json.loads(run.stdout)
        assert result["flavor"] == "conda"
        assert (pathlib.Path(result["path"]), result["version"]) == expected
    observed = log.read_text(encoding="utf-8").splitlines()
    assert [pathlib.Path(line).resolve() for line in observed] == [
        path.resolve() for path in probes
    ]
    return stderr


@pytest.mark.parametrize(
    "spelling", ["absolute", "dot-relative", "bare", "bare-with-suffix"]
)
def test_conda_exe_precedes_ordinary_discovery(
    discovery_commands: List[List[str]],
    isolated_env: Dict[str, str],
    tmp_path: pathlib.Path,
    spelling: str,
) -> None:
    here = write_version_launcher(tmp_path / "micromamba", "conda 25.1.0")
    on_path = write_version_launcher(tmp_path / "bin" / "micromamba", "conda 21.1.0")
    write_version_launcher(
        pathlib.Path(isolated_env["ENSURECONDA_DATA_DIR"]) / "conda", "conda 24.1.0"
    )
    shim = write_version_launcher(
        tmp_path / ".pyenv" / "shims" / "micromamba", "conda 26.1.0"
    )
    if spelling == "absolute":
        override, selected, version = str(here), here, "25.1.0"
    elif spelling == "dot-relative":
        override, selected, version = "." + os.sep + here.name, here, "25.1.0"
    else:
        if spelling == "bare-with-suffix" and sys.platform != "win32":
            pytest.skip("bare Windows executable extension")
        override = "micromamba" if spelling == "bare" else on_path.name
        selected, version = on_path, "21.1.0"
    env = {
        **isolated_env,
        "PATH": os.pathsep.join([str(shim.parent), str(on_path.parent)]),
        "CONDA_EXE": override,
    }
    for command in discovery_commands:
        check_conda_discovery(command, tmp_path, env, (selected, version), [selected])


def test_rejected_conda_exe_falls_back_to_cache(
    discovery_commands: List[List[str]],
    isolated_env: Dict[str, str],
    tmp_path: pathlib.Path,
) -> None:
    first = write_version_launcher(tmp_path / "first" / "micromamba", "2.9.0")
    second = write_version_launcher(tmp_path / "second" / "micromamba", "conda 25.1.0")
    cached = write_version_launcher(
        pathlib.Path(isolated_env["ENSURECONDA_DATA_DIR"]) / "conda", "conda 24.1.0"
    )
    env = {
        **isolated_env,
        "PATH": os.pathsep.join([str(first.parent), str(second.parent)]),
        "CONDA_EXE": "micromamba",
    }
    for command in discovery_commands:
        check_conda_discovery(
            command, tmp_path, env, (cached, "24.1.0"), [first, cached]
        )


@pytest.mark.parametrize("override", ["absolute", "bare"])
def test_rejected_conda_exe_is_checked_once(
    discovery_commands: List[List[str]],
    isolated_env: Dict[str, str],
    tmp_path: pathlib.Path,
    override: str,
) -> None:
    data = pathlib.Path(isolated_env["ENSURECONDA_DATA_DIR"])
    old = write_version_launcher(data / "conda", "conda 4.8.1")
    expected: Optional[Tuple[pathlib.Path, str]]
    if override == "absolute":
        # Windows discovery uses the spelling in PATHEXT.
        value = str(old.with_suffix(".bat") if sys.platform == "win32" else old)
        good = write_version_launcher(tmp_path / "bin" / "conda", "conda 25.1.0")
        env = {**isolated_env, "CONDA_EXE": value, "PATH": str(good.parent)}
        expected, probes = (good, "25.1.0"), [old, good]
    else:
        env = {**isolated_env, "CONDA_EXE": "conda", "PATH": str(data)}
        expected, probes = None, [old]
    for command in discovery_commands:
        stderr = check_conda_discovery(command, tmp_path, env, expected, probes)
        assert stderr.count("4.8.1: requires >=4.8.2") == 1, stderr


@pytest.mark.parametrize(
    "flags",
    [
        pytest.param(["--no-mamba", "--no-conda", "--no-conda-exe"], id="micromamba"),
        pytest.param(
            ["--no-mamba", "--no-micromamba", "--no-conda"], id="conda-standalone"
        ),
    ],
)
@pytest.mark.parametrize(
    "replace_rejected", [False, True], ids=["missing-target", "rejected-target"]
)
def test_install_and_force_refresh(
    golang_exe: Optional[str],
    isolated_env: Dict[str, str],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    flags: List[str],
    replace_rejected: bool,
) -> None:
    if golang_exe is None:
        raise pytest.skip("environment variable not set")
    data = tmp_path / "ensure-conda"
    data.mkdir()
    monkeypatch.chdir(data)
    standalone = "--no-micromamba" in flags
    if platform != "win32":
        # Model a developer's populated cache: another usable flavor must not
        # satisfy this test instead of installing the requested one.
        other = data / ("mamba" if standalone else "conda_standalone")
        output = "mamba 1.5.12" if standalone else "conda 25.1.0"
        other.write_text(f"#!/bin/sh\necho {output}\n")
        other.chmod(0o755)
    if replace_rejected:
        name = "conda_standalone" if standalone else "micromamba"
        executable = data / (name + (".exe" if platform == "win32" else ""))
        if platform == "win32":
            # A corrupt PE file provides the same unusable-cache case without
            # requiring a POSIX shell to fake an old version.
            executable.write_bytes(b"not an executable")
        else:
            prefix = "conda " if standalone else ""
            # A new file must still be replaced when its version is too old.
            executable.write_text(f"#!/bin/sh\necho {prefix}0.1.0\n")
            executable.chmod(0o755)
    args = [golang_exe, "--verbosity=3", "--json"]
    args.extend(flags)
    print(args)
    # Both implementations must use the install directory, even on hosts with
    # conda already installed or CONDA_EXE set by an activated environment.
    env = {
        **isolated_env,
        "ENSURECONDA_DATA_DIR": ".",
        "PATH": str(tmp_path / "empty-bin"),
        "CONDA_EXE": "",
    }
    run = subprocess.run(
        args, capture_output=True, check=True, encoding="utf8", env=env
    )
    installed = json.loads(run.stdout)
    tool = "conda-standalone" if standalone else "micromamba"
    assert any(
        f"downloading {tool}" in line and "https://" in line
        for line in run.stderr.splitlines()
    ), run.stderr
    assert installed["flavor"] == (
        "conda_standalone" if "--no-micromamba" in flags else "micromamba"
    )
    assert installed["version"] != "0.1.0"
    assert pathlib.Path(installed["path"]).parent == data
    subprocess.check_call([installed["path"], "--help"])
    found = json.loads(
        subprocess.check_output([*args, "--no-install"], encoding="utf8", env=env)
    )
    # Windows discovery spells the extension as in PATHEXT, whereas a fresh
    # installation uses .exe. Both must describe the same executable.
    assert os.path.normcase(installed["path"]) == os.path.normcase(found["path"])
    assert installed["flavor"] == found["flavor"]
    assert installed["version"] == found["version"]
    python_result = json.loads(
        subprocess.check_output(
            [sys.executable, "-m", "ensureconda", "--json", "--no-install", *flags],
            encoding="utf8",
            env=env,
        )
    )
    assert found == python_result

    # Distinguish the replacement even on filesystems with coarse timestamps.
    cached = pathlib.Path(installed["path"])
    fresh_timestamp = time.time() - 60
    os.utime(cached, (fresh_timestamp, fresh_timestamp))
    cached_mtime = cached.stat().st_mtime_ns
    refreshed = json.loads(
        subprocess.check_output([*args, "--force-install"], encoding="utf8", env=env)
    )
    assert os.path.normcase(refreshed["path"]) == os.path.normcase(installed["path"])
    assert refreshed["flavor"] == installed["flavor"]
    assert cached.stat().st_mtime_ns > cached_mtime
    subprocess.check_call([refreshed["path"], "--help"])
    python_refreshed = json.loads(
        subprocess.check_output(
            [sys.executable, "-m", "ensureconda", "--json", "--no-install", *flags],
            encoding="utf8",
            env=env,
        )
    )
    assert os.path.normcase(refreshed["path"]) == os.path.normcase(
        python_refreshed["path"]
    )
    assert refreshed["flavor"] == python_refreshed["flavor"]
    assert refreshed["version"] == python_refreshed["version"]

    # Changing the override must hide the previous installation in both CLIs.
    empty_env = {**env, "ENSURECONDA_DATA_DIR": str(tmp_path / "empty-data")}
    for command in [[golang_exe], [sys.executable, "-m", "ensureconda"]]:
        absent = subprocess.run(
            [*command, "--no-install", "--json", *flags],
            env=empty_env,
            capture_output=True,
            encoding="utf8",
        )
        assert absent.returncode == 1
        assert absent.stdout == ""


@pytest.mark.parametrize(
    "cache_version", ["25.1.0", "4.0.0"], ids=["accepted", "rejected"]
)
def test_cache_before_path(
    discovery_commands: List[List[str]],
    isolated_env: Dict[str, str],
    tmp_path: pathlib.Path,
    cache_version: str,
) -> None:
    data = pathlib.Path(isolated_env["ENSURECONDA_DATA_DIR"])
    cached = write_version_launcher(data / "conda", f"conda {cache_version}")
    on_path = write_version_launcher(tmp_path / "bin" / "conda", "conda 24.1.0")
    env = {**isolated_env, "PATH": str(on_path.parent)}
    if cache_version == "4.0.0":
        expected, probes = (on_path, "24.1.0"), [cached, on_path]
    else:
        expected, probes = (cached, cache_version), [cached]
    for command in discovery_commands:
        check_conda_discovery(command, tmp_path, env, expected, probes)


def test_relative_path_directories(
    discovery_commands: List[List[str]],
    isolated_env: Dict[str, str],
    tmp_path: pathlib.Path,
) -> None:
    first = write_version_launcher(tmp_path / "first" / "conda", "conda 21.1.0")
    write_version_launcher(tmp_path / "second" / "conda", "conda 25.1.0")
    write_version_launcher(tmp_path / "conda", "conda 26.1.0")
    env = {**isolated_env, "PATH": os.pathsep.join(["first", "second"])}
    for command in discovery_commands:
        check_conda_discovery(command, tmp_path, env, (first, "21.1.0"), [first])


@pytest.mark.skipif(sys.platform == "win32", reason="#161 is POSIX suffix lookup")
def test_posix_exe_suffix_161(
    discovery_commands: List[List[str]],
    isolated_env: Dict[str, str],
    tmp_path: pathlib.Path,
) -> None:
    exe = write_version_launcher(tmp_path / "bin" / "conda.exe", "conda 22.1.0")
    env = {**isolated_env, "PATH": str(exe.parent)}
    python, go = discovery_commands
    check_conda_discovery(python, tmp_path, env, (exe, "22.1.0"), [exe])
    check_conda_discovery(go, tmp_path, env, None, [])


@pytest.mark.skipif(sys.platform == "win32", reason="#163 uses POSIX symlink traversal")
@pytest.mark.parametrize("source", ["PATH", "ENSURECONDA_DATA_DIR"])
def test_symlink_followed_by_parent_163(
    discovery_commands: List[List[str]],
    isolated_env: Dict[str, str],
    tmp_path: pathlib.Path,
    source: str,
) -> None:
    inner = tmp_path / "deep" / "inner"
    inner.mkdir(parents=True)
    (tmp_path / "link").symlink_to(inner, target_is_directory=True)
    deep = write_version_launcher(inner.parent / "conda", "conda 20.1.0")
    local = write_version_launcher(tmp_path / "conda", "conda 25.1.0")
    parent = pathlib.Path("link") / ".."
    env = {**isolated_env, "PATH": "", source: str(parent)}
    python, go = discovery_commands
    check_conda_discovery(
        python, tmp_path, env, (tmp_path / parent / "conda", "20.1.0"), [deep]
    )
    check_conda_discovery(go, tmp_path, env, (local, "25.1.0"), [local])


def build_native_conda(exe: pathlib.Path) -> None:
    compiler = shutil.which("go")
    if compiler is None:
        pytest.fail("Go is required to build conda.exe for the Windows PATH test")
    env = os.environ.copy()
    for name in ("GOOS", "GOARCH", "GOFLAGS"):
        env.pop(name, None)
    env["GOENV"] = "off"
    source = pathlib.Path(__file__).parent / "testdata" / "condaversion.go"
    subprocess.run(
        [compiler, "build", "-o", str(exe), str(source)], env=env, check=True
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows uses PATHEXT")
def test_path_and_pathext_order(
    discovery_commands: List[List[str]],
    isolated_env: Dict[str, str],
    tmp_path: pathlib.Path,
) -> None:
    root = tmp_path / "café"
    batch = write_version_launcher(root / "condabin" / "conda", "conda 21.1.0")
    exe = root / "Scripts" / "conda.exe"
    exe.parent.mkdir()
    build_native_conda(exe)
    env = {
        **isolated_env,
        "PATH": os.pathsep.join([str(batch.parent), str(exe.parent)]),
    }
    python, go = discovery_commands
    check_conda_discovery(python, tmp_path, env, (exe, "25.1.0"), [exe])
    check_conda_discovery(go, tmp_path, env, (batch, "21.1.0"), [batch])


@pytest.mark.parametrize("flavor", ["micromamba", "conda_standalone"])
@pytest.mark.parametrize("as_json", [False, True], ids=["plain", "json"])
def test_default_flags(
    golang_exe: Optional[str],
    isolated_env: Dict[str, str],
    tmp_path: pathlib.Path,
    platform: str,
    flavor: str,
    as_json: bool,
) -> None:
    if golang_exe is None:
        pytest.skip("environment variable not set")
    if platform == "win32":
        pytest.skip("the fake executables in this test are POSIX shell scripts")
    data = tmp_path / "ensure-conda"
    data.mkdir()
    executable = data / flavor
    version = "2.9.0" if flavor == "micromamba" else "25.1.0"
    prefix = "" if flavor == "micromamba" else "conda "
    executable.write_text(f"#!/bin/sh\necho {prefix}{version}\n")
    executable.chmod(0o755)
    # Exercise the default search and install flags without a live download.
    result = subprocess.check_output(
        [golang_exe, *(["--json"] if as_json else [])],
        env={**isolated_env, "PATH": "", "CONDA_EXE": ""},
        encoding="utf8",
    )
    if as_json:
        assert json.loads(result) == {
            "path": str(executable),
            "flavor": flavor,
            "version": version,
        }
    else:
        assert result == str(executable)


@pytest.mark.parametrize(
    "flavor, output, version",
    [
        ("mamba", "mamba 1.5.12\nconda 24.11.3\n", "1.5.12"),
        ("mamba", "2.9.0\n", "2.9.0"),
        ("micromamba", "2.9.0\n", "2.9.0"),
        ("conda", "conda 25.1.0\n", "25.1.0"),
        ("conda_standalone", "conda 25.1.0\n", "25.1.0"),
        ("conda", "conda-wrapper 9\nconda 24.1.2\n", "24.1.2"),
        ("conda", "conda shell integration enabled\nconda 24.1.2\n", "24.1.2"),
        ("conda", "conda-wrapper 9\n", None),
        ("conda", "conda-standalone 24.1.2\n", "24.1.2"),
        ("conda_standalone", "conda_standalone 24.1.2\n", "24.1.2"),
        ("conda", "conda-standalone unknown\nconda 25.1.0\n", None),
        ("mamba", "mambaforge 9\nmamba 1.5.12\nconda 24.11.3\n", "1.5.12"),
        ("mamba", "mamba shell integration enabled\r\n2.9.0\n", "2.9.0"),
        ("micromamba", "micromamba shell integration enabled\n2.9.0\n", "2.9.0"),
        ("micromamba", "Loading profile\nmicromamba 2.9.0\n", "2.9.0"),
        ("micromamba", "v02.009.00\n", "2.9.0"),
        ("micromamba", "01!02.0RC01.post02.dev03\n", "1!2.0rc1.post2.dev3"),
        ("micromamba", "2.9alpha\n", "2.9a0"),
        ("micromamba", "2.9PREVIEW02\n", "2.9rc2"),
        ("micromamba", "2.9-rev\n", "2.9.post0"),
        ("micromamba", "2.9-03\n", "2.9.post3"),
        ("micromamba", "2.9DEV\n", "2.9.dev0"),
        ("micromamba", "2.9+Ubuntu_007-000.01abc\n", "2.9+ubuntu.7.0.01abc"),
        ("mamba", "mamba 0.5.0\nconda 4.9.0\n", None),
        ("mamba", "mamba unknown\nconda 25.1.0\n", None),
        ("mamba", "mamba unknown\nmamba 1.5.12\nconda 25.1.0\n", None),
        ("mamba", "conda 25.1.0\nmamba 1.5.12\n", "1.5.12"),
        ("micromamba", "0.1.0\n2.9.0\n", None),
        ("micromamba", "warning: something\n2.9.0\n", None),
        ("conda", "conda 4.0.0\nconda 25.1.0\n", None),
        ("conda", "conda unknown\nconda 25.1.0\n", None),
        ("micromamba", "2.9.0 \n", "2.9.0"),
        ("micromamba", "micromamba\t2.9.0\n", "2.9.0"),
        ("conda", "\n \tconda 25.1.0\t \r\n", "25.1.0"),
        ("conda", "warning\rconda 25.1.0\r", "25.1.0"),
        ("conda", "\u2003conda\u00a025.1.0\u2003", "25.1.0"),
        ("conda", "warning\u2028conda 25.1.0", "25.1.0"),
        ("conda", "\x1fconda\x1f25.1.0\x1f", "25.1.0"),
        ("micromamba", "\n \t", None),
    ],
)
@pytest.mark.parametrize("as_json", [False, True], ids=["plain", "json"])
def test_output_matches_python(
    golang_exe: Optional[str],
    isolated_env: Dict[str, str],
    tmp_path: pathlib.Path,
    platform: str,
    flavor: str,
    output: str,
    version: Optional[str],
    as_json: bool,
) -> None:
    if golang_exe is None:
        pytest.skip("environment variable not set")
    if platform == "win32":
        pytest.skip("the fake executables in this test are POSIX shell scripts")
    data = tmp_path / "ensure-conda"
    data.mkdir()
    executable = data / flavor
    executable.write_text('#!/bin/sh\nprintf "%s" "$TEST_VERSION_OUTPUT"\n')
    executable.chmod(0o755)
    flags = ["--no-install"]
    if as_json:
        flags.append("--json")
    for name in ["mamba", "micromamba", "conda", "conda_standalone"]:
        if name != flavor:
            flags.append(
                "--no-" + ("conda-exe" if name == "conda_standalone" else name)
            )
    env = {**isolated_env, "PATH": "", "CONDA_EXE": "", "TEST_VERSION_OUTPUT": output}
    go_result = subprocess.run(
        [golang_exe, *flags], capture_output=True, encoding="utf8", env=env
    )
    python_result = subprocess.run(
        [sys.executable, "-m", "ensureconda", *flags],
        capture_output=True,
        encoding="utf8",
        env=env,
    )
    assert (
        go_result.returncode
        == python_result.returncode
        == (1 if version is None else 0)
    )
    if version is None:
        assert go_result.stdout == python_result.stdout == ""
        return
    if not as_json:
        assert go_result.stdout == str(executable)
        assert python_result.stdout == str(executable) + "\n"
        return
    assert (
        json.loads(go_result.stdout)
        == json.loads(python_result.stdout)
        == {
            "path": str(executable),
            "flavor": flavor,
            "version": version,
        }
    )


@pytest.mark.parametrize("as_json", [False, True], ids=["plain", "json"])
@pytest.mark.parametrize(
    "dirname",
    [b"caf\xc3\xa9", b"\xf0\x9d\x84\x9e", b"lat\xe9", b"with:colon"],
    ids=["utf8", "non-bmp", "invalid-utf8", "path-separator"],
)
def test_default_directory_matches_python(
    golang_exe: Optional[str],
    isolated_env: Dict[str, str],
    tmp_path: pathlib.Path,
    platform: str,
    as_json: bool,
    dirname: bytes,
) -> None:
    if golang_exe is None:
        pytest.skip("environment variable not set")
    if platform != "linux":
        pytest.skip("only Linux uses XDG_DATA_HOME for the default data directory")
    data_home = tmp_path / os.fsdecode(dirname)
    data = data_home / "ensure-conda"
    data.mkdir(parents=True)
    executable = data / "micromamba"
    executable.write_text("#!/bin/sh\necho 2.9.0\n")
    executable.chmod(0o755)
    flags = ["--no-install", "--no-mamba", "--no-conda", "--no-conda-exe"]
    if as_json:
        flags.append("--json")
    env = {**isolated_env, "PATH": "", "XDG_DATA_HOME": str(data_home)}
    env.pop("ENSURECONDA_DATA_DIR", None)
    result = subprocess.run(
        [golang_exe, *flags],
        capture_output=True,
        env=env,
    )
    if as_json and dirname == b"lat\xe9":
        assert result.returncode == 1
        assert result.stdout == b""
        assert b"executable path is not valid UTF-8" in result.stderr
    else:
        assert result.returncode == 0
        if as_json:
            assert result.stdout.isascii()
            assert json.loads(result.stdout)["path"] == str(executable)
        else:
            assert result.stdout == os.fsencode(executable)

    if not as_json and dirname == b"lat\xe9":
        env.update(
            LC_ALL="en_US.UTF-8", PYTHONUTF8="0", PYTHONIOENCODING="utf-8:strict"
        )
    python_result = subprocess.run(
        [sys.executable, "-m", "ensureconda", *flags], capture_output=True, env=env
    )
    assert python_result.returncode == 0
    if as_json:
        assert json.loads(python_result.stdout)["path"] == str(executable)
        if dirname != b"lat\xe9":
            assert json.loads(result.stdout) == json.loads(python_result.stdout)
    else:
        assert python_result.stdout == result.stdout + b"\n"


@pytest.mark.parametrize("override", [False, True], ids=["cache", "CONDA_EXE"])
def test_mamba1_reports_its_bundled_conda_version(
    discovery_commands: List[List[str]],
    isolated_env: Dict[str, str],
    tmp_path: pathlib.Path,
    override: bool,
) -> None:
    data = pathlib.Path(isolated_env["ENSURECONDA_DATA_DIR"])
    path = tmp_path / "mamba" if override else data / "conda"
    launcher = write_version_launcher(path, "mamba 1.5.12\nconda 24.11.3")
    env = {**isolated_env, "PATH": "", "CONDA_EXE": str(launcher) if override else ""}
    python, go = discovery_commands
    check_conda_discovery(python, tmp_path, env, None, [launcher])
    check_conda_discovery(go, tmp_path, env, (launcher, "24.11.3"), [launcher])


def wait_for_lock(
    worker: "subprocess.Popen[str]", log: pathlib.Path, waiting: str
) -> None:
    deadline = time.monotonic() + 180
    while waiting not in (messages := log.read_text(errors="replace")):
        assert worker.poll() is None, messages
        assert time.monotonic() < deadline, f"Expected {waiting!r}\n{messages}"
        time.sleep(0.05)


@pytest.mark.parametrize(
    "flavor, first, exclude",
    [
        ("micromamba", "python", "--no-conda-exe"),
        ("conda_standalone", "go", "--no-micromamba"),
    ],
    ids=["python-installs-micromamba", "go-installs-conda-standalone"],
)
def test_python_and_go_share_one_download(
    golang_exe: Optional[str],
    isolated_env: Dict[str, str],
    tmp_path: pathlib.Path,
    platform: str,
    flavor: str,
    first: str,
    exclude: str,
) -> None:
    if golang_exe is None:
        pytest.skip("environment variable not set")
    commands = {"python": [sys.executable, "-m", "ensureconda"], "go": [golang_exe]}
    flags = ["--no-mamba", "--no-conda", exclude]
    env = {**isolated_env, "PATH": str(tmp_path / "empty-bin"), "CONDA_EXE": ""}
    data = pathlib.Path(env["ENSURECONDA_DATA_DIR"])
    data.mkdir()
    target = data / (flavor + (".exe" if platform == "win32" else ""))
    tool = flavor.replace("_", "-")

    with ExitStack() as children:
        workers = []
        # Hold the write lock so that the winner cannot publish the executable
        # before both other processes reach the download lock.
        with FileLock(str(target) + ".lock"):
            for index, language in enumerate([first, "python", "go"]):
                log = tmp_path / f"{index}-{language}.log"
                with log.open("wb") as stderr:
                    worker = children.enter_context(
                        subprocess.Popen(
                            [*commands[language], *flags],
                            cwd=tmp_path,
                            env=env,
                            stdout=subprocess.PIPE,
                            stderr=stderr,
                            encoding="utf8",
                        )
                    )
                children.callback(worker.kill)
                workers.append((language, worker, log))
                if language == "python":
                    activity = "file write" if index == 0 else "downloading"
                    waiting = f"Waiting for lock for {activity}"
                else:
                    activity = "writing" if index == 0 else "downloading"
                    waiting = f"waiting for another process to finish {activity}"
                wait_for_lock(worker, log, waiting)

        downloads: List[str] = []
        for language, worker, log in workers:
            path, _ = worker.communicate(timeout=180)
            messages = log.read_text(errors="replace")
            assert worker.returncode == 0, messages
            assert path == str(target) + ("\n" if language == "python" else "")
            downloads.extend(
                line
                for line in messages.splitlines()
                if f"{tool}: downloading https://" in line
                or (f"downloading {tool}" in line and "https://" in line)
            )
    assert len(downloads) == 1, downloads
    assert target.is_file()
    found = subprocess.check_output(
        [golang_exe, "--no-install", *flags], encoding="utf8", cwd=tmp_path, env=env
    )
    assert pathlib.Path(found) == target


@pytest.mark.parametrize(
    "args, detail",
    [
        (["conda"], 'unknown command "conda"'),
        (["--verbosity=-1"], "--verbosity"),
        (["--verbosity=4"], "--verbosity"),
        (["--mamba=true", "--no-mamba=false"], "mamba no-mamba"),
        *[
            ([f"--{tool}", f"--no-{tool}"], f"{tool} no-{tool}")
            for tool in ["mamba", "micromamba", "conda", "conda-exe"]
        ],
    ],
)
def test_invalid_arguments_report_usage(
    golang_exe: Optional[str],
    isolated_env: Dict[str, str],
    args: List[str],
    detail: str,
) -> None:
    if golang_exe is None:
        pytest.skip("environment variable not set")
    result = subprocess.run(
        [golang_exe, "--no-install", *args],
        env={**isolated_env, "PATH": ""},
        capture_output=True,
        encoding="utf8",
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.startswith("Error: ")
    assert detail in result.stderr.splitlines()[0]
    assert "Usage:" in result.stderr


def test_positional_completion_excludes_files(golang_exe: Optional[str]) -> None:
    if golang_exe is None:
        pytest.skip("environment variable not set")
    result = subprocess.check_output([golang_exe, "__complete", ""], encoding="utf8")
    assert result.splitlines() == [":4"]  # Cobra's ShellCompDirectiveNoFileComp.


@pytest.mark.parametrize("as_json", [False, True], ids=["plain", "json"])
def test_reports_nothing_found(
    golang_exe: Optional[str], isolated_env: Dict[str, str], as_json: bool
) -> None:
    if golang_exe is None:
        raise pytest.skip("environment variable not set")
    flags = ["--no-install"]
    if as_json:
        flags.append("--json")
    result = subprocess.run(
        [golang_exe, *flags],
        env={**isolated_env, "PATH": ""},
        capture_output=True,
        encoding="utf8",
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert "Could not find compatible executable" in result.stderr


def test_clis_probe_later_conda_on_path(
    golang_exe: Optional[str],
    isolated_env: Dict[str, str],
    tmp_path: pathlib.Path,
    platform: str,
) -> None:
    if golang_exe is None:
        pytest.skip("environment variable not set")
    name = "conda.CMD" if platform == "win32" else "conda"
    first, second = tmp_path / "old" / name, tmp_path / "bin" / name
    for path, version in [(first, "4.8.1"), (second, "24.1.0")]:
        path.parent.mkdir()
        if platform == "win32":
            script = f"@echo off\n>>probes.log echo {version} %*\n"
        else:
            script = f'#!/bin/sh\n>>probes.log echo {version} "$@"\n'
        path.write_text(script + f"echo conda {version}\n")
        path.chmod(0o755)

    flags = [
        "--no-install",
        "--no-mamba",
        "--no-micromamba",
        "--no-conda-exe",
        "--json",
    ]
    env = {
        **isolated_env,
        "PATH": os.pathsep.join([str(first.parent), str(second.parent)]),
        "PATHEXT": ".CMD",
    }
    probes = tmp_path / "probes.log"
    for command in [[golang_exe], [sys.executable, "-m", "ensureconda"]]:
        probes.write_text("")
        output = subprocess.check_output(
            [*command, *flags], cwd=tmp_path, env=env, encoding="utf8"
        )
        assert json.loads(output) == {
            "path": str(second),
            "flavor": "conda",
            "version": "24.1.0",
        }
        assert probes.read_text().splitlines() == [
            "4.8.1 --version",
            "24.1.0 --version",
        ]


@pytest.fixture(scope="session")
def ensureconda_go_container(
    can_i_docker: bool, docker_client: Optional[docker.client.DockerClient]
) -> Optional[docker.models.images.Image]:
    if can_i_docker and docker_client is not None:
        test_root = pathlib.Path(__file__).parent
        proj_root = test_root.parent
        image, logs = docker_client.images.build(
            path=str(proj_root),
            tag="ensureconda:test-go",
            dockerfile=str(
                (proj_root / "test" / "docker-go" / "Dockerfile").relative_to(proj_root)
            ),
            # Unlike the docker CLI, docker-py keeps a stopped container for
            # each build step unless told otherwise.
            rm=True,
            forcerm=True,
        )
        return image
    return None


@pytest.mark.parametrize(
    "environment, expected_status",
    [
        ({}, 0),
        ({"ENSURECONDA_CONDA_STANDALONE_CHANNEL": "non-existent-channel"}, 1),
        ({"ENSURECONDA_CONDA_STANDALONE_CHANNEL": "anaconda"}, 0),
        ({"ENSURECONDA_CONDA_STANDALONE_CHANNEL": "conda-forge"}, 0),
    ],
    ids=["no-environment-var", "non-existent-channel", "anaconda", "conda-forge"],
)
def test_non_existent_channel(
    can_i_docker: bool,
    docker_client: Optional[docker.client.DockerClient],
    ensureconda_go_container: docker.models.images.Image,
    environment: Dict[str, str],
    expected_status: int,
) -> None:
    if not can_i_docker or docker_client is None:
        raise pytest.skip("Docker not available")

    run_container_test(
        docker_client=docker_client,
        container=ensureconda_go_container,
        args=["--conda-exe", "--no-micromamba"],
        envvars=environment,
        expected_status=expected_status,
    )

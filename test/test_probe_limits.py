import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional, Tuple

import pytest

from ensureconda import CondaExecutable, determine_versions, ensure, identify


def conda_launcher(directory: Path, body: str) -> Path:
    script = directory / "probe.py"
    script.write_text(body)
    if sys.platform == "win32":
        launcher = directory / "conda.cmd"
        launcher.write_text(f'@echo off\n"{sys.executable}" "{script}" %*\n')
    else:
        launcher = directory / "conda"
        launcher.write_text(f'#!/bin/sh\n"{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(0o755)
    return launcher


def test_probe_reads_eof_with_input_available_to_caller(tmp_path: Path) -> None:
    launcher = conda_launcher(
        tmp_path,
        "import sys\n"
        "assert sys.argv[1:] == ['--version']\n"
        "print('conda 1' if sys.stdin.buffer.read(1) else 'conda 2')\n",
    )
    output = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import sys; from ensureconda import identify; "
            "print(identify(sys.argv[1]).version)",
            str(launcher),
        ],
        input=b"caller input\n",
    )
    assert output.strip() == b"2"


def test_nonzero_probe_preserves_text_output_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, log_messages: Callable[[], str]
) -> None:
    launcher = conda_launcher(
        tmp_path,
        "import sys\nsys.stdout.buffer.write(b'failure\\r\\n\\xff\\r')\nsys.exit(7)\n",
    )
    monkeypatch.setenv("CONDA_EXE", str(launcher))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(tmp_path / "empty"))

    with pytest.raises(subprocess.CalledProcessError) as error:
        determine_versions.determine_conda_version(launcher)
    assert error.value.returncode == 7
    assert error.value.output == "failure\n\ufffd\n"
    assert ensure(["conda"], install="never") is None
    assert log_messages() == (
        f"Skipping {launcher}: could not determine its version (`--version` exited with status 7)\n"
    )


def test_timeout_returns_while_launcher_child_holds_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(determine_versions, "_VERSION_TIMEOUT", 0.25)
    launcher = conda_launcher(
        tmp_path,
        "import time\n"
        "from pathlib import Path\n"
        "print('conda 2', flush=True)\n"
        "Path('waiting').touch()\n"
        "for _ in range(100):\n"
        "    if Path('release').exists(): break\n"
        "    time.sleep(0.05)\n"
        "Path('waiting').unlink()\n",
    )
    waiting = tmp_path / "waiting"
    communicate = subprocess.Popen.communicate

    # Start the short communication timeout once the child actually has stdout.
    def communicate_when_ready(
        process: "subprocess.Popen[bytes]",
        input: Optional[bytes] = None,
        timeout: Optional[float] = None,
    ) -> Tuple[bytes, bytes]:
        if timeout is not None:
            deadline = time.monotonic() + 15
            while not waiting.exists():
                if process.poll() is not None or time.monotonic() >= deadline:
                    pytest.fail("the launcher child did not signal readiness")
                time.sleep(0.01)
        return communicate(process, input, timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", communicate_when_ready)
    try:
        assert identify(launcher) == CondaExecutable(launcher, "conda", None)
        assert waiting.exists()
    finally:
        (tmp_path / "release").touch()

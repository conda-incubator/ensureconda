import errno
import gzip
import hashlib
import http.client
import io
import json
import os
import tarfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, Union
from unittest.mock import DEFAULT, Mock

import filelock
import pytest
import requests
from conda_package_streaming.create import conda_builder
from packaging.specifiers import SpecifierSet
from packaging.version import Version
from urllib3.response import HTTPResponse

from ensureconda import determine_versions, installer
from ensureconda.resolve import UnsupportedPlatformError


@pytest.mark.parametrize(
    "channel, expected",
    [
        ("", "conda-forge"),
        ("conda-forge", "conda-forge"),
        ("Team_42", "Team_42"),
        ("-_7_-", "-_7_-"),
        ("---", None),
        ("_", None),
        ("café", None),
        ("٢", None),
        ("bad/channel", None),
        ("a.b", None),
        ("a b", None),
    ],
)
def test_channel_name(
    channel: str, expected: Optional[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENSURECONDA_CONDA_STANDALONE_CHANNEL", channel)
    if expected is None:
        with pytest.raises(ValueError, match="Invalid channel name"):
            installer.get_channel_name()
    else:
        assert installer.get_channel_name() == expected


def test_cached_standalone_ignores_download_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ENSURECONDA_CONDA_STANDALONE_CHANNEL", "bad/channel")
    target = tmp_path / f"conda_standalone{installer.exe_suffix()}"
    target.touch()
    target.chmod(0o755)
    assert installer.install_conda_exe(probe_version=False) == target
    with pytest.raises(ValueError, match="Invalid channel name"):
        installer.install_conda_exe(force=True)


class FakeClock:
    def __init__(self) -> None:
        self.now_sec = 0.0
        self.delays_sec: List[float] = []

    def sleep(self, delay_sec: float) -> None:
        self.delays_sec.append(delay_sec)
        self.now_sec += delay_sec


@pytest.fixture
def retry_clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    clock = FakeClock()
    monkeypatch.setattr(time, "monotonic", lambda: clock.now_sec)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    return clock


def test_lock_with_feedback_preserves_body_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_messages: Callable[[], str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger="ensureconda")
    lock_path = tmp_path / "outer.lock"
    lock = filelock.FileLock(str(lock_path))
    other_lock = filelock.FileLock(str(lock_path))
    acquire = Mock(wraps=lock.acquire)
    monkeypatch.setattr(lock, "acquire", acquire)
    monkeypatch.setattr(filelock, "FileLock", lambda *args, **kwargs: lock)
    body_error = filelock.Timeout("body-lock")

    with pytest.raises(filelock.Timeout) as error:
        with installer.lock_with_feedback(lock_path, "outer lock"):
            with pytest.raises(filelock.Timeout):
                other_lock.acquire(timeout=0)
            raise body_error

    assert error.value is body_error
    acquire.assert_called_once()
    assert "Waiting for lock" not in log_messages()
    assert not lock.is_locked
    with other_lock.acquire(timeout=0):
        pass


def test_lock_with_feedback_retries_acquisition_timeouts(
    tmp_path: Path,
    retry_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger="ensureconda")
    lock_path = tmp_path / "outer.lock"
    lock = filelock.FileLock(str(lock_path))
    retry_clock.now_sec = 100.0

    def wait_before_acquiring(timeout: float) -> object:
        if acquire.call_count <= 2:
            retry_clock.sleep(timeout)
            raise filelock.Timeout(str(lock_path))
        return DEFAULT

    acquire = Mock(wraps=lock.acquire, side_effect=wait_before_acquiring)
    monkeypatch.setattr(lock, "acquire", acquire)
    monkeypatch.setattr(filelock, "FileLock", lambda *args, **kwargs: lock)

    with installer.lock_with_feedback(lock_path, "outer lock"):
        assert lock.is_locked
        assert acquire.call_count == 3

    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        (
            "WARNING",
            "Waiting for lock for outer lock to be released by another process... (5.0s)",
        ),
        (
            "WARNING",
            "Waiting for lock for outer lock to be released by another process... (10.0s)",
        ),
        ("INFO", "Lock for outer lock acquired after waiting 10.0 seconds"),
    ]
    assert not lock.is_locked


def test_copy_executable_with_bounded_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class BoundedReader(io.BytesIO):
        def read(self, size: Optional[int] = -1) -> bytes:
            assert size is not None and 0 < size <= 1024 * 1024
            return super().read(size)

    payload = b"executable content" * (256 * 1024)
    monkeypatch.setattr(installer, "site_path", lambda: tmp_path)
    with BoundedReader(payload) as source:
        executable = installer.write_executable_from_file_object(source, "executable")

    assert executable.read_bytes() == payload
    assert os.access(executable, os.X_OK)


def test_failed_write_leaves_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FailingReader(io.BytesIO):
        def read(self, size: Optional[int] = -1) -> bytes:
            if self.tell() > 0:
                raise OSError("Connection lost while copying")
            return super().read(1024)

    monkeypatch.setattr(installer, "site_path", lambda: tmp_path)
    with pytest.raises(OSError, match="Connection lost"):
        installer.write_executable_from_file_object(
            FailingReader(b"x" * 4096), "executable"
        )

    leftovers = [p.name for p in tmp_path.iterdir() if p.suffix != ".lock"]
    assert leftovers == []


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("with_metadata", [False, True])
def test_replacement_failure_preserves_cache_and_cleans_up(
    windows: bool,
    with_metadata: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "executable"
    target.write_bytes(b"old executable")
    denied = (
        PermissionError(
            errno.EACCES, "Access denied", "staged", 5 if windows else None, str(target)
        )
        if with_metadata
        else PermissionError("Access denied")
    )
    monkeypatch.setattr(installer, "is_windows", windows)
    replace = Mock(side_effect=denied)
    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(installer.ExecutableReplacementError) as error:
        with installer.new_executable(target) as executable:
            executable.write(b"new executable")

    replace.assert_called_once()
    message = f"Could not replace executable {target}: Access denied"
    if windows:
        message += "; it may be in use; close processes using it and retry"
    assert str(error.value) == message
    assert isinstance(error.value, OSError)
    assert isinstance(error.value, RuntimeError)
    assert error.value.errno == denied.errno
    assert error.value.filename == denied.filename
    assert error.value.filename2 == denied.filename2
    assert getattr(error.value, "winerror", None) == getattr(denied, "winerror", None)
    assert error.value.__cause__ is denied
    assert target.read_bytes() == b"old executable"
    assert [p.name for p in tmp_path.iterdir() if p.suffix != ".lock"] == ["executable"]


@pytest.fixture(params=[".conda", ".tar.bz2"])
def package(request: pytest.FixtureRequest, tmp_path: Path) -> Tuple[str, bytes, bytes]:
    # Incompressible data exercises many decompressor reads in the old downloader.
    payload = os.urandom(256 * 1024)
    member = tarfile.TarInfo("standalone_conda/conda.exe")
    member.size = len(payload)
    filename = "standalone-test" + request.param
    if request.param == ".conda":
        with conda_builder("standalone-test", tmp_path) as archive:
            archive.addfile(member, io.BytesIO(payload))
    else:
        with tarfile.open(tmp_path / filename, "w:bz2") as archive:
            archive.addfile(member, io.BytesIO(payload))
    return filename, (tmp_path / filename).read_bytes(), payload


def test_download_before_extracting(
    package: Tuple[str, bytes, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    filename, data, payload = package
    calls = []

    def get(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        calls.append((method, url, kwargs))
        assert "Range" not in kwargs.get("headers", {})
        response = requests.Response()
        response.status_code = 200
        response.raw = io.BytesIO(data)
        return response

    monkeypatch.setattr(requests.Session, "request", get)
    monkeypatch.setattr(installer, "site_path", lambda: tmp_path / "cache")
    url = f"https://example.invalid/{filename}?download=1"
    executable = installer.stream_conda_executable(url)

    assert executable.read_bytes() == payload
    assert executable.name == "conda_standalone" + installer.exe_suffix()
    assert os.access(executable, os.X_OK)
    assert len(calls) == 1
    assert calls[0][2]["stream"] is True
    assert calls[0][2]["timeout"] == (
        installer.CONNECT_TIMEOUT_SEC,
        installer.READ_TIMEOUT_SEC,
    )


@pytest.mark.parametrize("matches", [True, False], ids=["match", "mismatch"])
def test_download_verifies_sha256(
    matches: bool,
    package: Tuple[str, bytes, bytes],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    filename, data, payload = package
    sha256 = hashlib.sha256(data if matches else b"other archive").hexdigest()

    def get(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        response = requests.Response()
        response.status_code = 200
        response.raw = io.BytesIO(data)
        return response

    monkeypatch.setattr(requests.Session, "request", get)
    cache = tmp_path / "cache"
    monkeypatch.setattr(installer, "site_path", lambda: cache)
    url = f"https://example.invalid/{filename}"

    if matches:
        # Digests compare case-insensitively.
        executable = installer.stream_conda_executable(url, sha256.upper())
        assert executable.read_bytes() == payload
    else:
        with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
            installer.stream_conda_executable(url, sha256)
        assert not cache.exists()


def file_info(version: str, **fields: Any) -> Dict[str, Any]:
    """Return an entry like those in the Anaconda API's file listing."""
    info: Dict[str, Any] = {
        "size": 1,
        "type": "conda",
        "version": version,
        "download_url": f"//example.invalid/conda-standalone-{version}.conda",
        "attrs": {
            "subdir": "linux-64",
            "build": "h0_0",
            "build_number": 0,
            "timestamp": 0,
        },
    }
    info.update(fields)
    return info


def serve_file_listing(
    monkeypatch: pytest.MonkeyPatch, files: List[Dict[str, Any]]
) -> None:
    response = requests.Response()
    response._content = json.dumps(files).encode()
    monkeypatch.setattr(installer, "request_url_with_retry", lambda url: response)


def test_compute_candidates_reads_optional_sha256(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_file_listing(
        monkeypatch, [file_info("1.0"), file_info("2.0", sha256="ab" * 32)]
    )

    candidates = installer.compute_candidates("conda-forge", "linux-64")

    assert [candidate.sha256 for candidate in candidates] == [None, "ab" * 32]


def test_compute_candidates_without_a_build_for_the_platform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_file_listing(monkeypatch, [file_info("1.0")])

    with pytest.raises(
        installer.NotPublishedError,
        match="No conda-standalone package found for linux-s390x in channel conda-forge",
    ):
        installer.compute_candidates("conda-forge", "linux-s390x")


def test_compute_candidates_skips_broken_and_invalid_versions(
    monkeypatch: pytest.MonkeyPatch, log_messages: Callable[[], str]
) -> None:
    serve_file_listing(
        monkeypatch,
        [
            file_info("1.0", labels=["main"]),
            # conda-forge labels builds it marks as broken "broken", and
            # some of them keep "main".
            file_info("3.0", labels=["broken"]),
            file_info("2.5", labels=["main", "broken"]),
            file_info("not a version", labels=["main"]),
            # Entries without labels, or with null labels, are kept.
            file_info("2.0"),
            file_info("2.1", labels=None),
        ],
    )

    candidates = installer.compute_candidates("conda-forge", "linux-64")

    assert [candidate.version for candidate in candidates] == ["1.0", "2.0", "2.1"]
    assert "Skipping conda-standalone not a version" in log_messages()


def test_compute_candidates_skips_unusable_download_urls(
    monkeypatch: pytest.MonkeyPatch, log_messages: Callable[[], str]
) -> None:
    serve_file_listing(
        monkeypatch,
        [
            file_info("1.0", download_url="//[broken"),
            file_info("1.5", download_url="//example.invalid/conda-standalone.zip"),
            file_info("2.0"),
        ],
    )

    candidates = installer.compute_candidates("conda-forge", "linux-64")

    assert [candidate.version for candidate in candidates] == ["2.0"]
    messages = log_messages()
    assert "Skipping conda-standalone 1.0" in messages
    assert "invalid download URL" in messages


def test_conda_standalone_selects_newest_matching_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(installer, "site_path", lambda: tmp_path)
    monkeypatch.setattr(installer, "platform_subdir", lambda: "linux-64")
    packages = [
        installer.AnacondaPkg(
            0,
            installer.AnacondaPkgAttr("linux-64", "0", 0, 0),
            "conda",
            version,
            f"//example.invalid/conda-standalone-{version}-0.tar.bz2",
        )
        for version in ["24.1", "25.1"]
    ]
    monkeypatch.setattr(installer, "compute_candidates", lambda *args: packages)
    urls: List[str] = []

    def stream(url: str, sha256: Optional[str] = None, **kwargs: object) -> Path:
        urls.append(url)
        return tmp_path / "conda_standalone"

    monkeypatch.setattr(installer, "stream_conda_executable", stream)

    installer.install_conda_exe(SpecifierSet("<25"), force=True)
    assert urls == ["https://example.invalid/conda-standalone-24.1-0.tar.bz2"]
    with pytest.raises(
        installer.NoCompatibleVersionError, match="newest available is 25.1"
    ):
        installer.install_conda_exe(SpecifierSet(">=26"), force=True)
    assert len(urls) == 1


def test_micromamba_is_extracted_while_holding_the_download_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / "micromamba_install.lock"
    response = requests.Response()
    response._content = b"tarball"

    def extract(
        tarball: io.BytesIO, filename: str, dest_filename: str, **kwargs: object
    ) -> Path:
        # Another process must still be unable to take the download lock.
        with pytest.raises(filelock.Timeout):
            filelock.FileLock(str(lock_path)).acquire(timeout=0)
        return tmp_path / dest_filename

    monkeypatch.setattr(installer, "site_path", lambda: tmp_path)
    monkeypatch.setattr(installer, "request_url_with_retry", lambda url: response)
    monkeypatch.setattr(
        installer,
        "select_micromamba",
        lambda *args: (
            "https://example.invalid/micromamba.tar.bz2",
            Version("2"),
            None,
        ),
    )
    monkeypatch.setattr(installer, "extract_files_from_tar_bz2", extract)

    executable = installer.install_micromamba()

    assert executable == tmp_path / ("micromamba" + installer.exe_suffix())


@pytest.mark.parametrize(
    "install, name",
    [
        (installer.install_micromamba, "micromamba"),
        (installer.install_conda_exe, "conda_standalone"),
    ],
    ids=["micromamba", "conda-standalone"],
)
@pytest.mark.parametrize("usable", [True, False], ids=["usable", "unusable"])
def test_install_reuses_an_executable_only_if_it_is_usable(
    install: Callable[..., Path],
    name: str,
    usable: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = tmp_path / (name + installer.exe_suffix())
    existing.write_bytes(b"existing executable")
    existing.chmod(0o755)
    checked: List[Path] = []
    urls: List[str] = []

    def probe(path: Path, flavor: str, observations: object) -> Version:
        lock_name = (
            "micromamba_install.lock"
            if name == "micromamba"
            else "conda_exe_install.lock"
        )
        with pytest.raises(filelock.Timeout):
            filelock.FileLock(str(tmp_path / lock_name)).acquire(timeout=0)
        checked.append(path)
        return Version("2" if usable else "1")

    monkeypatch.setattr(determine_versions, "_probe_version", probe)

    def request(url: str, **kwargs: Any) -> requests.Response:
        urls.append(url)
        raise requests.ConnectionError("Downloads are refused")

    monkeypatch.setattr(installer, "site_path", lambda: tmp_path)
    monkeypatch.setattr(installer, "request_url_with_retry", request)

    if usable:
        assert install(Version("2")) == existing
        assert urls == []
    else:
        with pytest.raises(requests.ConnectionError):
            install(Version("2"))
        assert len(urls) == (2 if name == "micromamba" else 1)
    assert checked == [existing]


@pytest.mark.parametrize(
    "install, name",
    [
        (installer.install_micromamba, "micromamba"),
        (installer.install_conda_exe, "conda_standalone"),
    ],
    ids=["micromamba", "conda-standalone"],
)
@pytest.mark.parametrize(
    "runs, age_sec",
    [(True, 2 * 24 * 60 * 60), (False, 0)],
    ids=["old-but-runs", "new-but-fails"],
)
def test_install_reuses_an_executable_that_runs_by_default(
    install: Callable[[], Optional[Path]],
    name: str,
    runs: bool,
    age_sec: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = tmp_path / (name + installer.exe_suffix())
    existing.write_bytes(b"existing executable")
    existing.chmod(0o755)
    modified = time.time() - age_sec
    os.utime(existing, (modified, modified))
    commands: List[List[Any]] = []
    urls: List[str] = []

    def check_output(args: List[Any], **kwargs: Any) -> bytes:
        commands.append(args)
        if not runs:
            raise OSError(8, "Exec format error")
        return b"conda 2.0.0\n" if name == "conda_standalone" else b"2.0.0\n"

    def request(url: str, **kwargs: Any) -> requests.Response:
        urls.append(url)
        raise requests.ConnectionError("Downloads are refused")

    monkeypatch.setattr(installer, "site_path", lambda: tmp_path)
    monkeypatch.setattr(installer, "request_url_with_retry", request)
    monkeypatch.setattr(determine_versions, "_check_version_output", check_output)

    if runs:
        assert install() == existing
        assert urls == []
    else:
        with pytest.raises(requests.ConnectionError):
            install()
        assert len(urls) == (2 if name == "micromamba" else 1)
    assert commands == [[existing, "--version"]]


@pytest.mark.parametrize("failure", ["http", "interrupted", "timeout"])
def test_download_failure_preserves_existing_executable(
    failure: str,
    tmp_path: Path,
    retry_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = tmp_path / ("conda_standalone" + installer.exe_suffix())
    executable.write_bytes(b"existing executable")
    attempts = 0
    responses: List[requests.Response] = []
    delays_sec = retry_clock.delays_sec

    def interrupted(chunk_size: int) -> Iterator[bytes]:
        yield b"partial archive"
        raise requests.ConnectionError("Download interrupted")

    def get(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        nonlocal attempts
        attempts += 1
        if failure == "timeout":
            raise requests.Timeout("Server did not respond")
        response = requests.Response()
        response.status_code = 502 if failure == "http" else 200
        response.raw = io.BytesIO(b"partial archive")
        responses.append(response)
        if failure == "interrupted":
            monkeypatch.setattr(response, "iter_content", interrupted)
        return response

    monkeypatch.setattr(requests.Session, "request", get)
    monkeypatch.setattr(installer, "site_path", lambda: tmp_path)

    with pytest.raises(requests.RequestException):
        installer.stream_conda_executable("https://example.invalid/package.conda")

    assert executable.read_bytes() == b"existing executable"
    assert list(tmp_path.iterdir()) == [executable]
    assert attempts == 7
    assert delays_sec == [1, 2, 4, 8, 16, 32]
    for response in responses:
        assert response.raw.closed


@pytest.mark.parametrize(
    "failure", [429, 500, 502, 503, 504, "connect", "read-timeout", "interrupted"]
)
@pytest.mark.parametrize("to_file", [False, True], ids=["memory", "file"])
def test_download_retries_transient_failures(
    failure: Union[int, str],
    to_file: bool,
    retry_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = b'{"download": "complete"}'
    attempts = 0
    responses: List[requests.Response] = []
    delays_sec = retry_clock.delays_sec

    def interrupted(chunk_size: int) -> Iterator[bytes]:
        # Longer than the successful response, so seeking alone cannot discard it.
        yield b"partial contents from an unsuccessful download" * 10
        if failure == "read-timeout":
            raise requests.ReadTimeout("Read timed out")
        raise requests.exceptions.ChunkedEncodingError("Truncated response")

    def get(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1 and failure == "connect":
            raise requests.ConnectionError("Connection failed")
        response = requests.Response()
        response.status_code = (
            failure if attempts == 1 and isinstance(failure, int) else 200
        )
        response.raw = io.BytesIO(body)
        responses.append(response)
        if attempts == 1 and failure in ("read-timeout", "interrupted"):
            monkeypatch.setattr(response, "iter_content", interrupted)
        return response

    monkeypatch.setattr(requests.Session, "request", get)
    with io.BytesIO() as archive:
        response = installer.request_url_with_retry(
            "https://example.invalid/package.conda",
            destination=archive if to_file else None,
        )
        if to_file:
            assert not archive.closed
            assert archive.tell() == 0
            assert archive.read() == body
        else:
            assert response.content == body
            assert response.json() == {"download": "complete"}
    assert attempts == 2
    assert delays_sec == [1]
    if failure != "connect":
        assert responses[0].raw.closed


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("to_file", [False, True], ids=["memory", "file"])
@pytest.mark.parametrize(
    "header, expected_delays_sec, expected_sources",
    [
        (None, [1, 2], [False, False]),
        ("2", [2, 2], [True, False]),
        ("10", [10, 10], [True, True]),
        ("Wed, 21 Oct 2015 07:28:00 GMT", [30, 2], [True, False]),
        ("Wed Oct 21 07:28:00 2015", [30, 2], [True, False]),
        ("Wed, 21 Oct 2015 07:27:00 GMT", [1, 2], [False, False]),
        ("0", [1, 2], [False, False]),
        ("-1", [1, 2], [False, False]),
        ("1.5", [1, 2], [False, False]),
        ("invalid", [1, 2], [False, False]),
    ],
)
def test_download_respects_retry_after(
    status: int,
    to_file: bool,
    header: Optional[str],
    expected_delays_sec: List[float],
    expected_sources: List[bool],
    retry_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    log_messages: Callable[[], str],
) -> None:
    attempts = 0
    delays_sec = retry_clock.delays_sec
    payload = b"complete response"

    def get(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        nonlocal attempts
        attempts += 1
        response = requests.Response()
        response.status_code = status if attempts <= 2 else 200
        response.raw = io.BytesIO(payload)
        if header is not None:
            response.headers["Retry-After"] = header
        return response

    monkeypatch.setattr(requests.Session, "request", get)
    monkeypatch.setattr(
        time, "time", lambda: 1445412450.0 + retry_clock.now_sec
    )  # 2015-10-21 07:27:30 UTC
    with io.BytesIO() as archive:
        response = installer.request_url_with_retry(
            "https://example.invalid/package.conda",
            destination=archive if to_file else None,
        )
        assert (archive.read() if to_file else response.content) == payload
    assert attempts == 3
    assert delays_sec == expected_delays_sec
    lines = log_messages().splitlines()
    assert len(lines) == 2
    for line, delay_sec, from_header in zip(
        lines, expected_delays_sec, expected_sources
    ):
        suffix = f" (Retry-After from HTTP {status})" if from_header else ""
        assert line.endswith(f"retrying in {delay_sec:g}s{suffix}")


def test_exponential_backoff_fits_retry_time_budget(
    retry_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    delays_sec = retry_clock.delays_sec

    def get(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        nonlocal attempts
        attempts += 1
        response = requests.Response()
        response.status_code = 429
        response.headers["Retry-After"] = "1"
        response.raw = io.BytesIO()
        return response

    monkeypatch.setattr(requests.Session, "request", get)
    with pytest.raises(requests.HTTPError) as error:
        installer.request_url_with_retry("https://example.invalid/package.conda")
    assert error.value.response.status_code == 429
    assert attempts == 7
    assert delays_sec == [1, 2, 4, 8, 16, 32]
    assert sum(delays_sec) == 63
    assert sum(delays_sec) <= installer.RETRY_TIME_BUDGET_SEC < sum(delays_sec) + 64


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("to_file", [False, True], ids=["memory", "file"])
@pytest.mark.parametrize(
    "headers, expected_delays_sec, recover, expected_stop",
    [
        (
            ["86400"],
            [],
            False,
            "70.0s remaining, 86400s required) (Retry-After from HTTP {status})",
        ),
        (
            ["Wed, 21 Oct 2015 08:27:30 GMT"],
            [],
            False,
            "70.0s remaining, 3600s required) (Retry-After from HTTP {status})",
        ),
        (
            [None, "70"],
            [1],
            False,
            "69.0s remaining, 70s required) (Retry-After from HTTP {status})",
        ),
        (["69", "2"], [69], False, "1.0s remaining, 2s required)"),
        (["33", "34"], [33, 34], False, "3.0s remaining, 4s required)"),
        (["70"], [70], False, "0.0s remaining, 2s required)"),
        (["70"], [70], True, None),
        (["30", "40"], [30, 40], True, None),
    ],
)
def test_download_bounds_scheduled_retry_time(
    status: int,
    to_file: bool,
    headers: List[Optional[str]],
    expected_delays_sec: List[float],
    recover: bool,
    expected_stop: Optional[str],
    retry_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    log_messages: Callable[[], str],
) -> None:
    attempts = 0
    delays_sec = retry_clock.delays_sec
    responses: List[requests.Response] = []
    payload = b"complete response"

    def get(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        nonlocal attempts
        attempts += 1
        response = requests.Response()
        response.status_code = 200 if recover and attempts > len(headers) else status
        response.raw = io.BytesIO(payload)
        header = headers[attempts - 1] if attempts <= len(headers) else None
        if header is not None:
            response.headers["Retry-After"] = header
        responses.append(response)
        return response

    monkeypatch.setattr(requests.Session, "request", get)
    monkeypatch.setattr(
        time, "time", lambda: 1445412450.0 + retry_clock.now_sec
    )  # 2015-10-21 07:27:30 UTC
    with io.BytesIO() as archive:
        if recover:
            response = installer.request_url_with_retry(
                "https://example.invalid/package.conda",
                destination=archive if to_file else None,
            )
            assert (archive.read() if to_file else response.content) == payload
        else:
            with pytest.raises(requests.HTTPError) as error:
                installer.request_url_with_retry(
                    "https://example.invalid/package.conda",
                    destination=archive if to_file else None,
                )
            assert error.value.response is responses[-1]

    assert attempts == len(expected_delays_sec) + 1
    assert delays_sec == expected_delays_sec
    assert retry_clock.now_sec <= installer.RETRY_TIME_BUDGET_SEC
    assert all(
        response.raw.closed for response in responses if response.status_code != 200
    )
    lines = log_messages().splitlines()
    if not recover:
        assert expected_stop is not None
        expected_stop = expected_stop.format(status=status)
        assert lines[-1].endswith(
            f"retrying again would exceed the remaining time budget ({expected_stop}"
        )


@pytest.mark.parametrize(
    "request_duration_sec, expected_starts_sec, expected_delays_sec",
    [
        (30, [0, 31, 63], [1, 2]),
        (60, [0, 61], [1]),
        (70, [0], []),
        (120, [0], []),
    ],
)
def test_retry_budget_includes_failed_request_time(
    request_duration_sec: float,
    expected_starts_sec: List[float],
    expected_delays_sec: List[float],
    retry_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    retry_clock.now_sec = 1000.0
    started_sec = retry_clock.now_sec
    starts_sec = []
    errors = []

    def get(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        starts_sec.append(retry_clock.now_sec - started_sec)
        retry_clock.now_sec += request_duration_sec
        error = requests.ReadTimeout("Server did not respond")
        errors.append(error)
        raise error

    monkeypatch.setattr(requests.Session, "request", get)
    with pytest.raises(requests.ReadTimeout) as error:
        installer.request_url_with_retry("https://example.invalid/package.conda")

    assert error.value is errors[-1]
    assert starts_sec == expected_starts_sec
    assert retry_clock.delays_sec == expected_delays_sec
    assert all(start_sec <= installer.RETRY_TIME_BUDGET_SEC for start_sec in starts_sec)


@pytest.mark.parametrize("to_file", [False, True], ids=["memory", "file"])
@pytest.mark.parametrize("retry_first", [False, True])
def test_active_download_can_finish_after_retry_deadline(
    to_file: bool,
    retry_first: bool,
    retry_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    starts_sec = []

    def slow_body(chunk_size: int) -> Iterator[bytes]:
        retry_clock.now_sec += 45
        yield b"slow "
        retry_clock.now_sec += 45
        yield b"download"

    def get(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        starts_sec.append(retry_clock.now_sec)
        if retry_first and len(starts_sec) == 1:
            retry_clock.now_sec += 60
            raise requests.ReadTimeout("Server did not respond")
        response = requests.Response()
        response.status_code = 200
        response.raw = io.BytesIO()
        monkeypatch.setattr(response, "iter_content", slow_body)
        return response

    monkeypatch.setattr(requests.Session, "request", get)
    with io.BytesIO() as archive:
        response = installer.request_url_with_retry(
            "https://example.invalid/package.conda",
            destination=archive if to_file else None,
        )
        assert (archive.read() if to_file else response.content) == b"slow download"

    assert starts_sec == ([0, 61] if retry_first else [0])
    assert retry_clock.delays_sec == ([1] if retry_first else [])
    assert retry_clock.now_sec > installer.RETRY_TIME_BUDGET_SEC


@pytest.mark.parametrize("to_file", [False, True], ids=["memory", "file"])
@pytest.mark.parametrize("compressed", [False, True], ids=["plain", "gzip"])
@pytest.mark.parametrize("recover", [False, True], ids=["exhausted", "recovered"])
def test_download_retries_truncated_http_body(
    to_file: bool,
    compressed: bool,
    recover: bool,
    retry_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b'{"download": "complete"}'
    body = gzip.compress(payload) if compressed else payload
    attempts = 0
    delays_sec = retry_clock.delays_sec

    class Socket:
        def __init__(self, wire: bytes) -> None:
            self.wire = wire

        def makefile(self, *args: Any, **kwargs: Any) -> io.BytesIO:
            return io.BytesIO(self.wire)

    def get(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        nonlocal attempts
        attempts += 1
        headers = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n"
        if compressed:
            headers += "Content-Encoding: gzip\r\n"
        received = body if recover and attempts > 1 else body[:-5]
        # Parse a real HTTP response and exercise urllib3's body reader. Start
        # with the permissive urllib3 1.x default, even when testing on 2.x.
        http_response = http.client.HTTPResponse(
            Socket(headers.encode() + b"\r\n" + received)  # type: ignore[arg-type]
        )
        http_response.begin()
        response = requests.Response()
        response.status_code = 200
        response.raw = HTTPResponse(
            body=http_response,
            headers=dict(http_response.getheaders()),
            status=200,
            original_response=http_response,
            preload_content=False,
            enforce_content_length=False,
        )
        return response

    monkeypatch.setattr(requests.Session, "request", get)
    with io.BytesIO() as archive:
        if recover:
            response = installer.request_url_with_retry(
                "https://example.invalid/package.conda",
                destination=archive if to_file else None,
            )
            assert (archive.read() if to_file else response.content) == payload
            assert attempts == 2
            assert delays_sec == [1]
        else:
            with pytest.raises(requests.exceptions.ChunkedEncodingError):
                installer.request_url_with_retry(
                    "https://example.invalid/package.conda",
                    destination=archive if to_file else None,
                )
            assert attempts == 7
            assert delays_sec == [1, 2, 4, 8, 16, 32]


@pytest.mark.parametrize("status", [401, 403, 404])
@pytest.mark.parametrize("to_file", [False, True], ids=["memory", "file"])
def test_download_does_not_retry_permanent_http_errors(
    status: int, to_file: bool, retry_clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = 0
    delays_sec = retry_clock.delays_sec

    def get(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        nonlocal attempts
        attempts += 1
        response = requests.Response()
        response.status_code = status
        response.headers["Retry-After"] = "120"
        response.raw = io.BytesIO()
        return response

    monkeypatch.setattr(requests.Session, "request", get)
    with io.BytesIO() as archive, pytest.raises(requests.HTTPError) as error:
        installer.request_url_with_retry(
            "https://example.invalid/package.conda",
            destination=archive if to_file else None,
        )
    assert error.value.response.status_code == status
    assert attempts == 1
    assert not delays_sec


@pytest.mark.parametrize("failure", ["stall", 503, 404])
def test_download_logs_each_failure_with_details(
    failure: Union[str, int],
    retry_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    log_messages: Callable[[], str],
) -> None:
    url = "https://example.invalid/package.conda"
    attempts = 0
    delays_sec = retry_clock.delays_sec

    def get(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        nonlocal attempts
        attempts += 1
        if isinstance(failure, int):
            response = requests.Response()
            response.status_code = failure
            response.reason = "Service Unavailable" if failure == 503 else "Not Found"
            response.url = url
            response.raise_for_status()
        # Requests wraps a timeout during body reads in ConnectionError.
        raise requests.ConnectionError("Read timed out.")

    monkeypatch.setattr(requests.Session, "request", get)
    monkeypatch.setattr(installer, "RETRY_TIME_BUDGET_SEC", 1)
    with pytest.raises(requests.RequestException) as error:
        installer.request_url_with_retry(url)

    lines = log_messages().splitlines()
    retryable = failure != 404
    assert attempts == len(lines) == (2 if retryable else 1)
    assert delays_sec == ([1] if retryable else [])
    for attempt, line in enumerate(lines, start=1):
        assert f"attempt {attempt};" in line
        assert url in line
        assert type(error.value).__name__ in line
        assert str(error.value) in line
    if retryable:
        assert "retrying in 1s" in lines[0]
        assert "retrying again would exceed the remaining time budget" in lines[-1]
    else:
        assert "not retrying" in lines[-1]


def test_download_does_not_retry_disk_errors(
    retry_clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    class UnwritableArchive(io.BytesIO):
        def write(self, data: Any) -> int:
            raise OSError("Disk full")

    attempts = 0
    delays_sec = retry_clock.delays_sec

    def get(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        nonlocal attempts
        attempts += 1
        response = requests.Response()
        response.status_code = 200
        response.raw = io.BytesIO(b"archive contents")
        return response

    monkeypatch.setattr(requests.Session, "request", get)
    with UnwritableArchive() as archive, pytest.raises(OSError, match="Disk full"):
        installer.request_url_with_retry(
            "https://example.invalid/package.conda", destination=archive
        )
    assert attempts == 1
    assert not delays_sec


@pytest.mark.parametrize(
    "install", [installer.install_micromamba, installer.install_conda_exe]
)
def test_unsupported_platform_creates_nothing(
    install: Callable[[], Optional[Path]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unsupported() -> str:
        raise UnsupportedPlatformError("Unsupported platform 'freebsd14' (amd64)")

    data_dir = tmp_path / "ensure-conda"
    monkeypatch.setattr(installer, "site_path", lambda: data_dir)
    monkeypatch.setattr(installer, "platform_subdir", unsupported)

    with pytest.raises(UnsupportedPlatformError):
        install()

    assert not data_dir.exists()


def test_missing_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:bz2"):
        pass
    response = requests.Response()
    response.status_code = 200
    response.raw = io.BytesIO(archive.getvalue())

    def get(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        return response

    monkeypatch.setattr(requests.Session, "request", get)
    monkeypatch.setattr(installer, "site_path", lambda: tmp_path)
    with pytest.raises(RuntimeError, match="Could not find conda.exe"):
        installer.stream_conda_executable("https://example.invalid/package.tar.bz2")
    assert not list(tmp_path.iterdir())


def request_micromamba(
    subdir: str, status: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Install micromamba for subdir from a server that answers with status."""

    def get(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        response = requests.Response()
        response.url = url
        response.raw = io.BytesIO()
        if url.endswith("/files") and subdir == "linux-s390x":
            response.status_code = 200
            response._content = b"[]"
            return response
        response.status_code = status
        return response

    monkeypatch.setattr(requests.Session, "request", get)
    monkeypatch.setattr(installer, "site_path", lambda: tmp_path)
    monkeypatch.setattr(installer, "platform_subdir", lambda: subdir)
    installer.install_micromamba()


@pytest.mark.parametrize("latest_status", [403, 404])
def test_micromamba_not_published_for_the_platform(
    latest_status: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(
        installer.NotPublishedError, match="micromamba is not published for linux-s390x"
    ) as error:
        request_micromamba("linux-s390x", latest_status, tmp_path, monkeypatch)

    assert error.value.__cause__ is None


@pytest.mark.parametrize("status", [403, 404])
def test_micromamba_metadata_failures_remain_http_errors(
    status: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(requests.HTTPError) as error:
        request_micromamba("linux-64", status, tmp_path, monkeypatch)

    assert error.value.response.status_code == status
    assert error.value.response.url.endswith("/micromamba/files")

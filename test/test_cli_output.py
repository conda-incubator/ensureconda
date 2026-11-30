import io
import os
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from ensureconda import CondaExecutable, cli


@pytest.mark.parametrize(
    "text_only", [False, True], ids=["encoded-stdout", "text-only"]
)
def test_plain_path_output(text_only: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    path = Path("José") / "micromamba"
    monkeypatch.setattr(
        cli,
        "_ensure",
        lambda *args, **kwargs: CondaExecutable(path, "micromamba", None),
    )
    raw = io.BytesIO()
    stdout = io.StringIO() if text_only else io.TextIOWrapper(raw, encoding="cp1252")
    with redirect_stdout(stdout), pytest.raises(SystemExit) as exit_info:
        cli.ensureconda_cli(["--verbosity=0"], standalone_mode=False)
    assert exit_info.value.code == 0
    if isinstance(stdout, io.StringIO):
        assert stdout.getvalue() == f"{path}\n"
    elif os.name == "nt":
        assert raw.getvalue() == f"{path}\r\n".encode("cp1252")
    else:
        assert raw.getvalue() == os.fsencode(path) + b"\n"

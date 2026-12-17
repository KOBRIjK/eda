import runpy
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def helper():
    script = Path(__file__).resolve().parents[1] / "scripts" / "solve_captcha.py"
    if not script.is_file():  # The Compose suite lives separately from the packaged source.
        script = Path("/sources/lavka/scripts/solve_captcha.py")
    return runpy.run_path(str(script))


@pytest.mark.parametrize("redirect_on_home", [True, False])
def test_api_redirect_stops_manual_check(helper, redirect_on_home):
    ctx = Mock()
    home = ctx.request.get.return_value
    home.ok = not redirect_on_home
    home.text.return_value = ""
    response = ctx.request.post.return_value
    response.ok = False
    with pytest.raises(ValueError):
        helper["search"](ctx)
    assert ctx.request.get.call_args.kwargs["max_redirects"] == 0
    if redirect_on_home:
        home.text.assert_not_called()
        ctx.request.post.assert_not_called()
    else:
        assert ctx.request.post.call_args.kwargs["max_redirects"] == 0
        response.json.assert_not_called()


def test_help_and_missing_dependency(helper, monkeypatch, tmp_path, capsys):
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    monkeypatch.setattr(sys, "argv", ["solve_captcha.py", "--help"])
    with pytest.raises(SystemExit) as exc:
        helper["main"]()
    assert exc.value.code == 0 and "--output" in capsys.readouterr().out
    path = tmp_path / "result"
    monkeypatch.setattr(sys, "argv", ["solve_captcha.py", "--proxy", "unused", "--output", str(path)])
    assert helper["main"]() != 0 and not path.exists()
    assert "requires Playwright" in capsys.readouterr().err


def test_result_is_private_and_never_overwritten(helper, tmp_path, capsys):
    path = tmp_path / "result"
    helper["save_result"](path, "fixture-first")
    with pytest.raises(FileExistsError):
        helper["save_result"](path, "fixture-second")
    assert path.read_text() == "fixture-first"
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o077 == 0
    assert capsys.readouterr() == ("", "")

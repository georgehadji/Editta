import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from editta import cli
from tests.services.fakes import FakeUserRepo, make_account_service


def test_analyze_takes_the_api_key_from_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("EDITTA_ANTHROPIC_API_KEY", "EDITTA_OPENROUTER_API_KEY"):
        monkeypatch.setenv(name, "x")  # so teardown restores what load_dotenv sets
        monkeypatch.delenv(name)
    (tmp_path / ".env").write_text("EDITTA_ANTHROPIC_API_KEY=from-dotenv\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["editta", "analyze", "missing.docx", "-o", "r.docx"])

    with pytest.raises(SystemExit):
        cli.main()

    # Past the key check: it fails on the missing file instead.
    assert "failed to read missing.docx" in capsys.readouterr().err


def test_add_user_reports_a_role_it_did_not_apply_and_remove_user_makes_way_for_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    accounts = make_account_service(FakeUserRepo(), secret="unused")  # noqa: S106
    tenant = str(uuid4())

    async def _with_accounts(action: Callable[[Any], Awaitable[Any]]) -> Any:
        return await action(accounts)

    monkeypatch.setattr(cli, "_with_accounts", _with_accounts)

    def run(command: str, *extra: str) -> None:
        argv = ["editta", command, "--tenant", tenant, "--email", "boss@polis.gr", *extra]
        monkeypatch.setattr(sys, "argv", argv)
        cli.main()

    run("add-user", "--role", "admin")
    run("add-user", "--role", "admin")  # same role again: still fine
    with pytest.raises(SystemExit):
        run("add-user", "--role", "editor")
    assert "already exists as admin" in capsys.readouterr().err

    run("remove-user")
    run("add-user", "--role", "editor")
    assert "as editor" in capsys.readouterr().out

    run("remove-user")
    with pytest.raises(SystemExit):
        run("remove-user")
    assert "no user boss@polis.gr" in capsys.readouterr().err

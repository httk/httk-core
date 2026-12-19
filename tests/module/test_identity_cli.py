"""The core-owned ``httk setup`` and ``httk identity`` command-line wiring.

The library-level behaviour of operator identity — resolution order, literal
selectors, signing, seed handling, key permissions — lives in
``httk.core.identity`` and is covered by ``tests/module/test_operator_identity.py``.
What is covered here is only the command-line wiring: that ``httk setup`` and
``httk identity add|list|show|key|default|remove`` and the key-ring commands drive the identity store in
``identity.json`` and report it the way operators depend on.
"""

import json
from pathlib import Path

import pytest

from httk.core.cli import CLIContext, main
from httk.core.crypto import default_signature_algorithm
from httk.core.identity import (
    identity_key_paths,
    identity_public_key,
    identity_ring,
    keys_home,
    read_identity_config,
    resolve_operator_identity,
    write_identity_config,
)
from httk.core.identity_cli import identity_command, setup_command


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTK_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HTTK_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)


def _context() -> CLIContext:
    return CLIContext("httk", Path.cwd())


def _identity(*arguments: str) -> int:
    return identity_command(list(arguments), _context())


def _setup(*arguments: str) -> int:
    return setup_command(list(arguments), _context())


def test_root_help_lists_setup_and_identity() -> None:
    import httk.core  # noqa: F401, I001  # trigger command discovery

    from httk.core.register import known_cli_commands

    assert "setup" in known_cli_commands()
    assert "init" not in known_cli_commands()
    assert "identity" in known_cli_commands()


def test_root_help_prints_the_summaries(capsys: pytest.CaptureFixture[str]) -> None:
    import httk.core  # noqa: F401

    assert main(["--help"]) == 0
    printed = capsys.readouterr().out
    assert "setup" in printed and "identity" in printed
    assert "set up httk for this user" in printed
    assert "manage named operator identities" in printed


def test_setup_is_xdg_isolated_and_private_key_is_0600(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _setup("--name", "A User", "--email", "a@example.test", "--non-interactive") == 0
    (key,) = identity_ring("a")
    assert key.seed_path is not None and key.seed_path.is_file() and key.public_path.is_file()
    assert key.seed_path.stat().st_mode & 0o777 == 0o600
    stored = read_identity_config()
    assert stored["default_identity"] == "a"
    # identity.json stays as released httk writes it; the default key is named by its pointer file.
    assert stored["identities"] == {"a": {"name": "A User", "email": "a@example.test"}}
    assert (key.seed_path.parent / "identity-a.default").read_text(encoding="ascii") == key.fingerprint + "\n"
    assert "name" not in stored and "email" not in stored
    report = json.loads(capsys.readouterr().out)
    assert report == {
        "created": True,
        "default": True,
        "email": "a@example.test",
        "name": "A User",
        "public_key": report["public_key"],
        "algorithm": default_signature_algorithm(),
        "fingerprint": key.fingerprint,
        "short": "a",
    }
    assert report["public_key"].startswith(default_signature_algorithm() + ":")


def test_setup_reports_existing_identity_without_modifying_store(capsys: pytest.CaptureFixture[str]) -> None:
    assert _setup("--name", "First", "--email", "first@example.test", "--non-interactive") == 0
    capsys.readouterr()
    seed_path = resolve_operator_identity("first").seed_path
    assert seed_path is not None
    seed_before = seed_path.read_bytes()
    config_before = read_identity_config()
    assert _setup("--name", "Second", "--email", "second@example.test", "--non-interactive") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["created"] is False
    assert report["short"] == "first"
    assert read_identity_config() == config_before
    assert seed_path.read_bytes() == seed_before


def test_setup_non_interactive_refuses_a_missing_value(capsys: pytest.CaptureFixture[str]) -> None:
    assert _setup("--non-interactive") == 2
    assert "missing required value 'name'" in capsys.readouterr().err
    assert not identity_key_paths("operator")[0].exists()


def test_setup_refuses_ambiguous_identities_with_default_guidance(capsys: pytest.CaptureFixture[str]) -> None:
    write_identity_config(
        {
            "identities": {
                "alice": {"name": "Alice", "email": "alice@example.test"},
                "bob": {"name": "Bob", "email": "bob@example.test"},
            },
        }
    )
    assert _setup("--non-interactive") == 2
    assert "httk identity default" in capsys.readouterr().err


def test_identity_cli_round_trip_and_key_permissions(capsys: pytest.CaptureFixture[str]) -> None:
    assert _identity("add", "alice", "--name", "Alice", "--email", "alice@example.test", "--algorithm", "ed25519") == 0
    first = json.loads(capsys.readouterr().out)
    assert first["default"]
    assert identity_key_paths("alice")[0].stat().st_mode & 0o777 == 0o600
    assert identity_key_paths("alice")[1].exists()

    assert _identity("add", "ci_bot", "--name", "CI", "--email", "ci@example.test", "--default") == 0
    capsys.readouterr()
    assert _identity("list", "--json") == 0
    listed = json.loads(capsys.readouterr().out)
    assert [item["short"] for item in listed] == ["alice", "ci_bot"]
    assert listed[1]["default"] and listed[1]["public_key"].startswith(f"{default_signature_algorithm()}:")
    assert listed[1]["algorithm"] == default_signature_algorithm()
    stored = read_identity_config()
    configured = stored["identities"]
    assert stored["default_identity"] == "ci_bot"
    assert isinstance(configured, dict) and set(configured) == {"alice", "ci_bot"}

    assert _identity("default", "ci_bot") == 0
    capsys.readouterr()
    (ci_key,) = identity_ring("ci_bot")
    assert _identity("remove", "ci_bot") == 0
    output = capsys.readouterr().out
    assert "removed-ci_bot-" in output
    # The key files leave every ring but stay on disk.
    stem = f"removed-ci_bot-{ci_key.fingerprint.removeprefix('sha256:')[:16]}"
    assert (keys_home() / f"{stem}.seed").is_file() and (keys_home() / f"{stem}.pub").is_file()
    assert not any(path.name.startswith("identity-ci_bot") for path in keys_home().iterdir())
    assert read_identity_config()["default_identity"] == "alice"


def test_add_succeeds_without_default_in_existing_multi_identity_config(capsys: pytest.CaptureFixture[str]) -> None:
    write_identity_config(
        {
            "identities": {
                "alice": {"name": "Alice", "email": "alice@example.test"},
                "bob": {"name": "Bob", "email": "bob@example.test"},
            },
        }
    )
    assert _identity("add", "carol", "--name", "Carol", "--email", "carol@example.test") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["default"] is False
    values = read_identity_config()
    configured = values["identities"]
    assert isinstance(configured, dict)
    assert set(configured) == {"alice", "bob", "carol"}
    assert "default_identity" not in values


def test_dangling_default_is_loud_warned_and_cleared(capsys: pytest.CaptureFixture[str]) -> None:
    write_identity_config(
        {
            "identities": {"alice": {"name": "Alice", "email": "alice@example.test"}},
            "default_identity": "missing",
        }
    )
    assert _identity("list", "--json") == 0
    assert "is not a configured identity" in capsys.readouterr().err

    assert _identity("remove", "alice") == 0
    assert "default_identity" not in read_identity_config()


def test_identity_add_rejects_an_invalid_short(capsys: pytest.CaptureFixture[str]) -> None:
    assert _identity("add", "Not-valid", "--name", "N", "--email", "e@example.test") == 2
    assert "must match" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("name", "email"),
    (("Bad\nName", "bad@example.test"), ("Bad<Name", "bad@example.test"), ("Good", "bad"), ("Good", "bad > @x")),
)
def test_identity_add_rejects_unforwardable_labels(capsys: pytest.CaptureFixture[str], name: str, email: str) -> None:
    assert _identity("add", "bad", "--name", name, "--email", email) == 2
    assert "identity" in capsys.readouterr().err
    assert not identity_key_paths("bad")[0].exists()


def test_setup_reports_corrupt_identity_config_cleanly(capsys: pytest.CaptureFixture[str]) -> None:
    from httk.core.identity import identity_config_path

    path = identity_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"format": "not-httk-identity"}', encoding="utf-8")
    assert _setup("--name", "A", "--email", "a@example.test", "--non-interactive") == 2
    assert "identity configuration is not" in capsys.readouterr().err


def test_identity_remove_is_best_effort(capsys: pytest.CaptureFixture[str]) -> None:
    assert _identity("add", "a", "--name", "A", "--email", "a@example.test") == 0
    assert _identity("add", "c", "--name", "C", "--email", "c@example.test") == 0
    capsys.readouterr()
    assert _identity("remove", "a", "bogus", "c") == 1
    captured = capsys.readouterr()
    assert "identity bogus:" in captured.err
    assert "removed a" in captured.out and "removed c" in captured.out
    assert not read_identity_config().get("identities")


def test_identity_show_and_key_default_to_the_default_identity(capsys: pytest.CaptureFixture[str]) -> None:
    assert _identity("add", "alice", "--name", "Alice", "--email", "alice@example.test") == 0
    assert _identity("add", "ci_bot", "--name", "CI", "--email", "ci@example.test") == 0
    capsys.readouterr()

    assert _identity("key") == 0
    assert capsys.readouterr().out == f"{identity_public_key()}\n"
    assert _identity("key", "ci_bot") == 0
    assert capsys.readouterr().out == f"{identity_public_key(resolve_operator_identity('ci_bot').seed_path)}\n"

    assert _identity("show", "--json") == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["short"] == "alice" and shown["default"] and shown["public_key"] == identity_public_key()
    assert [key["private_key_file"] for key in shown["keys"]] == [str(resolve_operator_identity("alice").seed_path)]
    assert shown["keys"][0]["default"] and not shown["keys"][0]["verify_only"]
    assert _identity("show", "ci_bot") == 0
    printed = capsys.readouterr().out
    assert "short: ci_bot\n" in printed and "default: no\n" in printed
    assert f"algorithm: {default_signature_algorithm()}\n" in printed
    assert f"public_key: {default_signature_algorithm()}:" in printed
    assert f"  * {default_signature_algorithm()} sha256:" in printed


@pytest.mark.parametrize("subcommand", ["show", "key"])
def test_identity_show_and_key_refuse_without_a_usable_identity(
    subcommand: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _identity(subcommand) == 2
    assert "set one up with `httk setup`" in capsys.readouterr().err
    assert _identity("add", "alice", "--name", "Alice", "--email", "alice@example.test") == 0
    capsys.readouterr()
    assert _identity(subcommand, "bogus") == 2
    assert "unknown identity 'bogus'" in capsys.readouterr().err
    assert _identity(subcommand, "Alice <alice@example.test>") == 2
    assert "expected a configured identity short name" in capsys.readouterr().err


def test_identity_key_refuses_a_missing_seed(capsys: pytest.CaptureFixture[str]) -> None:
    assert _identity("add", "alice", "--name", "Alice", "--email", "alice@example.test", "--algorithm", "ed25519") == 0
    capsys.readouterr()
    identity_key_paths("alice")[0].unlink()
    assert _identity("key") == 2
    captured = capsys.readouterr()
    # The default-key pointer names the key whose seed is gone: never read as "no key", nor guessed past.
    assert captured.out == "" and "but its ring holds no key" in captured.err

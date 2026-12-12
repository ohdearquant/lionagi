# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""`li remote`: the remote's token stays its own, travels only to that remote, and a leg
runs only on a daemon that pins the head."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from lionhub.serve.cli import remote as remote_cli
from lionhub.serve.cli.remote import RemoteError, load_remote

from ._fake_run_host import HEAD, INV, TOKEN, FakeRunHost, http_handler


def test_a_remote_is_read_with_its_own_token(remotes) -> None:
    remote = load_remote("legbox")
    assert (remote.scheme, remote.host, remote.port, remote.token) == (
        "http",
        "127.0.0.1",
        1,
        TOKEN,
    )


@pytest.mark.parametrize(
    ("entry", "names"),
    [
        ({"url": "http://h:1", "token_env": "LEGBOX_TOKEN"}, "LIONAGI_REMOTE_"),
        ({"url": "http://h:1", "token_env": "LIONAGI_REMOTE_UNSET"}, "is not set"),
        ({"url": "ftp://h:1", "token_env": "LIONAGI_REMOTE_LEGBOX_TOKEN"}, "http"),
        ({"url": "http://u:p@h:1", "token_env": "LIONAGI_REMOTE_LEGBOX_TOKEN"}, "credentials"),
        ({"url": "http://h:1/api", "token_env": "LIONAGI_REMOTE_LEGBOX_TOKEN"}, "no path"),
        (
            {"url": "http://h:1", "token_env": "LIONAGI_REMOTE_LEGBOX_TOKEN", "token": "x"},
            "exactly",
        ),
    ],
)
def test_a_remote_that_could_leak_its_token_is_refused(remotes, entry: dict, names: str) -> None:
    remotes({"legbox": entry})
    with pytest.raises(RemoteError, match=names):
        load_remote("legbox")


@pytest.mark.parametrize(
    "token",
    ["value\r\nX-Injected: 1", "value\n", "tab\there", "with space", "caf\u00e9", "del\x7f"],
)
def test_a_token_outside_visible_ascii_is_refused_and_never_echoed(
    remotes, monkeypatch, capsys, token: str
) -> None:
    monkeypatch.setenv("LIONAGI_REMOTE_LEGBOX_TOKEN", token)
    with pytest.raises(RemoteError, match="visible ASCII") as refused:
        load_remote("legbox")
    assert "LIONAGI_REMOTE_LEGBOX_TOKEN" in str(refused.value)
    assert token not in str(refused.value)

    opened: list[object] = []
    monkeypatch.setattr(remote_cli.http.client, "HTTPConnection", lambda *a, **k: opened.append(a))
    monkeypatch.setattr(remote_cli.http.client, "HTTPSConnection", lambda *a, **k: opened.append(a))
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    assert remote_cli.run_remote(_run_args()) == 1
    captured = capsys.readouterr()
    assert "visible ASCII" in captured.err
    assert token not in captured.out + captured.err
    assert opened == []


@pytest.mark.parametrize("token", ["abc+/=", "A-z_0.9~!", "x" * 512])
def test_a_token_of_visible_ascii_is_read(remotes, monkeypatch, token: str) -> None:
    monkeypatch.setenv("LIONAGI_REMOTE_LEGBOX_TOKEN", token)
    assert load_remote("legbox").token == token


def test_a_remote_never_gets_this_machines_studio_token(remotes, monkeypatch) -> None:
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    with pytest.raises(RemoteError, match="same token"):
        load_remote("legbox")


@pytest.mark.parametrize(
    ("address", "inside"),
    [
        ("100.100.1.2", True),
        ("fd7a:115c:a1e0::9", True),
        ("127.0.0.1", True),
        ("::ffff:127.0.0.1", True),
        ("192.0.2.1", False),
        ("10.0.0.5", False),
        ("::ffff:192.0.2.1", False),
    ],
)
def test_only_loopback_and_tailnet_addresses_carry_a_plain_http_token(
    address: str, inside: bool
) -> None:
    assert remote_cli._is_loopback_or_tailnet(address) is inside


@pytest.fixture
def fake_host(remotes, request):
    host = FakeRunHost(statuses={INV: ["running", "completed"]})
    handler = http_handler(host)
    handler.protocol_version = getattr(request, "param", "HTTP/1.0")
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    host.port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    remotes(
        {
            "legbox": {
                "url": f"http://localhost:{server.server_port}",
                "token_env": "LIONAGI_REMOTE_LEGBOX_TOKEN",
            }
        }
    )
    yield host
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _run_args(**overrides: object) -> argparse.Namespace:
    values = {
        "remote": "legbox",
        "remote_action": "run",
        "agent": "reviewer",
        "repo": "lionagi",
        "head": HEAD,
        "poll": 0.01,
        "prompt": "review",
        "account": None,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_a_run_pins_the_head_waits_and_prints_the_result(fake_host, capsys, monkeypatch) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    assert remote_cli.run_remote(_run_args()) == 0
    assert capsys.readouterr().out == "LGTM\n"
    paths = [(method, path) for method, path, _auth, _host in fake_host.seen]
    assert paths[:2] == [("GET", "/api/launches/capabilities"), ("POST", "/api/launches/")]
    assert {auth for _m, _p, auth, _h in fake_host.seen} == {f"Bearer {TOKEN}"}
    # Connected by name, but the Host sent is the address the socket reached.
    assert {host for _m, _p, _a, host in fake_host.seen} == {f"127.0.0.1:{fake_host.port}"}
    assert TOKEN not in capsys.readouterr().err


def test_a_daemon_that_is_not_a_leg_host_gets_no_launch(fake_host, capsys, monkeypatch) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    fake_host.leg_host = False
    assert remote_cli.run_remote(_run_args()) == 1
    assert "not a leg host" in capsys.readouterr().err
    assert [p for _m, p, _a, _h in fake_host.seen] == ["/api/launches/capabilities"]


def test_a_launch_that_does_not_confirm_the_head_is_cancelled(
    fake_host, capsys, monkeypatch
) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    fake_host.echo_head = False
    assert remote_cli.run_remote(_run_args()) == 1
    assert "did not confirm head" in capsys.readouterr().err
    assert fake_host.seen[-1][:2] == ("POST", f"/api/invocations/{INV}/cancel")


def test_a_run_sends_no_account_unless_one_is_named(fake_host, monkeypatch) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    assert remote_cli.run_remote(_run_args()) == 0
    assert "action_account" not in fake_host.bodies[0]


def test_a_named_account_is_sent_and_confirmed(fake_host, capsys, monkeypatch) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    assert remote_cli.run_remote(_run_args(account="alpha")) == 0
    assert fake_host.bodies[0]["action_account"] == "alpha"
    assert capsys.readouterr().out == "LGTM\n"


def test_a_host_that_takes_no_account_gets_no_launch(fake_host, capsys, monkeypatch) -> None:
    """A host without the field would drop it and run the profile's own account."""
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    fake_host.named_account = False
    assert remote_cli.run_remote(_run_args(account="alpha")) == 1
    assert "does not take a named account" in capsys.readouterr().err
    assert [p for _m, p, _a, _h in fake_host.seen] == ["/api/launches/capabilities"]


def test_a_launch_that_does_not_confirm_the_account_is_cancelled(
    fake_host, capsys, monkeypatch
) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    fake_host.echo_account = False
    assert remote_cli.run_remote(_run_args(account="alpha")) == 1
    assert "did not confirm account" in capsys.readouterr().err
    assert fake_host.seen[-1][:2] == ("POST", f"/api/invocations/{INV}/cancel")


def test_a_failed_cancel_after_an_unconfirmed_account_says_the_leg_may_still_run(
    fake_host, capsys, monkeypatch
) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    fake_host.echo_account, fake_host.cancel_fails = False, True
    assert remote_cli.run_remote(_run_args(account="alpha")) == 1
    err = capsys.readouterr().err
    assert "did not confirm account 'alpha'" in err
    assert f"cancelling launch {INV} failed, it may still run" in err


def test_an_empty_account_is_refused_before_anything_is_sent() -> None:
    parser = argparse.ArgumentParser()
    remote_cli.add_remote_subparser(parser.add_subparsers())
    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "remote",
                "run",
                "legbox",
                "-a",
                "reviewer",
                "--repo",
                "lionagi",
                "--head",
                HEAD,
                "--account",
                "",
                "review",
            ]
        )
    args = parser.parse_args(
        [
            "remote",
            "run",
            "legbox",
            "-a",
            "reviewer",
            "--repo",
            "lionagi",
            "--head",
            HEAD,
            "--account",
            "alpha",
            "review",
        ]
    )
    assert args.account == "alpha"


def _input_file(tmp_path: Path, data: bytes = b"input file") -> tuple[Path, str]:
    import hashlib

    path = tmp_path / "spec.md"
    path.write_bytes(data)
    return path, hashlib.sha256(data).hexdigest()


def test_an_input_is_uploaded_once_then_named_in_the_launch(
    fake_host, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    local, digest = _input_file(tmp_path)
    args = _run_args(inputs=[[str(local), "inputs/spec.md"]])

    assert remote_cli.run_remote(args) == 0
    assert fake_host.uploads == [(digest, b"input file", "application/octet-stream")]
    assert fake_host.bodies[0]["action_inputs"] == [{"path": "inputs/spec.md", "sha256": digest}]
    paths = [(m, p) for m, p, _a, _h in fake_host.seen]
    assert paths[:4] == [
        ("GET", "/api/launches/capabilities"),
        ("GET", f"/api/leg-blobs/{digest}/stat"),
        ("PUT", f"/api/leg-blobs/{digest}"),
        ("POST", "/api/launches/"),
    ]
    assert {auth for _m, _p, auth, _h in fake_host.seen} == {f"Bearer {TOKEN}"}


@pytest.mark.parametrize("fake_host", ["HTTP/1.1"], indirect=True)
def test_one_launch_shares_the_input_socket_and_closes_it_before_posting(
    fake_host, tmp_path, monkeypatch
) -> None:
    first, _ = _input_file(tmp_path)
    second = tmp_path / "other.md"
    second.write_bytes(b"other")
    inputs = [[str(first), "a"], [str(second), "b"], [str(first), "c"]]
    sockets = []
    send = remote_cli.http.client.HTTPConnection.request

    def observe(conn, method, path, **kwargs):
        if path.startswith("/api/leg-blobs/"):
            sockets.append(conn.sock)
        if method == "POST":
            assert sockets[0].fileno() == -1
        return send(conn, method, path, **kwargs)

    monkeypatch.setattr(remote_cli.http.client.HTTPConnection, "request", observe)
    assert remote_cli._launch(load_remote("legbox"), _run_args(inputs=inputs)) == INV
    assert len(sockets) == 5
    assert all(sock is sockets[0] for sock in sockets)
    assert [data for _, data, _ in fake_host.uploads] == [b"input file", b"other"]
    assert [row["path"] for row in fake_host.bodies[0]["action_inputs"]] == ["a", "b", "c"]


def test_an_upload_streams_large_files_in_64_kib_blocks(fake_host, tmp_path, monkeypatch) -> None:
    data = b"z" * (2 * 65536 + 5)
    fake_host.max_blob_bytes = len(data)
    local, digest = _input_file(tmp_path, data)
    blocks = []
    send = remote_cli.http.client.HTTPConnection.send

    def observe(conn, chunk):
        if isinstance(chunk, bytes) and chunk.startswith(b"z"):
            blocks.append(len(chunk))
        return send(conn, chunk)

    monkeypatch.setattr(remote_cli.http.client.HTTPConnection, "send", observe)
    args = _run_args(inputs=[[str(local), "input"]])
    assert remote_cli._launch(load_remote("legbox"), args) == INV
    assert fake_host.uploads == [(digest, data, "application/octet-stream")]
    assert blocks == [65536, 65536, 5]


@pytest.mark.parametrize("fake_host", ["HTTP/1.1"], indirect=True)
def test_a_failed_upload_closes_the_input_socket_without_replay_or_launch(
    fake_host, tmp_path, monkeypatch
) -> None:
    local, _ = _input_file(tmp_path)
    attempted = []
    send = remote_cli.http.client.HTTPConnection.request

    def interrupt(conn, method, path, **kwargs):
        if method == "PUT":
            attempted.append(conn.sock)
            raise ConnectionResetError("interrupted upload")
        return send(conn, method, path, **kwargs)

    monkeypatch.setattr(remote_cli.http.client.HTTPConnection, "request", interrupt)
    with pytest.raises(RemoteError, match="interrupted upload"):
        remote_cli._launch(load_remote("legbox"), _run_args(inputs=[[str(local), "input"]]))
    assert len(attempted) == 1
    assert attempted[0].fileno() == -1
    assert not fake_host.uploads and not fake_host.bodies


def test_a_closing_host_is_checked_again_before_the_upload(
    fake_host, tmp_path, monkeypatch
) -> None:
    local, _ = _input_file(tmp_path)
    # This host closes each response. Permit capabilities and the input check only.
    monkeypatch.setattr(remote_cli, "_is_loopback_or_tailnet", lambda peer: len(fake_host.seen) < 2)
    with pytest.raises(RemoteError, match="neither loopback nor a tailnet address"):
        remote_cli._launch(load_remote("legbox"), _run_args(inputs=[[str(local), "input"]]))
    assert [method for method, *_ in fake_host.seen] == ["GET", "GET"]
    assert not fake_host.uploads and not fake_host.bodies


def test_an_input_the_host_holds_is_not_sent_again(fake_host, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    local, digest = _input_file(tmp_path)
    fake_host.held = {digest}

    assert remote_cli.run_remote(_run_args(inputs=[[str(local), "spec.md"]])) == 0
    assert fake_host.uploads == []
    assert fake_host.bodies[0]["action_inputs"] == [{"path": "spec.md", "sha256": digest}]


def test_a_host_that_takes_no_inputs_gets_no_upload_and_no_launch(
    fake_host, tmp_path, capsys, monkeypatch
) -> None:
    """A host without the field would drop it and run the leg without its files."""
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    local, _digest = _input_file(tmp_path)
    fake_host.takes_inputs = False

    assert remote_cli.run_remote(_run_args(inputs=[[str(local), "spec.md"]])) == 1
    assert "does not take input files" in capsys.readouterr().err
    assert [p for _m, p, _a, _h in fake_host.seen] == ["/api/launches/capabilities"]


def test_a_launch_that_does_not_confirm_its_inputs_is_cancelled(
    fake_host, tmp_path, capsys, monkeypatch
) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    local, _digest = _input_file(tmp_path)
    fake_host.echo_inputs = False

    assert remote_cli.run_remote(_run_args(inputs=[[str(local), "spec.md"]])) == 1
    assert "did not confirm the inputs" in capsys.readouterr().err
    assert fake_host.seen[-1][:2] == ("POST", f"/api/invocations/{INV}/cancel")


def test_an_input_that_is_missing_or_too_big_is_refused_before_anything_is_sent(
    fake_host, tmp_path, capsys, monkeypatch
) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    missing = tmp_path / "absent.md"
    assert remote_cli.run_remote(_run_args(inputs=[[str(missing), "a.md"]])) == 1
    big, _digest = _input_file(tmp_path, b"x" * 1025)
    assert remote_cli.run_remote(_run_args(inputs=[[str(big), "a.md"]])) == 1
    assert "takes at most 1024" in capsys.readouterr().err
    assert fake_host.uploads == [] and fake_host.bodies == []


def test_the_input_flag_takes_a_local_file_and_its_path_in_the_tree() -> None:
    parser = argparse.ArgumentParser()
    remote_cli.add_remote_subparser(parser.add_subparsers())
    base = ["remote", "run", "legbox", "-a", "reviewer", "--repo", "lionagi", "--head", HEAD]
    args = parser.parse_args(
        [*base, "--input", "a.md", "in/a.md", "--input", "b.md", "b.md", "review"]
    )
    assert args.inputs == [["a.md", "in/a.md"], ["b.md", "b.md"]]
    assert parser.parse_args([*base, "review"]).inputs is None


def test_the_output_flag_takes_plain_relative_paths() -> None:
    parser = argparse.ArgumentParser()
    remote_cli.add_remote_subparser(parser.add_subparsers())
    base = ["remote", "run", "legbox", "-a", "reviewer", "--repo", "lionagi", "--head", HEAD]
    args = parser.parse_args(
        [*base, "--output", "out/report.md", "--output", "b.md", "--output-dir", "got", "x"]
    )
    assert (args.outputs, args.output_dir) == (["out/report.md", "b.md"], "got")
    assert parser.parse_args([*base, "x"]).outputs is None
    for bad in ("../up.md", "/etc/passwd", "a//b", "caf\u00e9"):
        with pytest.raises(SystemExit):
            parser.parse_args([*base, "--output", bad, "x"])


def _remote() -> remote_cli.Remote:
    return remote_cli.Remote("legbox", "http", "127.0.0.1", 1, "LIONAGI_REMOTE_LEGBOX_TOKEN", TOKEN)


def test_a_downloaded_output_is_kept_only_if_it_is_the_blob_named(tmp_path: Path) -> None:
    data = b"findings"
    digest = hashlib.sha256(data).hexdigest()
    good = tmp_path / "good.md"
    remote_cli._receive(_remote(), io.BytesIO(data), good, digest, len(data))
    assert good.read_bytes() == data

    for body in (b"tampered", data + b" and more", data[:3]):
        bad = tmp_path / "bad.md"
        with pytest.raises(RemoteError, match="not blob"):
            remote_cli._receive(_remote(), io.BytesIO(body), bad, digest, len(data))
        assert not bad.exists()

    with pytest.raises(RemoteError, match="not overwritten"):
        remote_cli._receive(_remote(), io.BytesIO(data), good, digest, len(data))
    assert good.read_bytes() == data


def test_outputs_are_fetched_under_the_output_dir_and_each_refusal_is_named(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    data = b"findings"
    digest = hashlib.sha256(data).hexdigest()
    served = {digest: data}
    asked: list[str] = []

    def _fake_call(remote, method, path, body=None, *, upload=None, download=None):
        asked.append(path)
        dest, want, size = download
        remote_cli._receive(remote, io.BytesIO(served[want]), dest, want, size)

    monkeypatch.setattr(remote_cli, "_call", _fake_call)
    entries = [
        {"path": "out/report.md", "sha256": digest, "size": len(data)},
        {"path": "gone.md", "error": "absent"},
        {"path": "odd.md", "sha256": "not-a-digest", "size": 1},
        {"path": "extra.md", "sha256": digest, "size": len(data)},
    ]
    requested = ["out/report.md", "gone.md", "odd.md", "never.md"]

    complete = remote_cli._fetch_outputs(_remote(), entries, requested, tmp_path / "got")

    assert complete is False
    assert (tmp_path / "got" / "out" / "report.md").read_bytes() == data
    # Only the paths asked for are fetched, whatever else the record lists.
    assert asked == [f"/api/leg-blobs/{digest}"]
    assert sorted(p.name for p in (tmp_path / "got").iterdir()) == ["out"]
    err = capsys.readouterr().err
    assert "gone.md: not kept: absent" in err
    assert "odd.md: the remote's record of it is malformed" in err
    assert "never.md: not kept: the remote kept no record of it" in err


def test_outputs_are_named_confirmed_and_brought_back(
    fake_host, tmp_path, capsys, monkeypatch
) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    data = b"findings"
    digest = hashlib.sha256(data).hexdigest()
    fake_host.kept = {digest: data}
    fake_host.outputs_record = [
        {"path": "out/report.md", "sha256": digest, "size": len(data)},
        {"path": "gone.md", "error": "absent"},
    ]
    got = tmp_path / "got"

    code = remote_cli.run_remote(
        _run_args(outputs=["out/report.md", "gone.md"], output_dir=str(got))
    )

    assert code == 1
    assert fake_host.bodies[0]["action_outputs"] == ["out/report.md", "gone.md"]
    assert (got / "out" / "report.md").read_bytes() == data
    assert "gone.md: not kept: absent" in capsys.readouterr().err


def test_a_host_that_keeps_no_outputs_gets_no_launch(fake_host, capsys, monkeypatch) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    fake_host.takes_outputs = False
    assert remote_cli.run_remote(_run_args(outputs=["out.md"])) == 1
    assert "does not keep output files" in capsys.readouterr().err
    assert fake_host.bodies == []


def test_a_launch_that_does_not_confirm_the_outputs_is_cancelled(
    fake_host, capsys, monkeypatch
) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    fake_host.echo_outputs = False
    assert remote_cli.run_remote(_run_args(outputs=["out.md"])) == 1
    assert "did not confirm the outputs" in capsys.readouterr().err
    assert fake_host.seen[-1][:2] == ("POST", f"/api/invocations/{INV}/cancel")


def test_a_redirect_is_not_followed(fake_host, capsys, monkeypatch) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    fake_host.redirect = True
    assert remote_cli.run_remote(_run_args()) == 1
    assert "redirect" in capsys.readouterr().err
    assert len(fake_host.seen) == 1


def test_an_interrupted_wait_cancels_the_remote_leg(fake_host, capsys, monkeypatch) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)

    def _interrupt(remote, inv_id, poll):
        raise KeyboardInterrupt

    monkeypatch.setattr(remote_cli, "_wait", _interrupt)
    assert remote_cli.run_remote(_run_args()) == 130
    sent = [seen[:2] for seen in fake_host.seen]
    cancel = sent.index(("POST", f"/api/invocations/{INV}/cancel"))
    # The run is read again after the cancel, until it is seen to end.
    assert sent[cancel + 1 :] and set(sent[cancel + 1 :]) == {("GET", f"/api/invocations/{INV}")}


def test_a_peer_off_the_tailnet_is_refused_before_anything_is_sent(
    fake_host, capsys, monkeypatch
) -> None:
    """The check reads the connected socket's peer; a refused peer receives no request at all."""
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    monkeypatch.setattr(remote_cli, "_is_loopback_or_tailnet", lambda address: False)
    assert remote_cli.run_remote(_run_args()) == 1
    assert "neither loopback nor a tailnet address" in capsys.readouterr().err
    assert fake_host.seen == []


def test_a_refused_token_names_its_variable_never_its_value(fake_host, capsys, monkeypatch) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    monkeypatch.setenv("LIONAGI_REMOTE_LEGBOX_TOKEN", "a-different-value")
    monkeypatch.setattr(fake_host, "answer", lambda *args, **kwargs: (401, {"detail": "no"}))
    assert remote_cli.run_remote(_run_args()) == 1
    err = capsys.readouterr().err
    assert "LIONAGI_REMOTE_LEGBOX_TOKEN" in err
    assert "a-different-value" not in err


def test_an_agent_cannot_start_a_remote_leg(fake_host, monkeypatch) -> None:
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: True)
    assert remote_cli.run_remote(_run_args()) == 1
    assert fake_host.seen == []


@pytest.mark.parametrize("head", [HEAD[:12], HEAD.upper(), "main"])
def test_only_a_full_commit_is_a_head(head: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        remote_cli._head(head)


@pytest.mark.parametrize("poll", ["0", "-1", "0.5", "nan", "inf", "-inf", "soon"])
def test_poll_refuses_a_wait_under_one_second_or_not_a_number(poll: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        remote_cli._poll_seconds(poll)


@pytest.mark.parametrize(("poll", "seconds"), [("1", 1.0), ("2.5", 2.5), ("300", 300.0)])
def test_poll_takes_a_wait_of_one_second_or_more(poll: str, seconds: float) -> None:
    assert remote_cli._poll_seconds(poll) == seconds


def _remote_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="li")
    remote_cli.add_remote_subparser(parser.add_subparsers(dest="command"))
    return parser


def test_li_remote_run_stops_at_a_poll_of_zero_before_reaching_a_remote(capsys) -> None:
    argv = ["remote", "run", "legbox", "-a", "impl", "--repo", "r", "--head", HEAD]
    with pytest.raises(SystemExit) as exc:
        _remote_parser().parse_args([*argv, "--poll", "0", "do it"])
    assert exc.value.code == 2
    assert "--poll must be at least 1 second" in capsys.readouterr().err
    assert _remote_parser().parse_args([*argv, "do it"]).poll == 5.0


def test_only_li_remote_opens_a_raw_http_connection() -> None:
    """A raw connection bypasses the Studio request factory's origin check; the one module that
    opens one checks the peer itself before writing its token."""
    import ast

    from lionhub.serve.cli import studio_client

    src = Path(studio_client.__file__).resolve().parents[3]
    users = []
    for path in sorted(src.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {
            node.attr if isinstance(node, ast.Attribute) else node.id
            for node in ast.walk(tree)
            if isinstance(node, (ast.Attribute, ast.Name))
        }
        if names & {"HTTPConnection", "HTTPSConnection"}:
            users.append(path.relative_to(src).as_posix())
    assert users == ["lionhub/serve/cli/remote.py"]

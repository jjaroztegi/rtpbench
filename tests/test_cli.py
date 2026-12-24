import shutil
import struct
import subprocess
import wave
from pathlib import Path

import pytest

from rtpbench import bench, cases, cli
from rtpbench.bench import PROFILES, TARGETS


def test_no_arguments_list_the_commands_and_help_the_valid_names(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as e:
        cli.main([])
    assert e.value.code == 2
    listing = capsys.readouterr().out
    for command in ("calibrate", "cases", "target", "report", "check", "analyze", "index"):
        assert f"    {command} " in listing
    assert "    agent " not in listing  # run inside containers, not by hand

    with pytest.raises(SystemExit):
        cli.main(["target", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    for name in [*PROFILES, *cases.CASES, *TARGETS]:
        assert f" {name}," in text or f" {name} " in text


@pytest.mark.parametrize(
    ("argv", "error"),
    [
        (["sip:agent@203.0.113.7", "--mock"], "--mock, --tls"),
        (["sips:agent@203.0.113.7", "--carrier"], "not TLS or SRTP"),
        (["sip:agent@203.0.113.7", "--carrier", "--network", "n"], "not with --network"),
        (["sip:agent:secret@203.0.113.7"], "password"),
        (["sip:agent@127.0.0.1"], "own address"),
        (["sip:agent@203.0.113.7", "--advertise", "40000"], "HOST:PORT"),
        (["sip:agent@203.0.113.7", "--advertise", "198.51.100.1:65530"], "PORT 1-65528"),
        (["livekit", "--network", "n"], "with a URI only"),
        (["livekit", "--only", "latency,hello"], "hello: no such case"),
        (["sip:agent@203.0.113.7", "--only", "late-offer"], "only with --carrier"),
        (["livekit", "--carrier", "--only", "codec-pcmu"], "not with --carrier"),
        (["sip:agent@203.0.113.7;transport=tcp", "--only", "bye-lost"], "not over TCP"),
        (["sip:agent@203.0.113.7;transport=tcp", "--only", "large-invite"], "switch from UDP"),
    ],
)
def test_target_refuses(argv: list[str], error: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["target", *argv])
    assert error in capsys.readouterr().err


def test_engine_settings_are_recorded_as_compose_resolves_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AVA_EGRESS_PACER", "")  # ${AVA_EGRESS_PACER:-true}: the default
    monkeypatch.setenv("OPENAI_REASONING_EFFORT", "")  # ${OPENAI_REASONING_EFFORT-low}: empty
    assert bench._engine(TARGETS["ava"][1])["AVA_EGRESS_PACER"] == "true"
    assert bench._engine(TARGETS["aivc"][1])["OPENAI_REASONING_EFFORT"] == ""


@pytest.mark.parametrize(
    ("result", "says"),
    [
        (FileNotFoundError(), "no docker command"),
        (subprocess.TimeoutExpired([], 30), "answered in 30 s"),
        (
            (1, "The command 'docker' could not be found in this WSL 2 distro.", ""),
            "WSL integration",
        ),
        ((1, "", "Cannot connect to the Docker daemon. Is it running?"), "Cannot connect"),
        ((0, "27.5.1", ""), "the server is 27.5.1"),
        ((0, "29.9.1", ""), None),
    ],
)
def test_docker_preflight_names_the_cause(
    result: Exception | tuple[int, str, str], says: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(*a: object, **k: object) -> subprocess.CompletedProcess[str]:
        if isinstance(result, Exception):
            raise result
        code, out, err = result
        return subprocess.CompletedProcess([], code, out + "\n", err)

    monkeypatch.setattr(subprocess, "run", run)
    if says is None:
        bench.docker()
        return
    with pytest.raises(SystemExit) as e:
        bench.docker()
    assert says in str(e.value)


@pytest.mark.parametrize(
    ("code", "out", "says"),
    [
        (1, "network myagent_default not found", "not a Docker network"),
        (1, "Cannot connect to the Docker daemon", "Cannot connect to the Docker daemon"),
        (0, "{}\n", "drops packets routed into it"),
        (0, "null\n", "drops packets routed into it"),
        (0, '{"com.docker.network.bridge.gateway_mode_ipv4":"nat"}\n', "'nat'"),
        (0, '{"com.docker.network.bridge.gateway_mode_ipv4":"routed"}\n', None),
        (0, '{"com.docker.network.bridge.gateway_mode_ipv4":"nat-unprotected"}\n', None),
    ],
)
def test_network_preflight_names_the_gateway_mode(
    code: int, out: str, says: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(*a: object, **k: object) -> subprocess.CompletedProcess[str]:
        # a failed inspect says why on stderr
        return subprocess.CompletedProcess([], code, *((out, "") if code == 0 else ("", out)))

    monkeypatch.setattr(subprocess, "run", run)
    problem = bench.network_problem("myagent_default")
    if says is None:
        assert problem is None
    else:
        assert problem is not None
        assert says in problem
        assert "myagent_default" in problem


def test_target_lists_every_unusable_line_before_it_starts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shutil.copy(bench.LINES / "turn-00.wav", tmp_path)
    (tmp_path / "prompt.wav").write_text("not audio")
    (tmp_path / "prompt-00.wav").mkdir()
    with wave.open(str(tmp_path / "turn-01.wav"), "wb") as w:
        w.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        w.writeframes(bytes(16000))  # silence
    only = "greeting,refer,latency,barge-in"
    with pytest.raises(SystemExit):
        cli.main(["target", "sip:agent@203.0.113.7", "--lines", str(tmp_path), "--only", only])
    err = capsys.readouterr().err
    for problem in (
        "prompt.wav: not 8 kHz mono 16-bit PCM",
        "no transfer.wav",
        "turn-01.wav: no speech",
        "prompt-00.wav: Is a directory",
        "no interrupt-*.wav",
    ):
        assert f"\n  {problem}" in err
    assert "turn-00.wav" not in err


def test_conditions_record_tls_to_a_transfer_proxy_alone(tmp_path: Path) -> None:
    """A plain sip: target with a sips: proxy: the call's TLS stays false, the proxy's is
    recorded, and so is the CA the caller trusted for it."""
    (tmp_path / "ca.pem").write_text("test CA")
    conds = bench.conditions(lambda cmd: "", 1, None, None, proxy_tls=tmp_path)
    assert conds["tls"] is False
    assert conds["proxy_tls"] is True
    assert conds["tls_trust"].startswith("ca sha256:")
    plain = bench.conditions(lambda cmd: "", 1)
    assert "proxy_tls" not in plain
    assert "tls_trust" not in plain


def test_report_refuses_an_agent_pcap_it_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bench, "judge", lambda out: ("", True))
    side = tmp_path / "agent-side.pcap"
    for bad in (b"pcapng?", b"\xd4\xc3\xb2\xa1"):  # not a pcap; the magic alone, no header
        (tmp_path / "bad.pcap").write_bytes(bad)
        with pytest.raises(SystemExit) as e:
            cli.main(["report", str(tmp_path), "--agent-pcap", str(tmp_path / "bad.pcap")])
        assert e.value.code == 2
        assert not side.exists()
    header = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1)
    (tmp_path / "agent.pcap").write_bytes(header)
    cli.main(["report", str(tmp_path), "--agent-pcap", str(tmp_path / "agent.pcap")])
    assert side.read_bytes() == header
    cli.main(["report", str(tmp_path), "--agent-pcap", str(side)])  # its own copy again
    assert side.read_bytes() == header


@pytest.mark.parametrize(
    ("args", "says"),
    [
        ("target ava --srtp", "with a URI or livekit"),
        ("target livekit --tls", "--tls: with a URI"),
        ("cases --only codec-change-wrap", "only with --srtp"),
        ("target livekit --carrier --srtp --only codec-change-key", "not with --carrier"),
        ("cases --outbound --only greeting", "greeting: not with --outbound"),
        ("cases --outbound --carrier", "--outbound: not with --carrier"),
        ("target aivc --outbound", "--outbound: with livekit only"),
        ("target sip:agent@192.0.2.1 --outbound", "--outbound: with livekit only"),
        ("target livekit --outbound --carrier", "--outbound: not with --carrier"),
        ("target livekit --outbound --only latency", "latency: not with --outbound"),
    ],
)
def test_srtp_where_it_cannot_be_tested_is_refused(
    args: str, says: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        cli.main(args.split())
    assert says in " ".join(capsys.readouterr().err.split())
    assert "codec-change-wrap" not in cases.names(carrier=False)
    assert "codec-change-wrap" in cases.names(carrier=False, srtp=True)
    assert cases.names(carrier=False, outbound=True) == ["codec-change", "seq-wrap"]

"""`rtpbench calibrate`: reference agent behind a netem router, one call per profile and codec."""

import hashlib
import itertools
import json
import os
import platform
import secrets
import shlex
import shutil
import subprocess
import tempfile
import textwrap
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from rtpbench import PACKAGE, ROOT, analyze, bargein, clock, speech, speechcal
from rtpbench.agent import SPEECH_DELAY_RANGE
from rtpbench.sip import TLS_PORT
from rtpbench.tls import certificates

if TYPE_CHECKING:  # the CLI's help imports this module for its names; keep that import light
    from rtpbench.progress import Progress

LINES = ROOT / "corpus" / "lines" / "en"  # the caller's lines against a target
# compose targets, targets/<name>/compose.yaml: the SIP user to dial, and the variables that set
# its AI engine with their defaults (of a URL only its domain and query go into the conditions)
TARGETS = {
    "aivc": (
        "openai",
        {
            "OPENAI_URL": "wss://api.openai.com/v1/realtime?model=gpt-realtime-2.1",
            "OPENAI_REASONING_EFFORT": "low",
        },
    ),
    "livekit": (
        "agent",
        {"AZURE_OPENAI_ENDPOINT": "", "AZURE_OPENAI_DEPLOYMENT": "gpt-realtime-2.1"},
    ),
    "ava": (
        "agent",
        {
            "OPENAI_BASE_URL": "wss://api.openai.com/v1/realtime",
            "OPENAI_MODEL": "gpt-realtime-2.1",
            "AVA_EGRESS_PACER": "true",
            "AVA_TRANSPORT": "audiosocket",
        },
    ),
}
# those that take SRTP from the caller themselves, not only on its leg to the carrier
SRTP_TARGETS = {"livekit"}
# those whose agent can place the calls: the compose command that has it call a URI
OUTBOUND_TARGETS = {"livekit": ("exec", "-T", "agent-worker", "python", "agent.py", "call")}
# the same variables pointing at the mock engine (mock/compose.yaml), which takes any key
MOCK = {
    "aivc": {"OPENAI_URL": "ws://realtime:8000/v1/realtime?model=mock", "OPENAI_API_KEY": "mock"},
    "livekit": {
        "AZURE_OPENAI_ENDPOINT": "http://realtime:8000",
        "AZURE_OPENAI_API_KEY": "mock",
        "AZURE_OPENAI_DEPLOYMENT": "mock",
    },
    "ava": {
        "OPENAI_BASE_URL": "ws://realtime:8000/v1/realtime",
        "OPENAI_MODEL": "mock",
        "OPENAI_API_KEY": "mock",
    },
}


# digest credentials the caller answers challenges with (and the carrier then demands)
CREDENTIALS = ("RTPBENCH_SIP_USER", "RTPBENCH_SIP_PASSWORD")
# the names the stack's test certificate is for: the services that may serve TLS
TLS_NAMES = ["agent", "caller", "carrier", "operator", "target"]


def is_uri(name: str) -> bool:
    """`rtpbench target`'s NAME is an agent's SIP URI, not a bundled target."""
    return name.split(":", 1)[0].lower() in ("sip", "sips")


# compose takes these as ${VAR-default}, so set but empty is a value; the rest, ${VAR:-default}
EMPTY_IS_A_VALUE = {"OPENAI_REASONING_EFFORT"}


def _engine(settings: dict[str, str]) -> dict[str, str]:
    """A target's engine settings as the conditions record them, as compose resolves them: no
    account names, no keys."""
    out = {}
    for var, default in settings.items():
        value = os.environ.get(var, default)
        if not value and var not in EMPTY_IS_A_VALUE:
            value = default
        if "://" in value:
            url = urlsplit(value)
            domain = ".".join((url.hostname or "").split(".")[-3:])
            value = f"{domain}?{url.query}" if url.query else domain
        out[var] = value
    return out


# netem arguments per direction, applied to both router egress interfaces; SIP is exempt.
# delay, jitter, loss, mobile: synthetic stimuli for the calibrations (each impairment alone,
# then together). lte, lte-bad: what a mobile caller's path does, from sources:
# - lte: 1% loss, the VoLTE (QCI 1) packet loss target per radio link (3GPP TR 26.989 5.1.1.6.1),
#   in bursts of 2 (mean run in 3GPP's VoLTE delay/error profiles 7-10, EVS-7c S4-141392
#   Annex D); jitter sd 3 ms (commercial LTE in mobility, Elnashar et al., arXiv 1810.02968,
#   fig. 6); 40 ms one way (LTE uplink p99, Nielsen et al., arXiv 1909.03875, fig. 4).
# - lte-bad: 3GPP delay/error profile 8 (VoLTE logs in challenging radio conditions, EVS-7c
#   Annex D): 6.2% loss, mean run 2.1 (Gilbert p 3.2%, r 48%); delay above the floor mean 45 ms,
#   sd 26, p95 90. Delays chosen so that what netem delivers matches (measured over 5000
#   packets: mean 48, sd 23, p95 88).
# `rate` keeps packets in order, as a radio bearer delivers them (independent netem jitter of
# sd 26 ms reorders 30% of packets; the profile 8 trace 3%).
PROFILES = {
    "clean": "",
    "delay": "delay 40ms",
    "jitter": "delay 40ms 10ms distribution normal",
    "loss": "loss 3%",
    "mobile": "delay 60ms 20ms distribution normal loss 3%",
    "lte": "delay 40ms 3ms distribution normal loss gemodel 0.505% 50% rate 100mbit",
    "lte-bad": "delay 36ms 30ms distribution normal loss gemodel 3.2% 48% rate 100mbit",
}


DOCKER = 28  # the oldest Docker server the stacks run on
NO_SERVER = (
    "Is the Docker daemon running? On WSL2: is Docker Desktop running, with its WSL integration "
    "on for this distro? (With either off, `docker` may say it is not installed.)"
)


def docker() -> None:
    """Exit unless a Docker server of version DOCKER or later answers, before a run starts."""
    cmd = ["docker", "version", "--format", "{{.Server.Version}}"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        raise SystemExit(f"rtpbench needs Docker {DOCKER} or later: no docker command") from None
    except subprocess.TimeoutExpired:
        raise SystemExit(
            f"rtpbench needs Docker {DOCKER} or later, and no Docker server answered in 30 s.\n"
            + NO_SERVER
        ) from None
    version = res.stdout.strip()
    major = version.split(".")[0]
    if res.returncode or not major.isdigit():
        said = textwrap.indent((res.stdout + res.stderr).strip(), "  ")
        raise SystemExit(
            f"rtpbench needs Docker {DOCKER} or later, and no Docker server answered:\n"
            f"{said}\n{NO_SERVER}"
        )
    if int(major) < DOCKER:
        raise SystemExit(f"rtpbench needs Docker {DOCKER} or later; the server is {version}")


GATEWAY_MODE = "com.docker.network.bridge.gateway_mode_ipv4"


def network_problem(name: str) -> str | None:
    """Why the router cannot route into the Docker network `name`, if it cannot. Docker's
    default gateway mode drops routed packets addressed to a container, and every call then
    times out without a word."""
    cmd = ["docker", "network", "inspect", name, "--format", "{{json .Options}}"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return f"no answer from Docker in 30 s about network {name!r}"
    if res.returncode and "not found" in res.stderr:
        return f"{name!r} is not a Docker network on this host (docker network ls)"
    if res.returncode:
        return f"docker network inspect {name} failed: {res.stderr.strip()}"
    mode = (json.loads(res.stdout) or {}).get(GATEWAY_MODE)
    if mode in ("nat-unprotected", "routed"):
        return None
    return (
        f"network {name!r} drops packets routed into it (gateway mode {mode or 'default'!r}); "
        f"create it with `docker network create -o {GATEWAY_MODE}=nat-unprotected {name}`, or in "
        f"compose.yaml give it `driver_opts: {{ {GATEWAY_MODE}: nat-unprotected }}`"
    )


# where the stacks' images are pulled from when missing here; else they are built
REGISTRY = os.environ.get("RTPBENCH_REGISTRY", "ghcr.io/jjaroztegi")


def _image_tag() -> str:
    """`rtpbench:` and a hash of what the image holds, by the paths it holds them at: the same
    from a checkout and from an installed rtpbench."""
    files = {f"src/rtpbench/{f.name}": f for f in PACKAGE.glob("*.py")}
    corpus = ROOT / "corpus"
    files |= {f"corpus/{f.relative_to(corpus).as_posix()}": f for f in corpus.rglob("*.wav")}
    h = hashlib.sha256((ROOT / "Dockerfile").read_bytes())
    for name in sorted(files):
        h.update(name.encode() + files[name].read_bytes())
    return "rtpbench:" + h.hexdigest()[:12]


def _git(path: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)
    if res.returncode:
        raise ValueError(f"not a git checkout: {res.stderr.strip()}")
    return res.stdout


def _aside(path: Path, out: Path | None) -> Callable[[str], bool]:
    """Whether a path in the checkout `path`, as git gives it, is in the results directory
    `out`: a run writes there, so it is no part of the target."""
    try:
        rel = out.resolve().relative_to(path.resolve()).as_posix() + "/" if out else None
    except ValueError:  # not inside the checkout
        rel = None
    return lambda name: rel is not None and (name + "/").startswith(rel)


def checkout(path: Path, out: Path | None = None) -> dict[str, Any]:
    """The commit a git checkout is at, and whether it has changes on top (the results
    directory `out` aside): what a target built from it (`--source`) records."""
    commit = _git(path, "rev-parse", "HEAD").strip()
    aside = _aside(path, out)
    fields = iter(_git(path, "status", "--porcelain", "-z", "--untracked-files=all").split("\0"))
    changed = []
    for e in fields:
        if e[3:]:
            changed.append(e[3:])
        if set(e[:2]) & {"R", "C"} and (origin := next(fields, "")):  # a field of its own
            changed.append(origin)
    return {"commit": commit, "dirty": any(not aside(name) for name in changed)}


def snapshot(path: Path, out: Path | None, dest: Path) -> None:
    """Copy into `dest` what a target builds from the checkout `path`: the files git tracks and
    those it would (untracked, not ignored), as they are now; not .git, not the results
    directory `out`, not __pycache__ (which _build_hash leaves out too)."""
    aside = _aside(path, out)
    names = _git(path, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    for name in dict.fromkeys(names.split("\0")):
        src = path / name
        if not name or aside(name) or "__pycache__" in name.split("/"):
            continue
        if not (src.exists() or src.is_symlink()):  # deleted
            continue
        (dest / name).parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir() and not src.is_symlink():  # a submodule
            shutil.copytree(src, dest / name, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        else:
            shutil.copy2(src, dest / name, follow_symlinks=False)


def _build_hash(build: dict[str, Any]) -> str:
    """A hash of a compose `build` section as `config` resolves it, with each local context's
    files (all of them: the build may copy any) in place of its path, so the same from any
    checkout or installed rtpbench. A git context is its URL, which pins the commit."""
    build = dict(build)
    contexts = {"": build.pop("context", "."), **(build.pop("additional_contexts", None) or {})}
    h = hashlib.sha256(json.dumps(build, sort_keys=True).encode())
    for name, where in sorted(contexts.items()):
        root = Path(where)
        h.update(f"\0{name}\0".encode())
        if not root.is_absolute():  # a git URL
            h.update(where.encode())
            continue
        files = (f for f in root.rglob("*") if f.is_file() and "__pycache__" not in f.parts)
        for f in sorted(files):
            h.update(f"\0{f.relative_to(root).as_posix()}\0".encode() + f.read_bytes())
    return h.hexdigest()[:12]


class Stack:
    """caller | router | agent, plus a target's services when given (on the mock engine with
    `mock`), and the carrier in front of the host `carrier` names (paths in their compose files
    are relative to ROOT). With `uri`, caller | router | operator (and the
    carrier), for an agent outside the stack: the router also joins the Docker network
    `network`, and with `ports` (first-last) the host publishes that range on the router. With
    `tls`, out/tls holds a test certificate for the stack's TLS servers, and ca.pem, what the
    caller trusts: `ca`, or with no `uri` the stack's test CA; else the caller trusts the
    system's certificates. With `srtp`, the caller offers SRTP with these suites. With
    `source`, a git checkout, the target builds from a copy of its files that `down` removes
    (targets/<name>/source.yaml)."""

    def __init__(
        self,
        out: Path,
        target: str | None = None,
        carrier: str | None = None,
        mock: bool = False,
        uri: bool = False,
        network: str | None = None,
        ports: str | None = None,
        tls: bool = False,
        ca: Path | None = None,
        srtp: list[str] | None = None,
        source: Path | None = None,
    ) -> None:
        self.project = f"rtpbench-{secrets.token_hex(3)}"
        self.env = os.environ | {
            "RTPBENCH_IMAGE": f"{REGISTRY}/{_image_tag()}",
            "RTPBENCH_REGISTRY": REGISTRY,
            "RTPBENCH_SRC": PACKAGE.relative_to(ROOT).as_posix(),  # in the image's build context
            "RTPBENCH_OUT": str(out),
        }
        self.files = [ROOT / "compose.yaml"]
        self.services = ["router", "caller", "operator"] if uri else []
        self.passed: list[str] = []  # variables passed to the caller's commands, by name only
        if network:
            self.files.append(ROOT / "uri" / "network.yaml")
            self.env["RTPBENCH_NETWORK"] = network
        if ports:
            self.files.append(ROOT / "uri" / "advertise.yaml")
            self.env["RTPBENCH_PORTS"] = ports
        if target:
            self.files.append(ROOT / "targets" / target / "compose.yaml")
        if target and mock:
            self.files.append(ROOT / "mock" / "compose.yaml")
            self.env |= MOCK[target]
        self.source: Path | None = None  # the copy built from
        self.checkout: dict[str, Any] = {}  # what it was copied from, as it was then
        if target and source:
            self.files.append(ROOT / "targets" / target / "source.yaml")
            self.checkout = checkout(source, out)
            self.source = Path(tempfile.mkdtemp(prefix="rtpbench-source-"))
            snapshot(source, out, self.source)
            self.env["RTPBENCH_SOURCE"] = str(self.source)
            self.env["RTPBENCH_SOURCE_COMMIT"] = self.checkout["commit"][:7]
        if carrier:
            self.files.append(ROOT / "carrier" / "compose.yaml")
            self.env["RTPBENCH_CARRIER_NEXT"] = carrier
            if uri:
                self.services += ["carrier", "carrier-media", "carrier-sip"]
            # digest credentials: in front of a bundled agent the carrier demands them of the
            # caller; in front of one at a URI it answers the agent's challenge with them
            role = "UAC" if uri else "AUTH"
            for k in ("USER", "PASSWORD"):
                self.env[f"RTPBENCH_CARRIER_{role}_{k}"] = os.environ.get(f"RTPBENCH_SIP_{k}", "")
        self.carrier = carrier is not None
        self.built: dict[str, str] = {}  # each image the stack builds, by service: builds()
        if tls:
            where = out / "tls"
            certificates(where, TLS_NAMES)
            if carrier:  # which takes the caller's leg over TLS
                self.files.append(ROOT / "carrier" / "tls.yaml")
            if ca or not uri:
                shutil.copyfile(ca or where / "stack-ca.pem", where / "ca.pem")
            self.env["RTPBENCH_TLS"] = "/out/tls"
            self.passed.append("RTPBENCH_TLS")
        if srtp:
            self.env["RTPBENCH_SRTP"] = ",".join(srtp)
            self.passed.append("RTPBENCH_SRTP")

    def resolve(self, *services: str) -> None:
        """The caller reaches these services by name (SIP over TLS checks the name)."""
        names = ",".join(f"{s}={self.ip(s)}" for s in services)
        self.env["RTPBENCH_RESOLVE"] = names
        self.passed.append("RTPBENCH_RESOLVE")

    def compose(
        self, *args: str, check: bool = True, lines: Callable[[str], None] | None = None
    ) -> str:
        """Its output; with `lines`, its output and errors together, each line also passed to
        `lines` as it is printed."""
        files = [a for f in self.files for a in ("-f", str(f))]
        cmd = ["docker", "compose", "-p", self.project, *files, *args]
        if lines is None:
            res = subprocess.run(cmd, env=self.env, capture_output=True, text=True)
            code, out, err = res.returncode, res.stdout, res.stderr
        else:
            out = ""
            with subprocess.Popen(
                cmd, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
            ) as proc:
                for line in proc.stdout or ():
                    lines(line)
                    out += line
            code, err = proc.returncode, out
        if check and code:
            raise RuntimeError(f"{' '.join(args)} failed:\n{err}")
        return out.strip()

    def follow(self, path: Path) -> subprocess.Popen[bytes]:
        """Every service's log into `path` as it is written, until `down` stops them: read only
        at the end, a log the Docker daemon rotates (log-opts max-size) has lost its start."""
        files = [a for f in self.files for a in ("-f", str(f))]
        cmd = ["docker", "compose", "--ansi", "never", "-p", self.project, *files, "logs", "-f"]
        with path.open("wb") as f:
            return subprocess.Popen(
                [*cmd, "--no-color", "--timestamps"],
                env=self.env,
                stdout=f,
                stderr=subprocess.STDOUT,
            )

    def sh(self, service: str, cmd: str, check: bool = True) -> str:
        return self.compose("exec", "-T", service, "sh", "-c", cmd, check=check)

    def caller(self, *args: str, lines: Callable[[str], None] | None = None) -> str:
        """`rtpbench args` in the caller container."""
        # by name: their values (credentials among them) never appear in a command line
        passed = [*self.passed, *(k for k in CREDENTIALS if self.env.get(k))]
        env = [a for name in passed for a in ("-e", name)]
        cmd = ["exec", "-T", *env, "caller", "python", "-m", "rtpbench", *args]
        return self.compose(*cmd, lines=lines)

    def listening(self, *place: str) -> Callable[[str], None]:
        """For `caller`'s `lines`: when the caller listens, have the agent call it with the
        compose command `place`, the caller's URI added."""
        from rtpbench.caller import LISTENING

        def read(line: str) -> None:
            if line.startswith(LISTENING):
                self.compose(*place, line.removeprefix(LISTENING).strip())

        return read

    def builds(self) -> dict[str, str]:
        """Each image the stack builds, by service, as it pulls or builds them: rtpbench's own
        (RTPBENCH_IMAGE), and the rest with their pinned tag followed by `-` and their
        _build_hash, which the compose files take from RTPBENCH_BUILD_<SERVICE>."""
        for k in [k for k in self.env if k.startswith("RTPBENCH_BUILD_")]:
            del self.env[k]
        services = json.loads(self.compose("config", "--format", "json"))["services"]
        for name, service in services.items():
            if "build" not in service:
                continue
            image = service["image"]
            if image != self.env["RTPBENCH_IMAGE"]:
                suffix = f"-{_build_hash(service['build'])}"
                self.env[f"RTPBENCH_BUILD_{name.upper().replace('-', '_')}"] = suffix
                image += suffix
            self.built[name] = image
        return self.built

    def up(self, phase: Callable[[str], None], profiles: Sequence[str] = ()) -> None:
        """Pull or else build the images missing here and start the stack; with an impaired
        profile among `profiles`, exit before the first call if the kernel lacks what `netem`
        needs, not after the clean calls."""
        phase("pulling or building images")
        self.builds()
        self.compose("create", "--quiet-pull", *self.services)
        phase("starting the stack")
        self.compose("up", "-d", "--wait", *self.services)
        impaired = [p for p in profiles if PROFILES[p]]
        if not impaired:
            return
        probe = (
            "tc qdisc add dev lo root handle 1: prio"
            " && tc qdisc add dev lo parent 1:3 handle 30: netem delay 1ms"
            " && tc filter add dev lo parent 1: protocol ip prio 1 u32 match ip protocol 17 0xff"
            " flowid 1:1; r=$?; tc qdisc del dev lo root 2>/dev/null; exit $r"
        )
        try:
            self.sh("router", probe)
        except RuntimeError as e:
            said = str(e).partition("failed:\n")[2].strip()
            raise SystemExit(
                f"--profiles {','.join(impaired)} need the kernel's prio and netem qdiscs and u32 "
                f"filter (sch_prio, sch_netem, cls_u32), and this kernel refused: {said}\n"
                "Only the clean profile runs on this host."
            ) from None

    def down(self) -> None:
        self.compose("down", "-t", "0", "-v", "--remove-orphans", check=False)
        if self.source:
            shutil.rmtree(self.source, ignore_errors=True)
        # the test certificate's key is no use to judging; the CAs stay with the results
        (Path(self.env["RTPBENCH_OUT"]) / "tls" / "server.key").unlink(missing_ok=True)

    def ip(self, service: str) -> str:
        return self.sh("router", f"getent hosts {service}").split()[0]

    def entry(self, service: str) -> str:
        """Where the caller sends its calls for `service` (the agent, a target, the operator):
        the service, or the carrier."""
        return self.ip("carrier" if self.carrier else service)

    @contextmanager
    def tap(self, rel: str) -> Iterator[None]:
        """With a carrier: capture both of its legs into `rel`/carrier.pcap meanwhile."""
        if not self.carrier:
            yield
            return
        pcap, err = f"/out/{rel}/carrier.pcap", f"/tmp/tap-{secrets.token_hex(3)}"
        cmd = "tcpdump -i eth0 -n -U --immediate-mode -B 32768 --time-stamp-precision=nano"
        pid = self.sh("carrier", f"{cmd} -w {pcap} udp or tcp >/dev/null 2>{err} & echo $!")
        _wait_for(Path(self.env["RTPBENCH_OUT"]) / rel / "carrier.pcap", 10)
        try:
            yield
        finally:
            time.sleep(0.2)
            self.sh(
                "carrier", f"kill -INT {pid}; while kill -0 {pid} 2>/dev/null; do sleep 0.1; done"
            )
            stats = self.sh("carrier", f"cat {err}")
            if "\n0 packets dropped by kernel" not in stats:
                raise RuntimeError(f"tcpdump dropped packets on the carrier:\n{stats}")

    def dev(self, ip: str) -> str:
        """The router's interface towards `ip`."""
        return self.sh("router", f"ip -o route get {ip}").split(" dev ")[1].split()[0]

    def netem(self, args: str, peers: list[str], sip: tuple[int, ...] = (5060,)) -> None:
        """netem on the router's way to each of `peers`; SIP to or from the ports `sip` exempt."""
        for ip in peers:
            dev = self.dev(ip)
            self.sh("router", f"tc qdisc del dev {dev} root 2>/dev/null || true")
            if not args:
                continue
            prio = f"root handle 1: prio bands 3 priomap {' '.join(['2'] * 16)}"
            self.sh("router", f"tc qdisc add dev {dev} {prio}")
            self.sh("router", f"tc qdisc add dev {dev} parent 1:3 handle 30: netem {args}")
            # UDP, TCP
            for proto, way, port in itertools.product((17, 6), ("sport", "dport"), sip):
                match = (
                    f"u32 match ip protocol {proto} 0xff match ip {way} {port} 0xffff flowid 1:1"
                )
                self.sh("router", f"tc filter add dev {dev} parent 1: protocol ip prio 1 {match}")


def _wait_for(path: Path, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f"{path} did not appear")
        time.sleep(0.1)


def _host(cmd: str) -> str:
    return subprocess.run(cmd, shell=True, capture_output=True, text=True, cwd=ROOT).stdout.strip()


def _commit() -> str:
    """Counted from a release (results' wave tags would otherwise name the commit); without a
    checkout to describe (installed, or the action's copy of a commit, which has no .git), the
    version it declares: the image tag names the code."""
    if not (ROOT / ".git").exists():  # not `git describe`: it would find any repository above
        from importlib.metadata import version

        return f"v{version('rtpbench')}"
    return _host("git describe --always --dirty --match 'v[0-9]*'")


def conditions(
    sh: Callable[[str], str],
    seed: int,
    tls: Path | None = None,
    srtp: list[str] | None = None,
    proxy_tls: Path | None = None,
) -> dict[str, Any]:
    """Versions and host; `sh` runs a command in the stack (where the capture runs); `tls`, the
    results' tls/ directory when SIP goes over TLS; `srtp`, the SRTP suites offered;
    `proxy_tls`, that directory when a transfer's proxy takes TLS (sips:)."""
    where = tls or proxy_tls
    ca = where / "ca.pem" if where else None
    trust = (
        f"ca sha256:{hashlib.sha256(ca.read_bytes()).hexdigest()}"
        if ca and ca.exists()
        else "system"
    )
    governor = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
    return {
        "date": datetime.now(UTC).isoformat(timespec="seconds"),
        "commit": _commit(),
        "image": _image_tag(),  # the code the stacks ran, whatever the history
        "kernel": sh("uname -r"),
        "cpus": os.cpu_count(),  # how many, not which model: published conditions name no hardware
        "docker": _host("docker version --format '{{.Server.Version}}'"),
        "python": sh("python3 -V"),
        "tcpdump": sh("tcpdump --version 2>&1 | head -1"),
        "host": platform.platform(),
        "cpu_governor": governor.read_text().strip() if governor.exists() else "",
        "load_start": _load(),
        "seed": seed,
        "sip_auth": all(os.environ.get(k) for k in CREDENTIALS),  # whether, never what
        "tls": tls is not None,
        **({"proxy_tls": True} if proxy_tls else {}),
        **({"tls_trust": trust} if where else {}),
        "srtp": srtp,  # the suites offered; the keys are in each call's SDP
        "netem_per_direction": PROFILES,
    }


def _load() -> list[float]:
    """The host's load averages over 1, 5 and 15 minutes."""
    return [float(x) for x in Path("/proc/loadavg").read_text().split()[:3]]


def _finish(conds: dict[str, Any], steps: list[dict[str, Any]]) -> dict[str, Any]:
    """What the run saw while it ran: wall-clock steps (`clock.watch`) and the clock's rate
    between them, and the load at its end."""
    rate = round(clock.CLOCK.rate(), 1)
    return conds | {"clock_steps": steps, "clock_rate_ppm": rate, "load_end": _load()}


def calibrate(
    out: Path,
    profiles: list[str],
    turns: int | None,
    seed: int,
    codecs: list[str] | None = None,
    real: bool = False,
    replies: Path | None = None,
    barge: bool = False,
    carrier: bool = False,
    tls: bool = False,
    srtp: list[str] | None = None,
    *,
    progress: Progress,
) -> str:
    """Timing calibration; with `real` the speech-detection one (the agent replies with corpus
    clips, or the WAVs in `replies`); with `barge` the barge-in one; with `carrier` through the
    carrier; with `tls` SIP over TLS; with `srtp` SRTP. Each profile runs once per codec."""
    out.mkdir(parents=True, exist_ok=True)
    out = out.resolve()
    agent_args, clips = [], None
    if real:
        if replies:
            shutil.copytree(replies, out / "replies", dirs_exist_ok=True)
            agent_args = ["--replies", "/out/replies"]
            clips = {p.stem: speech.read_wav(p) for p in sorted((out / "replies").glob("*.wav"))}
        else:
            clips = {
                n: pcm for n, pcm in speech.clips("tts-", "human-").items() if "-long" not in n
            }
        turns = turns or len(clips)
        gap = max(map(len, clips.values())) / 8000 + SPEECH_DELAY_RANGE[1] + 1.0
        agent_args += ["--speech"]
    if barge:
        agent_args = ["--barge-in"]
    turns = turns or (60 if barge else 20)
    runs = [(p, c) for p in profiles for c in codecs or [""]]
    names = {(p, c): f"{p}-{c}" if c else p for p, c in runs}
    progress.plan(len(runs))
    stack = Stack(out, carrier="agent" if carrier else None, tls=tls, srtp=srtp)
    try:
        stack.up(progress.phase, profiles)
        caller_ip, agent_ip = stack.ip("caller"), stack.entry("agent")
        uri, sip, agent_args = _reference(stack, agent_ip, tls, agent_args)
        conds = conditions(partial(stack.sh, "router"), seed, out / "tls" if tls else None, srtp)
        conds |= {"turns_per_profile": turns}
        conds |= {"codecs": codecs, "speech": real, "barge": barge, "carrier": carrier}
        if replies:
            conds["replies"] = sorted(clips or {})
        conds["builds"] = stack.built
        if carrier:
            conds["images"] = stack.compose("images")
        (out / "conditions.json").write_text(json.dumps(conds, indent=1))
        with clock.watch() as steps:
            for profile, codec in runs:
                name = names[profile, codec]
                run = out / name
                run.mkdir(exist_ok=True)
                progress.unit(name)
                stack.netem(PROFILES[profile], [caller_ip, agent_ip], sip)
                args = ["--out", f"/out/{name}", "--seed", str(seed)]
                agent = ["python", "-m", "rtpbench", "agent", *args, *agent_args]
                stack.compose("exec", "-d", "agent", *agent)
                _wait_for(run / "ready", 120)
                call = ["call", uri, "--turns", str(turns), *args]
                if codec:
                    call += ["--codec", codec]
                if real:
                    call += ["--speech", "--gap", f"{gap:.1f}"]
                if barge:
                    call += ["--barge-in"]
                with stack.tap(name):
                    stack.caller(*call, lines=progress.turn)
                    _wait_for(run / "agent.json", 30)
                progress.done()
        (out / "conditions.json").write_text(json.dumps(_finish(conds, steps), indent=1))
    finally:
        if hasattr(os, "getuid"):  # tcpdump wrote as root; hand the results back
            stack.sh("caller", f"chown -R {os.getuid()}:{os.getgid()} /out", check=False)
        stack.down()
    progress.phase("analysing")
    dirs = {names[r]: [out / names[r]] for r in runs}
    if barge:
        summary = bargein.summarize(dirs)
    else:
        summary = speechcal.summarize(dirs, clips) if real else analyze.summarize(dirs)
    summary += "\n" + clock.note(clock.steps(out)) + clock.rate_note(out)
    (out / "summary.md").write_text(summary)
    return summary


def cases(
    out: Path,
    names: list[str],
    profiles: list[str],
    runs: int,
    seed: int,
    carrier: bool = False,
    tls: bool = False,
    srtp: list[str] | None = None,
    outbound: bool = False,
    *,
    progress: Progress,
) -> tuple[str, bool]:
    """Conformance cases against the reference agent: each behaviour of each case, in Docker
    behind the netem router and, with `carrier`, the carrier, `runs` times per profile, with
    `tls` over TLS, with `srtp` SRTP, with `outbound` the agent placing the calls. Repeat k uses
    seed + k - 1. Returns the summary and whether every case was proven in every repeat."""
    from rtpbench import cases as cs

    out.mkdir(parents=True, exist_ok=True)
    out = out.resolve()
    done: list[cs.Run] = []
    progress.plan(len(profiles) * sum(len(cs.CASES[n].behaviours()) for n in names) * runs)
    with clock.watch() as steps:
        stack = Stack(out, carrier="agent" if carrier else None, tls=tls, srtp=srtp)
        try:
            stack.up(progress.phase, profiles)
            caller_ip, agent_ip = stack.ip("caller"), stack.entry("agent")
            proxy = stack.entry("operator")  # the transferee's next hop for a transfer
            uri, sip, agent_args = _reference(stack, agent_ip, tls, [])
            conds = conditions(
                partial(stack.sh, "router"), seed, out / "tls" if tls else None, srtp
            )
            conds |= {"profiles": profiles, "runs": runs, "carrier": carrier}
            conds["outbound"] = outbound
            conds["builds"] = stack.built
            if carrier:
                conds["images"] = stack.compose("images")
            for profile in profiles:
                stack.netem(PROFILES[profile], [caller_ip, agent_ip], sip)
                for k in range(1, runs + 1):
                    for name in names:
                        for behaviour in cs.CASES[name].behaviours():
                            rel = f"{profile}/{k:02d}/{name}-{behaviour}"
                            (out / rel).mkdir(parents=True, exist_ok=True)
                            progress.unit(f"{profile} {name}/{behaviour}{_repeat(k, runs)}")
                            args = ["--out", f"/out/{rel}", "--seed", str(seed + k - 1)]
                            agent = ["exec", "-d", "agent", "python", "-m", "rtpbench", "agent"]
                            agent += [*args, "--case", name, "--behaviour", behaviour, *agent_args]
                            call = ["case", name, uri, "--proxy", proxy, *args]
                            place = None
                            if outbound:
                                call.append("--outbound")
                                agent += ["--srtp", ",".join(srtp)] if srtp else []
                                place = stack.listening(*agent, "--call")
                            else:
                                stack.compose(*agent)
                                _wait_for(out / rel / "ready", 120)
                            with stack.tap(rel):
                                stack.caller(*call, lines=place)
                                _wait_for(out / rel / "agent.json", 30)
                            done.append(cs.Run(profile, k, name, behaviour, rel))
                            _verdict(progress, out / rel, profile, behaviour)
        finally:
            if hasattr(os, "getuid"):  # tcpdump wrote as root; hand the results back
                stack.sh("caller", f"chown -R {os.getuid()}:{os.getgid()} /out", check=False)
            stack.down()
    (out / "conditions.json").write_text(json.dumps(_finish(conds, steps), indent=1))
    progress.phase("judging")
    return judge(out, done)


def _reference(
    stack: Stack, agent_ip: str, tls: bool, agent_args: list[str]
) -> tuple[str, tuple[int, ...], list[str]]:
    """The reference agent's URI, its SIP ports (exempt from netem) and its arguments: over TLS
    by name, as its certificate has it (the carrier's, through the carrier, which takes TLS on
    the caller's leg only)."""
    if not tls:
        return f"sip:agent@{agent_ip}", (5060,), agent_args
    if stack.carrier:
        stack.resolve("carrier")
        return "sips:agent@carrier", (5060, TLS_PORT), agent_args
    stack.resolve("agent")
    return "sips:agent@agent", (5060, TLS_PORT), [*agent_args, "--tls", "/out/tls"]


def _repeat(k: int, runs: int) -> str:
    return f" (repeat {k} of {runs})" if runs > 1 else ""


def _verdict(progress: Progress, run: Path, profile: str, behaviour: str | None) -> None:
    """End the case's unit with its verdict, judged now so a wrong one shows as it happens (the
    summary reuses it)."""
    from rtpbench import cases as cs

    try:
        r = cs.judge(run, profile)
    except Exception as e:  # the summary judges it again, and raises
        progress.done(f"not judged: {e}", False)
        return
    failed = ", ".join(c.name for c in r.checks if not c.ok)
    want = cs.expected(behaviour)
    if want is None:  # a real target: report what failed
        ok = {"pass": True, "fail": False}.get(r.verdict)
        progress.done(r.verdict + (f" ({failed})" if failed else ""), ok)
    elif r.verdict == want:
        progress.done(f"{r.verdict} as expected", True)
    else:
        progress.done(f"{r.verdict}, expected {want}" + (f" ({failed})" if failed else ""), False)


def check_lines(lines: Path, names: list[str]) -> list[str]:
    """What keeps `lines` from serving the calls in `names`: each line they need (as in
    corpus/lines/en) missing, not 8 kHz mono 16-bit, or without speech the labeller can find."""
    from rtpbench import cases as cs

    need = {
        "prompt.wav": any(n in cs.CASES for n in names),
        "transfer.wav": any(n in ("refer", "refer-fail") for n in names),
        "turn-*.wav": "latency" in names,
        "prompt-*.wav": "barge-in" in names,
        "interrupt-*.wav": "barge-in" in names,
    }
    problems = []
    for pattern in (p for p, needed in need.items() if needed):
        if not (files := sorted(lines.glob(pattern))):
            problems.append(f"no {pattern}")
        for f in files:
            try:
                pcm = speech.read_wav(f)
            except ValueError:
                problems.append(f"{f.name}: not 8 kHz mono 16-bit PCM")
                continue
            except OSError as e:  # a directory, or a file this user may not read
                problems.append(f"{f.name}: {e.strerror}")
                continue
            try:
                if not speech.label(pcm):
                    raise ValueError("no speech")
            except ValueError as e:
                problems.append(f"{f.name}: {e}")
    return problems


def _reach(
    stack: Stack, caller_ip: str, host: str, network: str | None, advertise: str | None
) -> tuple[str, str | None]:
    """Set the router up for an agent outside the stack, at `host`: replies come back through
    it (so netem holds both ways, not only out) and, when the caller advertises an address
    (`advertise`, or with `network` the router's own there), it forwards the caller's ports.
    Returns the agent's address as the router resolves it and the advertised HOST:PORT."""
    from rtpbench.caller import ADVERTISE_PORT, ADVERTISE_PORTS

    ip = _resolve(stack, host)
    stack.env["RTPBENCH_RESOLVE"] = f"{host}={ip}"
    stack.passed.append("RTPBENCH_RESOLVE")
    callnet = stack.dev(caller_ip)
    stack.sh("router", f"iptables -t nat -A POSTROUTING ! -o {callnet} -j MASQUERADE")
    if network and not advertise:
        route = stack.sh("router", f"ip -o route get {ip}").split()
        advertise = f"{route[route.index('src') + 1]}:{ADVERTISE_PORT}"
    if advertise:
        first = int(advertise.rpartition(":")[2])
        span = f"{first}:{first + ADVERTISE_PORTS - 1}"
        dnat = f"-j DNAT --to-destination {caller_ip}"
        for proto in ("udp", "tcp"):
            match = f"! -i {callnet} -p {proto} --dport {span}"
            stack.sh("router", f"iptables -t nat -A PREROUTING {match} {dnat}")
        stack.env["RTPBENCH_ADVERTISE"] = advertise
        stack.passed.append("RTPBENCH_ADVERTISE")
    return ip, advertise


def _carry(stack: Stack, caller_ip: str, host: str) -> str:
    """Set the carrier up for an agent outside the stack, at `host`: the caller's leg through
    the router, the agent's through Docker's gateway, which keeps it out of netem as with a
    bundled target. Returns the carrier's address, where the caller sends its calls."""
    stack.env["RTPBENCH_RESOLVE"] = f"{host}={_resolve(stack, host)}"  # refused here if not
    stack.passed.append("RTPBENCH_RESOLVE")
    net = json.loads(_host(f"docker network inspect {stack.project}_agentnet"))
    gateway = net[0]["IPAM"]["Config"][0]["Gateway"]
    router = stack.sh("carrier", "getent hosts router").split()[0]
    stack.sh("carrier", f"ip route replace default via {gateway}")
    stack.sh("carrier", f"ip route replace {caller_ip} via {router}")
    return stack.ip("carrier")


def _resolve(stack: Stack, host: str) -> str:
    """`host`'s address as the router finds it: a name on the agent's Docker network resolves
    only there."""
    found = stack.sh("router", f"getent ahostsv4 {shlex.quote(host)}", check=False).split()
    if not found:
        raise RuntimeError(f"{host} does not resolve from the stack")
    return found[0]


def target(
    out: Path,
    name: str,
    names: list[str],
    profiles: list[str],
    runs: int,
    seed: int,
    carrier: bool = False,
    mock: bool = False,
    lines: Path | None = None,
    proxy: str | None = None,
    network: str | None = None,
    advertise: str | None = None,
    ca: Path | None = None,
    srtp: list[str] | None = None,
    tls: bool = False,
    source: Path | None = None,
    outbound: bool = False,
    *,
    progress: Progress,
) -> str:
    """The cases, a turn-latency call and a barge-in call (those of them in `names`) against
    the compose target `name` (on the mock engine with `mock`) or the agent at the SIP URI
    `name`, placed from the caller container through the netem router (and, with `carrier`, the
    carrier), `runs` times per profile (repeat k uses seed + k - 1); returns the summary.

    `lines`: the caller's lines instead of corpus/lines/en. For a URI: `proxy` is where a
    transfer's INVITE goes (else the stack's operator); the router joins the Docker network
    `network`; the caller advertises `advertise` (HOST:PORT, the host publishing PORT and the
    next few to it), else with `network` its router's address there; over TLS (a sips: URI or
    proxy, or transport=tls) it trusts the certificates in `ca`, else the system's; with `srtp`
    the caller offers SRTP with these suites. A compose target takes `tls`, and unless in
    SRTP_TARGETS `srtp`, with `carrier` only, which takes them on the caller's leg, and builds
    from the git checkout `source` if given. With `outbound`, for one in OUTBOUND_TARGETS, the
    agent places the calls."""
    from rtpbench import cases as cs
    from rtpbench import realtime
    from rtpbench.caller import ADVERTISE_PORTS, parse_uri
    from rtpbench.sip import secure, transport

    out.mkdir(parents=True, exist_ok=True)
    out = out.resolve()
    said = LINES
    if lines:
        said = out / "lines"
        shutil.copytree(lines, said, dirs_exist_ok=True)

    def inside(*paths: Path) -> list[str]:  # as the caller container sees them
        return [
            f"/out/{p.relative_to(out).as_posix()}"
            if p.is_relative_to(out)
            else f"/app/{p.relative_to(ROOT).as_posix()}"
            for p in paths
        ]

    def wavs(pattern: str) -> list[str]:
        return inside(*sorted(said.glob(pattern)))

    done: list[cs.Run] = []
    with clock.watch() as steps:
        tls = secure(name) if is_uri(name) else tls
        if is_uri(name):
            host, port = parse_uri(name)
            ports = None
            if advertise:  # the host publishes the range
                first = int(advertise.rpartition(":")[2])
                ports = f"{first}-{first + ADVERTISE_PORTS - 1}"
            proxy_tls = bool(proxy and secure(proxy))
            trust = tls or proxy_tls  # the caller's TLS setup, and --ca
            next_hop = host if carrier else None
            stack = Stack(
                out,
                None,
                next_hop,
                uri=True,
                network=network,
                ports=ports,
                tls=trust,
                ca=ca,
                srtp=srtp,
            )
            if carrier:
                stack.env["RTPBENCH_CARRIER_PORT"] = str(port)
                stack.env["RTPBENCH_CARRIER_TRANSPORT"] = transport(name).lower()
        else:
            proxy_tls = False
            next_hop = "target" if carrier else None
            stack = Stack(out, name, next_hop, mock, tls=tls, srtp=srtp, source=source)
        logs = None
        try:
            stack.up(progress.phase, profiles)
            logs = stack.follow(out / "target.log")
            caller_ip = stack.ip("caller")
            where = out / "tls"
            conds = conditions(
                partial(stack.sh, "router"),
                seed,
                where if tls else None,
                srtp,
                where if proxy_tls else None,
            )
            conds |= {"profiles": profiles, "runs": runs, "target": name, "carrier": carrier}
            conds |= {"mock": mock, "outbound": outbound}
            sip: tuple[int, ...] = (5060,)  # SIP ports netem lets through
            if is_uri(name) and carrier:  # the carrier calls `name`'s user at its host and port
                target_ip = _carry(stack, caller_ip, host)
                user = name.partition(":")[2].partition("@")[0] if "@" in name else ""
                uri = f"sip:{user}@{target_ip}" if user else f"sip:{target_ip}"
            elif is_uri(name):
                target_ip, advertise = _reach(stack, caller_ip, host, network, advertise)
                uri, sip = name, tuple(dict.fromkeys((port, 5060)))
            if is_uri(name):
                if proxy:  # where a transfer goes: by name (TLS checks it), as the router finds it
                    proxy_host = parse_uri(proxy)[0]
                    stack.env["RTPBENCH_RESOLVE"] += f",{proxy_host}={_resolve(stack, proxy_host)}"
                else:  # whatever the Refer-To names: a test never calls a real transferee
                    proxy = stack.sh("operator", "hostname -i").split()[0]  # not the agent's
                conds |= {"network": network, "advertise": advertise}
            else:
                user, settings = TARGETS[name]
                target_ip, sip = stack.entry("target"), (5060, TLS_PORT) if tls else (5060,)
                router_ip = stack.sh("target", "getent hosts router").split()[0]
                stack.sh("target", f"ip route replace {caller_ip} via {router_ip}")
                conds["engine"] = realtime.conditions() if mock else _engine(settings)
                if source:
                    conds["source"] = stack.checkout
                if mock and (own := {k: v for k, v in settings.items() if k not in MOCK[name]}):
                    conds["settings"] = _engine(own)  # the target's own, such as AVA's pacer
                uri, proxy = f"sip:{user}@{target_ip}", stack.entry("operator")
                if tls:  # through the carrier, by the name its certificate has
                    stack.resolve("carrier")
                    uri = f"sips:{user}@carrier"
            if lines:
                conds["lines"] = {
                    f.name: hashlib.sha256(f.read_bytes()).hexdigest()
                    for f in sorted(said.glob("*.wav"))
                }
            conds["images"] = stack.compose("images")
            conds["builds"] = stack.built
            options = ["--proxy", proxy] if proxy else []
            options += ["--outbound"] if outbound else []
            place = stack.listening(*OUTBOUND_TARGETS[name]) if outbound else progress.turn
            turns = wavs("turn-*.wav")
            latency = ["--turns", str(len(turns)), "--lead", "10", "--gap", "15", "--wav", *turns]
            barge = ["--turns", "10", "--lead", "10", "--barge-in", "--wav", *wavs("prompt-*.wav")]
            calls = {
                **{c: ["case", c, uri, *options, "--lines", *inside(said)] for c in cs.CASES},
                "latency": ["call", uri, *latency],
                "barge-in": ["call", uri, *barge, "--interrupt", *wavs("interrupt-*.wav")],
            }
            calls = {tag: call for tag, call in calls.items() if tag in names}
            progress.plan(len(profiles) * runs * len(calls))
            for profile in profiles:
                stack.netem(PROFILES[profile], [caller_ip, target_ip], sip)
                for k in range(1, runs + 1):
                    for tag, call in calls.items():
                        rel = f"{profile}/{k:02d}/{tag}"
                        progress.unit(f"{profile} {tag}{_repeat(k, runs)}")
                        args = ["--out", f"/out/{rel}", "--seed", str(seed + k - 1)]
                        (out / rel).mkdir(parents=True, exist_ok=True)
                        try:
                            with stack.tap(rel):
                                stack.caller(*call, *args, lines=place)
                        except RuntimeError as e:
                            if tag in cs.CASES:
                                raise
                            # the target refused or broke a latency or barge-in call: keep its
                            # capture and the error, and go on; the summary lists it
                            (out / rel / "error.txt").write_text(str(e))
                            progress.done("did not complete", False)
                            continue
                        if tag in cs.CASES:
                            _verdict(progress, out / rel, profile, None)
                        else:
                            progress.done()
                    done += [
                        cs.Run(profile, k, c, None, f"{profile}/{k:02d}/{c}")
                        for c in names
                        if c in cs.CASES
                    ]
        finally:
            if hasattr(os, "getuid"):  # tcpdump wrote as root; hand the results back
                stack.sh("caller", f"chown -R {os.getuid()}:{os.getgid()} /out", check=False)
            stack.down()
            if logs:  # ends with the containers
                try:
                    logs.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    logs.kill()
                # "<service> exited" lines come after a line erase; the log can run to GBs
                log, tmp = out / "target.log", out / "target.log.tmp"
                with log.open("rb") as src, tmp.open("wb") as dst:
                    dst.writelines(line.replace(b"\r\x1b[K", b"") for line in src)
                tmp.replace(log)
    if is_uri(name) and (out / "realtime.jsonl").exists():  # a mock logging here: the engine
        conds["engine"] = realtime.conditions()
    (out / "conditions.json").write_text(json.dumps(_finish(conds, steps), indent=1))
    progress.phase("judging")
    return judge(out, done)[0]


def _last_line(path: Path) -> str:
    """The error's last line: the caller's exception, when it raised one."""
    return (path.read_text().strip().splitlines() or [""])[-1]


def _secure_note(out: Path) -> str:
    """How many calls went over each TLS version and cipher suite and each SRTP suite, if any
    did, and how many captured SRTP packets no key in their call's SDP opened."""
    from rtpbench import cases as cs

    tls: dict[str, int] = {}
    srtp: dict[str, int] = {}
    unopened = 0
    for path in sorted(out.glob("**/caller.json")):
        log = json.loads(path.read_text())
        if t := log.get("tls"):
            key = f"{t['version']} {t['cipher']}"
            tls[key] = tls.get(key, 0) + 1
        if "srtp" in log:
            key = log["srtp"] or "none"
            srtp[key] = srtp.get(key, 0) + 1
            unopened += cs.load(path.parent).unopened if "error" not in log else 0
    text = ""
    for title, seen in (("SIP over TLS", tls), ("SRTP", srtp)):
        if seen:
            text += f"\n{title}: " + ", ".join(f"{k} ({n} calls)" for k, n in seen.items()) + "\n"
    if srtp:
        text += f"SRTP packets that did not authenticate: {unopened}\n"
    return text


def judge(out: Path, runs: list[Any] | None = None) -> tuple[str, bool]:
    """Verdicts for the case runs of a results directory (by default the ones its results.json
    lists), plus turn latency and barge-in pooled per profile if it has those calls:
    summary.md, results.json and report.html. Returns the summary and whether every reference
    case was proven in every repeat."""
    from rtpbench import cases as cs
    from rtpbench import realtime, report

    if runs is None:
        recs = json.loads((out / "results.json").read_text())
        runs = [cs.Run(*(r[f] for f in cs.Run._fields)) for r in recs]
    summary, records, ok = cs.summarize(out, runs)
    summary += _secure_note(out)
    sections: list[tuple[str, str]] = []
    # the agent's stream in every call where it behaves as it should
    agent = [(r.profile, out / r.run) for r in runs if r.behaviour in (None, "good")]
    for sub, title, pooled in (
        ("latency", "Turn latency", speechcal.pooled),
        ("barge-in", "Barge-in", bargein.pooled),
    ):
        calls: dict[str, list[Path]] = {}
        for path in sorted(out.glob(f"*/*/{sub}/caller.json")):
            calls.setdefault(path.parts[-4], []).append(path.parent)
            agent.append((path.parts[-4], path.parent))
        broken = sorted(out.glob(f"*/*/{sub}/error.txt"))
        if calls or broken:
            text = pooled(calls, clock.steps(out)) if calls else ""
            if broken:  # not pooled: no measurement, but not to be dropped silently either
                text += "\nDid not complete (see error.txt):\n\n" + "".join(
                    f"- {p.parent.relative_to(out).as_posix()}: {_last_line(p)}\n" for p in broken
                )
            sections.append((title, text))
            summary += f"\n## {title}\n\n" + text
    if (out / "realtime.jsonl").exists() and (parts := realtime.decompose(out)):
        sections.append(("Turn latency by part", parts))
        summary += "\n## Turn latency by part\n\n" + parts
    target = json.loads((out / "conditions.json").read_text()).get("target", "")
    side = out / cs.AGENT_SIDE
    if paced := cs.pacing(agent, is_uri(target), side if side.exists() else None):
        sections.append(("RTP pacing", paced))
        summary += "\n## RTP pacing\n\n" + paced
    if (out / "realtime.jsonl").exists() and (heard := realtime.downlink(out)):
        sections.append(("Engine audio as the caller received it", heard))
        summary += "\n## Engine audio as the caller received it\n\n" + heard
    if (out / "realtime").is_dir() and (said := realtime.uplink(out)):
        sections.append(("Caller audio as the engine received it", said))
        summary += "\n## Caller audio as the engine received it\n\n" + said
    (out / "results.json").write_text(json.dumps(records, indent=1))
    (out / "summary.md").write_text(summary)
    (out / "report.html").write_text(report.render(out, sections))
    return summary, ok

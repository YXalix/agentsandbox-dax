"""The lab command line: boot a guest, then work inside it.

    python3 -m lab up [--name NAME] [--pmem FILE[:ro]]... [--disk FILE[:ro]]... [--init CMD]
    python3 -m lab exec [--name NAME] [--cwd DIR] [--root DIR] [--env K=V] [--timeout S] -- CMD...
    python3 -m lab get [--name NAME] GUEST_PATH [DEST]
    python3 -m lab put [--name NAME] HOST_PATH GUEST_PATH
    python3 -m lab console [--name NAME] [--lines N]
    python3 -m lab ls
    python3 -m lab down [--name NAME | --all]
    python3 -m lab test [--all] [--list] [--keep] [suite...] [-- extra args]
    python3 -m lab bench [--mode MODE] [--label NAME] [--perf] [...]
    python3 -m lab bench pin <run.json> [--force]
    python3 -m lab bench compare <baseline.json|slug> <candidate.json>

A guest stays up until `down`, across as many commands as it takes.  The
default guest is called "default"; `--name` keeps several apart.
"""

import argparse
import os
import sys
import time
from typing import Optional, Sequence

from .agent import AgentError, ProcessError
from .arch import arch
from .vm import Vm, VmError

DEFAULT_NAME = "default"


def _name(p: argparse.ArgumentParser) -> None:
    p.add_argument("--name", default=DEFAULT_NAME, help="the guest to work with (default: %(default)s)")


def _device(spec: str):
    """`FILE` is writable, `FILE:ro` read-only."""
    if spec.endswith(":ro"):
        return spec[:-3], True
    return spec, False


def _stdin() -> bytes:
    if sys.stdin.isatty():
        return b""
    return sys.stdin.buffer.read()


def up(args: argparse.Namespace) -> int:
    info = arch()
    vm = Vm(
        args.name,
        memory=args.memory,
        smp=args.smp,
        accel=args.accel,
        cpu=args.cpu,
        kernel=args.kernel,
        pmem=[_device(spec) for spec in args.pmem],
        disks=[_device(spec) for spec in args.disk],
        append=args.append,
        init=args.init,
        transport=args.transport,
        boot_timeout=args.boot_timeout,
        vmm=args.vmm,
    )
    started = time.monotonic()
    try:
        vm.up()
    except VmError as error:
        print(error, file=sys.stderr)
        return 1
    took = time.monotonic() - started
    print(
        f"guest {vm.name!r} up in {took:.1f}s: pid {vm.pid}, {vm.transport} "
        f"{vm.cid if vm.transport == 'vsock' else vm.serial_socket}, console {vm.console}"
    )
    return 0


def exec_(args: argparse.Namespace) -> int:
    vm = Vm.load(args.name)
    agent = vm.agent
    env = dict(pair.split("=", 1) for pair in args.env)
    limit = args.timeout
    try:
        return agent.exec_sinks(
            args.command,
            sys.stdout.buffer,
            sys.stderr.buffer,
            cwd=args.cwd,
            root=args.root,
            stdin=_stdin(),
            timeout=limit,
            env=env,
        )
    except AgentError as error:
        print(f"lab: {error}", file=sys.stderr)
        return 1


def get(args: argparse.Namespace) -> int:
    vm = Vm.load(args.name)
    dest = args.dest or os.path.basename(args.path.rstrip("/")) or "agent-file"
    dest_dir = os.path.dirname(dest)
    if dest_dir:
        os.makedirs(dest_dir, exist_ok=True)
    with open(dest, "wb") as out:
        written = vm.agent.get_to(args.path, out)
    print(f"wrote {written} bytes to {dest}", file=sys.stderr)
    return 0


def put(args: argparse.Namespace) -> int:
    vm = Vm.load(args.name)
    vm.agent.put_file(args.source, args.guest_path)
    print(f"copied {args.source} to {args.guest_path}", file=sys.stderr)
    return 0


def console(args: argparse.Namespace) -> int:
    vm = Vm(args.name)
    try:
        with open(vm.console, errors="replace") as f:
            lines = f.readlines()[-args.lines :]
    except OSError:
        print(f"lab: no console for guest {args.name!r}", file=sys.stderr)
        return 1
    sys.stdout.writelines(lines)
    return 0


def ls(args: argparse.Namespace) -> int:
    names = Vm.running()
    if not names:
        print("no guests up")
        return 0
    print(f"{'GUEST':<20} {'PID':>8} {'TRANSPORT':<10} ADDRESS")
    for name in names:
        vm = Vm.load(name)
        address = str(vm.cid) if vm.transport == "vsock" else vm.serial_socket
        print(f"{name:<20} {vm.pid:>8} {vm.transport:<10} {address}")
    return 0


def down(args: argparse.Namespace) -> int:
    names = sorted(set(Vm.running()) | set(Vm.orphans())) if args.all else [args.name]
    for name in names:
        try:
            vm = Vm.load(name)
        except VmError:
            # No usable registry: the guest is still running, so stop it by pid.
            pid = Vm.orphans().get(name)
            if pid is None:
                print(f"lab: guest {name!r} is not up", file=sys.stderr)
                continue
            vm = Vm(name)
            vm.pid = pid
        vm.down()
        print(f"guest {name!r} down")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lab",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["test"]:
        # The suites have an option set of their own.
        from .tests.runner import main as test

        return test(argv[1:])
    if argv[:1] == ["bench"]:
        # So does the benchmark.
        from .bench import main as bench

        return bench(argv[1:])
    commands = parser.add_subparsers(dest="verb", required=True)

    p = commands.add_parser("up", help="boot a guest and wait for its agent")
    _name(p)
    p.add_argument("--memory", default="1G", help="guest RAM (default: %(default)s)")
    p.add_argument("--smp", type=int, default=2, help="vCPUs (default: %(default)s)")
    p.add_argument("--accel", default=None, help="kvm or tcg (default: kvm when /dev/kvm is there)")
    p.add_argument("--cpu", default=None, help="CPU model (default: host under kvm, max under tcg)")
    p.add_argument("--kernel", default=None, help="guest kernel Image (default: build/kernel/Image)")
    p.add_argument(
        "--pmem",
        action="append",
        default=[],
        metavar="FILE[:ro]",
        help="a virtio-pmem device over FILE, in PCI order; repeatable",
    )
    p.add_argument(
        "--disk",
        action="append",
        default=[],
        metavar="FILE[:ro]",
        help="a virtio-blk disk over FILE or a block device; repeatable",
    )
    p.add_argument("--append", default="", help="extra kernel command line")
    p.add_argument("--init", default="", help="shell commands for the guest to run at boot")
    p.add_argument(
        "--transport",
        default="vsock",
        choices=("vsock", "serial"),
        help="how the host reaches the guest agent (default: %(default)s)",
    )
    p.add_argument(
        "--vmm",
        default=None,
        choices=("qemu", "firecracker"),
        help="VMM to boot the guest with (default: LAB_VMM or qemu)",
    )
    p.add_argument("--boot-timeout", type=float, default=120.0, help="seconds to wait for boot")
    p.set_defaults(run=up)

    p = commands.add_parser("exec", help="run a command inside the guest; exit with its status")
    _name(p)
    p.add_argument("--cwd", help="working directory inside the guest")
    p.add_argument("--root", help="chroot into this directory inside the guest first")
    p.add_argument("--env", action="append", default=[], metavar="K=V", help="environment variable")
    p.add_argument("--timeout", type=float, help="seconds until the command is killed (exit 124)")
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- CMD [ARG...]")
    p.set_defaults(run=exec_)

    p = commands.add_parser("get", help="copy a file out of the guest")
    _name(p)
    p.add_argument("path", help="path inside the guest")
    p.add_argument("dest", nargs="?", help="where to write it (default: its name here)")
    p.set_defaults(run=get)

    p = commands.add_parser("put", help="copy a file into the guest")
    _name(p)
    p.add_argument("source", help="host file")
    p.add_argument("guest_path", help="path inside the guest")
    p.set_defaults(run=put)

    p = commands.add_parser("console", help="show the end of the guest's console log")
    _name(p)
    p.add_argument("--lines", type=int, default=40, help="how many (default: %(default)s)")
    p.set_defaults(run=console)

    p = commands.add_parser("ls", help="list guests that are up")
    p.set_defaults(run=ls)

    p = commands.add_parser("down", help="power a guest off")
    _name(p)
    p.add_argument("--all", action="store_true", help="every guest")
    p.set_defaults(run=down)

    # Reached only for the help listing; `test` and `bench` are handed to
    # their own option parsers above.
    commands.add_parser("test", help="run the lab test suites (options: lab test --help)")
    commands.add_parser("bench", help="run the daxfs performance benchmark; `lab bench compare|pin` judge and pin baselines (options: lab bench --help)")

    args = parser.parse_args(argv)
    if args.verb == "exec" and args.command[:1] == ["--"]:
        args.command = args.command[1:]
    if args.verb == "exec" and not args.command:
        parser.error("exec needs a command after --")
    try:
        return args.run(args)
    except (VmError, AgentError, ProcessError, OSError) as error:
        print(f"lab: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130

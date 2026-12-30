"""Offline self-test of pure tracebench logic (no VMs, no root needed).

Run: python3 -m tracebench.selftest
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import io

from .agent_client import AgentHttpError, exec_request, read_exec_reply
from .backends import parse_backend_spec, read_sandbox_runtime, template_name_for
from .cli import parse_concurrencies
from .datasets import get_dataset
from .proc import Monitor
from .report import generate_report, nice_ticks
from .runner import build_trace_comparison


def check_specs():
    assert parse_backend_spec("daxfs").params["backing_pmem"] is True
    assert parse_backend_spec("ublk").params["lower"] == "ext4"
    b = parse_backend_spec("asdax:daxfs?vmm=firecracker&backing_pmem=0&balloon=1&label=myfc")
    assert b.label == "myfc" and b.params["vmm"] == "firecracker" and b.params["backing_pmem"] is False
    assert "label" not in b.params
    assert parse_backend_spec("agentenv").kind == "agentenv"
    assert parse_backend_spec("picobox").kind == "picobox"
    for bad in ("bogus", "asdax:badmode", "daxfs?foo=1", "pmem?upper_pmem=1&vmm=bad"):
        try:
            parse_backend_spec(bad)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {bad!r}")


def check_role_rules_and_monitor():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        sdir = root / "sandboxes" / "s1"
        sdir.mkdir(parents=True)
        (sdir / "asdax.json").write_text(json.dumps({
            "pid": 999999,
            "ram": ["/dev/ublkb2"],
            "shared_file": ["/dev/ublkb1"],
            "priv_pmem": ["/dev/ublkb0"],
        }))
        rt = read_sandbox_runtime(sdir)
        assert rt["pid"] == 999999
        roles = rt["roles"]
        assert "/dev/ublkb2" in roles["ram"]
        assert "/dev/ublkb1" in roles["shared_file"]
        assert "/dev/ublkb0" in roles["priv_pmem"]
        assert not (roles["ram"] & roles["shared_file"])
        assert not (roles["ram"] & roles["priv_pmem"])
        assert not (roles["shared_file"] & roles["priv_pmem"])

        req = exec_request("echo hi", cwd="/tmp", timeout=1.5)
        assert req == b"EXEC 0 4 7 0 1500\n/tmpecho hi"
        rc, out, err = read_exec_reply(io.BytesIO(b"O 5\nhelloE 3\nerrRC 7\n"))
        assert (rc, out, err) == (7, b"hello", b"err")
        rc, _, _ = read_exec_reply(io.BytesIO(b"RC 124\n"))
        assert rc == 124
        try:
            read_exec_reply(io.BytesIO(b"ERR 4\noops"))
        except AgentHttpError as exc:
            assert "oops" in str(exc)
        else:
            raise AssertionError("ERR frame must raise AgentHttpError")

        blocks = [
            {"a": 0, "b": 4096 * 2**20, "off": 0, "perms": "rw-p", "path": "/dev/ublkb2", "Rss": 1000, "Pss": 900, "Private_Dirty": 800, "Swap": 0, "AnonHugePages": 0},
            {"a": 4096 * 2**20, "b": 4096 * 2**20 + 4096, "off": 0, "perms": "r--s", "path": "/dev/ublkb1", "Rss": 500, "Pss": 50, "Private_Dirty": 0, "Swap": 0, "AnonHugePages": 0},
            {"a": 8192 * 2**20, "b": 8192 * 2**20 + 8192, "off": 0, "perms": "rw-s", "path": "/dev/ublkb0", "Rss": 300, "Pss": 300, "Private_Dirty": 300, "Swap": 0, "AnonHugePages": 0},
            {"a": 12288 * 2**20, "b": 12288 * 2**20 + 4096, "off": 0, "perms": "r-xp", "path": "/usr/bin/qemu", "Rss": 100, "Pss": 80, "Private_Dirty": 10, "Swap": 0, "AnonHugePages": 0},
        ]
        mon = Monitor("asdax", "daxfs", 1234, 4096 * 2**20, blocks, role_rules=roles)
        row = mon.build_row({"blocks": blocks, "cpu": (1.0, 0.5, 4), "status": {"VmRSS": 1900}, "alloc": None})
        assert row["guest_ram_rss_bytes"] == 1000
        assert row["file_region_rss_bytes"] == 500 and row["file_region_pss_bytes"] == 50
        assert row["pmem_private_rss_bytes"] == 300
        assert row["vmm_other_rss_bytes"] == 100
        assert row["rss_total_bytes"] == 1900 and row["pss_total_bytes"] == 1330


def check_ticks():
    lo, hi, ticks, dec = nice_ticks(0.0, 73.2, 5)
    assert ticks == sorted(set(ticks)) and len(ticks) >= 4
    assert lo <= 0.0 and hi >= 73.2


def check_report():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        labels = [("daxfs", "asdax"), ("ublk", "asdax"), ("agentenv", "agentenv")]
        stems = [f"trace-{i:02d}" for i in range(12)]
        meta = {
            "concurrency": 4, "memory_limit": "4G", "vcpus": 1, "skip_delays": True, "baseline": "ublk",
            "backends": [{"label": l, "kind": k, "params": {}} for l, k in labels],
            "traces": [{"stem": s, "workload_type": "Go", "steps": 5, "image": "img"} for s in stems],
        }
        (root / "batch_meta.json").write_text(json.dumps(meta))
        for ti, s in enumerate(stems):
            for l, k in labels:
                factor = 1.0 if l == "ublk" else (0.8 if l == "daxfs" else 1.2)
                wall = 40.0 * factor
                gdir = root / l / f"{s}-{l}-x4"
                (gdir / "replica_0" / "steps").mkdir(parents=True)
                steps = []
                for i in range(5):
                    n_tests = 99 if (ti == 0 and l == "daxfs" and i == 2) else 10
                    body = f"Tests run: {n_tests}\n".encode() if i == 2 else b"ok\n"
                    (gdir / "replica_0" / "steps" / f"{i:03d}.stdout").write_bytes(body)
                    steps.append({
                        "index": i, "rc": 0, "wall_sec": wall / 5, "cpu_sec": wall / 5 * 0.8,
                        "stdout_sha256": body.decode(), "stderr_sha256": "", "timed_out": False,
                        "action_preview": f"cmd {i}",
                    })
                reps = [{
                    "replica_index": r, "end_rel_sec": wall, "traj_cpu_total_sec": wall * 0.8,
                    "peak_rss_bytes": 400 * 2**20, "peak_pss_bytes": 300 * 2**20,
                    "steps_recorded": 5, "timed_out_count": 0, "steps": steps,
                } for r in range(4)]
                gs = {
                    "backend": l, "backend_kind": k, "backend_params": {}, "stem": s, "concurrency": 4,
                    "group_wall_sec": wall, "traj_cpu_total_sec_sum": wall * 3.2,
                    "peak_sum_rss_bytes": int(1500 * factor * 2**20), "peak_sum_pss_bytes": int(1100 * factor * 2**20),
                    "mean_sum_rss_bytes": int(1300 * factor * 2**20), "mean_sum_pss_bytes": int(900 * factor * 2**20),
                    "host_mem_used_peak_delta_mib": 2000.0, "replicas_completed": 4, "host_mem_guard_triggered": False,
                    "replicas": reps,
                }
                (gdir / "group_summary.json").write_text(json.dumps(gs))
                rows = [{
                    "t_rel_sec": wall * j / 20, "rss_total_sum_bytes": int(1500 * factor * 2**20),
                    "pss_total_sum_bytes": int(1100 * factor * 2**20),
                    "guest_ram_rss_sum_bytes": int(700 * factor * 2**20),
                    "file_region_rss_sum_bytes": int(200 * 2**20), "file_region_pss_sum_bytes": int(30 * 2**20),
                    "cpu_total_sec_sum": wall * 3.2 * j / 20,
                } for j in range(21)]
                (gdir / "group_samples.jsonl").write_text("\n".join(json.dumps(r) for r in rows))

        res = generate_report(root)
        assert res["valid_traces"] == 11 and res["excluded_traces"] == 1, res
        assert Path(res["html"]).is_file()
        assert (root / "figures" / "fig1_wall_cpu_part1.svg").is_file()
        assert (root / "figures" / "fig1_wall_cpu_part2.svg").is_file()


def check_datasets():
    assert parse_concurrencies(None) == [8]
    assert parse_concurrencies(["1,2,4,8"]) == [1, 2, 4, 8]
    assert parse_concurrencies(["4", "2,4"]) == [4, 2]
    for bad in (["0"], ["1,x"], ["-2"]):
        try:
            parse_concurrencies(bad)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {bad}")
    repo = Path(__file__).resolve().parents[1]
    sw = get_dataset("swebench")
    osx = get_dataset("osworld")
    assert sw.key == "swe-bench" and osx.key == "osworld"
    assert osx.default_traces_dir(repo) == repo / "traces/osworld"
    assert osx.pool_dir(repo / "traces/osworld", machine="x86_64").name == "replays-x86"
    assert osx.pool_dir(repo / "traces/osworld", machine="aarch64").name == "replays-arm"
    raw = __import__("json").loads((repo / "traces/osworld/manifest.json").read_text())
    img = osx.image_for("af630914-714e-4a24-a7bb-f9af687d3b91", {}, raw)
    assert img and "osworld" in img
    k_stem_a, k_a = osx.template_key_for("t1", img)
    k_stem_b, k_b = osx.template_key_for("t2", img)
    assert k_stem_a == k_stem_b == "osworld" and k_a == k_b
    ks1, dk1 = sw.template_key_for("t1", img)
    ks2, dk2 = sw.template_key_for("t2", img)
    assert ks1 != ks2 and dk1 != dk2
    assert osx.overlay_pool_for(raw, {}, None) == "64M"
    assert osx.default_vcpus(raw, {}) == 2 and sw.default_vcpus(raw, {}) == 1

    class Args:
        memory = "4G"
        vcpus = 2
        customize = "/x/osworld-rootfs.sh"

    spec = parse_backend_spec("daxfs")
    n1 = template_name_for(spec, Args, img, "8G", k_stem_a, "64M")
    n2 = template_name_for(spec, Args, img, "8G", k_stem_b, "64M")
    assert n1 == n2 and len(n1) <= 64

    from types import SimpleNamespace
    from .backends import AsdaxServiceManager, kernel_fingerprint
    kernel_dir = Path(tempfile.mkdtemp())
    try:
        k_a, k_b = kernel_dir / "Image.a", kernel_dir / "Image.b"
        k_a.write_bytes(b"kernel-a")
        k_b.write_bytes(b"kernel-b")
        a1 = SimpleNamespace(memory="4G", vcpus=1, customize=None, kernel=str(k_a))
        a2 = SimpleNamespace(memory="4G", vcpus=1, customize=None, kernel=str(k_b))
        assert template_name_for(spec, a1, img, "8G", "osworld") != template_name_for(spec, a2, img, "8G", "osworld")
        assert template_name_for(spec, a1, img, "8G", "osworld") == template_name_for(spec, a1, img, "8G", "osworld")
        mgr_args = SimpleNamespace(
            asdax_bin=str(repo / "target/release/asdax"), kernel=str(k_a),
            asdax_state_dir=str(repo / "build/state"), asdax_port=None,
            memory="4G", vcpus=1, customize=None,
        )
        mgr = AsdaxServiceManager(mgr_args, kernel_dir)
        t_argv = mgr.template_argv(spec, img, "osworld", "64M", "8G", force=False)
        assert t_argv[t_argv.index("--kernel") + 1] == str(k_a)
        assert "--if-fresh" in t_argv
        assert Path(kernel_fingerprint(a1)["path"]) == k_a.resolve()
    finally:
        import shutil
        shutil.rmtree(kernel_dir)

    # OSWorld prepare failure in one replica excludes the trace from aggregate.
    def mk_group(label, prep_failed):
        return {
            "dataset": "osworld", "stem": "u1", "backend": label, "group_wall_sec": 10.0,
            "traj_cpu_total_sec_sum": 8.0, "peak_sum_rss_bytes": 1 << 30, "peak_sum_pss_bytes": 1 << 30,
            "mean_sum_pss_bytes": 1 << 30, "concurrency": 2, "replicas_completed": 2,
            "host_mem_guard_triggered": False,
            "replicas": [
                {"steps": [{"rc": 0, "stdout_sha256": "a", "stderr_sha256": ""}], "prepare_ok": True},
                {"steps": [{"rc": 1 if prep_failed else 0, "stdout_sha256": "a", "stderr_sha256": ""}],
                 "prepare_ok": not prep_failed},
            ],
        }
    c_ok = build_trace_comparison("u1", ["daxfs", "ublk"], {"daxfs": mk_group("daxfs", False), "ublk": mk_group("ublk", False)}, "ublk", None)
    assert c_ok["aggregate_valid"] is True
    c_bad = build_trace_comparison("u1", ["daxfs", "ublk"], {"daxfs": mk_group("daxfs", True), "ublk": mk_group("ublk", False)}, "ublk", None)
    assert c_bad["aggregate_valid"] is False and any("prepare" in r for r in c_bad["work_divergence"])


def main():
    check_specs()
    check_role_rules_and_monitor()
    check_ticks()
    check_report()
    check_datasets()
    print("tracebench selftest OK")


if __name__ == "__main__":
    main()

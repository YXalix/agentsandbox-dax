"""Concurrent N-sandbox trace replay and multi-backend aggregation."""

from __future__ import annotations

import concurrent.futures as cf
import csv
import hashlib
import json
from pathlib import Path
import re
import statistics
import threading
import time

from .datasets import get_dataset
from .proc import (
    MEM_FIELDS, SAMPLE_COLUMNS, ProcBatchSampler, parse_size, read_cpu,
    read_meminfo_bytes, stats_of,
)


def run_replica_steps(idx, session, mon, steps_raw, rep_dir, args, release_event, rel_ref, abort_event, clk_tck):
    release_event.wait()
    t_start = time.monotonic()
    cpu_start = read_cpu(session.pid, clk_tck)
    step_results = []
    infra_error = None
    vm_died = False
    stopped_reason = None
    is_osworld = getattr(args, "dataset", "swe-bench") == "osworld"
    prepare_index = (
        next((i for i, s in enumerate(steps_raw) if "prepare.sh" in str(s.get("action", ""))),
             0 if steps_raw else None)
        if is_osworld else None
    )
    prepare_error = None

    for i, raw in enumerate(steps_raw):
        if abort_event.is_set():
            stopped_reason = "abort_event (host memory guard or external abort)"
            break
        action = raw["action"]
        delay = 0.0 if args.skip_delays else max(0.0, float(raw.get("delay_time") or 0.0)) * args.delay_scale
        delay_t0 = time.monotonic()
        if delay > 0:
            mon.set_state(i, "delay")
            remaining = delay
            while remaining > 0 and not abort_event.is_set():
                step_s = min(remaining, 1.0)
                time.sleep(step_s)
                remaining -= step_s
        delay_sec = time.monotonic() - delay_t0

        mon.set_state(i, "running")
        cpu_before = read_cpu(session.pid, clk_tck)
        cmd_t0 = time.monotonic()
        try:
            res = session.exec_command(action, args.command_timeout, rep_dir, i)
        except Exception as exc:
            res = {"rc": None, "out": b"", "err": b"", "timed_out": False, "infra_error": repr(exc)}
        cmd_sec = time.monotonic() - cmd_t0
        cpu_after = read_cpu(session.pid, clk_tck)
        mon.set_state(i, "between_steps")

        rc, out, err, timed_out = res["rc"], res["out"], res["err"], res["timed_out"]
        cpu_sec = cpu_user = cpu_sys = None
        if cpu_before is not None and cpu_after is not None:
            cpu_user = max(0.0, cpu_after[0] - cpu_before[0])
            cpu_sys = max(0.0, cpu_after[1] - cpu_before[1])
            cpu_sec = max(0.0, (cpu_after[0] + cpu_after[1]) - (cpu_before[0] + cpu_before[1]))

        rows = [r for r in list(mon.samples) if r["step_index"] == i and r["phase"] == "running"]
        mem_summary = {k: stats_of(rows, k) for k in MEM_FIELDS}
        cpu_samples = [r["cpu_percent"] for r in rows if r.get("cpu_percent") is not None]
        rec = {
            "index": i,
            "action": action,
            "rc": rc,
            "timed_out": timed_out,
            "wall_sec": round(cmd_sec, 4),
            "delay_requested_sec": round(delay, 4),
            "delay_wait_sec": round(delay_sec, 4),
            "cpu_sec": None if cpu_sec is None else round(cpu_sec, 4),
            "cpu_user_sec": None if cpu_user is None else round(cpu_user, 4),
            "cpu_sys_sec": None if cpu_sys is None else round(cpu_sys, 4),
            "stdout_bytes": len(out),
            "stderr_bytes": len(err),
            "stdout_sha256": hashlib.sha256(out).hexdigest(),
            "stderr_sha256": hashlib.sha256(err).hexdigest(),
            "samples_count": len(rows),
            "memory_samples": mem_summary,
            "cpu_sample_percent_max": max(cpu_samples) if cpu_samples else None,
        }
        if is_osworld and i == prepare_index:
            if rc != 0:
                perr = f"prepare exited with {rc}"
            elif b"OSWORLD_TASK_PREPARED" not in out:
                perr = "prepare did not print OSWORLD_TASK_PREPARED"
            else:
                perr = None
            rec["prepare_ok"] = perr is None
            if perr:
                rec["prepare_error"] = perr
                if prepare_error is None:
                    prepare_error = f"step {i}: {perr}"
        if res["infra_error"]:
            rec["infra_error"] = res["infra_error"]
        step_results.append(rec)

        if res["infra_error"]:
            infra_error = res["infra_error"]
            break
        if timed_out:
            if not session.alive():
                vm_died = True
                break
            if args.on_timeout == "stop":
                break

    t_end = time.monotonic()
    cpu_end = read_cpu(session.pid, clk_tck)
    traj_cpu_total = traj_cpu_user = traj_cpu_sys = None
    if cpu_start is not None and cpu_end is not None:
        traj_cpu_user = max(0.0, cpu_end[0] - cpu_start[0])
        traj_cpu_sys = max(0.0, cpu_end[1] - cpu_start[1])
        traj_cpu_total = max(0.0, (cpu_end[0] + cpu_end[1]) - (cpu_start[0] + cpu_start[1]))

    return {
        "replica_index": idx,
        "pid": session.pid,
        "steps": step_results,
        "steps_recorded": len(step_results),
        "completed": (
            infra_error is None and not vm_died and not abort_event.is_set()
            and len(step_results) == len(steps_raw)
        ),
        "infra_error": infra_error,
        "stopped_reason": stopped_reason,
        "vm_died": vm_died,
        "prepare_ok": (prepare_error is None) if is_osworld else None,
        "prepare_error": prepare_error,
        "rc_zero_count": sum(1 for s in step_results if s["rc"] == 0),
        "rc_nonzero_count": sum(1 for s in step_results if s["rc"] != 0),
        "timed_out_count": sum(1 for s in step_results if s["timed_out"]),
        "command_wall_sec_sum": round(sum(s["wall_sec"] for s in step_results), 3),
        "command_cpu_sec_sum": round(sum(s["cpu_sec"] for s in step_results if s["cpu_sec"] is not None), 3),
        "start_rel_sec": round(t_start - rel_ref["t"], 5),
        "end_rel_sec": round(t_end - rel_ref["t"], 5),
        "traj_wall_span_sec": round(t_end - t_start, 4),
        "traj_cpu_total_sec": round(traj_cpu_total, 4) if traj_cpu_total is not None else None,
        "traj_cpu_user_sec": round(traj_cpu_user, 4) if traj_cpu_user is not None else None,
        "traj_cpu_sys_sec": round(traj_cpu_sys, 4) if traj_cpu_sys is not None else None,
    }


def _helper_counters(ublk_pids, serve_pids, clk_tck):
    u_cpu = u_rss = 0.0
    has_u = False
    for pid in ublk_pids:
        c = read_cpu(pid, clk_tck)
        if c is not None:
            u_cpu += c[0] + c[1]
            has_u = True
        try:
            for line in open(f"/proc/{pid}/status"):
                if line.startswith("VmRSS:"):
                    u_rss += int(line.split()[1]) * 1024
        except OSError:
            pass
    s_cpu = 0.0
    has_s = False
    for pid in serve_pids:
        c = read_cpu(pid, clk_tck)
        if c is not None:
            s_cpu += c[0] + c[1]
            has_s = True
    return (round(u_cpu, 4) if has_u else None, int(u_rss) if has_u else None, round(s_cpu, 4) if has_s else None)


def group_row_from_samples(rows, last_cpu_by_idx, prev_group_cpu, t_now, t_release,
                           ublk_pids, serve_pids, clk_tck):
    valid = [r for r in rows if r is not None]
    for pos, r in enumerate(rows):
        if r is not None and r.get("cpu_total_sec") is not None:
            last_cpu_by_idx[pos] = max(last_cpu_by_idx.get(pos, 0.0), r["cpu_total_sec"])
    cpu_sum = sum(last_cpu_by_idx.values())

    def ssum(key):
        return sum(r[key] for r in valid if r.get(key) is not None)

    alloc_vals = [r["guest_ram_alloc_bytes"] for r in valid if r.get("guest_ram_alloc_bytes") is not None]
    mem = read_meminfo_bytes()
    ublk_cpu, ublk_rss, serve_cpu = _helper_counters(ublk_pids, serve_pids, clk_tck)
    dt = t_now - prev_group_cpu[0] if prev_group_cpu[0] is not None else None
    cpu_pct = (cpu_sum - prev_group_cpu[1]) / dt * 100.0 if dt and dt > 0 else None
    prev_group_cpu[0], prev_group_cpu[1] = t_now, cpu_sum

    return {
        "t_mono_sec": round(t_now, 6),
        "t_rel_sec": round(t_now - t_release, 5),
        "active_vms": len(valid),
        "rss_total_sum_bytes": ssum("rss_total_bytes"),
        "pss_total_sum_bytes": ssum("pss_total_bytes"),
        "guest_ram_rss_sum_bytes": ssum("guest_ram_rss_bytes"),
        "guest_ram_pss_sum_bytes": ssum("guest_ram_pss_bytes"),
        "guest_ram_alloc_sum_bytes": sum(alloc_vals) if alloc_vals else None,
        "guest_kernel_rss_sum_bytes": ssum("guest_kernel_rss_bytes"),
        "file_region_rss_sum_bytes": ssum("file_region_rss_bytes"),
        "file_region_pss_sum_bytes": ssum("file_region_pss_bytes"),
        "pmem_private_rss_sum_bytes": ssum("pmem_private_rss_bytes"),
        "pmem_private_pss_sum_bytes": ssum("pmem_private_pss_bytes"),
        "vmm_other_rss_sum_bytes": ssum("vmm_other_rss_bytes"),
        "cpu_total_sec_sum": round(cpu_sum, 4),
        "cpu_percent_sum": round(max(0.0, cpu_pct), 2) if cpu_pct is not None else None,
        **mem,
        "ublk_cpu_total_sec": ublk_cpu,
        "ublk_rss_bytes": ublk_rss,
        "serve_cpu_total_sec": serve_cpu,
    }


def run_concurrent_group(driver, stem, image, memory, steps_raw, args, batch_dir, trace_idx):
    label = driver.spec.label
    conc = args.concurrency
    gdir = Path(batch_dir) / label / f"{stem}-{label}-x{conc}"
    (gdir / "group").mkdir(parents=True, exist_ok=False)
    clk_tck = os_clk_tck()
    time.sleep(1.0)
    baseline_mem = read_meminfo_bytes()

    def make_session():
        return driver.make_session(stem)

    sessions = [None] * conc
    rep_dirs = []
    for i in range(conc):
        rd = gdir / f"replica_{i}"
        (rd / "steps").mkdir(parents=True, exist_ok=True)
        rep_dirs.append(rd)

    t_prep0 = time.monotonic()
    create_times = [None] * conc
    pending = list(range(conc))
    for attempt in range(3):
        if not pending:
            break

        def start_one(i):
            s = make_session()
            ts = time.monotonic()
            s.start(image, memory, stem, rep_dirs[i])
            return s, time.monotonic() - ts

        next_pending = []
        with cf.ThreadPoolExecutor(max_workers=len(pending)) as ex:
            futs = {ex.submit(start_one, i): i for i in pending}
            for fut, i in futs.items():
                try:
                    s, dt = fut.result()
                    if sessions[i] is not None:
                        try:
                            sessions[i].cleanup()
                        except Exception:
                            pass
                    sessions[i] = s
                    create_times[i] = round(dt, 4)
                except Exception as exc:
                    print(f"[{stem}][{label}] replica {i} start attempt {attempt + 1} failed: {exc!r}", flush=True)
                    next_pending.append(i)
        pending = next_pending
    prep_wall_sec = time.monotonic() - t_prep0
    if pending:
        def cl_cleanup(s):
            if s is not None:
                try:
                    s.cleanup()
                except Exception:
                    pass
        with cf.ThreadPoolExecutor(max_workers=conc) as ex:
            list(ex.map(cl_cleanup, sessions))
        raise RuntimeError(f"{label} failed to start {len(pending)}/{conc} sandboxes after retries: {pending}")

    pids = [s.pid for s in sessions]
    distinct_pids = len(set(pids)) == conc
    sampler = ProcBatchSampler(prefer_root_helper=True)
    monitors = [driver.make_monitor(sessions[i], rep_dirs[i], sampler) for i in range(conc)]
    alloc_specs = [m.alloc_spec() for m in monitors if m.alloc_spec() is not None]

    ublk_pids, serve_pids = driver.reference_pids()
    sample_files = [open(rep_dirs[i] / "samples.jsonl", "w", encoding="utf-8") for i in range(conc)]
    group_samples = []
    last_cpu_by_idx = {}
    prev_group_cpu = [None, None]
    guard_triggered = False

    release_event = threading.Event()
    abort_event = threading.Event()
    rel_ref = {"t": time.monotonic()}
    min_host_avail = None

    def sample_round(phase, t_release):
        rows = []
        entries = sampler.sample(pids, alloc_specs)
        for i, mon in enumerate(monitors):
            try:
                r = mon.build_row(entries.get(pids[i]))
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                r = None
            if r is not None:
                sample_files[i].write(json.dumps(r, ensure_ascii=False) + "\n")
            rows.append(r)
        return rows

    try:
        for _ in range(2):
            t0 = time.monotonic()
            rows = sample_round("pre_release", t0)
            t1 = time.monotonic()
            grow = group_row_from_samples(rows, last_cpu_by_idx, prev_group_cpu, (t0 + t1) / 2, t0,
                                          ublk_pids, serve_pids, clk_tck)
            grow["phase"] = "pre_release"
            sample_files[0].flush()
            time.sleep(max(0.05, args.interval - (t1 - t0)))

        rel_ref["t"] = time.monotonic()
        t_release = rel_ref["t"]
        group_samples.clear()
        release_event.set()

        with cf.ThreadPoolExecutor(max_workers=conc) as ex:
            futs = [
                ex.submit(run_replica_steps, i, sessions[i], monitors[i], steps_raw, rep_dirs[i],
                          args, release_event, rel_ref, abort_event, clk_tck)
                for i in range(conc)
            ]
            while True:
                tick0 = time.monotonic()
                rows = sample_round("running_window", t_release)
                tick1 = time.monotonic()
                grow = group_row_from_samples(rows, last_cpu_by_idx, prev_group_cpu, (tick0 + tick1) / 2, t_release,
                                              ublk_pids, serve_pids, clk_tck)
                grow["phase"] = "running_window"
                group_samples.append(grow)

                avail = grow.get("host_mem_available_bytes")
                if avail is not None:
                    min_host_avail = avail if min_host_avail is None else min(min_host_avail, avail)
                    if avail < args.min_host_avail_mib * 2**20 and not abort_event.is_set():
                        guard_triggered = True
                        abort_event.set()
                        print(
                            f"[{stem}][{label}] HOST MEM GUARD: MemAvailable={avail / 2**20:.0f} MiB "
                            f"< {args.min_host_avail_mib} MiB; stopping new commands in group",
                            flush=True,
                        )
                for f in sample_files:
                    f.flush()
                if all(f.done() for f in futs):
                    break
                elapsed = time.monotonic() - tick0
                time.sleep(max(0.02, args.interval - elapsed))

        t_final = time.monotonic()
        rows = sample_round("final_before_cleanup", t_release)
        grow = group_row_from_samples(rows, last_cpu_by_idx, prev_group_cpu, t_final, t_release,
                                      ublk_pids, serve_pids, clk_tck)
        grow["phase"] = "final_before_cleanup"
        group_samples.append(grow)
        replica_summaries = [f.result() for f in futs]
    finally:
        for f in sample_files:
            f.close()
        sampler.close()
        t_cl0 = time.monotonic()
        with cf.ThreadPoolExecutor(max_workers=conc) as ex:
            def cl(s):
                try:
                    s.cleanup()
                except Exception:
                    pass
            list(ex.map(cl, sessions))
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            if not any(Path(f"/proc/{pid}").exists() for pid in pids):
                break
            time.sleep(0.2)
        cleanup_sec = time.monotonic() - t_cl0
        leftover_pids = [pid for pid in pids if Path(f"/proc/{pid}").exists()]

    mem_overalls = []
    for i, rs in enumerate(replica_summaries):
        samples = monitors[i].samples
        with open(rep_dirs[i] / "samples.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=SAMPLE_COLUMNS, extrasaction="ignore")
            w.writeheader()
            w.writerows(samples)
        mem_overall = {k: stats_of(samples, k) for k in MEM_FIELDS}
        mem_overalls.append(mem_overall)
        full = {
            **rs,
            "backend": label,
            "stem": stem,
            "concurrency_index": i,
            "image": image,
            "memory_limit": memory,
            "guest_ram_bytes": sessions[i].ram_bytes,
            "run_dir": str(rep_dirs[i]),
            "overall": {"memory_bytes": mem_overall},
        }
        (rep_dirs[i] / "summary.json").write_text(json.dumps(full, indent=2, ensure_ascii=False))

    with open(gdir / "group_samples.jsonl", "w", encoding="utf-8") as f:
        for g in group_samples:
            f.write(json.dumps(g, ensure_ascii=False) + "\n")

    group_wall = max(r["end_rel_sec"] for r in replica_summaries)
    win_rows = [g for g in group_samples if 0.0 <= g["t_rel_sec"] <= group_wall + 1e-6]
    if not win_rows:
        win_rows = group_samples[-1:] or [{}]

    def gmax(key):
        return max((g.get(key) or 0) for g in win_rows)

    def gmean(key):
        vals = [g[key] for g in win_rows if g.get(key) is not None]
        return statistics.fmean(vals) if vals else None

    peak_row = max(win_rows, key=lambda g: g.get("rss_total_sum_bytes") or 0)
    at_peak_rss = {
        k: peak_row.get(k)
        for k in (
            "rss_total_sum_bytes", "pss_total_sum_bytes", "guest_ram_rss_sum_bytes",
            "file_region_rss_sum_bytes", "file_region_pss_sum_bytes", "pmem_private_rss_sum_bytes",
            "guest_kernel_rss_sum_bytes", "vmm_other_rss_sum_bytes", "t_rel_sec",
        )
    }

    g_cpu_start = group_samples[0]["cpu_total_sec_sum"] if group_samples else None
    g_cpu_end = win_rows[-1]["cpu_total_sec_sum"] if win_rows else None
    sampler_cpu_delta = (g_cpu_end - g_cpu_start) if (g_cpu_start is not None and g_cpu_end is not None) else None

    def counter_delta(key):
        vals = [g[key] for g in win_rows if g.get(key) is not None]
        return round(vals[-1] - vals[0], 3) if len(vals) >= 2 else None

    ublk_cpu_delta = counter_delta("ublk_cpu_total_sec")
    serve_cpu_delta = counter_delta("serve_cpu_total_sec")
    ublk_rss_vals = [g.get("ublk_rss_bytes") for g in win_rows if g.get("ublk_rss_bytes") is not None]
    host_used_base = baseline_mem.get("host_mem_used_bytes")
    host_used_deltas = [
        (g["host_mem_used_bytes"] - host_used_base) for g in win_rows
        if host_used_base is not None and g.get("host_mem_used_bytes") is not None
    ]

    cpu_vals = [r["traj_cpu_total_sec"] for r in replica_summaries if r["traj_cpu_total_sec"] is not None]
    traj_cpu_sum = sum(cpu_vals)
    per_rep_peak_rss_mib = [
        (mo["rss_total_bytes"]["max"] or 0) / 2**20 for mo in mem_overalls
    ]
    per_rep_peak_pss_mib = [
        (mo["pss_total_bytes"]["max"] or 0) / 2**20 for mo in mem_overalls
    ]

    replica_table_rows = []
    for i, r in enumerate(replica_summaries):
        mo = mem_overalls[i]
        replica_table_rows.append({
            k: r[k] for k in (
                "replica_index", "pid", "steps_recorded", "completed", "rc_zero_count", "rc_nonzero_count",
                "timed_out_count", "command_wall_sec_sum", "command_cpu_sec_sum", "end_rel_sec",
                "traj_wall_span_sec", "traj_cpu_total_sec", "traj_cpu_user_sec", "traj_cpu_sys_sec",
            )
        })
        replica_table_rows[-1]["peak_rss_bytes"] = mo["rss_total_bytes"]["max"]
        replica_table_rows[-1]["peak_pss_bytes"] = mo["pss_total_bytes"]["max"]
        replica_table_rows[-1]["peak_guest_ram_rss_bytes"] = mo["guest_ram_rss_bytes"]["max"]
        replica_table_rows[-1]["prepare_ok"] = r.get("prepare_ok")
        replica_table_rows[-1]["steps"] = [
            {
                **{k: s[k] for k in ("index", "rc", "wall_sec", "cpu_sec", "stdout_sha256", "stderr_sha256", "timed_out")},
                **({"prepare_ok": s["prepare_ok"]} if "prepare_ok" in s else {}),
                "action_preview": s["action"].splitlines()[0][:120],
            }
            for s in r["steps"]
        ]

    min_alloc_vals = [g["guest_ram_alloc_sum_bytes"] for g in win_rows if g.get("guest_ram_alloc_sum_bytes") is not None]
    mean_alloc_vals = min_alloc_vals

    dataset_key = getattr(args, "dataset", "swe-bench")
    summary = {
        "kind": "concurrent_group",
        "dataset": dataset_key,
        "backend": label,
        "backend_kind": driver.spec.kind,
        "backend_params": driver.spec.params,
        "stem": stem,
        "workload_type": get_dataset(dataset_key).workload_type_for(stem),
        "concurrency": conc,
        "image": image,
        "memory_limit": memory,
        "guest_ram_bytes": sessions[0].ram_bytes,
        "vcpus": args.vcpus if driver.spec.kind != "picobox" else 1,
        "template_name": driver.template_names.get(stem),
        "user": args.user,
        "cwd": args.cwd,
        "skip_delays": args.skip_delays,
        "delay_scale": args.delay_scale,
        "interval_sec": args.interval,
        "command_timeout_sec": args.command_timeout,
        "on_timeout": args.on_timeout,
        "run_dir": str(gdir),
        "group_dir_rel": str(gdir.relative_to(batch_dir)),
        "distinct_vmm_pids": distinct_pids,
        "prep_create_wall_sec": round(prep_wall_sec, 3),
        "per_replica_create_sec": create_times,
        "cleanup_sec": round(cleanup_sec, 3),
        "leftover_pids_after_cleanup": leftover_pids,
        "group_wall_sec": round(group_wall, 4),
        "mean_replica_duration_sec": round(statistics.fmean(r["end_rel_sec"] for r in replica_summaries), 4),
        "traj_cpu_total_sec_sum": round(traj_cpu_sum, 4),
        "traj_cpu_user_sec_sum": round(sum(r["traj_cpu_user_sec"] or 0 for r in replica_summaries), 4),
        "traj_cpu_sys_sec_sum": round(sum(r["traj_cpu_sys_sec"] or 0 for r in replica_summaries), 4),
        "mean_replica_traj_cpu_sec": round(statistics.fmean(cpu_vals), 4) if cpu_vals else None,
        "sampler_group_cpu_delta_sec": round(sampler_cpu_delta, 4) if sampler_cpu_delta is not None else None,
        "group_avg_cores_used": round(traj_cpu_sum / group_wall, 3) if group_wall > 0 else None,
        "command_wall_sec_sum_mean_per_replica": round(
            statistics.fmean(r["command_wall_sec_sum"] for r in replica_summaries), 4
        ),
        "command_cpu_sec_sum_total": round(sum(r["command_cpu_sec_sum"] for r in replica_summaries), 4),
        "replicas_completed": sum(1 for r in replica_summaries if r["completed"]),
        "osworld_prepare_failed_replicas": sum(
            1 for r in replica_summaries if r.get("prepare_ok") is False
        ) if dataset_key == "osworld" else None,
        "total_steps_recorded": sum(r["steps_recorded"] for r in replica_summaries),
        "total_rc_zero": sum(r["rc_zero_count"] for r in replica_summaries),
        "total_rc_nonzero": sum(r["rc_nonzero_count"] for r in replica_summaries),
        "total_timeouts": sum(r["timed_out_count"] for r in replica_summaries),
        "peak_sum_rss_bytes": gmax("rss_total_sum_bytes"),
        "peak_sum_pss_bytes": gmax("pss_total_sum_bytes"),
        "peak_sum_guest_ram_rss_bytes": gmax("guest_ram_rss_sum_bytes"),
        "peak_sum_file_region_rss_bytes": gmax("file_region_rss_sum_bytes"),
        "peak_sum_file_region_pss_bytes": gmax("file_region_pss_sum_bytes"),
        "peak_sum_pmem_private_rss_bytes": gmax("pmem_private_rss_sum_bytes"),
        "mean_sum_rss_bytes": round(gmean("rss_total_sum_bytes") or 0),
        "mean_sum_pss_bytes": round(gmean("pss_total_sum_bytes") or 0),
        "mean_sum_guest_ram_rss_bytes": round(gmean("guest_ram_rss_sum_bytes") or 0),
        "mean_sum_file_region_rss_bytes": round(gmean("file_region_rss_sum_bytes") or 0),
        "mean_sum_file_region_pss_bytes": round(gmean("file_region_pss_sum_bytes") or 0),
        "mean_sum_guest_ram_alloc_bytes": round(statistics.fmean(mean_alloc_vals), 1) if mean_alloc_vals else None,
        "min_sum_guest_ram_alloc_bytes": min(min_alloc_vals) if min_alloc_vals else None,
        "at_peak_sum_rss": at_peak_rss,
        "mean_per_replica_peak_rss_mib": round(statistics.fmean(per_rep_peak_rss_mib), 3),
        "mean_per_replica_peak_pss_mib": round(statistics.fmean(per_rep_peak_pss_mib), 3),
        "host_mem_used_baseline_bytes": host_used_base,
        "host_mem_used_peak_delta_mib": round(max(host_used_deltas) / 2**20, 1) if host_used_deltas else None,
        "host_mem_available_min_mib": round(min_host_avail / 2**20, 1) if min_host_avail is not None else None,
        "host_mem_guard_triggered": guard_triggered or abort_event.is_set(),
        "min_host_avail_threshold_mib": args.min_host_avail_mib,
        "ublk_cpu_delta_sec": ublk_cpu_delta,
        "serve_cpu_delta_sec": serve_cpu_delta,
        "total_host_cpu_incl_io_sec": round(traj_cpu_sum + (ublk_cpu_delta or 0.0) + (serve_cpu_delta or 0.0), 2),
        "ublk_rss_max_mib": round(max(ublk_rss_vals) / 2**20, 1) if ublk_rss_vals else None,
        "replicas": replica_table_rows,
        "method": {
            "host_only": "No guest-side sampling. Group sampler reads /proc/<pid>/smaps+stat for all N VMMs each interval, plus /proc/meminfo and shared ublk/serve counters.",
            "memory_sums": "rss_total_sum_bytes and pss_total_sum_bytes sum VMM process RSS/PSS across the N sandboxes. PSS counts shared pages fractionally; RSS counts them in every mapper. Block device page cache outside VMM mappings is reflected in host_mem_used_peak_delta_mib.",
            "cpu_sum": "traj_cpu_total_sec_sum sums per-replica VMM utime+stime deltas between each replica's trajectory start and end after common barrier release.",
        },
    }
    (gdir / "group_summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    print(
        f"[group done] {label} {stem} x{conc}: group_wall={summary['group_wall_sec']:.2f}s "
        f"cpu_sum={summary['traj_cpu_total_sec_sum']:.2f} CPU·s peak_sum_rss={summary['peak_sum_rss_bytes']/2**20:.0f}MiB "
        f"peak_sum_pss={summary['peak_sum_pss_bytes']/2**20:.0f}MiB completed={summary['replicas_completed']}/{conc} "
        f"cleanup={summary['cleanup_sec']:.1f}s leftover={len(leftover_pids)}",
        flush=True,
    )
    return summary


def os_clk_tck():
    import os
    return os.sysconf("SC_CLK_TCK")


def pair_consistency(pg, ag):
    n_s = min(
        min((len(r["steps"]) for r in pg["replicas"]), default=0),
        min((len(r["steps"]) for r in ag["replicas"]), default=0),
    )
    conc = min(pg["concurrency"], ag["concurrency"])
    rc_m = be = tot = 0
    for i in range(n_s):
        for k in range(conc):
            ps = pg["replicas"][k]["steps"][i]
            as_ = ag["replicas"][k]["steps"][i]
            tot += 1
            if ps["rc"] == as_["rc"]:
                rc_m += 1
                if ps.get("stdout_sha256") == as_.get("stdout_sha256") and ps.get("stderr_sha256") == as_.get("stderr_sha256"):
                    be += 1
    return rc_m, be, tot


def detect_tests_run_divergence(pg, ag):
    n_s = min(
        min((len(r["steps"]) for r in pg["replicas"]), default=0),
        min((len(r["steps"]) for r in ag["replicas"]), default=0),
    )
    rx = re.compile(rb"Tests run:\s*(\d+)")
    for i in range(n_s):
        pf = Path(pg["run_dir"]) / "replica_0" / "steps" / f"{i:03d}.stdout"
        af = Path(ag["run_dir"]) / "replica_0" / "steps" / f"{i:03d}.stdout"
        if not pf.is_file() or not af.is_file():
            continue
        pv = rx.findall(pf.read_bytes())
        av = rx.findall(af.read_bytes())
        if pv != av:
            return i, [x.decode() for x in pv], [x.decode() for x in av]
    return None


def within_group_rc_uniformity(g):
    nr = min(len(r["steps"]) for r in g["replicas"]) if g["replicas"] else 0
    same = 0
    for i in range(nr):
        rcs = {r["steps"][i]["rc"] for r in g["replicas"]}
        if len(rcs) == 1:
            same += 1
    return same / nr * 100.0 if nr else None


def build_trace_comparison(stem, labels, groups_by_label, baseline_label, meta_div, dataset=None):
    gs = [groups_by_label[l] for l in labels if l in groups_by_label]
    base = groups_by_label.get(baseline_label) or (gs[0] if gs else None)
    if base is None:
        return {"stem": stem, "backends": {}}
    dataset = dataset or base.get("dataset") or "swe-bench"
    is_osworld = dataset == "osworld"

    def mib_of(v):
        return round(v / 2**20, 2) if v is not None else None

    metrics = {}
    for g in gs:
        metrics[g["backend"]] = {
            "group_wall_sec": g.get("group_wall_sec"),
            "mean_replica_duration_sec": g.get("mean_replica_duration_sec"),
            "traj_cpu_total_sec_sum": g.get("traj_cpu_total_sec_sum"),
            "total_host_cpu_incl_io_sec": g.get("total_host_cpu_incl_io_sec"),
            "command_cpu_sec_sum_total": g.get("command_cpu_sec_sum_total"),
            "peak_sum_rss_mib": mib_of(g.get("peak_sum_rss_bytes")),
            "peak_sum_pss_mib": mib_of(g.get("peak_sum_pss_bytes")),
            "mean_sum_rss_mib": mib_of(g.get("mean_sum_rss_bytes")),
            "mean_sum_pss_mib": mib_of(g.get("mean_sum_pss_bytes")),
            "peak_sum_guest_ram_rss_mib": mib_of(g.get("peak_sum_guest_ram_rss_bytes")),
            "peak_sum_file_region_rss_mib": mib_of(g.get("peak_sum_file_region_rss_bytes")),
            "peak_sum_file_region_pss_mib": mib_of(g.get("peak_sum_file_region_pss_bytes")),
            "host_mem_used_peak_delta_mib": g.get("host_mem_used_peak_delta_mib"),
            "host_mem_available_min_mib": g.get("host_mem_available_min_mib"),
            "ublk_cpu_delta_sec": g.get("ublk_cpu_delta_sec"),
            "serve_cpu_delta_sec": g.get("serve_cpu_delta_sec"),
            "replicas_completed": g.get("replicas_completed"),
            "concurrency": g.get("concurrency"),
            "total_timeouts": g.get("total_timeouts"),
            "osworld_prepare_failed_replicas": g.get("osworld_prepare_failed_replicas"),
            "within_group_rc_uniformity_pct": within_group_rc_uniformity(g),
            "host_mem_guard_triggered": g.get("host_mem_guard_triggered", False),
            "leftover_pids": len(g.get("leftover_pids_after_cleanup") or []),
            "group_dir": g.get("group_dir_rel") or g.get("run_dir"),
        }

    vs_base = {}
    div_reasons = []
    md = (meta_div or {}).get(stem)
    if md:
        div_reasons.append(md if isinstance(md, str) else "; ".join(map(str, md)))

    if is_osworld:
        for l in labels:
            if l not in groups_by_label:
                continue
            g = groups_by_label[l]
            failed = g.get("osworld_prepare_failed_replicas")
            if failed is None:
                failed = sum(1 for r in g.get("replicas", []) if r.get("prepare_ok") is False)
            if failed:
                div_reasons.append(f"{l}: {failed}/{g.get('concurrency')} 副本 OSWorld prepare 未通过（要求 rc=0 且输出 OSWORLD_TASK_PREPARED）")

    for l in labels:
        if l not in groups_by_label:
            continue
        g = groups_by_label[l]
        if l == base["backend"]:
            vs_base[l] = {"rc_match_pct": 100.0, "byte_exact_pct": 100.0, "is_baseline": True}
            continue
        rc_m, be, tot = pair_consistency(base, g)
        rc_pct = 100 * rc_m / tot if tot else None
        be_pct = 100 * be / tot if tot else None
        div = None if is_osworld else detect_tests_run_divergence(base, g)
        div_note = None
        if div:
            idx, bv, cv = div
            div_note = f"第 {idx} 步 Tests run 计数不一致（{base['backend']}={bv} vs {l}={cv}）"
            div_reasons.append(f"{l}: {div_note}")
        p_w, g_w = base["group_wall_sec"], g["group_wall_sec"]
        p_c, g_c = base["traj_cpu_total_sec_sum"], g["traj_cpu_total_sec_sum"]
        p_r, g_r = base["peak_sum_rss_bytes"], g["peak_sum_rss_bytes"]
        p_p, g_p = base["peak_sum_pss_bytes"], g["peak_sum_pss_bytes"]
        p_mp, g_mp = base["mean_sum_pss_bytes"], g["mean_sum_pss_bytes"]
        vs_base[l] = {
            "is_baseline": False,
            "wall_speedup": p_w / g_w if g_w else None,
            "cpu_ratio": p_c / g_c if g_c else None,
            "peak_rss_save_pct": (p_r - g_r) / p_r * 100.0 if p_r else None,
            "peak_pss_save_pct": (p_p - g_p) / p_p * 100.0 if p_p else None,
            "mean_pss_save_pct": (p_mp - g_mp) / p_mp * 100.0 if p_mp else None,
            "rc_match_pct": rc_pct,
            "byte_exact_pct": be_pct,
            "pair_total": tot,
            "divergence": div_note,
        }

    completed_ok = all(g["replicas_completed"] == g["concurrency"] for g in gs)
    guard_ok = not any(g["host_mem_guard_triggered"] for g in gs)
    aggregate_valid = completed_ok and guard_ok and not div_reasons
    return {
        "stem": stem,
        "dataset": dataset,
        "workload_type": base.get("workload_type", "custom"),
        "baseline": base["backend"],
        "backends": metrics,
        "vs_baseline": vs_base,
        "work_divergence": div_reasons,
        "completed_ok": completed_ok,
        "aggregate_valid": aggregate_valid,
    }

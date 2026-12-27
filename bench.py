"""Task runner behind the Makefile. Usage: python bench.py <up|seed|bench|clean> [NAME=value ...]"""
import csv, json, os, statistics, subprocess, sys, time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STAGES = {"0": "stage0-naive"}
SCENARIOS = ["health", "redirect", "mixed"]
LIMITS = {"app": 2, "postgres": 4, "redis": 1, "k6": 7}  # keep in step with cpus: in docker-compose.yml
SERVICES = list(LIMITS)
opts = {"STAGE": "0", "N": "1000000", "MAX_ROWS": "50000000", "RUNS": "3", "DURATION": "10", "VUS": "64"}


def compose(*args, stdin=None, capture=False):
    env = {**os.environ, "STAGE": opts["STAGE"], "MAX_ROWS": opts["MAX_ROWS"]}
    p = subprocess.run(["docker", "compose", *args], cwd=ROOT, env=env, text=True, input=stdin,
                       stdout=subprocess.PIPE if capture else None)
    if p.returncode:
        sys.exit(f"failed: docker compose {' '.join(args)}")
    return p.stdout


def sql(q):
    return compose("exec", "-T", "postgres", "psql", "-U", "bench", "-qAtv", "ON_ERROR_STOP=1", stdin=q, capture=True).strip()


def start_cpu_sampling(delay, window):
    """Each container reads its own cgroup CPU counter twice, `window` seconds apart, while load is steady."""
    read = "cat /proc/uptime /sys/fs/cgroup/cpu.stat"
    script = f"sleep {delay:.1f}; {read}; sleep {window}; {read}"
    return {s: subprocess.Popen(["docker", "compose", "exec", "-T", s, "sh", "-c", script],
                                cwd=ROOT, stdout=subprocess.PIPE, text=True) for s in SERVICES}


def cpu_percent(procs):
    """Average CPU use as % of each container's limit."""
    out = {}
    for s, p in procs.items():
        lines = p.communicate()[0].splitlines()
        up_ = [float(x.split()[0]) for x in lines if x[:1].isdigit()]
        used = [int(x.split()[1]) / 1e6 for x in lines if x.startswith("usage_usec")]
        out[s] = round(100 * (used[1] - used[0]) / (up_[1] - up_[0]) / LIMITS[s])
    return out


def k6(scenario, seconds):
    out = compose("exec", "-T", "k6", "k6", "run", "--quiet", "--no-usage-report", "-e", f"SCENARIO={scenario}",
                  "-e", f"VUS={opts['VUS']}", "-e", f"DURATION={seconds}s", "/k6/bench.js", capture=True)
    return json.loads(out.strip().splitlines()[-1])


def up():
    (ROOT / "codes.txt").touch()  # else Docker creates a directory for the bind mount
    compose("up", "-d", "--build", "--wait", "postgres", "redis", "k6")
    compose("build", "app")


def seed():
    up()
    compose("rm", "-sf", "app")
    compose("run", "--rm", "app", "seed", opts["N"])


def reset(seeded):
    """Same starting point for every run: only seeded rows, and a fresh app process."""
    compose("rm", "-sf", "app")
    sql(f"DELETE FROM links WHERE id > {seeded}; SELECT setval('links_id_seq', {seeded});")
    sql("VACUUM ANALYZE links;")
    sql("CHECKPOINT;")
    compose("up", "-d", "app")
    for _ in range(50):
        p = subprocess.run(["docker", "compose", "exec", "-T", "app", "wget", "-qO-", "http://127.0.0.1:8080/health"],
                           cwd=ROOT, capture_output=True, text=True)
        if p.stdout == "ok":
            return
        time.sleep(0.2)
    sys.exit("app did not become healthy; see: docker compose logs app")


def bench():
    if opts["STAGE"] not in STAGES:
        sys.exit(f"stage {opts['STAGE']} is not built yet; available: {', '.join(STAGES)}")
    if int(opts["DURATION"]) < 5:
        sys.exit("DURATION must be at least 5 seconds")
    stage, seconds = STAGES[opts["STAGE"]], int(opts["DURATION"])
    up()
    codes = ROOT / "codes.txt"
    with codes.open("rb") as f:
        seeded = sum(1 for _ in f)
    if not seeded:
        sys.exit("run the seed first")
    now = datetime.now()
    path = ROOT / "results" / f"stage{opts['STAGE']}-{now:%Y%m%d-%H%M%S}.csv"
    rows = []
    for scenario in SCENARIOS:
        for run in range(1, int(opts["RUNS"]) + 1):
            reset(seeded)
            t0 = time.time()
            k6(scenario, 3)  # warm-up, not recorded
            startup = max(0, time.time() - t0 - 3)
            sampler = start_cpu_sampling(startup + 1, seconds - 3)
            m = k6(scenario, seconds)
            cpu = cpu_percent(sampler)
            lat = m["http_req_duration"]
            row = {"stage": stage, "scenario": scenario, "run": run, "timestamp": now.isoformat(timespec="seconds"),
                   "rows": seeded, "vus": opts["VUS"], "duration_s": seconds,
                   "rps": round(m["http_reqs"]["rate"], 1),
                   "p50_ms": round(lat["med"], 3), "p95_ms": round(lat["p(95)"], 3), "p99_ms": round(lat["p(99)"], 3),
                   "error_rate": round(m["http_req_failed"]["rate"], 5),
                   "read_p50_ms": round(m["read_ms"]["med"], 3) if "read_ms" in m else "",
                   "write_p50_ms": round(m["write_ms"]["med"], 3) if "write_ms" in m else ""}
            for s in SERVICES:
                row[f"{s}_cpu_pct"] = cpu[s]
            rows.append(row)
            with path.open("w", newline="") as f:
                w = csv.DictWriter(f, row.keys())
                w.writeheader()
                w.writerows(rows)
            print(f"{stage} {scenario} run {run}: {row['rps']} req/s, p99 {row['p99_ms']} ms, "
                  f"errors {row['error_rate']:.2%}", flush=True)
    print(f"\nMedian of {opts['RUNS']} runs ({path.name})")
    cols = ["rps", "p50_ms", "p95_ms", "p99_ms", "error_rate", "read_p50_ms", "write_p50_ms"] + [f"{s}_cpu_pct" for s in SERVICES]
    print("scenario".ljust(10) + "".join(c.rjust(18) for c in cols))
    for scenario in SCENARIOS:
        rs = [r for r in rows if r["scenario"] == scenario]
        med = [statistics.median(r[c] for r in rs) if rs[0][c] != "" else "-" for c in cols]
        print(scenario.ljust(10) + "".join(str(v).rjust(18) for v in med))


def clean():
    compose("down", "-v", "--remove-orphans")
    (ROOT / "codes.txt").unlink(missing_ok=True)


if __name__ == "__main__":
    commands = {"up": up, "seed": seed, "bench": bench, "clean": clean}
    if len(sys.argv) < 2 or sys.argv[1] not in commands:
        sys.exit(__doc__)
    for a in sys.argv[2:]:
        k, _, v = a.partition("=")
        if k not in opts:
            sys.exit(f"unknown option {k}; known: {', '.join(opts)}")
        opts[k] = v.replace("_", "")
    commands[sys.argv[1]]()

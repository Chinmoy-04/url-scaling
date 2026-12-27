"""Task runner behind the Makefile.
Usage: python bench.py <up|seed|run|bench|report|clean> [NAME=value ...]"""
import csv, json, os, statistics, subprocess, sys, time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LIMITS = {"app": 2, "postgres": 4, "redis": 1, "k6": 7, "nginx": 2}  # keep in step with docker-compose.yml

# Stage 6. These keep every confirmed write after a crash:
PG_SAFE = {"shared_buffers": "1GB", "effective_cache_size": "3GB", "wal_buffers": "64MB",
           "max_wal_size": "8GB", "checkpoint_timeout": "15min"}  # cost: more disk, slower crash recovery
# This one TRADES DURABILITY FOR SPEED: a crash can lose the last moments of confirmed
# writes (up to about 0.6 s). It cannot corrupt the database. fsync=off and
# full_page_writes=off could, so they are not used.
PG_RISKY = {"synchronous_commit": "off"}
PG_TUNED = " ".join(f"-c {k}={v}" for k, v in {**PG_SAFE, **PG_RISKY}.items())

STAGES = {  # id: (name, needs index on code, Postgres settings, app replicas)
    "0": ("naive", False, "", 1),
    "1": ("pool", False, "", 1),
    "2": ("index+prepared", True, "", 1),
    "3": ("redis", True, "", 1),
    "4": ("local-lru", True, "", 1),
    "5a": ("batch-insert", True, "", 1),
    "5b": ("batch-copy", True, "", 1),
    "5c": ("async-copy", True, "", 1),
    "6a": ("tuned-pg,single-insert", True, PG_TUNED, 1),
    "6b": ("tuned-pg,async-copy", True, PG_TUNED, 1),
    "7": ("3-replicas+nginx", True, PG_TUNED, 3),
}
GROUPS = {"5": ["5a", "5b", "5c"], "6": ["6a", "6b"], "all": list(STAGES)}
opts = {"STAGE": "0", "N": "1000000", "MAX_ROWS": "50000000", "RUNS": "3", "DURATION": "10", "VUS": "64",
        "POOL": "16", "LRU": "100000", "FLUSH_MS": "50", "DIST": "zipf", "SCENARIOS": ""}
env = dict(os.environ)


def use_stage(stage):
    _, _, pg_args, replicas = STAGES[stage]
    env.update(STAGE=stage, PG_ARGS=pg_args, REPLICAS=str(replicas), MAX_ROWS=opts["MAX_ROWS"],
               POOL_SIZE=str(max(1, int(opts["POOL"]) // replicas)),  # replicas share the connections
               LRU_SIZE=opts["LRU"], FLUSH_MS=opts["FLUSH_MS"])


def compose(*args, stdin=None):
    p = subprocess.run(["docker", "compose", *args], cwd=ROOT, env=env, text=True, input=stdin, capture_output=True)
    if p.returncode:
        sys.exit(f"failed: docker compose {' '.join(args)}\n{p.stdout[-2000:]}\n{p.stderr[-2000:]}")
    return p.stdout


def sql(q):
    return compose("exec", "-T", "postgres", "psql", "-U", "bench", "-qAtv", "ON_ERROR_STOP=1", stdin=q).strip()


def containers(stage):
    """(service, index) of every container that takes part in a stage."""
    n = STAGES[stage][3]
    out = [("app", i + 1) for i in range(n)] + [("postgres", 1), ("redis", 1), ("k6", 1)]
    return out + [("nginx", 1)] if n > 1 else out


def start_cpu_sampling(stage, delay, window):
    """Each container reads its own cgroup CPU counter twice, `window` seconds apart, while load is steady."""
    read = "cat /proc/uptime /sys/fs/cgroup/cpu.stat"
    script = f"sleep {delay:.1f}; {read}; sleep {window}; {read}"
    return [(s, subprocess.Popen(["docker", "compose", "exec", "-T", "--index", str(i), s, "sh", "-c", script],
                                 cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True)) for s, i in containers(stage)]


def cpu_percent(procs):
    """Average CPU use as % of each service's limit. Replicas are added together."""
    out = dict.fromkeys(LIMITS, 0.0)
    for s, p in procs:
        lines = p.communicate()[0].splitlines()
        clock = [float(x.split()[0]) for x in lines if x[:1].isdigit()]
        used = [int(x.split()[1]) / 1e6 for x in lines if x.startswith("usage_usec")]
        out[s] += 100 * (used[1] - used[0]) / (clock[1] - clock[0]) / LIMITS[s]
    return {s: round(v) for s, v in out.items()}


def k6(stage, scenario, seconds):
    target = "http://nginx:8080" if STAGES[stage][3] > 1 else "http://app:8080"
    out = compose("exec", "-T", "k6", "k6", "run", "--quiet", "--no-usage-report", "-e", f"SCENARIO={scenario}",
                  "-e", f"TARGET={target}", "-e", f"DIST={opts['DIST']}",
                  "-e", f"VUS={opts['VUS']}", "-e", f"DURATION={seconds}s", "/k6/bench.js")
    return json.loads(out.strip().splitlines()[-1])


def cache_counts(stage):
    total = {"lru": 0, "redis": 0, "db": 0}
    for i in range(STAGES[stage][3]):
        got = json.loads(compose("exec", "-T", "--index", str(i + 1), "app", "wget", "-qO-", "http://127.0.0.1:8080/debug/cache"))
        total = {k: total[k] + got[k] for k in total}
    return total


def up():
    (ROOT / "codes.txt").touch()  # else Docker creates a directory for the bind mount
    compose("build", "app")
    compose("up", "-d", "--wait", "postgres", "redis", "k6")


def seed():
    use_stage("0")
    up()
    compose("rm", "-sf", "app", "nginx")
    print(compose("run", "--rm", "app", "seed", opts["N"]), f"seeded {opts['N']} links; codes are in codes.txt")


def seeded_rows():
    path = ROOT / "codes.txt"
    if not path.exists() or not path.stat().st_size:
        sys.exit("run the seed first")
    with path.open("rb") as f:
        return sum(1 for _ in f)


def reset(stage, seeded):
    """Same starting point for every run: only seeded rows, empty caches, fresh app processes."""
    _, index, _, replicas = STAGES[stage]
    compose("rm", "-sf", "app", "nginx")
    compose("up", "-d", "--wait", "postgres", "redis", "k6")  # restarts Postgres if its settings changed
    sql(f"DELETE FROM links WHERE id > {seeded}; SELECT setval('links_id_seq', {seeded}); DROP INDEX IF EXISTS lab_idx;")
    sql("CREATE UNIQUE INDEX IF NOT EXISTS links_code_idx ON links (code);" if index else
        "DROP INDEX IF EXISTS links_code_idx;")
    sql("VACUUM ANALYZE links;")
    sql("CHECKPOINT;")
    compose("exec", "-T", "redis", "redis-cli", "FLUSHALL")
    compose("up", "-d", "--scale", f"app={replicas}", "app")
    for i in range(replicas):
        for _ in range(50):
            p = subprocess.run(["docker", "compose", "exec", "-T", "--index", str(i + 1), "app", "wget", "-qO-",
                                "http://127.0.0.1:8080/health"], cwd=ROOT, env=env, capture_output=True, text=True)
            if p.stdout == "ok":
                break
            time.sleep(0.2)
        else:
            sys.exit("app did not become healthy; see: docker compose logs app")
    if replicas > 1:
        compose("up", "-d", "--no-deps", "nginx")
        time.sleep(1)


def run():
    """Start one stage and leave it running, to try things by hand."""
    stage = selected()[-1]
    use_stage(stage)
    up()
    reset(stage, seeded_rows())
    print(f"stage {stage} ({STAGES[stage][0]}) is running at http://{'nginx' if STAGES[stage][3] > 1 else 'app'}:8080 "
          "inside the Docker network")


def selected():
    stages = GROUPS.get(opts["STAGE"], [opts["STAGE"]])
    if stages[0] not in STAGES:
        sys.exit(f"unknown stage {opts['STAGE']}; use one of: {', '.join([*STAGES, *GROUPS])}")
    return stages


def measure(stage, scenario, run_no, seeded, stamp):
    seconds = int(opts["DURATION"])
    reset(stage, seeded)
    # Warm-up, not recorded. Stages with caches get longer, so the caches are not measured half empty.
    warmup = 10 if stage >= "3" and scenario in ("redirect", "mixed") else 3
    t0 = time.time()
    warm = k6(stage, scenario, warmup)
    startup = max(0, time.time() - t0 - warmup)
    c0 = cache_counts(stage)
    sampler = start_cpu_sampling(stage, startup + 1, seconds - 3)
    m = k6(stage, scenario, seconds)
    cpu, c1 = cpu_percent(sampler), cache_counts(stage)
    reads = {k: c1[k] - c0[k] for k in c1}
    lat, total = m["http_req_duration"], sum(reads.values())
    row = {"stage": f"stage{stage}-{STAGES[stage][0]}", "scenario": scenario, "run": run_no, "timestamp": stamp,
           "rows": seeded, "vus": opts["VUS"], "duration_s": seconds,
           "rps": round(m["http_reqs"]["rate"], 1),
           "p50_ms": round(lat["med"], 3), "p95_ms": round(lat["p(95)"], 3), "p99_ms": round(lat["p(99)"], 3),
           "error_rate": round(m["http_req_failed"]["rate"], 5),
           "read_p50_ms": round(m["read_ms"]["med"], 3) if "read_ms" in m else "",
           "write_p50_ms": round(m["write_ms"]["med"], 3) if "write_ms" in m else ""}
    row |= {f"{s}_cpu_pct": cpu[s] for s in LIMITS}
    row |= {"lru_hit_pct": round(100 * reads["lru"] / total, 1) if total else "",
            "redis_hit_pct": round(100 * reads["redis"] / total, 1) if total else ""}
    # Stop the app cleanly, then check that every write it confirmed is in Postgres.
    confirmed = sum(int(x["written"]["count"]) for x in (warm, m) if "written" in x)
    if confirmed:
        compose("stop", "app")
        row["lost_writes"] = confirmed - int(sql(f"SELECT count(*) FROM links WHERE id > {seeded}"))
    else:
        row["lost_writes"] = ""
    return row


def bench():
    if int(opts["DURATION"]) < 5:
        sys.exit("DURATION must be at least 5 seconds")
    stages, seeded = selected(), seeded_rows()
    use_stage(stages[0])
    up()
    # Runs with changed settings are experiments: they go to a subfolder that the report ignores.
    changed = [f"{k.lower()}{opts[k]}" for k in ("POOL", "LRU", "FLUSH_MS", "DIST", "VUS") if opts[k] != DEFAULTS[k]]
    folder = ROOT / "results" / "experiments" if changed or opts["SCENARIOS"] else ROOT / "results"
    folder.mkdir(parents=True, exist_ok=True)
    for stage in stages:
        use_stage(stage)
        now = datetime.now()
        path = folder / ("-".join([f"stage{stage}", *changed, f"{now:%Y%m%d-%H%M%S}"]) + ".csv")
        # The write-only scenario starts at stage 4, the "before" for the write path in stages 5 and 6.
        scenarios = opts["SCENARIOS"].split(",") if opts["SCENARIOS"] else \
            ["health", "redirect", "mixed"] + (["write"] if stage >= "4" else [])
        rows = []
        for scenario in scenarios:
            for n in range(1, int(opts["RUNS"]) + 1):
                row = measure(stage, scenario, n, seeded, now.isoformat(timespec="seconds"))
                rows.append(row)
                with path.open("w", newline="\n") as f:
                    w = csv.DictWriter(f, row.keys(), lineterminator="\n")
                    w.writeheader()
                    w.writerows(rows)
        print_medians(path, scenarios, rows)


def print_medians(path, scenarios, rows):
    cols = {"rps": "req/s", "p50_ms": "p50", "p95_ms": "p95", "p99_ms": "p99", "error_rate": "errors",
            "read_p50_ms": "read p50", "write_p50_ms": "write p50", "app_cpu_pct": "app%", "postgres_cpu_pct": "pg%",
            "redis_cpu_pct": "redis%", "k6_cpu_pct": "k6%", "nginx_cpu_pct": "nginx%",
            "lru_hit_pct": "lru hit", "redis_hit_pct": "redis hit", "lost_writes": "lost"}
    print(f"\n{rows[0]['stage']}: median of {opts['RUNS']} runs ({path.relative_to(ROOT)})")
    print("scenario".ljust(9) + "".join(c.rjust(10) for c in cols.values()))
    for scenario in scenarios:
        rs = [r for r in rows if r["scenario"] == scenario]
        med = [round(statistics.median(r[c] for r in rs), 3) if rs[0][c] != "" else "-" for c in cols]
        print(scenario.ljust(9) + "".join(str(v).rjust(10) for v in med), flush=True)


def report():
    import report as r
    r.main()


def clean():
    use_stage("0")
    compose("down", "-v", "--remove-orphans")
    (ROOT / "codes.txt").unlink(missing_ok=True)


if __name__ == "__main__":
    commands = {"up": up, "seed": seed, "run": run, "bench": bench, "report": report, "clean": clean}
    if len(sys.argv) < 2 or sys.argv[1] not in commands:
        sys.exit(__doc__)
    DEFAULTS = dict(opts)
    for a in sys.argv[2:]:
        k, _, v = a.partition("=")
        if k not in opts:
            sys.exit(f"unknown option {k}; known: {', '.join(opts)}")
        opts[k] = v.replace("_", "") if k in ("N", "MAX_ROWS") else v
    if sys.argv[1] == "up":
        use_stage("0")
    commands[sys.argv[1]]()

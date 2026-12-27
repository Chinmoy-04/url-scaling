# url-scaling

A URL shortener that is made faster one stage at a time, on one machine, to see where
each bottleneck is and what each fix is worth. It runs entirely in Docker Compose.

**Status: stage 0 is built and measured.** Stages 1 to 7 are not built yet.

## Setup

You need Docker and Python 3. Go and k6 run in containers.

```
make seed N=1000000     # build, start, insert 1M links, write codes.txt
make bench STAGE=0      # 3 runs per scenario, prints the median, saves a CSV in results/
make clean              # remove the containers, all volumes and codes.txt
```

On Windows without `make`, use `.\make` in PowerShell: `make.cmd` accepts the same arguments.

| Option | Default | Meaning |
|---|---|---|
| `STAGE` | 0 | Stage to run |
| `N` | 1000000 | Links to seed (`make seed` recreates the table) |
| `MAX_ROWS` | 50000000 | Cap on stored rows; at the cap `POST /shorten` returns 507 |
| `RUNS` | 3 | Runs per scenario |
| `DURATION` | 10 | Seconds measured per run, after a 3 s warm-up |
| `VUS` | 64 | Concurrent k6 clients |

`make clean` frees the space inside Docker, but Docker Desktop's virtual disk file on
Windows may not shrink by itself.

## How it is measured

| Container | CPUs | CPU set |
|---|---|---|
| app | 2 | 0-1 |
| Postgres 16 | 4 | 2-5 |
| Redis 7 (idle until stage 3) | 1 | 6 |
| k6 | 7 | 8-14 |

- The limits are for a 16-thread machine. With fewer threads, change `cpus` and `cpuset` in
  `docker-compose.yml` and `LIMITS` in `bench.py`.
- Scenarios: `health` (no database, the ceiling), `redirect` (random codes from `codes.txt`)
  and `mixed` (90% redirects, 10% shortens).
- Before every run, rows written by the previous run are deleted, the table is vacuumed and
  the app is restarted.
- Each client sends its next request when the last one is answered. Throughput and latency
  are therefore linked: 64 clients / req/s = average latency.
- The CPU columns are each container's use as a percentage of its own limit.
- CPU sets apply inside Docker's Linux VM. Windows can still move the VM's threads between
  physical cores, so expect some noise between runs.

## Results

Machine: Ryzen 7 250 (8 cores, 16 threads), 31 GB RAM (15 GB for Docker), Windows 11,
Docker Desktop on WSL2. 1M links, 64 clients, median of 3 runs of 10 s.

| Stage | Scenario | req/s | p50 ms | p95 ms | p99 ms | Errors | App CPU | Postgres CPU | k6 CPU |
|---|---|---|---|---|---|---|---|---|---|
| 0 | health | 84,336 | 0.57 | 1.83 | 2.96 | 0% | 92% | 1% | 80% |
| 0 | redirect | 64.6 | 1,009 | 1,166 | 1,229 | 0% | 8% | 100% | 1% |
| 0 | mixed | 70.6 | 985 | 1,158 | 1,259 | 0% | 8% | 100% | 1% |

The database scenarios complete only about 650 to 700 requests per run, so their p99 rests on
a handful of samples.

### Stage 0: naive baseline

Every request opens a new Postgres connection, runs one query and closes it. `code` has no
index.

**Bottleneck: Postgres CPU, spent on full table scans.** Each redirect reads all 1M rows
(`EXPLAIN ANALYZE`: a parallel sequential scan, about 22 ms using three processes on an idle
server). With 64 clients waiting for 4 CPUs, that becomes about 1 s per request. The app is
92% busy in `health` but only 8% busy here.

The new connection is the second cost: about 6 ms, measured with one client and `pgbench -C`.
Writes need no scan, so their median is about 152 ms, spent competing with the scans for CPU.

To separate the two costs, one extra 10 s redirect run used the same code with a temporary
index on `code`. It reached 596 req/s with a p99 of 150 ms. This was a single run and is not
in `results/`.

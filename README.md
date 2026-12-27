# url-scaling

A URL shortener that is made faster one stage at a time, on one machine, to see where
each bottleneck is and what each fix is worth. It runs entirely in Docker Compose.

![Requests per second and p99 latency at each stage](results/report.png)

**In short:** redirects went from 57 to 29,900 requests per second (stage 4), and writes from
11,700 to 53,200 (stage 5c). Nearly all of the read gain came from one index. Two popular
"improvements" did not pay off here: Redis gained nothing, and several replicas made it slower.

## Setup

You need Docker and Python 3. Go and k6 run in containers.

```
make seed N=1000000     # build, start, insert 1M links, write codes.txt
make bench STAGE=2      # 3 runs per scenario, prints the median, saves a CSV in results/
make bench STAGE=all    # every stage; took about 45 minutes here
make report             # results/report.png and results/summary.md (needs matplotlib)
make run STAGE=4        # start one stage and leave it running, to try things by hand
make clean              # remove the containers, all volumes and codes.txt
```

On Windows without `make`, use `.\make` in PowerShell: `make.cmd` accepts the same arguments.

| Option | Default | Meaning |
|---|---|---|
| `STAGE` | 0 | `0` to `4`, `5a` `5b` `5c`, `6a` `6b`, `7`, or `5`, `6`, `all` for groups |
| `N` | 1000000 | Links to seed (`make seed` recreates the table) |
| `MAX_ROWS` | 50000000 | Cap on stored rows; at the cap `POST /shorten` returns 507 |
| `RUNS` | 3 | Runs per scenario |
| `DURATION` | 10 | Seconds measured per run, after the warm-up |
| `VUS` | 64 | Concurrent k6 clients |
| `POOL` | 16 | Postgres connections, shared between replicas |
| `LRU` | 100000 | Links in the in-process cache |
| `FLUSH_MS` | 50 | How often the async queue is saved |
| `DIST` | zipf | Which links are requested: `zipf` (a few are very popular) or `uniform` |
| `SCENARIOS` | all | For example `redirect,write` |

Benchmarks with a changed `POOL`, `LRU`, `FLUSH_MS`, `DIST`, `VUS` or `SCENARIOS` are saved in
`results/experiments/`, and the report ignores them.

`make clean` frees the space inside Docker, but Docker Desktop's virtual disk file on
Windows may not shrink by itself.

## How it is measured

| Container | CPUs | CPU set |
|---|---|---|
| app | 2 | 0-1 |
| Postgres 16 | 4 | 2-5 |
| Redis 7 (idle until stage 3) | 1 | 6 |
| nginx (stage 7 only) | shares the app's 2 | 0-1 |
| k6 | 7 | 8-14 |

- The limits are for a 16-thread machine. With fewer threads, change `cpus` and `cpuset` in
  `docker-compose.yml` and `LIMITS` in `bench.py`.
- Scenarios: `health` (no database, the ceiling), `redirect` (random codes from `codes.txt`),
  `mixed` (90% redirects, 10% shortens) and, from stage 4, `write` (shortens only).
- Codes are picked with a Zipf-like distribution, as real links are: a few get most of the
  traffic. This matters a lot for caches, see stage 4.
- Before every run, rows written by the previous run are deleted, the table is vacuumed, Redis
  is emptied and the app is restarted. The warm-up is 3 s, or 10 s for reads from stage 3 on,
  so that caches are not measured half empty.
- After every run that writes, the app is stopped cleanly and the rows in Postgres are compared
  with the writes it confirmed. The difference was 0 in every run.
- Each client sends its next request when the last one is answered. Throughput and latency
  are therefore linked: 64 clients / req/s = average latency.
- The CPU columns are each container's use as a percentage of its own limit.
- CPU sets apply inside Docker's Linux VM. Windows can still move the VM's threads between
  physical cores, so expect some noise between runs.
- **The machine slowed down during the long run.** `health` runs the same code in stages 0 to 6,
  yet fell from about 90,000 to 75,000 req/s from stage 5c on. So differences below about 20%
  between early and late stages mean nothing, and the text below does not rely on any.

## Results

Machine: Ryzen 7 250 (8 cores, 16 threads), 31 GB RAM (15 GB for Docker), Windows 11,
Docker Desktop on WSL2. 1M links, 64 clients, median of 3 runs of 10 s, no errors in any run.
Every column, including CPU use and cache hits, is in [results/summary.md](results/summary.md).

| Stage | Redirect req/s | p99 ms | Mixed req/s | p99 ms | Write req/s | p99 ms | Bottleneck for redirects |
|---|---|---|---|---|---|---|---|
| 0 New connection per request | 57 | 1,438 | 61 | 1,499 | | | Postgres CPU: full scans |
| 1 Connection pool | 76 | 945 | 84 | 916 | | | Postgres CPU: full scans |
| 2 Index, prepared statements | 23,828 | 5.0 | 19,965 | 6.8 | | | App CPU |
| 3 Redis | 21,255 | 6.9 | 19,334 | 7.7 | | | App CPU |
| 4 In-process LRU | 29,900 | 8.4 | 23,832 | 9.6 | 11,704 | 11.0 | App CPU |
| 5a Batched `INSERT` | 29,319 | 8.5 | 27,545 | 8.1 | 30,110 | 4.4 | App CPU |
| 5b Batched `COPY` | 27,177 | 9.2 | 24,843 | 9.6 | 20,970 | 4.8 | App CPU |
| 5c Async queue, `COPY` | 26,856 | 9.2 | 26,938 | 9.4 | 53,213 | 4.7 | App CPU |
| 6a Tuned Postgres, single `INSERT` | 24,813 | 10.1 | 20,778 | 11.6 | 19,284 | 6.1 | App CPU |
| 6b Tuned Postgres, async `COPY` | 23,740 | 10.9 | 23,270 | 11.0 | 48,527 | 5.2 | App CPU |
| 7 Three replicas behind nginx | 8,977 | 13.7 | 8,924 | 16.0 | 8,890 | 27.1 | App and nginx CPU |

Each stage keeps the changes before it, except 6a, which goes back to one `INSERT` per request
to show what the Postgres settings do alone.

### Stage 0: naive baseline

Every request opens a new connection, and `code` has no index, so each redirect reads all 1M
rows. That scan keeps up to three processes busy for about 22 ms, and 64 clients compete for 4
CPUs. A new connection costs about 6 ms more.

### Stage 1: connection pool

**A small win (57 to 76 req/s), because it fixes the wrong bottleneck.** Postgres is still at
100% scanning the table. The pool matters later: with an index but *no* pool, a single test run
gave 588 req/s, against 23,828 with both.

The pool size came from a sweep, 3 runs of 5 s each:

| Connections | Stage 1 req/s | Stage 2 req/s | Stage 2 p99 ms |
|---|---|---|---|
| 4 | 57 | 13,416 | 6.9 |
| 8 | 66 | 18,113 | 6.7 |
| **16** | 72 | 22,424 | **5.2** |
| 32 | 76 | 23,897 | 6.5 |

16 is four per Postgres CPU. One per CPU is too few, because a connection also sits idle while
its answer travels and the app handles it. 32 is 7% faster but has a worse p99.

### Stage 2: index and prepared statements

**The biggest win: 76 to 23,828 req/s, about 310 times.** Postgres goes straight to the row
instead of reading a million. Prepared statements also save parsing and planning each time; the
two were not measured apart, but no 300x gain could come from planning. The bottleneck moves to
the app's 2 CPUs, and stays there.

### Stage 3: Redis cache-aside

**No gain (23,828 to 21,255 req/s), even though 76% of reads hit the cache.** Redis did its
job: Postgres CPU fell from 56% to 16%. But Postgres was no longer the bottleneck. For the app,
asking Redis costs about as much CPU as asking Postgres for one indexed row, and a miss now
costs three trips instead of one. Redis helps when the database is what is struggling.

### Stage 4: in-process LRU

**A gain of 25% over stage 2 (29,900 req/s), with a worse p99 (5.0 to 8.4 ms).** 77% of reads
are answered from the app's own memory, without a network trip. The rest go through all three
layers, and those make up the p99.

This depends entirely on some links being popular. With `DIST=uniform` only 10% of reads hit,
and stage 4 is *slower* than having no cache: 11,151 req/s against 20,254 for stage 2.

### Stage 5: write path

One `INSERT` per request means one transaction and one wait for the disk per link.

- **5a, batched `INSERT`: 11,704 to 30,110 writes/s.** Whatever is waiting is saved together, so
  many links share one disk wait. Clients still wait until their link is stored.
- **5b, `COPY`: slower here, 20,970.** At most 64 clients wait at once, so batches are tiny, and
  `COPY` needs extra round trips to start. It is built for thousands of rows at a time.
- **5c, async queue: 53,213.** The app answers at once and saves every 50 ms with `COPY`, now in
  large batches. **The price:** a crash loses links that were already confirmed, up to 50 ms
  of them or more if the queue is long. A normal shutdown saves the queue first.

### Stage 6: Postgres tuning

| Setting | Value | Trades durability? |
|---|---|---|
| `synchronous_commit` | `off` | **YES. A crash can lose the last ~0.6 s of confirmed writes.** It cannot corrupt data |
| `shared_buffers` | 1GB | No |
| `effective_cache_size` | 3GB | No, only advice for the planner |
| `wal_buffers` | 64MB | No |
| `max_wal_size` | 8GB | No, but uses more disk and recovers more slowly after a crash |
| `checkpoint_timeout` | 15min | No, but recovers more slowly after a crash |

`fsync=off` and `full_page_writes=off` are faster still, but a crash can **corrupt the whole
database**, so they are not used.

- **6a: 11,704 to 19,284 writes/s** compared with stage 4. Commits no longer wait for the disk.
- **6b: no gain over 5c** (48,527 against 53,213, within the drift). The queue had already
  removed the disk wait, so tuning had nothing left to fix. Pick one, not both.

### Stage 7: replicas behind nginx

**It hurts: 23,740 to 8,977 req/s.** nginx and three replicas share the 2 CPUs that one app had,
and nginx must receive and resend every request. Replicas add processes, not CPU. Each also has
its own LRU, so in-process hits fall from 76% to 62%.

Single 5 s `health` runs to find the cause:

| Setup | req/s |
|---|---|
| nginx and 3 replicas on 2 CPUs | 13,795 |
| nginx and 1 replica on 2 CPUs | 19,262 |
| nginx on 2 extra CPUs, 3 replicas | 36,386 |

One Go process already uses every CPU it gets. Replicas are for more machines, for surviving a
crash and for deploying without downtime. There is also a new bug to know about: a link created
on one replica can return 404 from another until it is flushed (up to about 50 ms).

## Summary

**Biggest win:** the index on `code`, 310 times more redirects. For writes, batching: 2.6 times
with full durability, 4.5 times with the async queue.

**The bottleneck moved once.** In stages 0 and 1 it was Postgres CPU. From stage 2 on it was the
app's 2 CPUs, which is why everything that only relieved Postgres did little for reads.

**To go 10 times further** (about 300,000 redirects/s). These are estimates from the numbers
above, not measurements:

- **App CPU:** stage 4 serves about 15,000 redirects/s per CPU, so about 20 CPUs. That means
  several machines, and there replicas do help.
- **Cheaper requests:** `health` reaches about 45,000 req/s per CPU, so each redirect still costs
  three times the minimum. A higher LRU hit rate, or batching Redis calls, would close part of it.
- **Load generator:** k6 used 3.6 CPUs to send 30,000 req/s, so it would need about 36.
- **Database:** Postgres used about 20% of 4 CPUs for cache misses, so 10 times as many needs
  about 8 CPUs, or read replicas.
- **Best of all, skip the app:** a CDN can answer popular redirects before they reach it.

## Limits of this experiment

- Everything runs on one machine, so network time between services is close to zero. On a real
  network, an in-process cache would look better.
- All the data fits in memory. With 50M rows, disk reads would matter and caches would help more.
- Each client waits for its answer before sending again, so an overload shows up as lower req/s
  and not as an ever-growing queue.
- If Redis goes down, each read waits up to 0.2 s before using Postgres. A real service would stop
  asking Redis for a while (a circuit breaker).

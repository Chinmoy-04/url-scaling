package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math/rand/v2"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"sync/atomic"
	"syscall"
	"time"

	lru "github.com/hashicorp/golang-lru/v2"
	"github.com/jackc/pgx/v5"
	"github.com/redis/go-redis/v9"
)

const alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

// Seeded codes have 7 characters, so these never collide with them. With 10 characters,
// two new codes are very unlikely to collide even at 50M rows.
func newCode() string {
	b := make([]byte, 10)
	for i := range b {
		b[i] = alphabet[rand.IntN(62)]
	}
	return string(b)
}

func envInt(name string) int64 {
	n, err := strconv.ParseInt(os.Getenv(name), 10, 64)
	if err != nil {
		log.Fatalf("%s: %v", name, err)
	}
	return n
}

// buildStore stacks the parts that a stage uses. The returned func runs at shutdown.
func buildStore(ctx context.Context, stage, dsn string) (store, func()) {
	nothing := func() {}
	if stage == "0" {
		return naive{dsn}, nothing
	}
	db, err := newPool(ctx, dsn, int32(envInt("POOL_SIZE")), stage != "1")
	if err != nil {
		log.Fatal(err)
	}
	var st store = pooled{db}
	if stage == "1" || stage == "2" {
		return st, nothing
	}
	// A cache must fail fast: give up after 100 ms, without retries, and ask Postgres instead.
	st = redisCache{st, redis.NewClient(&redis.Options{Addr: os.Getenv("REDIS_ADDR"),
		DialTimeout: 100 * time.Millisecond, ReadTimeout: 100 * time.Millisecond, WriteTimeout: 100 * time.Millisecond,
		MaxRetries: -1, DialerRetries: 1})}
	if stage == "3" {
		return st, nothing
	}
	local, err := lru.New[string, string](int(envInt("LRU_SIZE")))
	if err != nil {
		log.Fatal(err)
	}
	st = localCache{st, local}

	var w *writer
	switch stage {
	case "4", "6a": // 6a changes only Postgres settings
		return st, nothing
	case "5a":
		w = newWriter(st, insertBatch(db), 0, nil)
	case "5b":
		w = newWriter(st, copyBatch(db), 0, nil)
	case "5c", "6b", "7":
		w = newWriter(st, copyBatch(db), time.Duration(envInt("FLUSH_MS"))*time.Millisecond, local)
	default:
		log.Fatalf("unknown stage %q", stage)
	}
	return w, w.close
}

func main() {
	dsn := os.Getenv("DATABASE_URL")
	maxRows := envInt("MAX_ROWS")
	if len(os.Args) == 3 && os.Args[1] == "seed" {
		seed(dsn, os.Args[2], maxRows)
		return
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()

	c, err := pgx.Connect(ctx, dsn)
	if err != nil {
		log.Fatal(err)
	}
	var n int64
	if err := c.QueryRow(ctx, "SELECT count(*) FROM links").Scan(&n); err != nil {
		log.Fatal("run the seed first: ", err)
	}
	c.Close(ctx)
	// How many rows this process may add. Replicas share what is left under the cap.
	budget := max(0, maxRows-n) / envInt("REPLICAS")
	var added atomic.Int64

	st, closeStore := buildStore(ctx, os.Getenv("STAGE"), dsn)

	mux := http.NewServeMux()
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, r *http.Request) {
		io.WriteString(w, "ok")
	})
	mux.HandleFunc("GET /debug/cache", func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprintf(w, `{"lru":%d,"redis":%d,"db":%d}`+"\n", lruHits.Load(), redisHits.Load(), dbReads.Load())
	})
	mux.HandleFunc("GET /{code}", func(w http.ResponseWriter, r *http.Request) {
		url, err := st.get(r.Context(), r.PathValue("code"))
		switch {
		case errors.Is(err, errNotFound):
			http.NotFound(w, r)
		case err != nil:
			http.Error(w, err.Error(), http.StatusInternalServerError)
		default:
			w.Header().Set("Location", url)
			w.WriteHeader(http.StatusFound)
		}
	})
	mux.HandleFunc("POST /shorten", func(w http.ResponseWriter, r *http.Request) {
		var in struct {
			URL string `json:"url"`
		}
		if json.NewDecoder(http.MaxBytesReader(w, r.Body, 8192)).Decode(&in) != nil || in.URL == "" {
			http.Error(w, `want {"url": "..."}`, http.StatusBadRequest)
			return
		}
		if added.Add(1) > budget {
			added.Add(-1)
			http.Error(w, "MAX_ROWS reached", http.StatusInsufficientStorage)
			return
		}
		code := newCode()
		if err := st.put(r.Context(), code, in.URL); err != nil {
			added.Add(-1)
			http.Error(w, err.Error(), http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]string{"code": code})
	})

	srv := &http.Server{Addr: ":8080", Handler: mux}
	go func() {
		if err := srv.ListenAndServe(); !errors.Is(err, http.ErrServerClosed) {
			log.Fatal(err)
		}
	}()
	log.Println("stage", os.Getenv("STAGE"), "listening on :8080, rows:", n)
	<-ctx.Done()
	// Finish open requests first, so nothing is added to the write queue while it drains.
	sctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := srv.Shutdown(sctx); err != nil {
		log.Println("shutdown: ", err)
		return
	}
	closeStore()
}

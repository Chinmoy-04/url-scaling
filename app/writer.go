package main

import (
	"context"
	"log"
	"time"

	lru "github.com/hashicorp/golang-lru/v2"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

const maxBatch = 10000

type link struct {
	code, url string
	done      chan error // nil when nobody waits for the result
}

type flushFunc func(ctx context.Context, batch []link) error

// Stage 5a: one INSERT for the whole batch.
func insertBatch(db *pgxpool.Pool) flushFunc {
	return func(ctx context.Context, batch []link) error {
		codes, urls := make([]string, len(batch)), make([]string, len(batch))
		for i, l := range batch {
			codes[i], urls[i] = l.code, l.url
		}
		_, err := db.Exec(ctx, "INSERT INTO links (code, long_url) SELECT * FROM unnest($1::text[], $2::text[])", codes, urls)
		return err
	}
}

// Stage 5b: the same batch sent with COPY.
func copyBatch(db *pgxpool.Pool) flushFunc {
	return func(ctx context.Context, batch []link) error {
		_, err := db.CopyFrom(ctx, pgx.Identifier{"links"}, []string{"code", "long_url"},
			pgx.CopyFromSlice(len(batch), func(i int) ([]any, error) {
				return []any{batch[i].code, batch[i].url}, nil
			}))
		return err
	}
}

// writer sends all writes through one goroutine that saves them in batches.
type writer struct {
	store
	queue    chan link
	flush    flushFunc
	stopped  chan struct{}
	interval time.Duration              // 0: callers wait until their batch is stored
	recent   *lru.Cache[string, string] // async only: serve links that are not stored yet
}

func newWriter(s store, flush flushFunc, interval time.Duration, recent *lru.Cache[string, string]) *writer {
	w := &writer{store: s, queue: make(chan link, 100000), flush: flush,
		stopped: make(chan struct{}), interval: interval, recent: recent}
	go w.run()
	return w
}

func (w *writer) put(ctx context.Context, code, url string) error {
	if w.interval == 0 {
		done := make(chan error, 1)
		w.queue <- link{code, url, done}
		return <-done
	}
	// Stage 5c: answer now, store later. A crash loses whatever is still queued.
	// When the queue is full this blocks, which slows clients instead of using more memory.
	w.recent.Add(code, url)
	w.queue <- link{code, url, nil}
	return nil
}

func (w *writer) run() {
	defer close(w.stopped)
	batch := make([]link, 0, maxBatch)
	for first := range w.queue {
		batch = append(batch[:0], first)
		if w.interval == 0 {
			// Take what is already waiting. Batches grow while the previous one is being saved.
			for len(batch) < maxBatch && len(w.queue) > 0 {
				batch = append(batch, <-w.queue)
			}
		} else {
			timer := time.After(w.interval)
		collect:
			for len(batch) < maxBatch {
				select {
				case l, ok := <-w.queue:
					if !ok {
						break collect
					}
					batch = append(batch, l)
				case <-timer:
					break collect
				}
			}
		}
		err := w.flush(context.Background(), batch)
		if err != nil {
			log.Printf("flush failed, %d links not stored: %v", len(batch), err)
		}
		for _, l := range batch {
			if l.done != nil {
				l.done <- err
			}
		}
	}
}

// close stores what is still queued. Call it only after the last put has returned.
func (w *writer) close() {
	close(w.queue)
	<-w.stopped
}

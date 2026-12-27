package main

import (
	"context"
	"errors"
	"sync/atomic"
	"time"

	lru "github.com/hashicorp/golang-lru/v2"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

var errNotFound = errors.New("not found")

// store is what each stage implements.
type store interface {
	get(ctx context.Context, code string) (string, error)
	put(ctx context.Context, code, url string) error
}

// Where reads were answered, shown at /debug/cache.
var lruHits, redisHits, dbReads atomic.Int64

// Stage 0: open a new connection for every request.
type naive struct{ dsn string }

func (s naive) get(ctx context.Context, code string) (url string, err error) {
	c, err := pgx.Connect(ctx, s.dsn)
	if err != nil {
		return "", err
	}
	defer c.Close(context.Background())
	dbReads.Add(1)
	err = c.QueryRow(ctx, "SELECT long_url FROM links WHERE code = $1", code).Scan(&url)
	if errors.Is(err, pgx.ErrNoRows) {
		err = errNotFound
	}
	return url, err
}

func (s naive) put(ctx context.Context, code, url string) error {
	c, err := pgx.Connect(ctx, s.dsn)
	if err != nil {
		return err
	}
	defer c.Close(context.Background())
	_, err = c.Exec(ctx, "INSERT INTO links (code, long_url) VALUES ($1, $2)", code, url)
	return err
}

// Stage 1: borrow a connection from a pool. Stage 2 uses the same code with prepared
// statements (see newPool) and an index on code (created by bench.py).
type pooled struct{ db *pgxpool.Pool }

func newPool(ctx context.Context, dsn string, size int32, prepared bool) (*pgxpool.Pool, error) {
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		return nil, err
	}
	cfg.MaxConns = size
	if !prepared {
		// pgx prepares statements by default; this makes Postgres parse and plan every time.
		cfg.ConnConfig.DefaultQueryExecMode = pgx.QueryExecModeExec
	}
	return pgxpool.NewWithConfig(ctx, cfg)
}

func (s pooled) get(ctx context.Context, code string) (url string, err error) {
	dbReads.Add(1)
	err = s.db.QueryRow(ctx, "SELECT long_url FROM links WHERE code = $1", code).Scan(&url)
	if errors.Is(err, pgx.ErrNoRows) {
		err = errNotFound
	}
	return url, err
}

func (s pooled) put(ctx context.Context, code, url string) error {
	_, err := s.db.Exec(ctx, "INSERT INTO links (code, long_url) VALUES ($1, $2)", code, url)
	return err
}

// Stage 3: cache-aside. Look in Redis; on a miss read Postgres and fill Redis.
// If Redis fails, requests still work, only slower.
type redisCache struct {
	store
	rdb *redis.Client
}

func (s redisCache) get(ctx context.Context, code string) (string, error) {
	if url, err := s.rdb.Get(ctx, code).Result(); err == nil {
		redisHits.Add(1)
		return url, nil
	}
	url, err := s.store.get(ctx, code)
	if err == nil {
		s.rdb.Set(ctx, code, url, time.Hour)
	}
	return url, err
}

// Stage 4: the most recently used links, in this process's own memory.
type localCache struct {
	store
	lru *lru.Cache[string, string]
}

func (s localCache) get(ctx context.Context, code string) (string, error) {
	if url, ok := s.lru.Get(code); ok {
		lruHits.Add(1)
		return url, nil
	}
	url, err := s.store.get(ctx, code)
	if err == nil {
		s.lru.Add(code, url)
	}
	return url, err
}

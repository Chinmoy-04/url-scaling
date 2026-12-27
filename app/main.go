package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log"
	"math/rand/v2"
	"net/http"
	"os"
	"strconv"
	"sync/atomic"

	"github.com/jackc/pgx/v5"
)

const alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

var errNotFound = errors.New("not found")

// store is what each stage implements.
type store interface {
	get(ctx context.Context, code string) (string, error)
	put(ctx context.Context, code, url string) error
}

// Stage 0: open a new connection for every request.
type naive struct{ dsn string }

func (s naive) get(ctx context.Context, code string) (url string, err error) {
	c, err := pgx.Connect(ctx, s.dsn)
	if err != nil {
		return "", err
	}
	defer c.Close(context.Background())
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

// Seeded codes have 7 characters, so 8-character codes never collide with them.
func newCode() string {
	b := make([]byte, 8)
	for i := range b {
		b[i] = alphabet[rand.IntN(62)]
	}
	return string(b)
}

func main() {
	dsn := os.Getenv("DATABASE_URL")
	maxRows, err := strconv.ParseInt(os.Getenv("MAX_ROWS"), 10, 64)
	if err != nil {
		log.Fatal("MAX_ROWS: ", err)
	}
	if len(os.Args) == 3 && os.Args[1] == "seed" {
		seed(dsn, os.Args[2], maxRows)
		return
	}

	var st store
	switch stage := os.Getenv("STAGE"); stage {
	case "0":
		st = naive{dsn}
	default:
		log.Fatalf("stage %q is not implemented", stage)
	}

	// Rows already stored count towards the cap; the runner restarts the app for every run.
	ctx := context.Background()
	c, err := pgx.Connect(ctx, dsn)
	if err != nil {
		log.Fatal(err)
	}
	var rows atomic.Int64
	var n int64
	if err := c.QueryRow(ctx, "SELECT count(*) FROM links").Scan(&n); err != nil {
		log.Fatal("run the seed first: ", err)
	}
	rows.Store(n)
	c.Close(ctx)

	mux := http.NewServeMux()
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, r *http.Request) {
		io.WriteString(w, "ok")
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
		if rows.Add(1) > maxRows {
			http.Error(w, "MAX_ROWS reached", http.StatusInsufficientStorage)
			return
		}
		code := newCode()
		if err := st.put(r.Context(), code, in.URL); err != nil {
			rows.Add(-1)
			http.Error(w, err.Error(), http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]string{"code": code})
	})
	log.Println("listening on :8080, rows:", n)
	log.Fatal(http.ListenAndServe(":8080", mux))
}

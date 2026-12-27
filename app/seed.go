package main

import (
	"bufio"
	"context"
	"fmt"
	"log"
	"os"
	"strconv"

	"github.com/jackc/pgx/v5"
)

// seedCode maps i to a unique, scattered 7-character code. The multiplier is
// coprime with 62^7, so two different i values never give the same code.
func seedCode(i int64) string {
	const space = 62 * 62 * 62 * 62 * 62 * 62 * 62
	x := i * 1000003 % space
	b := make([]byte, 7)
	for k := range b {
		b[k] = alphabet[x%62]
		x /= 62
	}
	return string(b)
}

// seed recreates the table with n links and writes their codes to codes.txt.
func seed(dsn, arg string, maxRows int64) {
	n, err := strconv.ParseInt(arg, 10, 64)
	if err != nil || n < 1 || n > maxRows {
		log.Fatalf("N must be between 1 and MAX_ROWS (%d)", maxRows)
	}
	ctx := context.Background()
	c, err := pgx.Connect(ctx, dsn)
	if err != nil {
		log.Fatal(err)
	}
	defer c.Close(ctx)

	// No index on code yet: that is stage 2.
	if _, err := c.Exec(ctx, `DROP TABLE IF EXISTS links;
		CREATE TABLE links (id bigserial PRIMARY KEY, code text NOT NULL, long_url text NOT NULL)`); err != nil {
		log.Fatal(err)
	}
	f, err := os.Create("/data/codes.txt")
	if err != nil {
		log.Fatal(err)
	}
	w := bufio.NewWriterSize(f, 1<<20)
	var i int64
	_, err = c.CopyFrom(ctx, pgx.Identifier{"links"}, []string{"code", "long_url"},
		pgx.CopyFromFunc(func() ([]any, error) {
			if i == n {
				return nil, nil
			}
			i++
			code := seedCode(i)
			fmt.Fprintln(w, code)
			return []any{code, fmt.Sprintf("https://example.com/articles/%d?ref=bench", i)}, nil
		}))
	if err != nil {
		log.Fatal(err)
	}
	if err := w.Flush(); err != nil {
		log.Fatal(err)
	}
	if err := f.Close(); err != nil {
		log.Fatal(err)
	}
	if _, err := c.Exec(ctx, "VACUUM ANALYZE links"); err != nil {
		log.Fatal(err)
	}
	log.Printf("seeded %d links", n)
}

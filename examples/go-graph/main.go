// SPDX-License-Identifier: MIT OR Apache-2.0
package main

import (
	"context"
	"crypto/rand"
	"embed"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io/fs"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"sync"
	"syscall"
	"time"

	"github.com/DocumentDrivenDX/truss/hosts/go"
	"github.com/DocumentDrivenDX/truss/hosts/go/local"
	"github.com/jackc/pgx/v5"
)

//go:embed docs.catalog
var bundle []byte

//go:embed web
var site embed.FS

type workspace struct {
	ID   string
	Port int
}

func openWorkspace(dir string, port int) (workspace, error) {
	var ws workspace
	if err := os.MkdirAll(dir, 0700); err != nil {
		return ws, err
	}
	name := filepath.Join(dir, "workspace.json")
	data, err := os.ReadFile(name)
	if errors.Is(err, os.ErrNotExist) {
		if port == 0 {
			port = 7341
		}
		ws = workspace{rand.Text(), port}
		data, err = json.Marshal(ws)
		if err == nil {
			err = os.WriteFile(name, data, 0600)
		}
	} else if err == nil {
		err = json.Unmarshal(data, &ws)
		if port != 0 && port != ws.Port {
			return ws, fmt.Errorf("workspace already uses port %d", ws.Port)
		}
	}
	if err == nil && (!filepath.IsLocal(ws.ID) || filepath.Base(ws.ID) != ws.ID || ws.Port <= 0 || ws.Port > 65535) {
		err = errors.New("invalid workspace")
	}
	return ws, err
}

func main() {
	dir := flag.String("dir", "", "workspace directory outside the repository")
	port := flag.Int("port", 0, "port for a new workspace (default 7341)")
	flag.Parse()
	if *dir == "" {
		log.Fatal("supply -dir with a workspace directory")
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	if err := serve(ctx, *dir, *port); err != nil {
		log.Fatal(err)
	}
}

func serve(ctx context.Context, dir string, port int) error {
	ws, err := openWorkspace(dir, port)
	if err != nil {
		return err
	}
	address := fmt.Sprintf("127.0.0.1:%d", ws.Port)
	ln, err := net.Listen("tcp4", address)
	if err != nil {
		return err
	}
	defer ln.Close()
	c, err := truss.OpenCatalog(bundle, truss.CatalogOptions{})
	if err != nil {
		return err
	}
	store, err := local.Open(ctx, local.Options{Dir: filepath.Join(dir, ws.ID), Catalog: c})
	if err != nil {
		return err
	}
	defer func() {
		if err := store.Close(); err != nil {
			log.Print(err)
		}
	}()
	if err := replace(ctx, store, false); err != nil {
		return err
	}

	mux := http.NewServeMux()
	root, _ := fs.Sub(site, "web")
	mux.Handle("GET /", http.FileServerFS(root))
	mux.HandleFunc("GET /workspace", func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, ws.ID) })
	mux.HandleFunc("GET /assets", func(w http.ResponseWriter, r *http.Request) {
		paths := []string{"/", "/workspace"}
		fs.WalkDir(root, ".", func(path string, d fs.DirEntry, err error) error {
			if err == nil && !d.IsDir() && path != "index.html" {
				paths = append(paths, "/"+path)
			}
			return err
		})
		json.NewEncoder(w).Encode(paths)
	})
	mux.HandleFunc("GET /sync", func(w http.ResponseWriter, r *http.Request) { stream(store, w, r) })
	var mu sync.Mutex
	revised := false
	mux.HandleFunc("POST /revise", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Origin") != "http://"+address {
			http.Error(w, "wrong origin", 403)
			return
		}
		mu.Lock()
		defer mu.Unlock()
		if err := replace(r.Context(), store, !revised); err != nil {
			http.Error(w, err.Error(), 500)
			return
		}
		revised = !revised
		w.WriteHeader(http.StatusNoContent)
	})
	srv := http.Server{ReadHeaderTimeout: 5 * time.Second, WriteTimeout: 30 * time.Second, Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Host != address {
			http.Error(w, "wrong host", 400)
			return
		}
		mux.ServeHTTP(w, r)
	})}
	done := make(chan error, 1)
	go func() { done <- srv.Serve(ln) }()
	fmt.Println("http://" + address)
	select {
	case err := <-done:
		return err
	case <-ctx.Done():
		return srv.Close()
	}
}

// A row is provisional until both Changes and the read transaction succeed.
func stream(store *local.Store, w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/x-ndjson")
	w.Header().Set("Cache-Control", "no-store")
	enc := json.NewEncoder(w)
	count := 0
	var position string
	err := store.Read(r.Context(), func(tx pgx.Tx) error {
		var err error
		position, err = store.Graph().Changes(r.Context(), tx, r.URL.Query().Get("after"), func(ch truss.Change) error {
			if err := enc.Encode(ch); err != nil {
				return err
			}
			count++
			return http.NewResponseController(w).Flush()
		})
		return err
	})
	if err != nil {
		var reset *truss.StartOverError
		if count == 0 && errors.As(err, &reset) {
			w.WriteHeader(http.StatusConflict)
			return
		}
		log.Print(err)
		if count == 0 {
			w.WriteHeader(http.StatusInternalServerError)
		}
		return
	}
	enc.Encode(map[string]any{"position": position, "items": count})
}

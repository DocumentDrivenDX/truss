// SPDX-License-Identifier: MIT OR Apache-2.0
package main

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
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

func saveWorkspace(dir string, ws workspace) error {
	file, err := os.CreateTemp(dir, ".workspace-")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	writeErr := json.NewEncoder(file).Encode(ws)
	if err := errors.Join(writeErr, file.Close()); err != nil {
		return err
	}
	return os.Link(file.Name(), filepath.Join(dir, "workspace.json"))
}

func listenWorkspace(dir string, port int) (workspace, net.Listener, error) {
	var ws workspace
	if err := os.MkdirAll(dir, 0700); err != nil {
		return ws, nil, err
	}
	data, err := os.ReadFile(filepath.Join(dir, "workspace.json"))
	fresh := errors.Is(err, os.ErrNotExist)
	if fresh {
		if port == 0 {
			port = 7341
		}
		ws = workspace{rand.Text(), port}
		err = nil
	} else if err == nil {
		err = json.Unmarshal(data, &ws)
		if port != 0 && port != ws.Port {
			return ws, nil, fmt.Errorf("workspace already uses port %d", ws.Port)
		}
	}
	if err == nil && (!filepath.IsLocal(ws.ID) || filepath.Base(ws.ID) != ws.ID || ws.Port <= 0 || ws.Port > 65535) {
		err = errors.New("invalid workspace")
	}
	if err != nil {
		return ws, nil, err
	}
	ln, err := net.Listen("tcp4", fmt.Sprintf("127.0.0.1:%d", ws.Port))
	if err == nil && fresh {
		if err = saveWorkspace(dir, ws); err != nil {
			ln.Close()
			return ws, nil, err
		}
	}
	return ws, ln, err
}

func main() {
	dir := flag.String("dir", "", "workspace directory outside the repository")
	cache := flag.String("cache", "", "private PostgreSQL cache directory (defaults to the user cache)")
	port := flag.Int("port", 0, "port for a new workspace (default 7341)")
	flag.Parse()
	if *dir == "" {
		log.Fatal("supply -dir with a workspace directory")
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	if err := serve(ctx, *dir, *cache, *port); err != nil {
		log.Fatal(err)
	}
}

func serve(ctx context.Context, dir, cache string, port int) error {
	ws, ln, err := listenWorkspace(dir, port)
	if err != nil {
		return err
	}
	address := fmt.Sprintf("127.0.0.1:%d", ws.Port)
	defer ln.Close()
	c, err := truss.OpenCatalog(bundle, truss.CatalogOptions{})
	if err != nil {
		return err
	}
	store, err := local.Open(ctx, local.Options{Dir: filepath.Join(dir, ws.ID), Cache: cache, Catalog: c})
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
	paths := []string{"/", "/workspace", "/favicon.ico"}
	hash := sha256.New()
	if err := fs.WalkDir(root, ".", func(path string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		data, err := fs.ReadFile(root, path)
		if err != nil {
			return err
		}
		fmt.Fprintf(hash, "%s\x00%x\n", path, sha256.Sum256(data))
		if path != "index.html" && path != "sw.js" {
			paths = append(paths, "/"+path)
		}
		return nil
	}); err != nil {
		return err
	}
	worker, err := fs.ReadFile(root, "sw.js")
	if err != nil {
		return err
	}
	mux.Handle("GET /", http.FileServerFS(root))
	mux.HandleFunc("GET /favicon.ico", func(w http.ResponseWriter, r *http.Request) {
		http.ServeFileFS(w, r, root, "favicon.svg")
	})
	mux.HandleFunc("GET /sw.js", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		w.Header().Set("Cache-Control", "no-cache")
		fmt.Fprintf(w, "const key = 'fieldnotes-%x'\n%s", hash.Sum(nil), worker)
	})
	mux.HandleFunc("GET /workspace", func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, ws.ID) })
	mux.HandleFunc("GET /assets", func(w http.ResponseWriter, r *http.Request) {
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

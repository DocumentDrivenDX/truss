// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build (linux && (amd64 || arm64)) || (darwin && arm64)

package local

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/url"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
	"golang.org/x/sys/unix"
)

const (
	admin     = "truss_local_admin"
	registrar = "truss_local_registrar"
	graphUser = "truss_local_graph"
	database  = "truss_local"
)

type launchRecord struct {
	Version                   int
	Nonce, Boot, Dir, Program string
	DataID, ProgramID         fileID
	StartupFailed             bool `json:"StartupFailed,omitempty"`
	bootstrap                 bool
}

func (l launchRecord) data() string   { return filepath.Join(l.Dir, "data") }
func (l launchRecord) socket() string { return "/tmp/truss-" + l.Nonce }

type servingRecord struct {
	Version             int
	Nonce, Birth, Epoch string
}

type processSignal struct {
	close func()
	fast  func() error
}

type child struct {
	pid  int
	done chan struct{}
	err  error // published by closing done
}

func startChild(program string, args []string, lock, log *os.File) (*child, error) {
	cmd := exec.Command(program, args...)
	cmd.Env = []string{"LANG=C", "LC_ALL=C", "TZ=UTC", "PATH=/usr/bin:/bin"}
	cmd.Stdout, cmd.Stderr = log, log
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	cmd.ExtraFiles = []*os.File{lock}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	p := &child{pid: cmd.Process.Pid, done: make(chan struct{})}
	go func() {
		p.err = cmd.Wait()
		close(p.done)
	}()
	return p, nil
}

func peerAuth() (map[string]string, error) {
	account, err := user.LookupId(strconv.Itoa(os.Geteuid()))
	if err != nil {
		return nil, err
	}
	// pg_ident.conf uses double quotes for whitespace, and reserves a leading slash for regex.
	if strings.ContainsAny(account.Username, "\"\r\n\\") || strings.HasPrefix(account.Username, "/") {
		return nil, errors.New("truss local: OS account name cannot be represented in a peer map")
	}
	hba := "local all all peer map=truss_local\n"
	ident := ""
	for _, role := range []string{admin, registrar, graphUser} {
		ident += fmt.Sprintf("truss_local \"%s\" %s\n", account.Username, role)
	}
	return map[string]string{"pg_hba.conf": hba, "pg_ident.conf": ident}, nil
}

func initialize(ctx context.Context, g generation, server string, lock *os.File) error {
	if err := runInitdb(ctx, g, server, lock, "initdb", "-U", admin, "--locale=C", "--encoding=UTF8",
		"--auth-local=peer", "--auth-host=reject", "--no-instructions", "--no-sync"); err != nil {
		return err
	}
	files, err := peerAuth()
	if err != nil {
		return err
	}
	for name, content := range files {
		if err := os.WriteFile(filepath.Join(g.path, "data", name), []byte(content), 0600); err != nil {
			return err
		}
	}
	return nil
}

func runInitdb(ctx context.Context, g generation, server string, lock *os.File, phase string, args ...string) error {
	log, err := openRegular(filepath.Join(g.path, phase+".log"), unix.O_CREAT|unix.O_EXCL|unix.O_WRONLY)
	if err != nil {
		return err
	}
	defer log.Close()
	args = append(args, "-D", filepath.Join(g.path, "data"))
	p, err := startChild(filepath.Join(server, "bin", "initdb"), args, lock, log)
	if err != nil {
		return err
	}
	checkpoint(phase)
	select {
	case <-p.done:
		if p.err != nil {
			return fmt.Errorf("%s (see %s): %w", phase, log.Name(), p.err)
		}
		return nil
	case <-ctx.Done():
		// Initdb has no socket. Its inherited lock guards the temporary
		// directory until the child exits and is reaped.
		return ctx.Err()
	}
}

func spawn(g generation, server, boot string, lock *os.File) (launchRecord, *child, error) {
	id := nonce()
	l := launchRecord{Version: 2, Nonce: id, Boot: boot, Dir: g.path,
		Program: filepath.Join(server, "bin", "postgres"), bootstrap: g.temp}
	if err := privateDir(l.data(), false); err != nil {
		return l, nil, err
	}
	files, err := peerAuth()
	if err != nil {
		return l, nil, err
	}
	for name, content := range files {
		path := filepath.Join(l.data(), name)
		got, err := readFile(path, 4096)
		if err != nil || string(got) != content {
			return l, nil, refuse("unclear_state", path)
		}
	}
	data, err := os.Stat(l.data())
	if err != nil {
		return l, nil, err
	}
	program, err := os.Lstat(l.Program)
	if err != nil {
		return l, nil, err
	}
	l.DataID, l.ProgramID = identity(data), identity(program)
	if err := privateDir(filepath.Join(g.path, "runs"), true); err != nil {
		return l, nil, err
	}
	run := filepath.Join(g.path, "runs", id)
	if err := os.Mkdir(run, 0700); err != nil {
		return l, nil, err
	}
	// pgx must parse a service when PGSERVICE is set, so supply our own
	// empty service instead of consulting the caller's configuration.
	if err := os.WriteFile(filepath.Join(run, "pg_service.conf"), []byte("[truss_local]\n"), 0600); err != nil {
		return l, nil, err
	}
	if err := syncPath(filepath.Join(run, "pg_service.conf")); err != nil {
		return l, nil, err
	}
	if err := syncPath(run); err != nil {
		return l, nil, err
	}
	if err := syncPath(filepath.Dir(run)); err != nil {
		return l, nil, err
	}
	log, err := openRegular(filepath.Join(run, "server.log"), unix.O_CREAT|unix.O_EXCL|unix.O_WRONLY)
	if err != nil {
		return l, nil, err
	}
	defer log.Close()
	if err := record(filepath.Join(g.path, "launch.json"), &l); err != nil {
		return l, nil, err
	}
	phase, fsync := "final", "on"
	if g.temp {
		phase, fsync = "bootstrap", "off"
	}
	checkpoint(phase + " launch")
	if err := os.Mkdir(l.socket(), 0700); err != nil {
		return l, nil, err
	}
	if err := privateDir(l.socket(), false); err != nil {
		return l, nil, err
	}
	p, err := startChild(l.Program, []string{
		"-D", l.data(), "-p", "5432", "-k", l.socket(),
		"-c", "listen_addresses=", "-c", "unix_socket_permissions=0700",
		"-c", "hba_file=" + filepath.Join(l.data(), "pg_hba.conf"), "-c", "ident_file=" + filepath.Join(l.data(), "pg_ident.conf"),
		"-c", "TimeZone=UTC", "-c", "fsync=" + fsync, "-c", "full_page_writes=on", "-c", "synchronous_commit=on",
		"-c", "shared_buffers=8MB", "-c", "io_method=sync",
	}, lock, log)
	if err == nil {
		lock.Close()
		checkpoint(phase + " spawn")
	} else {
		removeSocket(l)
	}
	return l, p, err
}

func loadLaunch(g generation) (launchRecord, error) {
	var saved struct {
		launchRecord
		Data string // The canonical data path in version 1.
	}
	path := filepath.Join(g.path, "launch.json")
	if err := readRecord(path, &saved); err != nil {
		return launchRecord{}, err
	}
	l := saved.launchRecord
	l.bootstrap = g.temp
	if l.Version == 1 {
		if saved.Data != filepath.Join(g.path, "data") {
			return l, refuse("unclear_state", path)
		}
		l.Dir = g.path
	}
	if (l.Version != 1 && l.Version != 2) || !hexNonce.MatchString(l.Nonce) || l.Boot == "" ||
		l.Dir != g.path || !filepath.IsAbs(l.Program) || filepath.Clean(l.Program) != l.Program ||
		l.DataID.Inode == 0 || l.ProgramID.Inode == 0 {
		return l, refuse("unclear_state", path)
	}
	return l, nil
}

func readPID(l launchRecord) (int, error) {
	if err := privateDir(l.data(), false); err != nil {
		return 0, err
	}
	raw, err := readFile(filepath.Join(l.data(), "postmaster.pid"), 8192)
	if err != nil {
		return 0, err
	}
	lines := strings.Split(string(raw), "\n")
	// PostgreSQL fills the PID file in stages during startup.
	if len(lines) < 7 || lines[4] == "" {
		return 0, errNotReady
	}
	pid, err := strconv.Atoi(lines[0])
	if err != nil || pid <= 1 || lines[1] != l.data() || lines[3] != "5432" || lines[4] != l.socket() || lines[5] != "" {
		return 0, fmt.Errorf("%w: postmaster.pid does not identify this launch", refuse("unclear_state", l.data()))
	}
	return pid, nil
}

var errNotReady = errors.New("truss local: postmaster is not ready")
var errWrongPeer = errors.New("truss local: socket peer mismatch")

func connect(ctx context.Context, l launchRecord, db, role string, pid int, pinSettings bool) (*pgx.Conn, error) {
	cfg, err := connectionConfig(l, db, role, pid, pinSettings)
	if err != nil {
		return nil, err
	}
	return pgx.ConnectConfig(ctx, cfg.ConnConfig)
}

func connectionConfig(l launchRecord, db, role string, pid int, pinSettings bool) (*pgxpool.Config, error) {
	// pgx requires ParseConfig. Override service and routing environment settings,
	// then replace its runtime parameters and provide the only allowed dial path.
	run := filepath.Join(l.Dir, "runs", l.Nonce)
	for _, path := range []string{filepath.Dir(run), run} {
		if err := privateDir(path, false); err != nil {
			return nil, err
		}
	}
	service := filepath.Join(run, "pg_service.conf")
	data, err := readFile(service, 32)
	if err != nil || string(data) != "[truss_local]\n" {
		return nil, refuse("unclear_state", service)
	}
	values := url.Values{
		"host": {"/tmp"}, "port": {"5432"}, "dbname": {"postgres"}, "user": {admin},
		"password": {"unused"}, "sslmode": {"disable"}, "sslnegotiation": {"postgres"},
		"service": {"truss_local"}, "servicefile": {service},
		"target_session_attrs": {"any"}, "connect_timeout": {"0"},
	}
	pool, err := pgxpool.ParseConfig("postgresql:///?" + values.Encode())
	if err != nil {
		return nil, err
	}
	cfg := pool.ConnConfig
	cfg.Host, cfg.Database, cfg.User, cfg.Password = l.socket(), db, role, ""
	cfg.RuntimeParams = map[string]string{}
	if pinSettings {
		cfg.RuntimeParams["timezone"] = "UTC"
		cfg.RuntimeParams["synchronous_commit"] = "on"
		cfg.RuntimeParams["default_transaction_isolation"] = "read committed"
	}
	cfg.DialFunc = func(ctx context.Context, _, _ string) (net.Conn, error) {
		if err := privateDir(l.socket(), false); err != nil {
			return nil, err
		}
		dialer := net.Dialer{}
		conn, err := dialer.DialContext(ctx, "unix", filepath.Join(l.socket(), ".s.PGSQL.5432"))
		if err != nil {
			return nil, err
		}
		raw, err := conn.(*net.UnixConn).SyscallConn()
		var match bool
		if err == nil {
			err = raw.Control(func(fd uintptr) { match = peerMatches(int(fd), pid) })
		}
		if err != nil || !match {
			conn.Close()
			return nil, errWrongPeer
		}
		return conn, nil
	}
	return pool, nil
}

type serverProof struct {
	conn   *pgx.Conn
	signal processSignal
	pid    int
	birth  string
}

func (p serverProof) close() {
	p.signal.close()
	closeConn(p.conn)
}

func prove(ctx context.Context, l launchRecord, boot string, expectedPID int) (_ serverProof, err error) {
	if l.Boot != boot {
		return serverProof{}, refuse("unclear_state", l.data())
	}
	pid, err := readPID(l)
	if err != nil {
		if os.IsNotExist(err) {
			return serverProof{}, errNotReady
		}
		return serverProof{}, err
	}
	if expectedPID != 0 && pid != expectedPID {
		return serverProof{}, fmt.Errorf("%w: child PID does not match postmaster.pid", refuse("unclear_state", l.data()))
	}
	sig, err := pinProcess(pid)
	if err != nil {
		return serverProof{}, errNotReady
	}
	defer func() {
		if err != nil {
			sig.close()
		}
	}()
	birth, err := processBirth(pid)
	if err != nil {
		return serverProof{}, errNotReady
	}
	exe, err := programIdentity(pid, l.Program)
	if err != nil || exe != l.ProgramID {
		return serverProof{}, refuse("unclear_state", l.Program)
	}
	info, err := os.Lstat(l.data())
	if err != nil || identity(info) != l.DataID {
		return serverProof{}, fmt.Errorf("%w: data identity differs from the launch record", refuse("unclear_state", l.data()))
	}
	db := database
	if l.bootstrap {
		db = "postgres"
	}
	conn, err := connect(ctx, l, db, admin, pid, false)
	if err != nil {
		var pg *pgconn.PgError
		switch {
		case ctx.Err() != nil:
			return serverProof{}, ctx.Err()
		case errors.Is(err, errWrongPeer):
			return serverProof{}, refuse("unclear_state", l.socket())
		case errors.Is(err, os.ErrNotExist), errors.Is(err, unix.ECONNREFUSED),
			errors.Is(err, unix.ECONNRESET), errors.Is(err, unix.EPIPE), errors.Is(err, io.EOF),
			// pgx reports a socket closed during the startup read as unexpected EOF.
			errors.Is(err, io.ErrUnexpectedEOF),
			errors.As(err, &pg) && postmasterStopping(pg):
			return serverProof{}, errNotReady
		default:
			return serverProof{}, err
		}
	}
	proof := serverProof{conn, sig, pid, birth}
	defer func() {
		if err != nil {
			_ = conn.Close(ctx)
		}
	}()
	var settingsOK bool
	err = conn.QueryRow(ctx, `SELECT current_setting('data_directory') = $1
		AND current_setting('unix_socket_directories') = $2 AND current_setting('listen_addresses') = ''
		AND current_setting('port') = '5432' AND current_setting('TimeZone') = 'UTC'
		AND (current_setting('fsync') = 'on' OR $3::boolean) AND current_setting('full_page_writes') = 'on'
		AND current_setting('synchronous_commit') = 'on'
		AND pg_size_bytes(current_setting('shared_buffers')) = 8388608
		AND current_setting('io_method') = 'sync'`, l.data(), l.socket(), l.bootstrap).Scan(&settingsOK)
	if err != nil {
		return serverProof{}, err
	}
	if !settingsOK {
		return serverProof{}, fmt.Errorf("%w: postmaster settings differ from the launch record", refuse("unclear_state", l.data()))
	}
	if current, err := processBirth(pid); err != nil || current != birth {
		return serverProof{}, fmt.Errorf("%w: process birth changed during proof", refuse("unclear_state", l.data()))
	}
	return proof, nil
}

func postmasterStopping(err *pgconn.PgError) bool {
	return err.Code == "57P01" || err.Code == "57P02" || err.Code == "57P03"
}

type startupExit struct {
	log string
	err error
}

func (e *startupExit) Error() string {
	return fmt.Sprintf("truss local: postgres exited during startup (see %s): %v", e.log, e.err)
}

func waitReady(ctx context.Context, l launchRecord, boot string, p *child) (_ serverProof, err error) {
	ctx, cancel := context.WithTimeoutCause(ctx, lifecycleTimeout, ErrLifecycleTimeout)
	defer cancel()
	defer func() { err = lifecycleError(ctx, err) }()
	exited := func() error {
		return &startupExit{log: filepath.Join(filepath.Dir(l.data()), "runs", l.Nonce, "server.log"), err: p.err}
	}
	for {
		select {
		case <-p.done:
			return serverProof{}, exited()
		default:
		}
		proof, err := prove(ctx, l, boot, p.pid)
		if err == nil {
			return proof, nil
		}
		select {
		case <-p.done:
			return serverProof{}, exited()
		default:
		}
		if !errors.Is(err, errNotReady) {
			return serverProof{}, err
		}
		if err := pause(ctx); err != nil {
			return serverProof{}, err
		}
	}
}

func removeSocket(l launchRecord) {
	if privateDir(l.socket(), false) == nil {
		_ = os.Remove(l.socket()) // succeeds only for an empty directory
	}
}

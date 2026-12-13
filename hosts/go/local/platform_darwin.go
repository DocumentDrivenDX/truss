// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build darwin && arm64

package local

import (
	"bytes"
	"encoding/binary"
	"errors"
	"fmt"
	"os"
	"syscall"
	"unsafe"

	"golang.org/x/sys/unix"
)

func localStorage(path string) error {
	var st unix.Statfs_t
	if err := unix.Statfs(path, &st); err != nil {
		return err
	}
	kind := unix.ByteSliceToString(st.Fstypename[:])
	if st.Flags&unix.MNT_LOCAL == 0 || (kind != "apfs" && kind != "hfs") {
		return refuse("storage", path)
	}
	return nil
}

func executableStorage(path string) error {
	var st unix.Statfs_t
	if err := unix.Statfs(path, &st); err != nil {
		return err
	}
	if st.Flags&unix.MNT_NOEXEC != 0 {
		return refuse("storage", path)
	}
	return nil
}

func bootID() (string, error) {
	return unix.Sysctl("kern.bootsessionuuid")
}

func processBirth(pid int) (string, error) {
	p, err := unix.SysctlKinfoProc("kern.proc.pid", pid)
	if err != nil {
		if errors.Is(unix.Kill(pid, 0), unix.ESRCH) {
			return "", os.ErrNotExist
		}
		return "", err
	}
	const zombie = 5
	start := p.Proc.P_starttime
	if p.Proc.P_stat == zombie || p.Proc.P_pid != int32(pid) || start.Sec == 0 {
		return "", os.ErrNotExist
	}
	return fmt.Sprintf("%d.%06d", start.Sec, start.Usec), nil
}

func procPath(pid int) (string, error) {
	const procInfoCallPIDInfo, procPIDPathInfo = 2, 11
	var buf [4096]byte
	// unix.Syscall6 issues a supervisor call. On darwin/arm64, Go 1.27.5
	// passes these arguments in registers. That is not the variadic C
	// function syscall(), whose extra arguments are passed on the stack.
	// A linkname to syscall.syscall6 was tried on Go 1.27.5 and is not
	// needed: this call returns 0 and writes a NUL-terminated vnode path.
	_, _, err := unix.Syscall6(unix.SYS_PROC_INFO, procInfoCallPIDInfo, uintptr(pid), procPIDPathInfo,
		0, uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)))
	if err != 0 {
		return "", err
	}
	path, _, _ := bytes.Cut(buf[:], []byte{0})
	if len(path) == 0 {
		return "", syscall.EINVAL
	}
	return string(path), nil
}

// processFootprint is the resident size from proc_taskinfo. On this platform
// it stays within a few megabytes of the physical footprint and does not
// include the dyld shared cache.
func processFootprint(pid int) (uint64, bool) {
	if pid <= 0 {
		return 0, false
	}
	const procInfoCallPIDInfo, procPIDTaskInfo = 2, 4
	var buf [256]byte
	_, _, err := unix.Syscall6(unix.SYS_PROC_INFO, procInfoCallPIDInfo, uintptr(pid), procPIDTaskInfo,
		0, uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)))
	if err != 0 {
		return 0, false
	}
	// proc_taskinfo.pti_resident_size is the second uint64.
	return binary.LittleEndian.Uint64(buf[8:16]), true
}

func programIdentity(pid int, program string) (fileID, error) {
	path, err := procPath(pid)
	if err != nil {
		return fileID{}, err
	}
	// proc_info reports the vnode path. An ancestor such as /tmp or /var can
	// make that differ from the path used to start the program while both
	// names still identify the same file.
	st, statErr := os.Stat(program)
	if statErr != nil {
		return fileID{}, statErr
	}
	if path != program {
		live, liveErr := os.Stat(path)
		if liveErr != nil || !os.SameFile(st, live) {
			return fileID{}, refuse("unclear_state", program)
		}
	}
	return identity(st), nil
}

func peerMatches(fd, pid int) bool {
	cred, err := unix.GetsockoptXucred(fd, unix.SOL_LOCAL, unix.LOCAL_PEERCRED)
	if err != nil || int(cred.Uid) != os.Geteuid() {
		return false
	}
	peer, err := unix.GetsockoptInt(fd, unix.SOL_LOCAL, unix.LOCAL_PEERPID)
	if err != nil {
		return false
	}
	if peer == pid {
		return true
	}
	p, err := unix.SysctlKinfoProc("kern.proc.pid", peer)
	return err == nil && int(p.Eproc.Ppid) == pid && int(p.Eproc.Ucred.Uid) == os.Geteuid()
}

func pinProcess(pid int) (processSignal, error) {
	birth, err := processBirth(pid)
	if err != nil {
		return processSignal{}, err
	}
	return processSignal{
		close: func() {},
		fast: func() error {
			if current, err := processBirth(pid); err != nil || current != birth {
				return os.ErrNotExist
			}
			return unix.Kill(pid, unix.SIGINT)
		},
	}, nil
}

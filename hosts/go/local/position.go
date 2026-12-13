// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build (linux && (amd64 || arm64)) || (darwin && arm64)

package local

import (
	"context"
	"encoding/binary"
	"errors"
	"hash/crc32"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/DocumentDrivenDX/pgserver/go"
	"github.com/jackc/pgx/v5"
)

// PostgreSQL 18 ControlFileData layout on 64-bit little-endian platforms
// (linux/amd64, linux/arm64, darwin/arm64), from src/include/catalog/pg_control.h.
// PostgreSQL bumps PG_CONTROL_VERSION whenever ControlFileData changes.
const (
	pgControlFileSize   = 8192
	pgControlVersion18  = 1800
	pgDBStateShutdowned = 1
	pgFloatFormatValue  = 1234567.0
	pgMaxAlign          = 8

	pgControlOffSystemID         = 0
	pgControlOffVersion          = 8
	pgControlOffState            = 16
	pgControlOffTime             = 24
	pgControlOffCheckPoint       = 32
	pgControlOffRedo             = 40
	pgControlOffThisTLI          = 48
	pgControlOffPrevTLI          = 52
	pgControlOffFullPageWrites   = 56
	pgControlOffNextXid          = 64
	pgControlOffCheckPointTime   = 104
	pgControlOffMinRecoveryPoint = 136
	pgControlOffMinRecoveryTLI   = 144
	pgControlOffBackupStartPoint = 152
	pgControlOffBackupEndPoint   = 160
	pgControlOffBackupEndReq     = 168
	pgControlOffMaxAlign         = 204
	pgControlOffFloatFormat      = 208
	pgControlOffCRC              = 292
)

var crc32cTable = crc32.MakeTable(crc32.Castagnoli)

type controlData struct {
	systemID            uint64
	version             uint32
	state               uint32
	time                int64
	checkPoint          uint64
	redo                uint64
	thisTLI             uint32
	prevTLI             uint32
	fullPageWrites      bool
	nextXid             uint64
	checkPointTime      int64
	minRecoveryPoint    uint64
	minRecoveryPointTLI uint32
	backupStartPoint    uint64
	backupEndPoint      uint64
	backupEndRequired   bool
}

type restartProof struct {
	epoch   string
	nextXid uint64
}

func readControlData(dataDir string) (controlData, bool) {
	globalDir := filepath.Join(dataDir, "global")
	if privateDir(globalDir, false) != nil {
		return controlData{}, false
	}
	raw, err := readFile(filepath.Join(globalDir, "pg_control"), pgControlFileSize)
	if err != nil || len(raw) != pgControlFileSize {
		return controlData{}, false
	}
	return parseControlData(raw)
}

func parseControlData(raw []byte) (controlData, bool) {
	if len(raw) != pgControlFileSize {
		return controlData{}, false
	}
	version := binary.LittleEndian.Uint32(raw[pgControlOffVersion : pgControlOffVersion+4])
	if version != pgControlVersion18 {
		return controlData{}, false
	}
	storedCRC := binary.LittleEndian.Uint32(raw[pgControlOffCRC : pgControlOffCRC+4])
	if crc32.Checksum(raw[:pgControlOffCRC], crc32cTable) != storedCRC {
		return controlData{}, false
	}
	maxAlign := binary.LittleEndian.Uint32(raw[pgControlOffMaxAlign : pgControlOffMaxAlign+4])
	floatFmt := math.Float64frombits(binary.LittleEndian.Uint64(raw[pgControlOffFloatFormat : pgControlOffFloatFormat+8]))
	if maxAlign != pgMaxAlign || floatFmt != pgFloatFormatValue {
		return controlData{}, false
	}
	return controlData{
		systemID:            binary.LittleEndian.Uint64(raw[pgControlOffSystemID : pgControlOffSystemID+8]),
		version:             version,
		state:               binary.LittleEndian.Uint32(raw[pgControlOffState : pgControlOffState+4]),
		time:                int64(binary.LittleEndian.Uint64(raw[pgControlOffTime : pgControlOffTime+8])),
		checkPoint:          binary.LittleEndian.Uint64(raw[pgControlOffCheckPoint : pgControlOffCheckPoint+8]),
		redo:                binary.LittleEndian.Uint64(raw[pgControlOffRedo : pgControlOffRedo+8]),
		thisTLI:             binary.LittleEndian.Uint32(raw[pgControlOffThisTLI : pgControlOffThisTLI+4]),
		prevTLI:             binary.LittleEndian.Uint32(raw[pgControlOffPrevTLI : pgControlOffPrevTLI+4]),
		fullPageWrites:      raw[pgControlOffFullPageWrites] == 1,
		nextXid:             binary.LittleEndian.Uint64(raw[pgControlOffNextXid : pgControlOffNextXid+8]),
		checkPointTime:      int64(binary.LittleEndian.Uint64(raw[pgControlOffCheckPointTime : pgControlOffCheckPointTime+8])),
		minRecoveryPoint:    binary.LittleEndian.Uint64(raw[pgControlOffMinRecoveryPoint : pgControlOffMinRecoveryPoint+8]),
		minRecoveryPointTLI: binary.LittleEndian.Uint32(raw[pgControlOffMinRecoveryTLI : pgControlOffMinRecoveryTLI+4]),
		backupStartPoint:    binary.LittleEndian.Uint64(raw[pgControlOffBackupStartPoint : pgControlOffBackupStartPoint+8]),
		backupEndPoint:      binary.LittleEndian.Uint64(raw[pgControlOffBackupEndPoint : pgControlOffBackupEndPoint+8]),
		backupEndRequired:   raw[pgControlOffBackupEndReq] != 0,
	}, true
}

// cleanRestart proves, before clearLaunch and spawn touch disk state, that the
// stopped generation shut down cleanly from a known serving launch of the same
// store, data directory and pgserver build. Any doubt returns the zero value so
// serve resets the graph epoch.
func cleanRestart(g generation, r storeRecord, boot string) restartProof {
	if g.temp || r.Version != 1 || r.Path != g.finalPath() || r.Digests.Archive != pgserver.SHA256() {
		return restartProof{}
	}
	sysID, err := strconv.ParseUint(r.Installed.System, 10, 64)
	if err != nil || sysID == 0 || strconv.FormatUint(sysID, 10) != r.Installed.System {
		return restartProof{}
	}
	prevLaunch, err := loadLaunch(g)
	if err != nil || prevLaunch.StartupFailed || !matchesArchiveProgram(prevLaunch.Program, r.Digests.Archive) {
		return restartProof{}
	}
	prevServing, err := loadServing(g, prevLaunch)
	if err != nil {
		return restartProof{}
	}
	servingInfo, err := os.Lstat(filepath.Join(g.path, "serving.json"))
	if err != nil || !servingInfo.Mode().IsRegular() {
		return restartProof{}
	}
	servingUnix := servingInfo.ModTime().Unix()
	if servingUnix <= 0 {
		return restartProof{}
	}
	dataDir := filepath.Join(g.path, "data")
	if !matchesDataIdentity(dataDir, prevLaunch.DataID, prevLaunch.Boot == boot) {
		return restartProof{}
	}
	if !hasNoRecoveryOrPIDFiles(dataDir) {
		return restartProof{}
	}
	ctrl, ok := readControlData(dataDir)
	if !ok || !controlCleanShutdown(ctrl, sysID) || ctrl.checkPointTime < servingUnix {
		return restartProof{}
	}
	return restartProof{epoch: prevServing.Epoch, nextXid: ctrl.nextXid}
}

func controlCleanShutdown(c controlData, expectedSystemID uint64) bool {
	return c.version == pgControlVersion18 &&
		c.systemID == expectedSystemID &&
		c.state == pgDBStateShutdowned &&
		c.time > 0 &&
		c.checkPointTime > 0 &&
		c.time >= c.checkPointTime &&
		c.checkPoint != 0 &&
		c.redo != 0 &&
		c.redo <= c.checkPoint &&
		c.thisTLI == 1 &&
		c.prevTLI == 1 &&
		c.fullPageWrites &&
		c.nextXid >= 3 &&
		c.minRecoveryPoint == 0 &&
		c.minRecoveryPointTLI == 0 &&
		c.backupStartPoint == 0 &&
		c.backupEndPoint == 0 &&
		!c.backupEndRequired
}

func matchesArchiveProgram(program, archiveDigest string) bool {
	if archiveDigest == "" || filepath.Base(program) != "postgres" {
		return false
	}
	binDir := filepath.Dir(program)
	if filepath.Base(binDir) != "bin" {
		return false
	}
	unpackDir := filepath.Base(filepath.Dir(binDir))
	if unpackDir == archiveDigest {
		return true
	}
	suffix, ok := strings.CutPrefix(unpackDir, archiveDigest+"-")
	return ok && hexNonce.MatchString(suffix)
}

func matchesDataIdentity(dataDir string, expected fileID, sameBoot bool) bool {
	if expected.Inode == 0 {
		return false
	}
	st, err := os.Lstat(dataDir)
	if err != nil || !st.IsDir() || !owned(st) || st.Mode().Perm() != 0700 {
		return false
	}
	actual := identity(st)
	if actual.Inode != expected.Inode {
		return false
	}
	if sameBoot {
		return expected.Device != 0 && actual.Device == expected.Device
	}
	return true
}

func hasNoRecoveryOrPIDFiles(dataDir string) bool {
	for _, name := range []string{
		"postmaster.pid",
		"recovery.signal",
		"standby.signal",
		"backup_label",
		"tablespace_map",
	} {
		if _, err := os.Lstat(filepath.Join(dataDir, name)); !os.IsNotExist(err) {
			return false
		}
	}
	return true
}

// canKeepLiveEpoch confirms on the newly started postmaster that it is not in
// recovery, stayed on timeline 1, did not move XIDs backwards relative to the
// shutdown checkpoint or last replace, and still holds the epoch proved by the
// previous serving record.
func canKeepLiveEpoch(ctx context.Context, conn *pgx.Conn, restart restartProof) (bool, error) {
	if restart.epoch == "" || restart.nextXid < 3 {
		return false, nil
	}
	var ok bool
	err := conn.QueryRow(ctx, `SELECT NOT pg_catalog.pg_is_in_recovery()
		AND c.timeline_id = 1 AND c.prev_timeline_id = 1
		AND pg_catalog.pg_snapshot_xmin(pg_catalog.pg_current_snapshot()) >= $2::text::xid8
		AND NOT s.writing
		AND s.epoch::text = $1
		AND (s.last_replace_xid IS NULL OR s.last_replace_xid < $2::text::xid8)
		FROM pg_catalog.pg_control_checkpoint() c
		CROSS JOIN truss.graph_copy_state s
		WHERE s.singleton`, restart.epoch, strconv.FormatUint(restart.nextXid, 10)).Scan(&ok)
	if errors.Is(err, pgx.ErrNoRows) {
		return false, nil
	}
	return ok, err
}

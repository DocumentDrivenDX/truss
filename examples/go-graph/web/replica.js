export const pgliteVersion = '0.5.10'
export const emptyReplica = `/vendor/pglite-${pgliteVersion}-empty.tar.gz`

export function replicaSettings(PGlite) {
  const buffers = 'shared_buffers=16MB'
  return {
    startParams:[...PGlite.defaultStartParams,'-c',buffers],
    initDbStartParams:['-c',buffers,'--wal-segsize=1']
  }
}

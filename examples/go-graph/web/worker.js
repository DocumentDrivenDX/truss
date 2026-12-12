import { PGlite } from './vendor/index.js'
import { worker } from './vendor/worker/index.js'

class CopyDatabase extends PGlite {
  // PGliteWorker 0.5.10 drops the no-sync flag on streamed protocol calls.
  // Keep its explicit syncToFs RPC and flush the copy after SQL commits.
  execProtocolStream(message, options) {
    return super.execProtocolStream(message, {...options,syncToFs:false})
  }
}

await worker({async init(options) {
  try {
    // This read-mostly replica does not need the default server-sized buffers
    // or a 16 MiB WAL file in its IndexedDB filesystem.
    const buffers = 'shared_buffers=16MB'
    const db = new CopyDatabase({
      ...options,
      startParams:[...PGlite.defaultStartParams,'-c',buffers],
      initDbStartParams:['-c',buffers,'--wal-segsize=1']
    })
    await db.waitReady
    return db
  }
  catch (err) { postMessage({failure:String(err)}); throw err }
}})

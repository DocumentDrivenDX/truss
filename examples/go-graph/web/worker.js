import { IdbFs, PGlite } from './vendor/index.js'
import { worker } from './vendor/worker/index.js'
import { emptyReplica, replicaSettings } from './replica.js'

class CopyDatabase extends PGlite {
  // PGliteWorker 0.5.10 drops the no-sync flag on streamed protocol calls.
  // Keep its explicit syncToFs RPC and flush the copy after SQL commits.
  execProtocolStream(message, options) {
    return super.execProtocolStream(message, {...options,syncToFs:false})
  }
}

class ReplicaStorage extends IdbFs {
  constructor(name, options) {
    super(name)
    this.options = options
  }

  async initialSyncFs() {
    // PGlite 0.5.10 reports a failed put/delete without aborting its IDBFS
    // transaction. Keep changes to the on-disk snapshot all-or-nothing.
    const {IDBFS} = this.pg.Module.FS.filesystems
    const failed = new WeakSet()
    for (const method of ['storeRemoteEntry','removeRemoteEntry']) {
      const write = IDBFS[method]
      IDBFS[method] = (store,...args) => {
        const tx = store.transaction
        if (failed.has(tx)) return
        const done = args.pop()
        write(store,...args,error => {
          if (error && !failed.has(tx)) {
            failed.add(tx)
            if (error.name !== 'AbortError') tx.abort()
          }
          done(error)
        })
      }
    }
    await super.initialSyncFs()
    // PGlite has restored IndexedDB but has not yet chosen initdb or loadDataDir.
    if (this.pg.Module.FS.analyzePath('/pglite/data/PG_VERSION').exists) return
    const response = await fetch(emptyReplica)
    if (!response.ok) throw Error('Could not load the empty browser database')
    this.options.loadDataDir = await response.blob()
  }
}

await worker({async init(options) {
  try {
    if (!options.dataDir.startsWith('idb://')) throw Error('The copy requires IndexedDB')
    const config = {...options,...replicaSettings(PGlite)}
    config.fs = new ReplicaStorage(options.dataDir.slice('idb://'.length),config)
    const db = new CopyDatabase(config)
    await db.waitReady
    return db
  }
  catch (err) { postMessage({failure:String(err)}); throw err }
}})

// SPDX-License-Identifier: MIT OR Apache-2.0
import crypto from 'node:crypto'
import {readFile, writeFile} from 'node:fs/promises'
import {gzipSync} from 'node:zlib'
import {PGlite} from '@electric-sql/pglite'
import {emptyReplica, pgliteVersion, replicaSettings} from './web/replica.js'

const manifest = JSON.parse(await readFile('node_modules/@electric-sql/pglite/package.json','utf8'))
if (manifest.version !== pgliteVersion) throw Error(`Expected PGlite ${pgliteVersion}`)

// This build-only database has no network listener, credentials or user data.
// Pin the time and the empty fixture's control-file nonce for reproducible bytes.
const epoch = 946684800000
const RealDate = Date
globalThis.Date = class extends RealDate {
  constructor(...args) { super(...(args.length ? args : [epoch])) }
  static now() { return epoch }
}
const nonce = crypto.createHash('sha256').update(`Fieldnotes empty PGlite ${pgliteVersion}`).digest()
crypto.randomFillSync = value => {
  const bytes = new Uint8Array(value.buffer, value.byteOffset, value.byteLength)
  for (let i = 0; i < bytes.length; i++) bytes[i] = nonce[i % nonce.length]
  return value
}

const db = await PGlite.create(replicaSettings(PGlite))
try {
  await db.exec('CHECKPOINT')
  const tar = await db.dumpDataDir('none')
  await writeFile('web'+emptyReplica,gzipSync(new Uint8Array(await tar.arrayBuffer()),{level:9}))
} finally {
  await db.close()
}

// SPDX-License-Identifier: MIT OR Apache-2.0
import { LeaderChangedError, PGliteWorker } from './vendor/worker/index.js'
import init, {compile_truss_copy_json, check_truss_copy_json} from './vendor/weft_wasm.js'

const stringify = JSON.stringify
const ready = init()
class CopyFormatError extends Error {}

async function run(tx, op, input = {}) {
  const request = {protocol:'weft-copy/0.1', operation:'copy.' + op, input}
  const plan = JSON.parse(compile_truss_copy_json(stringify(request)))
  if (!plan.program) throw Error(stringify(plan))
  const statements = []
  for (const {sql,params,columns} of plan.program.statements) {
    const {rows,fields} = await tx.query(sql, params.map(p => p.value), {rowMode:'array'})
    if (fields.length !== columns) throw Error('Unexpected columns')
    statements.push({rows})
  }
  const answer = JSON.parse(check_truss_copy_json(stringify(plan.program), stringify({statements})))
  if (answer.code === 'format_mismatch') throw new CopyFormatError('Copy format changed')
  if (answer.outcome !== 'ok') throw Error(stringify(answer))
  return answer.value
}

// One shared instance per workspace. Release every tab's proxy on a format reset.
let connection
const reset = new BroadcastChannel('fieldnotes-reset')
reset.onmessage = () => connection?.db.close()

async function persist(db, action) {
  const result = await transaction(db,action)
  await db.syncToFs()
  return result
}

async function transaction(db, action) {
  let began = false
  try {
    return await db.transaction(tx => {
      began = true
      return action(tx)
    })
  } catch (error) {
    // BEGIN can succeed before PGlite's implicit filesystem flush fails.
    if (!began && !(error instanceof LeaderChangedError)) {
      await db.exec('ROLLBACK').catch(() => {})
    }
    throw error
  }
}

function connect(name) {
  const worker = new Worker('/worker.js',{type:'module'})
  const db = new PGliteWorker(worker,{dataDir:'idb://' + name})
  const failure = new AbortController()
  // PGlite can leave its readiness and RPC promises pending if takeover fails.
  function fail(message) {
    failure.abort(Error(message))
    void db.close()
  }
  worker.onmessage = e => { if (e.data.failure) fail(e.data.failure) }
  worker.onerror = e => fail(e.message)
  return {db, failed:failure.signal, initialized:false}
}

async function whileConnected({failed}, action) {
  failed.throwIfAborted()
  let abort
  const failure = new Promise((_,reject) => {
    abort = () => reject(failed.reason)
    failed.addEventListener('abort',abort)
  })
  try {
    return await Promise.race([failure,action()])
  } finally {
    failed.removeEventListener('abort',abort)
  }
}

async function openAfterHandover(name) {
  if (!connection || connection.db.closed) connection = connect(name)
  const current = connection
  const {db,failed} = current
  return whileConnected(current,async () => {
    const deadline = Date.now() + 5000
    for (;;) {
      failed.throwIfAborted()
      try {
        await db.waitReady
        if (!current.initialized) {
          await persist(db,tx => run(tx,'schema'))
          current.initialized = true
        }
        await run(db,'position')
        return current
      } catch (error) {
        if (!(error instanceof LeaderChangedError) || Date.now() >= deadline) throw error
        await new Promise(resolve => setTimeout(resolve, 50))
      }
    }
  })
}

export async function withCopy(id, action) {
  await ready
  const name = 'fieldnotes-' + id
  return navigator.locks.request(name, async () => {
    let current
    try { current = await openAfterHandover(name) }
    catch (error) {
      if (!(error instanceof CopyFormatError)) throw error
      reset.postMessage(name)
      await connection?.db.close()
      // PGlite 0.5.10 uses the IDBFS mount path as its IndexedDB name.
      const file = (await indexedDB.databases()).find(d => d.name.endsWith('/' + name))
      if (file) await new Promise((resolve,reject) => {
        const req = indexedDB.deleteDatabase(file.name)
        req.onsuccess = resolve
        req.onerror = () => reject(req.error)
        req.onblocked = () => reject(Error('Close the other tabs and try again.'))
      })
      current = await openAfterHandover(name)
    }
    return whileConnected(current,() => action(current.db))
  })
}

const restart = Error('Position expired')
async function transfer(tx, full) {
  const held = await run(tx,'position')
  const after = full ? '' : held || ''
  const ctrl = new AbortController()
  let timer
  function arm() {
    clearTimeout(timer)
    timer = setTimeout(() => ctrl.abort(), 5000)
  }
  arm()
  try {
    const response = await fetch('/sync?after=' + encodeURIComponent(after), {signal:ctrl.signal})
    if (response.status === 409 && after) throw restart
    if (!response.ok) throw Error('Source unavailable')
    if (!after) {
      clearTimeout(timer)
      await run(tx,'clear')
      arm()
    }
    let buffer = '', count = 0, end
    // Aim for 256 KiB. A larger item travels alone, well below Weft’s 8 MiB limit.
    const encoder = new TextEncoder()
    const batchBytes = 256 * 1024
    let items = [], bytes = 0
    async function flush() {
      if (!items.length) return
      clearTimeout(timer)
      await run(tx,'apply',{items})
      arm()
      count += items.length
      items = []
      bytes = 0
      document.getElementById('status').textContent = 'Applying changes…'
    }
    for await (const chunk of response.body.pipeThrough(new TextDecoderStream('utf-8',{fatal:true}))) {
      const lines = (buffer + chunk).split('\n')
      buffer = lines.pop()
      for (const line of lines) {
        if (end) throw Error('Unexpected extra message')
        arm()
        const item = JSON.parse(line)
        if ('position' in item) {
          await flush()
          end = item
          continue
        }
        const size = encoder.encode(stringify(item)).length
        if (size > 1024 * 1024) throw Error('Change too large')
        if (bytes + size > batchBytes) await flush()
        items.push(item)
        bytes += size + 1 // include the separator
      }
    }
    if (!end?.position || buffer || end.items !== count) throw Error('Incomplete answer')
    clearTimeout(timer)
    ctrl.signal.throwIfAborted()
    await run(tx,'finish',{position:end.position})
    return count
  } catch (err) {
    if (ctrl.signal.aborted) throw Error('Sync timed out')
    throw err
  } finally {
    clearTimeout(timer)
    ctrl.abort()
  }
}

export async function sync(db) {
  try { return await persist(db,tx => transfer(tx,false)) }
  catch (err) {
    if (err !== restart) throw err
    return persist(db,tx => transfer(tx,true))
  }
}

const key = ref => ref.key.map(k => k.text).join('/')
export const projects = ['Highlands','Estuary']

export function read(db) {
  return transaction(db,async tx => {
    const docs = new Map()
    const type = ['docs','docs','Document']
    let after
    for (;;) {
      const page = await run(tx,'list',{type,limit:4,after})
      if (!page.length) break
      for (const node of page) {
        const links = direction => run(tx,'neighborhood',{type,key:node.key,direction})
        docs.set(key(node),{project:node.key[0].text,title:node.values.title.text,note:node.values.note.text,
          out:(await links('out')).map(l => key(l.target)),
          in:(await links('in')).map(l => key(l.source))})
      }
      after = page.at(-1).key
    }
    return {docs,position:await run(tx,'position')}
  })
}

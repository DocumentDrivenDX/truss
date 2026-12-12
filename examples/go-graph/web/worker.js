import { PGlite } from './vendor/index.js'
import { worker } from './vendor/worker/index.js'

await worker({async init(options) {
  try { return await PGlite.create(options) }
  catch (err) { postMessage({failure:String(err)}); throw err }
}})

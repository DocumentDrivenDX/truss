// SPDX-License-Identifier: MIT OR Apache-2.0
import assert from 'node:assert/strict'
import {spawn} from 'node:child_process'
import {once} from 'node:events'
import {mkdtemp, rm} from 'node:fs/promises'
import {resolve} from 'node:path'
import {tmpdir} from 'node:os'
import {chromium} from 'playwright'

const output = process.env.SHOTS
const browser = await chromium.launch({executablePath:process.env.CHROMIUM})
const context = await browser.newContext({viewport:{width:1360,height:880}})
const dir = await mkdtemp(resolve(tmpdir(),'go-graph-'))
const start = performance.now()
const server = spawn(process.argv[2] || './go-graph',['-dir',dir,'-port',process.env.PORT || '47341'],
  {env:{...process.env,XDG_CACHE_HOME:dir+'/cache'},stdio:['ignore','pipe','inherit']})
const exit = once(server,'exit')
async function stop() {
  if (server.exitCode === null) server.kill('SIGTERM')
  assert.equal((await exit)[0],0)
}
async function ready(page) {
  await page.waitForFunction(() => !document.querySelector('#sync').disabled)
  console.log(await page.textContent('#status'))
  await page.locator('h1').waitFor({timeout:4000})
}
const snapshot = page => page.evaluate(async () => {
  const {withCopy,read} = await import('/copy.js')
  const copy = await withCopy(document.body.innerText.trim(),read)
  return [copy.position,copy.docs.get('Highlands/1')?.title]
})
context.on('page', p => {
  p.on('pageerror', console.error)
  p.on('console', msg => {if (msg.type()==='error') console.error(msg.text().slice(0,300))})
})
// Hold EOF after delivering the changes and final line. The abort signal must end the stream.
async function stall(page) {
  await page.evaluate(() => {
    const original = window.fetch
    window.fetch = async (url,options) => {
      const response = await original(url,options)
      if (!String(url).startsWith('/sync')) return response
      window.fetch = original
      const lines = (await response.text()).trimEnd().split('\n')
      if (lines.length < 2) throw Error('No edits to stall')
      return new Response(new ReadableStream({
        start(controller) {
          controller.enqueue(new TextEncoder().encode(lines.join('\n')+'\n'))
          options.signal.addEventListener('abort',() => controller.error(options.signal.reason))
        }
      }))
    }
  })
  await page.click('#revise')
  await page.waitForFunction(() => document.querySelector('#status').textContent.startsWith('Applying'))
}
try {
  const url = await Promise.race([once(server.stdout,'data').then(([b])=>b.toString().trim()),
    exit.then(()=>{throw Error('Server stopped')})])
  let page = await context.newPage()
  await page.goto(url,{waitUntil:'commit'})
  console.log('startup to HTML ms',Math.round(performance.now()-start))
  await ready(page)
  console.log('first copy ms since navigation',await page.evaluate(()=>Math.round(performance.now())))
  const title = p => p.textContent('#title')
  assert.equal(await title(page),'The ridge trail')
  // Do not run a read after this sync. PGlite's next BEGIN would flush the
  // committed state and hide a missing flush in sync().
  const [count,body] = await page.evaluate(async () => {
    const {withCopy,sync} = await import('/copy.js')
    const id = (await (await fetch('/workspace')).text()).trim()
    if (!(await fetch('/revise',{method:'POST'})).ok) throw Error('Update failed')
    const original = window.fetch
    let body
    window.fetch = async (url,options) => {
      const response = await original(url,options)
      if (new URL(response.url).pathname === '/sync') body = response.clone().text()
      return response
    }
    try {
      const count = await withCopy(id,sync)
      return [count,await body]
    } finally {
      window.fetch = original
    }
  })
  assert.equal(count,3)
  const committed = JSON.parse(body.trimEnd().split('\n').at(-1)).position
  assert(committed)
  await Promise.all(context.pages().map(tab => tab.close()))
  page = await context.newPage()
  await page.goto(url+'/workspace')
  assert.deepEqual(await snapshot(page),[committed,'The ridge trail revisited'])
  assert(await page.evaluate(async () => (await fetch('/revise',{method:'POST'})).ok))
  await page.goto(url)
  await ready(page)
  assert.equal(await page.locator('#list a').count(),6)
  await page.locator('#out a[href="#Estuary/1"]').press('Enter')
  await page.getByRole('heading',{name:'The salt marsh'}).waitFor()
  await page.locator('#in a[href="#Highlands/1"]').click()
  await page.getByRole('heading',{name:'The ridge trail'}).waitFor()
  assert.equal(await title(page),'The ridge trail')
  if (output) {
    await page.mouse.move(1,1)
    await page.screenshot({path:output+'/g9-wide.png',fullPage:true})
    await page.setViewportSize({width:390,height:844})
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
    await page.screenshot({path:output+'/g9-phone.png',fullPage:true})
  }
  const startUpdate = performance.now()
  await page.click('#revise')
  await ready(page)
  console.log('update ms', Math.round(performance.now()-startUpdate))
  assert.equal(await title(page),'The ridge trail revisited')
  assert.match(await page.textContent('#status'),/3 changes/)
  assert.equal(await page.locator('#list a').count(),7)
  await page.setViewportSize({width:390,height:844})
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  assert.equal(await page.locator('#list section').filter({hasText:'Estuary'}).locator('a').count(),4)
  await page.getByRole('link',{name:'The new footbridge'}).click()
  await page.getByRole('heading',{name:'The new footbridge'}).waitFor()
  await page.click('#revise')
  await ready(page)
  assert.equal(await page.locator('#list a').count(),6)
  assert.equal(await page.getByText('The new footbridge').count(),0)
  assert.equal(await title(page),'The ridge trail')
  await page.click('#revise')
  await ready(page)
  const old = await page.getAttribute('#status','data-position')
  await stall(page)
  await page.close()
  const inspect = await context.newPage()
  await inspect.goto(url+'/workspace')
  assert.deepEqual(await snapshot(inspect),[old,'The ridge trail revisited'])
  const tabs = await Promise.all([context.newPage(),context.newPage()])
  await Promise.all(tabs.map(async tab => {
    await tab.goto(url)
    await ready(tab)
    assert.equal(await title(tab),'The ridge trail')
  }))
  const [first,second] = tabs
  const before = await snapshot(inspect)
  await stall(first)
  await ready(first)
  assert.match(await first.textContent('#status'),/timed out/)
  assert.deepEqual(await snapshot(inspect),before)
  await inspect.evaluate(async () => {
    const {withCopy} = await import('/copy.js')
    await withCopy(document.body.innerText.trim(),db=>db.query("UPDATE copy_position SET format = 'old'"))
  })
  const full = second.waitForRequest(r=>r.url().endsWith('/sync?after='))
  await second.click('#sync')
  await ready(second)
  await full
  assert.equal(await title(second),'The ridge trail revisited')
  await stop()
  // A former leader can reject the first query during a handover. The offline
  // copy must survive that refusal and remain readable after the retry.
  assert.deepEqual(await second.evaluate(async () => {
    const {LeaderChangedError,PGliteWorker} = await import('/vendor/worker/index.js')
    const {read,withCopy} = await import('/copy.js')
    const query = PGliteWorker.prototype.query
    let interrupted = false
    PGliteWorker.prototype.query = function (...args) {
      if (!interrupted) {
        interrupted = true
        return Promise.reject(new LeaderChangedError())
      }
      return query.apply(this,args)
    }
    try {
      const id = (await (await fetch('/workspace')).text()).trim()
      const copy = await withCopy(id,read)
      return [interrupted,copy.docs.get('Highlands/1')?.title,Boolean(copy.position)]
    } finally {
      PGliteWorker.prototype.query = query
    }
  }),[true,'The ridge trail revisited',true])
  await second.reload()
  await ready(second)
  assert.equal(await title(second),'The ridge trail revisited')
  await second.locator('#out a[href="#Estuary/1"]').press('Enter')
  await second.getByRole('heading',{name:'The salt marsh at dusk'}).waitFor()
  const saved = await second.getAttribute('#status','data-position')
  assert(saved)
  await Promise.all(context.pages().map(tab => tab.close()))
  const reopened = await context.newPage()
  await reopened.goto(url)
  await ready(reopened)
  assert.equal(await title(reopened),'The ridge trail revisited')
  assert.equal(await reopened.getAttribute('#status','data-position'),saved)

  // Fail the follower's IndexedDB open while a refresh waits for the takeover.
  const follower = await context.newPage()
  await follower.goto(url)
  await ready(follower)
  await follower.evaluate(() => {
    window.takeover = new BroadcastChannel('test-takeover')
    window.takeover.onmessage = () => { window.opening = true }
  })
  const worker = follower.workers().find(worker => new URL(worker.url()).pathname === '/worker.js')
  assert(worker)
  await worker.evaluate(() => {
    const channel = new BroadcastChannel('test-takeover')
    IDBFactory.prototype.open = () => {
      const request = {}
      channel.onmessage = () => {
        channel.close()
        request.onerror({
          target:{error:new DOMException('Injected takeover failure','UnknownError')},
          preventDefault() {}
        })
      }
      channel.postMessage('opening')
      return request
    }
  })
  await reopened.close()
  await follower.waitForFunction(() => window.opening,null,{timeout:10000})
  await follower.evaluate(async () => {
    const {PGliteWorker} = await import('/vendor/worker/index.js')
    const prototype = PGliteWorker.prototype
    const waitReady = Object.getOwnPropertyDescriptor(prototype,'waitReady')
    Object.defineProperty(prototype,'waitReady',{...waitReady,get() {
      Object.defineProperty(prototype,'waitReady',waitReady)
      window.waitingForTakeover = true
      return waitReady.get.call(this)
    }})
  })
  await follower.click('#sync')
  await follower.waitForFunction(() => window.waitingForTakeover,null,{timeout:10000})
  await follower.evaluate(() => {
    window.takeover.postMessage('fail')
    window.takeover.close()
  })
  await follower.waitForFunction(() => !document.querySelector('#sync').disabled,null,{timeout:10000})
  assert.match(await follower.textContent('#status'),/Injected takeover failure/)
  const recovered = await context.newPage()
  await recovered.goto(url)
  await ready(recovered)
  assert.equal(await title(recovered),'The ridge trail revisited')
  assert.equal(await recovered.getAttribute('#status','data-position'),saved)
  await follower.click('#sync')
  await ready(follower)
  assert.match(await follower.textContent('#status'),/Offline · saved copy/)
  assert.equal(await title(follower),'The ridge trail revisited')
  assert.equal(await follower.getAttribute('#status','data-position'),saved)
  console.log('All browser checks passed')
} finally {
  await browser.close()
  await stop()
  await rm(dir,{recursive:true,force:true})
}

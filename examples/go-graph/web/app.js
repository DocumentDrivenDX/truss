import {projects, withCopy, read, sync} from './copy.js'

const $ = id => document.getElementById(id)
const status = $('status')
const actions = [$('sync'),$('revise')]
const id = (await (await fetch('/workspace')).text()).trim()
let docs = new Map()
function el(tag, text, cls) {
  const node = document.createElement(tag)
  node.textContent = text
  if (cls) node.className = cls
  return node
}
function render() {
  let current = decodeURIComponent(location.hash.slice(1))
  if (!docs.has(current)) {
    current = docs.has('Highlands/1') ? 'Highlands/1' : docs.keys().next().value
    if (location.hash) history.replaceState(null,'',current ? '#' + current : '/')
  }
  const doc = docs.get(current)
  $('list').replaceChildren()
  $('page').hidden = !doc
  if (!doc) return
  for (const project of projects) {
    const section = el('section','')
    section.append(el('h2',project))
    for (const [address,d] of docs) if (d.project === project) {
      const a = el('a',d.title)
      a.href = '#' + address
      if (current === address) a.setAttribute('aria-current','page')
      section.append(a)
    }
    $('list').append(section)
  }
  $('project').textContent = doc.project
  $('number').textContent = '0' + current.split('/')[1]
  $('title').textContent = doc.title
  $('note').textContent = doc.note
  $('art').className = doc.project
  for (const dir of ['out','in']) {
    $(dir).replaceChildren()
    for (const address of doc[dir]) {
      const d = docs.get(address)
      const a = el('a',d.title)
      a.href = '#' + address
      a.append(el('small',d.project))
      $(dir).append(a)
    }
  }
  $('page').hidden = false
}

async function refresh(revise = false) {
  actions.forEach(b => b.disabled = true)
  status.textContent = 'Opening copy…'
  try {
    await withCopy(id, async db => {
      try {
        if (revise && !(await fetch('/revise',{method:'POST'})).ok) throw Error('Update failed')
        status.textContent = 'Syncing…'
        const count = await sync(db)
        status.textContent = count ? `Synced · ${count} changes` : 'Up to date'
      } catch (err) {
        status.textContent = err instanceof TypeError ? 'Offline · saved copy' : err.message
      }
      const copy = await read(db)
      docs = copy.docs
      status.dataset.position = copy.position || ''
      render()
    })
  } catch (err) {
    status.textContent = err.message
    console.error(err)
  } finally {
    actions.forEach(b => b.disabled = false)
  }
}
window.onhashchange = () => {render(); $('title').focus()}
$('revise').onclick = () => refresh(true)
$('sync').onclick = () => refresh()
await navigator.serviceWorker.register('/sw.js')
await navigator.serviceWorker.ready
await refresh()

// Settings → Knowledge base. The page drives the space's local index that AgentTeam
// already keeps (wda/knowledge.py): what it indexed, refreshing it, importing files
// into the space, switching which space is indexed, and building one Markdown
// document from the approved memory sources. Searching stays with the Bots, which
// reach the same index through the knowledge.search tool.
import { createElement as h, useEffect, useRef, useState } from 'react'
import { Switch } from './bot-settings.js'
import { SelectMenu } from './select-menu.js'
import { BookIcon, CheckIcon, FileIcon, MemoryIcon, RefreshIcon } from './icons.js'
import { t } from './i18n.js'

const MAX_FILE = 30 * 1024 * 1024
const MAX_BATCH = 20
const SOURCES = [
  ['memory', 'Long-term memory'],
  ['profile', 'Profile rules'],
  ['tasks', 'Finished tasks'],
]

const bytes = (size) => {
  const value = Number(size) || 0
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(value < 10240 ? 1 : 0)} KB`
  return `${(value / 1024 / 1024).toFixed(1)} MB`
}

const kindLabel = (kind) => (kind === '' || kind === undefined ? t('Unknown type') : kind.toUpperCase())

const statusLabel = (status) => {
  if (status === 'indexed') return t('Searchable')
  if (status === 'unsupported') return t('Not searchable')
  if (status === 'too_large') return t('Too large to index')
  if (status === 'binary' || status === 'parse_error' || status === 'read_error') return t('Not searchable')
  return status === '' || status === undefined ? '' : t('Not searchable')
}

// A file arrives in small pieces so no single request carries a whole 30MB file.
function toBase64(buffer) {
  const view = new Uint8Array(buffer)
  let binary = ''
  for (let at = 0; at < view.length; at += 0x8000) binary += String.fromCharCode(...view.subarray(at, at + 0x8000))
  return btoa(binary)
}

function Card({ title, hint = null, action = null, children }) {
  return h('section', { className: 'bt-set-section bt-kb-section' },
    h('div', { className: 'bt-kb-head' },
      h('h3', null, title),
      hint ? h('span', { className: 'bt-set-hint' }, hint) : null,
      action),
    h('div', { className: 'bt-set-card' }, children))
}

function EmptyLine({ children }) {
  return h('div', { className: 'bt-kb-empty' }, children)
}

// The space picker stays hidden while there is only one space: switching then is a
// no-op that only invites questions.
function SpacePicker({ view, actions, run }) {
  if ((view?.spaces ?? []).length < 2) return null
  return h('div', { className: 'bt-set-row bt-kb-space' },
    h('div', { className: 'bt-set-copy' }, h('span', null, t('Space')), h('span', { className: 'bt-set-hint' }, t('The index belongs to one space; switching moves the page with it.'))),
    h('div', { className: 'bt-set-control' },
      h(SelectMenu, {
        'aria-label': t('Space'),
        value: view.spaceId,
        options: (view.spaces ?? []).map(space => ({ value: space.id, label: `${space.title} · ${t('{count} files', { count: space.files })}` })),
        onChange: spaceId => run(actions.librarySpace(spaceId)),
      })))
}

function IndexCard({ view, busy, onRefresh }) {
  const index = view?.index ?? {}
  const ready = index.ready === true
  const stats = ready
    ? t('{files} files · {indexed} searchable', { files: index.files ?? 0, indexed: index.indexed ?? 0 })
    : t('No index yet')
  const recent = [
    index.added ? t('{count} added', { count: index.added }) : null,
    index.changed ? t('{count} changed', { count: index.changed }) : null,
    index.removed ? t('{count} removed', { count: index.removed }) : null,
  ].filter(Boolean).join(' · ')
  return [
    h(Card, {
      key: 'index',
      title: t('Local knowledge index'),
      hint: t('Bound to the space folder, not to an account.'),
      action: h('button', {
        type: 'button', className: 'bt-soft bt-soft-sm bt-with-icon', disabled: busy,
        onClick: () => { if (!busy) onRefresh() },
      }, h(RefreshIcon), busy ? t('Scanning…') : t('Refresh index')),
    },
    h('div', { className: 'bt-kb-status' },
      h('span', { className: 'bt-kb-state', 'data-ready': ready ? '' : undefined }, ready ? t('Ready') : t('Not built yet')),
      h('span', { className: 'bt-kb-metric' }, stats),
      recent ? h('span', { className: 'bt-kb-metric' }, recent) : null),
    !ready ? h(EmptyLine, null, t('Refresh the index to make the space’s files searchable.')) : null,
    ready && index.updated_at ? h('div', { className: 'bt-kb-meta' }, t('Last updated {when}', { when: new Date(index.updated_at * 1000).toLocaleString() })) : null)
  ]
}

function ImportCard({ actions, onFiles }) {
  const input = useRef(null)
  const [over, setOver] = useState(false)
  const pick = () => input.current?.click()
  const drop = (event) => {
    event.preventDefault()
    setOver(false)
    onFiles(event.dataTransfer?.files)
  }
  return h(Card, {
    title: t('Import files'),
    hint: t('Up to {count} files at a time, 30MB each.', { count: MAX_BATCH }),
  },
  h('div', {
    className: 'bt-kb-drop',
    role: 'button',
    tabIndex: 0,
    'data-over': over ? '' : undefined,
    'aria-label': t('Choose or drop files to import'),
    onClick: pick,
    onKeyDown: (event) => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); pick() } },
    onDragOver: (event) => { event.preventDefault(); setOver(true) },
    onDragLeave: () => setOver(false),
    onDrop: drop,
  },
  h(FileIcon),
  h('strong', null, t('Drop files here')),
  h('span', { className: 'bt-set-hint' }, t('Or click to choose files'))),
  h('input', {
    ref: input, type: 'file', multiple: true, hidden: true,
    onChange: (event) => { onFiles(event.target.files); event.target.value = '' },
  }))
}

function ImportRows({ rows }) {
  if (rows.length === 0) return null
  return h('div', { className: 'bt-kb-imports' },
    rows.map(row => h('div', { key: row.id, className: 'bt-kb-import', 'data-state': row.state },
      h('div', { className: 'bt-kb-import-head' },
        h('span', null, row.name),
        h('span', { className: 'bt-kb-metric' }, row.state === 'error' ? row.message : row.state === 'done' ? t('Imported') : `${row.progress ?? 0}%`)),
      h('div', { className: 'bt-kb-bar' }, h('i', { style: { width: `${row.state === 'error' ? 100 : row.progress ?? 0}%` } })))))
}

function MemoryCard({ actions, onFiles }) {
  const [picked, setPicked] = useState({ memory: true, profile: true, tasks: true })
  const [preview, setPreview] = useState(null)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const any = SOURCES.some(([id]) => picked[id])
  const toggle = (id) => {
    setPreview(null)
    setError('')
    setNotice('')
    setPicked(current => ({ ...current, [id]: !current[id] }))
  }
  const ask = () => {
    if (!any || busy) return
    setBusy('preview'); setError(''); setNotice('')
    void Promise.resolve(actions.libraryMemoryPreview({ sources: picked }))
      .then((result) => { setPreview(result); if ((result?.total ?? 0) === 0) setError(t('The chosen memory sources hold nothing to import.')) })
      .catch((failure) => setError(failure?.message ?? String(failure)))
      .finally(() => setBusy(''))
  }
  const build = () => {
    if (!preview || busy) return
    setBusy('build'); setError(''); setNotice('')
    void Promise.resolve(actions.libraryMemoryBuild({ sources: picked, contentHash: preview.contentHash }))
      .then((result) => {
        setNotice(t('Built {name}', { name: result?.name ?? '' }))
        setPreview(null)
        if (result?.files) onFiles(result.files)
      })
      .catch((failure) => setError(failure?.message ?? String(failure)))
      .finally(() => setBusy(''))
  }
  return h(Card, {
    title: t('Knowledge document from memory'),
    hint: t('Only the approved sources below: no chat transcripts, tool output or credentials.'),
    action: h('button', { type: 'button', className: 'bt-soft bt-soft-sm bt-with-icon', disabled: !any || busy !== '', onClick: ask },
      h(MemoryIcon), busy === 'preview' ? t('Reading…') : t('Preview')),
  },
  h('div', { className: 'bt-kb-sources' },
    SOURCES.map(([id, label]) => h('div', { key: id, className: 'bt-set-row bt-kb-source' },
      h('div', { className: 'bt-set-copy' }, h('span', null, t(label)),
        preview ? h('span', { className: 'bt-set-hint' }, t('{count} entries', { count: preview.counts?.[id] ?? 0 })) : null),
      h(Switch, { on: Boolean(picked[id]), label: t(label), onChange: () => toggle(id) })))),
  error ? h('div', { className: 'bt-kb-message', 'data-error': '', role: 'alert' }, error) : null,
  notice ? h('div', { className: 'bt-kb-message', 'data-ok': '' }, h(CheckIcon), notice) : null,
  preview && (preview.total ?? 0) > 0 ? h('div', { className: 'bt-kb-preview' },
    h('pre', null, preview.preview),
    h('div', { className: 'bt-kb-preview-foot' },
      h('span', { className: 'bt-set-hint' }, t('{count} entries in total', { count: preview.total })),
      h('button', { type: 'button', className: 'bt-send bt-soft-sm', disabled: busy !== '', onClick: build },
        busy === 'build' ? t('Building…') : t('Add to this space')))) : null)
}

function FileList({ files }) {
  const rows = files ?? []
  return h(Card, { title: t('Indexed files · {count}', { count: rows.length }), hint: null },
    rows.length === 0
      ? h(EmptyLine, null, t('Nothing indexed yet.'))
      : rows.map(file => h('div', { key: file.rel, className: 'bt-set-row bt-kb-file' },
        h('div', { className: 'bt-set-copy' },
          h('span', { className: 'bt-kb-file-name' }, h(FileIcon), file.name),
          h('span', { className: 'bt-set-hint' }, [file.rel !== file.name ? file.rel : null, kindLabel(file.kind), bytes(file.size), t('{count} chunks', { count: file.chunks ?? 0 })].filter(Boolean).join(' · '))),
        h('span', { className: 'bt-kb-file-state', 'data-status': file.status }, statusLabel(file.status)))))
}

export function KnowledgePage({ actions }) {
  const [view, setView] = useState(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [rows, setRows] = useState([])
  const live = useRef(true)
  const queue = useRef(Promise.resolve())

  useEffect(() => {
    live.current = true
    void Promise.resolve(actions.libraryStatus())
      .then(next => { if (live.current) setView(next) })
      .catch(failure => { if (live.current) setError(failure?.message ?? String(failure)) })
    return () => { live.current = false }
  }, [])

  const run = (task) => Promise.resolve(task)
    .then((next) => { if (live.current && next?.spaceId) setView(next); setError(''); return next })
    .catch((failure) => { setError(failure?.message ?? String(failure)); return null })

  const refresh = () => {
    setBusy(true)
    void Promise.resolve(actions.libraryRefresh())
      .then(next => { if (live.current && next?.spaceId) setView(next) })
      .catch(failure => { if (live.current) setError(failure?.message ?? String(failure)) })
      .finally(() => { if (live.current) setBusy(false) })
  }

  const report = (id, patch) => setRows(current => current.map(row => (row.id === id ? { ...row, ...patch } : row)))

  const one = async (file, id, spaceId) => {
    let token = ''
    try {
      if (!file.size) throw new Error(t('Empty files cannot be imported.'))
      if (file.size > MAX_FILE) throw new Error(t('Files must be 30MB or smaller.'))
      report(id, { state: 'uploading', progress: 0 })
      const started = await actions.libraryImportStart({ name: file.name, size: file.size, spaceId })
      token = started?.token ?? ''
      if (!token) throw new Error(t('The host did not open an import'))
      const chunkSize = started.chunkSize ?? 128 * 1024
      for (let at = 0; at < file.size; at += chunkSize) {
        const part = file.slice(at, Math.min(file.size, at + chunkSize))
        await actions.libraryImportChunk({ token, data: toBase64(await part.arrayBuffer()) })
        if (!live.current) return
        report(id, { progress: Math.round((Math.min(file.size, at + part.size) / file.size) * 100) })
      }
      const done = await actions.libraryImportFinish({ token })
      token = ''
      if (!live.current) return
      report(id, { state: 'done', progress: 100 })
      if (done?.spaceId) setView(current => (current && current.spaceId === done.spaceId ? { ...current, index: done.index, files: done.files } : current))
    } catch (failure) {
      if (token) await Promise.resolve(actions.libraryImportAbort({ token })).catch(() => {})
      if (live.current) report(id, { state: 'error', message: failure?.message ?? String(failure) })
    }
  }

  const importFiles = (fileList) => {
    const files = Array.from(fileList ?? [])
    if (files.length === 0 || !view) return
    if (files.length > MAX_BATCH) {
      setError(t('Import at most {count} files at a time.', { count: MAX_BATCH }))
      return
    }
    const batch = files.map((file, at) => ({ id: `${Date.now()}-${at}-${file.name}`, name: file.name, state: 'idle', progress: 0 }))
    setRows(current => [...batch, ...current].slice(0, 40))
    setError('')
    queue.current = queue.current.then(async () => {
      for (let at = 0; at < files.length; at += 1) {
        if (!live.current) return
        await one(files[at], batch[at].id, view.spaceId)
      }
    })
  }

  const setFiles = (files) => setView(current => (current ? { ...current, files } : current))

  if (error && view === null) return h('p', { className: 'bt-set-hint', 'data-error': '', role: 'alert' }, error)
  if (view === null) return h('div', { className: 'bt-kb-loading', 'aria-busy': true }, t('Loading…'))
  const manySpaces = (view.spaces ?? []).length > 1

  return h('div', { className: 'bt-kb-page' },
    error ? h('div', { className: 'bt-kb-message', 'data-error': '', role: 'alert' }, error) : null,
    manySpaces ? h(Card, { title: t('Space'), hint: t('The index belongs to one space; switching moves the page with it.') },
      h(SpacePicker, { view, actions, run })) : null,
    h('div', { className: 'bt-kb-path' }, h(BookIcon), view.root ?? ''),
    h(IndexCard, { view, busy, onRefresh: refresh }),
    h(ImportCard, { actions, onFiles: importFiles }),
    h(ImportRows, { rows }),
    h(MemoryCard, { actions, onFiles: setFiles }),
    h(FileList, { files: view.files }))
}

export const KNOWLEDGE_CSS = `
.bt-kb-page{display:flex;flex-direction:column;gap:14px}
.bt-kb-head{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}
.bt-kb-head .bt-set-hint{flex:1;min-width:0}
.bt-kb-space{padding-top:0;padding-bottom:0}
.bt-kb-path{display:flex;align-items:center;gap:6px;padding:0 2px;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:11px;line-height:16px;color:var(--bt-ink-3);overflow-wrap:anywhere}
.bt-kb-path svg{flex:none;width:13px;height:13px}
.bt-kb-status{display:flex;align-items:center;flex-wrap:wrap;gap:10px;margin:-4px 2px 0}
.bt-kb-state{font-size:12px;line-height:16px;padding:2px 8px;border-radius:999px;background:var(--bt-hover);color:var(--bt-ink-2)}
.bt-kb-state[data-ready]{background:color-mix(in srgb,var(--bt-green) 14%,transparent);color:var(--bt-green)}
.bt-kb-metric{font-size:12px;line-height:16px;color:var(--bt-ink-3);font-variant-numeric:tabular-nums}
.bt-kb-meta{margin:0 2px;font-size:12px;line-height:16px;color:var(--bt-ink-3)}
.bt-kb-empty{padding:14px 4px;font-size:13px;line-height:18px;color:var(--bt-ink-3)}
.bt-kb-drop{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;padding:20px 12px;border:1px dashed var(--bt-line);border-radius:12px;background:var(--bt-hover);color:var(--bt-ink-2);text-align:center;cursor:pointer;transition:background .12s ease,border-color .12s ease}
.bt-kb-drop[data-over]{border-color:var(--bt-accent);background:color-mix(in srgb,var(--bt-accent) 10%,transparent)}
.bt-kb-drop:focus-visible{outline:2px solid var(--bt-accent);outline-offset:2px}
.bt-kb-drop svg{width:18px;height:18px;color:var(--bt-ink-3)}
.bt-kb-drop strong{font-size:13px;font-weight:500;color:var(--bt-ink)}
.bt-kb-imports{display:flex;flex-direction:column;gap:8px}
.bt-kb-import{display:flex;flex-direction:column;gap:5px;padding:10px 12px;border:1px solid var(--bt-line);border-radius:10px}
.bt-kb-import-head{display:flex;align-items:baseline;justify-content:space-between;gap:10px;font-size:12px;line-height:16px}
.bt-kb-import-head span:first-child{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bt-kb-import[data-state=error]{border-color:color-mix(in srgb,var(--bt-danger) 45%,var(--bt-line))}
.bt-kb-import[data-state=error] .bt-kb-metric{color:var(--bt-danger)}
.bt-kb-bar{height:3px;border-radius:999px;background:var(--bt-hover);overflow:hidden}
.bt-kb-bar i{display:block;height:100%;border-radius:999px;background:var(--bt-accent);transition:width .2s ease}
.bt-kb-import[data-state=error] .bt-kb-bar i{background:var(--bt-danger)}
.bt-kb-sources{display:flex;flex-direction:column}
.bt-kb-source{padding-top:8px;padding-bottom:8px}
.bt-kb-message{display:flex;align-items:center;gap:6px;margin:0 2px;font-size:12px;line-height:16px;color:var(--bt-ink-2)}
.bt-kb-message[data-error]{color:var(--bt-danger)}
.bt-kb-message[data-ok]{color:var(--bt-green)}
.bt-kb-message svg{width:13px;height:13px}
.bt-kb-preview{margin-top:10px;border:1px solid var(--bt-line);border-radius:10px;overflow:hidden}
.bt-kb-preview pre{margin:0;padding:12px;max-height:240px;overflow:auto;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:11px;line-height:17px;white-space:pre-wrap;overflow-wrap:anywhere;color:var(--bt-ink-2)}
.bt-kb-preview-foot{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px 12px;border-top:1px solid var(--bt-line);background:var(--bt-hover)}
.bt-kb-file{gap:10px}
.bt-kb-file-name{display:flex;align-items:center;gap:6px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bt-kb-file-name svg{flex:none;width:14px;height:14px;color:var(--bt-ink-3)}
.bt-kb-file-state{flex:none;font-size:11px;line-height:16px;padding:1px 8px;border-radius:999px;background:var(--bt-hover);color:var(--bt-ink-3)}
.bt-kb-file-state[data-status=indexed]{color:var(--bt-green)}
.bt-kb-loading{padding:18px 2px;font-size:13px;color:var(--bt-ink-3)}
`

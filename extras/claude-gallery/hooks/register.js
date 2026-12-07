// SPDX-License-Identifier: AGPL-3.0-only
const PANE = 'ameesh-gallery'
const VIEWS = { mine: 'À moi', active: 'En cours', roadmap: 'Roadmap' }
const STATES = {
  intake: 'En file', build: 'En cours', qa: 'En QA', validated: 'Validé',
  blocked: 'Bloqué', waiting_human: 'Attente humaine', delivered: 'Livraison consignée',
  merged: 'Fusionné', promoted: 'Déployé', closed: 'Clos',
}
const TERMINAL = new Set(['closed', 'delivered', 'merged', 'promoted'])
const PAGE = 8

const oneLine = (value) => String(value ?? '').replace(/[\p{C}\s]+/gu, ' ').trim()
const stateLabel = (state) => STATES[state] ?? oneLine(state)
const date = (timestamp) => new Date(timestamp).toISOString().slice(0, 16).replace('T', ' ') + ' UTC'
const period = (target) => {
  if (target?.precision === 'window') return target.start + ' → ' + target.end
  return target?.value ?? 'date non renseignée'
}

function issue(ref) {
  const match = /^([\w.-]+)\/([\w.-]+)#(\d+)$/.exec(ref ?? '')
  return match ? 'https://github.com/' + match[1] + '/' + match[2] + '/issues/' + match[3] : null
}

function decisionRows(data, project) {
  return data.decisions.filter((d) => !project || d.project === project).map((d) => ({
    key: 'decision-' + d.id,
    label: 'Décision #' + d.id + (d.urgent ? ' · urgente' : '') + ' · ' + oneLine(d.question),
    details: [
      d.lot ? 'Lot #' + d.lot : '',
      d.due_ts ? 'Échéance ' + date(d.due_ts * 1000) : '',
      'Voir les options dans Ameesh avec ameesh decide show ' + d.id,
      d.needs_signature ? 'Signature requise' : '',
    ].filter(Boolean),
  }))
}

function lotRows(data, view, project) {
  return data.lots.filter((lot) => (!project || lot.project === project) &&
      (view !== 'mine' || data.personal.includes(lot.id))).map((lot) => ({
    key: 'lot-' + lot.id,
    label: '#' + lot.id + ' · ' + stateLabel(lot.stage || lot.state) + ' · ' + oneLine(lot.title),
    details: [
      [oneLine(lot.project), oneLine(lot.assignee) || 'Sans responsable'].filter(Boolean).join(' · '),
      lot.next ? (lot.waiting_on ? 'Attend ' + oneLine(lot.waiting_on) : 'Suite indicative') +
        ' · ' + oneLine(lot.next) : '',
      lot.due ? 'Livraison prévue · ' + oneLine(lot.due) : '',
      ...(lot.ci ?? []).map((run) => 'CI · ' + (oneLine(run.workflow) || 'Workflow') +
        ' · ' + oneLine(run.status)),
    ].filter(Boolean),
    url: issue(lot.issue),
  }))
}

function roadmapRows(data, project) {
  return data.roadmap.filter((plan) => !project || plan.projects.includes(project)).flatMap((plan) => {
    if (!plan.milestones.length) {
      return [{ key: plan.id, label: oneLine(plan.title), details: ['Aucun jalon renseigné'] }]
    }
    return plan.milestones.map((milestone) => {
      const linked = milestone.lots
      const open = linked.filter((lot) => !TERMINAL.has(lot.state)).length
      const blocked = linked.filter((lot) => lot.state === 'blocked' || lot.state === 'waiting_human').length
      return {
        key: plan.id + '/' + milestone.id,
        label: oneLine(plan.title) + ' · ' + oneLine(milestone.title),
        details: [
          period(milestone.target) + (milestone.observed ? ' · observation consignée' : ''),
          linked.length ? open + ' ouvert(s) · ' + blocked + ' en attente · ' + (linked.length - open) + ' clos ou livrés' : 'Aucun lot lié',
          ...linked.map((lot) => '#' + lot.id + ' · ' + stateLabel(lot.state) + ' · ' + oneLine(lot.title)),
        ],
      }
    })
  })
}

function rowsFor(data, view, project) {
  if (view === 'roadmap') return roadmapRows(data, project)
  const lots = lotRows(data, view, project)
  return view === 'mine' ? [...decisionRows(data, project), ...lots] : lots
}

function heading(data, view, project, rows) {
  const total = data.lots.filter((lot) => !project || lot.project === project).length
  return VIEWS[view] + ' · ' + (project || 'Tous les projets') + ' · ' +
    rows.length + ' entrée(s) · ' + total + ' lot(s) ouvert(s)'
}

function summary(data, view, project) {
  const rows = rowsFor(data, view, project)
  return [heading(data, view, project, rows), 'Relevé · ' + date(data.as_of),
    ...rows.slice(0, PAGE).flatMap((row) => [
      row.label, ...row.details.slice(0, 3).map((line) => '  ' + line), ...(row.url ? [row.url] : []),
    ]),
    ...(rows.length ? [] : ['Aucun élément dans cette vue.']),
    ...(rows.length > PAGE ? ['+' + (rows.length - PAGE) + ' autres entrées dans le panneau.'] : []),
  ].join('\n')
}

async function loadSnapshot($) {
  // The local CLI owns identity, scope and the read-only transaction.
  const result = await $.process.run(['ameesh', 'gallery'], { timeoutMs: 8000 })
  if (result.exitCode !== 0) throw new Error('Ameesh indisponible')
  const data = JSON.parse(result.stdout)
  if (data.schema !== 'ameesh-gallery/1' || !Number.isFinite(Date.parse(data.as_of))) {
    throw new Error('Schéma non reconnu')
  }
  return data
}

async function refresh($, state) {
  const current = ++state.request
  try {
    const snapshot = await loadSnapshot($)
    if (current !== state.request) return
    state.data = snapshot
    state.error = ''
  } catch {
    if (current !== state.request) return
    // Do not leave another session's snapshot visible after identity loss.
    state.data = null
    state.error = 'Lecture impossible. Vérifie la session et la version de la CLI Ameesh.'
  }
}

export function register(on) {
  const state = { data: null, error: '', request: 0 }
  let view = 'mine'
  let project = ''
  let page = 0
  let expanded = null

  on('session.start', async ($, event, next) => {
    await $.command.register({ name: 'gallery', description: 'Voir les lots, décisions et jalons Ameesh' })
    return next(event)
  })

  on('command.run', { command: 'gallery' }, async ($, event) => {
    const [mode, requestedView, requestedProject, extra] = (event.args || '').trim().split(/\s+/)
    if (mode && (mode !== 'texte' || extra || (requestedView && !Object.hasOwn(VIEWS, requestedView)))) {
      return { text: 'Usage · /gallery ou /gallery texte [mine|active|roadmap] [projet]', isTextDisplayOnly: true }
    }
    if (mode === 'texte') {
      try {
        const snapshot = await loadSnapshot($)
        return { text: summary(snapshot, requestedView || 'mine', requestedProject || ''), isTextDisplayOnly: true }
      } catch {
        return { text: 'Lecture Ameesh impossible pour cette session.', isTextDisplayOnly: true }
      }
    }
    view = 'mine'
    project = ''
    await refresh($, state)
    page = 0
    expanded = null
    await $.ui.open({ id: PANE, title: 'Ameesh', focus: true, closeOnEscape: true })
    return {}
  })

  on('ui.render', { component: 'Pane' }, async ($, event, next) => {
    if (event.requestId !== PANE) return next(event)
    const { Box, Button, Link, Select, Text } = $.ui.resolve(event)
    const label = (text, props = {}) => Text({ children: [text], ...props })
    const redraw = () => $.ui.invalidate('ui.render')
    const reset = () => { page = 0; expanded = null; redraw() }

    const refreshButton = Button({
      key: 'refresh', label: 'Actualiser', hotkey: 'r',
      onPress: async () => { await refresh($, state); reset() },
    })
    const tabs = Object.entries(VIEWS).map(([name, text], index) => Button({
      key: name, label: text, hotkey: String(index + 1), plain: true, dimColor: view !== name,
      onPress: () => { view = name; reset() },
    }))
    const { data, error } = state
    if (!data) return Box({ flexDirection: 'column', children: [label(error), refreshButton] })

    const projects = [...new Set([
      ...data.lots.map((lot) => lot.project), ...data.decisions.map((d) => d.project),
      ...data.roadmap.flatMap((plan) => plan.projects),
    ].filter(Boolean))].sort()
    const options = [{ value: '__all__', label: 'Tous les projets' },
      ...projects.map((name) => ({ value: name, label: oneLine(name) }))]
    const selectedProject = projects.includes(project) ? project : ''
    const rows = rowsFor(data, view, selectedProject)
    const visible = rows.slice(page * PAGE, (page + 1) * PAGE)
    const list = visible.flatMap((row) => [
      Button({ key: row.key, label: row.label, plain: true, onPress: () => {
        expanded = expanded === row.key ? null : row.key
        redraw()
      } }),
      ...(expanded === row.key ? [
        ...row.details.map((line) => label(line)),
        ...(row.url ? [Link({ href: row.url, label: 'Ouvrir le ticket' })] : []),
      ] : []),
    ])
    const navigation = []
    if (page > 0) navigation.push(Button({
      key: 'prev', label: 'Précédent', onPress: () => { page--; expanded = null; redraw() },
    }))
    if ((page + 1) * PAGE < rows.length) navigation.push(Button({
      key: 'next', label: 'Suivant', onPress: () => { page++; expanded = null; redraw() },
    }))
    return Box({ flexDirection: 'column', children: [
      Box({ flexDirection: 'row', columnGap: 1, children: tabs }),
      Select({ key: 'project', options, value: projects.includes(project) ? project : '__all__', onSelect: (value) => {
        project = value === '__all__' ? '' : value
        reset()
      } }),
      label(heading(data, view, selectedProject, rows), { bold: true }),
      label('Relevé · ' + date(data.as_of), { dimColor: true }),
      ...list,
      ...(rows.length ? [] : [label(!data.human && view === 'mine' ?
        'Aucun lot personnel. Les décisions humaines nécessitent une session personnelle.' :
        'Aucun élément dans cette vue.')]),
      Box({ flexDirection: 'row', columnGap: 1, children: [...navigation, refreshButton] }),
    ] })
  })
}

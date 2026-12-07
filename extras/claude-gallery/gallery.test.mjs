// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'

const source = await readFile(new URL('./hooks/register.js', import.meta.url), 'utf8')
const { register } = await import('data:text/javascript,' + encodeURIComponent(source))
const fixture = {
  schema: 'ameesh-gallery/1', as_of: '2026-01-02T12:13:00Z', human: true,
  lots: [
    { id: 1, title: 'Bascule', project: 'nexlink', state: 'qa', issue: 'org/repo#2' },
    { id: 2, title: 'Tests', project: 'ameesh', state: 'build' },
  ],
  personal: [1],
  decisions: [{ id: 42, lot: 1, question: 'Valider la recette ?', project: 'nexlink' }],
  roadmap: [{ id: 'plan', title: 'Nexlink', projects: ['nexlink'], milestones: [
    { id: 'delivery', title: 'Recette', lots: [] },
  ] }],
}

test('one read per command, projections, navigation and refresh failure', async () => {
  const handlers = {}
  const calls = []
  const component = (type) => (props) => ({ type, ...props })
  let fail = false
  register((event, filter, handler) => { handlers[event] = handler ?? filter })
  const $ = {
    command: { register: async ({ name }) => { assert.equal(name, 'gallery') } },
    process: { run: async (argv) => {
      calls.push(argv)
      return fail ? { exitCode: 1, stderr: 'PRIVATE' } :
        { exitCode: 0, stdout: JSON.stringify(fixture) }
    } },
    ui: {
      open: async ({ id }) => { assert.equal(id, 'ameesh-gallery') },
      invalidate: () => {},
      resolve: () => Object.fromEntries(['Box', 'Button', 'Link', 'Select', 'Text']
        .map((name) => [name, component(name)])),
    },
  }
  const render = () => handlers['ui.render']($, { requestId: 'ameesh-gallery' }, () => {})
  const text = (node) => JSON.stringify(node)
  await handlers['session.start']($, {}, () => {})
  assert.equal(calls.length, 0)

  await handlers['command.run']($, { args: '' })
  let pane = await render()
  assert.match(text(pane), /Décision #42/)
  assert.doesNotMatch(text(pane), /#2 · En cours/)
  pane.children.find((child) => child.key === 'lot-1').onPress()
  assert.match(text(await render()), /github.com\/org\/repo\/issues\/2/)
  pane.children[0].children.find((button) => button.key === 'active').onPress()
  pane = await render()
  pane.children.find((child) => child.key === 'project').onSelect('ameesh')
  assert.match(text(await render()), /#2 · En cours/)
  assert.doesNotMatch(text(await render()), /#1 · En QA/)
  assert.deepEqual(calls, [['ameesh', 'gallery']])

  const reply = await handlers['command.run']($, { args: 'texte roadmap nexlink' })
  assert.match(reply.text, /Aucun lot lié/)
  assert.equal(reply.isTextDisplayOnly, true)
  fail = true
  pane = await render()
  await pane.children.at(-1).children.find((button) => button.key === 'refresh').onPress()
  pane = await render()
  assert.match(text(pane), /Lecture impossible/)
  assert.doesNotMatch(text(pane), /PRIVATE|Bascule/)
  assert.equal(calls.length, 3)
})

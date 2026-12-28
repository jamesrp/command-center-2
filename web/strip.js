// A stack of pull requests as a strip: one block for each, the first to merge at the left, colored by where it stands.
import { esc } from './common.js';

// In the order of the legend.
const STAGES = {
  merged: 'merged', agent: 'being fixed by an agent', merge_failed: 'failed to merge', conflicts: 'conflicts', failing: 'failing checks', fix: 'to fix',
  changes: 'changes requested', below: 'a change below them', ready: 'ready to merge', approved: 'approved', review: 'waiting for review', running: 'checks running',
  theirs: 'written by someone else', draft: 'draft', planned: 'planned', closed: 'closed', unread: 'not read', unknown: 'not known',
};

export const linked = (href, inner, more = '') =>
  href ? '<a href="' + esc(href) + '" rel="noreferrer"' + more + '>' + inner + '</a>' : '<span' + more + '>' + inner + '</span>';

/** Each of pulls has key, name, title, text, href and stage. */
export function stripHtml(pulls) {
  const about = p => esc([p.name, p.title, p.text].filter(Boolean).join(': '));
  const blocks = pulls.map(p =>
    '<li data-key="' + esc(p.key) + '">' + linked(p.href, esc(p.name), ' class="block ' + p.stage + '" title="' + about(p) + '" aria-label="' + about(p) + '"') + '</li>');
  const legend = Object.keys(STAGES).filter(s => pulls.some(p => p.stage === s)).map(s =>
    '<li data-key="' + s + '"><span class="swatch ' + s + '"></span>' + pulls.filter(p => p.stage === s).length + ' ' + STAGES[s] + '</li>');
  return '<ol class="strip">' + blocks.join('') + '</ol><ul class="legend">' + legend.join('') + '</ul>';
}

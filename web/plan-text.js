// Read plans and pull requests from plain lists, such as one pasted from a message or a document.

const ADDRESS = /(https?:\/\/[^\s<>()/]+\/[^\s<>()/]+\/[^\s<>()/]+\/pull\/\d+)(?:[/?#][^\s<>()]*)?/;
const FIRST = /^(?:[\w.-]+\/[\w.-]+)?#\d+\b/;
const LAST = /(?<=\()(?:[\w.-]+\/[\w.-]+)?#\d+(?=\)$)/;
const NAME = /[\w.-]+\/[\w.-]+#\d+|(?<![\w/#])#\d+\b/;
const LINK = /\[([^\]]+)\]\((https?:[^)\s]+)\)/g; // As in Markdown.

/**
 * What names a pull request in a piece of text: { pull, rest } or null, where rest is the text without it. An address
 * loses what follows its number. Of several numbers, the line's own is the one it starts with, or else one in brackets
 * at its very end: Revert "Add it (#12)" (#48).
 */
function findPull(text) {
  const match = text.match(ADDRESS) ?? text.match(FIRST) ?? text.match(LAST) ?? text.match(NAME);
  if (!match) return null;
  return { pull: match[1] ?? match[0], rest: text.slice(0, match.index) + ' ' + text.slice(match.index + match[0].length) };
}

/** One form for a name and an address of the same pull request, to notice doubles. */
export function samePull(pull) {
  const [, owner, repository, number] = pull.match(/([^/]+)\/([^/]+)\/pull\/(\d+)(?!\d)/) ?? [];
  return (owner ? owner + '/' + repository + '#' + number : pull).toLowerCase();
}

function listedTwice(pulls) {
  const seen = new Set();
  return pulls.find(p => seen.has(samePull(p)) || !seen.add(samePull(p)));
}

const MERGED = /^\[x\]\s*|\s*[([]merged[)\]]\s*$/i;

/**
 * Items of a plan, one for each line, the first to merge at the top. Returns { items, problems }.
 * repo completes a number that stands alone. chain: each item needs the one above it.
 */
export function parsePlan(text, { repo = '', chain = true } = {}) {
  const items = [];
  const problems = [];
  if (repo && !/^[\w.-]+\/[\w.-]+$/.test(repo)) problems.push('Write the repository as owner/name.');
  let bare = '';
  for (const line of text.split('\n')) {
    let rest = line.replace(/^\s*(?:[-*•]\s+|\d+[.)]\s+)?/, '').trim();
    if (!rest) continue;
    const merged = MERGED.test(rest);
    rest = rest.replace(/^\[[x ]\]\s*/i, '').replace(MERGED, '').replace(LINK, '$1 $2').trim();
    let { pull, rest: left } = findPull(rest) ?? { rest };
    if (pull?.includes('/pull/')) left = left.replace(new RegExp('#' + pull.match(/\d+$/)[0] + '\\b'), ' '); // Its number is there as well.
    const title = left.replace(/\(\s*\)/g, ' ').replace(/\s+/g, ' ').replace(/\s+([,.;])/g, '$1').replace(/^[\s:·–—,.;-]+|[\s:·–—,;-]+$/g, '');
    const item = { id: 'I' + (items.length + 1), title: title || pull, status: merged ? 'merged' : 'planned' };
    if (pull) {
      if (pull.startsWith('#') && !repo) bare ||= pull;
      item.pull_request = pull.startsWith('#') ? repo + pull : pull;
    }
    if (chain && items.length) item.depends_on = [items.at(-1).id];
    items.push(item);
  }
  if (bare) problems.push('Name the repository, because ' + bare + ' stands alone.');
  const twice = listedTwice(items.map(i => i.pull_request).filter(Boolean));
  if (twice) problems.push(twice + ' is listed twice.');
  if (items.length > 200) problems.push('A plan holds up to 200 items. This list has ' + items.length + '.');
  return { items, problems };
}

/** An ID for a new plan, from its title. */
export function planId(title, taken) {
  const base = title.toLowerCase().normalize('NFKD').replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60) || 'plan';
  let id = base;
  for (let n = 2; taken.includes(id); n++) id = base + '-' + n;
  return id;
}

/**
 * Which item each pull request belongs to. A line "S2 owner/name#41" names its item. The others go to the items that
 * have none yet (free), in order. "owner/name#41 to #56" is a range. Returns { links, problems }.
 */
export function matchPulls(text, free) {
  const links = {};
  const problems = [];
  const loose = [];
  const clean = word => findPull(word)?.pull ?? word;
  for (const line of text.split('\n').map(l => l.trim()).filter(Boolean)) {
    const range = line.match(/^([\w.-]+\/[\w.-]+)#(\d+)\s*(?:to|-|–|\.\.)\s*#?(\d+)$/i);
    const words = line.split(/[\s,]+/).filter(Boolean);
    if (range) {
      const [from, to] = [Number(range[2]), Number(range[3])];
      if (to < from || to - from >= 200) problems.push('This range does not work: ' + line);
      else for (let n = from; n <= to; n++) loose.push(range[1] + '#' + n);
    } else if (words.length === 1) loose.push(clean(words[0]));
    else if (words.length === 2) {
      if (links[words[0]]) problems.push(words[0] + ' is listed twice.');
      links[words[0]] = clean(words[1]);
    } else problems.push('Each line needs one pull request, or an item ID and its pull request: ' + line);
  }
  const open = free.filter(id => !(id in links));
  if (loose.length > open.length) problems.push('There are ' + loose.length + ' pull requests but only ' + open.length + ' items without one.');
  else loose.forEach((pull, n) => (links[open[n]] = pull));
  const twice = listedTwice(Object.values(links));
  if (twice) problems.push(twice + ' is listed twice.');
  return { links, problems };
}

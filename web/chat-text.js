import { esc } from './common.js';

/** Turn the small part of Markdown that agents use into safe HTML. Everything is escaped first. */
export function toHtml(text, linkHosts = []) {
  const parts = [];
  const fence = /^```[^\n]*\n([\s\S]*?)(?:^```[ \t]*$|$(?![\s\S]))/gm;
  let end = 0;
  for (const match of text.matchAll(fence)) {
    parts.push(blocks(text.slice(end, match.index), linkHosts), '<pre><code>' + esc(match[1]) + '</code></pre>');
    end = match.index + match[0].length;
  }
  parts.push(blocks(text.slice(end), linkHosts));
  return parts.join('');
}

const BULLET = /^\s*[-*] +/;
const NUMBER = /^\s*\d+[.)] +/;

function blocks(text, linkHosts) {
  const html = [];
  let kind = '';
  let lines = [];
  const flush = () => {
    const content = lines.map(l => inline(l, linkHosts));
    if (kind === 'p') html.push('<p>' + content.join('<br>') + '</p>');
    else if (kind) html.push('<' + kind + '>' + content.map(c => '<li>' + c + '</li>').join('') + '</' + kind + '>');
    kind = '';
    lines = [];
  };
  const add = (next, line) => {
    if (kind !== next) flush();
    kind = next;
    lines.push(line);
  };
  for (const line of text.split('\n')) {
    const heading = line.match(/^#{1,6} +(.*)/);
    if (!line.trim()) flush();
    else if (heading) {
      flush();
      html.push('<h3>' + inline(heading[1], linkHosts) + '</h3>');
    } else if (BULLET.test(line)) add('ul', line.replace(BULLET, ''));
    else if (NUMBER.test(line)) add('ol', line.replace(NUMBER, ''));
    else if ((kind === 'ul' || kind === 'ol') && /^\s/.test(line)) lines[lines.length - 1] += ' ' + line.trim();
    else add('p', line);
  }
  flush();
  return html.join('');
}

// Code and links are set aside first, so that bold text can hold them. These two characters mark their places.
const KEPT = /\uE000(\d+)\uE001/g;

function inline(text, linkHosts) {
  const kept = [];
  const keep = html => '\uE000' + (kept.push(html) - 1) + '\uE001';
  const fill = html => html.replace(KEPT, (_, n) => fill(kept[n]));
  const rest = text.replace(/[\uE000\uE001]/g, '').replace(/`([^`]+)`/g, (_, code) => keep('<code>' + esc(code) + '</code>'));
  return fill(bold(links(rest, linkHosts, keep)));
}

const bold = text => esc(text).replace(/\*\*(\S(?:.*?\S)?)\*\*/g, '<strong>$1</strong>');

// A link the person did not allow is shown as text, because a model may repeat one from an outside source.
function links(text, linkHosts, keep) {
  const pattern = /\[([^\]\n]+)\]\((https:\/\/[^\s)\uE000]+)\)|(https:\/\/[^\s<>)\]\uE000]*[^\s<>)\].,;:!?'"*\uE000])/g;
  return text.replace(pattern, (_, label, named, bare) => {
    const address = named || bare;
    if (isAllowed(address, linkHosts))
      return keep('<a href="' + esc(address) + '" target="_blank" rel="noopener noreferrer">' + (label ? bold(label) : esc(address)) + '</a>');
    return label ? label + ' (' + keep(esc(address)) + ')' : keep(esc(address));
  });
}

function isAllowed(address, linkHosts) {
  try {
    const url = new URL(address);
    return !url.username && !url.password && !url.port && linkHosts.includes(url.hostname);
  } catch {
    return false;
  }
}

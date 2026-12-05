/**
 * Wrap numbered passage citations - `[1]`, `[2][3]`, `[1, 4]` - in clickable
 * spans carrying `data-citation`. The backend numbers every context passage
 * and returns a source with the same `citation` value (feature 010).
 *
 * Runs on rendered HTML, so code is skipped: `arr[1]` inside <code>/<pre> is
 * not a citation. A bracket glued to a word (`x[1]`) is not one either.
 */
const CITATION = /(?<!\w)\[(\d{1,3}(?:\s*,\s*\d{1,3})*)\]/g;
const CODE_BLOCK = /(<pre[\s\S]*?<\/pre>|<code[\s\S]*?<\/code>)/gi;

export function linkNumericCitations(html: string): string {
  return html
    .split(CODE_BLOCK)
    .map((part, i) => (i % 2 === 1 ? part : part.replace(CITATION, wrap)))
    .join('');
}

function wrap(_match: string, list: string): string {
  const numbers = list.split(',').map(n => n.trim());
  const linked = numbers
    .map(n => `<span class="citation" data-citation="${n}">${n}</span>`)
    .join(', ');
  return `[${linked}]`;
}

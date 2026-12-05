import { describe, it, expect } from 'vitest';
import { linkNumericCitations } from './citations';

const span = (n: number) => `<span class="citation" data-citation="${n}">${n}</span>`;

describe('linkNumericCitations', () => {
  it('links a single citation', () => {
    expect(linkNumericCitations('<p>Paris [1].</p>')).toBe(`<p>Paris [${span(1)}].</p>`);
  });

  it('links chained and comma-separated citations', () => {
    expect(linkNumericCitations('a [2][3] b [1, 4]')).toBe(
      `a [${span(2)}][${span(3)}] b [${span(1)}, ${span(4)}]`,
    );
  });

  it('links a citation at the start of a paragraph', () => {
    expect(linkNumericCitations('<p>[1] says so</p>')).toBe(`<p>[${span(1)}] says so</p>`);
  });

  it('ignores indexing glued to identifiers', () => {
    expect(linkNumericCitations('<p>items[1] and x[2]</p>')).toBe('<p>items[1] and x[2]</p>');
  });

  it('ignores code', () => {
    const html = '<p>see [1]</p><pre><code>arr [1]</code></pre><p><code>[2]</code></p>';
    expect(linkNumericCitations(html)).toBe(
      `<p>see [${span(1)}]</p><pre><code>arr [1]</code></pre><p><code>[2]</code></p>`,
    );
  });
});

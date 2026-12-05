import { describe, expect, it } from 'vitest';

import { EmbeddingStatus, embeddingBanner, reembedRefusalMessage, reembedStageLabel } from './reembed-status';

const base: EmbeddingStatus = {
    state: 'ok',
    configured: { model: 'Qwen/Qwen3-Embedding-0.6B', dimension: 1024 },
    record: { model: 'Qwen/Qwen3-Embedding-0.6B', dimension: 1024, set_by: 'reembed', updated_at: null },
    snapshot: null,
    reembed_active: false,
};

describe('reembedStageLabel', () => {
    it('names every stage of the gated re-embed', () => {
        for (const stage of ['snapshot', 'resize', 'chunks', 'concepts', 'index', 'record']) {
            expect(reembedStageLabel(stage)).not.toBe(stage);
        }
        expect(reembedStageLabel('snapshot')).toContain('rollback snapshot');
    });

    it('passes unknown stages through and shows a dash for none', () => {
        expect(reembedStageLabel('something-new')).toBe('something-new');
        expect(reembedStageLabel('')).toBe('—');
        expect(reembedStageLabel(undefined)).toBe('—');
    });
});

describe('reembedRefusalMessage', () => {
    it('explains documents still processing, with the count', () => {
        expect(reembedRefusalMessage({ reason: 'documents_processing', documents: ['a', 'b'] }))
            .toContain('2 documents are still being processed');
        expect(reembedRefusalMessage({ reason: 'documents_processing', documents: ['a'] }))
            .toContain('1 document is still being processed');
    });

    it('explains a graph rebuild in progress', () => {
        expect(reembedRefusalMessage({ reason: 'graph_reprocess_active' })).toContain('concept graph');
    });

    it('explains a re-embed already running', () => {
        expect(reembedRefusalMessage({ reason: 'reembed_active' })).toBe('A re-embed is already running.');
    });

    it('falls back to the server error text', () => {
        expect(reembedRefusalMessage({ error: 'boom' })).toBe('boom');
        expect(reembedRefusalMessage(null)).toBe('The re-embed could not start.');
    });
});

describe('embeddingBanner', () => {
    it('is silent when vector search works or the library is empty', () => {
        expect(embeddingBanner(base)).toBeNull();
        expect(embeddingBanner({ ...base, state: 'unset', record: null })).toBeNull();
        expect(embeddingBanner(null)).toBeNull();
    });

    it('names both models on a mismatch', () => {
        const banner = embeddingBanner({
            ...base,
            state: 'mismatch',
            record: { model: 'BAAI/bge-m3', dimension: 1024, set_by: 'migration', updated_at: null },
        });
        expect(banner).toContain('BAAI/bge-m3 (1024)');
        expect(banner).toContain('Qwen/Qwen3-Embedding-0.6B (1024)');
        expect(banner).toContain('keyword-only');
    });

    it('explains a partial re-embed and that reverting the config does not fix it', () => {
        const banner = embeddingBanner({
            ...base,
            state: 'partial',
            snapshot: { model: 'BAAI/bge-m3', dimension: 1024, chunks: 10, concepts: 2,
                        created_at: null, run_state: 'running' },
        });
        expect(banner).toContain('did not finish');
        expect(banner).toContain('BAAI/bge-m3 (1024)');
        expect(banner).toContain('flask reembed-rollback --yes');
        expect(banner).toContain('does not fix');
    });

    it('says a re-embed is running, not that it failed, while one is active', () => {
        const banner = embeddingBanner({
            ...base,
            state: 'partial',
            reembed_active: true,
            reembed_running: true,
            snapshot: { model: 'BAAI/bge-m3', dimension: 1024, chunks: 10, concepts: 2,
                        created_at: null, run_state: 'running' },
        });
        expect(banner).toContain('is running');
        expect(banner).toContain('keyword-only');
        expect(banner).not.toContain('did not finish');
    });

    it('treats a key left by a dead run as not running', () => {
        const banner = embeddingBanner({
            ...base,
            state: 'partial',
            reembed_active: true,
            reembed_running: false,
            snapshot: { model: 'BAAI/bge-m3', dimension: 1024, chunks: 10, concepts: 2,
                        created_at: null, run_state: 'running' },
        });
        expect(banner).toContain('did not finish');
    });

    it('explains an unreadable guard', () => {
        expect(embeddingBanner({ ...base, state: 'unknown' })).toContain('flask embedding-status');
    });

    it('points an unrecorded library at embedding-adopt', () => {
        const banner = embeddingBanner({ ...base, state: 'unrecorded', record: null });
        expect(banner).toContain('flask embedding-adopt --yes');
    });
});

// Display logic for the gated re-embed and the embedding model guard (feature 011, US2;
// specs/011-qwen3-retrieval-models/contracts/embedding-switch.md, sections 2-3).

export interface EmbeddingModelRef {
    model: string;
    dimension: number;
}

export interface EmbeddingStatus {
    state: 'ok' | 'unset' | 'mismatch' | 'unrecorded' | 'partial' | 'unknown';
    configured: EmbeddingModelRef;
    record: (EmbeddingModelRef & { set_by: string; updated_at: string | null }) | null;
    snapshot: (EmbeddingModelRef & {
        chunks: number; concepts: number; created_at: string | null;
        run_state: 'running' | 'done' | 'restored';
    }) | null;
    reembed_active: boolean;
    /** A re-embed or rollback holds the database lock (the key can outlive a dead run). */
    reembed_running?: boolean;
    index_present?: boolean | null;
}

export interface ReembedRefusal {
    error?: string;
    reason?: 'documents_processing' | 'reembed_active' | 'graph_reprocess_active' | string;
    documents?: string[];
}

const STAGE_LABELS: Record<string, string> = {
    snapshot: 'Saving current vectors (rollback snapshot)',
    resize: 'Resizing vector columns',
    chunks: 'Re-embedding chunks',
    concepts: 'Re-embedding concepts',
    index: 'Rebuilding search index',
    record: 'Recording the new model',
};

export function reembedStageLabel(stage: string | null | undefined): string {
    if (!stage) return '—';
    return STAGE_LABELS[stage] ?? stage;
}

export function reembedRefusalMessage(body: ReembedRefusal | null | undefined): string {
    switch (body?.reason) {
        case 'documents_processing': {
            const n = body.documents?.length ?? 0;
            return `${n} document${n === 1 ? ' is' : 's are'} still being processed. ` +
                'Retry the re-embed when processing finishes.';
        }
        case 'reembed_active':
            return 'A re-embed is already running.';
        case 'graph_reprocess_active':
            return 'The concept graph is being rebuilt. Retry the re-embed when it finishes.';
        default:
            return body?.error || 'The re-embed could not start.';
    }
}

const fmt = (m: EmbeddingModelRef) => `${m.model} (${m.dimension})`;

/** A warning for the settings page, or null when vector search is working. */
export function embeddingBanner(status: EmbeddingStatus | null | undefined): string | null {
    if (!status) return null;
    if (status.state === 'mismatch' && status.record) {
        return `Vector search is off: the library was embedded with ${fmt(status.record)}, ` +
            `but the configured model is ${fmt(status.configured)}. Search is keyword-only and new ` +
            'documents wait. Re-embed the library, or set the configuration back and restart.';
    }
    if (status.state === 'partial' && status.reembed_running) {
        return 'A re-embed is running. Search is keyword-only and new documents wait until it finishes.';
    }
    if (status.state === 'partial') {
        const saved = status.snapshot ? ` The vectors saved before it (${fmt(status.snapshot)}) are kept.` : '';
        return 'Vector search is off: a re-embed did not finish, so the library may hold vectors from two ' +
            `models.${saved} Run the re-embed again, or restore them with \`flask reembed-rollback --yes\`. ` +
            'Changing the configuration back does not fix this.';
    }
    if (status.state === 'unknown') {
        return 'Vector search is off: the embedding model check cannot read the database ' +
            '(migrations not applied yet?). See `flask embedding-status`.';
    }
    if (status.state === 'unrecorded') {
        return 'Vector search is off: the library has vectors but no record of the model that made them. ' +
            `If ${fmt(status.configured)} produced them, run \`flask embedding-adopt --yes\`; ` +
            'otherwise re-embed the library.';
    }
    return null;
}

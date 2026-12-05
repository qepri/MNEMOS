import { ComponentFixture, TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ToastrService } from 'ngx-toastr';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { SettingsChatTabComponent } from './settings-chat-tab.component';

// Feature 011, US2: the embedding model banner and the re-embed 409.
describe('SettingsChatTabComponent re-embed and embedding status', () => {
    let fixture: ComponentFixture<SettingsChatTabComponent>;
    let http: HttpTestingController;
    const toastr = { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() };

    beforeEach(async () => {
        vi.clearAllMocks();
        await TestBed.configureTestingModule({
            imports: [SettingsChatTabComponent],
            providers: [
                provideHttpClient(),
                provideHttpClientTesting(),
                { provide: ToastrService, useValue: toastr },
            ],
        }).compileComponents();
        fixture = TestBed.createComponent(SettingsChatTabComponent);
        http = TestBed.inject(HttpTestingController);
    });

    afterEach(() => {
        fixture.destroy();
        vi.restoreAllMocks();
    });

    const flushStatus = (body: object) =>
        http.expectOne('/api/settings/embedding-status').flush(body);
    // Zoneless: whenStable does not wait for the component's own awaited promise.
    const settle = () => new Promise((resolve) => setTimeout(resolve));

    it('shows a banner naming both models on a mismatch', async () => {
        flushStatus({
            state: 'mismatch',
            configured: { model: 'Qwen/Qwen3-Embedding-0.6B', dimension: 1024 },
            record: { model: 'BAAI/bge-m3', dimension: 1024, set_by: 'migration', updated_at: null },
            snapshot: null,
            reembed_active: false,
        });
        await settle();

        // The tab's template renders only once chat preferences load, so this
        // asserts the bound value (template: `@if (embeddingBanner(); as banner)`).
        const banner = fixture.componentInstance.embeddingBanner();
        expect(banner).toContain('BAAI/bge-m3 (1024)');
        expect(banner).toContain('Qwen/Qwen3-Embedding-0.6B (1024)');
    });

    it('shows no banner when the record matches', async () => {
        flushStatus({
            state: 'ok',
            configured: { model: 'BAAI/bge-m3', dimension: 1024 },
            record: { model: 'BAAI/bge-m3', dimension: 1024, set_by: 'reembed', updated_at: null },
            snapshot: null,
            reembed_active: false,
        });
        await settle();

        expect(fixture.componentInstance.embeddingStatus()?.state).toBe('ok');
        expect(fixture.componentInstance.embeddingBanner()).toBeNull();
    });

    it('turns a 409 into a warning with the reason, not an error', async () => {
        flushStatus({ state: 'ok', configured: { model: 'm', dimension: 1 }, record: null,
                      snapshot: null, reembed_active: false });
        vi.spyOn(window, 'confirm').mockReturnValue(true);

        const pending = fixture.componentInstance.handleReembedLibrary();
        http.expectOne({ method: 'POST', url: '/api/settings/reembed' }).flush(
            { error: 'busy', reason: 'documents_processing', documents: ['d1', 'd2'] },
            { status: 409, statusText: 'Conflict' },
        );
        await pending;

        expect(toastr.warning).toHaveBeenCalledWith(
            expect.stringContaining('2 documents are still being processed'), 'Re-embed not started');
        expect(toastr.error).not.toHaveBeenCalled();
        expect(fixture.componentInstance.reembedState()).toBeNull();
    });

    it('labels the new stage names', () => {
        flushStatus({ state: 'unset', configured: { model: 'm', dimension: 1 }, record: null,
                      snapshot: null, reembed_active: false });
        fixture.componentInstance.reembedStage.set('snapshot');
        expect(fixture.componentInstance.reembedStageLabel()).toContain('rollback snapshot');
    });
});

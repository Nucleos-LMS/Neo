// Alpine.data() blocks for the CSP-safe Alpine build (@alpinejs/csp).
//
// The CSP-safe build refuses to call `new Function()` to evaluate
// inline expressions in `x-data`, `@click`, `x-show`, etc — which is
// what lets us drop `unsafe-eval` from the script-src CSP. The price
// is that every `x-data` reference must resolve to a registered
// component here; in-template literals like `x-data="{ open: false }"`
// stop working.
//
// Ticket: web-tech-debt-csp-and-ux-cleanup #2.

document.addEventListener('alpine:init', () => {
    // Kebab-menu popover used on /integrations cards (one per row that
    // has secondary actions). `@click.outside="close"` collapses it
    // when the user taps elsewhere.
    Alpine.data('kebab', () => ({
        open: false,
        toggle() { this.open = !this.open; },
        close() { this.open = false; },
    }));

    // Rotate-key inline form (api_key integrations). Same shape as
    // kebab but kept as its own component so the template stays
    // self-documenting.
    Alpine.data('rotateKey', () => ({
        open: false,
        toggle() { this.open = !this.open; },
    }));

    // "＋ Add integration" scaffold form on /integrations. Collapsible;
    // derives a slug from the display name and shows/hides the auth-specific
    // fields by kind. The CSP-safe build only evaluates property refs and
    // method calls (no inline expressions), so `!open` is exposed as the
    // `closed` getter and every x-show references a plain property/getter.
    Alpine.data('addIntegration', () => ({
        open: false,
        displayName: '',
        slug: '',
        kind: 'api_key',
        authHeaderStyle: 'Bearer {key}',
        // The user can hand-edit the slug; once they do, stop auto-deriving.
        slugTouched: false,
        get closed() { return !this.open; },
        get kindIsOauth() { return this.kind === 'oauth'; },
        get kindIsBrowser() { return this.kind === 'browser_session'; },
        get kindNeedsKey() { return this.kind === 'api_key' || this.kind === 'bearer'; },
        toggle() { this.open = !this.open; },
        deriveSlug() {
            if (this.slugTouched) return;
            this.slug = (this.displayName || '')
                .toLowerCase()
                .replace(/[^a-z0-9]+/g, '_')
                .replace(/^_+|_+$/g, '');
        },
    }));
});

document.addEventListener('alpine:init', () => {
    // --- New-org setup wizard (/integrations, super-admin section) --------
    // CSP-safe: templates reference only these bare properties/methods.

    // Rendered Slack app manifest: fetch → show → copy/download.
    Alpine.data('setupManifest', () => ({
        text: '',
        error: '',
        copyLabel: 'Copy',
        get slug() { return this.$el.dataset.slug; },
        async load() {
            this.error = '';
            try {
                const resp = await fetch(`/api/setup/${this.slug}/manifest`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: '{}',
                });
                if (!resp.ok) {
                    const j = await resp.json().catch(() => ({}));
                    this.error = j.error || `manifest fetch failed (${resp.status})`;
                    return;
                }
                this.text = await resp.text();
            } catch (e) {
                this.error = String(e);
            }
        },
        async copy() {
            try {
                await navigator.clipboard.writeText(this.text);
                this.copyLabel = 'Copied ✓';
                setTimeout(() => { this.copyLabel = 'Copy'; }, 1500);
            } catch (e) {
                this.error = 'Clipboard blocked — select the text and copy manually.';
            }
        },
        download() {
            const blob = new Blob([this.text], { type: 'text/yaml' });
            const a = document.createElement('a');
            a.href = URL.createObjectURL(blob);
            a.download = `echo-${this.slug}-app-manifest.yaml`;
            a.click();
            URL.revokeObjectURL(a.href);
        },
    }));

    // Credential paste form: collect named inputs → POST → render verdict.
    Alpine.data('setupCreds', () => ({
        busy: false,
        okMsg: '',
        errorText: '',
        noteText: '',
        get slug() { return this.$el.dataset.slug; },
        get submitLabel() { return this.busy ? 'Validating…' : 'Validate & Save'; },
        async save() {
            this.busy = true;
            this.okMsg = ''; this.errorText = ''; this.noteText = '';
            const fields = {};
            this.$el.querySelectorAll('input[name]').forEach((el) => {
                if (el.value) fields[el.name] = el.value;
            });
            try {
                const resp = await fetch(`/api/setup/${this.slug}/credentials`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(fields),
                });
                const j = await resp.json().catch(() => ({}));
                if (resp.ok && j.ok) {
                    this.okMsg = `Saved ${j.written}. ${j.next || ''}`;
                    this.noteText = (j.notes || []).join(' · ');
                    // Secrets never linger in the DOM after a successful save.
                    this.$el.querySelectorAll('input[type=password]').forEach((el) => { el.value = ''; });
                } else {
                    this.errorText = (j.errors || [j.error || j.detail || `save failed (${resp.status})`]).join(' · ');
                    this.noteText = (j.notes || []).join(' · ');
                }
            } catch (e) {
                this.errorText = String(e);
            } finally {
                this.busy = false;
            }
        },
    }));
});

document.addEventListener('alpine:init', () => {
    // --- Phase G: per-device share management on /integrations -------------
    Alpine.data('deviceShare', () => ({
        busy: false,
        okMsg: '',
        errorText: '',
        get deviceId() { return this.$el.dataset.device; },
        async _post(action, email) {
            this.busy = true;
            this.okMsg = ''; this.errorText = '';
            try {
                const resp = await fetch(`/api/devices/${this.deviceId}/${action}`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ email }),
                });
                const j = await resp.json().catch(() => ({}));
                if (resp.ok && j.ok) {
                    this.okMsg = action === 'share'
                        ? `Shared with ${email}.` : `Revoked ${email}.`;
                    setTimeout(() => window.location.reload(), 700);
                } else {
                    this.errorText = j.error || `${action} failed (${resp.status})`;
                }
            } catch (e) {
                this.errorText = String(e);
            } finally {
                this.busy = false;
            }
        },
        // CSP-build Alpine invokes the referenced method with the DOM event
        // as its argument — no inline expressions, so read targets from it.
        async share(evt) {
            if (evt && evt.preventDefault) evt.preventDefault();
            const input = this.$el.querySelector('input[name=email]');
            const email = ((input && input.value) || '').trim();
            if (email) await this._post('share', email);
        },
        async revoke(evt) {
            const email = evt && evt.target ? (evt.target.dataset.email || '') : '';
            if (email) await this._post('revoke', email);
        },
    }));
});

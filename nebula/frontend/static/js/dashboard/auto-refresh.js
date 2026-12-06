// Dashboard auto-refresh: keeps the scenario list in sync without a manual reload.
//
// The list is rendered server-side from the database, so completion (running →
// completed) and deletion only reach the page when it is fetched again. This
// module polls the dashboard JSON API and reloads only when the visible data
// actually changed, never while a modal or an input is in use.
const DashboardAutoRefresh = {
    timer: null,
    signature: null,
    stopped: false,

    init() {
        const API = window.NebulaApi || {};
        const url = API.dashboard || '/platform/api/dashboard';
        const cfg = window.NebulaConfig || {};
        this.intervalMs = cfg.dashboardRefreshMs || 5000;
        this.url = url;
        // Baseline from the rendered page so the first poll does not reload.
        this.signature = this.readRenderedSignature();
        this.schedule();
        document.addEventListener('visibilitychange', () => {
            if (!document.hidden) this.tick();
        });
    },

    // Scenario rows expose name/status in the DOM; use them as the baseline.
    readRenderedSignature() {
        const rows = document.querySelectorAll('tr[data-scenario-name]');
        if (!rows.length) return null;
        return Array.from(rows)
            .map((r) => `${r.dataset.scenarioName}|${r.dataset.scenarioStatus || ''}`)
            .sort()
            .join('\n');
    },

    signatureOf(payload) {
        const list = Array.isArray(payload) ? payload : [];
        return list
            .map((s) => `${s.name}|${s.status || ''}`)
            .sort()
            .join('\n');
    },

    schedule() {
        if (this.timer) clearInterval(this.timer);
        this.timer = setInterval(() => this.tick(), this.intervalMs);
    },

    // Do not reload under the operator's feet.
    isBusy() {
        if (document.hidden) return true;
        if (document.querySelector('.modal.show')) return true;
        const active = document.activeElement;
        if (active && active.closest && active.closest('input, textarea, select, [contenteditable="true"]')) {
            return true;
        }
        return false;
    },

    // A reload aborts every pending fetch: the agent answer would die with a
    // "NetworkError" in the chat. Wait until the request finishes.
    chatBusy() {
        if (Number(window.NebulaPendingChatRequests || 0) > 0) return true;
        const chat = document.getElementById('nb-chat');
        return Boolean(chat && chat.dataset && chat.dataset.open === 'true');
    },

    async tick() {
        if (this.stopped || this.isBusy()) return;
        if (this.pendingReload && !this.chatBusy()) {
            this.pendingReload = false;
            window.location.reload();
            return;
        }
        try {
            const response = await fetch(this.url, {
                credentials: 'same-origin',
                cache: 'no-store',
                headers: { Accept: 'application/json' },
            });
            if (response.status === 401 || response.status === 403) {
                this.stopped = true;
                return;
            }
            if (!response.ok) return;
            const payload = await response.json();
            const next = this.signatureOf(payload);
            if (this.signature === null) {
                this.signature = next;
                return;
            }
            if (next !== this.signature) {
                this.signature = next;
                if (this.chatBusy()) {
                    this.pendingReload = true;
                    return;
                }
                window.location.reload();
            }
        } catch (error) {
            // Network hiccup: keep polling.
        }
    },
};

export default DashboardAutoRefresh;

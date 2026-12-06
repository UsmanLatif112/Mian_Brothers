/* Number display — strip trailing .0 / .00 / .000 across the app */
(function initOfNumberFormat() {
    function ofNum(value, maxDecimals) {
        const maxDp = maxDecimals == null ? 3 : Number(maxDecimals);
        const x = Number(value);
        if (!Number.isFinite(x)) return '0';
        const fixed = x.toFixed(Number.isFinite(maxDp) ? Math.max(0, maxDp) : 3);
        const cleaned = String(parseFloat(fixed));
        const parts = cleaned.split('.');
        parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ',');
        return parts.join('.');
    }

    function ofMoney(value, maxDecimals) {
        return 'PKR ' + ofNum(value, maxDecimals == null ? 2 : maxDecimals);
    }

    window.ofNum = ofNum;
    window.ofMoney = ofMoney;
})();

/* Global motion loader — card + fuel pump; nav resume kept until window.load */
(function initOfLoader() {
    let busy = 0;
    let shownAt = 0;
    let hideTimer = null;
    let safetyTimer = null;
    let safetyDeadline = 0;
    const MIN_MS = 280;
    const MAX_MS = 45000; /* restore/CRUD ceiling; normal nav clears on turbo:load */
    const NAV_KEY = 'ofNavLoad';
    const NAV_MSG = 'ofNavMsg';
    const navPendingAtBoot = !!window.__ofNavPending;

    function el() {
        return document.getElementById('ofLoader');
    }

    function setCopy(message, sub) {
        const label = document.getElementById('ofLoaderLabel');
        const subEl = document.getElementById('ofLoaderSub');
        if (label && message) label.textContent = message;
        if (subEl) subEl.textContent = sub || (subEl.textContent || 'OctaneFlow');
    }

    function kickMotion(node) {
        /* Restart CSS keyframes so motion never resumes from a paused hidden timeline */
        node.classList.remove('is-on');
        void node.offsetWidth;
        node.classList.add('is-on');
    }

    function paint(on) {
        const node = el();
        if (!node) return;
        if (on) {
            kickMotion(node);
            node.setAttribute('aria-hidden', 'false');
        } else {
            node.classList.remove('is-on');
            node.setAttribute('aria-hidden', 'true');
        }
        document.documentElement.classList.toggle('of-loading', !!on);
    }

    function clearNavFlag() {
        try {
            sessionStorage.removeItem(NAV_KEY);
            sessionStorage.removeItem(NAV_MSG);
        } catch (e) {}
        window.__ofNavPending = false;
    }

    function markNav(message) {
        try {
            sessionStorage.setItem(NAV_KEY, '1');
            sessionStorage.setItem(NAV_MSG, message || 'Loading…');
        } catch (e) {}
    }

    function forceOff() {
        busy = 0;
        clearNavFlag();
        if (hideTimer) clearTimeout(hideTimer);
        if (safetyTimer) clearTimeout(safetyTimer);
        hideTimer = null;
        safetyTimer = null;
        safetyDeadline = 0;
        document.documentElement.classList.remove('of-leaving');
        paint(false);
    }

    function armSafety(maxMs) {
        const ms = Number(maxMs);
        const span = Number.isFinite(ms) && ms > MAX_MS ? ms : MAX_MS;
        const deadline = Date.now() + span;
        /* A later "Saving…" must not cut short a long revert that is already on screen. */
        if (safetyTimer && deadline <= safetyDeadline) return;
        safetyDeadline = deadline;
        if (safetyTimer) clearTimeout(safetyTimer);
        safetyTimer = setTimeout(forceOff, Math.max(0, safetyDeadline - Date.now()));
    }

    function reveal(message, sub, maxMs) {
        if (hideTimer) {
            clearTimeout(hideTimer);
            hideTimer = null;
        }
        shownAt = Date.now();
        setCopy(message || 'Loading…', sub);
        paint(true);
        armSafety(maxMs);
    }

    window.ofLoader = {
        show(message, sub, maxMs) {
            busy += 1;
            reveal(message || 'Working…', sub, maxMs);
        },
        /** Update copy / keep visible without stacking busy count. */
        stay(message, sub, maxMs) {
            if (busy < 1) busy = 1;
            reveal(message || 'Loading…', sub, maxMs);
        },
        showNav(message) {
            /* Full-page handoff only (no Turbo). Marks sessionStorage for next document. */
            const msg = message || 'Loading…';
            markNav(msg);
            document.documentElement.classList.remove('of-leaving');
            busy = Math.max(busy, 1);
            reveal(msg);
        },
        hide(force) {
            if (force) {
                forceOff();
                return;
            }
            busy = Math.max(0, busy - 1);
            if (busy > 0) return;
            const wait = Math.max(0, MIN_MS - (Date.now() - shownAt));
            if (hideTimer) clearTimeout(hideTimer);
            hideTimer = setTimeout(() => {
                hideTimer = null;
                if (busy === 0) forceOff();
            }, wait);
        },
        wrap(promise, message) {
            this.show(message);
            return Promise.resolve(promise).finally(() => this.hide());
        },
    };

    /** Same-origin navigate with full loader (Turbo when available). */
    window.ofNavigate = function ofNavigate(url, message) {
        const msg = message || 'Loading…';
        if (!url) return;
        if (window.Turbo && typeof window.Turbo.visit === 'function') {
            window.ofLoader.show(msg);
            window.Turbo.visit(url);
            return;
        }
        window.ofLoader.showNav(msg);
        window.location.href = url;
    };

    /** Reload current page via Turbo (no full tab refresh). */
    window.ofReload = function ofReload(message) {
        const msg = message || 'Loading…';
        if (window.Turbo && typeof window.Turbo.visit === 'function') {
            window.ofLoader.show(msg);
            window.Turbo.visit(window.location.href, { action: 'replace' });
            return;
        }
        window.ofLoader.showNav(msg);
        window.location.reload();
    };

    // Hard refresh / normal open: never leave a stuck loader.
    // Nav handoff (sessionStorage) is settled by base.html within ~420ms.
    if (!navPendingAtBoot) {
        forceOff();
    } else {
        const node = el();
        if (node && !node.classList.contains('is-on')) {
            reveal(window.__ofNavMsg || 'Loading…');
        }
        // Short safety — base.html also settles; do not keep spinner for 45s on refresh
        if (safetyTimer) clearTimeout(safetyTimer);
        safetyTimer = setTimeout(forceOff, 2500);
    }

    // Only mutate requests show loader by default (GET polling must not hang UI)
    const nativeFetch = window.fetch.bind(window);
    window.fetch = function ofFetch(input, init) {
        const opts = init || {};
        const method = String((opts && opts.method) || 'GET').toUpperCase();
        const silent = !!(opts && opts.ofSilent) || method === 'GET' || method === 'HEAD';
        if (!silent) {
            window.ofLoader.show(
                method === 'DELETE' ? 'Deleting…' : 'Saving…'
            );
        }
        const nextInit = Object.assign({}, opts);
        delete nextInit.ofSilent;
        return nativeFetch(input, nextInit).finally(() => {
            if (!silent) window.ofLoader.hide();
        });
    };

    document.addEventListener('click', (e) => {
        const a = e.target.closest && e.target.closest('a[href]');
        if (!a || e.defaultPrevented || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
        if (a.target && a.target !== '_self') return;
        if (a.hasAttribute('download')) return;
        if (a.dataset.noLoader === '1') return;
        const href = a.getAttribute('href') || '';
        if (!href || href.startsWith('#') || href.startsWith('javascript:')) return;
        try {
            const url = new URL(href, window.location.href);
            if (url.origin !== window.location.origin) return;
            if (url.pathname === window.location.pathname
                && url.search === window.location.search
                && url.hash) return;
        } catch (_) {
            return;
        }
        // Turbo Drive keeps the tab alive — turbo-nav.js owns the loader
        if (window.__ofTurboNav || window.Turbo) return;
        window.ofLoader.showNav('Loading…');
    }, true);

    window.addEventListener('pageshow', () => {
        // F5 / back-forward: clear leftover flags; if no Turbo visit in flight, hide
        clearNavFlag();
        setTimeout(() => {
            if (window.__ofTurboVisitActive) return;
            forceOff();
        }, 600);
    });

    window.addEventListener('load', () => {
        setTimeout(() => {
            if (window.__ofTurboVisitActive) return;
            if (!window.__ofNavPending) forceOff();
        }, 500);
    }, { once: true });
})();

/* Modern floating toasts */
(function initOfToasts() {
    const TITLES = {
        success: 'Saved',
        danger: 'Attention',
        warning: 'Notice',
        info: 'Update',
    };
    const ICONS = {
        success: 'bi-check-lg',
        danger: 'bi-exclamation-lg',
        warning: 'bi-exclamation-triangle',
        info: 'bi-info-lg',
    };

    function host() {
        return document.getElementById('ofToastHost');
    }

    function dismissToast(node) {
        if (!node || node.classList.contains('is-leaving')) return;
        node.classList.add('is-leaving');
        setTimeout(() => node.remove(), 280);
    }

    function armToast(node) {
        const closeBtn = node.querySelector('[data-toast-dismiss]');
        closeBtn?.addEventListener('click', () => dismissToast(node));
        const ms = Number(node.dataset.toastMs || 4800);
        const bar = node.querySelector('.of-toast-progress');
        if (bar) bar.style.animationDuration = `${ms}ms`;
        setTimeout(() => dismissToast(node), ms);
    }

    window.ofToast = function ofToast(message, kind, opts) {
        const k = (kind || 'info');
        const options = opts || {};
        const root = host();
        if (!root) return null;
        const node = document.createElement('div');
        node.className = `of-toast of-toast-${k}`;
        node.setAttribute('role', 'status');
        node.dataset.ofToast = '1';
        node.dataset.toastKind = k;
        if (options.ms) node.dataset.toastMs = String(options.ms);
        node.innerHTML = `
            <span class="of-toast-icon" aria-hidden="true"><i class="bi ${ICONS[k] || ICONS.info}"></i></span>
            <div class="of-toast-copy">
                <p class="of-toast-title">${options.title || TITLES[k] || TITLES.info}</p>
                <p class="of-toast-text"></p>
            </div>
            <button type="button" class="of-toast-close" data-toast-dismiss aria-label="Dismiss"><i class="bi bi-x-lg"></i></button>
            <span class="of-toast-progress"></span>`;
        node.querySelector('.of-toast-text').textContent = message || '';
        root.appendChild(node);
        armToast(node);
        return node;
    };

    function boot() {
        document.querySelectorAll('[data-of-toast]:not([data-of-toast-armed])').forEach((node) => {
            node.dataset.ofToastArmed = '1';
            armToast(node);
        });
    }
    window.ofToastsRefresh = boot;
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', boot, { once: true });
    } else {
        boot();
    }
})();

/* In-app confirm / alert / prompt — no browser dialogs */
(function initOfConfirm() {
    // Turbo re-evaluates body scripts; never stack duplicate submit/confirm handlers
    if (window.__ofConfirmInit) return;
    window.__ofConfirmInit = true;

    let resolvePromise = null;
    let mode = 'confirm'; // confirm | alert | prompt
    let modalInstance = null;

    function getModal() {
        const el = document.getElementById('ofConfirmModal');
        if (!el || typeof bootstrap === 'undefined') return null;
        // Permanent modal can outlive a stale Bootstrap instance after body swaps
        if (!modalInstance || modalInstance._element !== el) {
            modalInstance = bootstrap.Modal.getOrCreateInstance(el);
        }
        return { el, modal: modalInstance };
    }

    /**
     * @param {object|string} opts
     * @returns {Promise<boolean|string|null>}
     */
    window.ofConfirm = function ofConfirm(opts) {
        const options = typeof opts === 'string' ? { message: opts } : (opts || {});
        const title = options.title || 'Confirm';
        const message = options.message || 'Are you sure?';
        const alertOnly = !!options.alertOnly;
        const isPrompt = !!options.prompt;
        const confirmLabel = options.confirmLabel
            || (alertOnly || isPrompt ? 'OK' : (options.danger === false ? 'Confirm' : 'Delete'));
        const cancelLabel = options.cancelLabel || 'Cancel';
        const danger = alertOnly || isPrompt ? false : options.danger !== false;

        mode = isPrompt ? 'prompt' : (alertOnly ? 'alert' : 'confirm');

        const ctx = getModal();
        if (!ctx) {
            if (isPrompt) return Promise.resolve(options.defaultValue || '');
            if (alertOnly) return Promise.resolve(true);
            return Promise.resolve(true);
        }

        const { el, modal } = ctx;
        const titleEl = el.querySelector('#ofConfirmTitle');
        const msgEl = el.querySelector('#ofConfirmMessage');
        const okBtn = el.querySelector('#ofConfirmOk');
        const cancelBtn = el.querySelector('#ofConfirmCancel');
        const inputWrap = el.querySelector('#ofConfirmInputWrap');
        const inputEl = el.querySelector('#ofConfirmInput');

        if (titleEl) titleEl.textContent = title;
        if (msgEl) {
            msgEl.textContent = message || '';
            msgEl.classList.toggle('d-none', !message);
            msgEl.classList.toggle('mb-0', !isPrompt);
        }
        if (inputWrap && inputEl) {
            inputWrap.classList.toggle('d-none', !isPrompt);
            if (isPrompt) {
                inputEl.value = options.defaultValue != null ? String(options.defaultValue) : '';
                inputEl.placeholder = options.placeholder || '';
                setTimeout(() => inputEl.focus(), 200);
            }
        }
        if (okBtn) {
            okBtn.textContent = confirmLabel;
            okBtn.className = danger
                ? 'btn btn-danger px-3'
                : 'btn btn-primary-custom px-3';
        }
        if (cancelBtn) {
            cancelBtn.textContent = cancelLabel;
            cancelBtn.classList.toggle('d-none', alertOnly);
        }

        // Stack above any open Bootstrap modal. The parent modal's focus trap
        // steals mousedown focus and the click on OK / close never fires.
        const paused = [];
        document.querySelectorAll('.modal.show').forEach((m) => {
            if (m === el) return;
            const inst = window.bootstrap && window.bootstrap.Modal
                ? window.bootstrap.Modal.getInstance(m)
                : null;
            if (inst && inst._focustrap) {
                inst._focustrap.deactivate();
                paused.push(inst);
            }
        });
        el._ofPausedTraps = paused;
        if (el.parentNode !== document.body || el.nextElementSibling) {
            document.body.appendChild(el);
        }
        el.classList.add('of-confirm-stacked');
        document.body.classList.add('of-confirm-open');
        const onShown = () => {
            el.removeEventListener('shown.bs.modal', onShown);
            const backs = document.querySelectorAll('.modal-backdrop');
            const back = backs[backs.length - 1];
            if (back) back.classList.add('of-confirm-backdrop');
        };
        el.addEventListener('shown.bs.modal', onShown);

        return new Promise((resolve) => {
            resolvePromise = resolve;
            modal.show();
        });
    };

    /** Info / block alert (single OK). */
    window.ofAlert = function ofAlert(opts) {
        const options = typeof opts === 'string' ? { message: opts } : (opts || {});
        return window.ofConfirm({
            title: options.title || 'Notice',
            message: options.message || '',
            confirmLabel: options.confirmLabel || 'OK',
            alertOnly: true,
            danger: false,
        });
    };

    /** Text prompt — resolves to string, or null if cancelled. */
    window.ofPrompt = function ofPrompt(message, defaultValue, opts) {
        const options = opts || {};
        return window.ofConfirm({
            title: options.title || 'Enter value',
            message: message || '',
            prompt: true,
            defaultValue: defaultValue != null ? defaultValue : '',
            placeholder: options.placeholder || '',
            confirmLabel: options.confirmLabel || 'OK',
            cancelLabel: options.cancelLabel || 'Cancel',
            danger: false,
        });
    };

    function settle(value) {
        const done = resolvePromise;
        resolvePromise = null;
        mode = 'confirm';
        if (done) done(value);
    }

    function bindModal() {
        const el = document.getElementById('ofConfirmModal');
        if (!el || el.dataset.ofBound === '1') return;
        el.dataset.ofBound = '1';
        const okBtn = el.querySelector('#ofConfirmOk');
        const inputEl = el.querySelector('#ofConfirmInput');
        okBtn?.addEventListener('click', () => {
            const ctx = getModal();
            let value = true;
            if (mode === 'prompt') {
                value = inputEl ? inputEl.value : '';
            }
            settle(value);
            ctx?.modal.hide();
        });
        inputEl?.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') {
                e.preventDefault();
                okBtn?.click();
            }
        });
        el.addEventListener('hidden.bs.modal', () => {
            el.classList.remove('of-confirm-stacked');
            el.style.zIndex = '';
            document.body.classList.remove('of-confirm-open');
            document.querySelectorAll('.modal-backdrop.of-confirm-backdrop').forEach((back) => {
                back.classList.remove('of-confirm-backdrop');
            });
            const paused = el._ofPausedTraps || [];
            el._ofPausedTraps = [];
            paused.forEach((inst) => {
                if (inst && inst._isShown && inst._focustrap) inst._focustrap.activate();
            });
            if (!resolvePromise) return;
            settle(mode === 'prompt' ? null : false);
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', bindModal, { once: true });
    } else {
        bindModal();
    }
    document.addEventListener('turbo:load', bindModal);

    // Route native dialogs through in-app UI
    window.alert = function ofWindowAlert(message) {
        window.ofAlert({ message: String(message == null ? '' : message) });
    };
    window.confirm = function ofWindowConfirm(message) {
        // Sync API cannot wait — prefer ofConfirm in new code; best-effort reject
        console.warn('Use ofConfirm() instead of confirm()');
        return false;
    };
    window.prompt = function ofWindowPrompt() {
        console.warn('Use ofPrompt() instead of prompt()');
        return null;
    };

    // Forms: data-block-delete="…" blocks submit with alert; data-confirm="…" asks first
    document.addEventListener('submit', (e) => {
        const form = e.target;
        if (!(form instanceof HTMLFormElement)) return;

        const blockMsg = form.getAttribute('data-block-delete');
        if (blockMsg) {
            e.preventDefault();
            e.stopImmediatePropagation();
            window.ofAlert({
                title: form.getAttribute('data-block-title') || 'Cannot delete',
                message: blockMsg,
            });
            return;
        }

        const message = form.getAttribute('data-confirm');
        if (!message) return;

        e.preventDefault();
        e.stopPropagation();
        e.stopImmediatePropagation();

        const title = form.getAttribute('data-confirm-title') || 'Confirm';
        const confirmLabel = form.getAttribute('data-confirm-btn') || 'Delete';
        const danger = form.getAttribute('data-confirm-danger') !== '0';

        window.ofConfirm({ title, message, confirmLabel, danger }).then((ok) => {
            if (!ok) return;
            // Form may have been replaced by a Turbo visit while the modal was open
            if (!form.isConnected) return;
            delete form.dataset.submitting;
            // Drop data-confirm for the real submit so any stacked capture listeners let it through
            form.removeAttribute('data-confirm');
            if (window.ofLoader && form.dataset.noLoader !== '1') {
                const busy = form.getAttribute('data-busy-label')
                    || (/delete/i.test(message) ? 'Deleting…' : 'Saving…');
                const hold = Number(form.getAttribute('data-loader-ms') || 0);
                window.ofLoader.show(busy, null, hold);
            }
            const restoreConfirm = () => {
                if (form.isConnected && !form.getAttribute('data-confirm')) {
                    form.setAttribute('data-confirm', message);
                }
            };
            if (typeof form.requestSubmit === 'function') {
                form.requestSubmit();
            } else if (window.ofSubmitForm) {
                window.ofSubmitForm(form);
            } else {
                HTMLFormElement.prototype.submit.call(form);
            }
            // If navigation fails or is cancelled, put confirm back for the next attempt
            queueMicrotask(restoreConfirm);
            setTimeout(restoreConfirm, 800);
        });
    }, true);
})();

window.ofBootUi = function ofBootUi() {
    // Surface "Cannot delete…" toasts as an in-app alert popup
    const blockFlash = document.querySelector('.of-toast-danger .of-toast-text');
    if (blockFlash && /cannot delete/i.test(blockFlash.textContent || '') && !blockFlash.dataset.ofAlerted) {
        blockFlash.dataset.ofAlerted = '1';
        const text = (blockFlash.textContent || '').replace(/\s+/g, ' ').trim();
        window.ofAlert({ title: 'Cannot delete', message: text });
    }

    // Theme Management
    const themeToggleBtn = document.getElementById('theme-toggle');
    const htmlElement = document.documentElement;

    const savedTheme = localStorage.getItem('theme') || 'light';
    htmlElement.setAttribute('data-theme', savedTheme);

    function updateThemeToggle(theme) {
        if (!themeToggleBtn) return;
        const isDark = theme === 'dark';
        if (themeToggleBtn.classList.contains('dropdown-item')) {
            themeToggleBtn.innerHTML = isDark
                ? '<i class="bi bi-sun-fill me-2"></i> Light Mode'
                : '<i class="bi bi-moon-stars-fill me-2"></i> Dark Mode';
            return;
        }
        const icon = themeToggleBtn.querySelector('i');
        if (icon) icon.className = isDark ? 'bi bi-sun-fill' : 'bi bi-moon-stars-fill';
    }
    updateThemeToggle(savedTheme);

    if (themeToggleBtn && themeToggleBtn.dataset.ofBound !== '1') {
        themeToggleBtn.dataset.ofBound = '1';
        themeToggleBtn.addEventListener('click', () => {
            const currentTheme = htmlElement.getAttribute('data-theme');
            const newTheme = currentTheme === 'dark' ? 'light' : 'dark';
            htmlElement.setAttribute('data-theme', newTheme);
            localStorage.setItem('theme', newTheme);
            updateThemeToggle(newTheme);
        });
    }

    // -------------------------------------------------------
    // Shopify-style shell: sidebar + global search
    // -------------------------------------------------------
    const body = document.body;
    const sidebar = document.getElementById('appSidebar');
    const backdrop = document.getElementById('sidebarBackdrop');
    const openBtn = document.getElementById('sidebarOpen');
    const closeBtn = document.getElementById('sidebarClose');

    function openSidebar() {
        const sb = document.getElementById('appSidebar');
        const bd = document.getElementById('sidebarBackdrop');
        if (!sb) return;
        body.classList.add('sidebar-open');
        if (bd) bd.hidden = false;
        body.style.overflow = window.innerWidth < 992 ? 'hidden' : '';
    }

    function closeSidebar() {
        body.classList.remove('sidebar-open');
        const bd = document.getElementById('sidebarBackdrop');
        if (bd) bd.hidden = true;
        body.style.overflow = '';
    }

    if (openBtn && openBtn.dataset.ofBound !== '1') {
        openBtn.dataset.ofBound = '1';
        openBtn.addEventListener('click', openSidebar);
    }
    if (closeBtn && closeBtn.dataset.ofBound !== '1') {
        closeBtn.dataset.ofBound = '1';
        closeBtn.addEventListener('click', closeSidebar);
    }
    if (backdrop && backdrop.dataset.ofBound !== '1') {
        backdrop.dataset.ofBound = '1';
        backdrop.addEventListener('click', closeSidebar);
    }

    sidebar?.querySelectorAll('.sidebar-link').forEach((link) => {
        if (link.dataset.ofBound === '1') return;
        link.dataset.ofBound = '1';
        link.addEventListener('click', () => {
            if (window.innerWidth < 992) closeSidebar();
        });
    });

    const searchInput = document.getElementById('globalSearch') || document.querySelector('.topbar-search-input');
    const searchPanel = document.getElementById('searchPanel');
    const searchResults = document.getElementById('searchResults');
    const searchForm = document.getElementById('globalSearchForm') || document.querySelector('.topbar-search');
    const isGlobalSearch = searchForm?.dataset?.searchMode === 'global';
    const navLinks = Array.from(document.querySelectorAll('.sidebar-link[data-search-label]')).map((el) => ({
        label: el.getAttribute('data-search-label') || el.textContent.trim(),
        href: el.getAttribute('href'),
        icon: el.querySelector('i')?.className || 'bi bi-arrow-right',
    }));

    function renderSearch(query) {
        if (!isGlobalSearch || !searchPanel || !searchResults) return;
        const q = (query || '').trim().toLowerCase();
        if (!q) {
            searchPanel.hidden = true;
            searchResults.innerHTML = '';
            return;
        }
        const matches = navLinks.filter((item) => item.label.toLowerCase().includes(q)).slice(0, 8);
        const customerJump = {
            label: `Search customers for “${query.trim()}”`,
            href: `${searchForm?.action || '/customers/'}?search=${encodeURIComponent(query.trim())}`,
            icon: 'bi bi-people',
        };
        const vendorJump = {
            label: `Search vendors for “${query.trim()}”`,
            href: `/vendors/?search=${encodeURIComponent(query.trim())}`,
            icon: 'bi bi-building',
        };
        const items = [...matches, customerJump, vendorJump];
        searchResults.innerHTML = items
            .map(
                (item, idx) =>
                    `<a class="topbar-search-item${idx === 0 ? ' is-active' : ''}" href="${item.href}">
                        <i class="${item.icon}"></i><span>${item.label}</span>
                     </a>`
            )
            .join('');
        searchPanel.hidden = false;
    }

    if (searchInput && isGlobalSearch && searchInput.dataset.ofBound !== '1') {
        searchInput.dataset.ofBound = '1';
        searchInput.addEventListener('input', () => renderSearch(searchInput.value));
        searchInput.addEventListener('focus', () => {
            if (searchInput.value.trim()) renderSearch(searchInput.value);
        });
        searchInput.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                searchPanel.hidden = true;
                searchInput.blur();
            }
        });
    }

    async function postJson(url, body) {
        const res = await fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        return res.json();
    }
    window.ofPostJson = postJson;

    // -------------------------------------------------------
    // Prevent duplicate submits / double-clicks (global) — once
    // -------------------------------------------------------
    if (!window.__ofMainBound) {
    window.__ofMainBound = true;

    window.addEventListener('resize', () => {
        if (window.innerWidth >= 992) {
            document.body.classList.remove('sidebar-open');
            const bd = document.getElementById('sidebarBackdrop');
            if (bd) bd.hidden = true;
            document.body.style.overflow = '';
        }
    });

    document.addEventListener('click', (e) => {
        const form = document.getElementById('globalSearchForm') || document.querySelector('.topbar-search');
        const panel = document.getElementById('searchPanel');
        if (!form?.contains(e.target) && panel) panel.hidden = true;
    });

    document.addEventListener('keydown', (e) => {
        if (e.key === '/' && !e.metaKey && !e.ctrlKey && !e.altKey) {
            const tag = (document.activeElement?.tagName || '').toLowerCase();
            if (tag === 'input' || tag === 'textarea' || document.activeElement?.isContentEditable) return;
            const input = document.getElementById('globalSearch') || document.querySelector('.topbar-search-input');
            if (!input) return;
            e.preventDefault();
            input.focus();
            input.select();
        }
    });

    function getFormSubmitButtons(form) {
        return Array.from(
            form.querySelectorAll('button[type="submit"], input[type="submit"]')
        );
    }

    function lockSubmitButton(btn, label) {
        if (!btn || btn.dataset.locked === '1') return;
        btn.dataset.locked = '1';
        if (btn.dataset.originalDisabled == null) {
            btn.dataset.originalDisabled = btn.disabled ? '1' : '0';
        }
        if (!btn.dataset.originalHtml) {
            btn.dataset.originalHtml = btn.tagName === 'INPUT' ? btn.value : btn.innerHTML;
        }
        btn.disabled = true;
        btn.setAttribute('aria-busy', 'true');
        btn.classList.add('is-submitting');
        if (btn.tagName === 'INPUT') {
            btn.value = label;
        } else {
            btn.innerHTML =
                `<span class="spinner-border spinner-border-sm me-1" role="status" aria-hidden="true"></span>${label}`;
        }
    }

    function unlockSubmitButton(btn) {
        if (!btn) return;
        btn.disabled = btn.dataset.originalDisabled === '1';
        btn.classList.remove('is-submitting');
        btn.removeAttribute('aria-busy');
        delete btn.dataset.locked;
        delete btn.dataset.originalDisabled;
        if (btn.dataset.originalHtml != null) {
            if (btn.tagName === 'INPUT') btn.value = btn.dataset.originalHtml;
            else btn.innerHTML = btn.dataset.originalHtml;
            delete btn.dataset.originalHtml;
        }
    }

    function lockFormButtons(form, busyLabel) {
        const label = busyLabel || form.dataset.busyLabel || 'Saving...';
        getFormSubmitButtons(form).forEach((btn) => {
            const isFilterBtn = btn.classList.contains('period-filter-submit');
            lockSubmitButton(btn, isFilterBtn ? '…' : label);
        });
    }

    function unlockForm(form) {
        if (!form) return;
        delete form.dataset.submitting;
        getFormSubmitButtons(form).forEach(unlockSubmitButton);
    }

    window.lockSubmitButton = lockSubmitButton;
    window.unlockSubmitButton = unlockSubmitButton;
    window.unlockFormSubmit = unlockForm;

    function showFormLoader(form) {
        if (!form || form.dataset.noLoader === '1' || !window.ofLoader) return;
        const action = (form.getAttribute('action') || '').toLowerCase();
        const method = (form.getAttribute('method') || 'post').toLowerCase();
        const actionField = form.querySelector('[name="action"]');
        const actionVal = actionField ? String(actionField.value || '') : '';
        let msg = 'Saving…';
        if (method === 'get' || form.dataset.allowMultiSubmit === '1') msg = 'Loading…';
        if (/delete|remove/.test(action) || actionVal === 'delete') msg = 'Deleting…';
        if (/restore/.test(action)) msg = 'Restoring…';
        if (form.dataset.busyLabel) msg = form.dataset.busyLabel;

        const turboOff = form.getAttribute('data-turbo') === 'false';
        const hasTurbo = !!(window.__ofTurboNav || window.Turbo);

        // Turbo path: in-tab loader only. Full-page fallback keeps nav handoff.
        if (turboOff || !hasTurbo) {
            window.ofLoader.showNav(msg);
            return;
        }
        window.ofLoader.show(msg);
    }

    /** Submit a form via Turbo Drive (no full tab reload). */
    window.ofSubmitForm = function ofSubmitForm(form) {
        if (!(form instanceof HTMLFormElement)) return;
        if (form.dataset.noLoader !== '1') showFormLoader(form);

        const turboOff = form.getAttribute('data-turbo') === 'false';
        // Prefer requestSubmit — Turbo listens to the submit event.
        // Do NOT call Turbo.navigator.submitForm → form.submit() (hits our patch → loop).
        if (!turboOff && window.Turbo && typeof form.requestSubmit === 'function') {
            delete form.dataset.submitting;
            form.requestSubmit();
            return;
        }

        if (form.dataset.submitting === '1') return;
        form.dataset.submitting = '1';
        lockFormButtons(form);
        nativeFormSubmit.call(form);
    };

    document.addEventListener('submit', (e) => {
        const form = e.target;
        if (!(form instanceof HTMLFormElement)) return;

        // AJAX Register Vendor / Customer — handled below (do not full-page navigate)
        if (form.dataset.ofAjaxCreate) return;

        // Filter / multi-submit forms: still show loader, allow resubmit
        if (form.dataset.allowMultiSubmit === '1') {
            if (!e.defaultPrevented) showFormLoader(form);
            return;
        }
        // Already cancelled (e.g. in-app confirm dismissed)
        if (e.defaultPrevented) return;

        // Block immediate double-submit
        if (form.dataset.submitting === '1') {
            e.preventDefault();
            e.stopPropagation();
            return;
        }

        form.dataset.submitting = '1';

        // Defer disable so the clicked submitter still serializes into the request
        setTimeout(() => {
            if (e.defaultPrevented) {
                unlockForm(form);
                return;
            }
            lockFormButtons(form);
            showFormLoader(form);
        }, 0);
    });

    // Programmatic form.submit() normally bypasses Turbo — route through Turbo instead
    const nativeFormSubmit = HTMLFormElement.prototype.submit;
    HTMLFormElement.prototype.submit = function patchedFormSubmit() {
        window.ofSubmitForm(this);
    };

    /* —— Plus-button Register Vendor / Customer ——
       Nested open uses a plain overlay (not Bootstrap Modal) so the parent
       focus-trap cannot block typing / submit. Parent inventory/sale stays open. */
    let ofQuickSelectTarget = null;

    function ofAddOptionToSelects(selector, option) {
        const id = String(option.id);
        document.querySelectorAll(selector).forEach((el) => {
            const tom = el.tomselect;
            if (tom) {
                if (!tom.options[id]) {
                    tom.addOption({
                        value: id,
                        text: option.text,
                        phone: option.phone || '',
                    });
                } else {
                    tom.updateOption(id, {
                        value: id,
                        text: option.text,
                        phone: option.phone || '',
                    });
                }
                tom.refreshOptions(false);
            } else {
                let opt = el.querySelector(`option[value="${CSS.escape(id)}"]`);
                if (!opt) {
                    opt = document.createElement('option');
                    opt.value = id;
                    el.appendChild(opt);
                }
                opt.textContent = option.text;
                if (option.phone) opt.dataset.phone = option.phone;
            }
        });
    }

    function ofSelectNewOption(el, option) {
        if (!el) return;
        const id = String(option.id);
        if (el.tomselect) {
            if (!el.tomselect.options[id]) {
                el.tomselect.addOption({
                    value: id,
                    text: option.text,
                    phone: option.phone || '',
                });
            }
            el.tomselect.setValue(id, true);
        } else {
            el.value = id;
            el.dispatchEvent(new Event('change', { bubbles: true }));
        }
    }

    function ofGetNestedBackdrop() {
        let nb = document.getElementById('ofNestedCreateBackdrop');
        if (!nb) {
            nb = document.createElement('div');
            nb.id = 'ofNestedCreateBackdrop';
            nb.className = 'of-nested-create-backdrop';
            nb.setAttribute('aria-hidden', 'true');
            document.body.appendChild(nb);
        }
        return nb;
    }

    function ofCloseQuickCreate(childEl) {
        if (!childEl) return;
        const wasNested = childEl.classList.contains('of-nested-open');
        const parentId = childEl.dataset.ofNestedParent;

        if (wasNested) {
            childEl.classList.remove('show', 'of-nested-open');
            childEl.style.display = 'none';
            childEl.setAttribute('aria-hidden', 'true');
            childEl.removeAttribute('aria-modal');
            delete childEl.dataset.ofNestedParent;
            const nb = document.getElementById('ofNestedCreateBackdrop');
            if (nb) nb.remove();
            if (parentId) {
                const parent = document.getElementById(parentId);
                if (parent) delete parent.dataset.ofNestedLock;
            }
            return;
        }

        if (window.bootstrap) {
            const inst = bootstrap.Modal.getInstance(childEl);
            if (inst) inst.hide();
        }
    }

    function ofOpenQuickCreateModal(childEl, parentEl) {
        if (!childEl) return;

        if (parentEl) {
            // Overlay mode — parent Bootstrap modal stays open with all form data
            childEl.dataset.ofNestedParent = parentEl.id || '';
            parentEl.dataset.ofNestedLock = '1';
            childEl.classList.add('show', 'of-nested-open');
            childEl.style.display = 'block';
            childEl.setAttribute('aria-hidden', 'false');
            childEl.setAttribute('aria-modal', 'true');
            ofGetNestedBackdrop().classList.add('show');
            setTimeout(() => {
                const first = childEl.querySelector('input:not([type="hidden"]), select, textarea');
                if (first) first.focus();
            }, 30);
            return;
        }

        // Standalone (Vendors / Customers page)
        delete childEl.dataset.ofNestedParent;
        if (!window.bootstrap) return;
        bootstrap.Modal.getOrCreateInstance(childEl, {
            backdrop: true,
            keyboard: true,
            focus: true,
        }).show();
    }

    // Plus button → nested register overlay (inventory / sales)
    document.addEventListener('click', (e) => {
        const btn = e.target.closest && e.target.closest('[data-of-create-modal]');
        if (!btn) return;
        e.preventDefault();
        e.stopPropagation();

        const selectSel = btn.getAttribute('data-of-select-target');
        ofQuickSelectTarget = selectSel ? document.querySelector(selectSel) : null;

        const child = document.querySelector(btn.getAttribute('data-of-create-modal'));
        const parent = btn.closest('.modal.show');
        ofOpenQuickCreateModal(child, parent || null);
    }, true);

    // Cancel / X on nested overlay
    document.addEventListener('click', (e) => {
        const dismiss = e.target.closest && e.target.closest('[data-bs-dismiss="modal"]');
        if (!dismiss) return;
        const nested = dismiss.closest('.of-quick-create-modal.of-nested-open');
        if (!nested) return;
        e.preventDefault();
        e.stopPropagation();
        ofCloseQuickCreate(nested);
    }, true);

    // Esc closes nested overlay only
    document.addEventListener('keydown', (e) => {
        if (e.key !== 'Escape') return;
        const nested = document.querySelector('.of-quick-create-modal.of-nested-open');
        if (!nested) return;
        e.preventDefault();
        e.stopPropagation();
        ofCloseQuickCreate(nested);
    }, true);

    // Block parent modal close while nested register is open
    document.addEventListener('hide.bs.modal', (e) => {
        const modal = e.target;
        if (modal && modal.dataset && modal.dataset.ofNestedLock === '1') {
            e.preventDefault();
            e.stopPropagation();
        }
    });

    // Stop parent Bootstrap focus-trap from stealing focus while overlay is open
    document.addEventListener('focusin', (e) => {
        const nested = document.querySelector('.of-quick-create-modal.of-nested-open');
        if (!nested) return;
        if (nested.contains(e.target)) {
            e.stopImmediatePropagation();
        }
    }, true);

    document.addEventListener('submit', async (e) => {
        const form = e.target;
        if (!(form instanceof HTMLFormElement) || !form.dataset.ofAjaxCreate) return;
        e.preventDefault();
        e.stopPropagation();

        const kind = form.dataset.ofAjaxCreate;
        const url = form.dataset.createUrl;
        if (!url) return;

        if (form.dataset.submitting === '1') return;
        form.dataset.submitting = '1';

        const submitBtn = form.querySelector('[type="submit"]');
        if (submitBtn) {
            submitBtn.disabled = true;
            submitBtn.dataset._label = submitBtn.innerHTML;
            submitBtn.innerHTML = 'Saving…';
        }

        const payload = Object.fromEntries(new FormData(form).entries());
        try {
            const data = await postJson(url, payload);
            if (!data || !data.ok) {
                if (window.ofToast) window.ofToast(data && data.error ? data.error : 'Could not save', 'danger');
                else window.ofAlert({ message: (data && data.error) || 'Could not save' });
                return;
            }

            const selectSel = kind === 'vendor' ? 'select.js-search-vendor' : 'select.js-search-customer';
            const matches = document.querySelectorAll(selectSel);
            if (matches.length) {
                ofAddOptionToSelects(selectSel, data);
                ofSelectNewOption(ofQuickSelectTarget || matches[0], data);
                if (window.ofToast) {
                    window.ofToast(
                        kind === 'vendor' ? 'Vendor registered' : 'Customer registered',
                        'success'
                    );
                }
                const modalEl = form.closest('.of-quick-create-modal') || form.closest('.modal');
                ofCloseQuickCreate(modalEl);
                form.reset();
            } else {
                if (window.ofReload) window.ofReload('Loading…');
                else window.location.reload();
                return;
            }
        } catch (err) {
            if (window.ofToast) window.ofToast('Could not save. Try again.', 'danger');
            else window.ofAlert({ message: 'Could not save. Try again.' });
        } finally {
            delete form.dataset.submitting;
            if (submitBtn) {
                submitBtn.disabled = false;
                if (submitBtn.dataset._label) {
                    submitBtn.innerHTML = submitBtn.dataset._label;
                    delete submitBtn.dataset._label;
                }
            }
        }
    });

    } // end __ofMainBound once

    if (typeof TomSelect !== 'undefined') {
        const shared = {
            maxOptions: null,          // show all matches; list scrolls
            allowEmptyOption: true,
            openOnFocus: true,         // open list when field is clicked/focused
            closeAfterSelect: true,
            hideSelected: false,
            searchField: ['text'],
            sortField: { field: 'text', direction: 'asc' },
            render: {
                no_results: (data, escape) =>
                    `<div class="no-results">No matches for “${escape(data.input)}”</div>`,
                option_create: (data, escape) =>
                    `<div class="create">Add <strong>${escape(data.input)}</strong>…</div>`,
            },
        };

        const dropdownParentFor = (el) => (el.closest('.modal') ? 'body' : undefined);

        /** Visible › chevron: points down closed, up when open */
        const attachSelectCaret = (wrapper) => {
            if (!wrapper || wrapper.querySelector('.of-select-caret')) return;
            wrapper.classList.add('of-select');
            const caret = document.createElement('span');
            caret.className = 'of-select-caret';
            caret.setAttribute('aria-hidden', 'true');
            wrapper.appendChild(caret);
        };

        document.querySelectorAll('select.js-search-customer').forEach((el) => {
            if (el.tomselect) return;
            const createUrl = el.dataset.createUrl;
            const canCreate = el.classList.contains('js-create-customer') && createUrl;
            const tom = new TomSelect(el, {
                ...shared,
                placeholder: el.dataset.placeholder || 'Type to search customer...',
                searchField: ['text', 'phone'],
                dropdownParent: dropdownParentFor(el),
                create: canCreate
                    ? (input, callback) => {
                          window.ofPrompt(`Phone for “${input}” (optional)`, '', { title: 'Add customer' })
                              .then((phone) => {
                                  if (phone === null) {
                                      callback();
                                      return;
                                  }
                                  return postJson(createUrl, { name: input.trim(), phone: String(phone).trim() })
                              .then((data) => {
                                  if (!data.ok) {
                                              window.ofAlert({ message: data.error || 'Could not add customer' });
                                      callback();
                                      return;
                                  }
                                  callback({
                                      value: String(data.id),
                                      text: data.text,
                                      phone: data.phone || '',
                                  });
                              })
                              .catch(() => {
                                          window.ofAlert({ message: 'Could not add customer' });
                                  callback();
                                      });
                              });
                      }
                    : false,
                onInitialize() {
                    this.wrapper.classList.add('of-select', 'of-select-search');
                    attachSelectCaret(this.wrapper);
                },
            });
            tom.on('change', () => el.dispatchEvent(new Event('change', { bubbles: true })));
        });

        document.querySelectorAll('select.js-search-vendor').forEach((el) => {
            if (el.tomselect) return;
            const createUrl = el.dataset.createUrl;
            const canCreate = el.classList.contains('js-create-vendor') && createUrl;
            const tom = new TomSelect(el, {
                ...shared,
                placeholder: el.dataset.placeholder || 'Type to search vendor...',
                searchField: ['text', 'phone'],
                dropdownParent: dropdownParentFor(el),
                create: canCreate
                    ? (input, callback) => {
                          window.ofPrompt(`Phone for “${input}” (optional)`, '', { title: 'Add vendor' })
                              .then((phone) => {
                                  if (phone === null) {
                                      callback();
                                      return;
                                  }
                                  return postJson(createUrl, { name: input.trim(), phone: String(phone).trim() })
                                      .then((data) => {
                                          if (!data.ok) {
                                              window.ofAlert({ message: data.error || 'Could not add vendor' });
                                              callback();
                                              return;
                                          }
                                          callback({
                                              value: String(data.id),
                                              text: data.text,
                                              phone: data.phone || '',
                                          });
                                      })
                                      .catch(() => {
                                          window.ofAlert({ message: 'Could not add vendor' });
                                          callback();
                                      });
                              });
                      }
                    : false,
                render: {
                    ...shared.render,
                    option_create: (data, escape) =>
                        `<div class="create">Add vendor <strong>${escape(data.input)}</strong>…</div>`,
                },
                onInitialize() {
                    this.wrapper.classList.add('of-select', 'of-select-search');
                    attachSelectCaret(this.wrapper);
                },
            });
            tom.on('change', () => el.dispatchEvent(new Event('change', { bubbles: true })));
        });

        document.querySelectorAll('select.js-search-item').forEach((el) => {
            if (el.tomselect) return;
            const createUrl = el.dataset.createUrl;
            const createFuel = el.classList.contains('js-create-fuel') && createUrl;
            const createItem = el.classList.contains('js-create-item') && createUrl;

            const tom = new TomSelect(el, {
                ...shared,
                placeholder: el.dataset.placeholder || 'Type to search...',
                searchField: ['text'],
                dropdownParent: dropdownParentFor(el),
                create: createFuel || createItem
                    ? (input, callback) => {
                          if (createFuel) {
                              postJson(createUrl, { name: input.trim() })
                                  .then((data) => {
                                      if (!data.ok) {
                                          window.ofAlert({ message: data.error || 'Could not add fuel' });
                                          callback();
                                          return;
                                      }
                                      // Sales page needs reload for machine blocks; inventory can keep the form open
                                      if (el.dataset.noReload === '1') {
                                          callback({
                                              value: String(data.id || data.value),
                                              text: data.text || data.name,
                                              rate: data.rate,
                                              stock: data.stock,
                                          });
                                          return;
                                      }
                                      if (window.ofReload) window.ofReload('Loading…');
                                      else location.reload();
                                  })
                                  .catch(() => {
                                      window.ofAlert({ message: 'Could not add fuel' });
                                      callback();
                                  });
                              return;
                          }
                          window.ofPrompt(`Sale price (PKR) for “${input}”`, '', { title: 'Add item' })
                              .then((priceRaw) => {
                                  if (priceRaw === null) {
                                      callback();
                                      return;
                                  }
                                  const sale_price = parseFloat(String(priceRaw) || '0') || 0;
                                  return postJson(createUrl, { name: input.trim(), sale_price })
                              .then((data) => {
                                  if (!data.ok) {
                                              window.ofAlert({ message: data.error || 'Could not add item' });
                                      callback();
                                      return;
                                  }
                                  callback({
                                      value: data.value,
                                      text: data.text,
                                      rate: data.rate,
                                      unit: 'qty',
                                      stock: 0,
                                  });
                              })
                              .catch(() => {
                                          window.ofAlert({ message: 'Could not add item' });
                                  callback();
                                      });
                              });
                      }
                    : false,
                render: {
                    ...shared.render,
                    ...(createFuel
                        ? {
                              option_create: (data, escape) =>
                                  `<div class="create">Add fuel type <strong>${escape(data.input)}</strong>…</div>`,
                          }
                        : {}),
                },
                onInitialize() {
                    this.wrapper.classList.add('of-select', 'of-select-search');
                    attachSelectCaret(this.wrapper);
                },
            });
            tom.on('change', () => el.dispatchEvent(new Event('change', { bubbles: true })));
        });

        // Plain selects (filters + modal fields) — same custom UI, no native OS chrome
        document.querySelectorAll('select.form-select').forEach((el) => {
            if (el.tomselect) return;

            const isFilter =
                el.classList.contains('topbar-filter-select') ||
                el.classList.contains('period-select') ||
                el.classList.contains('topbar-filter-type');
            const inModal = !!el.closest('.modal');
            const optionCount = el.options ? el.options.length : 0;
            const searchable = !isFilter && optionCount > 10;

            new TomSelect(el, {
                maxOptions: null,
                allowEmptyOption: true,
                create: false,
                controlInput: searchable ? undefined : null,
                openOnFocus: true,
                closeAfterSelect: true,
                hideSelected: false,
                searchField: ['text'],
                dropdownParent: inModal ? 'body' : undefined,
                dropdownClass: isFilter ? 'ts-dropdown of-select-filter-menu' : 'ts-dropdown',
                placeholder: el.dataset.placeholder || el.getAttribute('placeholder') || '',
                render: {
                    no_results: (data, escape) =>
                        `<div class="no-results">No matches for “${escape(data.input)}”</div>`,
                },
                onInitialize() {
                    this.wrapper.classList.add('of-select');
                    if (isFilter) this.wrapper.classList.add('of-select-filter');
                    if (inModal) this.wrapper.classList.add('of-select-modal');
                    attachSelectCaret(this.wrapper);
                },
                onDropdownOpen() {
                    if (!isFilter || !this.dropdown) return;
                    // Fit labels on one line — don't inherit the narrow control width
                    this.dropdown.style.minWidth = '13rem';
                    this.dropdown.style.width = 'max-content';
                    this.dropdown.style.maxWidth = 'min(90vw, 18rem)';
                },
            });
        });

        // Keep Tom Select usable inside Bootstrap modals (focus + position)
        document.querySelectorAll('.modal').forEach((modalEl) => {
            if (modalEl.dataset.ofTsBound === '1') return;
            modalEl.dataset.ofTsBound = '1';
            modalEl.addEventListener('shown.bs.modal', () => {
                modalEl.querySelectorAll('select.form-select').forEach((el) => {
                    if (!el.tomselect) return;
                    el.tomselect.positionDropdown();
                });
            });
        });
    }

    // Legacy meter calc helpers (older forms)
    const openingInput = document.getElementById('opening_reading');
    const closingInput = document.getElementById('closing_reading');
    const computedLitersSpan = document.getElementById('computed_liters');
    const computedAmountSpan = document.getElementById('computed_amount');
    const fuelSelect = document.getElementById('fuel_type_id');
    const rateInput = document.getElementById('price_per_liter_input');

    if (openingInput && closingInput && openingInput.dataset.ofBound !== '1') {
        openingInput.dataset.ofBound = '1';
        const updateCalculations = () => {
            const openVal = parseFloat(openingInput.value) || 0;
            const closeVal = parseFloat(closingInput.value) || 0;
            const litersSold = Math.max(0, closeVal - openVal);
            if (computedLitersSpan) computedLitersSpan.innerText = litersSold.toFixed(2);
            let rate = 0;
            if (rateInput) rate = parseFloat(rateInput.value) || 0;
            else if (fuelSelect) {
                const selectedOption = fuelSelect.options[fuelSelect.selectedIndex];
                rate = parseFloat(selectedOption?.getAttribute('data-price')) || 0;
            }
            if (computedAmountSpan) computedAmountSpan.innerText = (litersSold * rate).toFixed(2);
        };
        openingInput.addEventListener('input', updateCalculations);
        closingInput.addEventListener('input', updateCalculations);
        if (fuelSelect) fuelSelect.addEventListener('change', updateCalculations);
    }
};

/* With Turbo, turbo:load (turbo-nav.js) boots UI; without it, use DOMContentLoaded */
if (!window.Turbo) {
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', () => window.ofBootUi(), { once: true });
    } else {
        window.ofBootUi();
    }
}

/* Per-row thermal receipt print */
(function initOfReceiptPrint() {
    function setText(id, value) {
        const el = document.getElementById(id);
        if (el) el.textContent = value == null || value === '' ? '—' : String(value);
    }

    function toggleRow(id, show) {
        const el = document.getElementById(id);
        if (el) el.style.display = show ? '' : 'none';
    }

    window.ofPrintReceipt = function ofPrintReceipt(data) {
        const d = data || {};
        setText('ofReceiptSub', d.subtitle || 'Receipt');
        setText('ofReceiptTitle', d.title || 'Receipt');
        setText('ofReceiptRef', d.ref || '—');
        setText('ofReceiptDate', d.date || '—');
        setText('ofReceiptPartyLabel', d.partyLabel || 'Party');
        setText('ofReceiptParty', d.party || '—');
        setText('ofReceiptDesc', d.desc || '—');
        setText('ofReceiptStatus', d.status || '—');
        setText('ofReceiptAmount', d.amount || '—');
        setText('ofReceiptTotal', d.total || d.amount || '—');
        setText('ofReceiptPaid', d.paid || '—');
        setText('ofReceiptDue', d.due || '—');
        toggleRow('ofReceiptPartyRow', !!(d.party || d.partyLabel));
        toggleRow('ofReceiptPaidRow', d.paid != null && d.paid !== '');
        toggleRow('ofReceiptDueRow', d.due != null && d.due !== '');

        document.body.classList.add('of-print-receipt');
        const cleanup = () => {
            document.body.classList.remove('of-print-receipt');
            window.removeEventListener('afterprint', cleanup);
        };
        window.addEventListener('afterprint', cleanup);
        window.print();
        setTimeout(cleanup, 1000);
    };

    document.addEventListener('click', (e) => {
        const btn = e.target.closest && e.target.closest('[data-of-receipt]');
        if (!btn) return;
        e.preventDefault();
        window.ofPrintReceipt({
            subtitle: btn.getAttribute('data-receipt-sub') || 'Receipt',
            title: btn.getAttribute('data-receipt-title') || 'Receipt',
            ref: btn.getAttribute('data-receipt-ref') || '',
            date: btn.getAttribute('data-receipt-date') || '',
            partyLabel: btn.getAttribute('data-receipt-party-label') || 'Party',
            party: btn.getAttribute('data-receipt-party') || '',
            desc: btn.getAttribute('data-receipt-desc') || '',
            status: btn.getAttribute('data-receipt-status') || '',
            amount: btn.getAttribute('data-receipt-amount') || '',
            total: btn.getAttribute('data-receipt-total') || '',
            paid: btn.getAttribute('data-receipt-paid'),
            due: btn.getAttribute('data-receipt-due'),
        });
    });
})();

/* Truncated text → app Bootstrap tooltips (no scrollers) */
(function initOfTips() {
    const tips = new WeakMap();

    function isTruncated(el) {
        if (!el) return false;
        return el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1;
    }

    function tipText(el) {
        return (
            el.getAttribute('data-of-tip')
            || el.getAttribute('data-bs-title')
            || el.getAttribute('title')
            || (el.textContent || '').trim()
        );
    }

    function disposeTip(el) {
        const existing = tips.get(el) || (window.bootstrap?.Tooltip?.getInstance?.(el));
        if (existing) {
            try { existing.dispose(); } catch (_) { /* ignore */ }
        }
        tips.delete(el);
    }

    function wireOne(el) {
        if (!el || !window.bootstrap?.Tooltip) return;
        const text = tipText(el);
        if (!text) return;
        el.classList.add('of-clip');
        if (!el.getAttribute('data-of-tip') && !el.getAttribute('data-bs-title')) {
            el.setAttribute('data-of-tip', text);
        }
        // Prefer app tip attr; drop native title to avoid double tooltips
        if (el.hasAttribute('title')) el.removeAttribute('title');

        disposeTip(el);
        if (!isTruncated(el) && !el.hasAttribute('data-of-tip-force')) return;

        const instance = new bootstrap.Tooltip(el, {
            title: text,
            container: 'body',
            placement: el.getAttribute('data-bs-placement') || 'top',
            trigger: 'hover focus',
            customClass: 'of-app-tooltip',
        });
        tips.set(el, instance);
    }

    function refresh(root) {
        const scope = root && root.querySelectorAll ? root : document;
        const nodes = scope.querySelectorAll(
            '.of-clip, .of-clip-cell, .chart-legend-label, .directory-card-title, .journal-desc, [data-of-tip]'
        );
        nodes.forEach(wireOne);
    }

    window.ofTipsRefresh = refresh;

    function boot() {
        refresh(document);
        window.addEventListener('resize', () => refresh(document));
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', boot, { once: true });
    } else {
        boot();
    }
})();

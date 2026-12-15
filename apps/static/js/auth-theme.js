(function (global) {
    'use strict';

    // Keep storage key, valid modes, and default aligned with Lina (src/utils/theme/mode.js).
    var STORAGE_KEY = 'theme';
    var VALID_PREFERENCES = ['light', 'dark', 'auto'];
    var DEFAULT_PREFERENCE = 'light';
    var mediaQuery = null;

    function normalizePreference(value) {
        return VALID_PREFERENCES.indexOf(value) !== -1 ? value : null;
    }

    function getStoredPreference() {
        try {
            if (!global.localStorage) {
                return DEFAULT_PREFERENCE;
            }
            var stored = normalizePreference(global.localStorage.getItem(STORAGE_KEY));
            if (stored) {
                return stored;
            }
            global.localStorage.setItem(STORAGE_KEY, DEFAULT_PREFERENCE);
            return DEFAULT_PREFERENCE;
        } catch (err) {
            return DEFAULT_PREFERENCE;
        }
    }

    function savePreference(preference) {
        var normalized = normalizePreference(preference);
        if (!normalized) {
            return;
        }
        try {
            if (!global.localStorage) {
                return;
            }
            global.localStorage.setItem(STORAGE_KEY, normalized);
        } catch (err) {
            // Ignore storage failures in restricted browsing contexts.
        }
    }

    function getMediaQuery() {
        if (mediaQuery !== null) {
            return mediaQuery;
        }
        if (typeof global.matchMedia === 'function') {
            mediaQuery = global.matchMedia('(prefers-color-scheme: dark)');
        }
        return mediaQuery;
    }

    function getSystemTheme() {
        var mq = getMediaQuery();
        return mq && mq.matches ? 'dark' : 'light';
    }

    function resolveTheme(preference) {
        var normalized = normalizePreference(preference) || DEFAULT_PREFERENCE;
        if (normalized === 'auto') {
            return getSystemTheme();
        }
        return normalized;
    }

    function applyTheme(preference) {
        var normalized = normalizePreference(preference) || getStoredPreference();
        var resolved = resolveTheme(normalized);
        var root = global.document && global.document.documentElement;
        if (root) {
            if (root.classList && typeof root.classList.toggle === 'function') {
                root.classList.toggle('dark', resolved === 'dark');
            }
            root.setAttribute('data-theme', resolved);
            root.setAttribute('data-theme-preference', normalized);
            root.style.colorScheme = resolved;
        }
        syncSwitchers(normalized, resolved);
        return {
            preference: normalized,
            theme: resolved
        };
    }

    function setPreference(preference) {
        var normalized = normalizePreference(preference) || DEFAULT_PREFERENCE;
        savePreference(normalized);
        return applyTheme(normalized);
    }

    function closeAllSwitchers(except) {
        if (!global.document || !global.document.querySelectorAll) {
            return;
        }
        var switchers = global.document.querySelectorAll('[data-theme-switcher]');
        for (var i = 0; i < switchers.length; i++) {
            var switcher = switchers[i];
            if (except && switcher === except) {
                continue;
            }
            switcher.classList.remove('is-open');
            var toggle = switcher.querySelector('[data-theme-toggle]');
            if (toggle) {
                toggle.setAttribute('aria-expanded', 'false');
            }
        }
    }

    function syncSwitchers(preference, resolved) {
        if (!global.document || !global.document.querySelectorAll) {
            return;
        }
        var switchers = global.document.querySelectorAll('[data-theme-switcher]');
        for (var i = 0; i < switchers.length; i++) {
            var switcher = switchers[i];
            switcher.setAttribute('data-active-preference', preference);
            switcher.setAttribute('data-active-theme', resolved);

            var options = switcher.querySelectorAll('[data-theme-option]');
            var activeLabel = '';
            for (var j = 0; j < options.length; j++) {
                var option = options[j];
                var isActive = option.getAttribute('data-theme-option') === preference;
                option.classList.toggle('is-active', isActive);
                option.setAttribute('aria-checked', isActive ? 'true' : 'false');
                if (isActive) {
                    activeLabel = (option.getAttribute('data-theme-label') || option.textContent || '').trim();
                }
            }

            var toggle = switcher.querySelector('[data-theme-toggle]');
            if (toggle) {
                var baseTitle = toggle.getAttribute('data-base-title') || toggle.getAttribute('aria-label') || 'Theme';
                if (activeLabel) {
                    toggle.setAttribute('title', baseTitle + ': ' + activeLabel);
                    toggle.setAttribute('aria-label', baseTitle + ': ' + activeLabel);
                }
            }
        }
    }

    function bindSwitcher(switcher) {
        if (!switcher || switcher.getAttribute('data-theme-bound') === 'true') {
            return;
        }
        switcher.setAttribute('data-theme-bound', 'true');

        var toggle = switcher.querySelector('[data-theme-toggle]');
        if (toggle) {
            toggle.addEventListener('click', function (evt) {
                evt.preventDefault();
                evt.stopPropagation();
                var willOpen = !switcher.classList.contains('is-open');
                closeAllSwitchers(switcher);
                switcher.classList.toggle('is-open', willOpen);
                toggle.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
            });
        }

        var options = switcher.querySelectorAll('[data-theme-option]');
        for (var i = 0; i < options.length; i++) {
            options[i].addEventListener('click', function (evt) {
                evt.preventDefault();
                evt.stopPropagation();
                var pref = this.getAttribute('data-theme-option');
                setPreference(pref);
                closeAllSwitchers();
                if (toggle) {
                    toggle.focus();
                }
            });
        }
    }

    var globalListenersBound = false;

    function initSwitchers() {
        if (!global.document) {
            return;
        }
        var switchers = global.document.querySelectorAll('[data-theme-switcher]');
        for (var i = 0; i < switchers.length; i++) {
            bindSwitcher(switchers[i]);
        }

        var state = applyTheme(getStoredPreference());

        if (!globalListenersBound) {
            globalListenersBound = true;
            global.document.addEventListener('click', function (evt) {
                if (!evt.target || !evt.target.closest || !evt.target.closest('[data-theme-switcher]')) {
                    closeAllSwitchers();
                }
            });
            global.document.addEventListener('keydown', function (evt) {
                if (evt.key === 'Escape' || evt.keyCode === 27) {
                    closeAllSwitchers();
                }
            });
        }

        return state;
    }

    function handleSystemChange() {
        if (getStoredPreference() === 'auto') {
            applyTheme('auto');
        }
    }

    function handleStorageChange(evt) {
        if (!evt || evt.key === STORAGE_KEY || evt.key === null) {
            applyTheme(getStoredPreference());
        }
    }

    // Apply synchronously before first paint to prevent light/dark flash.
    applyTheme(getStoredPreference());

    var mq = getMediaQuery();
    if (mq) {
        if (typeof mq.addEventListener === 'function') {
            mq.addEventListener('change', handleSystemChange);
        } else if (typeof mq.addListener === 'function') {
            mq.addListener(handleSystemChange);
        }
    }

    if (typeof global.addEventListener === 'function') {
        global.addEventListener('storage', handleStorageChange);
        global.addEventListener('pageshow', function (event) {
            if (event.persisted) {
                applyTheme(getStoredPreference());
            }
        });
    }

    if (global.document) {
        if (global.document.readyState === 'loading') {
            global.document.addEventListener('DOMContentLoaded', initSwitchers);
        } else {
            initSwitchers();
        }
    }

    global.JmsAuthTheme = {
        STORAGE_KEY: STORAGE_KEY,
        DEFAULT_PREFERENCE: DEFAULT_PREFERENCE,
        getPreference: getStoredPreference,
        setPreference: setPreference,
        resolveTheme: resolveTheme,
        applyTheme: applyTheme,
        initSwitchers: initSwitchers
    };
})(window);

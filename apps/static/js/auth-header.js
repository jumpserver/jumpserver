// Agreement and passkey pages also use this header, without Bootstrap.
(function () {
    const header = document.querySelector('.auth-page-header');
    const toggle = header.querySelector('[data-language-toggle]');
    const menu = header.querySelector('#auth-language-menu');
    const selected = menu.querySelector('[aria-current="true"]');
    const switcher = toggle.parentElement;

    function setOpen(open) {
        toggle.setAttribute('aria-expanded', String(open));
        if (open) selected?.scrollIntoView({ block: 'nearest' });
    }

    toggle.addEventListener('click', () => setOpen(toggle.getAttribute('aria-expanded') !== 'true'));
    // The theme button stops propagation, so close the language list during capture.
    function closeOutside(event) {
        if (toggle.getAttribute('aria-expanded') === 'true' && !switcher.contains(event.target)) setOpen(false);
    }
    document.addEventListener('click', closeOutside, true);
    document.addEventListener('focusin', closeOutside);
    header.addEventListener('keydown', event => {
        if (toggle.getAttribute('aria-expanded') !== 'true') return;
        if (event.key === 'Escape') {
            setOpen(false);
            toggle.focus();
        } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            event.preventDefault();
            const next = event.key === 'ArrowDown' ? 'nextElementSibling' : 'previousElementSibling';
            const item = event.target.closest('a');
            (item ? item[next] : selected)?.focus();
        }
    });

    menu.addEventListener('click', event => {
        const link = event.target.closest('a[lang]');
        if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        setOpen(false);
        if (link === selected) {
            event.preventDefault();
            toggle.focus();
            return;
        }
        document.dispatchEvent(new Event('auth-language-change'));

        // Pending sign-ins cannot access the language endpoint. Never revisit a spent reset token.
        const success = document.querySelector('.auth-submit-success [data-countdown-target]');
        if (header.hasAttribute('data-pending-auth') || success) {
            event.preventDefault();
            document.cookie = header.dataset.languageCookie + '=' + encodeURIComponent(link.lang) +
                '; path=/; max-age=31536000; SameSite=Lax';
            window.location.replace(success ? success.href : window.location.href);
        }
    });
})();

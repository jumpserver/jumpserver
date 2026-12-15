function startAuthCountdown(container) {
    const countdown = container.querySelector('[data-countdown]');
    const target = container.querySelector('[data-countdown-target]');
    const cancel = container.querySelector('a.auth-countdown-secondary');
    const [prefix, suffix] = countdown.dataset.countdown.split('{seconds}');
    let remaining = Number(countdown.dataset.interval);
    const seconds = document.createElement('span');
    seconds.id = 'redirect-countdown';
    seconds.textContent = remaining;
    countdown.replaceChildren(prefix, seconds, suffix);

    const timer = setInterval(() => {
        remaining -= 1;
        if (remaining <= 0) {
            redirect();
        } else {
            seconds.textContent = remaining;
        }
    }, 1000);

    function stop() {
        clearInterval(timer);
    }

    function redirect() {
        stop();
        window.location.replace(target.href);
    }

    cancel?.addEventListener('click', stop);
    target.addEventListener('click', event => {
        event.preventDefault();
        redirect();
    });
}

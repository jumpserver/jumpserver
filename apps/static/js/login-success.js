function startLoginCountdown(success) {
    const countdown = success.querySelector('[data-countdown]');
    const login = success.querySelector('a');
    let remaining = Number(countdown.dataset.interval);

    function updateCountdown() {
        countdown.textContent = countdown.dataset.countdown.replace('{seconds}', remaining);
    }

    function returnToLogin() {
        clearInterval(timer);
        window.location.replace(login.href);
    }

    updateCountdown();
    const timer = setInterval(() => {
        remaining -= 1;
        if (remaining <= 0) {
            returnToLogin();
        } else {
            updateCountdown();
        }
    }, 1000);
    login.addEventListener('click', event => {
        event.preventDefault();
        returnToLogin();
    });
}

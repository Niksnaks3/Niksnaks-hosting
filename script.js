const REPO = 'Niksnaks3/Niksnaks-hosting';
const API = `https://api.github.com/repos/${REPO}/releases/latest`;

function formatSize(bytes) {
    return (bytes / 1024 / 1024).toFixed(1) + ' MB';
}

function detectOS() {
    const ua = navigator.userAgent;
    if (/Windows/i.test(ua)) return 'windows';
    if (/Linux|X11/i.test(ua) && !/Android/i.test(ua)) return 'linux';
    return null;
}

function setAsset(id, asset) {
    const link = document.getElementById('dl-' + id);
    const info = document.getElementById('info-' + id);
    link.href = asset.browser_download_url;
    info.textContent = `${asset.name} · ${formatSize(asset.size)}`;
}

async function loadRelease() {
    const os = detectOS();
    const main = document.getElementById('main-download');
    const mainLabel = document.getElementById('main-download-label');
    const meta = document.getElementById('hero-meta');
    const releaseInfo = document.getElementById('release-info');

    if (os) document.getElementById('card-' + os).classList.add('recommended');

    try {
        const res = await fetch(API, { headers: { Accept: 'application/vnd.github+json' } });
        if (!res.ok) throw new Error(res.status);
        const data = await res.json();

        const assets = data.assets || [];
        const exe = assets.find(a => a.name.toLowerCase().endsWith('-setup.exe'));
        const flatpak = assets.find(a => a.name.toLowerCase().endsWith('.flatpak'));
        const version = (data.tag_name || '').replace(/^Release-|^v/, '');
        const date = new Date(data.published_at).toLocaleDateString('en-GB', { day: 'numeric', month: 'long', year: 'numeric' });

        if (exe) setAsset('windows', exe);
        if (flatpak) {
            setAsset('linux', flatpak);
            document.getElementById('cmd-linux').textContent = `flatpak install --user ${flatpak.name}`;
        }

        releaseInfo.textContent = `Version ${version} · released ${date}`;

        const pick = os === 'windows' ? exe : os === 'linux' ? flatpak : null;
        if (pick) {
            main.href = pick.browser_download_url;
            mainLabel.textContent = `Download for ${os === 'windows' ? 'Windows' : 'Linux'}`;
            meta.textContent = `Version ${version} · ${formatSize(pick.size)}`;
        } else {
            main.href = '#download';
            mainLabel.textContent = `Download ${version}`;
            meta.textContent = 'Windows and Linux';
        }
    } catch (e) {
        releaseInfo.textContent = 'Could not reach GitHub. The buttons open the release page instead.';
    }
}

document.addEventListener('DOMContentLoaded', function () {
    loadRelease();

    const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
    const hero = document.querySelector('.hero');
    const heroImg = document.querySelector('.hero-img');

    if (hero && heroImg && !reduceMotion.matches) {
        let ticking = false;
        let heroHeight = hero.offsetHeight;

        window.addEventListener('resize', function () {
            heroHeight = hero.offsetHeight;
        }, { passive: true });

        window.addEventListener('scroll', function () {
            if (!ticking) {
                requestAnimationFrame(function () {
                    const scrolled = window.pageYOffset;
                    if (scrolled < heroHeight) {
                        heroImg.style.transform = `translateY(${scrolled * 0.5}px) scale(1.1)`;
                    }
                    ticking = false;
                });
                ticking = true;
            }
        }, { passive: true });
    }

    const cards = document.querySelectorAll('.repo-card');
    const observer = new IntersectionObserver(function (entries, obs) {
        entries.forEach(entry => {
            if (entry.isIntersecting) {
                entry.target.classList.add('visible');
                obs.unobserve(entry.target);
            }
        });
    }, { threshold: 0.1, rootMargin: '0px 0px -50px 0px' });

    cards.forEach(card => observer.observe(card));
});

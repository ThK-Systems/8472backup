const contents = document.querySelector('.contents');

if (contents) {
  const narrowScreen = window.matchMedia('(max-width: 760px)');
  const updateContents = () => { contents.open = !narrowScreen.matches; };
  updateContents();
  narrowScreen.addEventListener('change', updateContents);

  const links = [...contents.querySelectorAll('a[href^="#"]')];
  const sections = links.map(link => document.querySelector(link.hash));

  function updateActiveChapter() {
    let active = sections[0];
    for (const section of sections) {
      if (section.getBoundingClientRect().top <= 160) active = section;
    }
    for (const link of links) {
      if (link.hash === `#${active.id}`) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    }
  }

  let scheduled = false;
  window.addEventListener('scroll', () => {
    if (scheduled) return;
    scheduled = true;
    window.requestAnimationFrame(() => {
      updateActiveChapter();
      scheduled = false;
    });
  }, { passive: true });
  window.addEventListener('resize', updateActiveChapter);
  updateActiveChapter();

  for (const link of links) {
    link.addEventListener('click', () => {
      if (narrowScreen.matches) contents.open = false;
    });
  }
}

const mobileMenu = document.querySelector('.mobile-menu');

if (mobileMenu) {
  for (const link of mobileMenu.querySelectorAll('a')) {
    link.addEventListener('click', () => { mobileMenu.open = false; });
  }
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && mobileMenu.open) {
      mobileMenu.open = false;
      mobileMenu.querySelector('summary').focus();
    }
  });
}

const ransomwareMessage = document.querySelector('.ransomware-message');

if (ransomwareMessage && 'IntersectionObserver' in window) {
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');

  if (!reducedMotion.matches) {
    const screen = ransomwareMessage.querySelector('.ransomware-screen');
    const still = screen.src;
    const observer = new IntersectionObserver(async ([entry]) => {
      if (!entry.isIntersecting) return;
      observer.disconnect();

      if (!reducedMotion.matches) {
        screen.src = screen.dataset.animation;
        try {
          await screen.decode();
          if (!reducedMotion.matches) ransomwareMessage.classList.add('is-animating');
        } catch {
          screen.src = still;
        }
      } else {
        screen.src = still;
      }

      ransomwareMessage.classList.remove('animation-pending');
    }, { threshold: 0.25 });

    reducedMotion.addEventListener('change', () => {
      if (!reducedMotion.matches) return;
      observer.disconnect();
      screen.src = still;
      ransomwareMessage.classList.remove('animation-pending', 'is-animating');
    });

    screen.src = screen.dataset.animationPoster;
    ransomwareMessage.classList.add('animation-pending');
    observer.observe(screen);
  }
}

const neva = document.querySelector('.dedication-image');

if (neva) {
  const liftedWings = neva.querySelector('.neva-wings-up');
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');

  async function liftNevasWings() {
    if (reducedMotion.matches || neva.classList.contains('is-waving')) return;

    try {
      await liftedWings.decode();
    } catch {
      return;
    }

    if (!reducedMotion.matches) neva.classList.add('is-waving');
  }

  neva.addEventListener('pointerenter', event => {
    if (event.pointerType === 'mouse') liftNevasWings();
  });
  neva.addEventListener('click', liftNevasWings);
  neva.addEventListener('animationend', event => {
    if (event.animationName === 'neva-wings-lifted') neva.classList.remove('is-waving');
  });
  reducedMotion.addEventListener('change', () => {
    if (reducedMotion.matches) neva.classList.remove('is-waving');
  });
}

for (const code of document.querySelectorAll('#quick-start pre > code')) {
  const box = document.createElement('div');
  box.className = 'quick-command';
  const button = document.createElement('button');
  button.className = 'quick-copy-button';
  button.type = 'button';
  button.textContent = 'Copy';
  button.setAttribute('aria-label', 'Copy command');

  const status = document.createElement('span');
  status.className = 'quick-copy-status';
  status.setAttribute('role', 'status');

  const pre = code.parentElement;
  pre.before(box);
  box.append(pre, button, status);

  let feedbackTimer;
  button.addEventListener('click', async () => {
    window.clearTimeout(feedbackTimer);
    try {
      await navigator.clipboard.writeText(code.textContent);
      button.textContent = 'Copied';
      status.textContent = 'Command copied.';
    } catch {
      const selection = window.getSelection();
      if (selection) {
        const range = document.createRange();
        range.selectNodeContents(code);
        selection.removeAllRanges();
        selection.addRange(range);
        button.textContent = 'Selected';
        status.textContent = 'Command selected. Copy it manually.';
      } else {
        button.textContent = 'Try again';
        status.textContent = 'Copy unavailable.';
      }
    }

    feedbackTimer = window.setTimeout(() => {
      button.textContent = 'Copy';
      status.textContent = '';
    }, 2000);
  });
}

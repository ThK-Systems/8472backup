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

(function () {
  if (!CSS.supports('animation-timeline: scroll(root block)') || !CSS.supports('animation-range: 0% 100%')) {
    return;
  }

  const motion = window.matchMedia('(prefers-reduced-motion: no-preference)');
  const root = document.scrollingElement;
  const stage = document.querySelector('.stream-afterglow');
  const viewport = stage.querySelector('.stream-afterglow__viewport');
  const counter = stage.querySelector('.stream-afterglow__label span');
  const poolSize = 8;
  const spacing = 0.72;
  const firstEcho = 0.08;
  const lifetime = poolSize * spacing;
  const treatments = ['poster', 'sheep', 'caption', 'meadow', 'bars', 'station', 'terminal'];
  const captions = [
    'Please adjust reality', 'The sheep know', 'The picture is dreaming', 'Don’t feed the static',
    'You are below the dial', 'Tomorrow is buffering', 'Nothing to see here', 'The colors are listening'
  ];
  const fragments = [
    'rewind the moon', 'unspool the horizon', 'reroute the static', 'count the echoes',
    'tune between stations', 'the signal wandered off', 'send more sheep'
  ];
  const sheepFrames = [3, 9, 38, 53, 62, 81, 104];
  const echoes = [];
  let frame = 0;
  let offset = 0;
  let lastCount = 0;

  function dress(echo, index) {
    const round = Math.floor(index / treatments.length);
    const kind = treatments[(index + round) % treatments.length];
    echo.index = index;
    echo.panel.dataset.echo = kind;
    echo.text.textContent = kind === 'caption' ? captions[(round * 5 + 1) % captions.length]
      : kind === 'terminal' ? `› ${fragments[(round * 3) % fragments.length]}` : '';
    if (kind === 'sheep') {
      const pose = sheepFrames[(round * 3) % sheepFrames.length];
      echo.panel.style.setProperty('--echo-sheep-column', pose % 16);
      echo.panel.style.setProperty('--echo-sheep-row', Math.floor(pose / 16));
    }
  }

  function render(depth, height) {
    const count = Math.max(0, Math.floor((depth - firstEcho) / spacing) + 1);
    if (count !== lastCount) {
      counter.textContent = String(count).padStart(3, '0');
    }

    const visible = Math.min(count, poolSize);
    const oldest = count - visible;
    const distortion = depth / (depth + 7);
    for (let slot = 0; slot < visible; slot++) {
      const index = oldest + slot;
      const echo = echoes[slot];
      if (echo.index !== index) {
        dress(echo, index);
      }
      const kind = echo.panel.dataset.echo;
      const swing = kind === 'caption' || kind === 'terminal' ? 0.55
        : kind === 'sheep' || kind === 'station' ? 1.35 : 1;
      const age = Math.max(0, depth - firstEcho - index * spacing);
      const rise = 1 - (1 - Math.min(1, age)) ** 2;
      const exit = Math.max(0, age - (lifetime - 1));
      const sway = Math.sin(depth * 0.95 + index * 2.4);
      const direction = index % 2 ? 1 : -1;
      const x = (((index * 5 % 7) - 3) * 11 + 12 * sway * distortion) * swing;
      const lane = ((index * 3 % 7) - 3) * 0.057;
      const y = height * (0.66 * (1 - rise) + lane * rise - 0.42 * exit);
      const roll = rise * (direction * (6 + 30 * distortion) + sway * 20 * distortion) * swing;
      const skew = 25 * sway * distortion * swing;
      const width = 0.72 + 0.28 * rise - 0.34 * sway * distortion;
      const stretch = 0.72 + 0.28 * rise + 0.42 * sway * distortion;
      const hue = (index * 71 + depth * 20) % 360 * (kind === 'meadow' || kind === 'sheep' ? 0.4 : 1);
      const style = echo.panel.style;
      if (kind === 'poster' || kind === 'meadow') {
        style.setProperty('--echo-pan', `${50 + 38 * sway * distortion}%`);
      }
      style.transform = `translate3d(${x}%, ${y}px, 0) rotate(${roll}deg) skewX(${skew}deg) scale(${width}, ${stretch})`;
      style.filter = `hue-rotate(${hue}deg) saturate(${1 + distortion * 0.65})`;
      style.opacity = 0.91 * Math.min(1, age * 2.7) * (1 - exit);
    }
    for (let slot = visible; slot < Math.min(lastCount, poolSize); slot++) {
      echoes[slot].panel.style.opacity = 0;
    }
    lastCount = count;
  }

  function update() {
    frame = 0;
    if (stage.hidden) {
      return;
    }

    const height = root.clientHeight;
    const bottom = root.scrollHeight - height;
    const start = Math.max(0, bottom - stage.offsetHeight);
    const rewindAt = start + 1.35 * height;
    const advanceAt = bottom - 0.8 * height;
    const stride = Math.floor(advanceAt - rewindAt - 0.5 * height);
    let y = window.scrollY;
    if (y <= 0) {
      offset = 0;
    } else if (stride > 0) {
      // Both ends of the jump are inside the sticky scene. Keep the virtual
      // scroll position fixed so recycling the runway never jumps the art.
      const shift = y >= advanceAt ? -stride : (y <= rewindAt ? Math.min(offset, stride) : 0);
      if (shift) {
        window.scrollTo({ top: y + shift, behavior: 'instant' });
        offset = Math.max(0, offset + y - window.scrollY);
        y = window.scrollY;
      }
    }
    render(Math.max(0, y + offset - start) / height, height);
  }

  function schedule() {
    if (!stage.hidden && !frame) {
      frame = window.requestAnimationFrame(update);
    }
  }

  function syncMotion() {
    stage.hidden = !motion.matches;
    if (stage.hidden) {
      offset = 0;
      render(0, 0);
      return;
    }
    while (echoes.length < poolSize) {
      const panel = document.createElement('div');
      const text = document.createElement('span');
      panel.className = 'stream-afterglow__echo';
      panel.append(text);
      viewport.append(panel);
      echoes.push({ panel, text, index: -1 });
    }
    schedule();
  }

  function returnToTop() {
    if (offset > 0) {
      offset = 0;
      window.scrollTo({ top: 0, behavior: 'instant' });
    }
  }

  window.addEventListener('scroll', schedule, { passive: true });
  window.addEventListener('resize', schedule);
  motion.addEventListener('change', syncMotion);
  document.querySelector('.navbar a[href="#top"]').addEventListener('click', (event) => {
    if (!event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
      returnToTop();
    }
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Home' && !event.target.closest?.('input, textarea, select, [contenteditable]')) {
      returnToTop();
    }
  });
  syncMotion();
})();

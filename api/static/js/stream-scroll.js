(function () {
  if (!CSS.supports('position: sticky') || !CSS.supports('overflow: clip')) {
    return;
  }

  const motion = window.matchMedia('(prefers-reduced-motion: no-preference)');
  const root = document.scrollingElement;
  const replays = document.querySelector('.stream-replays');
  const stage = document.querySelector('.stream-afterglow');
  const viewport = stage.querySelector('.stream-afterglow__viewport');
  const counter = stage.querySelector('.stream-afterglow__label span');
  const label = counter.parentElement;
  const poolSize = 8;
  const spacing = 0.8;
  const firstEcho = 0.18;
  const lifetime = (poolSize - 0.75) * spacing;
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
  let stageActive = false;

  // Sample by echo number, not by frame, so scrolling backwards replays the
  // same scene without storing a history or changing cards in mid-flight.
  function sample(index, channel) {
    let value = Math.imul(index + 1, 0x9e3779b9) ^ Math.imul(channel, 0x85ebca6b);
    value = Math.imul(value ^ (value >>> 16), 0x7feb352d);
    value = Math.imul(value ^ (value >>> 15), 0x846ca68b);
    return ((value ^ (value >>> 16)) >>> 0) / 0x100000000;
  }

  function intensity(depth) {
    const progress = Math.min(1, depth / 10);
    return progress * progress * (3 - 2 * progress);
  }

  function birth(index) {
    const beat = spacing * index;
    return firstEcho + beat + spacing * 0.65 * intensity(beat) * sample(index, 1);
  }

  function dress(echo, index) {
    const round = Math.floor(index / treatments.length);
    // Seven treatments: every nonzero step permutes the whole bag.
    const step = round ? 1 + Math.floor(sample(round, 2) * (treatments.length - 1)) : 1;
    const start = round ? Math.floor(sample(round, 3) * treatments.length) : 0;
    const kind = treatments[(start + step * (index % treatments.length)) % treatments.length];
    echo.index = index;
    echo.born = birth(index);
    echo.kind = kind;
    echo.direction = sample(index, 4) < 0.5 ? -1 : 1;
    echo.phase = sample(index, 5) * 2 * Math.PI;
    echo.tempo = 0.6 + sample(index, 6) * 1.8;
    echo.lane = sample(index, 7) - 0.5;
    echo.zoom = sample(index, 8) - 0.5;
    const text = kind === 'caption' || kind === 'terminal';
    echo.path = text ? 0 : Math.floor(sample(index, 9) * 4);
    echo.swing = text ? 0.48 : kind === 'sheep' || kind === 'station' ? 1.3 : 1;
    echo.panel.dataset.echo = kind;
    echo.panel.style.removeProperty('clip-path');
    echo.text.textContent = kind === 'caption' ? captions[Math.floor(sample(index, 10) * captions.length)]
      : kind === 'terminal' ? `› ${fragments[Math.floor(sample(index, 11) * fragments.length)]}` : '';
    if (kind === 'sheep') {
      const pose = sheepFrames[Math.floor(sample(index, 12) * sheepFrames.length)];
      echo.panel.style.setProperty('--echo-sheep-column', pose % 16);
      echo.panel.style.setProperty('--echo-sheep-row', Math.floor(pose / 16));
    }
  }

  function render(depth, height) {
    let count = Math.max(0, Math.floor((depth - firstEcho) / spacing) + 1);
    if (count && depth < birth(count - 1)) {
      count--;
    }
    if (!depth && !stageActive) {
      return;
    }
    stageActive = depth > 0;
    if (count !== lastCount) {
      counter.textContent = String(count).padStart(3, '0');
    }

    const chaos = intensity(depth);
    const turbulence = chaos * chaos;
    viewport.style.setProperty('--echo-glow', chaos);
    label.style.opacity = Math.min(1, depth * 0.65);
    const visible = Math.min(count, poolSize);
    const oldest = count - visible;
    for (let slot = 0; slot < visible; slot++) {
      const index = oldest + slot;
      const echo = echoes[slot];
      if (echo.index !== index) {
        dress(echo, index);
      }

      const { kind, direction, phase, tempo, lane, zoom, path, swing } = echo;
      const age = Math.max(0, depth - echo.born);
      const rise = 1 - (1 - Math.min(1, age)) ** 2;
      const exit = Math.min(1, Math.max(0, (age - lifetime + 1.1) / 1.1));
      const wave = Math.sin(age * tempo + phase);
      const crosswind = Math.cos(age * 1.35 + phase);
      const x = (direction * 11 + chaos * (lane * 90 + wave * 28)) * swing;
      const y = height * (0.66 * (1 - rise) + rise * (lane * 0.17 + crosswind * 0.18 * chaos) - 0.52 * exit);
      const tumble = path === 1 ? age * 62 * turbulence * direction : 0;
      const roll = rise * (direction * 2 + chaos * (direction * 25 + wave * 55) + tumble) * swing;
      const skew = 42 * crosswind * chaos * swing;
      const width = 0.88 + 0.12 * rise + chaos * (zoom * 0.7 - wave * 0.25);
      const stretch = 0.88 + 0.12 * rise + chaos * (zoom * 0.5 + wave * 0.52);
      const flip = path === 2 ? Math.cos(age * tempo * turbulence) : 1;
      const hue = chaos * (wave * 132 + crosswind * 80) * (kind === 'meadow' || kind === 'sheep' ? 0.55 : 1);
      const style = echo.panel.style;
      if (kind === 'poster' || kind === 'meadow') {
        style.setProperty('--echo-pan', `${50 + (wave * 36 + lane * 22) * chaos}%`);
      }
      if (path === 3) {
        const cut = (21 + crosswind * 18) * turbulence;
        style.clipPath = `polygon(${cut}% 0, 100% ${cut}%, ${100 - cut}% 100%, 0 ${100 - cut}%)`;
      }
      style.transform = `translate3d(${x}%, ${y}px, 0) rotate(${roll}deg) skewX(${skew}deg) scale(${width * flip}, ${stretch})`;
      style.filter = `hue-rotate(${hue}deg) saturate(${1 + (0.52 + wave * 0.23) * chaos})`;
      style.opacity = 0.91 * Math.min(1, age * 2.4) * (1 - exit);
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
    replays.hidden = stage.hidden;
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

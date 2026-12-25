// Both WebViews receive transcript snapshots. Keep one animation per view,
// independent of the audio stream and of how the provider chunks the text.
function transcriptWriter(node, {interval, maxLag, onPaint}) {
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const segmenter = typeof Intl.Segmenter === 'function'
    ? new Intl.Segmenter(undefined, {granularity: 'grapheme'}) : null;
  const split = text => segmenter
    ? Array.from(segmenter.segment(text), s => s.segment) : Array.from(text);
  let target = '', units = [], count = 0, frame = 0, last = 0, credit = 0;
  let final = false, msPerCharacter = interval;

  function cancel() {
    if (frame) cancelAnimationFrame(frame);
    frame = last = credit = 0;
  }

  function paint() {
    const caughtUp = count === units.length;
    const text = caughtUp ? target : units.slice(0, count).join('');
    if (node.textContent !== text) node.textContent = text;
    onPaint(final && caughtUp);
  }

  function tick(now) {
    frame = 0;
    credit += Math.max(0, now - last) / msPerCharacter;
    last = now;
    const advance = Math.floor(credit);
    if (advance) {
      count = Math.min(units.length, count + advance);
      credit -= advance;
      paint();
    }
    if (count < units.length) frame = requestAnimationFrame(tick);
  }

  function update(text, {done = false, reset = false, instant = false} = {}) {
    if (reset) { cancel(); count = 0; }
    final = done;
    if (text !== target || reset) {
      // Preserve the visible prefix across interim recognition corrections.
      const next = split(text);
      let common = 0;
      while (common < count && units[common] === next[common]) common++;
      count = common;
      units = next;
      target = text;
      // Smooth out bursts without leaving long messages queued behind the audio.
      msPerCharacter = Math.min(interval, maxLag / Math.max(1, units.length - count));
    }
    if (instant || reduced.matches) count = units.length;
    if (count === units.length) cancel();
    else if (!frame) {
      // Start on the first character immediately, including after an idle gap.
      count++;
      credit = 0;
      last = performance.now();
      if (count < units.length) frame = requestAnimationFrame(tick);
    }
    paint();
  }
  reduced.addEventListener('change', () => {
    if (reduced.matches && frame) update(target, {done: final});
  });
  return {update, cancel};
}

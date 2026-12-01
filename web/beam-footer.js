// Beam wordmark footer behaviour, ported from the React component "Beam Wordmark Footer" by Kedhar
// (21st.dev) to plain JS: fit the wordmark to the column, align every letter's slice of the beam
// with the backdrop, drift the beam, lean it toward the pointer, glow under the pointer, hop a
// letter on click. Pointer state goes to CSS variables; nothing re-renders.

const clamp = (v, lo, hi) => (v < lo ? lo : v > hi ? hi : v);
const fitSize = (measured, target, cap) => {
  if (!(measured > 0) || !(target > 0)) return 0;
  const size = (100 * target) / measured;
  return cap > 0 ? Math.min(size, cap) : size;
};
const beamTarget = (u, lo = 30, hi = 82) => lo + (hi - lo) * clamp(Number.isFinite(u) ? u : 0.5, 0, 1);
const drift = (t, centre = 58, amp = 9) => centre + amp * (0.7 * Math.sin(t * 0.21) + 0.3 * Math.sin(t * 0.077 + 1.3));
const approach = (from, to, k, dt) => to + (from - to) * Math.pow(1 - clamp(k, 0, 1), clamp(dt, 0, 0.1) * 60);
const baselineAt = (ascent, descent) =>
  !(ascent > 0) || !(descent >= 0) ? 0.8 : clamp(((100 - ascent - descent) / 2 + ascent) / 100, 0.5, 1.2);

function measureBaseline(family, weight, text) {
  try {
    const ctx = document.createElement("canvas").getContext("2d");
    ctx.font = `${weight} 100px ${family}`;
    const m = ctx.measureText(text);
    return baselineAt(m.fontBoundingBoxAscent, m.fontBoundingBoxDescent);
  } catch { return 0.8; }
}

function mount(root) {
  const word = root.querySelector(".bwf-word");
  const inner = root.querySelector(".bwf-word-in");
  if (!word || !inner) return;
  const text = inner.textContent.trim();
  inner.replaceChildren(...Array.from(text).map((ch) => {
    const s = document.createElement("span");
    s.className = "bwf-l";
    s.textContent = ch;
    s.addEventListener("click", () => {
      if (reduced.matches) return;
      s.classList.remove("is-hop"); void s.offsetWidth; s.classList.add("is-hop");
    });
    s.addEventListener("animationend", () => s.classList.remove("is-hop"));
    return s;
  }));
  const cut = 0.14;

  const place = () => {
    const r = root.getBoundingClientRect();
    root.style.setProperty("--bwf-rw", `${r.width}px`);
    root.style.setProperty("--bwf-rh", `${r.height}px`);
    let top = 0;
    inner.querySelectorAll(".bwf-l").forEach((s, i) => {
      let x = 0, y = 0, el = s;
      while (el && el !== root) { x += el.offsetLeft; y += el.offsetTop; el = el.offsetParent; }
      s.style.setProperty("--bwf-x", `${x}px`);
      s.style.setProperty("--bwf-y", `${y}px`);
      if (i === 0) top = y;
    });
    root.style.setProperty("--bwf-top", `${top}px`);
    root.style.setProperty("--bwf-bot", `${top + (parseFloat(inner.style.fontSize) || 0) * 0.92}px`);
  };
  const fit = () => {
    const box = inner.parentElement;
    const target = box.clientWidth;
    inner.style.fontSize = "100px";
    const measured = inner.offsetWidth;
    const style = getComputedStyle(inner);
    const base = measureBaseline(style.fontFamily, style.fontWeight, text);
    const size = fitSize(measured, target, target * 0.42);
    inner.style.fontSize = `${size}px`;
    // The wordmark takes what the columns leave of the screen, at most its own cropped height.
    word.style.height = `${size * (base + cut) + parseFloat(getComputedStyle(word).paddingTop)}px`;
    place();
  };
  let frame = 0;
  const schedule = () => { cancelAnimationFrame(frame); frame = requestAnimationFrame(fit); };
  fit();
  new ResizeObserver(schedule).observe(root);
  document.fonts?.ready.then(schedule);

  const ptr = { u: 0.5, x: 0, y: 0, inside: false };
  const onPointer = (e) => {
    const r = root.getBoundingClientRect();
    ptr.x = e.clientX - r.left; ptr.y = e.clientY - r.top;
    ptr.u = r.width ? ptr.x / r.width : 0.5;
    ptr.inside = e.type !== "pointerleave";
  };
  root.addEventListener("pointermove", onPointer);
  root.addEventListener("pointerenter", onPointer);
  root.addEventListener("pointerleave", onPointer);

  const set = (b, px, py, g) => {
    root.style.setProperty("--bwf-b", `${b.toFixed(2)}%`);
    root.style.setProperty("--bwf-px", `${px.toFixed(1)}px`);
    root.style.setProperty("--bwf-py", `${py.toFixed(1)}px`);
    root.style.setProperty("--bwf-g", g.toFixed(3));
  };

  // The beam runs only while the footer is on screen; reduced motion holds it still, but the
  // glow still follows the pointer (it only moves when you do).
  let raf = 0, visible = false;
  let b = 58, px = 0, py = 0, g = 0, last = performance.now(), t = last / 1000;
  const tick = (now) => {
    const dt = Math.min(0.1, (now - last) / 1000); last = now;
    const still = reduced.matches;
    if (!still) t += dt;
    const idle = still ? 58 : drift(t);
    const target = ptr.inside && !still ? beamTarget(ptr.u) * 0.75 + idle * 0.25 : idle;
    b = still ? 58 : approach(b, target, 0.035, dt);
    px = approach(px, ptr.x, 0.16, dt); py = approach(py, ptr.y, 0.16, dt);
    g = approach(g, ptr.inside ? 1 : 0, 0.06, dt);
    set(b, px, py, g);
    if (visible) raf = requestAnimationFrame(tick);
  };
  new IntersectionObserver(([e]) => {
    visible = e.isIntersecting;
    cancelAnimationFrame(raf);
    if (visible) { last = performance.now(); raf = requestAnimationFrame(tick); }
  }, { threshold: 0.05 }).observe(root);
}

const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
document.querySelectorAll(".bwf").forEach(mount);

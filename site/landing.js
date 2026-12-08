/* The landing page: the buttons that copy the install command, the story told
   by the dashboard as you scroll, the pill that marks where you are, and the
   sections arriving as they come into view. The install command itself lives
   in site.js (INSTALL_CMD), which release.sh keeps in step with the tag. */

function copyCta(button) {
  const label = button.querySelector("span") || button;
  const was = label.textContent;
  const done = (text) => {
    label.textContent = text;
    setTimeout(() => (label.textContent = was), 2200);
  };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(INSTALL_CMD)
      .then(() => done("Copied. Paste it in a terminal"))
      .catch(() => fallbackCopy(INSTALL_CMD, () => done("Copied. Paste it in a terminal")));
  } else {
    fallbackCopy(INSTALL_CMD, () => done("Copied. Paste it in a terminal"));
  }
}

/* The story: one dashboard window stays on screen and four steps play on it.
   Which step shows follows how far you have scrolled through the section. */
const ANSWER = "The supplier pays shipping on orders over $500; below that, the buyer does. "
  + "The invoice is due 30 days after delivery, not after the order.";
let storyStep = -1;
let storyTimer = null;

function replay(selector) {
  document.querySelectorAll(selector).forEach((el) => {
    el.style.animation = "none";
    void el.offsetWidth;   // the browser restarts an animation only after a reflow
    el.style.animation = "";
  });
}

function showStep(story, n) {
  if (n === storyStep) return;
  storyStep = n;
  story.dataset.step = n;
  clearInterval(storyTimer);
  if (n === 0) replay(".s0 .pick, .s0 .pick i, .s0 .fit, .s0 .cursor");
  if (n === 1) {
    replay(".s1 .meter b");
    const dl = document.getElementById("dl");
    let gb = 12.3;
    storyTimer = setInterval(() => {
      gb = Math.min(22, gb + 0.4);
      dl.textContent = `${gb.toFixed(1)} GB of 22.0 GB`;
      if (gb >= 22) clearInterval(storyTimer);
    }, 110);
  }
  if (n === 3) {
    const typed = document.getElementById("typed");
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) { typed.textContent = ANSWER; return; }
    let i = 0;
    typed.textContent = "";
    storyTimer = setInterval(() => {
      typed.textContent = ANSWER.slice(0, (i += 3));
      if (i >= ANSWER.length) clearInterval(storyTimer);
    }, 30);
  }
}

function onScroll() {
  const story = document.querySelector(".story");
  if (story) {
    const r = story.getBoundingClientRect();
    const p = Math.min(0.999, Math.max(0, -r.top / (r.height - innerHeight)));
    showStep(story, Math.floor(p * 4));
  }
  // the pill marks the section you are in
  let on = null;
  for (const a of document.querySelectorAll(".nav a.link[href^='#']")) {
    const s = document.querySelector(a.getAttribute("href"));
    if (s && s.getBoundingClientRect().top < innerHeight * 0.4) on = a;
  }
  document.querySelectorAll(".nav a.link").forEach((a) => a.classList.toggle("on", a === on));
}

document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll("[data-cta]").forEach((b) => b.addEventListener("click", () => copyCta(b)));
  addEventListener("scroll", onScroll, { passive: true });
  onScroll();

  const seen = new IntersectionObserver((entries) => {
    for (const e of entries) if (e.isIntersecting) { e.target.classList.add("in"); seen.unobserve(e.target); }
  }, { threshold: 0.08 });
  document.querySelectorAll(".reveal").forEach((el) => seen.observe(el));
});

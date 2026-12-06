const colors = ["#ff70a6", "#ffd66b", "#79e6c3", "#6fb9ff", "#c8a4ff", "#fff3d6"];
const storageKey = "m4-daily-profit-celebration";
let lastCelebrated;
let stopPlaying;

function confetti(context, width, height) {
  const pieces = Array.from({ length: 190 }, (_, index) => ({
    x: Math.random() * width,
    y: -Math.random() * height * .9 - 12,
    speed: 225 + Math.random() * 240,
    phase: Math.random() * Math.PI * 2,
    spin: (Math.random() - .5) * 10,
    size: 4 + Math.random() * 7,
    color: colors[index % colors.length],
  }));
  return time => {
    context.globalAlpha = Math.min(1, 5 - time);
    for (const piece of pieces) {
      const x = piece.x + 34 * Math.sin(piece.phase + time * 2.2);
      const y = piece.y + piece.speed * time;
      if (y < -16 || y > height + 16) continue;
      context.save();
      context.translate(x, y);
      context.rotate(piece.phase + time * piece.spin);
      const flutter = .28 + .72 * Math.abs(Math.sin(piece.phase + time * 7));
      context.fillStyle = piece.color;
      context.fillRect(-piece.size / 2, -piece.size / 2, piece.size * flutter, piece.size * 1.4);
      context.restore();
    }
  };
}

function fireworks(context, width, height) {
  const bursts = Array.from({ length: 9 }, (_, index) => ({
    x: width * (.14 + .72 * ((index % 4 + Math.random()) / 4)),
    y: height * (.15 + Math.random() * .42),
    start: index * .34,
    color: colors[index % colors.length],
    sparks: Array.from({ length: 36 }, (_, spark) => {
      const angle = (spark + Math.random() * .5) * Math.PI * 2 / 36;
      const speed = 65 + Math.random() * Math.min(250, width * .43);
      return { vx: Math.cos(angle) * speed, vy: Math.sin(angle) * speed };
    }),
  }));
  const flight = .48;
  const lifetime = 1.45;
  return time => {
    context.lineWidth = 1.6;
    for (const burst of bursts) {
      const age = time - burst.start;
      if (age < 0 || age >= flight + lifetime) continue;
      context.strokeStyle = burst.color;
      context.beginPath();
      if (age < flight) {
        const y = height + (burst.y - height) * age / flight;
        context.globalAlpha = .85;
        context.moveTo(burst.x, y);
        context.lineTo(burst.x, Math.min(height, y + 24));
      } else {
        const elapsed = age - flight;
        const tail = Math.max(0, elapsed - .065);
        const radius = 1 - Math.exp(-2 * elapsed);
        const trail = 1 - Math.exp(-2 * tail);
        context.globalAlpha = (1 - elapsed / lifetime) ** 1.35;
        for (const spark of burst.sparks) {
          context.moveTo(burst.x + spark.vx * trail, burst.y + spark.vy * trail + 42 * tail ** 2);
          context.lineTo(burst.x + spark.vx * radius, burst.y + spark.vy * radius + 42 * elapsed ** 2);
        }
      }
      context.stroke();
    }
  };
}

function play(tier) {
  const canvas = document.createElement("canvas");
  const context = canvas.getContext("2d");
  if (!context) return false;
  stopPlaying?.();
  const width = window.innerWidth;
  const height = window.innerHeight;
  const scale = Math.min(window.devicePixelRatio || 1, 2);
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  canvas.className = "daily-celebration";
  canvas.dataset.celebration = tier === 2 ? "fireworks" : "confetti";
  canvas.setAttribute("aria-hidden", "true");
  document.body.append(canvas);
  context.scale(scale, scale);
  const draw = (tier === 2 ? fireworks : confetti)(context, width, height);
  const start = performance.now();
  let frame;
  stopPlaying = () => {
    cancelAnimationFrame(frame);
    canvas.remove();
    stopPlaying = undefined;
  };
  function tick(now) {
    const time = (now - start) / 1000;
    if (time >= 5) return stopPlaying();
    context.clearRect(0, 0, width, height);
    draw(Math.max(0, time));
    frame = requestAnimationFrame(tick);
  }
  frame = requestAnimationFrame(tick);
  return true;
}

export function celebrateDailyProfit(snapshot) {
  const net = snapshot?.production?.dailyNet;
  if (snapshot?.mode !== "PRODUCTION" || !Number.isFinite(net) || net <= 100 ||
      document.hidden || matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  const day = snapshot.asOf?.slice(0, 10);
  if (day !== new Date().toISOString().slice(0, 10)) return;
  const tier = net > 1000 ? 2 : 1;
  if (lastCelebrated?.day === day && lastCelebrated.tier >= tier) return;
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey));
    if (saved?.day === day && saved.tier >= tier) {
      lastCelebrated = saved;
      return;
    }
  } catch { /* Keep the milestone in memory when browser storage is unavailable. */ }
  if (!play(tier)) return;
  lastCelebrated = { day, tier };
  try { localStorage.setItem(storageKey, JSON.stringify(lastCelebrated)); } catch { /* In-memory fallback. */ }
}

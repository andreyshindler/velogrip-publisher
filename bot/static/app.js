"use strict";
/* The edit screen. D = what the bot sent (shots and lines by id), E = the owner's version of it, B = E as it
   was when it came. Times of shots and lines are source seconds; reel seconds come from layout(). */
const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => "&#" + c.charCodeAt(0) + ";");
const copy = o => JSON.parse(JSON.stringify(o));
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const clock = s => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
const tg = window.Telegram?.WebApp;
const job = new URLSearchParams(location.search).get("job") || "";
const TABS = [["shots", "שוטים"], ["caps", "כתוביות"], ["music", "מוזיקה"], ["cover", "שער"], ["post", "פוסט"]];
const ICON = {play: "M6 3l15 9-15 9z", pause: "M5 3h5v18H5zM14 3h5v18h-5z"};
const svg = k => `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${ICON[k]}"/></svg>`;
const video = $("video"), song = $("song");
let D, E, B, past = [], tab = "shots", picked = null, before = null;
let t = 0, playing = false, last = 0, previewTimer = 0;

/* ------------------------------------------------------------------ talking to the bot */
async function call(action, body = {}) {
  let res, data;
  try {
    res = await fetch("api/" + action, {method: "POST", body: JSON.stringify({job, ...body}),
      headers: {"Content-Type": "application/json", Authorization: "tma " + (tg?.initData || "")}});
    data = await res.json();
  } catch { throw {key: "offline", message: "אין חיבור לבוט. בדוק את האינטרנט ונסה שוב."}; }
  if (!res.ok) throw {key: data.error, message: data.message};
  return data;
}
const media = (name, query = "") => D.media + name + query;

/* ------------------------------------------------------------------ the reel's timeline */
const meta = s => D.shots[s.id];
const moving = s => (s.end - s.start) / meta(s).speed;
const len = s => moving(s) + meta(s).freeze;
function layout() {
  let a = 0;
  return E.shots.map(s => { const o = {s, m: meta(s), a, b: a + len(s)}; a = o.b; return o; });
}
const shotsLength = () => E.shots.reduce((n, s) => n + len(s), 0);
const total = () => shotsLength() + D.outro;
const at = time => { const L = layout(); return L.find(o => time < o.b) || L[L.length - 1]; };
const sourceAt = (o, time) => Math.min(o.s.end, o.s.start + Math.max(0, time - o.a) * o.m.speed);
const windowOf = o => D.proxy && o.m.window !== null ? D.proxy.windows[o.m.window] : null;
const proxyAt = (o, source) => { const w = windowOf(o); return w.at + source - w.lo; };

const text = l => E.lines[l.id] ?? l.text;
function words(l) {                       // an edited line: its words share the line's time by length
  if (E.lines[l.id] === undefined) return l.words;
  const w = text(l).split(/\s+/).filter(Boolean), all = w.reduce((n, x) => n + x.length + 2, 0);
  let s = l.start;
  return w.map(x => { const d = (l.end - l.start) * (x.length + 2) / all, r = [s, s + d, x]; s += d; return r; });
}
const overlap = (l, s) => Math.min(l.end, s.end) - Math.max(l.start, s.start) > .05;
function heard() {                        // the lines in the reel, in reel order, each once
  const out = [], seen = new Set();
  for (const o of layout()) if (!o.m.mute) for (const l of D.lines)
    if (!seen.has(l.id) && overlap(l, o.s)) { seen.add(l.id); out.push({l, a: o.a + Math.max(0, l.start - o.s.start)}); }
  return out;
}
const coverTime = () => {
  const o = E.cover && layout().find(o => o.s.id === E.cover.id);
  return o ? Math.round(100 * (o.a + Math.min(E.cover.off, len(o.s) - .05))) / 100 : null;
};

/* ------------------------------------------------------------------ the picture */
const draftMode = () => !D.proxy && D.draft;      // no preview yet: the last draft plays as it is
function load() {
  const src = D.proxy ? media("video", "?k=" + D.proxy.key) : D.draft ? media("draft", "?k=" + D.draft) : "";
  if (video.getAttribute("src") === src) return;
  stop();
  if (src) { video.src = src; video.load(); } else video.removeAttribute("src");
  place();
}
function place() {                        // show the frame of reel time t
  if (!video.getAttribute("src")) return paint();
  const o = at(t), want = draftMode() ? t : windowOf(o) ? proxyAt(o, sourceAt(o, t)) : null;
  if (want !== null) {
    video.muted = !draftMode() && o.m.mute;
    video.playbackRate = draftMode() ? 1 : o.m.speed;
    if (Math.abs(video.currentTime - want) > .02) video.currentTime = want;
  }
  paint();
}
const seek = time => { t = Math.max(0, Math.min(time, total() - .05)); place(); };
function stop() { playing = false; video.pause(); playIcon(); }
function start() {
  if (!video.getAttribute("src")) return;
  song.pause(); music();
  if (t >= total() - .1) t = 0;
  playing = true; last = performance.now(); place(); playIcon();
  video.play().catch(() => stop());
  requestAnimationFrame(tick);
}
function tick(now) {
  if (!playing) return;
  const dt = (now - last) / 1000; last = now;
  if (draftMode()) {
    t = video.currentTime;
    if (video.ended) { stop(); t = 0; place(); return; }
  } else if (t >= shotsLength()) t += dt;            // the sign-off card
  else {
    const o = at(t);
    if (t - o.a >= moving(o.s) - .001) {             // the held last frame
      if (!video.paused) video.pause();
      t += dt;
    } else if (!windowOf(o)) t += dt;
    else if (!video.seeking && video.readyState > 1) {
      const source = video.currentTime - proxyAt(o, 0);
      t = Math.max(t, Math.min(o.a + moving(o.s), o.a + (source - o.s.start) / o.m.speed));
      if (source >= o.s.end - .02) t = o.a + moving(o.s);
    }
    if (t >= o.b) {                                  // on to the next shot
      t = o.b;
      const n = at(t + .0001);
      if (n !== o && t < shotsLength() - .001) {
        const joined = !o.m.freeze && n.m.window === o.m.window && Math.abs(n.s.start - o.s.end) < .06
          && n.m.mute === o.m.mute && n.m.speed === o.m.speed;
        t += .0001;
        if (!joined) { place(); video.play().catch(() => stop()); }
      } else if (D.outro) video.pause();
    }
  }
  if (t >= total()) { stop(); t = 0; place(); return; }
  paint();
  requestAnimationFrame(tick);
}
function paint() {
  const o = at(t), x = sourceAt(o, t), plain = draftMode(), ending = !plain && t >= shotsLength();
  let line = null;
  if (!plain && !ending && !o.m.mute && t - o.a <= moving(o.s))
    for (const l of D.lines) {
      const w = words(l).filter(w => Math.min(w[1], o.s.end) - Math.max(w[0], o.s.start) > .03);
      if (w.length && x >= w[0][0] - .02 && x < Math.max(w[w.length - 1][1] + .25, w[0][0] + .7)) line = w;
    }
  const now = line && line.reduce((n, w, i) => x >= w[0] - .02 ? i : n, 0);
  $("cap").innerHTML = line ? line.map((w, i) => i === now ? `<b>${esc(w[2])}</b>` : esc(w[2])).join(" ") : "";
  $("cap").className = D.position;
  $("hook").innerHTML = !plain && E.hook.trim() && t < D.hook_seconds ? `<span>${esc(E.hook)}</span>` : "";
  $("card").innerHTML = !plain && !ending && o.m.card ? `<span>${esc(o.m.card)}</span>` : "";
  $("handle").textContent = plain || ending ? "" : D.handle;
  $("outro").classList.toggle("on", ending && D.outro > 0);
  $("time").textContent = clock(t) + " / " + clock(total());
  const bar = $("strip").querySelectorAll("span"), i = E.shots.indexOf(o.s);
  bar.forEach((b, n) => b.classList.toggle("on", n === i && !ending));
  if (bar[i]) $("head").style.left = bar[i].offsetLeft + bar[i].offsetWidth * Math.min(1, (t - o.a) / len(o.s)) + "px";
  document.querySelectorAll("#panel [data-from]").forEach(e =>
    e.classList.toggle("on", t >= +e.dataset.from - .02 && t < +e.dataset.to));
}
const playIcon = () => { $("play").innerHTML = svg(playing ? "pause" : "play"); };

/* ------------------------------------------------------------------ the preview video is being made */
function note() {
  const p = D.preview, draft = D.draft ? "בינתיים רואים את הטיוטה הקודמת." : "";
  $("note").textContent = D.proxy ? "" : p?.failed ? `אין כרגע תצוגה חיה. אפשר לערוך כרגיל. ${draft}`
    : `מכין תצוגה חיה${p?.percent ? ` ${p.percent}%` : "…"} ${draft}`;
}
function watchPreview() {
  clearTimeout(previewTimer);
  note();
  if (D.proxy || D.preview?.failed) return;
  previewTimer = setTimeout(async () => {
    try {
      const s = await call("status");
      D.preview = s.preview;
      if (s.preview?.done && !s.preview.failed) {
        const fresh = await call("open", {retry: false});
        if (fresh.proxy && fresh.version === D.version) {
          D.proxy = fresh.proxy; D.media = fresh.media;
          fresh.shots.forEach((s, n) => Object.assign(D.shots[n], {window: s.window, lo: s.lo, hi: s.hi}));
          load(); render();
        } else if (fresh.proxy) return moved();
        else D.preview.failed = true;
      }
    } catch (e) { if (e.key === "gone" || e.key === "auth") return fail(e); }
    watchPreview();
  }, 2500);
}
function moved() { ask("הריל השתנה", "<p>הריל השתנה בינתיים במקום אחר. צריך לטעון אותו מחדש.</p>", [["reload", "טען מחדש"]]); }

/* ------------------------------------------------------------------ what was changed */
function changes() {
  const out = [], ids = E.shots.map(s => s.id), was = B.shots.map(s => s.id), gone = was.length - ids.length;
  const add = (video, text) => out.push({video, text});
  if (gone) add(1, gone > 1 ? `${gone} שוטים הוסרו` : "שוט אחד הוסר");
  if (!same(ids, was.filter(i => ids.includes(i)))) add(1, "סדר השוטים השתנה");
  const cut = E.shots.filter(s => !same(s, B.shots.find(b => b.id === s.id))).length;
  if (cut) add(1, cut > 1 ? `אורך של ${cut} שוטים השתנה` : "אורך של שוט אחד השתנה");
  const fixed = Object.keys(E.lines).length;
  if (fixed) add(1, fixed > 1 ? `${fixed} שורות כתוביות תוקנו` : "שורת כתוביות אחת תוקנה");
  if (E.hook.trim() !== B.hook.trim()) add(1, E.hook.trim() ? "כותרת הפתיחה השתנתה" : "בלי כותרת פתיחה");
  const m = E.music, b = B.music;
  if (m.choice !== b.choice) add(1, "מוזיקה: " + trackName(m.choice));
  if (m.choice && m.volume !== b.volume) add(1, `עוצמת המוזיקה: ${Math.round(m.volume * 100)}%`);
  if (m.choice && (m.beat ?? b.beat) !== b.beat) add(1, m.beat ? "חיתוכים לפי הקצב" : "חיתוכים בלי קשר לקצב");
  if (m.choice && m.start !== (m.choice === b.choice ? b.start : 0)) add(1, "השיר מתחיל: " + startName(m.start));
  if (!same(E.cover, B.cover) && E.cover) add(0, "תמונת שער חדשה");
  if (E.caption.trim() !== B.caption.trim()) add(D.status === "review" ? 1 : 0, "הטקסט לפוסט עודכן");
  if (E.ask.trim()) add(1, "בקשה לעורך: " + E.ask.trim());
  return out;
}
const count = () => `${E.caption.length} מתוך ${D.caption_max}` + ((E.caption.match(/(^|\s)#[^\s#]/g) || []).length > D.limits.hashtags
  ? ` · אינסטגרם מקבל עד ${D.limits.hashtags} האשטגים, השאר יימחקו` : "");
const trackName = c => c === "" ? "בלי מוזיקה" : c === "uploaded" ? "השיר שלך" + (D.music.uploaded ? `: ${D.music.uploaded}` : "") : c;
const startName = s => s === "loudest" ? "החלק הכי חזק" : clock(s);
function problem() {
  const n = total();
  if (n < D.limits.min) return "הריל קצר מדי. אינסטגרם דורש לפחות 3 שניות.";
  if (n > Math.max(D.limits.max, D.length) + .05) return `הריל ארוך מדי: ${Math.round(n)} שניות מתוך ${D.limits.max}.`;
  return "";
}
function change(f, where) {               // one undoable step
  past.push(copy(E)); if (past.length > 80) past.shift();
  f(); keep();
  t = Math.max(0, Math.min(where === undefined ? t : where, total() - .05));
  render(); place();
}
const store = "edit:" + job;
function keep() {                         // closing the screen by mistake loses nothing
  const dirty = changes().length > 0;
  try { dirty ? localStorage.setItem(store, JSON.stringify({version: D.version, E})) : localStorage.removeItem(store); } catch {}
  try { dirty ? tg?.enableClosingConfirmation?.() : tg?.disableClosingConfirmation?.(); } catch {}
}
function body() {
  const m = E.music, b = B.music, out = {version: D.version, shots: E.shots, lines: E.lines, hook: E.hook,
    caption: E.caption, ask: E.ask, music: {}};
  if (m.choice !== b.choice) out.music.choice = m.choice;
  if (m.choice && m.volume !== b.volume) out.music.volume = m.volume;
  if (m.choice && (m.beat ?? b.beat) !== b.beat) out.music.beat = m.beat;
  if (m.choice && m.start !== (m.choice === b.choice ? b.start : 0)) out.music.start = m.start;
  const c = coverTime();
  if (c !== null) out.cover = c;
  return out;
}

/* ------------------------------------------------------------------ the tabs */
const still = (o, off) => {
  if (!windowOf(o)) return "";
  const x = proxyAt(o, Math.min(o.s.end - .05, o.s.start + off * o.m.speed));
  return media("still", `?k=${D.proxy.key}&at=${Math.max(0, x).toFixed(2)}`);
};
const TAGS = m => [m.clip && `סרטון ${m.clip}`, m.teaser && "טיזר", m.speed !== 1 && "הילוך איטי", m.freeze && "עצירה",
  m.picture !== null && "תמונה ממקום אחר", m.arrow && "חץ", m.stabilize && "ייצוב", m.badge === "cross" && "✗", m.badge === "check" && "✓",
  m.card && `כרטיס: ${m.card}`].filter(Boolean);
const VIEW = {
  shots: () => `<p class="hint">חיצים לשינוי הסדר. לחיצה על שוט פותחת קיצור והארכה.</p>` + layout().map((o, i) => {
    const said = o.m.mute ? "" : D.lines.filter(l => overlap(l, o.s)).map(text).join(" ");
    const pic = still(o, len(o.s) / 2);
    return `<div class="shot" data-from="${o.a}" data-to="${o.b}"><div class="row">
      <button class="pick" data-pick="${o.s.id}" aria-expanded="${picked === o.s.id}">${pic ? `<img class="pic" src="${esc(pic)}" alt="" loading="lazy">` : `<b class="pic">${i + 1}</b>`}
      <span><span class="said" dir="auto">${i + 1}. ${esc(said || "בלי דיבור")}</span><small>${[len(o.s).toFixed(1) + " שניות", ...TAGS(o.m)].map(esc).join(" · ")}</small></span></button>
      <button class="sq" data-move="${i},-1" ${i ? "" : "disabled"} aria-label="הקדם את שוט ${i + 1}">↑</button>
      <button class="sq" data-move="${i},1" ${i < E.shots.length - 1 ? "" : "disabled"} aria-label="אחר את שוט ${i + 1}">↓</button>
      <button class="sq x" data-remove="${i}" ${E.shots.length > 1 ? "" : "disabled"} aria-label="הסר את שוט ${i + 1}">×</button></div>
      ${picked === o.s.id ? `<div class="trim">${trims(i)}</div>` : ""}</div>`;
  }).join("") + `<label for="ask">משהו אחר? כתוב לעורך<small>לדברים שאין להם כפתור, למשל "תוסיף הילוך איטי בקפיצה". העורך יתכנן מחדש, וזה לוקח יותר זמן.</small></label>
    <textarea id="ask" maxlength="${D.ask_max}">${esc(E.ask)}</textarea>`,
  caps: () => `<label for="hookText">כותרת פתיחה<small>הטקסט הגדול בתחילת הריל. ריק = בלי כותרת.</small></label>
    <input type="text" id="hookText" dir="auto" maxlength="${D.limits.hook}" value="${esc(E.hook)}">
    <label>כתוביות<small>${heard().length ? "תקן ישר בשורה. לחיצה על הזמן מקפיצה את הסרטון לשם." : D.captions ? "אין דיבור בשוטים שבחרת." : "הריל הזה בלי כתוביות."}</small></label>`
    + heard().map(({l, a}, i, all) => `<div class="cap" data-from="${a}" data-to="${all[i + 1]?.a ?? a + 3}">
    <button data-go="${a}" aria-label="קפוץ לשורה ${i + 1}">${clock(a)}</button>
    <input type="text" dir="auto" maxlength="200" data-line="${l.id}" data-at="${a}" value="${esc(text(l))}" placeholder="נמחקה" aria-label="כתובית ${i + 1}">
    <button class="sq x" data-clear="${l.id}" ${text(l) ? "" : "disabled"} aria-label="מחק את שורה ${i + 1}">×</button></div>`).join(""),
  music: () => {
    const all = ["", ...(D.music.uploaded !== null ? ["uploaded"] : []), ...D.music.tracks], m = E.music;
    return all.map(c => `<div class="track"><p dir="auto">${esc(trackName(c))}</p>${c && hearing === c && m.choice !== c ? `<span class="time" id="rowNow"></span>` : ""}
      ${c ? `<button data-hear="${esc(c)}" aria-label="האזן">${svg(hearing === c ? "pause" : "play")}</button>` : ""}
      <button data-track="${esc(c)}" class="${m.choice === c ? "go" : ""}" aria-pressed="${m.choice === c}">${m.choice === c ? "נבחר" : "בחר"}</button></div>`).join("")
      + (m.choice ? `<label for="volume">עוצמה: <span id="volumeNow">${Math.round(m.volume * 100)}%</span></label>
      <input type="range" id="volume" min="0" max="${m.volume > 1 ? 150 : 100}" step="5" value="${Math.round(m.volume * 100)}">
      ${m.choice === "uploaded" && D.music.fixed ? `<p class="hint">שיר מאינסטגרם מתנגן תמיד מתחילתו.</p>` : `<label for="from">מאיפה בשיר: <span id="fromNow">${startName(m.start)}</span></label>
      <div class="from"><input type="range" id="from" min="0" max="${Math.max(30, Math.floor(lengths[m.choice] || 180) - 5)}" step="1" value="${m.start === "loudest" ? 0 : m.start}"><i id="songHead"></i></div>
      <div class="now"><button data-listen aria-label="${hearing === m.choice ? "עצור את השיר" : "נגן את השיר"}">${svg(hearing === m.choice ? "pause" : "play")}</button>
      <p><small>${hearing === m.choice ? "מתנגן עכשיו" : "עומד ב"}</small><b class="time" id="songNow"></b></p>
      <button data-jump="-5" aria-label="5 שניות אחורה">5−</button><button data-jump="5" aria-label="5 שניות קדימה">5+</button></div>
      <button class="wide" data-from-here>התחל את השיר מכאן: <b class="time" id="hereNow"></b></button>
      <button class="wide" data-loudest>קח את החלק הכי חזק</button>`}
      <button class="wide" data-beat aria-pressed="${m.beat}">חיתוכים לפי הקצב: ${m.beat ? "כן" : "לא"}</button>
      <p class="hint">כשזה פועל, שוטים בלי דיבור מקבלים אורך של תיבות מהשיר, והחיתוך נופל על הפעימה החזקה.</p>` : "")
      + `<p class="hint top">כאן שומעים את השיר לבד. בריל הוא נחלש מעצמו כשמדברים, וזה נשמע אחרי העדכון. שיר חדש: שלח אותו לבוט בצ'אט.</p>`;
  },
  cover: () => {
    const c = coverTime();
    return `<p class="hint">התמונה שתופיע בפרופיל${c !== null ? `: ${clock(c)}` : ". עוד לא נבחרה, אינסטגרם יבחר לבד"}.</p>
      <button class="wide" data-here>קח את התמונה שעל המסך עכשיו</button>
      <div id="covers">${layout().map((o, i) => {
        const off = Math.round(50 * len(o.s)) / 100, pic = still(o, off);
        return pic ? `<button data-cover="${o.s.id},${off}" class="${E.cover && E.cover.id === o.s.id && Math.abs(E.cover.off - off) < .06 ? "on" : ""}" aria-label="שער משוט ${i + 1}"><img src="${esc(pic)}" alt="" loading="lazy"></button>` : "";
      }).join("")}</div>`;
  },
  post: () => `<label for="post">הטקסט לאינסטגרם</label><textarea id="post" dir="auto" maxlength="${D.caption_max}">${esc(E.caption)}</textarea>
    <p class="hint" id="count">${count()}</p>
    <button class="wide top x" data-delete>מחק את הריל</button>`,
};
function room(i) {                        // how far shot i can grow without taking another shot's footage
  const s = E.shots[i], m = meta(s);
  let lo = m.lo, hi = m.hi;
  if (!m.teaser) for (const o of E.shots) if (o !== s && !meta(o).teaser) {
    if (o.end <= s.start + .01) lo = Math.max(lo, o.end);
    if (o.start >= s.end - .01) hi = Math.min(hi, o.start);
  }
  if (m.teaser) { lo = Math.max(lo, s.end - D.limits.teaser); hi = Math.min(hi, s.start + D.limits.teaser); }
  return {lo, hi, most: s.end - s.start - D.limits.shot};
}
function trims(i) {
  const s = E.shots[i], r = room(i), b = (edge, d, label, ok) =>
    `<button data-trim="${i},${edge},${d}" ${ok > .04 ? "" : "disabled"}>${label}</button>`;
  return `<span>התחלה</span>${b("start", .5, "קצר ½ שנייה", r.most)}${b("start", -.5, "הוסף ½ שנייה", s.start - r.lo)}
    <span>סוף</span>${b("end", -.5, "קצר ½ שנייה", r.most)}${b("end", .5, "הוסף ½ שנייה", r.hi - s.end)}`;
}
function bars() {
  const n = changes().length, review = D.status === "review", wrong = problem();
  $("title").innerHTML = review ? "תכנון הריל" : `עריכת ריל, טיוטה ${D.number}`;
  const small = wrong || (D.scheduled ? "מתוזמן ל" + D.scheduled : "");
  if (small) $("title").insertAdjacentHTML("beforeend", `<small>${esc(small)}</small>`);
  $("undo").disabled = !past.length;
  $("apply").disabled = !!wrong || (!n && !review);
  $("apply").textContent = review ? (n ? `צור ריל (${n})` : "צור ריל") : n ? `עדכן (${n})` : "אין שינויים";
  $("publish").hidden = review;
  $("strip").querySelectorAll("span").forEach(e => e.remove());
  E.shots.forEach((s, i) => { const e = document.createElement("span"); e.textContent = i + 1; e.style.flex = len(s) + " 1 0"; $("strip").append(e); });
}
function render() {
  $("tabs").innerHTML = TABS.map(([k, n]) => `<button role="tab" aria-selected="${k === tab}" data-tab="${k}">${n}</button>`).join("");
  const y = $("panel").scrollTop;
  $("panel").innerHTML = VIEW[tab]();
  $("panel").scrollTop = y;
  if (tab === "music") songTime();
  bars(); paint();
}

/* ------------------------------------------------------------------ listening to a song */
let hearing = null, songFrom = 0, pressed = 0;
const lengths = {};
// where the chosen song is now; before it was played: where the reel takes it from
const songAt = () => song.dataset.name !== E.music.choice ? +E.music.start || 0 : song.readyState ? song.currentTime : songFrom;
function songTime() {                     // while it plays: only the numbers and the mark on the slider move
  const put = (id, text) => { const x = $(id); if (x) x.textContent = text; }, of = c => lengths[c] ? " / " + clock(lengths[c]) : "";
  put("rowNow", clock(song.currentTime) + of(hearing));
  if (!$("songNow")) return;
  const now = songAt(), r = $("from");
  if (!r) return;
  put("songNow", clock(now) + of(E.music.choice)); put("hereNow", clock(now));
  $("panel").querySelector("[data-from-here]").disabled = Math.floor(now) === E.music.start;
  $("songHead").style.setProperty("--at", Math.min(1, now / r.max));
}
for (const k of ["timeupdate", "seeked"]) song.addEventListener(k, () => { if (D && tab === "music") songTime(); });
function music() { hearing = song.paused ? null : hearing; if (D && tab === "music") render(); }
function ready(c, from) {                 // the song, standing at `from`
  songFrom = from;
  if (song.dataset.name !== c) {
    song.dataset.name = c;
    song.src = media("song", "?name=" + encodeURIComponent(c));
    song.load();                          // in a tap: an iPhone then lets the slider start it too, which is no tap
  } else if (song.readyState) song.currentTime = from;
}
function getReady() {                     // the chosen song loads when the music tab opens, not at the first press
  const c = E.music.choice;
  if (c && !hearing && song.dataset.name !== c) ready(c, +E.music.start || 0);
}
song.addEventListener("loadedmetadata", () => {
  lengths[song.dataset.name] = song.duration;
  song.currentTime = songFrom;
  const r = $("from");
  if (!r || song.dataset.name !== E.music.choice) return;
  r.max = Math.max(30, Math.floor(song.duration) - 5); r.value = +E.music.start || 0;
  songTime();
});
song.addEventListener("error", () => { song.dataset.name = ""; });      // the next press loads it afresh
function hear(c, from, again) {
  const mine = ++pressed;
  stop();
  hearing = c;
  ready(c, from);
  song.play().catch(e => {
    if (e.name !== "AbortError") call("trouble", {what: `song ${e.name} error=${song.error?.code || 0} ready=${song.readyState} net=${song.networkState} again=${again ? 1 : 0}`}).catch(() => {});
    if (mine !== pressed) return;         // another press came after this one
    if (!["AbortError", "NotAllowedError"].includes(e.name)) {
      song.dataset.name = "";
      if (!again) return hear(c, from, true);
      toast("השיר לא נטען. נסה שוב בעוד רגע");
    } else if (e.name === "NotAllowedError") toast("לחץ על ▶ כדי לשמוע מכאן");
    hearing = song.paused ? null : hearing; render();
  });
  render();
}
song.addEventListener("ended", () => { hearing = null; if (D) render(); });

/* ------------------------------------------------------------------ sheets and messages */
function ask(title, html, buttons) {
  $("sheet").innerHTML = `<h2>${title}</h2>${html}<div class="acts">${buttons.map(([k, n], i) =>
    `<button data-act="${k}" class="${i ? "" : "go"}">${n}</button>`).join("")}</div>`;
  if (!$("sheet").open) $("sheet").showModal();
}
let toastTimer;
function toast(s) { $("toast").textContent = s; $("toast").classList.add("on"); clearTimeout(toastTimer); toastTimer = setTimeout(() => $("toast").classList.remove("on"), 3500); }
function fail(e) {
  if (e.key === "changed") return moved();
  if (D && !["gone", "auth"].includes(e.key)) { if ($("sheet").open) $("sheet").close(); return toast(e.message); }
  clearTimeout(previewTimer);
  if ($("sheet").open) $("sheet").close();
  $("wait").hidden = false; document.querySelector("main").hidden = true;
  $("wait").innerHTML = `<p>${esc(e.message)}</p>` + (e.key === "offline" ? `<button class="go" data-act="reload">נסה שוב</button>`
    : e.key === "gone" ? `<button data-act="leave">סגור</button>` : "");
}
const BACK = ["close", "חזור"];

/* ------------------------------------------------------------------ the bot is working on it */
async function follow(kind, draft) {
  clearTimeout(previewTimer); stop(); song.pause();
  const title = {publish: "מפרסם באינסטגרם", ask: "העורך מתכנן מחדש"}[kind] || "מכין את הריל";
  $("sheet").innerHTML = `<h2>${title}</h2><progress id="bar" max="100"></progress>
    <p class="hint" id="barText">אפשר לסגור את המסך. תגיע הודעה בצ'אט כשזה מוכן.</p>`;
  if (!$("sheet").open) $("sheet").showModal();
  for (;;) {
    await new Promise(r => setTimeout(r, 2000));
    let s;
    try { s = await call("status"); } catch (e) { if (e.key === "offline" || e.key === "server") continue; return fail(e); }
    if (s.status === "published") {
      $("sheet").innerHTML = `<h2>הריל פורסם</h2><div class="acts">${s.link ? `<button class="go" data-link="${esc(s.link)}">פתח באינסטגרם</button>` : ""}<button data-act="leave">סגור</button></div>`;
      return;
    }
    if (["queued", "working", "publishing"].includes(s.status)) {
      const bar = $("bar");
      if (bar && s.percent) bar.value = s.percent;
      continue;
    }
    await open();
    if (!D) return;
    if (kind === "publish") ask("הפרסום לא הצליח", "<p>הפרטים בצ'אט. הטיוטה נשארה כאן.</p>", [BACK]);
    else if (kind === "open") $("sheet").close();
    else if (s.draft !== draft) ask(`טיוטה ${D.number} מוכנה`, "<p>כל השינויים נכנסו. היא מחכה גם בצ'אט.</p>", [["watch", "צפה"], ["close", "המשך לערוך"]]);
    else if (kind === "ask" && s.status === "review") ask("יש תכנון חדש", "<p>בדוק את השוטים ולחץ \"צור ריל\".</p>", [BACK]);
    else ask("העדכון לא הצליח", "<p>הפרטים בצ'אט. הריל נשאר כמו שהיה.</p>", [BACK]);
    return;
  }
}
async function send() {
  const old = D.draft, wanted = body(), kind = E.ask.trim() ? "ask" : "video";
  $("sheet").querySelectorAll("button").forEach(b => { b.disabled = true; });
  try {
    const r = await call("apply", wanted);
    try { localStorage.removeItem(store); } catch {}
    tg?.disableClosingConfirmation?.();
    if (r.render) return follow(kind, old);
    take(r); $("sheet").close(); toast("נשמר");
  } catch (e) { fail(e); }
}
async function publish(when) {
  try {
    const r = await call("publish", {version: D.version, ...(when ? {when} : {})});
    if (!when) return follow("publish", D.draft);
    D.status = r.status; D.scheduled = r.scheduled;
    $("sheet").close(); render(); toast("תוזמן ל" + r.scheduled);
  } catch (e) { fail(e); }
}

/* ------------------------------------------------------------------ what the owner does */
const ACT = {
  close: () => $("sheet").close(), reload: () => { try { localStorage.removeItem(store); } catch {} location.reload(); },
  leave: () => tg?.close?.(), send, watch: () => { $("sheet").close(); seek(0); start(); },
  now: () => publish(), later: () => $("when").value ? publish($("when").value) : toast("בחר תאריך ושעה"),
  remove: async () => {
    $("sheet").querySelectorAll("button").forEach(b => { b.disabled = true; });
    try {
      await call("delete", {version: D.version});
      try { localStorage.removeItem(store); } catch {}
      tg?.disableClosingConfirmation?.();
      stop(); song.pause();
      fail({key: "gone", message: "הריל נמחק."});
    } catch (e) { fail(e); }
  },
  unschedule: async () => {
    try { const r = await call("unschedule"); D.status = r.status; D.scheduled = ""; $("sheet").close(); render(); toast("התזמון בוטל"); } catch (e) { fail(e); }
  },
};
document.addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b || b.disabled) return;
  const d = b.dataset, two = s => s.split(",");
  if (d.act) ACT[d.act]();
  else if (d.link) tg?.openLink ? tg.openLink(d.link) : window.open(d.link);
  else if (d.tab) { tab = d.tab; $("panel").scrollTop = 0; if (tab === "music") getReady(); render(); }
  else if (d.pick) {
    const o = layout().find(o => o.s.id === +d.pick);
    picked = picked === +d.pick ? null : +d.pick; stop(); render(); seek(o.a + .01);
  } else if (d.move) {
    const [i, by] = two(d.move).map(Number), s = E.shots[i];
    change(() => { E.shots.splice(i, 1); E.shots.splice(i + by, 0, s); });
    seek(layout().find(o => o.s === s).a + .01);
  } else if (d.remove) change(() => { const [s] = E.shots.splice(+d.remove, 1); if (E.cover?.id === s.id) E.cover = null; });
  else if (d.trim) {
    const [i, edge, by] = two(d.trim), s = E.shots[+i], r = room(+i);
    stop();
    change(() => {
      if (edge === "start") s.start = Math.max(r.lo, Math.min(s.end - D.limits.shot, s.start + +by));
      else s.end = Math.min(r.hi, Math.max(s.start + D.limits.shot, s.end + +by));
      s[edge] = Math.round(1000 * s[edge]) / 1000;
    });
    const o = layout()[+i];
    seek(edge === "start" ? o.a + .01 : o.a + moving(s) - .05);      // the frame that is now the edge
  } else if (d.go) { stop(); seek(+d.go + .02); }
  else if (d.clear) change(() => { E.lines[d.clear] = ""; });
  else if (d.track !== undefined) change(() => { const b = B.music; E.music.choice = d.track; E.music.start = d.track === b.choice ? b.start : 0; getReady(); });
  else if (d.hear) { if (hearing === d.hear) { song.pause(); music(); } else hear(d.hear, d.hear === E.music.choice && E.music.start !== "loudest" ? E.music.start : 0); }
  else if (d.listen !== undefined) { if (hearing === E.music.choice) { song.pause(); music(); } else hear(E.music.choice, songAt()); }
  else if (d.jump) {
    const c = E.music.choice, to = Math.max(0, Math.min((lengths[c] || 3600) - 1, songAt() + +d.jump));
    if (song.dataset.name === c && song.readyState) { song.currentTime = to; songTime(); } else hear(c, to);
  } else if (d.fromHere !== undefined) { const at = Math.floor(songAt()); change(() => { E.music.start = at; }); toast(`השיר יתחיל ב־${clock(at)}`); }
  else if (d.loudest !== undefined) change(() => { E.music.start = "loudest"; });
  else if (d.beat !== undefined) change(() => { E.music.beat = !E.music.beat; });
  else if (d.cover) { const [id, off] = two(d.cover).map(Number), o = layout().find(o => o.s.id === id); change(() => { E.cover = {id, off}; }); stop(); seek(o.a + off); }
  else if (d.here !== undefined) { const o = at(t); change(() => { E.cover = {id: o.s.id, off: Math.round(100 * (t - o.a)) / 100}; }); toast("זו תמונת השער"); }
  else if (d.delete !== undefined) {
    stop();
    ask("למחוק את הריל?", (D.scheduled ? `<p>הוא מתוזמן ל${esc(D.scheduled)}, והפרסום יתבטל.</p>` : "")
      + (D.status === "review" && D.draft ? "<p>גם הטיוטה הקודמת שלו תימחק, לא רק התכנון החדש.</p>" : "")
      + "<p>אי אפשר לשחזר אחרי מחיקה.</p>", [["remove", "כן, למחוק"], BACK]);
  }
  else if (b.id === "undo") { E = past.pop(); keep(); t = Math.min(t, total() - .05); render(); place(); }
  else if (b.id === "play") playing ? stop() : start();
  else if (b.id === "apply") {
    const c = changes(), review = D.status === "review", video = review || c.some(x => x.video);
    ask(review ? "ליצור את הריל?" : video ? "לעדכן את הריל?" : "לשמור?",
      (c.length ? `<ul>${c.map(x => `<li>${esc(x.text)}</li>`).join("")}</ul>` : "<p>בלי שינויים, לפי התכנון.</p>")
      + (D.scheduled && video ? "<p>התזמון יתבטל, ותוכל לתזמן שוב אחרי העדכון.</p>" : "")
      + (video ? `<p class="hint">זה לוקח כמה דקות.</p>` : ""),
      [["send", review ? "צור ריל" : video ? "עדכן" : "שמור"], ["close", "המשך לערוך"]]);
  } else if (b.id === "publish") {
    if (changes().length) ask("יש שינויים שעוד לא בריל", "<p>קודם מעדכנים, ואז מפרסמים.</p>", [BACK]);
    else ask("לפרסם באינסטגרם?", `<p class="text" dir="auto">${esc(E.caption || "בלי טקסט")}</p>
      <label for="when">או בזמן אחר<small>${D.scheduled ? "מתוזמן ל" + esc(D.scheduled) : "שעון ישראל"}</small></label><input type="datetime-local" id="when">
      <div class="acts"><button data-act="later">תזמן</button>${D.scheduled ? `<button data-act="unschedule">בטל תזמון</button>` : ""}</div>`,
      [["now", "פרסם עכשיו"], BACK]);
  }
});
const field = e => e.target.matches("#panel input[type=text], #panel textarea");
document.addEventListener("focusin", e => {
  if (!D) return;
  before = copy(E);
  if (!field(e)) return;
  document.body.classList.add("typing");
  if (e.target.dataset.at) { stop(); seek(+e.target.dataset.at + .02); }
  setTimeout(() => e.target.scrollIntoView({block: "nearest"}), 300);
});
document.addEventListener("focusout", e => { if (D && field(e)) setTimeout(() => {
  if (!document.activeElement?.matches("#panel input[type=text], #panel textarea")) { document.body.classList.remove("typing"); paint(); } }, 50); });
document.addEventListener("input", e => {
  const x = e.target, d = x.dataset;
  if (!D || !x.closest("#panel")) return;
  if (before) { past.push(before); before = null; }
  if (d.line !== undefined) { if (x.value.trim() === D.lines[d.line].text) delete E.lines[d.line]; else E.lines[d.line] = x.value; }
  else if (x.id === "hookText") { E.hook = x.value; if (t > 1) seek(0); }
  else if (x.id === "post") { E.caption = x.value; $("count").textContent = count(); }
  else if (x.id === "ask") E.ask = x.value;
  else if (x.id === "volume") { E.music.volume = +x.value / 100; $("volumeNow").textContent = x.value + "%"; }
  else if (x.id === "from") { E.music.start = +x.value; $("fromNow").textContent = clock(+x.value); }
  keep(); bars(); paint();
});
document.addEventListener("change", e => {
  before = D ? copy(E) : null;
  if (e.target.id === "from") hear(E.music.choice, E.music.start);      // let go of the slider: this is the part
});
document.addEventListener("keydown", e => { if (e.key === "Enter" && e.target.matches("#panel input[type=text]")) e.target.blur(); });
function scrub(e) {
  for (const o of layout()) {
    const b = $("strip").querySelectorAll("span")[E.shots.indexOf(o.s)], r = b.getBoundingClientRect();
    if (e.clientX <= r.right + 2) return seek(o.a + len(o.s) * Math.max(0, Math.min(.999, (e.clientX - r.left) / r.width)));
  }
  seek(shotsLength() - .05);
}
$("strip").addEventListener("pointerdown", e => { stop(); $("strip").setPointerCapture(e.pointerId); scrub(e); });
$("strip").addEventListener("pointermove", e => { if (e.buttons) scrub(e); });
$("sheet").addEventListener("cancel", e => { if ($("bar")) e.preventDefault(); });
video.addEventListener("error", () => { if (D?.proxy && video.getAttribute("src")) toast("התצוגה לא נטענה. אפשר לערוך כרגיל."); });
video.addEventListener("loadedmetadata", () => { if (D) place(); });
window.addEventListener("resize", () => { if (D) paint(); });

/* ------------------------------------------------------------------ opening */
function take(data) {
  D = data;
  E = {shots: D.shots.map(({id, start, end}) => ({id, start, end})), lines: {}, hook: D.hook,
    music: {choice: D.music.choice, volume: D.music.volume, start: D.music.start, beat: D.music.beat}, cover: null, caption: D.caption, ask: ""};
  D.length = total();
  if (D.cover !== null) { const o = at(D.cover); E.cover = {id: o.s.id, off: Math.round(100 * (D.cover - o.a)) / 100}; }
  B = copy(E); past = []; picked = null; before = null;
  t = Math.min(t, total() - .05);
  try {
    const kept = JSON.parse(localStorage.getItem(store) || "null");
    if (kept?.version === D.version) { E = {...E, ...kept.E}; keep(); toast("השינויים שלא עדכנת עדיין כאן"); }
    else localStorage.removeItem(store);
  } catch {}
  document.querySelector("main").hidden = false; $("wait").hidden = true;
  playIcon(); render(); load(); watchPreview();
}
async function open() {
  try {
    const data = await call("open");
    if (!data.shots) { if (!$("sheet").open) return follow(data.status === "publishing" ? "publish" : "open", data.draft); return; }
    take(data);
  } catch (e) { fail(e); }
}
tg?.ready?.(); tg?.expand?.();
try { tg?.setHeaderColor?.("#111210"); tg?.setBackgroundColor?.("#111210"); tg?.disableVerticalSwipes?.(); } catch {}
if (!tg?.initData || !job) fail({key: "auth", message: "פותחים את המסך הזה מהכפתור \"פתח עריכה\" בבוט."});
else open();

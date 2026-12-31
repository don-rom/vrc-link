'use strict';
const $ = id => document.getElementById(id);
const RUNGS = [1080, 720, 480, 360];

// Вибір людини. Його змінюють лише її дії, а не особливості окремого відео.
const prefs = { qualities: [1080], lang: '', voice: '', auto: false };
try { Object.assign(prefs, JSON.parse(localStorage.getItem('options'))); } catch { /* пошкоджені налаштування */ }
const remember = () => localStorage.setItem('options', JSON.stringify(prefs));

async function api(path, data) {
  const r = await fetch(path, data && {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
  }).catch(() => { throw new Error('Програма не відповідає. Перевірте, чи вона запущена.'); });
  const body = await r.json();
  if (!r.ok) throw new Error(body.error);
  return body;
}

function say(text, bad, where = 'message') {
  $(where).textContent = text;
  $(where).className = bad ? 'bad' : '';
  if (bad && text.includes('cookies')) $('cookies').open = true; // там кнопка та пояснення
}

const time = s => {
  if (!s) return '';
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, p = n => String(n).padStart(2, '0');
  return h ? `${h}:${p(m)}:${p(s % 60)}` : `${m}:${p(s % 60)}`;
};
const size = b => b > 1e9 ? `${(b / 1024 ** 3).toFixed(1)} ГБ` : `${Math.max(1, Math.round(b / 1024 ** 2))} МБ`;
const left = s => s > 90 ? `ще ${Math.round(s / 60)} хв` : `ще ${s} с`;

const plural = new Intl.PluralRules('uk');
const count = n => `${n} ${{ one: 'серія', few: 'серії', many: 'серій' }[plural.select(n)]}`;

const languages = new Intl.DisplayNames(['uk'], { type: 'language' });
function language(track) {
  let name = track.name;
  try {
    const known = languages.of(track.lang);
    if (known !== track.lang) name = known[0].toUpperCase() + known.slice(1);
  } catch { /* мова невідома або її код нестандартний */ }
  return name + (track.auto ? ' (автоматичні)' : '') + (track.note ? ` · ${track.note}` : '');
}
// Файли називають мову трьома літерами (ukr), а сайти двома (uk).
const short = lang => { try { return Intl.getCanonicalLocales(lang)[0]; } catch { return lang; } };
const inLanguage = (tracks, lang) => lang ? tracks.find(t => short(t.lang) === short(lang)) : null;
const pickSubs = data => data.preset ?? inLanguage(data.subtitles, prefs.lang)?.key ?? '';
const pickVoice = data => (inLanguage(data.voices, prefs.voice) || data.voices.find(v => v.main))?.key ?? '';

// ---------- форма ----------

let series = null;   // сторінка аніме, показана у формі
let part = null;     // вибрана серія
let picked = null;   // файл з ПК, вибраний на сторінці
let info = null;     // відомості про посилання, показане у формі
let infoUrl = '';    // якій адресі вони належать
let source = '';     // та сама адреса для програми; для вибраного файлу це адреса його копії
let pending = null;  // перевірка, що триває
let latest = null;   // id відео, про яке йдеться в повідомленні під кнопкою

for (const q of RUNGS) {
  const label = document.createElement('label');
  label.innerHTML = `<input type="checkbox" value="${q}"><span>${q}p</span>`;
  $('qualities').append(label);
}
const boxes = () => [...$('qualities').querySelectorAll('input')];
const chosen = () => boxes().filter(b => b.checked && !b.disabled).map(b => +b.value);

function describe() {
  const n = chosen().length;
  $('qhint').textContent = info?.audio_only ? 'Це музика: замість відео буде обкладинка.'
    : n > 1 ? `Мультиякість: ${n} варіанти в одному посиланні. Готується довше.`
    : n === 1 ? 'Одна якість готується найшвидше. Для мультиякості виберіть кілька.'
    : 'Виберіть хоча б одну якість.';
  $('shint').textContent = !info ? "Список з'явиться після перевірки."
    : info.audio_only ? 'До музики субтитри не додаються.'
    : !info.subtitles.length && !$('subs').value ? 'Своїх субтитрів у цього відео немає, але можна додати файл.'
    : $('subs').value ? 'Субтитри будуть вшиті в картинку, це потребує перекодування.'
    : 'Субтитри вшиваються в картинку.';
}

function showInfo(data) {
  info = data;
  $('found').hidden = !data && !part;
  if (!data && part) { // місце під відомості тримаємо, щоб сторінка не стрибала
    $('title').textContent = `Серія ${part.label}`;
    $('about').textContent = '';
    $('thumb').hidden = false;
    $('thumb').removeAttribute('src');
  }
  boxes().forEach((b, i) => {
    b.checked = prefs.qualities.includes(+b.value);
    // Зайві ті якості, для яких вистачає й нижчої сусідньої. Так само вирішує програма (pick_rungs).
    b.disabled = !!data && (data.audio_only || !!data.max && data.max <= (RUNGS[i + 1] || 0) * 1.05);
  });
  // Відео нижчої якості, ніж вибрано: беремо найкраще, що є, але вибір людини не чіпаємо.
  if (data && !data.audio_only && !chosen().length) {
    const best = boxes().find(b => !b.disabled) || boxes().at(-1);
    best.disabled = false;
    best.checked = true;
  }
  const subs = $('subs');
  subs.replaceChildren(new Option('Без субтитрів', ''));
  subs.disabled = $('ownsubs').disabled = !data || data.audio_only;
  $('sound').hidden = !data?.voices.length;
  $('track').replaceChildren(...(data?.voices ?? []).map(v => new Option(language(v), v.key)));
  if (data) {
    $('title').textContent = data.title;
    $('about').textContent = [data.site, time(data.duration), data.max && `до ${data.max}p`].filter(Boolean).join(' · ');
    $('thumb').hidden = !data.thumbnail;
    if (data.thumbnail) $('thumb').src = data.thumbnail;
    for (const s of data.subtitles) subs.add(new Option(language(s), s.key));
    subs.value = pickSubs(data);
    $('track').value = pickVoice(data);
  }
  describe();
}

function showSeries(data, from) {
  series = data && { ...data, from };
  part = null;
  $('series').hidden = !data;
  if (!data) return;
  const link = (name, href) =>
    Object.assign(document.createElement('a'), { textContent: name, href, target: '_blank', rel: 'noreferrer' });
  $('poster').hidden = !data.poster;
  if (data.poster) $('poster').src = data.poster;
  $('name').textContent = data.title;
  $('original').textContent = data.original || '';
  $('credit').replaceChildren('Серії: ', link('Mikai', data.page),
    ...data.official ? [' · Офіційно: ', link(data.official.name, data.official.link)] : []);
  $('choice').hidden = !!data.problem;
  if (data.problem) return;
  const has = (r, url) => r.episodes.some(e => e.url === url);
  // Продовжуємо там, де зупинилися: озвучення останньої підготовленої серії.
  const last = config.items?.find(i => data.releases.some(r => has(r, i.url)))?.url;
  $('voice').replaceChildren(...data.releases.map((r, i) =>
    new Option(`${r.subtitles ? 'Субтитри: ' : ''}${r.name} · ${count(r.episodes.length)}`, i)));
  $('voice').value = Math.max(0, data.releases.findIndex(r => has(r, last)));
  showParts(last);
}

function showParts(last) {
  const { episodes } = series.releases[$('voice').value];
  $('parts').replaceChildren(...episodes.map(e => {
    const label = document.createElement('label');
    label.innerHTML = '<input type="radio" name="part"><span></span>';
    label.firstChild.value = e.url;
    label.lastChild.textContent = e.label;
    return label;
  }));
  markReady();
  $('parts').scrollTop = last ? $('parts').children[episodes.findIndex(e => e.url === last)]?.offsetTop - 2 : 0;
  if (episodes.length === 1) choose(episodes[0].url);
}

function choose(url) {
  part = series.releases[$('voice').value].episodes.find(e => e.url === url);
  for (const box of $('parts').querySelectorAll('input')) box.checked = box.value === url;
}

function markReady() {
  const ready = new Set(config.items?.filter(i => i.state === 'ready').map(i => i.url));
  for (const box of $('parts').querySelectorAll('input')) {
    box.parentElement.classList.toggle('done', ready.has(box.value));
    box.parentElement.title = ready.has(box.value) ? 'Уже готова' : '';
  }
}

// Повертає true, коли у формі відомості саме про введене посилання або вибрану серію.
function check() {
  const typed = $('url').value.trim();
  if (series && series.from !== typed) showSeries(null);
  if (picked && picked.name !== typed) forgetFile();
  const url = picked?.key || part?.url || typed;
  if (info && infoUrl === url) return Promise.resolve(true);
  if (pending?.url === url) return pending.promise;
  if (series && !part) {
    pending = null;
    say(series.problem || 'Виберіть серію.', !!series.problem);
    return Promise.resolve(false);
  }
  pending = latest = null;
  showInfo(null);
  if (!url) { say(''); return Promise.resolve(false); }
  say(picked ? 'Читаю файл…' : 'Перевіряю посилання…');
  pending = { url };
  return pending.promise = ask(pending, picked);
}

async function ask(mine, file) {
  try {
    if (file) file.url = await send(file.file, part => say(`Читаю файл… ${part}%`), file.stop.signal);
    const address = file?.url || mine.url;
    const data = await api('/api/info', { url: address });
    if (pending !== mine) return false; // тим часом вставили інше посилання
    pending = null;
    if (data.series) { // сторінка аніме: далі людина вибирає серію, а єдину вибираємо самі
      showSeries(data.series, mine.url);
      return check();
    }
    infoUrl = mine.url;
    source = address;
    showInfo(data);
    say('');
    return true;
  } catch (e) {
    if (pending === mine) { pending = null; say(e.message, true); }
    return false;
  }
}

// ---------- файли з ПК ----------

const SUBTITLES = ['.srt', '.ass', '.ssa', '.vtt', '.sub', '.smi'];
const isSubs = file => SUBTITLES.some(end => file.name.toLowerCase().endsWith(end));
let serial = 0;

// Браузер не каже, де файл лежить на диску, тому передаємо програмі вміст. Повертає адресу цієї копії.
async function send(file, progress = () => {}, signal) {
  const { url } = await api('/api/files', { name: file.name, size: file.size });
  try {
    await new Promise((done, fail) => {
      signal?.throwIfAborted();
      const x = new XMLHttpRequest(); // fetch не каже, скільки вже передано
      signal?.addEventListener('abort', () => x.abort());
      x.open('PUT', url.replace('upload:', '/api/files/'));
      x.responseType = 'json';
      x.upload.onprogress = e => progress(Math.floor(e.loaded / e.total * 100));
      x.onload = () => x.status === 200 ? done() : fail(new Error(x.response?.error || 'Не вдалося передати файл.'));
      x.onerror = () => fail(new Error('Не вдалося прочитати файл. Додати можна лише файли, а не теки.'));
      x.onabort = () => fail(signal.reason);
      x.send(file);
    });
    return url;
  } catch (e) {
    drop(url);
    throw e;
  }
}

// Копія більше не потрібна сторінці. Якщо з неї готується відео, програма прибере її пізніше сама.
function drop(url) { api('/api/files/remove', { url }).catch(() => {}); }

function forgetFile() {
  picked.stop.abort();
  if (picked.url) drop(picked.url);
  picked = null;
}

async function take(files) {
  const subs = files.filter(isSubs), films = files.filter(f => !isSubs(f));
  if (films.length > 1) return takeMany(films, subs);
  if (films.length) {
    clearTimeout(typing);
    if (picked) forgetFile();
    $('url').value = films[0].name;
    picked = { file: films[0], key: `файл ${++serial}`, name: $('url').value.trim(), stop: new AbortController() };
  }
  if (subs.length && !await addSubs(subs[0])) return;
  if (films.length && await check() && prefs.auto) prepare();
}

// Повертає true, коли субтитри додано до відео у формі.
async function addSubs(file) {
  if (!$('url').value.trim()) return say('Спершу додайте відео, а потім субтитри до нього.', true);
  if (!await check()) return false;
  if (info.audio_only) return say('До музики субтитри не додаються.', true);
  const film = info;
  try {
    const url = await send(file);
    if (info !== film) { drop(url); return false; } // тим часом вибрали інше відео
    $('subs').add(new Option(file.name, url));
    $('subs').value = url;
    describe();
    return true;
  } catch (e) {
    return say(e.message, true);
  }
}

// Кілька файлів одразу ставимо в чергу з останнім вибором якості та мови. Субтитри шукаємо за назвою.
async function takeMany(films, subs) {
  const { qualities } = prefs, bad = [];
  if (!qualities.length) return say('Виберіть хоча б одну якість.', true);
  let reason = '';
  for (const [i, film] of films.entries()) {
    const step = `Додаю файл ${i + 1} з ${films.length}…`, copies = [];
    const copy = async file => { copies.push(await send(file, part => say(`${step} ${part}%`))); return copies.at(-1); };
    say(step);
    try {
      const url = await copy(film), data = await api('/api/info', { url });
      const own = !data.audio_only && subs.find(s => s.name.startsWith(film.name.replace(/\.[^.]*$/, '')));
      const subtitles = own ? await copy(own) : pickSubs(data) || null;
      await api('/api/jobs', { url, qualities, subtitles, voice: pickVoice(data) || null });
    } catch (e) {
      bad.push(film.name);
      reason = e.message;
    }
    copies.forEach(drop);
    await refresh();
  }
  if (bad.length) say(`Не вдалося додати: ${several(bad)}. ${reason}`, true);
  else say("Усі файли додано. Посилання з'являться нижче.");
}

async function started(item) {
  say(item.state === 'ready' ? 'Це посилання вже готове, воно нижче.' : 'Готую. Посилання можна буде скопіювати нижче.');
  latest = item.state === 'ready' ? null : item.id;
  await refresh();
}

async function prepare() {
  $('submit').disabled = true;
  try {
    if (!await check()) return;
    const item = await api('/api/jobs', {
      url: source, qualities: info.audio_only ? [720] : chosen(), subtitles: $('subs').value || null,
      voice: $('track').value || null,
    });
    if (picked) { // копія піде на підготовку, тож форма вільна для наступного файлу
      forgetFile();
      $('url').value = '';
      showInfo(null);
    }
    await started(item);
  } catch (e) {
    say(e.message, true);
  } finally {
    $('submit').disabled = false;
  }
}

let typing;
$('url').addEventListener('input', () => {
  clearTimeout(typing);
  typing = setTimeout(async () => {
    const text = $('url').value.trim();
    if ((!text || /[^\s/]+\.[^\s]+/.test(text)) && await check() && prefs.auto) prepare();
  }, 400);
});
$('voice').addEventListener('change', () => {
  part = null;
  showInfo(null);
  showParts();
  check();
});
$('parts').addEventListener('change', e => {
  choose(e.target.value);
  clearTimeout(typing);
  typing = setTimeout(async () => { if (await check() && prefs.auto) prepare(); }, 300); // стрілками серії гортають швидко
});
$('paste').addEventListener('click', async () => {
  try {
    $('url').value = (await navigator.clipboard.readText()).trim();
    $('url').dispatchEvent(new Event('input'));
  } catch {
    $('url').focus();
    say('Браузер не дав прочитати буфер. Натисніть Ctrl+V у полі.');
  }
});
$('form').addEventListener('submit', e => { e.preventDefault(); clearTimeout(typing); prepare(); });
$('qualities').addEventListener('change', () => {
  prefs.qualities = boxes().filter(b => b.checked).map(b => +b.value);
  remember();
  describe();
});
$('subs').addEventListener('change', () => {
  prefs.lang = info.subtitles.find(s => s.key === $('subs').value)?.lang || '';
  remember();
  describe();
});
$('track').addEventListener('change', () => {
  prefs.voice = info.voices.find(v => v.key === $('track').value).lang;
  remember();
});

function browse(accept, multiple) {
  Object.assign($('file'), { accept, multiple });
  $('file').click();
}
$('browse').addEventListener('click', () => browse('', true));
$('ownsubs').addEventListener('click', () => browse(SUBTITLES.join(), false));
$('file').addEventListener('change', () => {
  const files = [...$('file').files];
  $('file').value = ''; // щоб той самий файл можна було вибрати ще раз
  take(files);
});

const hasFiles = e => e.dataTransfer.types.includes('Files');
addEventListener('dragover', e => {
  if (!hasFiles(e)) return;
  e.preventDefault(); // інакше браузер відкриє файл замість сторінки
  document.body.classList.add('drop');
});
addEventListener('dragleave', e => { if (!e.relatedTarget) document.body.classList.remove('drop'); });
addEventListener('drop', e => {
  document.body.classList.remove('drop');
  if (!hasFiles(e)) return;
  e.preventDefault();
  take([...e.dataTransfer.files]);
});
addEventListener('paste', e => {
  const files = [...e.clipboardData.files];
  // Файловий менеджер кладе в буфер і шлях. Для поля він кращий: файл не доведеться копіювати.
  if (!files.length || files.length === 1 && e.target === $('url') && e.clipboardData.getData('text')) return;
  e.preventDefault();
  take(files);
});
$('auto').checked = prefs.auto;
$('auto').addEventListener('change', () => { prefs.auto = $('auto').checked; remember(); });

// ---------- cookies ----------

const several = list => list.length > 3 ? `${list.slice(0, 3).join(', ')} та ще ${list.length - 3}` : list.join(', ');

function showCookies({ sites, always }) {
  $('cstate').textContent = sites.length ? `Додано: ${several(sites.map(s => s.site))}` : '';
  $('calways').checked = always;
  $('cclear').hidden = sites.length < 2;
  $('csites').replaceChildren(...sites.map(({ site, expired }) => {
    const li = document.createElement('li');
    li.append(site + (expired ? ' (вхід недійсний, потрібні нові cookies)' : ''), button('Видалити', true, () => forget(site)));
    return li;
  }));
}

async function forget(site) {
  try {
    showCookies(await api('/api/cookies/remove', { site }));
    say(site ? `Cookies для ${site} видалено.` : 'Усі cookies видалено.', false, 'cmessage');
  } catch (e) { say(e.message, true, 'cmessage'); }
}
$('cclear').addEventListener('click', () => forget(null));

// texts: тексти або обіцянки текстів; note: що сказати людині після успіху
async function addCookies(texts, note = '') {
  const added = new Set();
  let state;
  try {
    for (const text of texts) {
      state = await api('/api/cookies', { text: await text });
      state.added.forEach(site => added.add(site));
      showCookies(state);
    }
    const dead = state.sites.filter(s => s.expired && added.has(s.site)).map(s => s.site);
    if (dead.length) say(`Вхід у цих cookies недійсний: ${several(dead)}. Збережіть їх ще раз.`, true, 'cmessage');
    else say(`Додано cookies: ${several([...added])}.${note}`, false, 'cmessage');
    if (!info && $('url').value.trim()) check(); // можливо, тепер посилання відкриється
  } catch (e) {
    say(e.message, true, 'cmessage');
  }
}

$('cadd').addEventListener('click', () => $('cfile').click());
$('cfile').addEventListener('change', () => {
  const files = [...$('cfile').files], big = files.find(f => f.size > 3e6);
  $('cfile').value = ''; // щоб той самий файл можна було вибрати ще раз
  if (big) say(`Файл ${big.name} завеликий для cookies.`, true, 'cmessage');
  else if (files.length) addCookies(files.map(f => f.text()));
});
$('cpaste').addEventListener('click', async () => {
  let text;
  try { text = await navigator.clipboard.readText(); }
  catch { return say('Браузер не дав прочитати буфер. Збережіть cookies у файл і додайте його.', true, 'cmessage'); }
  addCookies([text], ' Вони лишилися в історії буфера, очистьте її.');
});
$('calways').addEventListener('change', async () => {
  try { showCookies(await api('/api/cookies/always', { on: $('calways').checked })); }
  catch (e) { say(e.message, true, 'cmessage'); }
});

// ---------- список ----------

let config = {};
const cards = new Map();
// Друзям підходить лише адреса сервера, а вона працює, коли там уже є що дивитися.
const base = item => item.friends.length ? config.public : config.lan || config.local;

function reach(item) {
  if (!config.public) return '';
  if (item.online) return 'Працює для друзів через інтернет.';
  const early = item.friends.length > 0;
  const state = item.upload !== null ? `${early ? 'Решту вивантажую' : 'Вивантажую для друзів'}: ${item.upload}%.`
    : config.trouble || (early ? 'Решта чекає на вивантаження.' : 'Чекає на вивантаження для друзів.');
  return early ? `Друзі вже можуть дивитися. ${state} Не вимикайте ПК і не перемотуйте далеко вперед.`
    : `${state} Поки що посилання працює лише ${config.lan ? 'у домашній мережі' : 'на цьому ПК'}.`;
}

function links(item) {
  const all = item.renditions.map(r => r.q), here = item.friends.length ? item.friends : all;
  const list = here.map(q => [`${q}p`, `${base(item)}/v/${item.id}/${q}/index.m3u8`]);
  if (list.length > 1 && list.length === all.length) {
    list.unshift(['Усі якості (VRChat візьме найвищу)', `${base(item)}/v/${item.id}/master.m3u8`]);
  }
  return list;
}

function button(text, quiet, action) {
  const b = document.createElement('button');
  b.type = 'button';
  b.textContent = text;
  if (quiet) b.className = 'quiet';
  b.addEventListener('click', () => action(b));
  return b;
}

function card(item) {
  const li = document.createElement('li');
  const el = (tag, cls, text) => {
    const x = document.createElement(tag);
    if (cls) x.className = cls;
    if (text) x.textContent = text;
    return x;
  };
  const remove = async b => {
    b.disabled = true;
    try { await api('/api/remove', { id: item.id }); await refresh(); }
    catch (e) { say(e.message, true); b.disabled = false; }
  };
  const head = el('div', 'head');
  if (item.cover) {
    const img = el('img', 'cover');
    img.alt = '';
    img.src = `/v/${item.id}/cover.jpg`;
    head.append(img);
  }
  head.append(el('div', 'name', item.title));
  li.append(head);
  const actions = el('div', 'actions');

  if (item.state === 'ready') {
    const all = links(item), row = el('div', 'link'), input = el('input');
    input.type = 'text';
    input.readOnly = true;
    input.value = all[0][1];
    input.setAttribute('aria-label', 'Посилання для VRChat');
    input.addEventListener('focus', () => input.select());
    row.append(input, button('Скопіювати', false, async b => {
      try { await navigator.clipboard.writeText(input.value); b.textContent = 'Скопійовано'; }
      catch { input.focus(); b.textContent = 'Натисніть Ctrl+C'; }
      setTimeout(() => { b.textContent = 'Скопіювати'; }, 1500);
    }));
    if (all.length > 1) {
      const pick = el('select');
      pick.setAttribute('aria-label', 'Якість у посиланні');
      all.forEach(([name, url]) => pick.add(new Option(name, url)));
      pick.addEventListener('change', () => { input.value = pick.value; });
      actions.append(pick);
    }
    actions.append(button('Переглянути', true, () => play(input.value)));
    if (item.episode) actions.append(button('Наступна серія', true, async b => {
      b.disabled = true;
      b.textContent = 'Шукаю…';
      try { await started(await api('/api/next', { id: item.id })); }
      catch (e) { say(e.message, true); $('message').scrollIntoView({ block: 'nearest' }); }
      b.textContent = 'Наступна серія';
      b.disabled = false;
    }));
    // Готове відео випадково не видалити: потрібне друге натискання.
    actions.append(button('Видалити', true, b => {
      if (b.classList.contains('sure')) return remove(b);
      b.classList.add('sure');
      b.textContent = 'Точно видалити?';
      setTimeout(() => { b.classList.remove('sure'); b.textContent = 'Видалити'; }, 3000);
    }));
    actions.append(el('span', 'hint', [item.renditions.map(r => r.q + 'p').join(', '), time(item.duration),
      item.sub && 'із субтитрами', size(item.bytes)].filter(Boolean).join(' · ')));
    const where = el('p', 'hint');
    li.append(row, where);
    li.update = i => { where.textContent = reach(i); where.hidden = !where.textContent; };
    li.update(item);
  } else if (item.state === 'error') {
    li.append(el('p', 'bad', item.stage));
    actions.append(button('Спробувати ще раз', false, async b => {
      b.disabled = true;
      const { url, wanted: qualities, sub: subtitles, voice } = item;
      try { await api('/api/jobs', { url, qualities, subtitles, voice }); await refresh(); }
      catch (e) { say(e.message, true); }
      b.disabled = false;
    }), button('Прибрати', true, remove));
  } else {
    const bar = el('progress'), stage = el('span', 'hint');
    bar.max = 100;
    bar.setAttribute('aria-label', 'Підготовка');
    actions.append(button('Скасувати', true, remove), stage);
    li.append(bar);
    li.update = i => {
      if (i.progress === null) bar.removeAttribute('value');
      else bar.value = i.progress;
      stage.textContent = [i.stage, i.progress && `${i.progress}%`, i.eta && left(i.eta)].filter(Boolean).join(' · ');
    };
    li.update(item);
  }
  li.append(actions);
  return li;
}

function showLibrary(data) {
  config = data;
  data.items.forEach((item, i) => {
    // Картку перебудовуємо лише за зміни стану, щоб не збивати фокус і виділення.
    const sign = item.state + base(item) + item.friends;
    let li = cards.get(item.id);
    if (li?.sign === sign) li.update?.(item);
    else {
      const fresh = card(item);
      fresh.sign = sign;
      li?.replaceWith(fresh);
      cards.set(item.id, li = fresh);
    }
    if ($('list').children[i] !== li) $('list').insertBefore(li, $('list').children[i] || null);
  });
  markReady();
  const ids = new Set(data.items.map(i => i.id));
  for (const [id, li] of cards) if (!ids.has(id)) { li.remove(); cards.delete(id); }
  $('empty').hidden = data.items.length > 0;
  $('space').textContent = data.used ? `Зайнято ${size(data.used)} з ${size(data.limit)}` : '';
  $('reach').textContent = data.public
    ? 'Готові відео самі вивантажуються на ваш сервер. Щоб їх побачити, кожен у VRChat має увімкнути «Allow Untrusted URLs».'
    : data.lan
    ? 'Посилання працюють на цьому ПК та в домашній мережі. Друзям з інтернету вони поки недоступні.'
    : 'Локальний тест: посилання працюють лише у VRChat на цьому ПК. У VRChat увімкніть «Allow Untrusted URLs».';
}

// Повідомлення під кнопкою не має лишатися «Готую», коли все вже скінчилося.
function announce(items) {
  const item = latest && items.find(i => i.id === latest);
  if (item?.state === 'ready') say('Готово. Посилання нижче.');
  else if (item?.state === 'error') say(item.stage, true);
  else if (item || !latest) return;
  else say(''); // скасовано
  latest = null;
}

let timer, round = 0, offline = false;
async function refresh() {
  const mine = ++round; // новіший виклик скасовує старіший, інакше таймери множаться
  clearTimeout(timer);
  let delay = 5000;
  try {
    const data = await api('/api/library');
    if (mine !== round) return;
    if (offline || !config.local) showCookies(data.cookies);
    if (offline) { offline = false; say(''); }
    showLibrary(data);
    announce(data.items);
    const active = data.items.filter(i => i.state === 'queued' || i.state === 'working');
    if (active.length) delay = 700;
    const now = active.find(i => i.progress);
    document.title = active.length ? `${now ? now.progress + '%' : 'Готую'} · VRC Link` : 'VRC Link';
  } catch (e) {
    if (mine !== round) return;
    offline = true;
    say(e.message, true);
  }
  timer = setTimeout(refresh, delay);
}

// ---------- перегляд ----------

let hls = null;
function play(url) {
  const video = $('video');
  const src = new URL(url).pathname; // через цю ж сторінку, навіть якщо посилання для мережі
  $('player').showModal();
  if (window.Hls?.isSupported()) {
    hls = new Hls();
    hls.loadSource(src);
    hls.attachMedia(video);
  } else video.src = src;
  video.play().catch(() => {});
}
$('player').addEventListener('close', () => {
  hls?.destroy();
  hls = null;
  $('video').removeAttribute('src');
  $('video').load();
});

showInfo(null);
refresh();

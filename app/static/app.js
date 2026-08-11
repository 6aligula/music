const audio = document.querySelector('#audio');
const player = document.querySelector('#player');
const toggle = document.querySelector('#toggle');
const previous = document.querySelector('#previous');
const next = document.querySelector('#next');
const progress = document.querySelector('#progress');
const volume = document.querySelector('#volume');
const record = document.querySelector('#record');
const searchForm = document.querySelector('#search-form');
const searchSubmit = document.querySelector('#search-submit');
const searchStatus = document.querySelector('#search-status');
const searchResults = document.querySelector('#search-results');
const searchEmpty = document.querySelector('#search-empty');
const preview = document.querySelector('#preview');
const previewFrame = document.querySelector('#preview-frame');
let activeButton = null;
let tracks = [];
let trackButtons = [];
let activeIndex = -1;

const formatTime = seconds => Number.isFinite(seconds)
  ? `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, '0')}`
  : '0:00';

function switchView(name) {
  if (name !== 'search') stopPreview();
  document.querySelectorAll('.view').forEach(view => { view.hidden = view.id !== `${name}-view`; });
  document.querySelectorAll('.tab').forEach(tab => {
    const active = tab.dataset.view === name;
    tab.classList.toggle('active', active);
    tab.setAttribute('aria-selected', String(active));
  });
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

document.querySelectorAll('.tab').forEach(tab => {
  tab.addEventListener('click', () => switchView(tab.dataset.view));
});

function syncPlaying() {
  const playing = !audio.paused;
  toggle.textContent = playing ? 'Ⅱ' : '▶';
  toggle.setAttribute('aria-label', playing ? 'Pausar' : 'Reproducir');
  record.classList.toggle('spinning', playing);
  if (activeButton) activeButton.textContent = playing ? 'Ⅱ' : '▶';
  if ('mediaSession' in navigator) navigator.mediaSession.playbackState = playing ? 'playing' : 'paused';
}

function syncMediaMetadata(track) {
  if ('mediaSession' in navigator && 'MediaMetadata' in window) {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: track.title,
      artist: 'El Más Arrecho',
      album: 'Colección personal',
    });
  }
}

function playTrack(track, button, index) {
  if (activeButton === button) {
    audio.paused ? audio.play() : audio.pause();
    return;
  }
  if (activeButton) {
    activeButton.textContent = '▶';
    activeButton.closest('.track').classList.remove('active');
  }
  activeIndex = index;
  activeButton = button;
  button.closest('.track').classList.add('active');
  audio.src = track.url;
  document.querySelector('#now-title').textContent = track.title;
  syncMediaMetadata(track);
  player.hidden = false;
  audio.play();
}

function playRelative(offset) {
  if (!tracks.length) return;
  const target = activeIndex < 0
    ? (offset > 0 ? 0 : tracks.length - 1)
    : (activeIndex + offset + tracks.length) % tracks.length;
  playTrack(tracks[target], trackButtons[target], target);
}

async function loadTracks() {
  try {
    const response = await fetch('/api/tracks');
    if (!response.ok) throw new Error('No se pudo abrir la colección');
    const data = await response.json();
    const currentUrl = activeIndex >= 0 ? tracks[activeIndex]?.url : null;
    tracks = data.tracks;
    activeIndex = currentUrl ? tracks.findIndex(track => track.url === currentUrl) : -1;
    trackButtons = [];
    activeButton = null;
    document.querySelector('#count').textContent = data.count;
    document.querySelector('#empty').hidden = data.count !== 0;
    const list = document.querySelector('#tracks');
    list.replaceChildren();
    data.tracks.forEach((track, index) => {
      const row = document.createElement('li');
      row.className = 'track';
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = '▶';
      button.setAttribute('aria-label', `Reproducir ${track.title}`);
      button.addEventListener('click', () => playTrack(track, button, index));
      trackButtons.push(button);
      const title = document.createElement('span');
      title.className = 'track-title';
      title.textContent = `${String(index + 1).padStart(2, '0')} — ${track.title}`;
      const size = document.createElement('span');
      size.className = 'track-size';
      size.textContent = `${(track.bytes / 1048576).toFixed(1)} MB`;
      row.append(button, title, size);
      if (index === activeIndex) {
        activeButton = button;
        row.classList.add('active');
        button.textContent = audio.paused ? '▶' : 'Ⅱ';
      }
      row.addEventListener('dblclick', () => playTrack(track, button, index));
      list.append(row);
    });
  } catch (error) {
    document.querySelector('#empty').hidden = false;
    document.querySelector('#empty p').textContent = error.message;
  }
}

function showSearchStatus(kind, message) {
  searchStatus.hidden = false;
  searchStatus.dataset.kind = kind;
  searchStatus.textContent = message;
}

async function requestJson(url, options) {
  const response = await fetch(url, options);
  let payload = {};
  try { payload = await response.json(); } catch (_) { /* respuesta vacía */ }
  if (!response.ok) throw new Error(payload.error || 'No se pudo completar la solicitud');
  return payload;
}

const wait = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));

async function followImport(jobId, password, button) {
  for (let attempt = 0; attempt < 240; attempt += 1) {
    await wait(1500);
    const job = await requestJson(`/api/import/${encodeURIComponent(jobId)}`, {
      headers: { 'X-Import-Password': password },
    });
    if (job.status === 'done') return job;
    if (job.status === 'error') throw new Error(job.error || 'No se pudo importar la canción');
    button.textContent = 'Descargando…';
  }
  throw new Error('La descarga tardó demasiado. Inténtalo otra vez.');
}

function stopPreview() {
  if (previewFrame.src) previewFrame.src = '';
  preview.hidden = true;
}

function previewResult(result, row) {
  audio.pause();
  document.querySelectorAll('.search-result.active').forEach(item => item.classList.remove('active'));
  row.classList.add('active');
  document.querySelector('#preview-title').textContent = result.title;
  document.querySelector('#preview-channel').textContent = result.channel;
  previewFrame.src = `https://www.youtube-nocookie.com/embed/${encodeURIComponent(result.id)}?autoplay=1&playsinline=1`;
  preview.hidden = false;
  preview.scrollIntoView({ behavior: 'smooth', block: 'center' });
}

async function downloadResult(result, button) {
  const password = document.querySelector('#search-password').value;
  if (!password) {
    showSearchStatus('error', 'Escribe la contraseña para guardar la canción.');
    document.querySelector('#search-password').focus();
    return;
  }
  sessionStorage.setItem('ema-import-password', password);
  button.disabled = true;
  button.textContent = 'Preparando…';
  showSearchStatus('working', `Guardando “${result.title}” en MP3…`);
  try {
    const job = await requestJson('/api/import', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Import-Password': password,
      },
      body: JSON.stringify({ url: result.url }),
    });
    const finished = await followImport(job.id, password, button);
    showSearchStatus('done', `Guardada: ${finished.track.title}`);
    button.textContent = 'Guardada ✓';
    await loadTracks();
  } catch (error) {
    showSearchStatus('error', error.message);
    button.textContent = 'Guardar MP3';
    button.disabled = false;
  }
}

function renderSearchResults(results) {
  searchResults.replaceChildren();
  document.querySelector('#result-count').textContent = results.length;
  searchEmpty.hidden = results.length !== 0;
  searchEmpty.textContent = results.length ? '' : 'No encontramos nada. Prueba con artista y título.';
  results.forEach(result => {
    const row = document.createElement('li');
    row.className = 'search-result';
    const image = document.createElement('img');
    image.src = result.thumbnail;
    image.alt = '';
    image.loading = 'lazy';
    const copy = document.createElement('div');
    copy.className = 'result-copy';
    const title = document.createElement('strong');
    title.textContent = result.title;
    const meta = document.createElement('span');
    meta.textContent = `${result.channel} · ${formatTime(result.duration)}`;
    copy.append(title, meta);
    const actions = document.createElement('div');
    actions.className = 'result-actions';
    const listen = document.createElement('button');
    listen.type = 'button';
    listen.className = 'listen-result';
    listen.textContent = '▶ Escuchar';
    listen.addEventListener('click', () => previewResult(result, row));
    const download = document.createElement('button');
    download.type = 'button';
    download.className = 'download-result';
    download.textContent = 'Guardar MP3';
    download.addEventListener('click', () => downloadResult(result, download));
    actions.append(listen, download);
    row.append(image, copy, actions);
    searchResults.append(row);
  });
}

searchForm.addEventListener('submit', async event => {
  event.preventDefault();
  const query = document.querySelector('#search-query').value.trim();
  searchSubmit.disabled = true;
  showSearchStatus('working', `Buscando “${query}”…`);
  stopPreview();
  try {
    const payload = await requestJson(`/api/search?q=${encodeURIComponent(query)}`);
    renderSearchResults(payload.results);
    searchStatus.hidden = true;
  } catch (error) {
    renderSearchResults([]);
    showSearchStatus('error', error.message);
  } finally {
    searchSubmit.disabled = false;
  }
});

const savedPassword = sessionStorage.getItem('ema-import-password');
if (savedPassword) document.querySelector('#search-password').value = savedPassword;

if ('mediaSession' in navigator) {
  navigator.mediaSession.setActionHandler('previoustrack', () => playRelative(-1));
  navigator.mediaSession.setActionHandler('nexttrack', () => playRelative(1));
  // Safari en iPhone muestra estos dos botones como ±10 s aunque sea una playlist.
  // Los reutilizamos para que cambien de canción desde la pantalla bloqueada.
  navigator.mediaSession.setActionHandler('seekbackward', () => playRelative(-1));
  navigator.mediaSession.setActionHandler('seekforward', () => playRelative(1));
  navigator.mediaSession.setActionHandler('play', () => audio.play());
  navigator.mediaSession.setActionHandler('pause', () => audio.pause());
}

previous.addEventListener('click', () => playRelative(-1));
next.addEventListener('click', () => playRelative(1));
toggle.addEventListener('click', () => audio.paused ? audio.play() : audio.pause());
audio.addEventListener('ended', () => playRelative(1));
audio.addEventListener('play', syncPlaying);
audio.addEventListener('pause', syncPlaying);
audio.addEventListener('loadedmetadata', () => document.querySelector('#duration').textContent = formatTime(audio.duration));
audio.addEventListener('timeupdate', () => {
  document.querySelector('#current').textContent = formatTime(audio.currentTime);
  progress.value = audio.duration ? (audio.currentTime / audio.duration) * 100 : 0;
});
progress.addEventListener('input', () => { if (audio.duration) audio.currentTime = (progress.value / 100) * audio.duration; });
volume.addEventListener('input', () => { audio.volume = volume.value; });
audio.volume = volume.value;
loadTracks();

if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/service-worker.js').catch(() => {});
  });
}

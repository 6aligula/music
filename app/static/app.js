const audio = document.querySelector('#audio');
const player = document.querySelector('#player');
const toggle = document.querySelector('#toggle');
const previous = document.querySelector('#previous');
const next = document.querySelector('#next');
const progress = document.querySelector('#progress');
const volume = document.querySelector('#volume');
const record = document.querySelector('#record');
const importForm = document.querySelector('#import-form');
const importStatus = document.querySelector('#import-status');
const importSubmit = document.querySelector('#import-submit');
let activeButton = null;
let tracks = [];
let trackButtons = [];
let activeIndex = -1;

const formatTime = seconds => Number.isFinite(seconds)
  ? `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, '0')}`
  : '0:00';

function switchView(name) {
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

function showImportStatus(kind, title, detail) {
  importStatus.hidden = false;
  importStatus.dataset.kind = kind;
  document.querySelector('#status-title').textContent = title;
  document.querySelector('#status-detail').textContent = detail;
}

async function requestJson(url, options) {
  const response = await fetch(url, options);
  let payload = {};
  try { payload = await response.json(); } catch (_) { /* respuesta vacía */ }
  if (!response.ok) throw new Error(payload.error || 'No se pudo completar la solicitud');
  return payload;
}

const wait = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));

async function followImport(jobId, password) {
  for (let attempt = 0; attempt < 240; attempt += 1) {
    await wait(1500);
    const job = await requestJson(`/api/import/${encodeURIComponent(jobId)}`, {
      headers: { 'X-Import-Password': password },
    });
    if (job.status === 'done') return job;
    if (job.status === 'error') throw new Error(job.error || 'No se pudo importar la canción');
    showImportStatus('working', 'Descargando el audio…', 'Puedes dejar esta pestaña abierta; aparecerá sola al terminar.');
  }
  throw new Error('La descarga tardó demasiado. Inténtalo otra vez.');
}

importForm.addEventListener('submit', async event => {
  event.preventDefault();
  const sourceUrl = document.querySelector('#source-url').value.trim();
  const password = document.querySelector('#import-password').value;
  importSubmit.disabled = true;
  showImportStatus('working', 'Preparando el enlace…', 'Estamos localizando la mejor pista de audio.');
  try {
    const job = await requestJson('/api/import', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Import-Password': password,
      },
      body: JSON.stringify({ url: sourceUrl }),
    });
    sessionStorage.setItem('ema-import-password', password);
    const finished = await followImport(job.id, password);
    showImportStatus('done', 'Añadida a la colección', finished.track.title);
    document.querySelector('#source-url').value = '';
    await loadTracks();
    setTimeout(() => switchView('library'), 1800);
  } catch (error) {
    showImportStatus('error', 'No se pudo añadir', error.message);
  } finally {
    importSubmit.disabled = false;
  }
});

const savedPassword = sessionStorage.getItem('ema-import-password');
if (savedPassword) document.querySelector('#import-password').value = savedPassword;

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

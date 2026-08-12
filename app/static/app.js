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
const loginView = document.querySelector('#login-view');
const appShell = document.querySelector('#app-shell');
const addDialog = document.querySelector('#add-dialog');
const profileDialog = document.querySelector('#profile-dialog');

let currentUser = null;
let sessionGeneration = 0;
let tracksRequest = 0;
let playlistsRequest = 0;
let playlistRequest = 0;
let searchRequest = 0;
let identityRequest = 0;
let playlistMutationRequest = 0;
let addDialogRequest = 0;
let downloadRequest = 0;
let accountMutationRequest = 0;
let accountBusy = false;
let libraryTracks = [];
let playbackTracks = [];
let playbackButtons = [];
let activeButton = null;
let activeIndex = -1;
let playlists = [];
let selectedPlaylist = null;
let pendingTrack = null;
const identityEventKey = 'elmasarrecho-identity-event';

const formatTime = seconds => Number.isFinite(seconds)
  ? `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, '0')}`
  : '0:00';

const wait = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));

function captureSession() {
  return { generation: sessionGeneration, userId: currentUser?.id };
}

function isSessionCurrent(context) {
  return context.generation === sessionGeneration && context.userId === currentUser?.id;
}

async function requestJson(url, options = {}) {
  const response = await fetch(url, options);
  let payload = {};
  try { payload = await response.json(); } catch (_) { /* respuesta vacía */ }
  if (!response.ok) {
    const error = new Error(payload.error || 'No se pudo completar la solicitud');
    error.status = response.status;
    throw error;
  }
  return payload;
}

async function authenticatedJson(url, options = {}) {
  const context = captureSession();
  try {
    return await requestJson(url, options);
  } catch (error) {
    if (error.status === 401 && isSessionCurrent(context)) showLogin();
    throw error;
  }
}

async function withIdentityLock(callback) {
  if (!navigator.locks?.request) {
    throw new Error('Este navegador no admite el bloqueo seguro de sesión. Actualízalo para continuar.');
  }
  return navigator.locks.request('elmasarrecho-identity', async () => {
    announceIdentityChange('before');
    try {
      return await callback();
    } finally {
      announceIdentityChange('after');
    }
  });
}

function announceIdentityChange(phase) {
  localStorage.setItem(identityEventKey, JSON.stringify({ phase, nonce: `${Date.now()}:${Math.random()}` }));
}

window.addEventListener('storage', event => {
  if (event.key !== identityEventKey) return;
  let payload;
  try {
    payload = JSON.parse(event.newValue);
  } catch (_) {
    showLogin();
    return;
  }
  if (payload.phase === 'before') showLogin();
  else bootstrap();
});

function setMessage(element, message, kind = 'done') {
  element.hidden = !message;
  element.dataset.kind = kind;
  element.textContent = message;
}

function reportAsync(operation, element = document.querySelector('#playlist-message')) {
  Promise.resolve(operation).catch(error => {
    if (error.status !== 401) setMessage(element, error.message || 'No se pudo completar la acción', 'error');
  });
}

function setAccountControlsDisabled(disabled) {
  accountBusy = disabled;
  ['#profile-open', '#profile-submit', '#password-submit', '#logout'].forEach(selector => {
    document.querySelector(selector).disabled = disabled;
  });
}

function showLogin() {
  sessionGeneration += 1;
  identityRequest += 1;
  tracksRequest += 1;
  playlistsRequest += 1;
  playlistRequest += 1;
  searchRequest += 1;
  playlistMutationRequest += 1;
  addDialogRequest += 1;
  downloadRequest += 1;
  accountMutationRequest += 1;
  currentUser = null;
  libraryTracks = [];
  playbackTracks = [];
  playbackButtons = [];
  activeButton = null;
  activeIndex = -1;
  playlists = [];
  selectedPlaylist = null;
  pendingTrack = null;
  setAccountControlsDisabled(false);
  document.querySelector('#tracks').replaceChildren();
  document.querySelector('#playlist-tracks').replaceChildren();
  document.querySelector('#playlist-list').replaceChildren();
  document.querySelector('#playlist-detail-title').textContent = 'Elige una lista';
  document.querySelector('#playlist-delete').hidden = true;
  searchResults.replaceChildren();
  document.querySelector('#result-count').textContent = '0';
  appShell.hidden = true;
  loginView.hidden = false;
  audio.pause();
  audio.removeAttribute('src');
  player.hidden = true;
  stopPreview();
  if (profileDialog.open) profileDialog.close();
  if (addDialog.open) addDialog.close();
  document.querySelector('#login-email').focus();
}

function showApp(user) {
  currentUser = user;
  setAccountControlsDisabled(false);
  loginView.hidden = true;
  appShell.hidden = false;
  document.querySelector('#profile-name').textContent = user.display_name;
  document.querySelector('#profile-initial').textContent = user.display_name.slice(0, 1).toUpperCase();
  document.querySelector('#profile-dialog-name').textContent = user.display_name;
  document.querySelector('#profile-email').textContent = user.email;
  document.querySelector('#display-name').value = user.display_name;
}

function establishSession(user) {
  sessionGeneration += 1;
  identityRequest += 1;
  showApp(user);
}

async function bootstrap() {
  const requestId = ++identityRequest;
  try {
    const payload = await requestJson('/api/me');
    if (requestId !== identityRequest) return;
    establishSession(payload.user);
    await Promise.all([loadTracks(), loadPlaylists()]);
  } catch (_) {
    if (requestId === identityRequest) showLogin();
  }
}

function switchView(name) {
  if (name !== 'search') stopPreview();
  document.querySelectorAll('.view').forEach(view => { view.hidden = view.id !== `${name}-view`; });
  document.querySelectorAll('.tab').forEach(tab => {
    const active = tab.dataset.view === name;
    tab.classList.toggle('active', active);
    tab.setAttribute('aria-selected', String(active));
  });
  if (name === 'playlists') reportAsync(loadPlaylists());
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

function playAudio() {
  return audio.play().catch(() => {
    syncPlaying();
    setMessage(searchStatus, 'No se pudo iniciar la reproducción.', 'error');
  });
}

function syncMediaMetadata(track) {
  if ('mediaSession' in navigator && 'MediaMetadata' in window) {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: track.title,
      artist: currentUser?.display_name || 'El Más Arrecho',
      album: 'Colección personal',
    });
  }
}

function playTrack(track, button, index, queue, buttons) {
  if (activeButton === button) {
    audio.paused ? playAudio() : audio.pause();
    return;
  }
  if (activeButton) {
    activeButton.textContent = '▶';
    activeButton.closest('.track')?.classList.remove('active');
  }
  playbackTracks = queue;
  playbackButtons = buttons;
  activeIndex = index;
  activeButton = button;
  button.closest('.track')?.classList.add('active');
  audio.src = track.url;
  document.querySelector('#now-title').textContent = track.title;
  syncMediaMetadata(track);
  player.hidden = false;
  playAudio();
}

function playRelative(offset) {
  if (!playbackTracks.length) return;
  const target = activeIndex < 0
    ? (offset > 0 ? 0 : playbackTracks.length - 1)
    : (activeIndex + offset + playbackTracks.length) % playbackTracks.length;
  playTrack(playbackTracks[target], playbackButtons[target], target, playbackTracks, playbackButtons);
}

function makeTrackRow(track, index, queue, buttons, options = {}) {
  const row = document.createElement('li');
  row.className = 'track';
  const play = document.createElement('button');
  play.type = 'button';
  play.className = 'track-play';
  play.textContent = '▶';
  play.setAttribute('aria-label', `Reproducir ${track.title}`);
  buttons.push(play);
  play.addEventListener('click', () => playTrack(track, play, index, queue, buttons));

  const title = document.createElement('span');
  title.className = 'track-title';
  title.textContent = `${String(index + 1).padStart(2, '0')} — ${track.title}`;
  const size = document.createElement('span');
  size.className = 'track-size';
  size.textContent = `${(track.bytes / 1048576).toFixed(1)} MB`;
  const actions = document.createElement('div');
  actions.className = 'track-actions';

  if (options.removable) {
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'list-action danger';
    remove.textContent = 'Quitar';
    remove.addEventListener('click', () => reportAsync((async () => {
      if (remove.disabled) return;
      remove.disabled = true;
      const context = captureSession();
      const playlistId = options.playlistId;
      try {
        if (!playlistId) return;
        await authenticatedJson(`/api/playlists/${playlistId}/tracks/${track.id}`, { method: 'DELETE' });
        if (!isSessionCurrent(context)) return;
        if (selectedPlaylist?.id === playlistId) await openPlaylist(selectedPlaylist);
        await loadPlaylists();
      } finally {
        if (isSessionCurrent(context) && remove.isConnected) remove.disabled = false;
      }
    })()));
    actions.append(remove);
  } else {
    const add = document.createElement('button');
    add.type = 'button';
    add.className = 'list-action';
    add.textContent = '＋ Lista';
    add.setAttribute('aria-label', `Añadir ${track.title} a una lista`);
    add.addEventListener('click', () => reportAsync(openAddDialog(track)));
    actions.append(add);
  }

  row.append(play, title, size, actions);
  row.addEventListener('dblclick', () => playTrack(track, play, index, queue, buttons));
  return row;
}

async function loadTracks() {
  const generation = sessionGeneration;
  const userId = currentUser?.id;
  const requestId = ++tracksRequest;
  const data = await authenticatedJson('/api/tracks');
  if (generation !== sessionGeneration || currentUser?.id !== userId || requestId !== tracksRequest) return;
  libraryTracks = data.tracks;
  document.querySelector('#count').textContent = data.count;
  document.querySelector('#empty').hidden = data.count !== 0;
  const list = document.querySelector('#tracks');
  list.replaceChildren();
  const buttons = [];
  libraryTracks.forEach((track, index) => {
    list.append(makeTrackRow(track, index, libraryTracks, buttons));
  });
}

function showSearchStatus(kind, message) {
  searchStatus.hidden = false;
  searchStatus.dataset.kind = kind;
  searchStatus.textContent = message;
}

async function followImport(jobId, button, context) {
  for (let attempt = 0; attempt < 240; attempt += 1) {
    if (!isSessionCurrent(context)) return null;
    await wait(1500);
    if (!isSessionCurrent(context)) return null;
    const job = await authenticatedJson(`/api/import/${encodeURIComponent(jobId)}`);
    if (!isSessionCurrent(context)) return null;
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
  const context = captureSession();
  const requestId = ++downloadRequest;
  button.disabled = true;
  button.textContent = 'Preparando…';
  showSearchStatus('working', `Guardando “${result.title}” en tu perfil…`);
  try {
    const job = await authenticatedJson('/api/import', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: result.url }),
    });
    if (!isSessionCurrent(context)) return;
    const finished = await followImport(job.id, button, context);
    if (!finished || !isSessionCurrent(context)) return;
    if (requestId === downloadRequest) {
      showSearchStatus('done', `Guardada: ${finished.track.title}. Ya puedes añadirla a una lista.`);
    }
    button.textContent = 'Guardada ✓';
    await loadTracks();
  } catch (error) {
    if (!isSessionCurrent(context)) return;
    if (requestId === downloadRequest) showSearchStatus('error', error.message);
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
  const generation = sessionGeneration;
  const requestId = ++searchRequest;
  try {
    const payload = await authenticatedJson(`/api/search?q=${encodeURIComponent(query)}`);
    if (generation !== sessionGeneration || requestId !== searchRequest) return;
    renderSearchResults(payload.results);
    searchStatus.hidden = true;
  } catch (error) {
    if (generation !== sessionGeneration || requestId !== searchRequest) return;
    renderSearchResults([]);
    showSearchStatus('error', error.message);
  } finally {
    if (generation === sessionGeneration && requestId === searchRequest) searchSubmit.disabled = false;
  }
});

async function loadPlaylists() {
  const generation = sessionGeneration;
  const userId = currentUser?.id;
  const requestId = ++playlistsRequest;
  const payload = await authenticatedJson('/api/playlists');
  if (generation !== sessionGeneration || currentUser?.id !== userId || requestId !== playlistsRequest) return false;
  playlists = payload.playlists;
  const list = document.querySelector('#playlist-list');
  list.replaceChildren();
  if (!playlists.length) {
    const empty = document.createElement('p');
    empty.className = 'search-empty';
    empty.textContent = 'Crea tu primera lista arriba.';
    list.append(empty);
    return true;
  }
  playlists.forEach(playlist => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'playlist-card';
    button.classList.toggle('active', selectedPlaylist?.id === playlist.id);
    const name = document.createElement('strong');
    name.textContent = playlist.name;
    const count = document.createElement('span');
    count.textContent = `${playlist.track_count} pistas`;
    button.append(name, count);
    button.addEventListener('click', () => reportAsync(openPlaylist(playlist)));
    list.append(button);
  });
  return true;
}

async function openPlaylist(playlist) {
  const generation = sessionGeneration;
  const userId = currentUser?.id;
  const requestId = ++playlistRequest;
  selectedPlaylist = playlist;
  document.querySelector('#playlist-detail-title').textContent = playlist.name;
  document.querySelector('#playlist-delete').hidden = false;
  const payload = await authenticatedJson(`/api/playlists/${playlist.id}/tracks`);
  if (generation !== sessionGeneration || currentUser?.id !== userId || requestId !== playlistRequest || selectedPlaylist?.id !== playlist.id) return;
  const list = document.querySelector('#playlist-tracks');
  list.replaceChildren();
  document.querySelector('#playlist-empty').hidden = payload.count !== 0;
  document.querySelector('#playlist-empty').textContent = 'Esta lista está vacía. Añade canciones desde Escuchar.';
  const buttons = [];
  payload.tracks.forEach((track, index) => {
    list.append(makeTrackRow(track, index, payload.tracks, buttons, { removable: true, playlistId: playlist.id }));
  });
  reportAsync(loadPlaylists());
}

document.querySelector('#playlist-form').addEventListener('submit', async event => {
  event.preventDefault();
  const submit = event.submitter;
  if (!submit || submit.disabled) return;
  const context = captureSession();
  const mutationId = ++playlistMutationRequest;
  const selectionVersion = playlistRequest;
  const input = document.querySelector('#playlist-name');
  submit.disabled = true;
  try {
    const payload = await authenticatedJson('/api/playlists', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: input.value }),
    });
    if (!isSessionCurrent(context) || mutationId !== playlistMutationRequest) return;
    input.value = '';
    setMessage(document.querySelector('#playlist-message'), `Lista “${payload.playlist.name}” creada.`);
    const loaded = await loadPlaylists();
    if (!loaded || !isSessionCurrent(context) || mutationId !== playlistMutationRequest) return;
    if (selectionVersion !== playlistRequest) return;
    await openPlaylist(payload.playlist);
  } catch (error) {
    if (!isSessionCurrent(context) || mutationId !== playlistMutationRequest) return;
    setMessage(document.querySelector('#playlist-message'), error.message, 'error');
  } finally {
    if (isSessionCurrent(context) && mutationId === playlistMutationRequest) submit.disabled = false;
  }
});

async function openAddDialog(track) {
  const context = captureSession();
  const dialogId = ++addDialogRequest;
  pendingTrack = track;
  document.querySelector('#add-dialog-title').textContent = track.title;
  const list = document.querySelector('#add-dialog-lists');
  list.replaceChildren();
  const loaded = await loadPlaylists();
  if (!loaded || !isSessionCurrent(context) || dialogId !== addDialogRequest) return;
  if (pendingTrack?.id !== track.id) return;
  if (!playlists.length) {
    const message = document.createElement('p');
    message.textContent = 'Primero crea una lista en “Mis listas”.';
    list.append(message);
  }
  playlists.forEach(playlist => {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = `${playlist.name} · ${playlist.track_count}`;
    button.addEventListener('click', () => reportAsync((async () => {
      if (button.disabled) return;
      button.disabled = true;
      const actionContext = captureSession();
      try {
        await authenticatedJson(`/api/playlists/${playlist.id}/tracks`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ track_id: track.id }),
        });
        if (!isSessionCurrent(actionContext)) return;
        if (dialogId !== addDialogRequest) return;
        if (pendingTrack?.id !== track.id) return;
        addDialog.close();
        await loadPlaylists();
      } finally {
        if (isSessionCurrent(actionContext) && button.isConnected) button.disabled = false;
      }
    })()));
    list.append(button);
  });
  if (dialogId === addDialogRequest) addDialog.showModal();
}

addDialog.addEventListener('close', () => {
  addDialogRequest += 1;
  pendingTrack = null;
});

const deleteButton = document.querySelector('#playlist-delete');
deleteButton.addEventListener('click', () => reportAsync((async () => {
  if (deleteButton.disabled || !selectedPlaylist || !confirm(`¿Eliminar la lista “${selectedPlaylist.name}”?`)) return;
  deleteButton.disabled = true;
  const context = captureSession();
  const mutationId = ++playlistMutationRequest;
  const playlistId = selectedPlaylist.id;
  try {
    await authenticatedJson(`/api/playlists/${playlistId}`, { method: 'DELETE' });
    if (!isSessionCurrent(context) || mutationId !== playlistMutationRequest) return;
    if (selectedPlaylist?.id !== playlistId) return;
    selectedPlaylist = null;
    document.querySelector('#playlist-detail-title').textContent = 'Elige una lista';
    deleteButton.hidden = true;
    document.querySelector('#playlist-tracks').replaceChildren();
    document.querySelector('#playlist-empty').hidden = false;
    document.querySelector('#playlist-empty').textContent = 'Elige una lista de la estantería.';
    await loadPlaylists();
  } finally {
    if (isSessionCurrent(context) && deleteButton.isConnected) deleteButton.disabled = false;
  }
})()));

document.querySelector('#login-form').addEventListener('submit', async event => {
  event.preventDefault();
  const submit = document.querySelector('#login-submit');
  if (submit.disabled) return;
  const requestId = ++identityRequest;
  submit.disabled = true;
  setMessage(document.querySelector('#login-error'), '');
  try {
    await withIdentityLock(async () => {
      const payload = await requestJson('/api/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          email: document.querySelector('#login-email').value,
          password: document.querySelector('#login-password').value,
        }),
      });
      document.querySelector('#login-password').value = '';
      establishSession(payload.user);
    });
    await Promise.all([loadTracks(), loadPlaylists()]);
  } catch (error) {
    if (requestId !== identityRequest) return;
    setMessage(document.querySelector('#login-error'), error.message, 'error');
  } finally {
    submit.disabled = false;
  }
});

document.querySelector('#profile-open').addEventListener('click', () => profileDialog.showModal());
document.querySelector('#profile-form').addEventListener('submit', async event => {
  event.preventDefault();
  const submit = document.querySelector('#profile-submit');
  if (accountBusy) return;
  const context = captureSession();
  const mutationId = ++accountMutationRequest;
  setAccountControlsDisabled(true);
  try {
    const payload = await authenticatedJson('/api/profile', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ display_name: document.querySelector('#display-name').value }),
    });
    if (!isSessionCurrent(context) || mutationId !== accountMutationRequest) return;
    showApp(payload.user);
    setMessage(document.querySelector('#profile-message'), 'Nombre guardado.');
  } catch (error) {
    if (!isSessionCurrent(context) || mutationId !== accountMutationRequest) return;
    setMessage(document.querySelector('#profile-message'), error.message, 'error');
  } finally {
    if (isSessionCurrent(context) && mutationId === accountMutationRequest) setAccountControlsDisabled(false);
  }
});

document.querySelector('#password-form').addEventListener('submit', async event => {
  event.preventDefault();
  const submit = document.querySelector('#password-submit');
  if (accountBusy) return;
  const context = captureSession();
  const mutationId = ++accountMutationRequest;
  setAccountControlsDisabled(true);
  try {
    await withIdentityLock(async () => {
      await authenticatedJson('/api/profile/password', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          current_password: document.querySelector('#current-password').value,
          new_password: document.querySelector('#new-password').value,
        }),
      });
      showLogin();
      setMessage(document.querySelector('#login-error'), 'Contraseña cambiada. Entra de nuevo.', 'done');
    });
  } catch (error) {
    if (!isSessionCurrent(context) || mutationId !== accountMutationRequest) return;
    setMessage(document.querySelector('#profile-message'), error.message, 'error');
  } finally {
    if (isSessionCurrent(context) && mutationId === accountMutationRequest) setAccountControlsDisabled(false);
  }
});

document.querySelector('#logout').addEventListener('click', async () => {
  const submit = document.querySelector('#logout');
  if (accountBusy) return;
  const context = captureSession();
  const mutationId = ++accountMutationRequest;
  setAccountControlsDisabled(true);
  try {
    await withIdentityLock(async () => {
      await authenticatedJson('/api/logout', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
      });
      showLogin();
    });
  } catch (error) {
    if (!isSessionCurrent(context) || mutationId !== accountMutationRequest) return;
    setMessage(document.querySelector('#profile-message'), error.message, 'error');
  } finally {
    if (isSessionCurrent(context) && mutationId === accountMutationRequest) setAccountControlsDisabled(false);
  }
});

if ('mediaSession' in navigator) {
  navigator.mediaSession.setActionHandler('previoustrack', () => playRelative(-1));
  navigator.mediaSession.setActionHandler('nexttrack', () => playRelative(1));
  // Safari en iPhone muestra estos dos botones como ±10 s aunque sea una playlist.
  // Los reutilizamos para que cambien de canción desde la pantalla bloqueada.
  navigator.mediaSession.setActionHandler('seekbackward', () => playRelative(-1));
  navigator.mediaSession.setActionHandler('seekforward', () => playRelative(1));
  navigator.mediaSession.setActionHandler('play', () => playAudio());
  navigator.mediaSession.setActionHandler('pause', () => audio.pause());
}

previous.addEventListener('click', () => playRelative(-1));
next.addEventListener('click', () => playRelative(1));
toggle.addEventListener('click', () => audio.paused ? playAudio() : audio.pause());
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
bootstrap();

if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/service-worker.js').catch(() => {});
  });
}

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
const playerStatus = document.querySelector('#player-status');
const fullStatus = document.querySelector('#full-status');
const searchResults = document.querySelector('#search-results');
const searchEmpty = document.querySelector('#search-empty');
const preview = document.querySelector('#preview');
const previewFrame = document.querySelector('#preview-frame');
const loginView = document.querySelector('#login-view');
const appShell = document.querySelector('#app-shell');
const appMain = appShell.querySelector(':scope > main');
const addDialog = document.querySelector('#add-dialog');
const addDialogStatus = document.querySelector('#add-dialog-status');
const profileDialog = document.querySelector('#profile-dialog');
const nowOpen = document.querySelector('#now-open');
const nowArt = document.querySelector('#now-art');
const fullPlayer = document.querySelector('#full-player');
const fullClose = document.querySelector('#full-close');
const fullArt = document.querySelector('#full-art');
const fullTitle = document.querySelector('#full-title');
const fullSubtitle = document.querySelector('#full-subtitle');
const fullAdd = document.querySelector('#full-add');
const fullProgress = document.querySelector('#full-progress');
const fullCurrent = document.querySelector('#full-current');
const fullRemaining = document.querySelector('#full-remaining');
const fullPrevious = document.querySelector('#full-previous');
const fullToggle = document.querySelector('#full-toggle');
const fullNext = document.querySelector('#full-next');
const fullVolumeRow = document.querySelector('#full-volume-row');
const fullVolume = document.querySelector('#full-volume');
const fullUpNext = document.querySelector('#full-up-next');
const fullUpNextEmpty = document.querySelector('#full-up-next-empty');
const playlistsView = document.querySelector('#playlists-view');
const playlistDetailStatus = document.querySelector('#playlist-detail-status');
const playlistBack = document.querySelector('#playlist-back');
const playlistCover = document.querySelector('#playlist-cover');
const playlistMeta = document.querySelector('#playlist-meta');
const playlistPlay = document.querySelector('#playlist-play');
const playlistShuffle = document.querySelector('#playlist-shuffle');
const mobileQuery = window.matchMedia('(max-width: 760px)');
const trackDialog = document.querySelector('#track-dialog');
const trackDialogTitle = document.querySelector('#track-dialog-title');
const trackDialogPlay = document.querySelector('#track-dialog-play');
const trackDialogAdd = document.querySelector('#track-dialog-add');
const trackDialogRemove = document.querySelector('#track-dialog-remove');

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
let playbackSource = '';
let playbackListId = null;
let currentDetached = false;
let homeFilter = 'all';
let fullPlayerOpener = null;
let volumeSupported = true;
let playlists = [];
let selectedPlaylist = null;
let detailTracks = [];
let detailButtons = [];
let pendingTrack = null;
let trackMenu = null;
const identityEventKey = 'elmasarrecho-identity-event';

const formatTime = seconds => Number.isFinite(seconds)
  ? `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, '0')}`
  : '0:00';

const formatRemaining = (current, duration) => (
  Number.isFinite(duration) && duration > 0
    ? `-${formatTime(Math.max(0, duration - current))}`
    : '--:--'
);

const pluralTracks = count => `${count} ${count === 1 ? 'pista' : 'pistas'}`;

const formatPlaylistMeta = (count, bytes) => (
  count ? `${pluralTracks(count)} · ${(bytes / 1048576).toFixed(1)} MB` : pluralTracks(count)
);

const homeVisibility = filter => ({ lists: filter !== 'tracks', tracks: filter !== 'lists' });

const hashText = text => {
  let hash = 0;
  for (const character of String(text)) hash = (hash * 31 + character.codePointAt(0)) >>> 0;
  return hash;
};

function applyArt(element, seed, letter = '') {
  const hash = hashText(seed);
  element.style.setProperty('--art-hue', String(68 + (hash % 44)));
  element.style.setProperty('--art-sat', `${16 + ((hash >> 8) % 20)}%`);
  element.style.setProperty('--art-tilt', `${(hash >> 4) % 360}deg`);
  element.textContent = letter ? Array.from(String(letter))[0].toUpperCase() : '';
}

function reconcileQueue(queue, index, detached, fresh) {
  const byId = new Map(fresh.map(track => [track.id, track]));
  const position = detached ? index + 0.5 : index;
  const kept = [];
  let before = 0;
  let current = -1;
  queue.forEach((track, at) => {
    const match = byId.get(track.id);
    if (!match) return;
    if (!detached && at === index) current = kept.length;
    if (at < position) before += 1;
    kept.push(match);
  });
  const known = new Set(kept.map(track => track.id));
  fresh.forEach(track => { if (!known.has(track.id)) kept.push(track); });
  if (current >= 0) return { queue: kept, index: current, detached: false };
  return { queue: kept, index: before - 1, detached: true };
}

function shuffledOrder(length, random = Math.random) {
  const order = Array.from({ length }, (_, index) => index);
  for (let index = length - 1; index > 0; index -= 1) {
    const swap = Math.floor(random() * (index + 1));
    [order[index], order[swap]] = [order[swap], order[index]];
  }
  return order;
}

function makeArt(seed, letter = '') {
  const art = document.createElement('span');
  art.className = 'art';
  art.setAttribute('aria-hidden', 'true');
  applyArt(art, seed, letter);
  return art;
}

function makeCollage(seeds, letters = false) {
  const collage = document.createElement('span');
  collage.className = 'collage';
  collage.setAttribute('aria-hidden', 'true');
  seeds.slice(0, 4).forEach(seed => collage.append(makeArt(seed, letters ? seed : '')));
  return collage;
}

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

function reportDetail(operation) {
  reportAsync(operation, playlistDetailStatus);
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
  playbackSource = '';
  playbackListId = null;
  currentDetached = false;
  homeFilter = 'all';
  playlists = [];
  selectedPlaylist = null;
  detailTracks = [];
  detailButtons = [];
  pendingTrack = null;
  setAccountControlsDisabled(false);
  document.querySelector('#tracks').replaceChildren();
  document.querySelector('#playlist-tracks').replaceChildren();
  document.querySelector('#playlist-list').replaceChildren();
  document.querySelector('#home-lists').replaceChildren();
  applyHomeFilter();
  document.querySelector('#playlist-detail-title').textContent = 'Elige una lista';
  setMessage(playlistDetailStatus, '');
  setDetailChrome(false);
  playlistsView.classList.remove('detail-open');
  searchResults.replaceChildren();
  document.querySelector('#result-count').textContent = '0';
  appShell.hidden = true;
  loginView.hidden = false;
  audio.pause();
  audio.removeAttribute('src');
  player.hidden = true;
  setPlayerStatus('');
  nowOpen.setAttribute('aria-label', 'Abrir reproductor completo');
  closeFullPlayer();
  fullUpNext.replaceChildren();
  stopPreview();
  if (profileDialog.open) profileDialog.close();
  if (addDialog.open) addDialog.close();
  if (trackDialog.open) trackDialog.close();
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
  appMain?.scrollTo({ top: 0, behavior: 'smooth' });
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

document.querySelectorAll('.tab').forEach(tab => {
  tab.addEventListener('click', () => {
    if (tab.dataset.view === 'playlists' && isPlaylistDetailScreen()) {
      closePlaylistDetail();
      return;
    }
    switchView(tab.dataset.view);
  });
});

function applyHomeFilter() {
  const show = homeVisibility(homeFilter);
  document.querySelectorAll('.chip').forEach(chip => {
    chip.setAttribute('aria-pressed', String(chip.dataset.filter === homeFilter));
  });
  document.querySelector('#home-lists-section').hidden = !show.lists || (homeFilter === 'all' && !playlists.length);
  document.querySelector('#home-lists-empty').hidden = playlists.length !== 0;
  document.querySelector('#library-section').hidden = !show.tracks;
}

document.querySelectorAll('.chip').forEach(chip => {
  chip.addEventListener('click', () => {
    homeFilter = chip.dataset.filter;
    applyHomeFilter();
  });
});

function openPlaylistFromHome(playlist) {
  switchView('playlists');
  reportDetail(openPlaylist(playlist));
}

function renderHomeLists() {
  const grid = document.querySelector('#home-lists');
  grid.replaceChildren();
  playlists.forEach(playlist => {
    const tile = document.createElement('button');
    tile.type = 'button';
    tile.className = 'home-tile';
    tile.setAttribute('aria-label', `Abrir la lista ${playlist.name}, ${pluralTracks(playlist.track_count)}`);
    const name = document.createElement('strong');
    name.textContent = playlist.name;
    tile.append(makeCollage([0, 1, 2, 3].map(slot => `${playlist.name}:${slot}`)), name);
    tile.addEventListener('click', () => openPlaylistFromHome(playlist));
    grid.append(tile);
  });
  applyHomeFilter();
}

function syncPlaying() {
  const playing = !audio.paused;
  toggle.textContent = playing ? 'Ⅱ' : '▶';
  toggle.setAttribute('aria-label', playing ? 'Pausar' : 'Reproducir');
  fullToggle.dataset.state = playing ? 'playing' : 'paused';
  fullToggle.setAttribute('aria-label', playing ? 'Pausar' : 'Reproducir');
  syncPlaylistPlay();
  record.classList.toggle('spinning', playing);
  if (activeButton) setRowState(activeButton, playing);
  if ('mediaSession' in navigator) navigator.mediaSession.playbackState = playing ? 'playing' : 'paused';
}

function setPlayerStatus(message) {
  setMessage(playerStatus, message, 'error');
  setMessage(fullStatus, message, 'error');
}

function playAudio() {
  return audio.play().catch(() => {
    syncPlaying();
    setPlayerStatus('No se pudo iniciar la reproducción.');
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

function setRowState(button, playing) {
  const glyph = button.querySelector('.track-glyph');
  if (glyph) glyph.textContent = playing ? 'Ⅱ' : '▶';
}

function playTrack(track, button, index, queue, buttons, source = playbackSource, listId = playbackListId) {
  if (activeButton === button) {
    audio.paused ? playAudio() : audio.pause();
    return;
  }
  if (activeButton) {
    setRowState(activeButton, false);
    activeButton.closest('.track')?.classList.remove('active');
  }
  playbackTracks = queue;
  playbackButtons = buttons;
  playbackSource = source;
  playbackListId = listId;
  currentDetached = false;
  setPlayerStatus('');
  activeIndex = index;
  activeButton = button;
  button.closest('.track')?.classList.add('active');
  audio.src = track.url;
  updateNowPlaying();
  syncMediaMetadata(track);
  player.hidden = false;
  playAudio();
}

function reconcilePlayback(tracks, buttons) {
  const result = reconcileQueue(playbackTracks, activeIndex, currentDetached, tracks);
  const buttonById = new Map(tracks.map((track, index) => [track.id, buttons[index]]));
  playbackTracks = result.queue;
  playbackButtons = result.queue.map(track => buttonById.get(track.id));
  activeIndex = result.index;
  currentDetached = result.detached;
  activeButton = currentDetached ? null : playbackButtons[activeIndex];
  if (activeButton) {
    activeButton.closest('.track')?.classList.add('active');
    setRowState(activeButton, !audio.paused);
  }
  updateNowPlaying();
}

function playRelative(offset) {
  if (!playbackTracks.length) return;
  if (!currentDetached && playbackTracks.length === 1 && activeIndex === 0) {
    audio.currentTime = 0;
    playAudio();
    return;
  }
  const length = playbackTracks.length;
  let target;
  if (currentDetached) target = offset > 0 ? (activeIndex + 1) % length : (activeIndex + length) % length;
  else if (activeIndex < 0) target = offset > 0 ? 0 : length - 1;
  else target = (activeIndex + offset + length) % length;
  playTrack(playbackTracks[target], playbackButtons[target], target, playbackTracks, playbackButtons);
}

function updateNowPlaying() {
  const track = playbackTracks[activeIndex];
  if (currentDetached) {
    fullAdd.disabled = true;
    fullSubtitle.textContent = `${playbackSource || 'Tu colección'} · quitada de la lista`;
    syncProgress();
    renderUpNext();
    return;
  }
  if (!track) return;
  fullAdd.disabled = false;
  document.querySelector('#now-title').textContent = track.title;
  nowOpen.setAttribute('aria-label', `Abrir reproductor completo: ${track.title}`);
  applyArt(nowArt, track.title, track.title);
  fullTitle.textContent = track.title;
  fullSubtitle.textContent = `${playbackSource || 'Tu colección'} · ${activeIndex + 1} de ${playbackTracks.length}`;
  applyArt(fullArt, track.title, track.title);
  syncProgress();
  renderUpNext();
}

function renderUpNext() {
  fullUpNext.replaceChildren();
  const upcoming = Math.min(currentDetached ? playbackTracks.length : playbackTracks.length - 1, 10);
  fullUpNextEmpty.hidden = upcoming > 0;
  for (let step = 1; step <= upcoming; step += 1) {
    const index = (activeIndex + step) % playbackTracks.length;
    const queued = playbackTracks[index];
    const item = document.createElement('li');
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'up-next-item';
    button.setAttribute('aria-label', `Reproducir ${queued.title}`);
    const title = document.createElement('span');
    title.className = 'up-next-title';
    title.textContent = queued.title;
    button.append(makeArt(queued.title, queued.title), title);
    button.addEventListener('click', () => {
      playTrack(queued, playbackButtons[index], index, playbackTracks, playbackButtons);
      fullToggle.focus();
    });
    item.append(button);
    fullUpNext.append(item);
  }
}

function syncProgress() {
  const duration = Number.isFinite(audio.duration) ? audio.duration : 0;
  const ratio = duration ? (audio.currentTime / duration) * 100 : 0;
  const spoken = `${formatTime(audio.currentTime)} de ${duration ? formatTime(duration) : 'duración desconocida'}`;
  document.querySelector('#current').textContent = formatTime(audio.currentTime);
  document.querySelector('#duration').textContent = formatTime(audio.duration);
  fullCurrent.textContent = formatTime(audio.currentTime);
  fullRemaining.textContent = formatRemaining(audio.currentTime, audio.duration);
  progress.value = ratio;
  fullProgress.value = ratio;
  progress.setAttribute('aria-valuetext', spoken);
  fullProgress.setAttribute('aria-valuetext', spoken);
}

function seekFrom(slider) {
  if (Number.isFinite(audio.duration) && audio.duration > 0) {
    audio.currentTime = (slider.value / 100) * audio.duration;
  }
}

function setShellInert(inert) {
  document.querySelectorAll('.masthead, .tabs, #app-shell > main, #player').forEach(element => {
    element.inert = inert;
  });
}

function openFullPlayer() {
  if (player.hidden || (!currentDetached && !playbackTracks[activeIndex])) return;
  fullPlayerOpener = document.activeElement;
  updateNowPlaying();
  setShellInert(true);
  fullPlayer.hidden = false;
  document.body.classList.add('full-open');
  nowOpen.setAttribute('aria-expanded', 'true');
  fullClose.focus();
}

function canFocus(element) {
  return element instanceof HTMLElement
    && element !== document.body
    && element.isConnected
    && !element.disabled
    && !element.closest('[hidden], [inert]')
    && element.getClientRects().length > 0;
}

function closeFullPlayer() {
  if (fullPlayer.hidden) return;
  fullPlayer.hidden = true;
  setShellInert(false);
  document.body.classList.remove('full-open');
  nowOpen.setAttribute('aria-expanded', 'false');
  const target = canFocus(fullPlayerOpener) ? fullPlayerOpener : nowOpen;
  fullPlayerOpener = null;
  if (!player.hidden) target.focus();
}

function trapFullPlayerFocus(event) {
  const focusable = Array.from(fullPlayer.querySelectorAll('button, input')).filter(element => !element.disabled && element.offsetParent !== null);
  if (!focusable.length) return;
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
}

function openTrackMenu(menu) {
  trackMenu = menu;
  trackDialogTitle.textContent = menu.track.title;
  trackDialogPlay.textContent = menu.isPlaying() ? 'Pausar' : 'Reproducir';
  trackDialogRemove.hidden = !menu.remove;
  trackDialog.showModal();
}

function makeTrackRow(track, index, queue, buttons, options = {}) {
  const row = document.createElement('li');
  row.className = 'track';
  const play = document.createElement('button');
  play.type = 'button';
  play.className = 'track-play';
  play.setAttribute('aria-label', `Reproducir ${track.title}`);
  const glyph = document.createElement('span');
  glyph.className = 'track-glyph';
  glyph.setAttribute('aria-hidden', 'true');
  glyph.textContent = '▶';
  play.append(makeArt(track.title, track.title), glyph);
  buttons.push(play);
  play.addEventListener('click', () => playTrack(track, play, index, queue, buttons, options.source, options.playlistId ?? null));

  const copy = document.createElement('div');
  copy.className = 'track-copy';
  const title = document.createElement('span');
  title.className = 'track-title';
  title.textContent = track.title;
  const meta = document.createElement('span');
  meta.className = 'track-meta';
  meta.textContent = `${(track.bytes / 1048576).toFixed(1)} MB`;
  copy.append(title, meta);
  const actions = document.createElement('div');
  actions.className = 'track-actions';
  let removeFromList = null;

  if (options.removable) {
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'list-action danger';
    remove.textContent = 'Quitar';
    remove.addEventListener('click', () => reportDetail((async () => {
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
    removeFromList = () => remove.click();
  } else {
    const add = document.createElement('button');
    add.type = 'button';
    add.className = 'list-action';
    add.textContent = '＋ Lista';
    add.setAttribute('aria-label', `Añadir ${track.title} a una lista`);
    add.addEventListener('click', () => reportAsync(openAddDialog(track)));
    actions.append(add);
  }

  const more = document.createElement('button');
  more.type = 'button';
  more.className = 'track-more';
  more.setAttribute('aria-label', `Más acciones para ${track.title}`);
  more.setAttribute('aria-haspopup', 'dialog');
  more.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>';
  more.addEventListener('click', () => openTrackMenu({
    track,
    isPlaying: () => activeButton === play && !audio.paused,
    play: () => play.click(),
    add: () => reportAsync(openAddDialog(track)),
    remove: removeFromList,
  }));

  row.append(play, copy, actions, more);
  row.addEventListener('click', event => {
    if (mobileQuery.matches && !event.target.closest('button')) play.click();
  });
  row.addEventListener('dblclick', event => {
    if (mobileQuery.matches || event.target.closest('button')) return;
    playTrack(track, play, index, queue, buttons, options.source, options.playlistId ?? null);
  });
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
    list.append(makeTrackRow(track, index, libraryTracks, buttons, { source: 'Temas guardados' }));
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
  renderHomeLists();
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
    count.textContent = pluralTracks(playlist.track_count);
    button.append(name, count);
    button.addEventListener('click', () => reportDetail(openPlaylist(playlist)));
    list.append(button);
  });
  return true;
}

function setDetailChrome(visible) {
  [playlistCover, playlistMeta, playlistPlay, playlistShuffle, document.querySelector('#playlist-delete')].forEach(element => {
    element.hidden = !visible;
  });
  if (!visible) {
    playlistCover.replaceChildren();
    playlistMeta.textContent = '';
  }
}

function renderPlaylistCover(playlist, tracks) {
  const seeds = tracks.length
    ? Array.from({ length: 4 }, (_, slot) => tracks[slot % tracks.length].title)
    : [0, 1, 2, 3].map(slot => `${playlist.name}:${slot}`);
  playlistCover.replaceChildren(makeCollage(seeds, tracks.length > 0));
  playlistsView.style.setProperty('--detail-hue', String(68 + (hashText(playlist.name) % 44)));
}

function syncPlaylistPlay() {
  const playing = !audio.paused && detailButtons.includes(activeButton);
  playlistPlay.dataset.state = playing ? 'playing' : 'paused';
  playlistPlay.setAttribute('aria-label', playing ? 'Pausar lista' : 'Reproducir lista');
}

function playPlaylist(shuffle) {
  if (!selectedPlaylist || !detailTracks.length || playlistPlay.disabled) return;
  if (!shuffle && detailButtons.includes(activeButton)) {
    audio.paused ? playAudio() : audio.pause();
    return;
  }
  const order = shuffle ? shuffledOrder(detailTracks.length) : detailTracks.map((_, index) => index);
  const queue = order.map(index => detailTracks[index]);
  const buttons = order.map(index => detailButtons[index]);
  if (activeButton === buttons[0]) activeButton = null;
  playTrack(queue[0], buttons[0], 0, queue, buttons, selectedPlaylist.name, selectedPlaylist.id);
}

function isPlaylistDetailScreen() {
  return mobileQuery.matches && !playlistsView.hidden && playlistsView.classList.contains('detail-open');
}

function closePlaylistDetail() {
  playlistRequest += 1;
  selectedPlaylist = null;
  detailTracks = [];
  detailButtons = [];
  document.querySelector('#playlist-detail-title').textContent = 'Elige una lista';
  setMessage(playlistDetailStatus, '');
  setDetailChrome(false);
  document.querySelector('#playlist-tracks').replaceChildren();
  document.querySelector('#playlist-empty').hidden = false;
  document.querySelector('#playlist-empty').textContent = 'Elige una lista de la estantería.';
  playlistsView.classList.remove('detail-open');
  window.scrollTo({ top: 0 });
  document.querySelector('#playlists-title').focus({ preventScroll: true });
  reportAsync(loadPlaylists());
}

async function openPlaylist(playlist) {
  const generation = sessionGeneration;
  const userId = currentUser?.id;
  const requestId = ++playlistRequest;
  const fresh = selectedPlaylist?.id !== playlist.id || !playlistsView.classList.contains('detail-open');
  const scrollTop = appMain?.scrollTop || 0;
  const pageTop = window.scrollY;
  selectedPlaylist = playlist;
  detailTracks = [];
  detailButtons = [];
  document.querySelector('#playlist-tracks').replaceChildren();
  const empty = document.querySelector('#playlist-empty');
  empty.hidden = false;
  empty.textContent = 'Cargando lista…';
  playlistPlay.disabled = true;
  playlistShuffle.disabled = true;
  setMessage(playlistDetailStatus, '');
  document.querySelector('#playlist-detail-title').textContent = playlist.name;
  setDetailChrome(true);
  renderPlaylistCover(playlist, []);
  playlistMeta.textContent = pluralTracks(playlist.track_count);
  syncPlaylistPlay();
  playlistsView.classList.add('detail-open');
  if (fresh) window.scrollTo({ top: 0 });
  if (fresh && mobileQuery.matches) playlistBack.focus({ preventScroll: true });
  let payload;
  try {
    payload = await authenticatedJson(`/api/playlists/${playlist.id}/tracks`);
  } catch (error) {
    if (generation !== sessionGeneration || requestId !== playlistRequest) return;
    empty.textContent = 'No se pudo cargar esta lista.';
    throw error;
  }
  if (generation !== sessionGeneration || currentUser?.id !== userId || requestId !== playlistRequest || selectedPlaylist?.id !== playlist.id) return;
  const list = document.querySelector('#playlist-tracks');
  list.replaceChildren();
  empty.hidden = payload.count !== 0;
  empty.textContent = 'Esta lista está vacía. Añade canciones desde Escuchar.';
  const buttons = [];
  payload.tracks.forEach((track, index) => {
    list.append(makeTrackRow(track, index, payload.tracks, buttons, { removable: true, playlistId: playlist.id, source: playlist.name }));
  });
  detailTracks = payload.tracks;
  detailButtons = buttons;
  if (playbackListId === playlist.id) reconcilePlayback(payload.tracks, buttons);
  renderPlaylistCover(playlist, payload.tracks);
  playlistMeta.textContent = formatPlaylistMeta(payload.count, payload.tracks.reduce((total, track) => total + track.bytes, 0));
  playlistPlay.disabled = payload.count === 0;
  playlistShuffle.disabled = payload.count === 0;
  if (!fresh) {
    appMain?.scrollTo({ top: scrollTop });
    window.scrollTo({ top: pageTop });
  }
  syncPlaylistPlay();
  reportDetail(loadPlaylists());
}

document.querySelector('#playlist-form').addEventListener('submit', async event => {
  event.preventDefault();
  const submit = event.submitter;
  if (!submit || submit.disabled) return;
  const context = captureSession();
  const mutationId = ++playlistMutationRequest;
  const selectionVersion = playlistRequest;
  const input = document.querySelector('#playlist-name');
  let openingDetail = false;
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
    openingDetail = true;
    await openPlaylist(payload.playlist);
  } catch (error) {
    if (!isSessionCurrent(context) || mutationId !== playlistMutationRequest) return;
    setMessage(openingDetail ? playlistDetailStatus : document.querySelector('#playlist-message'), error.message, 'error');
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
  setMessage(addDialogStatus, 'Cargando tus listas…', 'working');
  if (!addDialog.open) addDialog.showModal();
  let loaded = false;
  try {
    for (let attempt = 0; attempt < 3 && !loaded; attempt += 1) {
      loaded = await loadPlaylists();
      if (!isSessionCurrent(context) || dialogId !== addDialogRequest) return;
    }
  } catch (error) {
    if (!isSessionCurrent(context) || dialogId !== addDialogRequest) return;
    if (error.status !== 401) setMessage(addDialogStatus, error.message || 'No se pudieron cargar tus listas.', 'error');
    return;
  }
  if (!loaded) {
    setMessage(addDialogStatus, 'No se pudieron cargar tus listas.', 'error');
    return;
  }
  if (pendingTrack?.id !== track.id) return;
  setMessage(addDialogStatus, '');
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
      setMessage(addDialogStatus, '');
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
        loadPlaylists().catch(() => {});
      } catch (error) {
        if (!isSessionCurrent(actionContext) || dialogId !== addDialogRequest || pendingTrack?.id !== track.id) return;
        throw error;
      } finally {
        if (isSessionCurrent(actionContext) && button.isConnected) button.disabled = false;
      }
    })(), addDialogStatus));
    list.append(button);
  });
}

trackDialog.addEventListener('close', () => { trackMenu = null; });
[[trackDialogPlay, 'play'], [trackDialogAdd, 'add'], [trackDialogRemove, 'remove']].forEach(([button, action]) => {
  button.addEventListener('click', () => {
    const menu = trackMenu;
    trackDialog.close();
    if (menu?.[action]) menu[action]();
  });
});

addDialog.addEventListener('close', () => {
  setMessage(addDialogStatus, '');
  addDialogRequest += 1;
  pendingTrack = null;
});

const deleteButton = document.querySelector('#playlist-delete');
deleteButton.addEventListener('click', () => reportDetail((async () => {
  if (deleteButton.disabled || !selectedPlaylist || !confirm(`¿Eliminar la lista “${selectedPlaylist.name}”?`)) return;
  deleteButton.disabled = true;
  const context = captureSession();
  const mutationId = ++playlistMutationRequest;
  const playlistId = selectedPlaylist.id;
  try {
    await authenticatedJson(`/api/playlists/${playlistId}`, { method: 'DELETE' });
    if (!isSessionCurrent(context) || mutationId !== playlistMutationRequest) return;
    if (selectedPlaylist?.id !== playlistId) return;
    closePlaylistDetail();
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
fullPrevious.addEventListener('click', () => playRelative(-1));
fullNext.addEventListener('click', () => playRelative(1));
fullToggle.addEventListener('click', () => audio.paused ? playAudio() : audio.pause());
nowOpen.addEventListener('click', openFullPlayer);
playlistBack.addEventListener('click', closePlaylistDetail);
playlistPlay.addEventListener('click', () => playPlaylist(false));
playlistShuffle.addEventListener('click', () => playPlaylist(true));
fullClose.addEventListener('click', closeFullPlayer);
fullAdd.addEventListener('click', () => {
  const track = playbackTracks[activeIndex];
  if (track && !currentDetached) reportAsync(openAddDialog(track));
});
document.addEventListener('keydown', event => {
  if (document.querySelector('dialog[open]')) return;
  if (!fullPlayer.hidden) {
    if (event.key === 'Escape') {
      event.preventDefault();
      closeFullPlayer();
    } else if (event.key === 'Tab') {
      trapFullPlayerFocus(event);
    }
    return;
  }
  if (event.key === 'Escape' && isPlaylistDetailScreen()) closePlaylistDetail();
});
audio.addEventListener('ended', () => playRelative(1));
audio.addEventListener('play', syncPlaying);
audio.addEventListener('playing', () => setPlayerStatus(''));
audio.addEventListener('pause', syncPlaying);
audio.addEventListener('loadedmetadata', syncProgress);
audio.addEventListener('durationchange', syncProgress);
audio.addEventListener('timeupdate', syncProgress);
audio.addEventListener('emptied', syncProgress);
audio.addEventListener('volumechange', () => {
  volume.value = audio.volume;
  fullVolume.value = audio.volume;
});
progress.addEventListener('input', () => seekFrom(progress));
fullProgress.addEventListener('input', () => seekFrom(fullProgress));
volume.addEventListener('input', () => { audio.volume = volume.value; });
fullVolume.addEventListener('input', () => { audio.volume = fullVolume.value; });
audio.volume = Number(volume.value);
volumeSupported = Math.abs(audio.volume - Number(volume.value)) < 0.01;
fullVolumeRow.hidden = !volumeSupported;
bootstrap();

if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/service-worker.js').catch(() => {});
  });
}

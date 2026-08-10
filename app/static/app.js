const audio = document.querySelector('#audio');
const player = document.querySelector('#player');
const toggle = document.querySelector('#toggle');
const progress = document.querySelector('#progress');
const volume = document.querySelector('#volume');
const record = document.querySelector('#record');
let activeButton = null;

const formatTime = seconds => Number.isFinite(seconds)
  ? `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, '0')}`
  : '0:00';

function syncPlaying() {
  const playing = !audio.paused;
  toggle.textContent = playing ? 'Ⅱ' : '▶';
  toggle.setAttribute('aria-label', playing ? 'Pausar' : 'Reproducir');
  record.classList.toggle('spinning', playing);
  if (activeButton) activeButton.textContent = playing ? 'Ⅱ' : '▶';
}

function playTrack(track, button) {
  if (activeButton === button) {
    audio.paused ? audio.play() : audio.pause();
    return;
  }
  if (activeButton) {
    activeButton.textContent = '▶';
    activeButton.closest('.track').classList.remove('active');
  }
  activeButton = button;
  button.closest('.track').classList.add('active');
  audio.src = track.url;
  document.querySelector('#now-title').textContent = track.title;
  player.hidden = false;
  audio.play();
}

async function loadTracks() {
  try {
    const response = await fetch('/api/tracks');
    if (!response.ok) throw new Error('No se pudo abrir la colección');
    const data = await response.json();
    document.querySelector('#count').textContent = data.count;
    document.querySelector('#empty').hidden = data.count !== 0;
    const list = document.querySelector('#tracks');
    data.tracks.forEach((track, index) => {
      const row = document.createElement('li');
      row.className = 'track';
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = '▶';
      button.setAttribute('aria-label', `Reproducir ${track.title}`);
      button.addEventListener('click', () => playTrack(track, button));
      const title = document.createElement('span');
      title.className = 'track-title';
      title.textContent = `${String(index + 1).padStart(2, '0')} — ${track.title}`;
      const size = document.createElement('span');
      size.className = 'track-size';
      size.textContent = `${(track.bytes / 1048576).toFixed(1)} MB`;
      row.append(button, title, size);
      row.addEventListener('dblclick', () => playTrack(track, button));
      list.append(row);
    });
  } catch (error) {
    document.querySelector('#empty').hidden = false;
    document.querySelector('#empty p').textContent = error.message;
  }
}

toggle.addEventListener('click', () => audio.paused ? audio.play() : audio.pause());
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

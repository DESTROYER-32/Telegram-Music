document.addEventListener("DOMContentLoaded", () => {
  const audio = document.getElementById("audio-engine");
  const playBtn = document.getElementById("btn-play");
  const playIcon = document.getElementById("play-icon");
  const prevBtn = document.getElementById("btn-prev");
  const nextBtn = document.getElementById("btn-next");
  const shuffleBtn = document.getElementById("btn-shuffle");
  const repeatBtn = document.getElementById("btn-repeat");
  const muteBtn = document.getElementById("btn-mute");
  const volIcon = document.getElementById("vol-icon");
  const volSlider = document.getElementById("volume-slider");

  const progressContainer = document.getElementById("progress-bar-container");
  const progressBar = document.getElementById("progress-bar");
  const timeCurrent = document.getElementById("time-current");
  const timeTotal = document.getElementById("time-total");

  const nowCover = document.getElementById("now-cover");
  const nowTitle = document.getElementById("now-title");
  const nowArtist = document.getElementById("now-artist");

  const trackTableBody = document.getElementById("track-table-body");
  const searchInput = document.getElementById("search-input");
  const scanBtn = document.getElementById("btn-scan");

  const subsonicModal = document.getElementById("subsonic-modal");
  const btnSubsonicModal = document.getElementById("btn-subsonic-modal");
  const btnCloseModal = document.getElementById("btn-close-modal");
  const btnModalOk = document.getElementById("btn-modal-ok");
  const subsonicUrl = document.getElementById("subsonic-url");

  let queue = [];
  let currentIndex = -1;
  let isShuffle = false;
  let isRepeat = false;

  // Format seconds -> mm:ss
  function formatTime(sec) {
    if (!sec || isNaN(sec)) return "0:00";
    const m = Math.floor(sec / 60);
    const s = Math.floor(sec % 60);
    return `${m}:${s < 10 ? "0" : ""}${s}`;
  }

  // Load and render tracks
  async function loadTracks(albumId = null) {
    try {
      const url = albumId ? `/api/tracks?album_id=${albumId}` : "/api/tracks";
      const res = await fetch(url);
      queue = await res.json();
      renderTrackList(queue);
    } catch (e) {
      console.error("Failed to load tracks:", e);
    }
  }

  function renderTrackList(tracks) {
    trackTableBody.innerHTML = "";
    if (tracks.length === 0) {
      trackTableBody.innerHTML = `<tr><td colspan="6" class="text-center py-12 text-zinc-500">No tracks found. Add audio to your Telegram channel and click 'Scan Channels'.</td></tr>`;
      return;
    }

    tracks.forEach((track, idx) => {
      const tr = document.createElement("tr");
      tr.className = "hover:bg-zinc-800/40 cursor-pointer transition group";
      if (idx === currentIndex) tr.classList.add("playing-row");

      const formatBadge = (track.suffix || "mp3").toUpperCase();
      const isFlac = formatBadge === "FLAC";
      const badgeClass = isFlac ? "bg-purple-500/10 text-purple-400 border border-purple-500/20" : "bg-zinc-800 text-zinc-400";

      tr.innerHTML = `
        <td class="py-3 px-4 text-center font-mono text-xs text-zinc-500 group-hover:text-zinc-200">${idx + 1}</td>
        <td class="py-3 px-4 font-medium text-white flex items-center space-x-3">
          <img src="/rest/getCoverArt?id=${track.id}" class="w-8 h-8 rounded bg-zinc-800 object-cover border border-zinc-700/40" onerror="this.src='/rest/getCoverArt?id=default'">
          <span class="truncate">${track.title}</span>
        </td>
        <td class="py-3 px-4 text-zinc-300 truncate">${track.artist_name || "Unknown"}</td>
        <td class="py-3 px-4 text-zinc-400 truncate">${track.album_name || "Singles"}</td>
        <td class="py-3 px-4 text-center">
          <span class="text-[10px] px-2 py-0.5 rounded font-mono font-semibold ${badgeClass}">${formatBadge}</span>
        </td>
        <td class="py-3 px-4 text-right font-mono text-xs text-zinc-400">${formatTime(track.duration)}</td>
      `;

      tr.addEventListener("click", () => playTrack(idx));
      trackTableBody.appendChild(tr);
    });
  }

  function playTrack(idx) {
    if (idx < 0 || idx >= queue.length) return;
    currentIndex = idx;
    const track = queue[currentIndex];

    audio.src = `/api/stream/${track.id}`;
    audio.play();

    nowTitle.textContent = track.title;
    nowArtist.textContent = track.artist_name || "Unknown";
    nowCover.src = `/rest/getCoverArt?id=${track.id}`;

    // Highlight row
    const rows = trackTableBody.querySelectorAll("tr");
    rows.forEach((r, i) => {
      if (i === currentIndex) r.classList.add("playing-row");
      else r.classList.remove("playing-row");
    });
  }

  // Playback events
  playBtn.addEventListener("click", () => {
    if (!audio.src && queue.length > 0) {
      playTrack(0);
      return;
    }
    if (audio.paused) {
      audio.play();
    } else {
      audio.pause();
    }
  });

  audio.addEventListener("play", () => {
    playIcon.classList.remove("fa-play");
    playIcon.classList.add("fa-pause");
  });

  audio.addEventListener("pause", () => {
    playIcon.classList.remove("fa-pause");
    playIcon.classList.add("fa-play");
  });

  audio.addEventListener("timeupdate", () => {
    if (!audio.duration) return;
    const percent = (audio.currentTime / audio.duration) * 100;
    progressBar.style.width = `${percent}%`;
    timeCurrent.textContent = formatTime(audio.currentTime);
    timeTotal.textContent = formatTime(audio.duration);
  });

  progressContainer.addEventListener("click", (e) => {
    const rect = progressContainer.getBoundingClientRect();
    const pos = (e.clientX - rect.left) / rect.width;
    if (audio.duration) {
      audio.currentTime = pos * audio.duration;
    }
  });

  prevBtn.addEventListener("click", () => {
    if (currentIndex > 0) playTrack(currentIndex - 1);
  });

  nextBtn.addEventListener("click", () => {
    if (isShuffle) {
      const randIdx = Math.floor(Math.random() * queue.length);
      playTrack(randIdx);
    } else if (currentIndex < queue.length - 1) {
      playTrack(currentIndex + 1);
    } else if (isRepeat && queue.length > 0) {
      playTrack(0);
    }
  });

  audio.addEventListener("ended", () => {
    if (isRepeat) {
      audio.currentTime = 0;
      audio.play();
    } else {
      nextBtn.click();
    }
  });

  shuffleBtn.addEventListener("click", () => {
    isShuffle = !isShuffle;
    shuffleBtn.classList.toggle("text-purple-400", isShuffle);
  });

  repeatBtn.addEventListener("click", () => {
    isRepeat = !isRepeat;
    repeatBtn.classList.toggle("text-purple-400", isRepeat);
  });

  volSlider.addEventListener("input", (e) => {
    audio.volume = e.target.value;
    updateVolIcon(audio.volume);
  });

  muteBtn.addEventListener("click", () => {
    audio.muted = !audio.muted;
    updateVolIcon(audio.muted ? 0 : audio.volume);
  });

  function updateVolIcon(vol) {
    volIcon.className = "fa-solid " + (vol == 0 ? "fa-volume-xmark" : vol < 0.5 ? "fa-volume-low" : "fa-volume-high");
  }

  // Live search
  let searchTimer = null;
  searchInput.addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    const query = e.target.value.trim();
    searchTimer = setTimeout(async () => {
      if (!query) {
        loadTracks();
        return;
      }
      const res = await fetch(`/api/search?q=${encodeURIComponent(query)}`);
      const data = await res.json();
      queue = data.tracks;
      renderTrackList(queue);
    }, 250);
  });

  // Scan trigger
  scanBtn.addEventListener("click", async () => {
    scanBtn.disabled = true;
    scanBtn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i><span>Scanning...</span>';
    try {
      await fetch("/api/scan", { method: "POST" });
      setTimeout(() => {
        scanBtn.disabled = false;
        scanBtn.innerHTML = '<i class="fa-solid fa-rotate"></i><span>Scan Channels</span>';
        loadTracks();
      }, 4000);
    } catch (e) {
      scanBtn.disabled = false;
      scanBtn.innerHTML = '<i class="fa-solid fa-rotate"></i><span>Scan Channels</span>';
    }
  });

  // Subsonic Modal
  subsonicUrl.textContent = `${window.location.protocol}//${window.location.host}/rest`;
  btnSubsonicModal.addEventListener("click", () => subsonicModal.classList.remove("hidden"));
  btnCloseModal.addEventListener("click", () => subsonicModal.classList.add("hidden"));
  btnModalOk.addEventListener("click", () => subsonicModal.classList.add("hidden"));

  // Initial load
  loadTracks();
});

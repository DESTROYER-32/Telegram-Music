document.addEventListener("DOMContentLoaded", () => {
  const audio = document.getElementById("audio-engine") || document.getElementById("global-audio");
  if (!audio) return;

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

  // Hero views
  const nowCover = document.getElementById("now-cover");
  const nowTitle = document.getElementById("now-title");
  const nowArtist = document.getElementById("now-artist");
  const nowAlbum = document.getElementById("now-album");
  const formatBadge = document.getElementById("format-badge");

  // Dock views
  const dockTitle = document.getElementById("dock-title");
  const dockArtist = document.getElementById("dock-artist");

  // Queue container
  const queueContainer = document.getElementById("queue-container");
  const queueCount = document.getElementById("queue-count");
  const searchInput = document.getElementById("search-input");

  let queue = [];
  let currentIndex = -1;
  let isShuffle = false;
  let isRepeat = false;

  function fmtTime(sec) {
    if (!sec || isNaN(sec)) return "0:00";
    const m = Math.floor(sec / 60);
    const s = Math.floor(sec % 60);
    return `${m}:${s < 10 ? "0" : ""}${s}`;
  }

  async function loadLibrary() {
    try {
      const res = await fetch("/api/tracks");
      queue = await res.json();
      renderQueue(queue);
      if (queue.length > 0 && currentIndex === -1) {
        setTrack(0, false);
      }
    } catch (e) {
      console.error("Failed to load tracks:", e);
    }
  }

  function renderQueue(tracks) {
    if (queueCount) queueCount.textContent = `${tracks.length} tracks`;
    if (!queueContainer) return;

    queueContainer.innerHTML = "";
    if (!tracks.length) {
      queueContainer.innerHTML = `<div class="p-4 text-center text-xs text-zinc-500">No tracks found.</div>`;
      return;
    }

    tracks.forEach((t, idx) => {
      const item = document.createElement("div");
      item.className = `p-2 rounded-xl flex items-center space-x-3 cursor-pointer hover:bg-zinc-800/60 transition group ${idx === currentIndex ? 'bg-purple-600/15 border border-purple-500/30' : ''}`;
      
      const fmt = (t.suffix || 'mp3').toUpperCase();
      const isFlac = fmt === 'FLAC';
      
      item.innerHTML = `
        <img src="/rest/getCoverArt?id=${t.id}" class="w-10 h-10 rounded-lg bg-zinc-800 object-cover flex-shrink-0" onerror="this.src='/rest/getCoverArt?id=default'">
        <div class="truncate flex-1">
          <div class="text-xs font-semibold text-white truncate ${idx === currentIndex ? 'text-purple-300' : ''}">${t.title}</div>
          <div class="text-[11px] text-zinc-400 truncate">${t.artist_name || 'Unknown'}</div>
        </div>
        <span class="text-[9px] font-mono px-1.5 py-0.5 rounded ${isFlac ? 'bg-purple-500/20 text-purple-300' : 'bg-zinc-800 text-zinc-400'}">${fmt}</span>
      `;

      item.addEventListener("click", () => setTrack(idx, true));
      queueContainer.appendChild(item);
    });
  }

  function setTrack(idx, autoPlay = true) {
    if (idx < 0 || idx >= queue.length) return;
    currentIndex = idx;
    const t = queue[currentIndex];

    audio.src = `/api/stream/${t.id}`;
    if (autoPlay) {
      audio.play().catch(e => console.warn("Auto-play blocked or failed:", e));
    }

    // Update displays
    if (nowTitle) nowTitle.textContent = t.title;
    if (nowArtist) nowArtist.textContent = t.artist_name || "Unknown Artist";
    if (nowAlbum) nowAlbum.textContent = t.album_name || "Singles";
    if (nowCover) nowCover.src = `/rest/getCoverArt?id=${t.id}`;
    if (formatBadge) formatBadge.textContent = (t.suffix || "flac").toUpperCase();

    if (dockTitle) dockTitle.textContent = t.title;
    if (dockArtist) dockArtist.textContent = t.artist_name || "Unknown Artist";
    if (t.duration && timeTotal) timeTotal.textContent = fmtTime(t.duration);

    // Re-render queue highlight
    if (queueContainer) {
      const children = queueContainer.children;
      for (let i = 0; i < children.length; i++) {
        if (i === currentIndex) {
          children[i].classList.add("bg-purple-600/15", "border", "border-purple-500/30");
        } else {
          children[i].classList.remove("bg-purple-600/15", "border", "border-purple-500/30");
        }
      }
    }
  }

  if (playBtn) {
    playBtn.addEventListener("click", () => {
      if (!audio.src && queue.length > 0) {
        setTrack(0, true);
        return;
      }
      if (audio.paused) {
        audio.play().catch(e => console.warn("Play error:", e));
      } else {
        audio.pause();
      }
    });
  }

  audio.addEventListener("play", () => {
    if (playIcon) playIcon.className = "fa-solid fa-pause text-sm";
  });

  audio.addEventListener("playing", () => {
    if (playIcon) playIcon.className = "fa-solid fa-pause text-sm";
  });

  audio.addEventListener("waiting", () => {
    if (playIcon) playIcon.className = "fa-solid fa-spinner fa-spin text-sm";
  });

  audio.addEventListener("pause", () => {
    if (playIcon) playIcon.className = "fa-solid fa-play ml-0.5 text-sm";
  });

  audio.addEventListener("loadedmetadata", () => {
    if (audio.duration && timeTotal) {
      timeTotal.textContent = fmtTime(audio.duration);
    }
  });

  audio.addEventListener("error", (e) => {
    console.error("Audio playback error:", audio.error);
    if (playIcon) playIcon.className = "fa-solid fa-circle-exclamation text-sm text-red-400";
  });

  audio.addEventListener("timeupdate", () => {
    if (!audio.duration) return;
    const pct = (audio.currentTime / audio.duration) * 100;
    if (progressBar) progressBar.style.width = pct + "%";
    if (timeCurrent) timeCurrent.textContent = fmtTime(audio.currentTime);
    if (timeTotal) timeTotal.textContent = fmtTime(audio.duration);
  });

  if (progressContainer) {
    progressContainer.addEventListener("click", (e) => {
      const rect = progressContainer.getBoundingClientRect();
      const pos = (e.clientX - rect.left) / rect.width;
      if (audio.duration) audio.currentTime = pos * audio.duration;
    });
  }

  if (prevBtn) {
    prevBtn.addEventListener("click", () => {
      if (currentIndex > 0) setTrack(currentIndex - 1, true);
    });
  }

  if (nextBtn) {
    nextBtn.addEventListener("click", () => {
      if (isShuffle) {
        setTrack(Math.floor(Math.random() * queue.length), true);
      } else if (currentIndex < queue.length - 1) {
        setTrack(currentIndex + 1, true);
      } else if (isRepeat && queue.length > 0) {
        setTrack(0, true);
      }
    });
  }

  audio.addEventListener("ended", () => {
    if (isRepeat) {
      audio.currentTime = 0;
      audio.play();
    } else if (nextBtn) {
      nextBtn.click();
    }
  });

  if (shuffleBtn) {
    shuffleBtn.addEventListener("click", () => {
      isShuffle = !isShuffle;
      shuffleBtn.classList.toggle("text-purple-400", isShuffle);
    });
  }

  if (repeatBtn) {
    repeatBtn.addEventListener("click", () => {
      isRepeat = !isRepeat;
      repeatBtn.classList.toggle("text-purple-400", isRepeat);
    });
  }

  if (volSlider) {
    volSlider.addEventListener("input", (e) => {
      audio.volume = e.target.value;
      if (volIcon) {
        volIcon.className = "fa-solid " + (audio.volume == 0 ? "fa-volume-xmark" : audio.volume < 0.5 ? "fa-volume-low" : "fa-volume-high");
      }
    });
  }

  if (muteBtn) {
    muteBtn.addEventListener("click", () => {
      audio.muted = !audio.muted;
      if (volIcon) {
        volIcon.className = "fa-solid " + (audio.muted ? "fa-volume-xmark" : audio.volume < 0.5 ? "fa-volume-low" : "fa-volume-high");
      }
    });
  }

  if (searchInput) {
    let timer = null;
    searchInput.addEventListener("input", (e) => {
      clearTimeout(timer);
      const q = e.target.value.toLowerCase().trim();
      timer = setTimeout(() => {
        if (!q) {
          renderQueue(queue);
          return;
        }
        const filtered = queue.filter(t =>
          (t.title && t.title.toLowerCase().includes(q)) ||
          (t.artist_name && t.artist_name.toLowerCase().includes(q))
        );
        renderQueue(filtered);
      }, 200);
    });
  }

  loadLibrary();
});

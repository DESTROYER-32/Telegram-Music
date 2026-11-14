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

  // Waveform elements
  const waveformCanvas = document.getElementById("waveform-canvas");
  const waveformContainer = document.getElementById("waveform-container");
  const waveformTooltip = document.getElementById("waveform-tooltip");
  const timeCurrent = document.getElementById("time-current");
  const timeTotal = document.getElementById("time-total");

  // Hero & Vinyl views
  const vinylAssembly = document.getElementById("vinyl-assembly");
  const vinylLabelImg = document.getElementById("vinyl-label-img");
  const nowCover = document.getElementById("now-cover");
  const nowTitle = document.getElementById("now-title");
  const nowArtist = document.getElementById("now-artist");
  const nowAlbum = document.getElementById("now-album");
  const formatBadge = document.getElementById("format-badge");

  // Dock views
  const dockTitle = document.getElementById("dock-title");
  const dockArtist = document.getElementById("dock-artist");
  const dockThumb = document.getElementById("dock-thumb");

  // Queue container
  const queueContainer = document.getElementById("queue-container");
  const queueCount = document.getElementById("queue-count");
  const searchInput = document.getElementById("search-input");
  const qTabAll = document.getElementById("q-tab-all");
  const qTabFlac = document.getElementById("q-tab-flac");

  // Views & Tabs
  const tabArtBtn = document.getElementById("tab-art-btn");
  const tabLyricsBtn = document.getElementById("tab-lyrics-btn");
  const viewArtwork = document.getElementById("view-artwork");
  const viewLyrics = document.getElementById("view-lyrics");
  const lyricsBadge = document.getElementById("lyrics-badge");
  const lyricsContainer = document.getElementById("lyrics-scroll-container");

  let fullLibrary = [];
  let queue = [];
  let currentIndex = -1;
  let isShuffle = false;
  let isRepeat = false;
  let filterFlacOnly = false;

  // Lyrics state
  let currentLyrics = null;
  let activeLyricIdx = -1;

  // Waveform state
  let waveformBars = [];
  const TOTAL_BARS = 85;

  function fmtTime(sec) {
    if (!sec || isNaN(sec)) return "0:00";
    const m = Math.floor(sec / 60);
    const s = Math.floor(sec % 60);
    return `${m}:${s < 10 ? "0" : ""}${s}`;
  }

  // --- Generate Deterministic Waveform Profile for Song ---
  function generateWaveformProfile(trackId) {
    let seed = 0;
    if (trackId) {
      for (let i = 0; i < trackId.length; i++) {
        seed = (seed * 31 + trackId.charCodeAt(i)) & 0xffffffff;
      }
    }
    const bars = [];
    let prev = 0.45;
    for (let i = 0; i < TOTAL_BARS; i++) {
      // Pseudo random walk with envelope
      seed = (seed * 9301 + 49297) % 233280;
      const rnd = seed / 233280.0;
      // Envelope shaping: lower at start and end
      const envelope = Math.sin((i / TOTAL_BARS) * Math.PI);
      const val = 0.2 + (0.8 * rnd * envelope) + (prev * 0.15);
      bars.push(Math.min(1.0, Math.max(0.15, val)));
      prev = val;
    }
    return bars;
  }

  // --- Draw Waveform Canvas ---
  function drawWaveform() {
    if (!waveformCanvas) return;
    const ctx = waveformCanvas.getContext("2d");
    const width = waveformCanvas.clientWidth || 400;
    const height = waveformCanvas.clientHeight || 32;

    if (waveformCanvas.width !== width || waveformCanvas.height !== height) {
      waveformCanvas.width = width;
      waveformCanvas.height = height;
    }

    ctx.clearRect(0, 0, width, height);

    const progress = (audio && audio.duration) ? (audio.currentTime / audio.duration) : 0;
    const barWidth = width / TOTAL_BARS;
    const gap = 1.8;
    const actualWidth = Math.max(1.5, barWidth - gap);

    for (let i = 0; i < TOTAL_BARS; i++) {
      const barHeight = Math.max(3, waveformBars[i] * height * 0.9);
      const x = i * barWidth;
      const y = (height - barHeight) / 2;
      const isPlayed = (i / TOTAL_BARS) <= progress;

      if (isPlayed) {
        // Gradient fill for played bars: neon violet to pink
        const grad = ctx.createLinearGradient(0, y, 0, y + barHeight);
        grad.addColorStop(0, "#C084FC");
        grad.addColorStop(1, "#EC4899");
        ctx.fillStyle = grad;
      } else {
        // Dim zinc fill for unplayed
        ctx.fillStyle = "#3F3F46";
      }

      // Rounded rectangle
      ctx.beginPath();
      const radius = 1.5;
      ctx.roundRect ? ctx.roundRect(x, y, actualWidth, barHeight, radius) : ctx.rect(x, y, actualWidth, barHeight);
      ctx.fill();
    }
  }

  // Waveform Click to Seek & Hover Tooltip
  if (waveformContainer && waveformCanvas) {
    waveformContainer.addEventListener("mousemove", (e) => {
      const rect = waveformContainer.getBoundingClientRect();
      const pos = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
      if (waveformTooltip && audio.duration) {
        waveformTooltip.classList.remove("hidden");
        waveformTooltip.style.left = `${pos * 100}%`;
        waveformTooltip.textContent = fmtTime(pos * audio.duration);
      }
    });

    waveformContainer.addEventListener("mouseleave", () => {
      if (waveformTooltip) waveformTooltip.classList.add("hidden");
    });

    waveformContainer.addEventListener("click", (e) => {
      const rect = waveformContainer.getBoundingClientRect();
      const pos = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
      if (audio.duration) {
        audio.currentTime = pos * audio.duration;
        drawWaveform();
      }
    });
  }

  // --- View Tab Toggling ---
  if (tabArtBtn && tabLyricsBtn && viewArtwork && viewLyrics) {
    tabArtBtn.addEventListener("click", () => {
      tabArtBtn.className = "px-3.5 py-1.5 rounded-lg text-xs font-medium text-white bg-zinc-800 shadow flex items-center space-x-1.5";
      tabLyricsBtn.className = "px-3.5 py-1.5 rounded-lg text-xs font-medium text-zinc-400 hover:text-white transition flex items-center space-x-1.5";
      viewArtwork.classList.remove("hidden");
      viewArtwork.classList.add("flex");
      viewLyrics.classList.add("hidden");
      viewLyrics.classList.remove("flex");
    });

    tabLyricsBtn.addEventListener("click", () => {
      tabLyricsBtn.className = "px-3.5 py-1.5 rounded-lg text-xs font-medium text-white bg-zinc-800 shadow flex items-center space-x-1.5";
      tabArtBtn.className = "px-3.5 py-1.5 rounded-lg text-xs font-medium text-zinc-400 hover:text-white transition flex items-center space-x-1.5";
      viewLyrics.classList.remove("hidden");
      viewLyrics.classList.add("flex");
      viewArtwork.classList.add("hidden");
      viewArtwork.classList.remove("flex");
      scrollToActiveLyric();
    });
  }

  // --- Queue Filter Tabs ---
  if (qTabAll && qTabFlac) {
    qTabAll.addEventListener("click", () => {
      filterFlacOnly = false;
      qTabAll.className = "px-2.5 py-1 rounded font-medium text-white bg-zinc-800";
      qTabFlac.className = "px-2.5 py-1 rounded font-medium text-zinc-400 hover:text-white transition";
      applyFilters();
    });
    qTabFlac.addEventListener("click", () => {
      filterFlacOnly = true;
      qTabFlac.className = "px-2.5 py-1 rounded font-medium text-white bg-zinc-800";
      qTabAll.className = "px-2.5 py-1 rounded font-medium text-zinc-400 hover:text-white transition";
      applyFilters();
    });
  }

  function applyFilters() {
    let list = fullLibrary;
    if (filterFlacOnly) {
      list = list.filter(t => (t.suffix || "").toLowerCase() === "flac");
    }
    const q = searchInput ? searchInput.value.toLowerCase().trim() : "";
    if (q) {
      list = list.filter(t =>
        (t.title && t.title.toLowerCase().includes(q)) ||
        (t.artist_name && t.artist_name.toLowerCase().includes(q))
      );
    }
    queue = list;
    renderQueue(queue);
  }

  async function loadLibrary() {
    try {
      const res = await fetch("/api/tracks");
      fullLibrary = await res.json();
      queue = [...fullLibrary];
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
      queueContainer.innerHTML = `<div class="p-6 text-center text-xs text-zinc-500">No tracks match your filter.</div>`;
      return;
    }

    tracks.forEach((t, idx) => {
      const item = document.createElement("div");
      item.className = `p-2 rounded-xl flex items-center space-x-3 cursor-pointer hover:bg-zinc-800/60 transition group ${idx === currentIndex ? 'bg-purple-600/15 border border-purple-500/30' : ''}`;
      
      const fmt = (t.suffix || 'mp3').toUpperCase();
      const isFlac = fmt === 'FLAC';
      
      item.innerHTML = `
        <img src="/rest/getCoverArt?id=${t.id}" class="w-9 h-9 rounded-lg bg-zinc-800 object-cover flex-shrink-0" onerror="this.src='/rest/getCoverArt?id=default'">
        <div class="truncate flex-1 min-w-0">
          <div class="text-xs font-semibold text-white truncate ${idx === currentIndex ? 'text-purple-300' : ''}">${t.title}</div>
          <div class="text-[11px] text-zinc-400 truncate">${t.artist_name || 'Unknown'}</div>
        </div>
        <span class="text-[9px] font-mono px-1.5 py-0.5 rounded ${isFlac ? 'bg-purple-500/20 text-purple-300 border border-purple-500/30' : 'bg-zinc-800 text-zinc-400'}">${fmt}</span>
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

    // Generate waveform
    waveformBars = generateWaveformProfile(t.id);
    drawWaveform();

    // Update displays
    const coverUrl = `/rest/getCoverArt?id=${t.id}`;
    if (nowTitle) nowTitle.textContent = t.title;
    if (nowArtist) nowArtist.textContent = t.artist_name || "Unknown Artist";
    if (nowAlbum) nowAlbum.textContent = t.album_name || "Singles";
    if (nowCover) nowCover.src = coverUrl;
    if (vinylLabelImg) vinylLabelImg.src = coverUrl;
    if (dockThumb) dockThumb.src = coverUrl;
    if (formatBadge) formatBadge.textContent = (t.suffix || "flac").toUpperCase();

    if (dockTitle) dockTitle.textContent = t.title;
    if (dockArtist) dockArtist.textContent = t.artist_name || "Unknown Artist";
    if (t.duration && timeTotal) timeTotal.textContent = fmtTime(t.duration);

    // Queue highlight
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

    // Load lyrics
    loadTrackLyrics(t.id);
  }

  async function loadTrackLyrics(trackId) {
    currentLyrics = null;
    activeLyricIdx = -1;
    if (lyricsBadge) lyricsBadge.classList.add("hidden");
    if (lyricsContainer) {
      lyricsContainer.innerHTML = `
        <div class="text-center py-20 text-zinc-500 text-sm">
          <i class="fa-solid fa-spinner fa-spin text-lg mb-2 text-pink-400"></i>
          <div>Loading lyrics...</div>
        </div>
      `;
    }

    try {
      const res = await fetch(`/api/tracks/${trackId}/lyrics`);
      const data = await res.json();
      currentLyrics = data;

      if (!lyricsContainer) return;

      if (data.synced && data.structured && data.structured.length > 0) {
        if (lyricsBadge) {
          lyricsBadge.classList.remove("hidden");
          lyricsBadge.classList.add("flex");
        }
        let html = "";
        data.structured.forEach((line, i) => {
          html += `
            <p id="lyric-line-${i}" 
               data-start="${line.start}"
               onclick="seekToLyric(${line.start / 1000})"
               class="lyric-line text-lg font-medium text-zinc-500 hover:text-zinc-200 transition-all duration-200 cursor-pointer py-1.5 select-none">
              ${line.value || "♪"}
            </p>
          `;
        });
        lyricsContainer.innerHTML = html;
      } else if (data.plain_lyrics) {
        let lines = data.plain_lyrics.split("\n");
        let html = "";
        lines.forEach(l => {
          html += `<p class="text-base text-zinc-300 py-1 leading-relaxed">${l || " "}</p>`;
        });
        lyricsContainer.innerHTML = html;
      } else {
        lyricsContainer.innerHTML = `
          <div class="text-center py-20 text-zinc-500 text-sm">
            <i class="fa-solid fa-compact-disc text-2xl text-zinc-600 mb-2"></i>
            <div>No lyrics available for this track.</div>
          </div>
        `;
      }
    } catch (e) {
      if (lyricsContainer) {
        lyricsContainer.innerHTML = `<div class="text-center py-20 text-zinc-500 text-sm">Could not load lyrics.</div>`;
      }
    }
  }

  // Seek on lyric line click
  window.seekToLyric = function(sec) {
    if (audio && !isNaN(sec)) {
      audio.currentTime = sec;
      if (audio.paused) audio.play();
      drawWaveform();
    }
  };

  function updateActiveLyric() {
    if (!currentLyrics || !currentLyrics.synced || !currentLyrics.structured || !lyricsContainer) return;
    const currentMs = audio.currentTime * 1000;
    const lines = currentLyrics.structured;

    let newIdx = -1;
    for (let i = 0; i < lines.length; i++) {
      if (currentMs >= lines[i].start) {
        newIdx = i;
      } else {
        break;
      }
    }

    if (newIdx !== activeLyricIdx) {
      if (activeLyricIdx >= 0) {
        const oldEl = document.getElementById(`lyric-line-${activeLyricIdx}`);
        if (oldEl) {
          oldEl.className = "lyric-line text-lg font-medium text-zinc-500 hover:text-zinc-200 transition-all duration-200 cursor-pointer py-1.5 select-none";
        }
      }

      activeLyricIdx = newIdx;

      if (activeLyricIdx >= 0) {
        const newEl = document.getElementById(`lyric-line-${activeLyricIdx}`);
        if (newEl) {
          newEl.className = "lyric-line text-2xl font-bold text-white scale-105 transition-all duration-200 cursor-pointer py-2 select-none text-pink-400";
          scrollToActiveLyric();
        }
      }
    }
  }

  function scrollToActiveLyric() {
    if (activeLyricIdx >= 0 && lyricsContainer) {
      const activeEl = document.getElementById(`lyric-line-${activeLyricIdx}`);
      if (activeEl) {
        activeEl.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    }
  }

  // --- Audio Event Listeners & Vinyl Turntable States ---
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
    if (vinylAssembly) {
      vinylAssembly.classList.remove("stopped", "paused");
      vinylAssembly.classList.add("playing");
    }
  });

  audio.addEventListener("playing", () => {
    if (playIcon) playIcon.className = "fa-solid fa-pause text-sm";
    if (vinylAssembly) {
      vinylAssembly.classList.remove("stopped", "paused");
      vinylAssembly.classList.add("playing");
    }
  });

  audio.addEventListener("waiting", () => {
    if (playIcon) playIcon.className = "fa-solid fa-spinner fa-spin text-sm";
  });

  audio.addEventListener("pause", () => {
    if (playIcon) playIcon.className = "fa-solid fa-play ml-0.5 text-sm";
    if (vinylAssembly) {
      vinylAssembly.classList.remove("playing");
      vinylAssembly.classList.add("paused");
    }
  });

  audio.addEventListener("loadedmetadata", () => {
    if (audio.duration && timeTotal) {
      timeTotal.textContent = fmtTime(audio.duration);
    }
    drawWaveform();
  });

  audio.addEventListener("error", (e) => {
    console.error("Audio playback error:", audio.error);
    if (playIcon) playIcon.className = "fa-solid fa-circle-exclamation text-sm text-red-400";
    if (vinylAssembly) {
      vinylAssembly.classList.remove("playing");
      vinylAssembly.classList.add("stopped");
    }
  });

  audio.addEventListener("timeupdate", () => {
    if (!audio.duration) return;
    if (timeCurrent) timeCurrent.textContent = fmtTime(audio.currentTime);
    if (timeTotal) timeTotal.textContent = fmtTime(audio.duration);

    // Redraw waveform progress
    drawWaveform();

    // Highlight synchronized karaoke lyrics
    updateActiveLyric();
  });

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
      shuffleBtn.classList.toggle("text-zinc-500", !isShuffle);
    });
  }

  if (repeatBtn) {
    repeatBtn.addEventListener("click", () => {
      isRepeat = !isRepeat;
      repeatBtn.classList.toggle("text-purple-400", isRepeat);
      repeatBtn.classList.toggle("text-zinc-500", !isRepeat);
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
    searchInput.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(applyFilters, 150);
    });
  }

  window.addEventListener("resize", drawWaveform);

  loadLibrary();
});
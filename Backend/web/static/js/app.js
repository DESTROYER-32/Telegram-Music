document.addEventListener("DOMContentLoaded", () => {
  function escapeHtml(str) {
    if (str === null || str === undefined) return "";
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#039;");
  }

  const audio = document.getElementById("audio-engine");
  if (!audio) return;

  // --- Controls & Elements ---
  const playBtn = document.getElementById("btn-play");
  const playIcon = document.getElementById("play-icon");
  const prevBtn = document.getElementById("btn-prev");
  const nextBtn = document.getElementById("btn-next");
  const shuffleBtn = document.getElementById("btn-shuffle");
  const repeatBtn = document.getElementById("btn-repeat");
  const muteBtn = document.getElementById("btn-mute");
  const volIcon = document.getElementById("vol-icon");
  const volSlider = document.getElementById("volume-slider");

  // Scrubber & Waveform
  const waveformCanvas = document.getElementById("waveform-canvas");
  const waveformContainer = document.getElementById("waveform-container");
  const waveformTooltip = document.getElementById("waveform-tooltip");
  const timeCurrent = document.getElementById("time-current");
  const timeTotal = document.getElementById("time-total");

  // Dock Elements
  const dockThumb = document.getElementById("dock-thumb");
  const dockTitle = document.getElementById("dock-title");
  const dockArtist = document.getElementById("dock-artist");
  const dockBtnLike = document.getElementById("dock-btn-like");
  const formatBadge = document.getElementById("format-badge");

  // Visualizer / Vinyl / Lyrics
  const vinylAssembly = document.getElementById("vinyl-assembly");
  const vinylLabelImg = document.getElementById("vinyl-label-img");
  const nowCover = document.getElementById("now-cover");
  const nowTitle = document.getElementById("now-title");
  const nowArtist = document.getElementById("now-artist");
  const lyricsContainer = document.getElementById("lyrics-scroll-container");

  // Drawers
  const drawerQueue = document.getElementById("drawer-queue");
  const drawerViz = document.getElementById("drawer-visualizer");
  const queueContainer = document.getElementById("queue-container");
  const queueBadgeCount = document.getElementById("queue-badge-count");

  // State Variables
  let fullLibrary = [];
  window.fullLibrary = fullLibrary;
  window.renderedLibraryTracks = fullLibrary;
  let queue = [];
  let currentIndex = -1;
  let isShuffle = false;
  let isRepeat = false;
  let currentLyrics = null;
  let activeLyricIdx = -1;
  let currentStarredIds = new Set();
  let userPlaylists = [];

  // Waveform state
  let waveformBars = [];
  const TOTAL_BARS = 65;

  function fmtTime(sec) {
    if (!sec || isNaN(sec)) return "0:00";
    const m = Math.floor(sec / 60);
    const s = Math.floor(sec % 60);
    return `${m}:${s < 10 ? "0" : ""}${s}`;
  }

  // --- Toast Notification Helper ---
  function showToast(msg, type = "info") {
    let container = document.getElementById("toast-container");
    if (!container) {
      container = document.createElement("div");
      container.id = "toast-container";
      container.className = "fixed bottom-24 right-6 z-50 flex flex-col space-y-2 pointer-events-none";
      document.body.appendChild(container);
    }
    const t = document.createElement("div");
    const isErr = type === "error";
    t.className = `px-4 py-2.5 rounded-xl shadow-xl text-xs font-medium flex items-center space-x-2 transition-all duration-300 pointer-events-auto ${
      isErr ? "bg-rose-500/90 text-white border border-rose-400" : "bg-zinc-800/90 text-zinc-100 border border-zinc-700"
    }`;
    t.innerHTML = `<i class="fa-solid ${isErr ? 'fa-circle-exclamation text-white' : 'fa-circle-info text-purple-400'}"></i><span>${escapeHtml(msg)}</span>`;
    container.appendChild(t);
    setTimeout(() => {
      t.style.opacity = "0";
      setTimeout(() => t.remove(), 300);
    }, 4000);
  }
  window.showToast = showToast;

  // --- Native ReplayGain & Volume Engine ---
  let userVolume = 1.0;

  function updateEffectiveVolume(track) {
    let baseVol = userVolume;
    if (volSlider) {
      const v = parseFloat(volSlider.value);
      if (!isNaN(v)) baseVol = v;
    }
    userVolume = baseVol;

    let mult = 1.0;
    if (track && track.replaygain_track_gain != null) {
      mult = Math.min(2.0, Math.max(0.2, Math.pow(10, track.replaygain_track_gain / 20)));
    }
    audio.volume = Math.max(0, Math.min(1.0, baseVol * mult));
  }

  // --- LocalStorage Player State Keys (Scoped per user profile) ---
  const currentUser = (window.TG_CURRENT_USER || "guest").toLowerCase().trim() || "guest";
  const STORAGE_KEY_QUEUE = `tgmusic_${currentUser}_queue`;
  const STORAGE_KEY_INDEX = `tgmusic_${currentUser}_current_index`;
  const STORAGE_KEY_POS = `tgmusic_${currentUser}_playback_pos`;
  const STORAGE_KEY_TRACK = `tgmusic_${currentUser}_current_track`;
  const STORAGE_KEY_VOLUME = `tgmusic_${currentUser}_volume`;

  function savePlayerState() {
    try {
      if (queue && queue.length) {
        localStorage.setItem(STORAGE_KEY_QUEUE, JSON.stringify(queue.slice(0, 150)));
      }
      localStorage.setItem(STORAGE_KEY_INDEX, String(currentIndex));
      if (currentIndex >= 0 && queue[currentIndex]) {
        localStorage.setItem(STORAGE_KEY_TRACK, JSON.stringify(queue[currentIndex]));
      }
      if (audio && !isNaN(audio.currentTime) && audio.currentTime > 0) {
        localStorage.setItem(STORAGE_KEY_POS, String(Math.floor(audio.currentTime)));
      }
      if (volSlider) {
        localStorage.setItem(STORAGE_KEY_VOLUME, volSlider.value);
      }
    } catch (_) {}
  }

  function restorePlayerState() {
    try {
      const savedQueue = localStorage.getItem(STORAGE_KEY_QUEUE);
      const savedIdx = localStorage.getItem(STORAGE_KEY_INDEX);
      const savedPos = localStorage.getItem(STORAGE_KEY_POS);
      const savedTrack = localStorage.getItem(STORAGE_KEY_TRACK);
      const savedVol = localStorage.getItem(STORAGE_KEY_VOLUME);

      if (savedVol !== null && volSlider) {
        const v = parseFloat(savedVol);
        if (!isNaN(v) && v >= 0 && v <= 1) {
          volSlider.value = v;
          userVolume = v;
          audio.volume = v;
          if (volIcon) {
            if (v === 0) volIcon.className = "fa-solid fa-volume-xmark";
            else if (v < 0.5) volIcon.className = "fa-solid fa-volume-low";
            else volIcon.className = "fa-solid fa-volume-high";
          }
        }
      }

      if (savedQueue) {
        try {
          queue = JSON.parse(savedQueue) || [];
        } catch (_) {
          queue = [];
        }
      }
      if (!queue.length && savedTrack) {
        try {
          const t = JSON.parse(savedTrack);
          if (t && t.id) queue = [t];
        } catch (_) {}
      }

      const idx = savedIdx !== null ? parseInt(savedIdx, 10) : 0;
      if (queue.length > 0 && idx >= 0 && idx < queue.length) {
        // Restore last played track into player dock without autoplaying
        window.setTrack(idx, false);

        if (savedPos) {
          const pos = parseFloat(savedPos);
          if (!isNaN(pos) && pos > 0) {
            audio.currentTime = pos;
            if (timeCurrent) timeCurrent.textContent = fmtTime(pos);
            drawWaveform();
          }
        }
      }
      renderQueue();
    } catch (e) {
      console.debug("Restore player state error:", e);
    }
  }

  // --- Dynamic Waveform Generation ---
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
      seed = (seed * 9301 + 49297) % 233280;
      const rnd = seed / 233280.0;
      const envelope = Math.sin((i / TOTAL_BARS) * Math.PI);
      const val = 0.2 + (0.75 * rnd * envelope) + (prev * 0.15);
      bars.push(Math.min(1.0, Math.max(0.15, val)));
      prev = val;
    }
    return bars;
  }

  function drawWaveform() {
    if (!waveformCanvas) return;
    const ctx = waveformCanvas.getContext("2d");
    const width = waveformCanvas.clientWidth || 360;
    const height = waveformCanvas.clientHeight || 24;

    if (waveformCanvas.width !== width || waveformCanvas.height !== height) {
      waveformCanvas.width = width;
      waveformCanvas.height = height;
    }

    ctx.clearRect(0, 0, width, height);
    const progress = (audio && audio.duration) ? (audio.currentTime / audio.duration) : 0;
    const barWidth = width / TOTAL_BARS;
    const gap = 1.5;
    const actualWidth = Math.max(1.5, barWidth - gap);

    for (let i = 0; i < TOTAL_BARS; i++) {
      const barHeight = Math.max(3, waveformBars[i] * height * 0.9);
      const x = i * barWidth;
      const y = (height - barHeight) / 2;
      const isPlayed = (i / TOTAL_BARS) <= progress;

      if (isPlayed) {
        const grad = ctx.createLinearGradient(0, y, 0, y + barHeight);
        grad.addColorStop(0, "#C084FC");
        grad.addColorStop(1, "#EC4899");
        ctx.fillStyle = grad;
      } else {
        ctx.fillStyle = "#3F3F46";
      }

      ctx.beginPath();
      ctx.roundRect ? ctx.roundRect(x, y, actualWidth, barHeight, 1.5) : ctx.rect(x, y, actualWidth, barHeight);
      ctx.fill();
    }
  }

  // Waveform click to seek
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

  // --- Set Track & Playback ---
  window.setTrack = function(idx, autoPlay = true) {
    if (idx < 0 || idx >= queue.length) return;
    currentIndex = idx;
    const t = queue[currentIndex];

    // Native ReplayGain volume adjustment
    updateEffectiveVolume(t);

    // Direct stream endpoint
    audio.src = `/api/stream/${encodeURIComponent(t.id)}`;
    if (autoPlay) {
      const playPromise = audio.play();
      if (playPromise !== undefined) {
        playPromise.catch((e) => {
          console.warn("Autoplay notice:", e);
        });
      }
    }

    waveformBars = generateWaveformProfile(t.id);
    drawWaveform();

    // Update Dock
    const coverUrl = `/rest/getCoverArt?id=${encodeURIComponent(t.id)}`;
    if (dockTitle) dockTitle.textContent = t.title;
    if (dockArtist) dockArtist.textContent = t.artist_name || "Unknown Artist";
    if (dockThumb) dockThumb.src = coverUrl;
    if (nowTitle) nowTitle.textContent = t.title;
    if (nowArtist) nowArtist.textContent = t.artist_name || "Unknown Artist";
    if (nowCover) nowCover.src = coverUrl;
    if (vinylLabelImg) vinylLabelImg.src = coverUrl;
    if (formatBadge) formatBadge.textContent = (t.suffix || "FLAC").toUpperCase();
    if (t.duration && timeTotal) timeTotal.textContent = fmtTime(t.duration);

    updateLikeButtonState(t.id);

    // Media Session
    if ("mediaSession" in navigator) {
      navigator.mediaSession.metadata = new MediaMetadata({
        title: t.title,
        artist: t.artist_name || "Unknown Artist",
        album: t.album_name || "Singles",
        artwork: [{ src: coverUrl, sizes: "512x512", type: "image/jpeg" }],
      });
    }

    renderQueue();
    loadTrackLyrics(t.id);
    savePlayerState();
  };

  window.playTrackList = function(tracks, startIndex = 0) {
    if (!tracks || !tracks.length) return;
    queue = [...tracks];
    renderQueue();
    window.setTrack(startIndex, true);
    savePlayerState();
  };

  // --- Like / Starred Functions ---
  async function loadStarredList() {
    try {
      const res = await fetch("/api/starred");
      if (res.ok) {
        const data = await res.json();
        currentStarredIds = new Set((data.songs || []).map((s) => s.id));
        if (currentIndex >= 0 && queue[currentIndex]) {
          updateLikeButtonState(queue[currentIndex].id);
        }
      }
    } catch (e) {
      console.error("Failed to load starred:", e);
    }
  }

  function updateLikeButtonState(trackId) {
    if (!dockBtnLike) return;
    const isStarred = currentStarredIds.has(trackId);
    if (isStarred) {
      dockBtnLike.innerHTML = '<i class="fa-solid fa-heart text-pink-500"></i>';
    } else {
      dockBtnLike.innerHTML = '<i class="fa-regular fa-heart"></i>';
    }
  }

  window.toggleCurrentStar = async function() {
    if (currentIndex < 0 || !queue[currentIndex]) return;
    const t = queue[currentIndex];
    const isStarred = currentStarredIds.has(t.id);
    try {
      if (isStarred) {
        await fetch("/api/starred", {
          method: "DELETE",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ song_id: t.id }),
        });
        currentStarredIds.delete(t.id);
      } else {
        await fetch("/api/starred", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ song_id: t.id }),
        });
        currentStarredIds.add(t.id);
      }
      updateLikeButtonState(t.id);
    } catch (e) {
      console.error("Failed to toggle star:", e);
    }
  };

  // --- Lyrics Loader ---
  async function loadTrackLyrics(trackId) {
    currentLyrics = null;
    activeLyricIdx = -1;
    if (lyricsContainer) {
      lyricsContainer.innerHTML = '<div class="py-12 text-sm text-zinc-500"><i class="fa-solid fa-spinner fa-spin mr-2"></i>Loading synchronized lyrics...</div>';
    }
    try {
      const res = await fetch(`/api/tracks/${encodeURIComponent(trackId)}/lyrics`);
      if (res.ok) {
        const data = await res.json();
        currentLyrics = data;
        renderLyrics(data);
      } else if (lyricsContainer) {
        lyricsContainer.innerHTML = '<div class="py-12 text-sm text-zinc-500">No synchronized lyrics found for this track.</div>';
      }
    } catch (e) {
      if (lyricsContainer) {
        lyricsContainer.innerHTML = '<div class="py-12 text-sm text-zinc-500">Could not fetch lyrics.</div>';
      }
    }
  }

  function renderLyrics(lyricsData) {
    if (!lyricsContainer) return;
    if (lyricsData.synced && lyricsData.lines && lyricsData.lines.length) {
      lyricsContainer.innerHTML = lyricsData.lines
        .map((l, idx) => `<div id="lyric-${idx}" class="text-base font-semibold py-1.5 transition-colors cursor-pointer hover:text-white" onclick="seekToLyric(${l.time})">${escapeHtml(l.text || "♪")}</div>`)
        .join("");
    } else if (lyricsData.plain) {
      lyricsContainer.innerHTML = `<div class="whitespace-pre-line text-sm leading-relaxed">${escapeHtml(lyricsData.plain)}</div>`;
    } else {
      lyricsContainer.innerHTML = '<div class="py-12 text-sm text-zinc-500">No lyrics available.</div>';
    }
  }

  window.seekToLyric = function(timeSec) {
    if (audio && !isNaN(timeSec)) {
      audio.currentTime = timeSec;
      audio.play().catch(() => {});
    }
  };

  function updateActiveLyric(currentTime) {
    if (!currentLyrics || !currentLyrics.synced || !currentLyrics.lines) return;
    const lines = currentLyrics.lines;
    let found = -1;
    for (let i = 0; i < lines.length; i++) {
      if (lines[i].time <= currentTime) {
        found = i;
      } else {
        break;
      }
    }
    if (found !== activeLyricIdx && found >= 0) {
      if (activeLyricIdx >= 0) {
        const prevEl = document.getElementById(`lyric-${activeLyricIdx}`);
        if (prevEl) prevEl.className = "text-base font-semibold py-1.5 text-zinc-500 transition-colors cursor-pointer hover:text-white";
      }
      activeLyricIdx = found;
      const curEl = document.getElementById(`lyric-${activeLyricIdx}`);
      if (curEl) {
        curEl.className = "text-lg font-bold py-1.5 text-pink-400 scale-105 transition-all cursor-pointer";
        curEl.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    }
  }

  // --- Queue Render & Drawer ---
  function renderQueue() {
    if (queueBadgeCount) queueBadgeCount.textContent = `Queue (${queue.length})`;
    if (!queueContainer) return;

    if (!queue.length) {
      queueContainer.innerHTML = '<div class="text-center py-8 text-xs text-zinc-500">Queue is empty</div>';
      return;
    }

    queueContainer.innerHTML = queue
      .map((t, idx) => `
        <div onclick="setTrack(${idx}, true)" class="p-2 rounded-xl flex items-center space-x-2.5 cursor-pointer hover:bg-zinc-800/60 transition ${idx === currentIndex ? "bg-purple-600/20 border border-purple-500/30 text-purple-300" : "text-zinc-300"}">
          <img src="/rest/getCoverArt?id=${encodeURIComponent(t.id)}" class="w-8 h-8 rounded-lg bg-zinc-800 object-cover shrink-0" onerror="this.src='/rest/getCoverArt?id=default'">
          <div class="truncate flex-1 min-w-0">
            <div class="text-xs font-semibold truncate ${idx === currentIndex ? "text-purple-300" : "text-white"}">${escapeHtml(t.title)}</div>
            <div class="text-[10px] text-zinc-500 truncate">${escapeHtml(t.artist_name || "Unknown")}</div>
          </div>
          <span class="text-[9px] font-mono px-1.5 py-0.5 rounded bg-zinc-800 text-zinc-400 uppercase">${escapeHtml(t.suffix || "mp3")}</span>
        </div>
      `)
      .join("");
  }

  window.toggleQueueDrawer = function() {
    if (!drawerQueue) return;
    drawerQueue.classList.toggle("hidden");
    drawerQueue.classList.toggle("flex");
  };

  window.toggleVisualizerDrawer = function() {
    if (!drawerViz) return;
    drawerViz.classList.toggle("hidden");
    drawerViz.classList.toggle("flex");
  };

  window.setVizTab = function(tab) {
    const vVinyl = document.getElementById("viz-view-vinyl");
    const vLyrics = document.getElementById("viz-view-lyrics");
    const tVinyl = document.getElementById("viz-tab-vinyl");
    const tLyrics = document.getElementById("viz-tab-lyrics");

    if (tab === "vinyl") {
      vVinyl.classList.remove("hidden");
      vLyrics.classList.add("hidden");
      tVinyl.className = "px-4 py-1.5 rounded-lg text-xs font-medium text-white bg-zinc-800 shadow";
      tLyrics.className = "px-4 py-1.5 rounded-lg text-xs font-medium text-zinc-400 hover:text-white transition";
    } else {
      vLyrics.classList.remove("hidden");
      vLyrics.classList.add("flex");
      vVinyl.classList.add("hidden");
      tLyrics.className = "px-4 py-1.5 rounded-lg text-xs font-medium text-white bg-zinc-800 shadow";
      tVinyl.className = "px-4 py-1.5 rounded-lg text-xs font-medium text-zinc-400 hover:text-white transition";
    }
  };

  // --- Dynamic Stage Views ---
  const views = {
    home: document.getElementById("view-home"),
    albums: document.getElementById("view-albums"),
    artists: document.getElementById("view-artists"),
    library: document.getElementById("view-library"),
    detail: document.getElementById("view-detail"),
  };

  window.switchStageView = function(viewKey) {
    Object.keys(views).forEach((k) => {
      if (views[k]) views[k].classList.add("hidden");
    });
    if (views[viewKey]) views[viewKey].classList.remove("hidden");

    // Nav button active highlight
    ["home", "search", "library", "albums", "artists"].forEach((nav) => {
      const btn = document.getElementById(`nav-btn-${nav}`);
      if (btn) {
        if (nav === viewKey) {
          btn.className = "w-full flex items-center space-x-3.5 px-3.5 py-2.5 rounded-xl text-xs font-semibold text-white bg-zinc-900 border border-zinc-800 transition";
        } else {
          btn.className = "w-full flex items-center space-x-3.5 px-3.5 py-2.5 rounded-xl text-xs font-semibold text-zinc-400 hover:text-white hover:bg-zinc-900/60 transition";
        }
      }
    });

    if (viewKey === "albums") loadAllAlbums();
    if (viewKey === "artists") loadAllArtists();
    if (viewKey === "library") loadAllTracks();
    if (viewKey === "search") {
      views.library.classList.remove("hidden");
      const searchBox = document.getElementById("stage-search-input");
      if (searchBox) searchBox.focus();
    }
  };

  // --- Home Feed Loader ---
  async function loadHomeFeed() {
    try {
      const res = await fetch("/api/home");
      if (!res.ok) return;
      const data = await res.json();

      // Dynamic Greeting
      const hr = new Date().getHours();
      const greetingEl = document.getElementById("greeting-text");
      if (greetingEl) {
        if (hr < 12) greetingEl.textContent = "Good morning";
        else if (hr < 18) greetingEl.textContent = "Good afternoon";
        else greetingEl.textContent = "Good evening";
      }

      // Quick-play grid
      const qpGrid = document.getElementById("quick-play-grid");
      if (qpGrid && data.top_albums) {
        qpGrid.innerHTML = data.top_albums.slice(0, 6).map((alb) => `
          <div onclick="openAlbumDetail('${alb.id}')" class="glass-card p-2.5 rounded-xl flex items-center space-x-3 cursor-pointer group relative overflow-hidden">
            <img src="/rest/getCoverArt?id=${encodeURIComponent(alb.id)}" class="w-12 h-12 rounded-lg bg-zinc-800 object-cover shrink-0 shadow" onerror="this.src='/rest/getCoverArt?id=default'">
            <div class="truncate flex-1 min-w-0">
              <div class="text-xs font-bold text-white truncate">${escapeHtml(alb.title)}</div>
              <div class="text-[11px] text-zinc-400 truncate">${escapeHtml(alb.artist_name || "")}</div>
            </div>
            <button onclick="event.stopPropagation(); playAlbumDirect('${alb.id}')" class="play-overlay-btn w-9 h-9 rounded-full bg-purple-500 text-white flex items-center justify-center shadow-lg shadow-purple-500/30 hover:scale-110 mr-2 shrink-0">
              <i class="fa-solid fa-play ml-0.5 text-xs"></i>
            </button>
          </div>
        `).join("");
      }

      // Recently Added Carousel
      const recentCarousel = document.getElementById("home-recent-carousel");
      if (recentCarousel && data.recently_added) {
        recentCarousel.innerHTML = data.recently_added.map((t, idx) => `
          <div onclick="setTrackFromList(dataRecentlyAdded, ${idx})" class="glass-card p-3 rounded-2xl cursor-pointer group space-y-2.5">
            <div class="relative rounded-xl overflow-hidden aspect-square bg-zinc-800">
              <img src="/rest/getCoverArt?id=${encodeURIComponent(t.id)}" class="w-full h-full object-cover group-hover:scale-105 transition duration-300" onerror="this.src='/rest/getCoverArt?id=default'">
              <button class="play-overlay-btn absolute bottom-2 right-2 w-10 h-10 rounded-full bg-purple-500 text-white flex items-center justify-center shadow-lg shadow-purple-500/30 hover:scale-110">
                <i class="fa-solid fa-play ml-0.5 text-sm"></i>
              </button>
            </div>
            <div class="space-y-0.5 truncate">
              <div class="text-xs font-bold text-white truncate">${escapeHtml(t.title)}</div>
              <div class="text-[11px] text-zinc-400 truncate">${escapeHtml(t.artist_name || "Unknown")}</div>
            </div>
          </div>
        `).join("");
        window.dataRecentlyAdded = data.recently_added;
      }

      // Featured Albums Grid
      const albumsGrid = document.getElementById("home-albums-grid");
      if (albumsGrid && data.top_albums) {
        albumsGrid.innerHTML = data.top_albums.map((alb) => `
          <div onclick="openAlbumDetail('${alb.id}')" class="glass-card p-3 rounded-2xl cursor-pointer group space-y-2.5">
            <div class="relative rounded-xl overflow-hidden aspect-square bg-zinc-800">
              <img src="/rest/getCoverArt?id=${encodeURIComponent(alb.id)}" class="w-full h-full object-cover group-hover:scale-105 transition duration-300" onerror="this.src='/rest/getCoverArt?id=default'">
              <button onclick="event.stopPropagation(); playAlbumDirect('${alb.id}')" class="play-overlay-btn absolute bottom-2 right-2 w-10 h-10 rounded-full bg-purple-500 text-white flex items-center justify-center shadow-lg shadow-purple-500/30 hover:scale-110">
                <i class="fa-solid fa-play ml-0.5 text-sm"></i>
              </button>
            </div>
            <div class="space-y-0.5 truncate">
              <div class="text-xs font-bold text-white truncate">${escapeHtml(alb.title)}</div>
              <div class="text-[11px] text-zinc-400 truncate">${escapeHtml(alb.artist_name || "")}</div>
            </div>
          </div>
        `).join("");
      }

      // Popular Artists Grid
      const artistsGrid = document.getElementById("home-artists-grid");
      if (artistsGrid && data.popular_artists) {
        artistsGrid.innerHTML = data.popular_artists.map((art) => `
          <div onclick="openArtistDetail('${art.id}')" class="glass-card p-3 rounded-2xl cursor-pointer group text-center space-y-2.5">
            <div class="w-24 h-24 mx-auto rounded-full overflow-hidden bg-zinc-800 border-2 border-zinc-700/60 shadow-lg">
              <img src="/rest/getCoverArt?id=${encodeURIComponent(art.id)}" class="w-full h-full object-cover group-hover:scale-105 transition duration-300" onerror="this.src='/rest/getCoverArt?id=default'">
            </div>
            <div class="space-y-0.5 truncate">
              <div class="text-xs font-bold text-white truncate">${escapeHtml(art.name)}</div>
              <div class="text-[10px] text-zinc-400">${art.album_count || 1} albums</div>
            </div>
          </div>
        `).join("");
      }

      // Top Tracks Showcase
      const topTracksContainer = document.getElementById("home-top-tracks-container") || document.getElementById("home-flac-container");
      const topTracksList = data.top_tracks || data.flac_showcase || [];
      if (topTracksContainer && topTracksList.length > 0) {
        topTracksContainer.innerHTML = `
          <table class="w-full text-left text-xs text-zinc-400">
            <thead class="bg-zinc-900/90 uppercase text-[10px] text-zinc-500 border-b border-zinc-800">
              <tr>
                <th class="py-3 px-4 w-12 text-center">#</th>
                <th class="py-3 px-4">Title</th>
                <th class="py-3 px-4">Artist</th>
                <th class="py-3 px-4">Album</th>
                <th class="py-3 px-4 text-center">Format</th>
                <th class="py-3 px-4 text-right">Duration</th>
                <th class="py-3 px-4 text-center w-20">Play</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-zinc-800/40">
              ${topTracksList.map((t, idx) => {
                const fmt = (t.suffix || "mp3").toUpperCase();
                const badgeClass = fmt === "FLAC"
                  ? "bg-purple-500/20 text-purple-300 border border-purple-500/30 font-bold"
                  : "bg-zinc-800 text-zinc-300 border border-zinc-700/50 font-medium";
                return `
                <tr onclick="setTrackFromList(dataTopTracks, ${idx})" class="hover:bg-zinc-800/30 transition cursor-pointer">
                  <td class="py-2.5 px-4 text-center font-mono text-zinc-500">${idx + 1}</td>
                  <td class="py-2.5 px-4 font-semibold text-white truncate max-w-[200px]">${escapeHtml(t.title)}</td>
                  <td class="py-2.5 px-4 text-zinc-300 truncate max-w-[150px]">${escapeHtml(t.artist_name || "Unknown")}</td>
                  <td class="py-2.5 px-4 text-zinc-400 truncate max-w-[150px]">${escapeHtml(t.album_name || "Singles")}</td>
                  <td class="py-2.5 px-4 text-center"><span class="px-2 py-0.5 rounded text-[9px] font-mono ${badgeClass}">${escapeHtml(fmt)}</span></td>
                  <td class="py-2.5 px-4 text-right font-mono">${fmtTime(t.duration)}</td>
                  <td class="py-2.5 px-4 text-center"><i class="fa-solid fa-play text-zinc-400 hover:text-purple-400 text-xs"></i></td>
                </tr>
              `;
              }).join("")}
            </tbody>
          </table>
        `;
        window.dataTopTracks = topTracksList;
      } else if (topTracksContainer && topTracksList.length === 0) {
        const sec = document.getElementById("section-top-tracks");
        if (sec) sec.classList.add("hidden");
      }
    } catch (e) {
      console.error("Home feed error:", e);
    }
  }

  window.setTrackFromList = function(list, index) {
    if (typeof list === "string") {
      list = window[list] || (list === "fullLibrary" ? window.fullLibrary : null);
    }
    if (!list && window.renderedLibraryTracks) {
      list = window.renderedLibraryTracks;
    }
    if (!list && window.fullLibrary) {
      list = window.fullLibrary;
    }
    if (!list || index < 0 || index >= list.length) {
      console.warn("setTrackFromList: invalid list or index", list, index);
      return;
    }
    const clickedTrack = list[index];

    // If clicking on the exact track currently active in the player:
    if (currentIndex >= 0 && queue[currentIndex] && queue[currentIndex].id === clickedTrack.id) {
      if (audio.paused) {
        audio.play().catch((e) => console.warn("Play error:", e));
      } else {
        audio.pause();
      }
      return;
    }

    // If clicked track is already in the current queue, jump to it without duplicating!
    const existingQueueIdx = queue.findIndex((t) => t.id === clickedTrack.id);
    if (existingQueueIdx !== -1) {
      window.setTrack(existingQueueIdx, true);
      return;
    }

    // Otherwise, replace queue with this list and play
    queue = [...list];
    renderQueue();
    window.setTrack(index, true);
    savePlayerState();
  };

  window.playSingleTrack = function(track) {
    if (!track) return;
    if (currentIndex >= 0 && queue[currentIndex] && queue[currentIndex].id === track.id) {
      if (audio.paused) audio.play().catch(() => {});
      else audio.pause();
      return;
    }
    const existingIdx = queue.findIndex((t) => t.id === track.id);
    if (existingIdx !== -1) {
      window.setTrack(existingIdx, true);
      return;
    }
    queue.push(track);
    renderQueue();
    window.setTrack(queue.length - 1, true);
    savePlayerState();
  };

  window.addTrackToQueue = function(track) {
    if (!track) return;
    const existingIdx = queue.findIndex((t) => t.id === track.id);
    if (existingIdx !== -1) {
      return;
    }
    queue.push(track);
    renderQueue();
    savePlayerState();
  };

  // --- Detail Views: Album, Artist, Playlist ---
  window.openAlbumDetail = async function(albumId) {
    try {
      const res = await fetch(`/api/tracks?album_id=${encodeURIComponent(albumId)}`);
      if (!res.ok) return;
      const tracks = await res.json();
      if (!tracks.length) return;

      const first = tracks[0];
      const albTitle = first.album_name || "Album";
      const artName = first.artist_name || "Unknown Artist";
      const totalDur = tracks.reduce((acc, t) => acc + (t.duration || 0), 0);

      document.getElementById("detail-cover").src = `/rest/getCoverArt?id=${encodeURIComponent(albumId)}`;
      document.getElementById("detail-type-tag").textContent = "ALBUM";
      document.getElementById("detail-title").textContent = albTitle;
      document.getElementById("detail-meta").textContent = `${artName} • ${tracks.length} songs, ${Math.round(totalDur / 60)} min`;

      const tbody = document.getElementById("detail-tracks-body");
      tbody.innerHTML = tracks.map((t, idx) => `
        <tr onclick="setTrackFromList(currentDetailTracks, ${idx})" class="hover:bg-zinc-800/30 transition cursor-pointer">
          <td class="py-3 px-4 text-center font-mono text-zinc-500">${t.track_number || idx + 1}</td>
          <td class="py-3 px-4 font-semibold text-white">${escapeHtml(t.title)}</td>
          <td class="py-3 px-4 text-zinc-300">${escapeHtml(t.artist_name || artName)}</td>
          <td class="py-3 px-4 text-center"><span class="px-1.5 py-0.5 rounded text-[9px] font-mono uppercase bg-zinc-800 text-zinc-400">${escapeHtml(t.suffix || "mp3")}</span></td>
          <td class="py-3 px-4 text-right font-mono">${fmtTime(t.duration)}</td>
          <td class="py-3 px-4 text-center"><i class="fa-solid fa-play text-zinc-400 hover:text-purple-400 text-xs"></i></td>
        </tr>
      `).join("");

      window.currentDetailTracks = tracks;
      document.getElementById("detail-play-all-btn").onclick = () => window.playTrackList(tracks, 0);

      switchStageView("detail");
    } catch (e) {
      console.error("Open album error:", e);
    }
  };

  window.playAlbumDirect = async function(albumId) {
    try {
      const res = await fetch(`/api/tracks?album_id=${encodeURIComponent(albumId)}`);
      if (res.ok) {
        const tracks = await res.json();
        if (tracks.length) window.playTrackList(tracks, 0);
      }
    } catch (e) {
      console.error("Play album direct error:", e);
    }
  };

  window.openArtistDetail = async function(artistId) {
    try {
      const [artRes, albRes] = await Promise.all([
        fetch(`/api/artists/${encodeURIComponent(artistId)}/info`),
        fetch(`/api/albums?artist_id=${encodeURIComponent(artistId)}`),
      ]);
      const artData = artRes.ok ? await artRes.json() : {};
      const albums = albRes.ok ? await albRes.json() : [];

      const artName = (artData.artist && artData.artist.name) || "Artist";
      document.getElementById("detail-cover").src = `/rest/getCoverArt?id=${encodeURIComponent(artistId)}`;
      document.getElementById("detail-type-tag").textContent = "ARTIST";
      document.getElementById("detail-title").textContent = artName;
      document.getElementById("detail-meta").textContent = `${albums.length} releases in library`;

      // Fetch tracks by this artist
      const tracksRes = await fetch(`/api/tracks?q=${encodeURIComponent(artName)}&limit=100`);
      const tracks = tracksRes.ok ? await tracksRes.json() : [];

      const tbody = document.getElementById("detail-tracks-body");
      tbody.innerHTML = tracks.map((t, idx) => `
        <tr onclick="setTrackFromList(currentDetailTracks, ${idx})" class="hover:bg-zinc-800/30 transition cursor-pointer">
          <td class="py-3 px-4 text-center font-mono text-zinc-500">${idx + 1}</td>
          <td class="py-3 px-4 font-semibold text-white">${escapeHtml(t.title)}</td>
          <td class="py-3 px-4 text-zinc-300">${escapeHtml(t.album_name || "Singles")}</td>
          <td class="py-3 px-4 text-center"><span class="px-1.5 py-0.5 rounded text-[9px] font-mono uppercase bg-zinc-800 text-zinc-400">${escapeHtml(t.suffix || "mp3")}</span></td>
          <td class="py-3 px-4 text-right font-mono">${fmtTime(t.duration)}</td>
          <td class="py-3 px-4 text-center"><i class="fa-solid fa-play text-zinc-400 hover:text-purple-400 text-xs"></i></td>
        </tr>
      `).join("");

      window.currentDetailTracks = tracks;
      document.getElementById("detail-play-all-btn").onclick = () => window.playTrackList(tracks, 0);

      switchStageView("detail");
    } catch (e) {
      console.error("Open artist error:", e);
    }
  };

  // --- Playlists Management ---
  async function loadUserPlaylists() {
    try {
      const res = await fetch("/api/playlists");
      if (res.ok) {
        userPlaylists = await res.json();
        renderPlaylistsSidebar();
      }
    } catch (e) {
      console.error("Load playlists error:", e);
    }
  }

  function renderPlaylistsSidebar() {
    const cont = document.getElementById("user-playlists-container");
    if (!cont) return;
    if (!userPlaylists.length) {
      cont.innerHTML = '<div class="px-3 py-1.5 text-[11px] text-zinc-500">No custom playlists</div>';
      return;
    }
    cont.innerHTML = userPlaylists.map((pl) => `
      <div onclick="openPlaylistDetail('${pl.id}')" class="w-full flex items-center justify-between px-3 py-1.5 rounded-lg text-zinc-300 hover:text-white hover:bg-zinc-900 transition text-left cursor-pointer group">
        <div class="flex items-center space-x-2 truncate">
          <i class="fa-solid fa-music text-purple-400 text-[10px]"></i>
          <span class="truncate">${escapeHtml(pl.name)}</span>
        </div>
        <button onclick="event.stopPropagation(); deletePlaylist('${pl.id}')" class="opacity-0 group-hover:opacity-100 text-zinc-500 hover:text-rose-400 text-xs p-1" title="Delete">
          <i class="fa-solid fa-trash"></i>
        </button>
      </div>
    `).join("");
  }

  window.openNewPlaylistModal = function() {
    document.getElementById("modal-new-playlist").classList.remove("hidden");
  };
  window.closeNewPlaylistModal = function() {
    document.getElementById("modal-new-playlist").classList.add("hidden");
  };

  window.submitNewPlaylist = async function() {
    const input = document.getElementById("new-playlist-name");
    const name = input ? input.value.trim() : "";
    if (!name) return;
    try {
      const res = await fetch("/api/playlists", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      });
      if (res.ok) {
        input.value = "";
        closeNewPlaylistModal();
        await loadUserPlaylists();
      }
    } catch (e) {
      alert("Failed to create playlist: " + e);
    }
  };

  window.deletePlaylist = async function(id) {
    if (!confirm("Delete this playlist?")) return;
    try {
      const res = await fetch(`/api/playlists/${id}`, { method: "DELETE" });
      if (res.ok) await loadUserPlaylists();
    } catch (e) {
      alert("Delete playlist error: " + e);
    }
  };

  window.loadSmartPlaylist = async function(smartId) {
    try {
      const res = await fetch(`/api/playlists/smart/${smartId}`);
      if (!res.ok) return;
      const pl = await res.json();
      displayPlaylistTracks(pl);
    } catch (e) {
      console.error("Load smart playlist error:", e);
    }
  };

  window.loadStarredPlaylist = async function() {
    try {
      const res = await fetch("/api/starred");
      if (!res.ok) return;
      const data = await res.json();
      const songs = data.songs || [];
      displayPlaylistTracks({
        name: "Liked Songs",
        comment: "Your personal starred audio collection",
        track_list: songs,
      });
    } catch (e) {
      console.error("Load starred playlist error:", e);
    }
  };

  window.openPlaylistDetail = async function(plId) {
    try {
      const res = await fetch(`/api/playlists/${encodeURIComponent(plId)}`);
      if (!res.ok) return;
      const pl = await res.json();
      displayPlaylistTracks(pl);
    } catch (e) {
      console.error("Open playlist detail error:", e);
    }
  };

  function displayPlaylistTracks(pl) {
    const tracks = pl.track_list || pl.tracks || [];
    document.getElementById("detail-cover").src = "/rest/getCoverArt?id=default";
    document.getElementById("detail-type-tag").textContent = "PLAYLIST";
    document.getElementById("detail-title").textContent = pl.name;
    document.getElementById("detail-meta").textContent = `${tracks.length} tracks • ${pl.comment || "Cloud Playlist"}`;

    const tbody = document.getElementById("detail-tracks-body");
    tbody.innerHTML = tracks.map((t, idx) => `
      <tr onclick="setTrackFromList(currentDetailTracks, ${idx})" class="hover:bg-zinc-800/30 transition cursor-pointer">
        <td class="py-3 px-4 text-center font-mono text-zinc-500">${idx + 1}</td>
        <td class="py-3 px-4 font-semibold text-white">${escapeHtml(t.title)}</td>
        <td class="py-3 px-4 text-zinc-300">${escapeHtml(t.artist_name || "Unknown")}</td>
        <td class="py-3 px-4 text-center"><span class="px-1.5 py-0.5 rounded text-[9px] font-mono uppercase bg-zinc-800 text-zinc-400">${escapeHtml(t.suffix || "mp3")}</span></td>
        <td class="py-3 px-4 text-right font-mono">${fmtTime(t.duration)}</td>
        <td class="py-3 px-4 text-center"><i class="fa-solid fa-play text-zinc-400 hover:text-purple-400 text-xs"></i></td>
      </tr>
    `).join("");

    window.currentDetailTracks = tracks;
    document.getElementById("detail-play-all-btn").onclick = () => window.playTrackList(tracks, 0);

    switchStageView("detail");
  }

  // --- Browser Views: Albums & Artists & Library ---
  async function loadAllAlbums() {
    const cont = document.getElementById("all-albums-grid");
    if (!cont) return;
    cont.innerHTML = '<div class="col-span-full py-12 text-center text-zinc-500"><i class="fa-solid fa-spinner fa-spin mr-2"></i>Loading albums...</div>';
    try {
      const res = await fetch("/api/albums");
      if (res.ok) {
        const albums = await res.json();
        cont.innerHTML = albums.map((alb) => `
          <div onclick="openAlbumDetail('${alb.id}')" class="glass-card p-3 rounded-2xl cursor-pointer group space-y-2.5">
            <div class="relative rounded-xl overflow-hidden aspect-square bg-zinc-800">
              <img src="/rest/getCoverArt?id=${encodeURIComponent(alb.id)}" class="w-full h-full object-cover group-hover:scale-105 transition duration-300" onerror="this.src='/rest/getCoverArt?id=default'">
              <button onclick="event.stopPropagation(); playAlbumDirect('${alb.id}')" class="play-overlay-btn absolute bottom-2 right-2 w-10 h-10 rounded-full bg-purple-500 text-white flex items-center justify-center shadow-lg shadow-purple-500/30 hover:scale-110">
                <i class="fa-solid fa-play ml-0.5 text-xs"></i>
              </button>
            </div>
            <div class="space-y-0.5 truncate">
              <div class="text-xs font-bold text-white truncate">${escapeHtml(alb.title)}</div>
              <div class="text-[11px] text-zinc-400 truncate">${escapeHtml(alb.artist_name || "")}</div>
            </div>
          </div>
        `).join("");
      }
    } catch (e) {
      cont.innerHTML = '<div class="col-span-full py-12 text-center text-zinc-500">Failed to load albums.</div>';
    }
  }

  async function loadAllArtists() {
    const cont = document.getElementById("all-artists-grid");
    if (!cont) return;
    cont.innerHTML = '<div class="col-span-full py-12 text-center text-zinc-500"><i class="fa-solid fa-spinner fa-spin mr-2"></i>Loading artists...</div>';
    try {
      const res = await fetch("/api/artists");
      if (res.ok) {
        const artists = await res.json();
        cont.innerHTML = artists.map((art) => `
          <div onclick="openArtistDetail('${art.id}')" class="glass-card p-3 rounded-2xl cursor-pointer group text-center space-y-2.5">
            <div class="w-24 h-24 mx-auto rounded-full overflow-hidden bg-zinc-800 border-2 border-zinc-700/60 shadow-lg">
              <img src="/rest/getCoverArt?id=${encodeURIComponent(art.id)}" class="w-full h-full object-cover group-hover:scale-105 transition duration-300" onerror="this.src='/rest/getCoverArt?id=default'">
            </div>
            <div class="space-y-0.5 truncate">
              <div class="text-xs font-bold text-white truncate">${escapeHtml(art.name)}</div>
              <div class="text-[10px] text-zinc-400">${art.album_count || 1} albums</div>
            </div>
          </div>
        `).join("");
      }
    } catch (e) {
      cont.innerHTML = '<div class="col-span-full py-12 text-center text-zinc-500">Failed to load artists.</div>';
    }
  }

  async function loadAllTracks(query = "") {
    const tbody = document.getElementById("library-table-body");
    if (!tbody) return;
    tbody.innerHTML = '<tr><td colspan="7" class="text-center py-12 text-zinc-500"><i class="fa-solid fa-spinner fa-spin mr-2"></i>Loading library...</td></tr>';
    try {
      const url = query ? `/api/tracks?q=${encodeURIComponent(query)}&limit=500` : "/api/tracks?limit=500";
      const res = await fetch(url);
      if (res.ok) {
        fullLibrary = await res.json();
        window.fullLibrary = fullLibrary;
        window.renderedLibraryTracks = fullLibrary;
        renderLibraryTable(fullLibrary);
      }
    } catch (e) {
      tbody.innerHTML = '<tr><td colspan="7" class="text-center py-12 text-zinc-500">Failed to load tracks.</td></tr>';
    }
  }

  function renderLibraryTable(tracks) {
    window.renderedLibraryTracks = tracks || [];
    window.fullLibrary = window.fullLibrary && window.fullLibrary.length ? window.fullLibrary : window.renderedLibraryTracks;
    const tbody = document.getElementById("library-table-body");
    if (!tbody) return;
    if (!tracks.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="text-center py-12 text-zinc-500">No tracks match your query.</td></tr>';
      return;
    }
    tbody.innerHTML = tracks.map((t, idx) => `
      <tr onclick="setTrackFromList('renderedLibraryTracks', ${idx})" class="hover:bg-zinc-800/30 transition cursor-pointer">
        <td class="py-2.5 px-4 text-center font-mono text-zinc-500">${idx + 1}</td>
        <td class="py-2.5 px-4 font-semibold text-white truncate">${escapeHtml(t.title)}</td>
        <td class="py-2.5 px-4 text-zinc-300 truncate">${escapeHtml(t.artist_name || "Unknown")}</td>
        <td class="py-2.5 px-4 text-zinc-400 truncate">${escapeHtml(t.album_name || "Singles")}</td>
        <td class="py-2.5 px-4 text-center"><span class="px-1.5 py-0.5 rounded text-[9px] font-mono uppercase ${(t.suffix || "").toLowerCase() === "flac" ? "bg-purple-500/20 text-purple-300 font-bold border border-purple-500/30" : "bg-zinc-800 text-zinc-400"}">${escapeHtml(t.suffix || "mp3")}</span></td>
        <td class="py-2.5 px-4 text-right font-mono">${fmtTime(t.duration)}</td>
        <td class="py-2.5 px-4 text-center"><i class="fa-solid fa-play text-zinc-400 hover:text-purple-400 text-xs"></i></td>
      </tr>
    `).join("");
  }

  window.filterLibraryFormat = function(fmt) {
    const btnAll = document.getElementById("btn-flt-all");
    const btnFlac = document.getElementById("btn-flt-flac");
    const source = window.fullLibrary || fullLibrary;
    if (fmt === "flac") {
      btnFlac.className = "px-2.5 py-1 rounded-lg bg-zinc-800 text-white font-medium";
      btnAll.className = "px-2.5 py-1 rounded-lg bg-zinc-900 text-zinc-400 hover:text-white font-medium";
      const flacs = source.filter((t) => (t.suffix || "").toLowerCase() === "flac");
      renderLibraryTable(flacs);
    } else {
      btnAll.className = "px-2.5 py-1 rounded-lg bg-zinc-800 text-white font-medium";
      btnFlac.className = "px-2.5 py-1 rounded-lg bg-zinc-900 text-zinc-400 hover:text-white font-medium";
      renderLibraryTable(source);
    }
  };

  // Search Input live debounce
  let searchTimer = null;
  const stageSearchInput = document.getElementById("stage-search-input");
  if (stageSearchInput) {
    stageSearchInput.addEventListener("input", (e) => {
      clearTimeout(searchTimer);
      const val = e.target.value.trim();
      searchTimer = setTimeout(() => {
        if (val) {
          switchStageView("library");
          loadAllTracks(val);
        } else {
          switchStageView("home");
        }
      }, 300);
    });
  }

  // --- Audio Event Handlers ---
  audio.addEventListener("play", () => {
    if (playIcon) playIcon.className = "fa-solid fa-pause ml-0 text-sm";
    if (vinylAssembly) {
      vinylAssembly.classList.remove("stopped", "paused");
      vinylAssembly.classList.add("playing");
    }
  });

  audio.addEventListener("pause", () => {
    if (playIcon) playIcon.className = "fa-solid fa-play ml-0.5 text-sm";
    if (vinylAssembly) {
      vinylAssembly.classList.remove("playing");
      vinylAssembly.classList.add("paused");
    }
    savePlayerState();
  });

  let lastPosSaveTime = 0;
  audio.addEventListener("timeupdate", () => {
    if (timeCurrent) timeCurrent.textContent = fmtTime(audio.currentTime);
    drawWaveform();
    updateActiveLyric(audio.currentTime);

    // Save playback position periodically (every 3 seconds) for instant restore on refresh
    const now = Date.now();
    if (now - lastPosSaveTime > 3000) {
      lastPosSaveTime = now;
      savePlayerState();
    }
  });

  audio.addEventListener("loadedmetadata", () => {
    if (timeTotal) timeTotal.textContent = fmtTime(audio.duration);
  });

  audio.addEventListener("ended", () => {
    savePlayerState();
    if (isRepeat) {
      audio.currentTime = 0;
      audio.play().catch(() => {});
    } else if (nextBtn) {
      nextBtn.click();
    }
  });

  audio.addEventListener("error", (e) => {
    console.error("Audio playback error event:", e, audio.error);
    showToast("Playback failed for this track. Verify connection or format.", "error");
    updatePlayPauseUI(false);
    if (vinylAssembly) {
      vinylAssembly.classList.remove("playing");
      vinylAssembly.classList.add("stopped");
    }
  });

  // --- Controls Event Handlers ---
  if (playBtn) {
    playBtn.addEventListener("click", () => {
      if (!audio.src && queue.length > 0) {
        window.setTrack(0, true);
        return;
      }
      if (audio.paused) {
        audio.play().catch((e) => console.warn("Play error:", e));
      } else {
        audio.pause();
      }
    });
  }

  if (prevBtn) {
    prevBtn.addEventListener("click", () => {
      if (audio.currentTime > 3) {
        audio.currentTime = 0;
        return;
      }
      if (queue.length > 0) {
        const prevIdx = (currentIndex - 1 + queue.length) % queue.length;
        window.setTrack(prevIdx, true);
      }
    });
  }

  if (nextBtn) {
    nextBtn.addEventListener("click", () => {
      if (queue.length > 0) {
        let nextIdx;
        if (isShuffle) {
          nextIdx = Math.floor(Math.random() * queue.length);
        } else {
          nextIdx = (currentIndex + 1) % queue.length;
        }
        window.setTrack(nextIdx, true);
      }
    });
  }

  if (shuffleBtn) {
    shuffleBtn.addEventListener("click", () => {
      isShuffle = !isShuffle;
      shuffleBtn.className = isShuffle
        ? "text-purple-400 font-bold transition text-xs"
        : "text-zinc-500 hover:text-white transition text-xs";
    });
  }

  if (repeatBtn) {
    repeatBtn.addEventListener("click", () => {
      isRepeat = !isRepeat;
      repeatBtn.className = isRepeat
        ? "text-purple-400 font-bold transition text-xs"
        : "text-zinc-500 hover:text-white transition text-xs";
    });
  }

  if (volSlider) {
    volSlider.addEventListener("input", (e) => {
      const val = parseFloat(e.target.value);
      userVolume = val;
      updateEffectiveVolume(currentIndex >= 0 ? queue[currentIndex] : null);
      if (volIcon) {
        if (val === 0) volIcon.className = "fa-solid fa-volume-xmark";
        else if (val < 0.5) volIcon.className = "fa-solid fa-volume-low";
        else volIcon.className = "fa-solid fa-volume-high";
      }
      savePlayerState();
    });
  }

  if (muteBtn && volSlider) {
    let prevVol = 1.0;
    muteBtn.addEventListener("click", () => {
      if (audio.volume > 0) {
        prevVol = audio.volume;
        audio.volume = 0;
        volSlider.value = 0;
        if (volIcon) volIcon.className = "fa-solid fa-volume-xmark";
      } else {
        audio.volume = prevVol || 1.0;
        volSlider.value = audio.volume;
        if (volIcon) volIcon.className = "fa-solid fa-volume-high";
      }
      savePlayerState();
    });
  }

  // --- Keyboard Shortcuts ---
  document.addEventListener("keydown", (e) => {
    const tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : "";
    if (tag === "input" || tag === "textarea") return;

    if (e.code === "Space") {
      e.preventDefault();
      if (playBtn) playBtn.click();
    } else if (e.code === "ArrowRight") {
      e.preventDefault();
      audio.currentTime = Math.min(audio.duration || 0, audio.currentTime + 5);
      drawWaveform();
    } else if (e.code === "ArrowLeft") {
      e.preventDefault();
      audio.currentTime = Math.max(0, audio.currentTime - 5);
      drawWaveform();
    }
  });

  function updatePlayerThemeUI() {
    const isLight = document.documentElement.classList.contains("light");
    const pIcon = document.getElementById("player-theme-toggle-icon");
    if (pIcon) {
      pIcon.className = isLight ? "fa-solid fa-moon text-amber-500" : "fa-solid fa-sun text-yellow-300";
    }
  }

  // --- Initial Boot ---
  loadHomeFeed();
  loadUserPlaylists();
  loadStarredList();
  restorePlayerState();
  updatePlayerThemeUI();
});
